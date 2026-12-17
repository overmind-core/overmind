use std::{sync::Arc, time::Duration};

use anyhow::Context;
use axum::{Router, routing::get};
use controlplane::{AuthRegistry, ClerkAuthExtension, PgControlPlaneStore};
use evals::{JevClientConfig, OpenRouterJevClient};
use server::{
    ProjectPoolConfig, ProjectStorePool,
    backfill::Backfill,
    eval_worker::{self, EvalWorkerConfig, PgEvalMatrixProvider},
    lease::WriterLease,
    trace_days,
};

const LEASE_PING: Duration = Duration::from_secs(30);
const DAYS_INTERVAL: Duration = Duration::from_secs(60);
/// ECS kills the task 60 seconds after SIGTERM, and the project flush still has to fit.
const WORKER_STOP: Duration = Duration::from_secs(20);

#[tokio::main]
async fn main() -> anyhow::Result<()> {
    tracing_subscriber::fmt::init();

    let mut cli_args = std::env::args().skip(1);
    if let Some(first) = cli_args.next() {
        match first.as_str() {
            "run-evals" => {
                match eval_worker::parse_cli_args(cli_args)? {
                    eval_worker::CliAction::Help => print!("{}", eval_worker::CLI_USAGE),
                    eval_worker::CliAction::Run(config) => {
                        eval_worker::run_cli(config).await?;
                    }
                }
                return Ok(());
            }
            "-h" | "--help" => {
                println!("Usage: server [run-evals [OPTIONS]]");
                println!();
                println!("Run without arguments to start the HTTP/ConnectRPC collector server.");
                return Ok(());
            }
            other => anyhow::bail!("unknown subcommand `{other}` (expected `run-evals`)"),
        }
    }

    let pool_config = ProjectPoolConfig::from_env();
    let database_url = database_url_from_env()?;
    // /live is healthy while this process waits for the writer lease, so ECS can
    // start the waiter before stopping the holder. The data port stays closed
    // until the lease is held.
    let live_addr = env_trimmed("OTEL_LIVE_ADDR").unwrap_or_else(|| "0.0.0.0:4317".into());
    let live_listener = tokio::net::TcpListener::bind(&live_addr)
        .await
        .with_context(|| format!("binding {live_addr}"))?;
    tokio::spawn(async move {
        let live = Router::new().route("/live", get(|| async { "ok" }));
        if let Err(err) = axum::serve(live_listener, live).await {
            tracing::error!(?err, "liveness server stopped");
        }
    });
    tracing::info!("waiting for the collector writer lease");
    let mut lease = WriterLease::acquire(&database_url).await?;
    tracing::info!("collector writer lease acquired");

    let auth_required = std::env::var("AUTH_REQUIRED")
        .ok()
        .map(|v| {
            let low = v.trim().to_ascii_lowercase();
            !matches!(low.as_str(), "0" | "false" | "no" | "off")
        })
        .unwrap_or(true);
    let addr = std::env::var("OTEL_LISTEN_ADDR").unwrap_or_else(|_| "0.0.0.0:4318".into());
    let signals_interval_secs: u64 = std::env::var("SIGNALS_INTERVAL_SECS")
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(15)
        .max(1);
    let graph_interval_secs: u64 = std::env::var("GRAPH_INTERVAL_SECS")
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(15)
        .max(1);

    let controlplane = PgControlPlaneStore::connect(&database_url)
        .await
        .context("connecting to django postgres")?;

    let pool = Arc::new(ProjectStorePool::new(pool_config));

    let judges = Arc::new(OpenRouterJevClient::new(JevClientConfig::from_env())?);

    let (stop_worker, worker_stopped) = tokio::sync::oneshot::channel();
    let mut worker_handle = spawn_unified_worker(
        Arc::clone(&pool),
        controlplane.clone(),
        Arc::clone(&judges),
        Duration::from_secs(signals_interval_secs),
        Duration::from_secs(graph_interval_secs),
        worker_stopped,
    );

    let (stop_backfill, backfill_stopped) = tokio::sync::watch::channel(false);
    let backfill = tokio::spawn(
        Backfill {
            pg: controlplane.clone(),
            pool: Arc::clone(&pool),
            stop: backfill_stopped,
        }
        .run(),
    );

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
            tracing::info!("clerk session tokens are accepted");
            Some(
                ClerkAuthExtension::new(controlplane.clone(), secret, parties)
                    .context("building clerk auth")?,
            )
        }
        None => None,
    };
    let auth = AuthRegistry::new(controlplane.clone(), django_secret.into_bytes(), clerk)
        .context("building auth registry")?;

    let app = server::multi_project_router(
        controlplane,
        auth,
        Arc::clone(&pool),
        judges,
        auth_required,
    );

    let listener = tokio::net::TcpListener::bind(&addr)
        .await
        .with_context(|| format!("binding {addr}"))?;

    let addr = listener.local_addr()?;
    let cfg = pool.config();
    tracing::info!(
        %addr,
        data_dir = %cfg.data_dir.display(),
        auth_required,
        max_open_projects = cfg.max_open,
        ingest_buffered = cfg.ingest_buffered,
        signals_interval_secs,
        signals_window_days = cfg.signals_window_days,
        signals_span_limit = cfg.signals_span_limit,
        graph_interval_secs,
        graph_window_days = cfg.graph_window_days,
        graph_span_limit = cfg.graph_span_limit,
        "unified multi-project otel + signals + graph server listening"
    );

    let (stopped, stop_reason) = tokio::sync::oneshot::channel();
    axum::serve(listener, app)
        .with_graceful_shutdown(async move {
            let lost = tokio::select! {
                _ = shutdown_signal() => None,
                err = lease.lost(LEASE_PING) => Some(err),
            };
            let _ = stopped.send((lease, lost));
        })
        .await?;
    let (lease, lost) = stop_reason.await.context("server stopped on its own")?;

    tracing::info!("stopping background workers and draining projects");
    // A tick that already started holds project files on a blocking thread, which
    // abort() cannot stop.
    let _ = stop_worker.send(());
    let _ = stop_backfill.send(true);
    if tokio::time::timeout(WORKER_STOP, async {
        let _ = (&mut worker_handle).await;
        let _ = backfill.await;
    })
    .await
    .is_err()
    {
        worker_handle.abort();
    }
    pool.shutdown_all().await;
    if let Some(err) = lost {
        return Err(err.context("writer lease lost"));
    }
    // Unlock only after the project files are closed so the waiter cannot open them early.
    lease.release().await
}

/// Spawns ONE unified async background scheduler that periodically ticks signals,
/// execution graph, and Rust live span/trajectory evals across all open projects
/// without ever blocking OTLP ingest.
fn spawn_unified_worker(
    pool: Arc<ProjectStorePool>,
    controlplane: PgControlPlaneStore,
    judges: Arc<OpenRouterJevClient>,
    signals_interval: Duration,
    graph_interval: Duration,
    mut stop: tokio::sync::oneshot::Receiver<()>,
) -> tokio::task::JoinHandle<()> {
    let eval_state = EvalWorkerConfig::from_env().map(|cfg| {
        let (backend, spend) = eval_worker::live_backend(&judges);
        let matrix_provider: Arc<dyn evals::EvalMatrixProvider> =
            Arc::new(PgEvalMatrixProvider::new(controlplane.clone()));
        tracing::info!(
            decision_model = %cfg.jev.decision_model,
            jev_configured = cfg.jev.is_configured(),
            interval_secs = cfg.interval.as_secs(),
            max_spans_per_tick = cfg.max_spans_per_tick,
            "starting unified multi-project rust eval worker"
        );
        (matrix_provider, backend, cfg, spend)
    });
    if eval_state.is_none() {
        tracing::info!("async rust eval worker disabled (EVALS_ENABLED=0)");
    }

    tokio::spawn(async move {
        let now = tokio::time::Instant::now();
        let mut signals_tick =
            tokio::time::interval_at(now + Duration::from_secs(2), signals_interval);
        signals_tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);

        let mut graph_tick = tokio::time::interval_at(now + Duration::from_secs(5), graph_interval);
        graph_tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);

        let mut days_tick = tokio::time::interval_at(now + Duration::from_secs(5), DAYS_INTERVAL);
        days_tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);

        let eval_interval = eval_state
            .as_ref()
            .map(|(_, _, cfg, _)| cfg.interval)
            .unwrap_or_else(|| Duration::from_secs(3600));
        let mut eval_tick = tokio::time::interval_at(now + Duration::from_secs(10), eval_interval);
        eval_tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);

        loop {
            tokio::select! {
                _ = &mut stop => break,
                _ = signals_tick.tick() => {
                    for ctx in pool.open_projects() {
                        if ctx.trace_store.is_invalidated() {
                            continue;
                        }
                        let Some(seq) = ctx.signals_needs_run() else {
                            continue;
                        };
                        let runner = Arc::clone(&ctx.signal_runner);
                        let pid = ctx.project_id.clone();
                        match tokio::task::spawn_blocking(move || runner.run_once()).await {
                            Ok(Ok(created)) => {
                                ctx.mark_signals_ran(seq);
                                if created > 0 {
                                    tracing::info!(project_id = %pid, created, "background signals tick completed");
                                }
                            }
                            Ok(Err(error)) => {
                                tracing::warn!(project_id = %pid, ?error, "background signals tick failed");
                            }
                            Err(error) => {
                                tracing::warn!(project_id = %pid, ?error, "background signals tick panicked");
                            }
                        }
                    }
                }
                _ = graph_tick.tick() => {
                    for ctx in pool.open_projects() {
                        if ctx.trace_store.is_invalidated() {
                            continue;
                        }
                        let Some(seq) = ctx.graph_needs_run() else {
                            continue;
                        };
                        let builder = Arc::clone(&ctx.graph_builder);
                        let pid = ctx.project_id.clone();
                        match tokio::task::spawn_blocking(move || builder.amend_once()).await {
                            Ok(Ok(report)) => {
                                ctx.mark_graph_ran(seq);
                                if report.amended_traces > 0 {
                                    tracing::info!(
                                        project_id = %pid,
                                        amended = report.amended_traces,
                                        paths = report.total_paths,
                                        revision = report.revision,
                                        "background graph tick completed"
                                    );
                                }
                            }
                            Ok(Err(error)) => {
                                tracing::warn!(project_id = %pid, ?error, "background graph tick failed");
                            }
                            Err(error) => {
                                tracing::warn!(project_id = %pid, ?error, "background graph tick panicked");
                            }
                        }
                    }
                }
                _ = days_tick.tick() => {
                    for ctx in pool.open_projects() {
                        if ctx.trace_store.is_invalidated() {
                            continue;
                        }
                        let Some(seq) = ctx.days_need_count() else {
                            continue;
                        };
                        match trace_days::record(&controlplane, &ctx).await {
                            Ok(()) => ctx.mark_days_counted(seq),
                            Err(error) => tracing::warn!(
                                project_id = %ctx.project_id, ?error, "counting trace days failed"
                            ),
                        }
                    }
                }
                _ = eval_tick.tick(), if eval_state.is_some() => {
                    if let Some((ref matrix_provider, ref backend, ref cfg, ref spend)) = eval_state {
                        for ctx in pool.open_projects() {
                            if ctx.trace_store.is_invalidated() {
                                continue;
                            }
                            eval_worker::tick_project(
                                &ctx,
                                Arc::clone(matrix_provider),
                                Arc::clone(backend),
                                cfg,
                                Some(&controlplane),
                                Some(spend),
                            )
                            .await;
                        }
                    }
                }
            }
        }
    })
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
