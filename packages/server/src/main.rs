use std::{path::PathBuf, sync::Arc, time::Duration};

use anyhow::Context;
use axum::{Router, routing::get};
use controlplane::{AuthRegistry, ClerkAuthExtension, PgControlPlaneStore, WorkKind, WorkQueue};
use evals::{JevClientConfig, OpenRouterJevClient};
use otel::{Catalog, Lake, LakeConfig};
use server::{
    Collector,
    loader::{Loader, blocking},
    memory, scorer, signaler,
    trace_days::TraceDays,
};
use tokio::sync::watch;

/// The schema that holds the list of telemetry files, beside Django's tables.
const CATALOG_SCHEMA: &str = "telemetry";
const CLEAN_UP_EVERY: Duration = Duration::from_secs(60);
const TIDY_EVERY: Duration = Duration::from_secs(24 * 60 * 60);
const TIDY_FIRST: Duration = Duration::from_secs(10 * 60);
/// ECS kills the task 60 seconds after SIGTERM.
const WORKER_STOP: Duration = Duration::from_secs(40);

#[tokio::main]
async fn main() -> anyhow::Result<()> {
    tracing_subscriber::fmt::init();

    if let Some(argument) = std::env::args().nth(1) {
        anyhow::bail!("unexpected argument `{argument}`: the server takes none");
    }
    let data_dir = PathBuf::from(env_trimmed("DATA_DIR").unwrap_or_else(|| ".".into()));
    let location = env_trimmed("TELEMETRY_LOCATION")
        .unwrap_or_else(|| data_dir.join("telemetry").to_string_lossy().into_owned());
    let database_url = database_url_from_env()?;
    let pg = PgControlPlaneStore::connect(&database_url)
        .await
        .context("connecting to django postgres")?;
    wait_for_migration(&pg).await?;
    let memory_bytes = memory::process_limit().await?;
    let config = LakeConfig {
        catalog: Catalog::from_url(&database_url, CATALOG_SCHEMA)?,
        location: location.clone(),
        // The other half is for requests, for traces that are scored, and for what DuckDB does
        // not count.
        memory_bytes: Some(memory_bytes / 2),
    };
    let lake = blocking(move || Lake::open(&config)).await?;

    let auth_required = env_trimmed("AUTH_REQUIRED").is_none_or(|raw| !is_off(&raw));
    let django_secret = std::env::var("DJANGO_SECRET_KEY")
        .ok()
        .map(|value| value.trim().to_string())
        .filter(|value| !value.is_empty())
        .context("DJANGO_SECRET_KEY is required")?;
    let clerk = match std::env::var("CLERK_API_SECRET_KEY")
        .ok()
        .map(|value| value.trim().to_string())
        .filter(|value| !value.is_empty())
    {
        Some(secret) => {
            let parties = std::env::var("CLERK_AUTHORIZED_PARTIES")
                .ok()
                .map(|value| {
                    value
                        .split(',')
                        .map(|party| party.trim().to_string())
                        .filter(|party| !party.is_empty())
                        .collect::<Vec<_>>()
                })
                .unwrap_or_default();
            let api_url = std::env::var("CLERK_API_URL")
                .ok()
                .map(|value| value.trim().to_string())
                .filter(|value| !value.is_empty())
                .unwrap_or_else(|| "https://api.clerk.com".into());
            tracing::info!("clerk session tokens are accepted");
            Some(
                ClerkAuthExtension::new(pg.clone(), secret, &api_url, parties)
                    .context("building clerk auth")?,
            )
        }
        None => None,
    };
    let auth = AuthRegistry::new(pg.clone(), django_secret.into_bytes(), clerk)
        .context("building auth registry")?;
    let judges = Arc::new(OpenRouterJevClient::new(JevClientConfig::from_env())?);

    let collector = Collector::open(pg.clone(), lake.clone(), data_dir, auth_required).await?;
    // ECS stops the collector before this one as soon as this one answers here, so everything that
    // can fail at the start has gone well by now.
    let live_addr = env_trimmed("OTEL_LIVE_ADDR").unwrap_or_else(|| "0.0.0.0:4317".into());
    let live_listener = tokio::net::TcpListener::bind(&live_addr)
        .await
        .with_context(|| format!("binding {live_addr}"))?;
    tokio::spawn(async move {
        let live = Router::new().route("/live", get(|| async { "ok" }));
        if let Err(error) = axum::serve(live_listener, live).await {
            tracing::error!(?error, "liveness server stopped");
        }
    });

    collector.old_files.wait_for_old_collectors().await?;

    let (stop, stopped) = watch::channel(false);
    let days = TraceDays::default();
    let queue = |kind| WorkQueue::new(pg.pool().clone(), kind);
    let loader = Loader {
        lake: lake.clone(),
        intake: collector.intake.clone(),
        scores: queue(WorkKind::Score),
        signals: queue(WorkKind::Signals),
        days: days.clone(),
        old_files: collector.old_files.clone(),
    };
    let mut workers = tokio::task::JoinSet::new();
    workers.spawn(loader.run(stopped.clone()));
    workers.spawn(days.keep(
        pg.clone(),
        lake.clone(),
        collector.old_files.clone(),
        stopped.clone(),
    ));
    workers.spawn(keep_tidy(lake.clone(), stopped.clone()));
    let old_files = collector.old_files.clone();
    workers.spawn(signaler::run(lake.clone(), pg.clone(), old_files.clone(), stopped.clone()));
    let intake = collector.intake.clone();
    workers.spawn(scorer::run(lake, pg, intake, Arc::clone(&judges), old_files, stopped));

    let addr = std::env::var("OTEL_LISTEN_ADDR").unwrap_or_else(|_| "0.0.0.0:4318".into());
    let listener = tokio::net::TcpListener::bind(&addr)
        .await
        .with_context(|| format!("binding {addr}"))?;
    tracing::info!(
        addr = %listener.local_addr()?,
        location,
        auth_required,
        memory_mib = memory_bytes / (1024 * 1024),
        "collector listening"
    );
    // The workers stop beside the requests that still run: together they have a minute. Exports
    // that nobody loaded yet stay in the inbox for the next collector.
    let stopping = async move {
        shutdown_signal().await;
        let _ = stop.send(true);
    };
    axum::serve(listener, collector.router(auth, judges))
        .with_graceful_shutdown(stopping)
        .await?;
    if tokio::time::timeout(WORKER_STOP, workers.join_all()).await.is_err() {
        tracing::warn!("a worker was still busy when the collector stopped");
    }
    Ok(())
}

/// A release migrates the database beside the deploy of its collector. Until its tables are there
/// this one does not answer on its live port, and the collector before it goes on.
async fn wait_for_migration(pg: &PgControlPlaneStore) -> anyhow::Result<()> {
    let ready = "SELECT to_regclass('overbae_tracework') IS NOT NULL";
    while !sqlx::query_scalar::<_, bool>(ready).fetch_one(pg.pool()).await? {
        tracing::info!("waiting for the database migration of this release");
        tokio::time::sleep(Duration::from_secs(2)).await;
    }
    Ok(())
}

/// The upkeep of the store that needs no turn. When two collectors do the same at once, one of them
/// fails and changes nothing.
async fn keep_tidy(lake: Lake, mut stop: watch::Receiver<bool>) {
    let mut tidy_at = tokio::time::Instant::now() + TIDY_FIRST;
    loop {
        tokio::select! {
            () = tokio::time::sleep(CLEAN_UP_EVERY) => {}
            _ = stop.changed() => return,
        }
        let (lake, tidy) = (lake.clone(), tidy_at <= tokio::time::Instant::now());
        if tidy {
            tidy_at = tokio::time::Instant::now() + TIDY_EVERY;
        }
        let kept = blocking(move || {
            lake.clean_up()?;
            if tidy { lake.tidy() } else { Ok(()) }
        });
        if let Err(error) = kept.await {
            tracing::warn!(?error, "the upkeep of the telemetry store failed; the next run does it");
        }
    }
}

fn is_off(raw: &str) -> bool {
    matches!(raw.to_ascii_lowercase().as_str(), "0" | "false" | "no" | "off")
}

fn env_trimmed(key: &str) -> Option<String> {
    std::env::var(key)
        .ok()
        .map(|value| value.trim().to_string())
        .filter(|value| !value.is_empty())
}

/// RDS passwords include `:`, `@`, and `/`. Those must be percent-encoded in the userinfo.
fn percent_encode_userinfo(value: &str) -> String {
    let mut out = String::with_capacity(value.len());
    for byte in value.bytes() {
        match byte {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'.' | b'_' | b'~' => {
                out.push(byte as char);
            }
            _ => out.push_str(&format!("%{byte:02X}")),
        }
    }
    out
}

fn postgres_url_from_parts(user: &str, password: &str, host: &str, port: &str, db: &str) -> String {
    format!(
        "postgresql://{}:{}@{}:{}/{}",
        percent_encode_userinfo(user),
        percent_encode_userinfo(password),
        host,
        port,
        db,
    )
}

fn database_url_from_env() -> anyhow::Result<String> {
    if let Some(url) = env_trimmed("DATABASE_URL") {
        return Ok(url);
    }
    let user = env_trimmed("POSTGRES_USER")
        .context("DATABASE_URL or POSTGRES_USER is required (Django Postgres)")?;
    let password = env_trimmed("POSTGRES_PASSWORD")
        .context("POSTGRES_PASSWORD is required when DATABASE_URL is unset (Django Postgres)")?;
    let host = env_trimmed("POSTGRES_HOST")
        .context("POSTGRES_HOST is required when DATABASE_URL is unset (Django Postgres)")?;
    let port = env_trimmed("POSTGRES_PORT").unwrap_or_else(|| "5432".into());
    let db = env_trimmed("POSTGRES_DB")
        .context("POSTGRES_DB is required when DATABASE_URL is unset (Django Postgres)")?;
    Ok(postgres_url_from_parts(&user, &password, &host, &port, &db))
}

async fn shutdown_signal() {
    let ctrl_c = async {
        if let Err(err) = tokio::signal::ctrl_c().await {
            tracing::error!(?err, "failed to install Ctrl+C handler");
        }
    };

    #[cfg(unix)]
    let terminate = async {
        match tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate()) {
            Ok(mut sig) => {
                sig.recv().await;
            }
            Err(err) => {
                tracing::error!(?err, "failed to install SIGTERM handler");
                std::future::pending::<()>().await;
            }
        }
    };

    #[cfg(not(unix))]
    let terminate = std::future::pending::<()>();

    tokio::select! {
        _ = ctrl_c => {}
        _ = terminate => {}
    }
}

#[cfg(test)]
mod tests {
    use super::postgres_url_from_parts;

    #[test]
    fn composes_a_url_and_encodes_rds_password_delimiters() {
        let url = postgres_url_from_parts(
            "overmind",
            "!#$%&*()-_=+[]{}<>:?",
            "proxy.internal",
            "5432",
            "overmind",
        );
        assert_eq!(
            url,
            "postgresql://overmind:%21%23%24%25%26%2A%28%29-_%3D%2B%5B%5D%7B%7D%3C%3E%3A%3F@proxy.internal:5432/overmind"
        );
        assert_eq!(
            postgres_url_from_parts("user", "p@ss/word", "db.internal", "5432", "app"),
            "postgresql://user:p%40ss%2Fword@db.internal:5432/app"
        );
    }
}
