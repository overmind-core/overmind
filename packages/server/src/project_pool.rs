use std::{
    collections::HashMap,
    path::PathBuf,
    sync::{
        Arc, Mutex, RwLock,
        atomic::{AtomicBool, AtomicI64, AtomicU64, Ordering},
    },
    time::{SystemTime, UNIX_EPOCH},
};

use anyhow::Context;
use axum::Router;
use evals::EvalStore;
use graph::{GraphBuilder, GraphStore};
use otel::{IngestConfig, IngestFlusher, IngestQueue};
use signals::{
    SignalRunner, SignalStore,
    runner::{DEFAULT_SPAN_LIMIT as DEFAULT_SIGNALS_SPAN_LIMIT, DEFAULT_WINDOW_DAYS},
};

use crate::{graph_service::GraphServer, service::SignalServer};

pub const DEFAULT_PROJECT_POOL_MAX_OPEN: usize = 16;
pub const DEFAULT_GRAPH_WINDOW_DAYS: u32 = 30;
pub const DEFAULT_GRAPH_SPAN_LIMIT: usize = 100_000;

#[derive(Debug, Clone)]
pub struct ProjectPoolConfig {
    pub data_dir: PathBuf,
    pub max_open: usize,
    pub ingest_buffered: bool,
    pub ingest_config: IngestConfig,
    pub signals_window_days: i64,
    pub signals_span_limit: usize,
    pub graph_window_days: u32,
    pub graph_span_limit: usize,
}

impl Default for ProjectPoolConfig {
    fn default() -> Self {
        Self {
            data_dir: PathBuf::from("."),
            max_open: DEFAULT_PROJECT_POOL_MAX_OPEN,
            ingest_buffered: true,
            ingest_config: IngestConfig::default(),
            signals_window_days: DEFAULT_WINDOW_DAYS,
            signals_span_limit: DEFAULT_SIGNALS_SPAN_LIMIT,
            graph_window_days: DEFAULT_GRAPH_WINDOW_DAYS,
            graph_span_limit: DEFAULT_GRAPH_SPAN_LIMIT,
        }
    }
}

impl ProjectPoolConfig {
    pub fn from_env() -> Self {
        let data_dir = std::env::var("DATA_DIR")
            .ok()
            .map(|v| v.trim().to_string())
            .filter(|v| !v.is_empty())
            .map(PathBuf::from)
            .unwrap_or_else(|| PathBuf::from("."));
        let max_open = std::env::var("PROJECT_POOL_MAX_OPEN")
            .ok()
            .and_then(|v| v.trim().parse::<usize>().ok())
            .unwrap_or(DEFAULT_PROJECT_POOL_MAX_OPEN)
            .max(1);
        let ingest_buffered = std::env::var("OTEL_INGEST_BUFFERED")
            .ok()
            .map(|v| {
                let low = v.trim().to_ascii_lowercase();
                !(low == "0" || low == "false" || low == "off" || low == "no")
            })
            .unwrap_or(true);
        let signals_window_days = std::env::var("SIGNALS_WINDOW_DAYS")
            .ok()
            .and_then(|v| v.trim().parse::<i64>().ok())
            .unwrap_or(DEFAULT_WINDOW_DAYS)
            .max(1);
        let signals_span_limit = std::env::var("SIGNALS_SPAN_LIMIT")
            .ok()
            .and_then(|v| v.trim().parse::<usize>().ok())
            .unwrap_or(DEFAULT_SIGNALS_SPAN_LIMIT)
            .max(1);
        let graph_window_days = std::env::var("GRAPH_WINDOW_DAYS")
            .ok()
            .and_then(|v| v.trim().parse::<u32>().ok())
            .unwrap_or(DEFAULT_GRAPH_WINDOW_DAYS)
            .max(1);
        let graph_span_limit = std::env::var("GRAPH_SPAN_LIMIT")
            .ok()
            .and_then(|v| v.trim().parse::<usize>().ok())
            .unwrap_or(DEFAULT_GRAPH_SPAN_LIMIT)
            .max(1);

        Self {
            data_dir,
            max_open,
            ingest_buffered,
            ingest_config: IngestConfig::from_env(),
            signals_window_days,
            signals_span_limit,
            graph_window_days,
            graph_span_limit,
        }
    }
}

pub struct ProjectContext {
    pub project_id: String,
    pub db_path: PathBuf,
    pub trace_store: otel::Store,
    pub signal_store: SignalStore,
    pub signal_runner: Arc<SignalRunner>,
    pub graph_store: GraphStore,
    pub graph_builder: Arc<GraphBuilder>,
    pub eval_store: EvalStore,
    pub ingest_queue: Option<IngestQueue>,
    pub rpc_service: Router,
    flusher: Mutex<Option<IngestFlusher>>,
    flush_settle_ms: i64,
    last_used_ms: AtomicI64,
    ingest_seq: AtomicU64,
    last_ingested_ms: AtomicI64,
    last_signals_seq: AtomicU64,
    last_graph_seq: AtomicU64,
}

impl ProjectContext {
    pub fn touch(&self) {
        self.last_used_ms.store(now_ms(), Ordering::Relaxed);
    }

    pub fn last_used_ms(&self) -> i64 {
        self.last_used_ms.load(Ordering::Relaxed)
    }

    pub fn mark_ingested(&self) {
        let now = now_ms();
        self.last_used_ms.store(now, Ordering::Relaxed);
        self.last_ingested_ms.store(now, Ordering::Relaxed);
        self.ingest_seq.fetch_add(1, Ordering::Release);
    }

    pub fn signals_needs_run(&self) -> Option<u64> {
        let seq = self.ingest_seq.load(Ordering::Acquire);
        if seq != self.last_signals_seq.load(Ordering::Acquire) {
            Some(seq)
        } else {
            None
        }
    }

    pub fn mark_signals_ran(&self, seq: u64) {
        if self.can_advance_worker_watermark() {
            self.last_signals_seq.store(seq, Ordering::Release);
        }
    }

    pub fn graph_needs_run(&self) -> Option<u64> {
        let seq = self.ingest_seq.load(Ordering::Acquire);
        if seq != self.last_graph_seq.load(Ordering::Acquire) {
            Some(seq)
        } else {
            None
        }
    }

    pub fn mark_graph_ran(&self, seq: u64) {
        if self.can_advance_worker_watermark() {
            self.last_graph_seq.store(seq, Ordering::Release);
        }
    }

    fn can_advance_worker_watermark(&self) -> bool {
        if self.ingest_queue.is_none() {
            return true;
        }
        let last = self.last_ingested_ms.load(Ordering::Relaxed);
        last == 0 || now_ms().saturating_sub(last) >= self.flush_settle_ms
    }

    fn take_flusher(&self) -> Option<IngestFlusher> {
        self.flusher
            .lock()
            .unwrap_or_else(|p| p.into_inner())
            .take()
    }
}

pub struct ProjectStorePool {
    config: ProjectPoolConfig,
    open: RwLock<HashMap<String, Arc<ProjectContext>>>,
    open_gate: tokio::sync::Mutex<()>,
    closed: AtomicBool,
}

impl ProjectStorePool {
    pub fn new(mut config: ProjectPoolConfig) -> Self {
        config.max_open = config.max_open.max(1);
        Self {
            config,
            open: RwLock::new(HashMap::new()),
            open_gate: tokio::sync::Mutex::new(()),
            closed: AtomicBool::new(false),
        }
    }

    pub fn config(&self) -> &ProjectPoolConfig {
        &self.config
    }

    /// Lock-free (read-locked) lookup for already-open project contexts.
    pub fn get_cached(&self, project_id: &str) -> Option<Arc<ProjectContext>> {
        let guard = self.open.read().unwrap_or_else(|p| p.into_inner());
        let ctx = guard.get(project_id)?.clone();
        ctx.touch();
        Some(ctx)
    }

    fn open_context(&self, id: &str) -> anyhow::Result<Arc<ProjectContext>> {
        let id = id.to_string();
        let db_path = controlplane::project_db_path(&self.config.data_dir, &id)
            .map_err(|e| anyhow::anyhow!("{e}"))?;
        if let Some(parent) = db_path.parent() {
            std::fs::create_dir_all(parent)
                .with_context(|| format!("creating projects directory {}", parent.display()))?;
        }

        let trace_store = otel::Store::open(&db_path)
            .with_context(|| format!("opening project duckdb {}", db_path.display()))?;
        let read_pool_size = trace_store.read_pool_size();

        let signal_conn = trace_store
            .try_clone_connection()
            .context("cloning duckdb connection for signals")?;
        let signal_store = SignalStore::from_shared_connection(signal_conn, read_pool_size)
            .context("initializing shared signal store")?;

        let graph_conn = trace_store
            .try_clone_connection()
            .context("cloning duckdb connection for graph")?;
        let graph_store = GraphStore::from_shared_connection(graph_conn, read_pool_size)
            .context("initializing shared graph store")?;

        let eval_conn = trace_store
            .try_clone_connection()
            .context("cloning duckdb connection for evals")?;
        let eval_store = EvalStore::from_shared_connection(eval_conn, read_pool_size)
            .context("initializing shared eval store")?;

        let (ingest_queue, ingest_flusher) = if self.config.ingest_buffered {
            let (queue, flusher) =
                IngestQueue::spawn(trace_store.clone(), self.config.ingest_config.clone());
            (Some(queue), Some(flusher))
        } else {
            (None, None)
        };

        let signal_runner = Arc::new(
            SignalRunner::new(Arc::new(trace_store.clone()), signal_store.clone())
                .with_window_days(self.config.signals_window_days)
                .with_span_limit(self.config.signals_span_limit),
        );
        let graph_builder = Arc::new(
            GraphBuilder::new(
                Arc::new(trace_store.clone()),
                graph_store.clone(),
                self.config.graph_window_days,
            )
            .with_span_limit(self.config.graph_span_limit),
        );

        let connect_svc = connectrpc::Router::new()
            .add_service(Arc::new(otel::service::TraceServer::new(
                trace_store.clone(),
            )))
            .add_service(Arc::new(SignalServer::new(
                signal_store.clone(),
                Arc::clone(&signal_runner),
            )))
            .add_service(Arc::new(GraphServer::new(
                graph_store.clone(),
                Arc::clone(&graph_builder),
            )))
            .with_route_limits(
                "/api.v1.TraceService/PublishTraceImport",
                connectrpc::Limits::default()
                    .with_max_request_body_size(32 * 1024 * 1024)
                    .with_max_message_size(32 * 1024 * 1024),
            )
            .into_axum_service();
        let rpc_service = Router::new().fallback_service(connect_svc);

        let flush_settle_ms = (self.config.ingest_config.flush_interval.as_millis() as i64)
            .saturating_mul(2)
            .max(100);
        let ctx = Arc::new(ProjectContext {
            project_id: id.clone(),
            db_path: db_path.clone(),
            trace_store,
            signal_store,
            signal_runner,
            graph_store,
            graph_builder,
            eval_store,
            ingest_queue,
            rpc_service,
            flusher: Mutex::new(ingest_flusher),
            flush_settle_ms,
            last_used_ms: AtomicI64::new(now_ms()),
            // Start at 1 so newly opened DBs run background workers once on startup.
            ingest_seq: AtomicU64::new(1),
            last_ingested_ms: AtomicI64::new(0),
            last_signals_seq: AtomicU64::new(0),
            last_graph_seq: AtomicU64::new(0),
        });

        self.open
            .write()
            .unwrap_or_else(|p| p.into_inner())
            .insert(id.clone(), Arc::clone(&ctx));

        tracing::info!(
            project_id = %id,
            db_path = %db_path.display(),
            read_pool_size,
            ingest_buffered = self.config.ingest_buffered,
            "opened unified project duckdb"
        );
        Ok(ctx)
    }

    /// Async helper that uses the lock-free cache on hits and `spawn_blocking` on cold opens.
    pub async fn get_or_open_async(
        self: &Arc<Self>,
        project_id: &str,
    ) -> anyhow::Result<Arc<ProjectContext>> {
        if self.closed.load(Ordering::Acquire) {
            anyhow::bail!("Project database pool is shutting down");
        }
        let id = controlplane::normalize_uuid(project_id)
            .map_err(|e| anyhow::anyhow!("{e}"))?
            .to_string();
        if let Some(ctx) = self.get_cached(&id) {
            return Ok(ctx);
        }
        let pool = Arc::clone(self);
        // The lifecycle owner outlives cancellation of the requesting HTTP future.
        tokio::spawn(async move {
            let _gate = pool.open_gate.lock().await;
            if pool.closed.load(Ordering::Acquire) {
                anyhow::bail!("Project database pool is shutting down");
            }
            if let Some(ctx) = pool.get_cached(&id) {
                return Ok(ctx);
            }
            let retired = {
                let mut map = pool.open.write().unwrap_or_else(|p| p.into_inner());
                pool.evict_lru_locked(&mut map, &id)
            };
            for victim in retired {
                if let Some(flusher) = victim.take_flusher() {
                    flusher.shutdown().await;
                }
                drop(victim);
            }
            if pool.open.read().unwrap_or_else(|p| p.into_inner()).len() >= pool.config.max_open {
                anyhow::bail!("All project database slots are active; retry admission");
            }
            let owner = Arc::clone(&pool);
            tokio::task::spawn_blocking(move || owner.open_context(&id))
                .await
                .context("project db open task panicked")?
        })
        .await
        .context("project db lifecycle task panicked")?
    }

    fn evict_lru_locked(
        &self,
        map: &mut HashMap<String, Arc<ProjectContext>>,
        keep_id: &str,
    ) -> Vec<Arc<ProjectContext>> {
        let mut evicted = Vec::new();
        while map.len() >= self.config.max_open {
            let victim_key = map
                .iter()
                // An active context owns this project's sole writer and must not be reopened.
                .filter(|(id, ctx)| id.as_str() != keep_id && Arc::strong_count(ctx) == 1)
                .min_by_key(|(_, ctx)| ctx.last_used_ms())
                .map(|(id, _)| id.clone());

            let Some(key) = victim_key else {
                break;
            };
            if let Some(ctx) = map.remove(&key) {
                evicted.push(ctx);
            }
        }
        evicted
    }

    /// Gracefully drains all open project ingest queues on shutdown.
    pub async fn shutdown_all(&self) {
        self.closed.store(true, Ordering::Release);
        let _gate = self.open_gate.lock().await;
        let all: Vec<Arc<ProjectContext>> = {
            let mut map = self.open.write().unwrap_or_else(|p| p.into_inner());
            map.drain().map(|(_, v)| v).collect()
        };
        for ctx in all {
            if let Some(flusher) = ctx.take_flusher() {
                flusher.shutdown().await;
            }
        }
    }

    /// Returns snapshots of all currently open project contexts for background workers.
    pub fn open_projects(&self) -> Vec<Arc<ProjectContext>> {
        let guard = self.open.read().unwrap_or_else(|p| p.into_inner());
        guard.values().cloned().collect()
    }

    pub fn open_project_ids(&self) -> Vec<String> {
        self.open
            .read()
            .unwrap_or_else(|p| p.into_inner())
            .keys()
            .cloned()
            .collect()
    }

    /// Probes all currently open project DuckDB instances. Returns an error if any
    /// project database is fatally invalidated or fails a lightweight `SELECT 1` check.
    pub fn check_health(&self) -> Result<(), String> {
        let open = self.open_projects();
        for ctx in &open {
            if ctx.trace_store.is_invalidated() {
                return Err(format!(
                    "project {} duckdb database is fatally invalidated",
                    ctx.project_id
                ));
            }
        }
        for ctx in &open {
            if let Err(err) = ctx.trace_store.check_health() {
                return Err(format!(
                    "project {} duckdb health probe failed: {err}",
                    ctx.project_id
                ));
            }
        }
        Ok(())
    }
}

fn now_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or_default()
}
