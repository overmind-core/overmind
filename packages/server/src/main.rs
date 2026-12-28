use std::{
    collections::HashSet,
    sync::Arc,
    time::{Duration, Instant},
};

use anyhow::Context;
use axum::{Router, routing::get};
use controlplane::{AuthRegistry, ClerkAuthExtension, PgControlPlaneStore};
use evals::{JevClientConfig, OpenRouterJevClient};
use server::{
    ProjectPoolConfig, ProjectStorePool,
    backfill::Backfill,
    eval_worker::{self, EvalWorkerConfig, PgEvalMatrixProvider},
    lease::WriterLease,
    memory, shards, trace_days,
};

/// How long one project may hold up the others in one round of signals or graph work.
const PROJECT_SLICE: Duration = Duration::from_secs(10);
const MOVE_INTERVAL: Duration = Duration::from_secs(5);
/// ECS kills the task 60 seconds after SIGTERM, and the project flush still has to fit.
const WORKER_STOP: Duration = Duration::from_secs(20);
const FILE_CLOSE: Duration = Duration::from_secs(10);
/// A process that lost the lease has to be gone before another takes over from it, which happens
/// 30 seconds after its last ping. It notices the loss within 15.
const LOST_LEASE_STOP: Duration = Duration::from_secs(10);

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

    let memory_bytes = memory::process_limit().await?;
    let mut pool_config = ProjectPoolConfig::from_env().within(memory_bytes);
    let addr = std::env::var("OTEL_LISTEN_ADDR").unwrap_or_else(|_| "0.0.0.0:4318".into());
    let collectors = shards::count_from_env()?;
    let own_address = match collectors {
        1 => None,
        _ => Some(shards::own_address(&addr).await?),
    };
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
    let mut lease = WriterLease::acquire(&database_url, collectors, own_address.as_deref()).await?;
    pool_config.share = lease.share();
    tracing::info!(
        collector = pool_config.share.index(),
        collectors,
        address = own_address.as_deref(),
        "collector writer lease acquired"
    );

    let auth_required = std::env::var("AUTH_REQUIRED")
        .ok()
        .map(|v| {
            let low = v.trim().to_ascii_lowercase();
            !matches!(low.as_str(), "0" | "false" | "no" | "off")
        })
        .unwrap_or(true);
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

    let (stop_tasks, tasks_stopped) = tokio::sync::watch::channel(false);
    let backfill = tokio::spawn(
        Backfill {
            pg: controlplane.clone(),
            pool: Arc::clone(&pool),
            stop: tasks_stopped.clone(),
        }
        .run(),
    );
    let days = tokio::spawn(trace_days::keep(
        controlplane.clone(),
        Arc::clone(&pool),
        tasks_stopped.clone(),
    ));
    let moving = tokio::spawn(move_old_rows(Arc::clone(&pool), tasks_stopped));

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
                ClerkAuthExtension::new(controlplane.clone(), secret, &api_url, parties)
                    .context("building clerk auth")?,
            )
        }
        None => None,
    };
    let auth = AuthRegistry::new(controlplane.clone(), django_secret.into_bytes(), clerk)
        .context("building auth registry")?;

    let app =
        server::multi_project_router(controlplane, auth, Arc::clone(&pool), judges, auth_required);

    let listener = tokio::net::TcpListener::bind(&addr)
        .await
        .with_context(|| format!("binding {addr}"))?;

    let addr = listener.local_addr()?;
    let cfg = pool.config();
    tracing::info!(
        %addr,
        data_dir = %cfg.data_dir.display(),
        auth_required,
        memory_mib = memory_bytes / (1024 * 1024),
        max_open_projects = cfg.max_open,
        project_mib = cfg.project_bytes.map(|bytes| bytes / (1024 * 1024)),
        ingest_buffered = cfg.ingest_buffered,
        signals_interval_secs,
        signals_window_days = cfg.signals_window_days,
        graph_interval_secs,
        graph_window_days = cfg.graph_window_days,
        "unified multi-project otel + signals + graph server listening"
    );

    let (stopped, stop_reason) = tokio::sync::oneshot::channel();
    axum::serve(listener, app)
        .with_graceful_shutdown(async move {
            let lost = tokio::select! {
                _ = shutdown_signal() => None,
                err = lease.lost() => Some(err),
            };
            if let Some(error) = &lost {
                tracing::error!(?error, "writer lease lost");
                std::thread::spawn(|| {
                    std::thread::sleep(LOST_LEASE_STOP);
                    std::process::exit(1);
                });
            }
            let _ = stopped.send((lease, lost));
        })
        .await?;
    let (lease, lost) = stop_reason.await.context("server stopped on its own")?;

    tracing::info!("stopping background workers and draining projects");
    // A tick that already started holds project files on a blocking thread, which
    // abort() cannot stop.
    let _ = stop_worker.send(());
    let _ = stop_tasks.send(true);
    if tokio::time::timeout(WORKER_STOP, async {
        let _ = (&mut worker_handle).await;
        let _ = tokio::join!(backfill, days, moving);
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
    // Unlock only after the project files are closed so the waiter cannot open them early. Without
    // the unlock it takes over once this process is silent.
    anyhow::ensure!(
        pool.all_closed(FILE_CLOSE).await,
        "a project file is still in use"
    );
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

        let eval_interval = eval_state
            .as_ref()
            .map(|(_, _, cfg, _)| cfg.interval)
            .unwrap_or_else(|| Duration::from_secs(3600));
        let mut eval_tick = tokio::time::interval_at(now + Duration::from_secs(10), eval_interval);
        eval_tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);

        // Projects closed after a fatal error. Nothing else may open them again soon, and their
        // background work waits for them.
        let mut reopen: HashSet<String> = HashSet::new();
        loop {
            tokio::select! {
                _ = &mut stop => break,
                _ = signals_tick.tick() => {
                    let pending = std::mem::take(&mut reopen);
                    let recovering = Arc::clone(&pool);
                    let recovery = tokio::task::spawn_blocking(move || {
                        let mut ids = pending;
                        ids.extend(recovering.close_failed());
                        // Opening waits until nothing holds the failed instance any more.
                        ids.retain(|id| {
                            recovering.get_or_open(id).inspect_err(|error| {
                                tracing::warn!(project_id = %id, ?error, "opening a failed project database again failed");
                            }).is_err()
                        });
                        ids
                    });
                    match recovery.await {
                        Ok(left) => reopen = left,
                        Err(error) => tracing::warn!(?error, "reopening failed project databases panicked"),
                    }
                    pool.close_surplus();
                    for pid in pool.open_project_ids() {
                        if !stop.is_empty() {
                            break;
                        }
                        let Some(ctx) = pool.peek(&pid) else { continue };
                        if ctx.trace_store.is_invalidated()
                            || !ctx.trace_store.is_complete()
                            || !ctx.signal_pace.is_due()
                        {
                            continue;
                        }
                        let started = Instant::now();
                        let latest = ctx.trace_store.last_change();
                        let runner = Arc::clone(&ctx.signal_runner);
                        match tokio::task::spawn_blocking(move || runner.run_for(PROJECT_SLICE)).await {
                            Ok(Ok(0)) => {}
                            Ok(Ok(created)) => {
                                tracing::info!(project_id = %pid, created, "background signals tick completed");
                            }
                            Ok(Err(error)) => {
                                tracing::warn!(project_id = %pid, ?error, "background signals tick failed");
                            }
                            Err(error) => {
                                tracing::warn!(project_id = %pid, ?error, "background signals tick panicked");
                            }
                        }
                        let took = started.elapsed();
                        ctx.signal_pace.ran(took, (took < PROJECT_SLICE).then_some(latest));
                    }
                }
                _ = graph_tick.tick() => {
                    for pid in pool.open_project_ids() {
                        if !stop.is_empty() {
                            break;
                        }
                        let Some(ctx) = pool.peek(&pid) else { continue };
                        if ctx.trace_store.is_invalidated()
                            || !ctx.trace_store.is_complete()
                            || !ctx.graph_pace.is_due()
                        {
                            continue;
                        }
                        let started = Instant::now();
                        let latest = ctx.trace_store.last_change();
                        let builder = Arc::clone(&ctx.graph_builder);
                        match tokio::task::spawn_blocking(move || builder.amend_for(PROJECT_SLICE)).await {
                            Ok(Ok(report)) => {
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
                        let took = started.elapsed();
                        ctx.graph_pace.ran(took, (took < PROJECT_SLICE).then_some(latest));
                    }
                }
                _ = eval_tick.tick(), if eval_state.is_some() => {
                    if let Some((ref matrix_provider, ref backend, ref cfg, ref spend)) = eval_state {
                        for pid in pool.open_project_ids() {
                            if !stop.is_empty() {
                                break;
                            }
                            let Some(ctx) = pool.peek(&pid) else { continue };
                            if ctx.trace_store.is_invalidated() || !ctx.trace_store.is_complete() {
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

/// Moves the older rows of projects, a slice of each in turn, so that a small project does not wait
/// for a large one. The signals, graph, scores and day counts of a project wait for its rows.
async fn move_old_rows(pool: Arc<ProjectStorePool>, mut stop: tokio::sync::watch::Receiver<bool>) {
    loop {
        let mut more = false;
        for pid in pool.open_project_ids() {
            if *stop.borrow() {
                return;
            }
            let Some(ctx) = pool.peek(&pid) else { continue };
            if ctx.trace_store.is_complete() || ctx.trace_store.is_invalidated() {
                continue;
            }
            let config = pool.config().clone();
            let work = move || ctx.move_old_rows(&config, PROJECT_SLICE);
            match tokio::task::spawn_blocking(work).await.map_err(Into::into).flatten() {
                // Its days can be counted now.
                Ok(true) => pool.note_change(&pid),
                Ok(false) => more = true,
                Err(error) => {
                    tracing::warn!(project_id = %pid, ?error, "moving older rows failed");
                }
            }
        }
        if !more {
            tokio::select! {
                _ = stop.changed() => return,
                () = tokio::time::sleep(MOVE_INTERVAL) => {}
            }
        }
    }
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
