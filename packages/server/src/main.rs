use std::{collections::HashMap, path::PathBuf, sync::Arc, time::Duration};

use anyhow::Context;
use controlplane::{AuthRegistry, ClerkAuthExtension, PgControlPlaneStore};
use server::{
    ProjectPoolConfig, ProjectStorePool,
    eval_worker::{self, BoundedTraceSet, EvalWorkerConfig},
    migrate::{self, CliAction},
};

#[tokio::main]
async fn main() -> anyhow::Result<()> {
    tracing_subscriber::fmt::init();

    let mut cli_args = std::env::args().skip(1);
    if let Some(first) = cli_args.next() {
        match first.as_str() {
            "migrate-from-postgres" => {
                match migrate::parse_cli_args(cli_args)? {
                    CliAction::Help => print!("{}", migrate::CLI_USAGE),
                    CliAction::Run(config) => {
                        migrate::run(config).await?;
                    }
                }
                return Ok(());
            }
            "-h" | "--help" => {
                println!("Usage: server [migrate-from-postgres [OPTIONS]]");
                println!();
                println!("Run without arguments to start the HTTP/ConnectRPC collector server.");
                println!("Set MIGRATE_FROM_POSTGRES=1 to run the idempotent Postgres -> DuckDB migration on startup.");
                return Ok(());
            }
            other => anyhow::bail!("unknown subcommand `{other}` (expected `migrate-from-postgres`)"),
        }
    }

    if let Some(migrate_cfg) = migrate::MigrateConfig::from_env_if_enabled()? {
        migrate::run(migrate_cfg).await?;
    }

    let pool_config = ProjectPoolConfig::from_env();
    let database_url = std::env::var("DATABASE_URL")
        .ok()
        .map(|value| value.trim().to_string())
        .filter(|value| !value.is_empty())
        .context("DATABASE_URL is required (Django Postgres)")?;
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
    let static_dir = std::env::var("STATIC_DIR")
        .ok()
        .map(|v| v.trim().to_string())
        .filter(|v| !v.is_empty())
        .map(PathBuf::from)
        .filter(|p| p.is_dir());

    let controlplane = PgControlPlaneStore::connect(&database_url)
        .await
        .context("connecting to django postgres")?;

    let pool = Arc::new(ProjectStorePool::new(pool_config));

    let worker_handle = spawn_unified_worker(
        Arc::clone(&pool),
        Duration::from_secs(signals_interval_secs),
        Duration::from_secs(graph_interval_secs),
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
        auth_required,
        static_dir.clone(),
    );

    let listener = tokio::net::TcpListener::bind(&addr)
        .await
        .with_context(|| format!("binding {addr}"))?;

    let cfg = pool.config();
    tracing::info!(
        %addr,
        data_dir = %cfg.data_dir.display(),
        auth_required,
        max_open_projects = cfg.max_open,
        ingest_buffered = cfg.ingest_buffered,
        static_dir = ?static_dir,
        signals_interval_secs,
        signals_window_days = cfg.signals_window_days,
        signals_span_limit = cfg.signals_span_limit,
        graph_interval_secs,
        graph_window_days = cfg.graph_window_days,
        graph_span_limit = cfg.graph_span_limit,
        "unified multi-project otel + signals + graph server listening"
    );

    axum::serve(listener, app)
        .with_graceful_shutdown(shutdown_signal())
        .await?;

    tracing::info!("shutdown signal received; stopping background workers and draining projects");
    worker_handle.abort();
    pool.shutdown_all().await;
    Ok(())
}

/// Spawns ONE unified async background scheduler that periodically ticks signals,
/// execution graph, and optional OpenRouter evals across all open/active projects
/// without ever blocking OTLP ingest.
fn spawn_unified_worker(
    pool: Arc<ProjectStorePool>,
    signals_interval: Duration,
    graph_interval: Duration,
) -> tokio::task::JoinHandle<()> {
    let eval_state =
        EvalWorkerConfig::from_env().and_then(|cfg| match eval_worker::build_http_client() {
            Ok(client) => {
                tracing::info!(
                    model = %cfg.model,
                    interval_secs = cfg.interval.as_secs(),
                    max_per_tick = cfg.max_per_tick,
                    "starting unified multi-project openrouter eval worker"
                );
                Some((client, cfg))
            }
            Err(error) => {
                tracing::error!(?error, "failed to build http client for eval worker");
                None
            }
        });
    if eval_state.is_none() {
        tracing::info!("async openrouter eval worker disabled (no API key or EVALS_ENABLED=0)");
    }

    tokio::spawn(async move {
        let now = tokio::time::Instant::now();
        let mut signals_tick =
            tokio::time::interval_at(now + Duration::from_secs(2), signals_interval);
        signals_tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);

        let mut graph_tick = tokio::time::interval_at(now + Duration::from_secs(5), graph_interval);
        graph_tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);

        let eval_interval = eval_state
            .as_ref()
            .map(|(_, cfg)| cfg.interval)
            .unwrap_or_else(|| Duration::from_secs(3600));
        let mut eval_tick = tokio::time::interval_at(now + Duration::from_secs(10), eval_interval);
        eval_tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
        let mut eval_seen: HashMap<String, BoundedTraceSet> = HashMap::new();

        loop {
            tokio::select! {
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
                _ = eval_tick.tick(), if eval_state.is_some() => {
                    if let Some((ref client, ref cfg)) = eval_state {
                        for ctx in pool.open_projects() {
                            if ctx.trace_store.is_invalidated() {
                                continue;
                            }
                            let seen = eval_seen
                                .entry(ctx.project_id.clone())
                                .or_default();
                            eval_worker::tick_once(
                                client,
                                &ctx.trace_store,
                                ctx.ingest_queue.as_ref(),
                                cfg,
                                seen,
                            )
                            .await;
                        }
                    }
                }
            }
        }
    })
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
