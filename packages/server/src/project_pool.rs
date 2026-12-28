use std::{
    collections::HashMap,
    path::PathBuf,
    sync::{
        Arc, Mutex, RwLock, Weak,
        atomic::{AtomicI64, Ordering},
    },
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

use anyhow::Context;
use axum::Router;
use evals::EvalStore;
use graph::{GraphBuilder, GraphStore};
use otel::{IngestConfig, IngestFlusher, IngestQueue};
use signals::{SignalRunner, SignalStore, runner::DEFAULT_WINDOW_DAYS};
use trace_types::OpenFile;

use crate::{graph_service::GraphServer, service::SignalServer, shards::Share};

pub const DEFAULT_GRAPH_WINDOW_DAYS: u32 = 30;
const MAX_OPEN: usize = 16;
/// The least memory with which every query of a large project finishes.
const MIN_PROJECT_BYTES: u64 = 256 * 1024 * 1024;
/// How long an open waits for the last reader of the project's previous instance.
const CLOSE_WAIT: Duration = Duration::from_secs(30);

#[derive(Debug, Clone)]
pub struct ProjectPoolConfig {
    pub data_dir: PathBuf,
    pub max_open: usize,
    /// What the queries of one project may use before they spill to disk.
    pub project_bytes: Option<u64>,
    /// What the one project whose older rows are being moved may use meanwhile.
    pub move_bytes: Option<u64>,
    pub ingest_buffered: bool,
    pub ingest_config: IngestConfig,
    pub signals_window_days: i64,
    pub graph_window_days: u32,
    /// Only these projects open. Another collector writes the files of the others.
    pub share: Share,
}

impl Default for ProjectPoolConfig {
    fn default() -> Self {
        Self {
            data_dir: PathBuf::from("."),
            max_open: MAX_OPEN,
            project_bytes: None,
            move_bytes: None,
            ingest_buffered: true,
            ingest_config: IngestConfig::default(),
            signals_window_days: DEFAULT_WINDOW_DAYS,
            graph_window_days: DEFAULT_GRAPH_WINDOW_DAYS,
            share: Share::ALL,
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
        let graph_window_days = std::env::var("GRAPH_WINDOW_DAYS")
            .ok()
            .and_then(|v| v.trim().parse::<u32>().ok())
            .unwrap_or(DEFAULT_GRAPH_WINDOW_DAYS)
            .max(1);

        Self {
            data_dir,
            ingest_buffered,
            ingest_config: IngestConfig::from_env(),
            signals_window_days,
            graph_window_days,
            ..Self::default()
        }
    }

    /// Gives half of the process's memory to the databases, in equal shares. The rest is for
    /// requests, the workers and what DuckDB does not count.
    pub fn within(mut self, process_bytes: u64) -> Self {
        let databases = process_bytes / 2;
        self.max_open = (databases / MIN_PROJECT_BYTES).clamp(1, MAX_OPEN as u64) as usize;
        let share = databases / self.max_open as u64;
        self.project_bytes = Some(share);
        self.move_bytes = Some(share.max(process_bytes / 4));
        self
    }
}

pub struct ProjectContext {
    pub project_id: String,
    pub db_path: PathBuf,
    pub trace_store: otel::Store,
    pub signal_store: SignalStore,
    pub signal_runner: Arc<SignalRunner>,
    pub signal_pace: Pace,
    pub graph_store: GraphStore,
    pub graph_builder: Arc<GraphBuilder>,
    pub graph_pace: Pace,
    pub eval_store: EvalStore,
    pub ingest_queue: Option<IngestQueue>,
    pub rpc_service: Router,
    flusher: Mutex<Option<IngestFlusher>>,
    last_used_ms: AtomicI64,
}

/// When one worker looks at a project again. It rests three times as long as its last run took,
/// so that it does not read a long, active conversation again and again.
#[derive(Debug, Default)]
pub struct Pace {
    next: Mutex<Option<Instant>>,
    done: AtomicI64,
}

impl Pace {
    pub fn is_due(&self) -> bool {
        let next = self.next.lock().unwrap_or_else(|p| p.into_inner());
        next.is_none_or(|next| Instant::now() >= next)
    }

    /// `done` is the latest change that the run dealt with, when it got through all of them.
    pub fn ran(&self, took: Duration, done: Option<i64>) {
        if let Some(done) = done {
            self.done.store(done, Ordering::Release);
        }
        let mut next = self.next.lock().unwrap_or_else(|p| p.into_inner());
        *next = Some(Instant::now() + took * 3);
    }
}

impl ProjectContext {
    pub fn touch(&self) {
        self.last_used_ms.store(now_ms(), Ordering::Relaxed);
    }

    pub fn last_used_ms(&self) -> i64 {
        self.last_used_ms.load(Ordering::Relaxed)
    }

    /// Moves the rows of an older database into the current layout, for at most `slice`. Returns
    /// whether all are moved. Do it for one project at a time: it borrows memory that belongs to
    /// none.
    pub fn move_old_rows(
        &self,
        config: &ProjectPoolConfig,
        slice: Duration,
    ) -> anyhow::Result<bool> {
        let set_memory = |bytes: Option<u64>| {
            bytes.map_or(Ok(()), |bytes| self.trace_store.set_memory(bytes))
        };
        let move_rows = || -> anyhow::Result<bool> {
            let started = Instant::now();
            let mut steps = otel::Steps::default();
            while self.trace_store.move_old_rows(&mut steps)? {
                if started.elapsed() >= slice {
                    return Ok(false);
                }
            }
            Ok(true)
        };
        set_memory(config.move_bytes)?;
        let moved = move_rows();
        if let Err(error) = set_memory(config.project_bytes) {
            tracing::warn!(project_id = %self.project_id, ?error, "project keeps its larger memory limit");
        }
        if matches!(moved, Ok(true)) {
            tracing::info!(project_id = %self.project_id, "moved the older rows");
        }
        moved
    }

    /// Whether signals or the graph still have to read spans. Nothing does that for a closed
    /// project.
    fn has_work(&self) -> bool {
        let latest = self.trace_store.last_change();
        [&self.signal_pace, &self.graph_pace]
            .iter()
            .any(|pace| pace.done.load(Ordering::Acquire) < latest)
            || !self.trace_store.is_complete()
    }

    fn take_flusher(&self) -> Option<IngestFlusher> {
        self.flusher
            .lock()
            .unwrap_or_else(|p| p.into_inner())
            .take()
    }
}

/// One project's place in the pool, kept while the project itself is closed.
#[derive(Default)]
struct Slot {
    /// Held while the database opens or is deleted. Other projects go on meanwhile.
    gate: Mutex<()>,
    file: Mutex<Weak<OpenFile>>,
}

impl Slot {
    /// A slot that is busy opening its file counts as in use.
    fn in_use(&self) -> bool {
        self.file
            .try_lock()
            .map_or(true, |file| file.strong_count() > 0)
    }

    /// Waits until nothing has a connection to the previous instance, and marks a new one.
    fn reopen(&self) -> anyhow::Result<Arc<OpenFile>> {
        let mut file = self.file.lock().unwrap_or_else(|p| p.into_inner());
        let started = Instant::now();
        while file.strong_count() > 0 {
            if started.elapsed() > CLOSE_WAIT {
                anyhow::bail!("the previous instance of this project database is still in use");
            }
            std::thread::sleep(Duration::from_millis(5));
        }
        let opened = Arc::new(OpenFile);
        *file = Arc::downgrade(&opened);
        Ok(opened)
    }
}

pub struct ProjectStorePool {
    config: ProjectPoolConfig,
    open: RwLock<HashMap<String, Arc<ProjectContext>>>,
    slots: Mutex<HashMap<String, Arc<Slot>>>,
    /// Projects whose spans changed since their days were counted, and when they last did. It
    /// outlives a project's eviction.
    changed: Mutex<HashMap<String, Instant>>,
}

impl ProjectStorePool {
    pub fn new(mut config: ProjectPoolConfig) -> Self {
        config.max_open = config.max_open.max(1);
        Self {
            config,
            open: RwLock::new(HashMap::new()),
            slots: Mutex::default(),
            changed: Mutex::default(),
        }
    }

    pub fn note_change(&self, project_id: &str) {
        let mut changed = self.changed.lock().unwrap_or_else(|p| p.into_inner());
        changed.insert(project_id.to_string(), Instant::now());
    }

    pub fn changed_projects(&self) -> Vec<String> {
        let changed = self.changed.lock().unwrap_or_else(|p| p.into_inner());
        changed.keys().cloned().collect()
    }

    /// A request may still be writing what it noted, so a project counts once more until it has
    /// been quiet for `settle`.
    pub fn note_counted(&self, project_id: &str, settle: Duration) {
        let mut changed = self.changed.lock().unwrap_or_else(|p| p.into_inner());
        if changed
            .get(project_id)
            .is_some_and(|at| at.elapsed() >= settle)
        {
            changed.remove(project_id);
        }
    }

    pub fn config(&self) -> &ProjectPoolConfig {
        &self.config
    }

    pub fn share(&self) -> Share {
        self.config.share
    }

    /// The ID as the pool keeps it, or an error for a project of another collector.
    fn own_id(&self, project_id: &str) -> anyhow::Result<String> {
        let id = controlplane::normalize_uuid(project_id).map_err(|e| anyhow::anyhow!("{e}"))?;
        anyhow::ensure!(
            self.config.share.owns(id),
            "project {id} belongs to another collector"
        );
        Ok(id.to_string())
    }

    /// Lock-free (read-locked) lookup for already-open project contexts.
    pub fn get_cached(&self, project_id: &str) -> Option<Arc<ProjectContext>> {
        let guard = self.open.read().unwrap_or_else(|p| p.into_inner());
        let ctx = guard.get(project_id)?.clone();
        ctx.touch();
        Some(ctx)
    }

    /// An open project, without counting as a use of it.
    pub fn peek(&self, project_id: &str) -> Option<Arc<ProjectContext>> {
        let guard = self.open.read().unwrap_or_else(|p| p.into_inner());
        guard.get(project_id).cloned()
    }

    fn slot(&self, project_id: &str) -> Arc<Slot> {
        let mut slots = self.slots.lock().unwrap_or_else(|p| p.into_inner());
        Arc::clone(slots.entry(project_id.to_string()).or_default())
    }

    /// Whether the project has a database on disk. Opening one creates it.
    pub fn has_database(&self, project_id: &str) -> bool {
        controlplane::project_db_path(&self.config.data_dir, project_id)
            .is_ok_and(|path| path.exists())
    }

    /// Opens or retrieves the unified single-DuckDB context for `project_id`.
    /// All telemetry (`spans`, `metrics`, `logs`), `signals`, and `graph` tables share
    /// `<data_dir>/projects/<PROJECT_ULID>.duckdb` via cloned DuckDB connections.
    pub fn get_or_open(&self, project_id: &str) -> anyhow::Result<Arc<ProjectContext>> {
        let id = self.own_id(project_id)?;

        if let Some(ctx) = self.get_cached(&id) {
            return Ok(ctx);
        }

        let slot = self.slot(&id);
        let _gate = slot.gate.lock().unwrap_or_else(|p| p.into_inner());
        if let Some(ctx) = self.get_cached(&id) {
            return Ok(ctx);
        }
        self.close_idle(self.config.max_open.saturating_sub(1));
        let file = slot.reopen()?;

        let db_path = controlplane::project_db_path(&self.config.data_dir, &id)
            .map_err(|e| anyhow::anyhow!("{e}"))?;
        if let Some(parent) = db_path.parent() {
            std::fs::create_dir_all(parent)
                .with_context(|| format!("creating projects directory {}", parent.display()))?;
        }

        let trace_store = otel::Store::open_within(&db_path, self.config.project_bytes)
            .with_context(|| format!("opening project duckdb {}", db_path.display()))?
            .holding(Arc::clone(&file));
        let read_pool_size = trace_store.read_pool_size();

        let signal_conn = trace_store
            .try_clone_connection()
            .context("cloning duckdb connection for signals")?;
        let signal_store = SignalStore::from_shared_connection(signal_conn, read_pool_size)
            .context("initializing shared signal store")?
            .holding(Arc::clone(&file));

        let graph_conn = trace_store
            .try_clone_connection()
            .context("cloning duckdb connection for graph")?;
        let graph_store = GraphStore::from_shared_connection(graph_conn, read_pool_size)
            .context("initializing shared graph store")?
            .holding(Arc::clone(&file));

        let eval_conn = trace_store
            .try_clone_connection()
            .context("cloning duckdb connection for evals")?;
        let eval_store = EvalStore::from_shared_connection(eval_conn, read_pool_size)
            .context("initializing shared eval store")?
            .holding(file);

        let (ingest_queue, ingest_flusher) = if self.config.ingest_buffered {
            let (queue, flusher) =
                IngestQueue::spawn(trace_store.clone(), self.config.ingest_config.clone());
            (Some(queue), Some(flusher))
        } else {
            (None, None)
        };

        let signal_runner = Arc::new(
            SignalRunner::new(Arc::new(trace_store.clone()), signal_store.clone())
                .with_window_days(self.config.signals_window_days),
        );
        let graph_builder = Arc::new(GraphBuilder::new(
            Arc::new(trace_store.clone()),
            graph_store.clone(),
            self.config.graph_window_days,
        ));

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
            .into_axum_service();
        let rpc_service = Router::new().fallback_service(connect_svc);

        let ctx = Arc::new(ProjectContext {
            project_id: id.clone(),
            db_path: db_path.clone(),
            trace_store,
            signal_store,
            signal_runner,
            signal_pace: Pace::default(),
            graph_store,
            graph_builder,
            graph_pace: Pace::default(),
            eval_store,
            ingest_queue,
            rpc_service,
            flusher: Mutex::new(ingest_flusher),
            last_used_ms: AtomicI64::new(now_ms()),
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
        let id = self.own_id(project_id)?;
        if let Some(ctx) = self.get_cached(&id) {
            return Ok(ctx);
        }
        let pool = Arc::clone(self);
        tokio::task::spawn_blocking(move || pool.get_or_open(&id))
            .await
            .context("project db open task panicked")?
    }

    /// Closes the projects that have been unused the longest until at most `keep` are open, those
    /// without background work first. One that something is using stays, so more can be open for a
    /// moment.
    pub fn close_idle(&self, keep: usize) {
        let mut victims = Vec::new();
        {
            let mut open = self.open.write().unwrap_or_else(|p| p.into_inner());
            while open.len() > keep {
                let idle = open
                    .iter()
                    .filter(|(_, ctx)| Arc::strong_count(ctx) == 1)
                    .min_by_key(|(_, ctx)| (ctx.has_work(), ctx.last_used_ms()))
                    .map(|(id, _)| id.clone());
                let Some(ctx) = idle.and_then(|id| open.remove(&id)) else {
                    break;
                };
                victims.push(ctx);
            }
        }
        for victim in victims {
            tracing::info!(project_id = %victim.project_id, "closing idle project db");
            if let Some(flusher) = victim.take_flusher()
                && let Ok(handle) = tokio::runtime::Handle::try_current()
            {
                handle.spawn(flusher.shutdown());
            }
        }
    }

    pub fn close_surplus(&self) {
        self.close_idle(self.config.max_open);
    }

    /// Evicts a project from the pool, drains its ingest flusher, closes DuckDB handles,
    /// and deletes `<data_dir>/projects/<project_id>.duckdb*` from disk.
    pub async fn evict_and_delete(&self, project_id: &str) -> anyhow::Result<()> {
        let id = self.own_id(project_id)?;
        let db_path = controlplane::project_db_path(&self.config.data_dir, &id)
            .map_err(|e| anyhow::anyhow!("{e}"))?;

        let removed = {
            let mut map = self.open.write().unwrap_or_else(|p| p.into_inner());
            map.remove(&id)
        };

        if let Some(ctx) = removed {
            if let Some(flusher) = ctx.take_flusher() {
                flusher.shutdown().await;
            }
            drop(ctx);
        }

        // Remove the database file and any DuckDB sidecar files (.wal, .tmp).
        let projects_dir = self.config.data_dir.join("projects");
        let prefix = format!("{id}.duckdb");
        let slot = self.slot(&id);
        tokio::task::spawn_blocking(move || -> anyhow::Result<()> {
            let _gate = slot.gate.lock().unwrap_or_else(|p| p.into_inner());
            slot.reopen()?;
            if projects_dir.is_dir() {
                for entry in std::fs::read_dir(&projects_dir)? {
                    let entry = entry?;
                    let name = entry.file_name();
                    let name_str = name.to_string_lossy();
                    if name_str == prefix || name_str.starts_with(&format!("{prefix}.")) {
                        let path = entry.path();
                        if path.is_dir() {
                            let _ = std::fs::remove_dir_all(&path);
                        } else {
                            let _ = std::fs::remove_file(&path);
                        }
                    }
                }
            } else if db_path.exists() {
                let _ = std::fs::remove_file(&db_path);
            }
            Ok(())
        })
        .await
        .context("project db delete task panicked")??;

        tracing::info!(project_id = %id, "evicted and deleted project duckdb files");
        Ok(())
    }

    /// Gracefully drains all open project ingest queues on shutdown.
    pub async fn shutdown_all(&self) {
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

    /// Whether every project file was closed within `wait`.
    pub async fn all_closed(&self, wait: Duration) -> bool {
        let started = Instant::now();
        loop {
            let in_use = {
                let slots = self.slots.lock().unwrap_or_else(|p| p.into_inner());
                slots.values().any(|slot| slot.in_use())
            };
            if !in_use || started.elapsed() >= wait {
                return !in_use;
            }
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
    }

    /// A worker takes the projects one at a time with `peek`: holding all of them would keep every
    /// one open.
    pub fn open_project_ids(&self) -> Vec<String> {
        let guard = self.open.read().unwrap_or_else(|p| p.into_inner());
        guard.keys().cloned().collect()
    }

    pub fn open_projects(&self) -> Vec<Arc<ProjectContext>> {
        let guard = self.open.read().unwrap_or_else(|p| p.into_inner());
        guard.values().cloned().collect()
    }

    /// Closes each project whose database stopped after a fatal error, which DuckDB clears only when
    /// the database opens again, and returns their IDs. Opening one again gives it the writes it
    /// had committed. It probes every open database, so call it off the async workers.
    pub fn close_failed(&self) -> Vec<String> {
        // A probe finds what the other stores of a database ran into.
        let failed: Vec<Arc<ProjectContext>> = self
            .open_projects()
            .into_iter()
            .filter(|ctx| {
                let _ = ctx.trace_store.check_health();
                ctx.trace_store.is_invalidated()
            })
            .collect();
        if failed.is_empty() {
            return Vec::new();
        }
        let closed: Vec<Arc<ProjectContext>> = {
            let mut open = self.open.write().unwrap_or_else(|p| p.into_inner());
            failed
                .into_iter()
                .filter(|ctx| {
                    // It can have been opened again meanwhile.
                    let same = open.get(&ctx.project_id).is_some_and(|now| Arc::ptr_eq(now, ctx));
                    same && open.remove(&ctx.project_id).is_some()
                })
                .collect()
        };
        closed
            .into_iter()
            .map(|ctx| {
                tracing::error!(project_id = %ctx.project_id, "closing a project database after a fatal error");
                if let Some(flusher) = ctx.take_flusher()
                    && let Ok(handle) = tokio::runtime::Handle::try_current()
                {
                    handle.spawn(flusher.shutdown());
                }
                ctx.project_id.clone()
            })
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

#[cfg(test)]
mod tests {
    use super::*;

    fn pool(name: &str, max_open: usize) -> (ProjectStorePool, PathBuf) {
        let data_dir =
            std::env::temp_dir().join(format!("overmind_pool_{name}_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&data_dir);
        let pool = ProjectStorePool::new(ProjectPoolConfig {
            data_dir: data_dir.clone(),
            max_open,
            ingest_buffered: false,
            ..Default::default()
        });
        (pool, data_dir)
    }

    #[test]
    fn a_project_that_is_slow_to_open_does_not_hold_up_another() {
        let (pool, data_dir) = pool("slow", 4);
        let (slow, other) = (
            controlplane::new_project_id(),
            controlplane::new_project_id(),
        );
        let slot = pool.slot(&slow);
        let _opening = slot.gate.lock().unwrap();
        std::thread::scope(|scope| {
            let opened = scope.spawn(|| pool.get_or_open(&other).is_ok());
            assert!(opened.join().unwrap());
        });
        let _ = std::fs::remove_dir_all(data_dir);
    }

    #[test]
    fn a_project_in_use_stays_open_and_never_has_two_instances() {
        let (pool, data_dir) = pool("reopen", 1);
        let (first, second) = (
            controlplane::new_project_id(),
            controlplane::new_project_id(),
        );
        let in_use = pool.get_or_open(&first).unwrap();
        pool.get_or_open(&second).unwrap();
        assert!(pool.peek(&first).is_some());

        // A read can outlive its request, and then only the store knows that the file is open.
        let reading = in_use.trace_store.clone();
        drop(in_use);
        pool.close_idle(0);
        assert!(pool.peek(&first).is_none());
        std::thread::scope(|scope| {
            let reopened = scope.spawn(|| pool.get_or_open(&first).is_ok());
            std::thread::sleep(Duration::from_millis(200));
            assert!(!reopened.is_finished(), "opened a second instance");
            drop(reading);
            assert!(reopened.join().unwrap());
        });
        let _ = std::fs::remove_dir_all(data_dir);
    }

    #[test]
    fn scores_with_long_inputs_move_to_the_current_layout() {
        const ROWS: i64 = 500;
        let data_dir = std::env::temp_dir().join(format!("overmind_pool_scores_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&data_dir);
        let project = controlplane::new_project_id();
        let path = controlplane::project_db_path(&data_dir, &project).unwrap();
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        {
            // A database of the release before: spans in the current layout, whole intents.
            let conn = otel::Store::open(&path).unwrap().try_clone_connection().unwrap();
            conn.execute_batch(&format!(
                "SET memory_limit = '3GB';
                 CREATE TABLE span_evals (
                     span_id VARCHAR PRIMARY KEY, trace_id VARCHAR NOT NULL,
                     version INTEGER NOT NULL DEFAULT 0, intent VARCHAR NOT NULL DEFAULT '',
                     fingerprint VARCHAR NOT NULL DEFAULT '', has_score BOOLEAN NOT NULL DEFAULT FALSE,
                     score DOUBLE, metrics JSON NOT NULL, partial JSON NOT NULL,
                     attempts INTEGER NOT NULL DEFAULT 0, error VARCHAR NOT NULL DEFAULT '',
                     claimed_at_ms BIGINT, updated_at_ms BIGINT NOT NULL);
                 CREATE INDEX span_evals_trace_idx ON span_evals (trace_id);
                 CREATE INDEX span_evals_updated_idx ON span_evals (updated_at_ms);
                 INSERT INTO span_evals
                 SELECT printf('%016x', i), 't' || (i // 4), 1,
                        array_to_string(list_transform(range(4_600), lambda j: md5((i * 7_919 + j)::VARCHAR)), ' '),
                        '', TRUE, 0.5, '{{}}', '{{}}', 1, '', NULL, i
                 FROM range({ROWS}) t(i);
                 DROP TABLE layout; CHECKPOINT;"
            ))
            .unwrap();
        }
        let pool = ProjectStorePool::new(ProjectPoolConfig {
            data_dir: data_dir.clone(),
            ingest_buffered: false,
            project_bytes: Some(64 << 20),
            move_bytes: Some(256 << 20),
            ..Default::default()
        });
        let ctx = pool.get_or_open(&project).unwrap();
        assert!(!ctx.trace_store.is_complete());
        // Reading them needs memory for a block of them, which the move borrows.
        while !ctx.move_old_rows(pool.config(), Duration::from_secs(60)).unwrap() {}
        let last = ctx.eval_store.get_span_eval(&format!("{:016x}", ROWS - 1)).unwrap().unwrap();
        assert_eq!(last.intent.len(), 4_600 * 33 - 1);
        assert_eq!(ctx.eval_store.scored_span_ids().unwrap().len(), ROWS as usize);
        // Afterwards they are read and written within the project's own limit.
        ctx.trace_store.set_memory(64 << 20).unwrap();
        ctx.trace_store.checkpoint().unwrap();
        drop(ctx);
        let _ = std::fs::remove_dir_all(data_dir);
    }

    #[test]
    fn a_span_scored_again_counts_once_in_each_period() {
        let (pool, data_dir) = pool("health", 4);
        let ctx = pool.get_or_open(&controlplane::new_project_id()).unwrap();
        let conn = ctx.trace_store.try_clone_connection().unwrap();
        let scored = |span: &str, at_ms: i64, score: Option<f64>| {
            let number = score.map_or("NULL".into(), |score| score.to_string());
            let check = score.map_or(String::new(), |score| {
                format!("INSERT INTO check_scores VALUES ('{span}', {at_ms}, 'format', {score});")
            });
            conn.execute_batch(&format!(
                "INSERT INTO eval_scores VALUES ('span', '{span}', 't', {number}, '{{}}', {at_ms}); {check}"
            ))
            .unwrap();
        };
        scored("a", 50, Some(1.0));
        scored("a", 110, Some(1.0));
        scored("a", 120, Some(0.0));
        scored("a", 210, Some(0.0));
        scored("a", 220, Some(1.0));
        // Its last scoring gave no number, so its earlier one no longer counts.
        scored("b", 230, Some(0.0));
        scored("b", 240, None);

        let health = ctx.trace_store.capability_health("", 100 * 1_000_000, 200 * 1_000_000).unwrap();
        assert_eq!((health.scored, health.pass_rate), (1, Some(1.0)));
        let [check] = health.metrics.as_slice() else { panic!("one check: {:?}", health.metrics) };
        assert_eq!((check.name.as_str(), check.scored), ("format", 1));
        assert_eq!((check.pass_rate, check.previous_pass_rate), (Some(1.0), Some(0.0)));
        drop((conn, ctx));
        let _ = std::fs::remove_dir_all(data_dir);
    }

    #[test]
    fn a_database_that_failed_opens_again_with_what_it_committed() {
        let (pool, data_dir) = pool("failed", 4);
        let project = controlplane::new_project_id();
        let ctx = pool.get_or_open(&project).unwrap();
        ctx.signal_store
            .upsert_subscription(&signals::SignalSubscription {
                service_name: String::new(),
                signal_type: "high_tokens".into(),
                enabled: false,
                config: serde_json::json!({}),
                updated_at_ms: 1,
            })
            .unwrap();
        ctx.trace_store.mark_invalidated("a checkpoint failed");
        drop(ctx);
        assert_eq!(pool.close_failed(), [project.clone()]);
        let again = pool.get_or_open(&project).unwrap();
        assert!(!again.trace_store.is_invalidated());
        assert_eq!(again.signal_store.list_subscriptions(None).unwrap().len(), 1);
        drop(again);
        let _ = std::fs::remove_dir_all(data_dir);
    }

    #[test]
    fn shares_half_of_the_memory_among_the_open_projects() {
        let config = |gib: u64| ProjectPoolConfig::default().within(gib << 30);
        assert_eq!(config(4).max_open, 8);
        assert_eq!(config(4).project_bytes, Some(256 << 20));
        assert_eq!(config(64).max_open, MAX_OPEN);
        assert_eq!(config(64).project_bytes, Some(2 << 30));
    }
}
