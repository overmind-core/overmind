//! Moves the trace files of earlier releases, one DuckDB file for each project, into the store: the
//! last days of every project first, and then the rest of one after the other, newest first.
//!
//! The files are only read, so the release before can still use them. Nothing remembers how far a
//! move came: each run goes through the whole file and loads the rows that the store lacks, so one
//! that stopped anywhere starts again and ends the same.

use std::{
    cell::Cell,
    collections::{BTreeMap, BTreeSet, HashMap, VecDeque, hash_map::DefaultHasher},
    hash::{Hash, Hasher},
    io::ErrorKind,
    ops::Range,
    path::{Path, PathBuf},
    sync::{Arc, Mutex, MutexGuard},
    time::{Duration, Instant, UNIX_EPOCH},
};

use anyhow::{Context, Result};
use controlplane::signals::without_nul;
use duckdb::{AccessMode, Config, Connection, Row, params, params_from_iter, types::FromSql};
use otel::{Batch, Lake, Position};
use serde_json::{Map, Value, json};
use sqlx::{Connection as _, PgConnection, PgPool};
use tokio::task::{JoinHandle, JoinSet, spawn_blocking};
use trace_types::{LogEntry, MetricPoint, ScoreRecord, SpanRecord, SpanUsage};
use uuid::Uuid;

/// A collector of an earlier release holds this Postgres lock while it runs: alone, or shared
/// together with some of the slots, each alone.
const LEASE_KEY: i64 = 0x4F56_4D44;
const LEASE_SLOTS: i64 = 16;
const PING_EVERY: Duration = Duration::from_secs(5);
const PING_TIMEOUT: Duration = Duration::from_secs(10);
const LOOK_EVERY: Duration = Duration::from_millis(250);
/// Rows of an older layout that are read together. Nobody knows their size before.
const WHOLE_ROWS: usize = 256;
/// How long one step reads such rows alone, when they are too wide to be read together.
const ONE_BY_ONE: Duration = Duration::from_secs(3);
/// Of each trace in the sample.
const SAMPLE_SPANS: usize = 20;
/// Signals that go to Postgres together.
const SIGNALS: usize = 500;
/// A move that fails this often in a row needs a person. With the rests between, that takes longer
/// than a restart of the database or a deploy.
const ATTEMPTS: u32 = 8;

/// Sizes and waits. Tests have smaller ones.
#[derive(Debug, Clone, Copy)]
pub struct Limits {
    /// What one commit loads. A larger span travels alone.
    pub chunk_rows: usize,
    pub chunk_bytes: usize,
    /// For the queries on an old file, beside what the store may use.
    pub memory_bytes: usize,
    /// Random traces whose first spans are compared whole at the end.
    pub sample_traces: usize,
    /// An earlier collector that is silent this long is gone. RDS Proxy can keep the session of a
    /// dead task, and its locks, for minutes.
    pub silent: Duration,
    /// How long the first requests of a project wait for its last days.
    pub request: Duration,
    /// After the first failure of a project. It doubles with each one.
    pub rest: Duration,
}

impl Default for Limits {
    fn default() -> Self {
        Self {
            chunk_rows: 4_096,
            chunk_bytes: 16 << 20,
            memory_bytes: 512 << 20,
            sample_traces: 10,
            silent: Duration::from_secs(30),
            request: Duration::from_secs(5),
            rest: Duration::from_secs(5),
        }
    }
}

/// What one [`OldFiles::step`] did.
#[derive(Debug, Default, Clone, Copy, PartialEq, Eq)]
pub struct Step {
    /// The project whose file is moved now.
    pub project: Option<Uuid>,
    /// Whether there is more to do at once.
    pub worked: bool,
}

struct OldFile {
    path: PathBuf,
    bytes: u64,
    /// Sizes and times of the file and its log. They change with every write.
    stamp: String,
    failures: u32,
    rests_until: Option<Instant>,
}

#[derive(Clone)]
pub struct OldFiles {
    pub limits: Limits,
    /// Names this collector as the one that moves a project.
    me: Uuid,
    folder: PathBuf,
    pool: PgPool,
    lake: Lake,
    /// The projects that are not moved, as far as this process knows.
    waiting: Arc<Mutex<HashMap<Uuid, OldFile>>>,
    /// The session that keeps collectors of earlier releases out.
    lease: Arc<tokio::sync::Mutex<JoinSet<()>>>,
    busy: Arc<tokio::sync::Mutex<Option<Busy>>>,
}

/// What this collector does now.
enum Busy {
    Moving(Moving),
    /// A comparison takes longer than a load, so it runs beside them. It gives what differs.
    Comparing(Uuid, JoinHandle<Result<String>>),
}

impl OldFiles {
    pub async fn open(data_dir: PathBuf, pool: PgPool, lake: Lake) -> Result<Self> {
        let files = Self {
            limits: Limits::default(),
            me: Uuid::new_v4(),
            folder: data_dir.join("projects"),
            pool,
            lake,
            waiting: Arc::default(),
            lease: Arc::default(),
            busy: Arc::default(),
        };
        files.list().await?;
        Ok(files)
    }

    fn waiting(&self) -> MutexGuard<'_, HashMap<Uuid, OldFile>> {
        self.waiting.lock().unwrap_or_else(|poisoned| poisoned.into_inner())
    }

    /// Finds the files that are not moved, or that changed since. A deleted project leaves its
    /// file behind, and that one stays where it is. An error stays until the file changes or the
    /// move succeeds.
    async fn list(&self) -> Result<()> {
        let folder = self.folder.clone();
        let mut files = spawn_blocking(move || files_in(&folder)).await??;
        let (projects, stamps): (Vec<Uuid>, Vec<String>) =
            files.iter().map(|(project, file)| (*project, file.stamp.clone())).unzip();
        sqlx::query(
            "UPDATE overbae_tracemove move
             SET recent_at = NULL, moved_at = NULL, wanted_at = NULL, error = ''
             FROM unnest($1::uuid[], $2::text[]) AS file(project_id, stamp)
             WHERE move.project_id = file.project_id AND move.report ->> 'file' <> file.stamp",
        )
        .bind(&projects)
        .bind(stamps)
        .execute(&self.pool)
        .await?;
        let waiting: Vec<Uuid> = sqlx::query_scalar(
            "SELECT id FROM overbae_project WHERE id = ANY($1) AND id NOT IN (
                 SELECT project_id FROM overbae_tracemove WHERE moved_at IS NOT NULL)",
        )
        .bind(&projects)
        .fetch_all(&self.pool)
        .await?;
        files.retain(|project, _| waiting.contains(project));
        *self.waiting() = files;
        Ok(())
    }

    /// Returns once no collector of an earlier release runs. Several new collectors can wait at
    /// the same time, and one that already moves files does not hold up another new one.
    pub async fn wait_for_old_collectors(&self) -> Result<()> {
        let folder = self.folder.clone();
        if spawn_blocking(move || files_in(&folder)).await??.is_empty() {
            return Ok(());
        }
        while !self.keep_old_collectors_out().await? {
            tokio::time::sleep(Duration::from_secs(1)).await;
        }
        Ok(())
    }

    /// Takes every lock that a collector of an earlier release needs, and keeps them. They are
    /// shared, so new collectors hold them together. Returns false while an earlier one runs.
    async fn keep_old_collectors_out(&self) -> Result<bool> {
        let mut lease = self.lease.lock().await;
        while lease.try_join_next().is_some() {}
        if !lease.is_empty() {
            return Ok(true);
        }
        let slots = (0..LEASE_SLOTS).map(|slot| ((LEASE_KEY & 0x7fff_ffff) << 32) | slot);
        let keys: Vec<i64> = std::iter::once(LEASE_KEY).chain(slots).collect();
        let mut session = self.pool.acquire().await?.detach();
        let alone: bool = sqlx::query_scalar(
            "SELECT bool_and(pg_try_advisory_lock_shared(key)) FROM unnest($1::bigint[]) key",
        )
        .bind(&keys)
        .fetch_one(&mut session)
        .await?;
        if !alone {
            sqlx::query("SELECT pg_advisory_unlock_all()").execute(&mut session).await?;
            let ended = sqlx::query(
                "SELECT pg_terminate_backend(silent.pid)
                 FROM (
                     SELECT DISTINCT a.pid
                     FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid
                     WHERE l.locktype = 'advisory' AND l.granted AND l.objsubid = 1
                       AND l.mode = 'ExclusiveLock'
                       AND l.database =
                           (SELECT oid FROM pg_database WHERE datname = current_database())
                       AND ((l.classid::bigint << 32) | l.objid::bigint) = ANY($1)
                       AND a.state = 'idle'
                       AND a.state_change < clock_timestamp() - make_interval(secs => $2)
                 ) silent",
            )
            .bind(&keys)
            .bind(self.limits.silent.as_secs_f64())
            .execute(&mut session)
            .await?;
            if ended.rows_affected() > 0 {
                tracing::warn!("ended the session of a collector that stopped without a goodbye");
            }
            session.close().await?;
            return Ok(false);
        }
        // Until now an earlier collector could write to the files, or make new ones.
        self.list().await?;
        lease.spawn(stay_heard(session));
        Ok(true)
    }

    /// Whether the project has older telemetry that this process does not know to be moved.
    pub fn waits(&self, project: Uuid) -> bool {
        self.waiting().contains_key(&project)
    }

    /// Whether the store holds all older telemetry of the project, and whether its move failed.
    pub async fn is_moved(&self, project: Uuid) -> Result<(bool, bool)> {
        if !self.waits(project) {
            return Ok((true, false));
        }
        let state: Option<(bool, bool)> = sqlx::query_as(
            "SELECT moved_at IS NOT NULL, error <> '' FROM overbae_tracemove WHERE project_id = $1",
        )
        .bind(project)
        .fetch_optional(&self.pool)
        .await?;
        if matches!(state, Some((true, _))) {
            self.waiting().remove(&project);
        }
        Ok(state.unwrap_or_default())
    }

    /// Call it first in every request that reads telemetry. It puts a project that is not moved
    /// first in line. The first requests wait for its last days, but for a short time only.
    pub async fn ensure_moved(&self, project: Uuid) -> Result<()> {
        if self.is_moved(project).await? != (false, false) {
            return Ok(());
        }
        sqlx::query(
            "INSERT INTO overbae_tracemove AS move (project_id, wanted_at) VALUES ($1, now())
             ON CONFLICT (project_id) DO UPDATE SET wanted_at = now() WHERE move.wanted_at IS NULL",
        )
        .bind(project)
        .execute(&self.pool)
        .await?;
        let waits = "SELECT recent_at IS NULL AND error = ''
                 AND wanted_at > now() - make_interval(secs => $2)
             FROM overbae_tracemove WHERE project_id = $1";
        while sqlx::query_scalar(waits)
            .bind(project)
            .bind(self.limits.request.as_secs_f64())
            .fetch_one(&self.pool)
            .await?
        {
            tokio::time::sleep(LOOK_EVERY).await;
        }
        Ok(())
    }

    /// Those of the projects whose last days are still to come.
    pub async fn behind(&self, mut projects: Vec<Uuid>) -> Result<Vec<Uuid>> {
        projects.retain(|project| self.waiting().contains_key(project));
        if projects.is_empty() {
            return Ok(projects);
        }
        let behind = sqlx::query_scalar(
            "SELECT project FROM unnest($1::uuid[]) project WHERE project NOT IN (
                 SELECT project_id FROM overbae_tracemove WHERE recent_at IS NOT NULL OR error <> '')",
        );
        Ok(behind.bind(projects).fetch_all(&self.pool).await?)
    }

    /// Moves the next rows as one commit after `at`. Only the task that loads calls it, between two
    /// loads. An error means that nobody knows where the store is then. A file that cannot be moved
    /// is no error: it rests for a while, and the others go on.
    pub async fn step(&self, at: Position) -> Result<(Position, Step)> {
        let mut busy = self.busy.lock().await;
        if let Some(Busy::Comparing(project, task)) = &mut *busy {
            if !task.is_finished() {
                return Ok((at, Step::default()));
            }
            let (project, compared) = (*project, task.await.map_err(Into::into).flatten());
            *busy = None;
            let project = self.compared(project, compared).await?;
            return Ok((at, Step { project, worked: true }));
        }
        if self.waiting().is_empty() || !self.keep_old_collectors_out().await? {
            return Ok((at, Step::default()));
        }
        let Some(next) = self.next().await? else {
            return Ok((at, Step::default()));
        };
        let (project, is_recent) = (next.project, next.is_recent);
        // What it knows about the store holds only while no other collector moves the project.
        let current = busy.take().and_then(|busy| match busy {
            Busy::Moving(moving)
                if moving.project == project
                    && moving.stamp == next.stamp
                    && next.mover == Some(self.me) =>
            {
                Some(moving)
            }
            _ => None,
        });
        if current.is_none() {
            self.begin(&next).await?;
        }
        let (lake, limits) = (self.lake.clone(), self.limits);
        let chunk = spawn_blocking(move || move_chunk(lake, limits, at, next, current)).await;
        let (at, read) = match chunk.map_err(Into::into).flatten() {
            Ok(chunk) => chunk,
            Err(error) => {
                self.failed(project, &error).await?;
                return Err(error);
            }
        };
        let moved = match read {
            Ok((mut moving, loaded)) => {
                self.note(&mut moving, is_recent).await.map(|()| (moving, loaded))
            }
            Err(error) => Err(error),
        };
        match moved {
            Ok((moving, loaded)) => {
                // A new run passes the rows that are there already, so they are no progress.
                if loaded && let Some(file) = self.waiting().get_mut(&project) {
                    file.failures = 0;
                }
                *busy = Some(if moving.parts.is_empty() {
                    let files = self.clone();
                    let task = tokio::spawn(async move { files.finish(moving).await });
                    Busy::Comparing(project, task)
                } else {
                    Busy::Moving(moving)
                });
            }
            Err(error) => self.failed(project, &error).await?,
        }
        Ok((at, Step { project: None, worked: true }))
    }

    /// Returns the project when it is moved.
    async fn compared(&self, project: Uuid, different: Result<String>) -> Result<Option<Uuid>> {
        match different {
            Ok(different) if different.is_empty() => {
                self.waiting().remove(&project);
                tracing::info!(project_id = %project, "moved the older traces");
                return Ok(Some(project));
            }
            Ok(different) => self.give_up(project, &different).await?,
            Err(error) => self.failed(project, &error).await?,
        }
        Ok(None)
    }

    /// The last days of every project come before the rest of any. Then projects that someone
    /// waits for come first, and small ones, so that a large project does not hold up the others.
    async fn next(&self) -> Result<Option<Next>> {
        let now = Instant::now();
        let ready: Vec<Uuid> = self
            .waiting()
            .iter()
            .filter(|(_, file)| file.failures < ATTEMPTS)
            .filter(|(_, file)| file.rests_until.is_none_or(|until| until <= now))
            .map(|(project, _)| *project)
            .collect();
        let rows: Vec<(Uuid, bool, bool, bool, Option<Uuid>)> = sqlx::query_as(
            "SELECT id, moved_at IS NOT NULL, recent_at IS NOT NULL, wanted_at IS NOT NULL,
                 (report ->> 'mover')::uuid
             FROM overbae_project LEFT JOIN overbae_tracemove ON project_id = id
             WHERE id = ANY($1)",
        )
        .bind(ready)
        .fetch_all(&self.pool)
        .await?;
        let mut waiting = self.waiting();
        // Another collector moved these. A second move would bring back what was deleted since.
        for (project, ..) in rows.iter().filter(|(_, is_moved, ..)| *is_moved) {
            waiting.remove(project);
        }
        let first = rows
            .into_iter()
            .filter_map(|(project, _, is_recent, wanted, mover)| {
                Some((waiting.get(&project)?, is_recent, wanted, project, mover))
            })
            .min_by_key(|(file, is_recent, wanted, project, _)| {
                (*is_recent, !wanted, file.bytes, *project)
            });
        Ok(first.map(|(file, is_recent, _, project, mover)| Next {
            project,
            path: file.path.clone(),
            stamp: file.stamp.clone(),
            is_recent,
            mover,
        }))
    }

    /// Notes that this collector moves the project from now on.
    async fn begin(&self, next: &Next) -> Result<()> {
        sqlx::query(
            "INSERT INTO overbae_tracemove (project_id, report) VALUES ($1, $2)
             ON CONFLICT (project_id) DO UPDATE SET report = excluded.report",
        )
        .bind(next.project)
        .bind(json!({ "mover": self.me, "file": next.stamp }))
        .execute(&self.pool)
        .await?;
        Ok(())
    }

    /// Writes the signals of a chunk, and notes once that the last days are there.
    async fn note(&self, moving: &mut Moving, is_recent: bool) -> Result<()> {
        let project = moving.project;
        for (table, rows) in std::mem::take(&mut moving.signals) {
            for page in rows.chunks(SIGNALS) {
                let stored = match table {
                    "signal_events" => self.move_signals(project, page).await?,
                    _ => self.move_subscriptions(project, page).await?,
                };
                let (old, new) = moving.counts.entry(table).or_default();
                (*old, *new) = (*old + page.len() as i64, *new + stored);
            }
        }
        if !is_recent && moving.parts.iter().all(|part| !part.is_recent) {
            sqlx::query("UPDATE overbae_tracemove SET recent_at = now() WHERE project_id = $1")
                .bind(project)
                .execute(&self.pool)
                .await?;
        }
        Ok(())
    }

    async fn failed(&self, project: Uuid, error: &anyhow::Error) -> Result<()> {
        let failures = self.waiting().get_mut(&project).map_or(ATTEMPTS, |file| {
            file.rests_until = Some(Instant::now() + self.limits.rest * 2_u32.pow(file.failures));
            file.failures += 1;
            file.failures
        });
        if failures >= ATTEMPTS {
            return self.give_up(project, &format!("{error:#}")).await;
        }
        tracing::warn!(
            project_id = %project, failures, ?error,
            "moving the older traces failed; it is tried again"
        );
        Ok(())
    }

    /// The next start of a collector tries it again.
    async fn give_up(&self, project: Uuid, why: &str) -> Result<()> {
        if let Some(file) = self.waiting().get_mut(&project) {
            file.failures = ATTEMPTS;
        }
        tracing::error!(
            project_id = %project, error = why,
            "the older traces of a project cannot be moved"
        );
        sqlx::query("UPDATE overbae_tracemove SET error = $2 WHERE project_id = $1")
            .bind(project)
            .bind(without_nul(why.into()).as_str())
            .execute(&self.pool)
            .await?;
        Ok(())
    }

    /// Compares both sides and keeps the report. Returns what differs.
    async fn finish(&self, moving: Moving) -> Result<String> {
        let project = moving.project;
        let report = spawn_blocking(move || moving.compare()).await??;
        let different: Vec<String> = report["old"]
            .as_object()
            .into_iter()
            .flatten()
            .filter(|(name, old)| report["new"][name.as_str()] != **old)
            .map(|(name, old)| {
                let new = &report["new"][name.as_str()];
                format!("{name}: {old} in the file, {new} in the store")
            })
            .collect();
        let different = different.join("; ");
        sqlx::query(
            "UPDATE overbae_tracemove
             SET report = $2, error = $3, moved_at = CASE WHEN $3 = '' THEN now() END
             WHERE project_id = $1",
        )
        .bind(project)
        .bind(report)
        .bind(&different)
        .execute(&self.pool)
        .await?;
        Ok(different)
    }

    /// Returns how many of the events Postgres has then. One that is there already stays, and
    /// counts as seen when either copy is.
    async fn move_signals(&self, project: Uuid, events: &[Value]) -> Result<i64> {
        sqlx::query(
            "INSERT INTO overbae_tracesignal AS stored (id, project_id, signal_type, severity,
                 service_name, message, details, trace_id, conversation_id, dedupe_key,
                 occurred_at_ms, seen_at_ms)
             SELECT CASE WHEN id LIKE 'sig_%' THEN gen_random_uuid() ELSE id::uuid END, $1,
                 signal_type, severity, service_name, message, details, trace_id,
                 conversation_id, dedupe_key, occurred_at_ms, seen_at_ms
             FROM jsonb_to_recordset($2) AS event(id text, signal_type text, severity text,
                 service_name text, message text, details jsonb, trace_id text,
                 conversation_id text, dedupe_key text, occurred_at_ms bigint, seen_at_ms bigint)
             ON CONFLICT (project_id, dedupe_key) DO UPDATE
             SET seen_at_ms = COALESCE(stored.seen_at_ms, excluded.seen_at_ms)",
        )
        .bind(project)
        .bind(Value::from(events))
        .execute(&self.pool)
        .await?;
        let keys: Vec<&str> =
            events.iter().filter_map(|event| event["dedupe_key"].as_str()).collect();
        Ok(sqlx::query_scalar(
            "SELECT count(*) FROM overbae_tracesignal
             WHERE project_id = $1 AND dedupe_key = ANY($2)",
        )
        .bind(project)
        .bind(keys)
        .fetch_one(&self.pool)
        .await?)
    }

    /// Returns how many of the choices Postgres has then. The later choice counts.
    async fn move_subscriptions(&self, project: Uuid, choices: &[Value]) -> Result<i64> {
        const CHOICES: &str = "jsonb_to_recordset($2) AS choice(service_name text,
            signal_type text, enabled boolean, config jsonb, updated_at_ms bigint)";
        sqlx::query(&format!(
            "INSERT INTO overbae_signalsetting AS stored
                 (project_id, service_name, signal_type, enabled, config, updated_at_ms)
             SELECT $1, * FROM {CHOICES}
             ON CONFLICT (project_id, service_name, signal_type) DO UPDATE
             SET enabled = excluded.enabled, config = excluded.config,
                 updated_at_ms = excluded.updated_at_ms
             WHERE stored.updated_at_ms < excluded.updated_at_ms"
        ))
        .bind(project)
        .bind(Value::from(choices))
        .execute(&self.pool)
        .await?;
        Ok(sqlx::query_scalar(&format!(
            "SELECT count(*) FROM {CHOICES} JOIN overbae_signalsetting stored
                 USING (service_name, signal_type)
             WHERE stored.project_id = $1 AND stored.updated_at_ms >= choice.updated_at_ms"
        ))
        .bind(project)
        .bind(Value::from(choices))
        .fetch_one(&self.pool)
        .await?)
    }
}

/// Pings, because a waiting collector of an earlier release ends a session that is silent.
async fn stay_heard(mut session: PgConnection) {
    loop {
        let ping = sqlx::query("SELECT 1").execute(&mut session);
        if !matches!(tokio::time::timeout(PING_TIMEOUT, ping).await, Ok(Ok(_))) {
            tracing::warn!("lost the locks that keep earlier collectors out");
            return;
        }
        tokio::time::sleep(PING_EVERY).await;
    }
}

fn files_in(folder: &Path) -> Result<HashMap<Uuid, OldFile>> {
    let mut files = HashMap::new();
    let entries = match std::fs::read_dir(folder) {
        Err(error) if error.kind() == ErrorKind::NotFound => return Ok(files),
        entries => entries?,
    };
    for entry in entries {
        let path = entry?.path();
        let name = path.file_name().and_then(|name| name.to_str()).unwrap_or_default();
        let Some(project) = name.strip_suffix(".duckdb").and_then(|id| id.parse().ok()) else {
            continue;
        };
        let (mut bytes, mut stamp) = (0, String::new());
        for part in [path.clone(), path.with_extension("duckdb.wal")] {
            let found = match std::fs::metadata(part) {
                Err(error) if error.kind() == ErrorKind::NotFound => continue,
                found => found?,
            };
            bytes += found.len();
            let changed = found.modified()?.duration_since(UNIX_EPOCH)?.as_nanos();
            stamp += &format!("{} bytes at {changed} ", found.len());
        }
        files.insert(project, OldFile { path, bytes, stamp, failures: 0, rests_until: None });
    }
    Ok(files)
}

/// The project that moves now, and the collector that moved it last.
struct Next {
    project: Uuid,
    path: PathBuf,
    stamp: String,
    /// Whether its last days are in the store.
    is_recent: bool,
    mover: Option<Uuid>,
}

/// Loads the next rows of a project in one commit, and says whether there were any that the store
/// lacked. The outer error comes from the store, the inner one from the file.
fn move_chunk(
    lake: Lake,
    limits: Limits,
    mut at: Position,
    next: Next,
    current: Option<Moving>,
) -> Result<(Position, Result<(Moving, bool)>)> {
    let read = || {
        let mut moving = current.map_or_else(|| Moving::open(next, lake.clone(), limits), Ok)?;
        let batch = moving.read()?;
        anyhow::Ok((moving, batch))
    };
    let (moving, batch) = match read() {
        Ok(read) => read,
        Err(error) => return Ok((at, Err(error))),
    };
    let Batch { spans, scores, logs, metrics } = &batch;
    let loads = spans.len() + scores.len() + logs.len() + metrics.len() > 0;
    if loads {
        lake.load(&mut at, &batch, &[])?;
    }
    Ok((at, Ok((moving, loads))))
}

#[derive(Clone, Copy)]
enum Rows {
    Spans,
    Scores,
    Logs,
    MetricPoints,
    Signals,
}

/// The tables in the order in which their rows move, first the recent ones of all. Signals go to
/// Postgres, all of them with the recent rows: who looks for new ones has to know the old ones and
/// what a customer turned off. The release before was still converting the rows of an older layout
/// in some files. Those are in the `old_` tables, with whole texts.
const TABLES: [(&str, Rows); 8] = [
    ("spans", Rows::Spans),
    ("old_spans", Rows::Spans),
    ("scores", Rows::Scores),
    ("logs", Rows::Logs),
    ("old_logs", Rows::Logs),
    ("metric_points", Rows::MetricPoints),
    ("signal_subscriptions", Rows::Signals),
    ("signal_events", Rows::Signals),
];

/// Tables that the file of an older layout lacks, or one whose conversion just began, with the
/// columns that the move reads.
const LATER_TABLES: [(&str, &str); 10] = [
    ("texts", "0::BIGINT AS id, 0 AS part, '' AS body"),
    ("old_rows", "'' AS name, 0::BIGINT AS moved_from"),
    ("spans", "* FROM old_spans"),
    ("old_spans", "* FROM spans"),
    ("logs", "* FROM old_logs"),
    ("old_logs", "* FROM logs"),
    (
        "eval_scores",
        "'' AS source_type, '' AS source_id, '' AS trace_id, 0.0::DOUBLE AS score,
         '{}' AS metrics, 0::BIGINT AS created_at_ms",
    ),
    (
        "span_evals",
        "'' AS span_id, '' AS trace_id, '' AS fingerprint, FALSE AS has_score,
         0::BIGINT AS updated_at_ms",
    ),
    ("old_span_evals", "* FROM span_evals"),
    (
        "trajectory_evals",
        "'' AS trace_id, 0 AS span_count, FALSE AS has_trajectory, FALSE AS passed,
         0::BIGINT AS updated_at_ms",
    ),
];

/// Each of the tables `newest`, `scored` and `lines` has its rows in the order in which they move, so
/// the row number is the place of a row in that order. `newest` has the latest copy of each span:
/// early releases stored one again when it arrived again. `scored` has the final scores, each with
/// the rest of the state that was saved with it. `lines` has the logs and the metric points.
const VIEWS: &str = "
SET VARIABLE since = epoch_ms(now()) - 7 * 86400000;
-- A trace moves as a whole.
CREATE TEMP TABLE recent AS
SELECT trace_id FROM spans WHERE received_at_ms >= getvariable('since')
UNION SELECT trace_id FROM old_spans WHERE received_at_ms >= getvariable('since')
UNION SELECT trace_id FROM eval_scores WHERE created_at_ms >= getvariable('since');

CREATE TEMP TABLE newest AS
SELECT *, trace_id IN (FROM recent) AS is_recent FROM (
    SELECT 'spans' AS source, rowid AS row, trace_id, span_id, start_time_ns, end_time_ns,
        status_code, received_at_ms, total_tokens, cache_read_tokens, cost
    FROM spans
    UNION ALL
    SELECT 'old_spans', rowid, trace_id, span_id, start_time_ns, end_time_ns,
        status_code, received_at_ms, total_tokens, cache_read_tokens, cost
    FROM old_spans
    -- The rows from there on are converted.
    WHERE rowid < ALL (SELECT moved_from FROM old_rows WHERE name = 'spans')
)
QUALIFY row_number() OVER (PARTITION BY trace_id, span_id
    ORDER BY received_at_ms DESC, source DESC, row DESC) = 1
ORDER BY source, is_recent DESC, received_at_ms DESC, row DESC;

CREATE TEMP TABLE scored AS
WITH state AS (
    SELECT span_id, trace_id, fingerprint, has_score, updated_at_ms FROM span_evals
    UNION ALL
    SELECT span_id, trace_id, fingerprint, has_score, updated_at_ms FROM old_span_evals
    WHERE span_id NOT IN (SELECT span_id FROM span_evals)
), score AS (
    SELECT e.rowid AS row, e.trace_id, CASE WHEN source_type = 'span' THEN source_id END AS span_id,
        e.score, t.passed, COALESCE(s.fingerprint, '') AS fingerprint, t.span_count, created_at_ms
    FROM eval_scores e
    LEFT JOIN state s ON source_type = 'span' AND s.span_id = source_id AND s.has_score
        AND s.updated_at_ms = created_at_ms
    LEFT JOIN trajectory_evals t ON source_type = 'trajectory' AND t.trace_id = source_id
        AND t.has_trajectory AND t.updated_at_ms = created_at_ms
    UNION ALL
    -- A span that changed after its score has none until it is scored again.
    SELECT NULL, trace_id, span_id, NULL, NULL, 'changed', NULL, updated_at_ms + 1
    FROM state
    WHERE NOT has_score
        AND span_id IN (SELECT source_id FROM eval_scores WHERE source_type = 'span')
)
SELECT *, trace_id IN (FROM recent) AS is_recent FROM score
ORDER BY is_recent DESC, created_at_ms DESC, row DESC;

CREATE TEMP TABLE lines AS
SELECT *, received_at_ms >= getvariable('since') AS is_recent FROM (
    SELECT 'logs' AS source, rowid AS row, received_at_ms FROM logs
    UNION ALL
    SELECT 'old_logs', rowid, received_at_ms FROM old_logs
    WHERE rowid < ALL (SELECT moved_from FROM old_rows WHERE name = 'logs')
    UNION ALL
    SELECT 'metric_points', rowid, received_at_ms FROM metric_points
)
ORDER BY source, received_at_ms DESC, row DESC;

CREATE TEMP VIEW every_scores AS
SELECT s.*, s.rowid AS place, COALESCE(e.metrics, '{}') AS metrics
FROM scored s LEFT JOIN eval_scores e ON e.rowid = s.row;
CREATE TEMP VIEW every_logs AS SELECT t.*, l.rowid AS place
FROM lines l JOIN logs t ON t.rowid = l.row WHERE l.source = 'logs';
CREATE TEMP VIEW every_old_logs AS SELECT t.*, l.rowid AS place
FROM lines l JOIN old_logs t ON t.rowid = l.row WHERE l.source = 'old_logs';
CREATE TEMP VIEW every_metric_points AS SELECT t.*, l.rowid AS place
FROM lines l JOIN metric_points t ON t.rowid = l.row WHERE l.source = 'metric_points';

CREATE TEMP VIEW parts AS
SELECT source, is_recent, min(rowid) AS first, max(rowid) + 1 AS next FROM newest GROUP BY ALL
UNION ALL
SELECT 'scores', is_recent, min(rowid), max(rowid) + 1 FROM scored GROUP BY ALL
UNION ALL
SELECT source, is_recent, min(rowid), max(rowid) + 1 FROM lines GROUP BY ALL
UNION ALL
SELECT 'signal_subscriptions', TRUE, min(rowid), max(rowid) + 1 FROM signal_subscriptions
UNION ALL
SELECT 'signal_events', TRUE, min(rowid), max(rowid) + 1 FROM signal_events;
";

/// Rows of a table that move one after the other: the recent ones, or the others.
#[derive(Clone)]
struct Part {
    table: &'static str,
    rows: Rows,
    is_recent: bool,
    places: Range<i64>,
}

/// One project on its way into the store.
struct Moving {
    project: Uuid,
    stamp: String,
    lake: Lake,
    limits: Limits,
    old: Connection,
    /// Whether long texts are stored apart. They are not in a file that never saw a conversion.
    has_texts: bool,
    /// Whether some rows took more than the memory. From then on spans are read one by one.
    is_wide: Cell<bool>,
    began: Instant,
    /// What is still to move, in this order.
    parts: VecDeque<Part>,
    /// The signals of the last chunk by table, and how many of each table the file has and how many
    /// of these Postgres has.
    signals: Vec<(&'static str, Vec<Value>)>,
    counts: HashMap<&'static str, (i64, i64)>,
    /// Rows without an ID, by table and content: how often the store had each at the start, and
    /// how often the file has it so far.
    stored: HashMap<(&'static str, u64), i64>,
    seen: HashMap<(&'static str, u64), i64>,
}

/// A span to look for in the store, or its whole trace.
struct Asked {
    row: i64,
    trace_id: String,
    span_id: Option<String>,
}

struct Found {
    /// The start of the trace.
    first_ns: i64,
    capability_id: Option<String>,
    is_root: bool,
    /// `None` when the store has the trace without the span.
    received_at_ms: Option<i64>,
}

impl Moving {
    fn open(next: Next, lake: Lake, limits: Limits) -> Result<Self> {
        let Next { project, path, stamp, .. } = next;
        let spill = std::env::temp_dir().join(format!("old-traces-{}", std::process::id()));
        // DuckDB replays the log of a process that died into memory, and changes neither file.
        let config = Config::default()
            .access_mode(AccessMode::ReadOnly)?
            .max_memory(&format!("{}B", limits.memory_bytes))?
            .threads(2)?
            .with("temp_directory", spill.to_string_lossy())?;
        let old = Connection::open_with_flags(path, config).context("opening the old file")?;
        let has = |table: &str| {
            let sql = "SELECT count(*) > 0 FROM duckdb_tables() WHERE table_name = ?";
            old.query_row(sql, [table], |row| row.get::<_, bool>(0))
        };
        let has_texts = has("texts")?;
        for (table, columns) in LATER_TABLES {
            if !has(table)? {
                let empty = format!("CREATE TEMP TABLE {table} AS SELECT {columns} LIMIT 0");
                old.execute_batch(&empty)?;
            }
        }
        old.execute_batch(VIEWS).context("finding the rows of the old file")?;
        let found: HashMap<(String, bool), Range<i64>> = old
            .prepare("SELECT * FROM parts WHERE first IS NOT NULL")?
            .query_map([], |row| Ok(((row.get(0)?, row.get(1)?), row.get(2)?..row.get(3)?)))?
            .collect::<duckdb::Result<_>>()?;
        let found = &found;
        let in_order = |is_recent| {
            TABLES.into_iter().filter_map(move |(table, rows)| {
                let places = found.get(&(table.into(), is_recent))?.clone();
                Some(Part { table, rows, is_recent, places })
            })
        };
        let parts = in_order(true).chain(in_order(false)).collect();
        let stored = count_stored(&*lake.reader()?, project)?;
        Ok(Self {
            project,
            stamp,
            lake,
            limits,
            old,
            has_texts,
            is_wide: Cell::new(false),
            began: Instant::now(),
            parts,
            signals: Vec::new(),
            counts: HashMap::new(),
            stored,
            seen: HashMap::new(),
        })
    }

    /// Whether the long texts of a table are stored apart.
    fn has_apart(&self, table: &str) -> bool {
        self.has_texts && !table.starts_with("old_")
    }

    /// Reads the next rows that the store lacks. After the last ones no part is left.
    fn read(&mut self) -> Result<Batch> {
        let mut batch = Batch::default();
        let (mut rows_left, mut room) = (self.limits.chunk_rows, self.limits.chunk_bytes);
        while let Some(Part { table, rows, places, .. }) = self.parts.front().cloned()
            && rows_left > 0
        {
            let most = if self.has_apart(table) { rows_left } else { rows_left.min(WHOLE_ROWS) };
            let page = places.start..places.end.min(places.start + most as i64);
            let until = page.end;
            let next = match rows {
                Rows::Spans => self.spans(table, page, &mut batch.spans, &mut room)?,
                // The store knows more about a scored span, once it has it.
                Rows::Scores if !batch.spans.is_empty() => break,
                Rows::Scores => self.scores(page, &mut batch.scores, &mut room)?,
                Rows::Logs => self.rows(table, page, &mut batch.logs, &mut room)?,
                Rows::MetricPoints => self.rows(table, page, &mut batch.metrics, &mut room)?,
                Rows::Signals => self.read_signals(table, page)?,
            };
            // Without room for the whole page the chunk is full.
            rows_left = if next < until { 0 } else { rows_left - (until - places.start) as usize };
            if next < places.end {
                self.parts[0].places.start = next;
            } else {
                self.parts.pop_front();
            }
        }
        Ok(batch)
    }

    /// Reads the spans of a page that the store lacks, and returns the place that comes next.
    fn spans(
        &self,
        table: &str,
        page: Range<i64>,
        into: &mut Vec<(Uuid, SpanRecord)>,
        room: &mut usize,
    ) -> Result<i64> {
        let mut read = self.old.prepare(
            "SELECT rowid, trace_id, span_id, received_at_ms FROM newest
             WHERE rowid >= ? AND rowid < ?",
        )?;
        let spans: Vec<(Asked, i64)> = read
            .query_map([page.start, page.end], |row| {
                let asked =
                    Asked { row: row.get(0)?, trace_id: row.get(1)?, span_id: Some(row.get(2)?) };
                Ok((asked, row.get(3)?))
            })?
            .collect::<duckdb::Result<_>>()?;
        let found = self.look_up(spans.iter().map(|(asked, _)| asked))?;
        // New telemetry goes on arriving, and an old copy must not replace a newer one.
        let missing: BTreeMap<i64, String> = spans
            .into_iter()
            .filter(|(asked, received_at_ms)| {
                found.get(&asked.row).and_then(|found| found.received_at_ms) < Some(*received_at_ms)
            })
            .map(|(asked, _)| (asked.row, asked.span_id.unwrap_or_default()))
            .collect();
        let (spans, rest) = self.whole_spans(table, &missing, room)?;
        into.extend(spans.into_iter().map(|span| (self.project, span)));
        Ok(rest.unwrap_or(page.end))
    }

    /// What the store has of these spans and traces, by row.
    fn look_up<'a>(&self, asked: impl Iterator<Item = &'a Asked>) -> Result<HashMap<i64, Found>> {
        let reader = self.lake.reader()?;
        reader.execute_batch(
            "CREATE OR REPLACE TEMP TABLE asked (row BIGINT, trace_id VARCHAR, span_id VARCHAR)",
        )?;
        let mut rows = reader.appender("asked")?;
        for Asked { row, trace_id, span_id } in asked {
            rows.append_row(params![row, trace_id, span_id])?;
        }
        rows.flush()?;
        drop(rows);
        let of_project = format!("project = '{}'::UUID", self.project);
        reader.execute_batch(&format!(
            "CREATE OR REPLACE TEMP TABLE found AS
             SELECT trace_id, first_ns, last_ns, capability_id FROM traces WHERE {of_project}
             AND trace_key IN (SELECT md5_number_lower(trace_id) FROM asked)"
        ))?;
        let during: (Option<i64>, Option<i64>) = reader.query_row(
            "SELECT min(first_ns), max(last_ns) FROM found",
            [],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )?;
        let (Some(first), Some(last)) = during else {
            return Ok(HashMap::new());
        };
        let mut found = reader.prepare(&format!(
            "SELECT a.row, t.first_ns, IF(a.span_id IS NULL, t.capability_id, s.capability_id),
                 s.span_id IS NOT NULL AND s.parent_span_id IS NULL, s.received_at_ms
             FROM asked a JOIN found t USING (trace_id)
             LEFT JOIN (SELECT trace_id, span_id, parent_span_id, capability_id, received_at_ms
                 FROM spans WHERE {of_project} AND start_ns BETWEEN {first} AND {last}) s
             USING (trace_id, span_id)"
        ))?;
        let found = found.query_map([], |row| {
            let found = Found {
                first_ns: row.get(1)?,
                capability_id: row.get(2)?,
                is_root: row.get(3)?,
                received_at_ms: row.get(4)?,
            };
            Ok((row.get(0)?, found))
        })?;
        Ok(found.collect::<duckdb::Result<_>>()?)
    }

    /// Reads whole spans until their texts take more than `room`. Then it also returns the place
    /// that comes next. `wanted` has the ID at each place.
    fn whole_spans(
        &self,
        table: &str,
        wanted: &BTreeMap<i64, String>,
        room: &mut usize,
    ) -> Result<(Vec<SpanRecord>, Option<i64>)> {
        if wanted.is_empty() {
            return Ok((Vec::new(), None));
        }
        if !self.is_wide.get() {
            let places: Vec<String> = wanted.keys().map(i64::to_string).collect();
            let page = format!(
                "(SELECT rowid AS place, row FROM newest WHERE rowid IN ({})) page
                 JOIN {table} t ON t.rowid = page.row ORDER BY place",
                places.join(", ")
            );
            match self.read_spans(table, &page, None, room) {
                Err(error) if format!("{error:#}").contains("Out of Memory Error") => {}
                read => return read,
            }
        }
        // DuckDB unpacks 2,048 rows together, and their whole texts can take more than its memory.
        // Through the index on the ID it reads a row alone, but that takes long, and with another
        // condition it does not use the index.
        self.is_wide.set(true);
        let by_id = format!("(SELECT *, rowid AS place FROM {table}) t WHERE t.span_id = ?");
        let (began, mut spans) = (Instant::now(), Vec::new());
        for (place, span_id) in wanted {
            let is_full = *room == 0 || began.elapsed() > ONE_BY_ONE;
            if is_full && !spans.is_empty() {
                return Ok((spans, Some(*place)));
            }
            let row = "SELECT row FROM newest WHERE rowid = ?";
            let row = self.old.query_row(row, [place], |row| row.get(0))?;
            let (span, _) = self.read_spans(table, &by_id, Some((span_id, row)), room)?;
            spans.extend(span);
        }
        Ok((spans, None))
    }

    /// Reads the spans that `from` finds, until their texts take more than `room`. Then it also
    /// returns the place that comes next. `only` has the ID and the row number of a single one.
    fn read_spans(
        &self,
        table: &str,
        from: &str,
        only: Option<(&String, i64)>,
        room: &mut usize,
    ) -> Result<(Vec<SpanRecord>, Option<i64>)> {
        let mut read = self.old.prepare(&format!(
            "SELECT t.span_id, trace_id, NULLIF(parent_span_id, ''), name, kind, start_time_ns,
                 end_time_ns, duration_ns, status_code, service_name, resource_attrs::VARCHAR,
                 scope_name, scope_version, attributes::VARCHAR, events::VARCHAR, links::VARCHAR,
                 usage::VARCHAR, total_tokens, cost, cache_read_tokens, model, received_at_ms,
                 status_message, place
             FROM {from}"
        ))?;
        let has_texts = self.has_apart(table);
        let (mut spans, mut messages, mut rest) = (Vec::new(), Vec::new(), None);
        let mut rows = read.query(params_from_iter(only.map(|(span_id, _)| span_id)))?;
        while let Some(row) = rows.next()? {
            let mut cells = Cells::of(row);
            let span = SpanRecord {
                span_id: cells.next()?,
                trace_id: cells.next()?,
                parent_span_id: cells.next()?,
                name: cells.next()?,
                kind: cells.next()?,
                start_time_ns: cells.next()?,
                end_time_ns: cells.next()?,
                duration_ns: cells.next()?,
                status_code: cells.next()?,
                service_name: cells.next()?,
                resource_attrs: cells.json()?,
                scope_name: cells.next()?,
                scope_version: cells.next()?,
                attributes: cells.json()?,
                events: cells.json()?,
                links: cells.json()?,
                usage: SpanUsage {
                    slice: cells
                        .next::<Option<String>>()?
                        .and_then(|text| serde_json::from_str(&text).ok()),
                    total_tokens: cells.next()?,
                    cost: cells.next()?,
                    cache_read_tokens: cells.next()?,
                    model: cells.next()?,
                },
                received_at_ms: cells.next()?,
                status_message: String::new(),
            };
            let (message, place): (String, i64) = (cells.next()?, cells.next()?);
            // Early releases stored a span again when it arrived again.
            if only.is_some_and(|(_, row)| row != place) {
                continue;
            }
            spans.push(span);
            if !take(room, cells.bytes, spans.len()) {
                (_, rest) = (spans.pop(), Some(place));
                break;
            }
            // A long message has the place of its text instead.
            messages.push(if has_texts && message.starts_with("{\"$text\":") {
                serde_json::from_str(&message)?
            } else {
                Value::from(message)
            });
        }
        if has_texts {
            let texts = spans.iter_mut().zip(&mut messages).flat_map(|(span, message)| {
                let SpanRecord { attributes, events, links, resource_attrs, .. } = span;
                [attributes, events, links, resource_attrs, message]
            });
            restore(&self.old, texts.collect())?;
        }
        for (span, message) in spans.iter_mut().zip(messages) {
            span.status_message = message.as_str().context("a message is not a text")?.to_string();
        }
        Ok((spans, rest))
    }

    /// Reads the scores of a page that the store lacks, and returns the place that comes next.
    fn scores(
        &mut self,
        page: Range<i64>,
        into: &mut Vec<(Uuid, ScoreRecord)>,
        room: &mut usize,
    ) -> Result<i64> {
        let mut scores = Vec::new();
        let next = self.rows("scores", page, &mut scores, room)?;
        let asked: Vec<Asked> = scores
            .iter()
            .zip(0..)
            .map(|((_, score), row): (&(_, ScoreRecord), _)| Asked {
                row,
                trace_id: score.trace_id.clone(),
                span_id: score.span_id.clone(),
            })
            .collect();
        let mut found = self.look_up(asked.iter())?;
        for ((_, score), row) in scores.iter_mut().zip(0..) {
            // A trace can be deleted without its scores.
            score.start_ns = score.created_at_ms * 1_000_000;
            if let Some(found) = found.remove(&row) {
                score.start_ns = found.first_ns;
                score.is_root = found.is_root;
                score.capability_id = found.capability_id;
            }
        }
        into.extend(scores);
        Ok(next)
    }

    /// Reads a page of rows without an ID, and keeps those that the store lacks. Returns the place
    /// that comes next.
    fn rows<T: OldRow>(
        &mut self,
        table: &str,
        page: Range<i64>,
        into: &mut Vec<(Uuid, T)>,
        room: &mut usize,
    ) -> Result<i64> {
        let mut read = self.old.prepare(&format!(
            "SELECT {}, place FROM every_{table} WHERE place >= ? AND place < ? ORDER BY place",
            T::COLUMNS
        ))?;
        let (mut found, mut next) = (Vec::new(), page.end);
        let mut rows = read.query([page.start, page.end])?;
        while let Some(row) = rows.next()? {
            let mut cells = Cells::of(row);
            found.push(T::read(&mut cells)?);
            if !take(room, cells.bytes, found.len()) {
                found.pop();
                next = cells.next()?;
                break;
            }
        }
        if self.has_apart(table) {
            restore(&self.old, found.iter_mut().flat_map(T::texts).collect())?;
        }
        for item in found {
            let key = (T::TABLE, item.content()?);
            let seen = self.seen.entry(key).or_default();
            *seen += 1;
            if *seen > self.stored.get(&key).copied().unwrap_or(0) {
                into.push((self.project, item));
            }
        }
        Ok(next)
    }

    /// Reads a page of a signals table, and returns the place that comes next.
    fn read_signals(&mut self, table: &'static str, page: Range<i64>) -> Result<i64> {
        let mut read = self.old.prepare(&format!(
            "SELECT to_json(t)::VARCHAR FROM {table} t WHERE rowid >= ? AND rowid < ?"
        ))?;
        let (mut rows, mut found) = (read.query([page.start, page.end])?, Vec::new());
        while let Some(row) = rows.next()? {
            found.push(without_nul(Cells::of(row).json()?));
        }
        self.signals.push((table, found));
        Ok(page.end)
    }

    /// Counts, sums and checksums of both sides. Of the store only what the file has too counts,
    /// because new telemetry went on arriving.
    fn compare(&self) -> Result<Value> {
        /// A span that arrived again since has other values, so it is only counted.
        const SUMS: &str = "json_object('spans', count(*), 'replaced', count(*) FILTER (replaced),
            'total_tokens', sum(total_tokens) FILTER (NOT replaced),
            'cache_read_tokens', sum(cache_read_tokens) FILTER (NOT replaced),
            'cost', (sum(TRY_CAST(cost AS DECIMAL(38, 12))) FILTER (NOT replaced))::VARCHAR,
            'checksum', (sum(hash(trace_id, span_id, start_ns, end_ns, status_code, total_tokens,
                cache_read_tokens, cost)) FILTER (NOT replaced))::VARCHAR)::VARCHAR";
        let reader = self.lake.reader()?;
        // Loads go on meanwhile, so everything is read as it is now.
        let reader = reader.unchecked_transaction()?;
        reader.execute_batch(
            "CREATE OR REPLACE TEMP TABLE file AS
             SELECT trace_id, span_id, start_ns, end_ns, status_code, received_at_ms, total_tokens,
                 cache_read_tokens, cost, FALSE AS replaced
             FROM spans LIMIT 0",
        )?;
        const PAGE: i64 = 65_536;
        for from in (0..).step_by(PAGE as usize) {
            let mut read = self.old.prepare(&format!(
                "SELECT trace_id, span_id, start_time_ns, end_time_ns, status_code, received_at_ms,
                     total_tokens, cache_read_tokens, cost
                 FROM newest WHERE rowid >= {from} AND rowid < {}",
                from + PAGE
            ))?;
            let mut rows = read.query([])?;
            let mut file = reader.appender("file")?;
            let mut read = 0;
            while let Some(row) = rows.next()? {
                read += 1;
                file.append_row(params![
                    row.get::<_, String>(0)?,
                    row.get::<_, String>(1)?,
                    row.get::<_, i64>(2)?,
                    row.get::<_, i64>(3)?,
                    row.get::<_, i32>(4)?,
                    row.get::<_, i64>(5)?,
                    row.get::<_, Option<i64>>(6)?,
                    row.get::<_, Option<i64>>(7)?,
                    row.get::<_, Option<f64>>(8)?,
                    false,
                ])?;
            }
            file.flush()?;
            if read < PAGE {
                break;
            }
        }
        let of_project = format!("project = '{}'::UUID", self.project);
        reader.execute_batch(&format!(
            "CREATE OR REPLACE TEMP TABLE store AS
             SELECT s.trace_id, s.span_id, s.start_ns, s.end_ns, s.status_code, s.total_tokens,
                 s.cache_read_tokens, s.cost, s.received_at_ms > f.received_at_ms AS replaced
             FROM spans s JOIN file f USING (trace_id, span_id) WHERE s.{of_project};
             UPDATE file SET replaced = TRUE
             WHERE (trace_id, span_id) IN (SELECT trace_id, span_id FROM store WHERE replaced);
             -- A connector can have put a span in another trace since. The store has it once.
             CREATE OR REPLACE TEMP TABLE elsewhere AS
             SELECT trace_id, span_id FROM file
             WHERE (trace_id, span_id) NOT IN (SELECT trace_id, span_id FROM store)
               AND span_id IN (SELECT span_id FROM spans
                   WHERE {of_project} AND connector_credential IS NOT NULL);
             DELETE FROM file WHERE (trace_id, span_id) IN (FROM elsewhere)"
        ))?;
        let sums = |table: &str| -> Result<Value> {
            let sums: String =
                reader.query_row(&format!("SELECT {SUMS} FROM {table}"), [], |row| row.get(0))?;
            Ok(serde_json::from_str(&sums)?)
        };
        let count = |what: &str| -> Result<i64> {
            Ok(reader.query_row(&format!("SELECT count(*) FROM {what}"), [], |row| row.get(0))?)
        };
        let (mut old, mut new) = (sums("file")?, sums("store")?);
        old["traces"] = count("(SELECT DISTINCT trace_id FROM file)")?.into();
        new["traces"] = count(&format!(
            "traces WHERE {of_project} AND trace_id IN (SELECT trace_id FROM file)"
        ))?
        .into();
        old["bodies"] = old["spans"].clone();
        new["bodies"] =
            count(&format!("bodies b JOIN file USING (trace_id, span_id) WHERE b.{of_project}"))?
                .into();
        let elsewhere = count("elsewhere")?;
        reader.execute_batch("DROP TABLE file; DROP TABLE store; DROP TABLE elsewhere")?;

        let stored = count_stored(&reader, self.project)?;
        for table in [ScoreRecord::TABLE, LogEntry::TABLE, MetricPoint::TABLE] {
            let rows = || self.seen.iter().filter(move |((of, _), _)| *of == table);
            old[table] = rows().map(|(_, count)| count).sum::<i64>().into();
            // One that is missing or there too often does not count.
            new[table] = rows()
                .filter(|(key, count)| stored.get(key) == Some(count))
                .map(|(_, count)| count)
                .sum::<i64>()
                .into();
        }
        if elsewhere > 0 {
            // The scores of a trace that lost all its spans this way went with it.
            old[ScoreRecord::TABLE] = new[ScoreRecord::TABLE].clone();
        }
        for (table, _) in TABLES.iter().filter(|(_, rows)| matches!(rows, Rows::Signals)) {
            let (count, stored) = self.counts.get(table).copied().unwrap_or_default();
            (old[*table], new[*table]) = (count.into(), stored.into());
        }
        let (compared, equal) = self.compare_sample()?;
        old["equal_in_sample"] = compared.into();
        new["equal_in_sample"] = equal.into();
        Ok(json!({
            "file": self.stamp,
            "old": old,
            "new": new,
            "seconds": self.began.elapsed().as_secs(),
        }))
    }

    /// Reads whole spans of some random traces from both sides. Returns how many it compared, and
    /// how many of them are equal.
    fn compare_sample(&self) -> Result<(usize, usize)> {
        let traces: BTreeSet<String> = self
            .old
            .prepare(&format!(
                "SELECT trace_id FROM newest USING SAMPLE {} ROWS",
                self.limits.sample_traces
            ))?
            .query_map([], |row| row.get(0))?
            .collect::<duckdb::Result<_>>()?;
        let (mut compared, mut equal) = (0, 0);
        for trace_id in traces {
            let mut new: HashMap<String, SpanRecord> = self
                .lake
                .trace_spans(self.project, &trace_id, SAMPLE_SPANS)?
                .into_iter()
                .map(|span| (span.span_id.clone(), span))
                .collect();
            for table in ["spans", "old_spans"] {
                let rows: BTreeMap<i64, String> = self
                    .old
                    .prepare(&format!(
                        "SELECT rowid, span_id FROM newest WHERE trace_id = ? AND source = ?
                         ORDER BY start_time_ns, span_id LIMIT {SAMPLE_SPANS}"
                    ))?
                    .query_map([trace_id.as_str(), table], |row| Ok((row.get(0)?, row.get(1)?)))?
                    .collect::<duckdb::Result<_>>()?;
                let mut room = self.limits.chunk_bytes;
                let (old, _) = self.whole_spans(table, &rows, &mut room)?;
                for mut old in old {
                    // A span that arrived since can be among the first ones instead.
                    let Some(mut new) = new.remove(&old.span_id) else { continue };
                    if new.received_at_ms > old.received_at_ms {
                        continue;
                    }
                    // The sums compare the usage. The store reads it from the attributes.
                    (old.usage, new.usage) = (SpanUsage::default(), SpanUsage::default());
                    compared += 1;
                    equal += usize::from(old == new);
                }
            }
        }
        Ok((compared, equal))
    }
}

/// Whether a row still fits, which is the row number `count` of its page. The first one always
/// does.
fn take(room: &mut usize, bytes: usize, count: usize) -> bool {
    let fits = bytes <= *room || count == 1;
    *room = room.saturating_sub(bytes);
    fits
}

/// Reads the columns of a row one after the other, and adds up the size of its texts.
struct Cells<'r> {
    row: &'r Row<'r>,
    at: usize,
    bytes: usize,
}

impl<'r> Cells<'r> {
    fn of(row: &'r Row<'r>) -> Self {
        Self { row, at: 0, bytes: 0 }
    }

    fn next<T: FromSql>(&mut self) -> Result<T> {
        self.at += 1;
        Ok(self.row.get(self.at - 1)?)
    }

    fn json(&mut self) -> Result<Value> {
        let text: String = self.next()?;
        let value = serde_json::from_str(&text).context("reading a JSON text")?;
        self.bytes += text.len() + place(&value).map_or(0, |(_, bytes)| bytes);
        Ok(value)
    }
}

/// Rows that have no ID. Their columns have the same names in an old file and in the store.
trait OldRow: Sized {
    const TABLE: &'static str;
    const COLUMNS: &'static str;
    fn read(cells: &mut Cells<'_>) -> Result<Self>;
    /// The values that an old file can keep apart.
    fn texts(&mut self) -> Vec<&mut Value>;
    /// A hash of what tells two rows apart.
    fn content(&self) -> Result<u64>;
}

fn hash(row: &impl serde::Serialize) -> Result<u64> {
    let mut hasher = DefaultHasher::new();
    serde_json::to_string(row)?.hash(&mut hasher);
    Ok(hasher.finish())
}

impl OldRow for ScoreRecord {
    const TABLE: &'static str = "scores";
    const COLUMNS: &'static str = "trace_id, span_id, score, passed, metrics::VARCHAR, \
        fingerprint, span_count, created_at_ms";

    fn read(cells: &mut Cells<'_>) -> Result<Self> {
        let mut score = Self {
            trace_id: cells.next()?,
            span_id: cells.next()?,
            score: cells.next()?,
            passed: cells.next()?,
            metrics: cells.json()?,
            fingerprint: cells.next()?,
            span_count: cells.next()?,
            created_at_ms: cells.next()?,
            ..Self::default()
        };
        if score.score.is_none() {
            score.reason = why_no_score(&score);
        }
        Ok(score)
    }

    fn texts(&mut self) -> Vec<&mut Value> {
        Vec::new()
    }

    /// The rest can change in the store, or comes from there.
    fn content(&self) -> Result<u64> {
        hash(&(&self.trace_id, &self.span_id, self.created_at_ms, self.score, &self.metrics))
    }
}

/// In the words of the scoring of today.
fn why_no_score(score: &ScoreRecord) -> String {
    let checks: Vec<&Value> = score.metrics.as_object().into_iter().flat_map(Map::values).collect();
    let error = checks.iter().find_map(|check| check["error"].as_str().filter(|e| !e.is_empty()));
    match error {
        _ if score.fingerprint == "changed" => "The span changed after it was scored.".into(),
        Some(error) => format!("No check gave a score: {}.", error.trim_end_matches('.')),
        None if checks.is_empty() => "No enabled check applies.".into(),
        None => "Every check abstained.".into(),
    }
}

impl OldRow for LogEntry {
    const TABLE: &'static str = "logs";
    const COLUMNS: &'static str = "time_ns, observed_time_ns, trace_id, span_id, severity_number, \
        severity_text, body::VARCHAR, service_name, resource_attrs::VARCHAR, scope_name, \
        scope_version, attributes::VARCHAR, received_at_ms";

    fn read(cells: &mut Cells<'_>) -> Result<Self> {
        Ok(Self {
            time_ns: cells.next()?,
            observed_time_ns: cells.next()?,
            trace_id: cells.next()?,
            span_id: cells.next()?,
            severity_number: cells.next()?,
            severity_text: cells.next()?,
            body: cells.json()?,
            service_name: cells.next()?,
            resource_attrs: cells.json()?,
            scope_name: cells.next()?,
            scope_version: cells.next()?,
            attributes: cells.json()?,
            received_at_ms: cells.next()?,
        })
    }

    fn texts(&mut self) -> Vec<&mut Value> {
        vec![&mut self.body, &mut self.resource_attrs, &mut self.attributes]
    }

    fn content(&self) -> Result<u64> {
        hash(self)
    }
}

impl OldRow for MetricPoint {
    const TABLE: &'static str = "metric_points";
    const COLUMNS: &'static str = "metric_name, description, unit, metric_type, temporality, \
        is_monotonic, service_name, resource_attrs::VARCHAR, scope_name, scope_version, \
        attributes::VARCHAR, start_time_ns, time_ns, int_value, double_value, count, sum, min, \
        max, COALESCE(buckets::VARCHAR, 'null'), received_at_ms, trace_id, span_id";

    fn read(cells: &mut Cells<'_>) -> Result<Self> {
        Ok(Self {
            metric_name: cells.next()?,
            description: cells.next()?,
            unit: cells.next()?,
            metric_type: cells.next()?,
            temporality: cells.next()?,
            is_monotonic: cells.next()?,
            service_name: cells.next()?,
            resource_attrs: cells.json()?,
            scope_name: cells.next()?,
            scope_version: cells.next()?,
            attributes: cells.json()?,
            start_time_ns: cells.next()?,
            time_ns: cells.next()?,
            int_value: cells.next()?,
            double_value: cells.next()?,
            count: cells.next()?,
            sum: cells.next()?,
            min: cells.next()?,
            max: cells.next()?,
            buckets: Some(cells.json()?).filter(|buckets| !buckets.is_null()),
            received_at_ms: cells.next()?,
            trace_id: cells.next()?,
            span_id: cells.next()?,
        })
    }

    fn texts(&mut self) -> Vec<&mut Value> {
        Vec::new()
    }

    fn content(&self) -> Result<u64> {
        hash(self)
    }
}

/// How often the store has each row without an ID.
fn count_stored(
    store: &Connection,
    project: Uuid,
) -> Result<HashMap<(&'static str, u64), i64>> {
    fn count<T: OldRow>(
        store: &Connection,
        project: Uuid,
        counts: &mut HashMap<(&'static str, u64), i64>,
    ) -> Result<()> {
        let mut read = store.prepare(&format!(
            "SELECT {} FROM {} WHERE project = '{project}'::UUID",
            T::COLUMNS,
            T::TABLE
        ))?;
        let mut rows = read.query([])?;
        while let Some(row) = rows.next()? {
            let content = T::read(&mut Cells::of(row))?.content()?;
            *counts.entry((T::TABLE, content)).or_default() += 1;
        }
        Ok(())
    }
    let mut counts = HashMap::new();
    count::<ScoreRecord>(store, project, &mut counts)?;
    count::<LogEntry>(store, project, &mut counts)?;
    count::<MetricPoint>(store, project, &mut counts)?;
    Ok(counts)
}

/// Where a long text is and how many bytes it has. `{"$text": [id, bytes]}` stands for a text that
/// is stored apart. In an object, `$rest` names the text with the rest of its values and the order
/// of all its keys.
fn place(value: &Value) -> Option<(i64, usize)> {
    let object = value.as_object()?;
    let place = object.get("$text").or_else(|| object.get("$rest"))?.as_array()?;
    Some((place.first()?.as_i64()?, place.get(1)?.as_u64()? as usize))
}

/// Puts the texts that were stored apart back into `values`.
fn restore(old: &Connection, values: Vec<&mut Value>) -> Result<()> {
    let mut places: Vec<(i64, usize)> = values.iter().filter_map(|value| place(value)).collect();
    places.sort_unstable();
    let mut texts: HashMap<i64, String> = HashMap::with_capacity(places.len());
    // Only neighbours together, so that a query reads no text that nobody asked for.
    for run in places.chunk_by(|(a, _), (b, _)| *b == a + 1) {
        let mut read = old.prepare(&format!(
            "SELECT id, body FROM texts WHERE id BETWEEN {} AND {} ORDER BY id, part",
            run[0].0,
            run[run.len() - 1].0
        ))?;
        let mut rows = read.query([])?;
        while let Some(row) = rows.next()? {
            texts.entry(row.get(0)?).or_default().push_str(&row.get::<_, String>(1)?);
        }
    }
    for value in values {
        let Some((id, bytes)) = place(value) else { continue };
        let text = texts.remove(&id).filter(|text| text.len() == bytes);
        let text = text.with_context(|| format!("text {id} is missing or not whole"))?;
        let apart = serde_json::from_str(&text).with_context(|| format!("reading text {id}"))?;
        let kept = value.as_object_mut().filter(|object| object.contains_key("$rest"));
        *value = match kept.map(std::mem::take) {
            None => apart,
            Some(mut kept) => {
                kept.shift_remove("$rest");
                let (keys, mut rest): (Vec<String>, Map<String, Value>) =
                    serde_json::from_value(apart)?;
                // A change to the row can have removed or added a value.
                let mut whole: Map<String, Value> = keys
                    .into_iter()
                    .filter_map(|key| {
                        let value = kept.shift_remove(&key).or_else(|| rest.remove(&key))?;
                        Some((key, value))
                    })
                    .collect();
                whole.extend(kept);
                Value::Object(whole)
            }
        };
    }
    Ok(())
}
