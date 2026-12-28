use std::{
    collections::{BTreeMap, HashMap, HashSet, VecDeque},
    path::Path,
    sync::{
        Arc, Mutex,
        atomic::{AtomicBool, AtomicI64, AtomicU8, Ordering},
    },
    time::{SystemTime, UNIX_EPOCH},
};

use anyhow::{Context, Result};
use duckdb::{Connection, OptionalExt, Row, params, params_from_iter, types::Value as SqlValue};
use serde_json::Value;

use crate::pb::{
    GetTelemetryMetricsRequest, ListEventsRequest, ListLogsRequest, ListMetricsRequest,
    ListTracesRequest, OrderField, QueryMetricsRequest,
};
use trace_types::texts::{
    self, TextIds, TextWriter, restore_events, restore_logs, restore_plain, restore_spans,
};
use trace_types::{classify_span_type, group_key, span_capability, span_labels, span_session};
pub use trace_types::{
    LogEntry, MetricPoint, OpenFile, SpanEventRecord, SpanRecord, SpanSource, SpanUsage, UsageTotals,
};

const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS spans (
    span_id VARCHAR NOT NULL,
    trace_id VARCHAR NOT NULL,
    parent_span_id VARCHAR,
    name VARCHAR NOT NULL,
    kind INTEGER NOT NULL,
    start_time_ns BIGINT NOT NULL,
    end_time_ns BIGINT NOT NULL,
    duration_ns BIGINT NOT NULL,
    status_code INTEGER NOT NULL,
    status_message VARCHAR NOT NULL,
    service_name VARCHAR NOT NULL,
    resource_attrs JSON NOT NULL,
    scope_name VARCHAR NOT NULL,
    scope_version VARCHAR NOT NULL,
    attributes JSON NOT NULL,
    events JSON NOT NULL,
    links JSON NOT NULL,
    usage JSON,
    total_tokens BIGINT,
    cost DOUBLE,
    cache_read_tokens BIGINT,
    model VARCHAR,
    received_at_ms BIGINT NOT NULL,
    group_key VARCHAR,
    capability_id VARCHAR,
    conversation_id VARCHAR,
    labels JSON,
    payload_bytes BIGINT,
    change_seq BIGINT DEFAULT 0
);

CREATE TABLE IF NOT EXISTS span_events (
    trace_id VARCHAR NOT NULL,
    span_id VARCHAR NOT NULL,
    span_name VARCHAR NOT NULL,
    service_name VARCHAR NOT NULL,
    name VARCHAR NOT NULL,
    time_ns BIGINT NOT NULL,
    attributes JSON NOT NULL,
    received_at_ms BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS metric_points (
    metric_name VARCHAR NOT NULL,
    description VARCHAR NOT NULL,
    unit VARCHAR NOT NULL,
    metric_type VARCHAR NOT NULL,
    temporality VARCHAR,
    is_monotonic BOOLEAN,
    service_name VARCHAR NOT NULL,
    resource_attrs JSON NOT NULL,
    scope_name VARCHAR NOT NULL,
    scope_version VARCHAR NOT NULL,
    attributes JSON NOT NULL,
    start_time_ns BIGINT,
    time_ns BIGINT NOT NULL,
    int_value BIGINT,
    double_value DOUBLE,
    count BIGINT,
    sum DOUBLE,
    min DOUBLE,
    max DOUBLE,
    buckets JSON,
    received_at_ms BIGINT NOT NULL,
    trace_id VARCHAR,
    span_id VARCHAR
);

CREATE TABLE IF NOT EXISTS logs (
    time_ns BIGINT NOT NULL,
    observed_time_ns BIGINT NOT NULL,
    trace_id VARCHAR,
    span_id VARCHAR,
    severity_number INTEGER NOT NULL,
    severity_text VARCHAR NOT NULL,
    body JSON NOT NULL,
    service_name VARCHAR NOT NULL,
    resource_attrs JSON NOT NULL,
    scope_name VARCHAR NOT NULL,
    scope_version VARCHAR NOT NULL,
    attributes JSON NOT NULL,
    received_at_ms BIGINT NOT NULL
);
";

const SIMPLE_ROOTS_FALSE: u8 = 0;
const SIMPLE_ROOTS_TRUE: u8 = 1;
pub(crate) const SIMPLE_ROOTS_UNKNOWN: u8 = 2;

const RECENT_SPAN_IDS_CAP: usize = 16_384;
const DELETE_CHUNK_SIZE: usize = 500;

// JSON columns come back as text so the row reader parses them uniformly.
pub(crate) const SPAN_SELECT: &str = "span_id, trace_id, parent_span_id, name, kind, start_time_ns, \
    end_time_ns, duration_ns, status_code, status_message, service_name, \
    resource_attrs::VARCHAR, scope_name, scope_version, attributes::VARCHAR, events::VARCHAR, \
    links::VARCHAR, usage::VARCHAR, total_tokens, cost, cache_read_tokens, model, received_at_ms";

/// How many columns `SPAN_SELECT` has.
pub(crate) const SPAN_COLUMNS: usize = 23;

const SUMMARY_SELECT: &str = "span_id, trace_id, parent_span_id, name, kind, start_time_ns, \
    end_time_ns, duration_ns, status_code, status_message, service_name, received_at_ms, \
    capability_id, labels::VARCHAR";
const SUMMARY_COLUMNS: usize = 14;
const SUMMARY_MESSAGE_CHARS: usize = 1_000;

const METRIC_SELECT: &str = "metric_name, description, unit, metric_type, temporality, \
    is_monotonic, service_name, resource_attrs::VARCHAR, scope_name, scope_version, \
    attributes::VARCHAR, start_time_ns, time_ns, int_value, double_value, count, sum, \
    min, max, buckets::VARCHAR, received_at_ms, trace_id, span_id";

pub(crate) const EVENT_SELECT: &str = "trace_id, span_id, span_name, service_name, name, time_ns, \
    attributes::VARCHAR, received_at_ms";

pub(crate) const LOG_SELECT: &str = "time_ns, observed_time_ns, trace_id, span_id, severity_number, \
    severity_text, body::VARCHAR, service_name, resource_attrs::VARCHAR, scope_name, \
    scope_version, attributes::VARCHAR, received_at_ms";

const METRIC_VAL_SQL: &str = "COALESCE(double_value, CAST(int_value AS DOUBLE), \
    CASE WHEN count > 0 AND sum IS NOT NULL THEN sum / CAST(count AS DOUBLE) ELSE sum END)";

const READ_POOL_SIZE: usize = 8;

/// A span as a list shows it. It leaves out everything that can be long.
#[derive(Debug, Clone)]
pub struct SpanSummary {
    pub span_id: String,
    pub trace_id: String,
    pub parent_span_id: Option<String>,
    pub name: String,
    pub kind: i32,
    pub start_time_ns: i64,
    pub end_time_ns: i64,
    pub duration_ns: i64,
    pub status_code: i32,
    pub status_message: String,
    pub service_name: String,
    pub received_at_ms: i64,
    pub span_type: String,
    pub operation: String,
    pub capability_id: String,
    pub capability_name: String,
}

#[derive(Default)]
pub struct SpanPage {
    pub rows: Vec<(SpanSummary, UsageTotals)>,
    pub total_count: i64,
    pub trace_count: i64,
}

/// What one write stored.
#[derive(Debug, Clone, Copy, Default)]
pub struct Inserted {
    pub spans: usize,
    /// Spans whose ID had no row before.
    pub created: usize,
    pub metrics: usize,
    pub logs: usize,
    pub events: usize,
}

pub struct MetricPage {
    pub points: Vec<MetricPoint>,
    pub total_count: i64,
}

pub struct EventPage {
    pub events: Vec<SpanEventRecord>,
    pub total_count: i64,
}

pub struct LogPage {
    pub logs: Vec<LogEntry>,
    pub total_count: i64,
}

pub struct TelemetryBucketData {
    pub bucket_start_ns: i64,
    pub span_count: i64,
    pub trace_count: i64,
    pub error_count: i64,
    pub p50_duration_ms: f64,
    pub p95_duration_ms: f64,
    pub p99_duration_ms: f64,
    pub input_tokens: i64,
    pub output_tokens: i64,
    pub cost_usd: Option<f64>,
}

pub struct ServiceMetricSummaryData {
    pub service_name: String,
    pub trace_count: i64,
    pub span_count: i64,
    pub error_count: i64,
    pub error_rate: f64,
    pub p50_duration_ms: f64,
    pub p95_duration_ms: f64,
    pub total_tokens: i64,
    pub cost_usd: Option<f64>,
}

pub struct ModelMetricSummaryData {
    pub model: String,
    pub call_count: i64,
    pub error_count: i64,
    pub p50_duration_ms: f64,
    pub p95_duration_ms: f64,
    pub input_tokens: i64,
    pub output_tokens: i64,
    pub cost_usd: Option<f64>,
}

pub struct TelemetryMetricsData {
    pub total_traces: i64,
    pub total_spans: i64,
    pub error_spans: i64,
    pub error_rate: f64,
    pub p50_duration_ms: f64,
    pub p95_duration_ms: f64,
    pub p99_duration_ms: f64,
    pub avg_duration_ms: f64,
    pub total_input_tokens: i64,
    pub total_output_tokens: i64,
    pub total_tokens: i64,
    pub total_cost_usd: Option<f64>,
    pub bucket_seconds: i64,
    pub buckets: Vec<TelemetryBucketData>,
    pub by_service: Vec<ServiceMetricSummaryData>,
    pub by_model: Vec<ModelMetricSummaryData>,
}

#[derive(Clone)]
pub struct MetricCatalogEntryData {
    pub name: String,
    pub kind: String,
    pub unit: String,
    pub description: String,
    pub services: Vec<String>,
    pub point_count: i64,
    pub latest_value: Option<f64>,
    pub latest_time_ns: i64,
    pub sparkline: Vec<f64>,
    pub attribute_keys: Vec<String>,
}

pub struct MetricSummaryStatsData {
    pub latest: Option<f64>,
    pub avg: Option<f64>,
    pub min: Option<f64>,
    pub max: Option<f64>,
    pub p50: Option<f64>,
    pub p95: Option<f64>,
    pub p99: Option<f64>,
    pub total_points: i64,
}

pub struct MetricSeriesPointData {
    pub bucket_start_ns: i64,
    pub value: f64,
    pub count: i64,
}

pub struct MetricSeriesData {
    pub label: String,
    pub points: Vec<MetricSeriesPointData>,
}

pub struct HistogramBucketSummaryData {
    pub upper_bound: Option<f64>,
    pub label: String,
    pub count: i64,
}

pub struct MetricExemplarData {
    pub time_ns: i64,
    pub value: f64,
    pub trace_id: String,
    pub span_id: String,
    pub service_name: String,
}

pub struct QueryMetricsData {
    pub catalog: Vec<MetricCatalogEntryData>,
    pub selected_metric: Option<MetricCatalogEntryData>,
    pub summary: Option<MetricSummaryStatsData>,
    pub series: Vec<MetricSeriesData>,
    pub histogram_buckets: Vec<HistogramBucketSummaryData>,
    pub exemplars: Vec<MetricExemplarData>,
    pub bucket_seconds: i64,
}

/// Bounded ring of recently ingested `span_id` hashes so duplicate retries replace
/// the prior row without paying for a non-spillable ART primary-key index.
struct RecentSpanIds {
    order: VecDeque<u64>,
    set: HashSet<u64>,
    cap: usize,
}

impl RecentSpanIds {
    fn new(cap: usize) -> Self {
        Self {
            order: VecDeque::with_capacity(cap.min(1024)),
            set: HashSet::with_capacity(cap.min(1024)),
            cap: cap.max(1),
        }
    }

    fn contains(&self, span_id: &str) -> bool {
        self.set.contains(&fnv1a64(span_id.as_bytes()))
    }

    fn record(&mut self, span_id: &str) {
        let hash = fnv1a64(span_id.as_bytes());
        if self.set.insert(hash) {
            if self.order.len() >= self.cap
                && let Some(evicted) = self.order.pop_front()
            {
                self.set.remove(&evicted);
            }
            self.order.push_back(hash);
        }
    }
}

fn fnv1a64(bytes: &[u8]) -> u64 {
    let mut hash: u64 = 0xcbf29ce484222325;
    for &b in bytes {
        hash ^= u64::from(b);
        hash = hash.wrapping_mul(0x100000001b3);
    }
    hash
}

/// One writer connection behind a lock; reads run on a pool of connections to
/// the same database so they never wait on a write.
#[derive(Clone)]
pub struct Store {
    writer: Arc<Mutex<Connection>>,
    readers: Arc<Mutex<Vec<Connection>>>,
    read_pool_size: usize,
    /// `SIMPLE_ROOTS_TRUE` while every trace in `spans` has exactly one root span
    /// (`parent_span_id` NULL/empty), enabling `list_spans` to query root spans directly
    /// without a full-table window partition. `SIMPLE_ROOTS_UNKNOWN` avoids scanning a
    /// non-empty DB on cold open until `list_spans` needs the fast path.
    pub(crate) simple_roots: Arc<AtomicU8>,
    recent_span_ids: Arc<Mutex<RecentSpanIds>>,
    /// Set to true when DuckDB reports a fatal database invalidation so callers and
    /// `/healthz` stop hitting a permanently poisoned instance.
    invalidated: Arc<AtomicBool>,
    /// Whether the rows of an older layout are all moved.
    pub(crate) complete: Arc<AtomicBool>,
    pub(crate) text_ids: Arc<TextIds>,
    pub(crate) last_change: Arc<AtomicI64>,
    /// Last, so that the connections close before it is let go.
    _file: Option<Arc<OpenFile>>,
}

pub(crate) struct Reader<'a> {
    conn: Option<Connection>,
    pool: &'a Mutex<Vec<Connection>>,
    max_size: usize,
}

impl std::ops::Deref for Reader<'_> {
    type Target = Connection;

    fn deref(&self) -> &Connection {
        self.conn
            .as_ref()
            .expect("reader holds a connection until dropped")
    }
}

impl Drop for Reader<'_> {
    fn drop(&mut self) {
        if let Some(conn) = self.conn.take() {
            let mut pool = lock(self.pool);
            if pool.len() < self.max_size {
                pool.push(conn);
            }
        }
    }
}

#[derive(Debug, Clone)]
pub struct TraceScoreRow {
    pub span_count: Option<i32>,
    pub source_type: String,
    pub source_id: String,
    pub trace_id: String,
    pub score: Option<f64>,
    pub metrics_json: String,
    pub created_at_ms: i64,
}

#[derive(Debug, Clone, Default)]
pub struct HealthMetricRow {
    pub name: String,
    pub pass_rate: Option<f64>,
    pub avg_score: Option<f64>,
    pub scored: i64,
    pub previous_pass_rate: Option<f64>,
    pub previous_avg_score: Option<f64>,
}

#[derive(Debug, Clone, Default)]
pub struct CapabilityHealth {
    pub traces: i64,
    pub errors: i64,
    pub avg_duration_ms: Option<f64>,
    pub p95_duration_ms: Option<f64>,
    pub spans: i64,
    pub scored: i64,
    pub avg_score: Option<f64>,
    pub pass_rate: Option<f64>,
    pub metrics: Vec<HealthMetricRow>,
}

#[derive(Debug, Clone)]
pub struct FailureRowData {
    pub trace_id: String,
    pub summary: String,
    pub tools_json: String,
    pub failed_scores_json: String,
}

const CONNECTOR_CREDENTIAL: &str =
    "json_extract_string(resource_attrs, '$.\"connector.credential_id\"')";
/// A label of a span as text, or SQL NULL. `labels` holds the attributes without their long values.
pub(crate) fn label(key: &str) -> String {
    format!("json_extract_string(labels, '$.\"{key}\"')")
}

fn connector_agent() -> String {
    format!("COALESCE({}, '')", label("connector.agent_key"))
}

/// The capability on the span itself.
fn connector_capability() -> String {
    format!("COALESCE({}, '')", label("overmind.capability.id"))
}

/// Imported spans that share an agent, a name and a capability.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ConnectorSpanGroup {
    pub agent_key: String,
    pub span_name: String,
    pub capability_id: String,
    pub spans: i64,
}

fn read_health_counts(row: &Row<'_>) -> duckdb::Result<CapabilityHealth> {
    let ms = |ns: Option<f64>| ns.map(|v| v / 1_000_000.0);
    Ok(CapabilityHealth {
        traces: row.get(0)?,
        errors: row.get(1)?,
        avg_duration_ms: ms(row.get(2)?),
        spans: row.get(3)?,
        p95_duration_ms: ms(row.get(4)?),
        ..CapabilityHealth::default()
    })
}

fn lock<T>(mutex: &Mutex<T>) -> std::sync::MutexGuard<'_, T> {
    mutex
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
}

impl Store {
    pub fn open(path: impl AsRef<Path>) -> Result<Self> {
        Self::open_within(path, None)
    }

    /// Opens a database whose queries may use `memory_bytes` and spill the rest to disk.
    pub fn open_within(path: impl AsRef<Path>, memory_bytes: Option<u64>) -> Result<Self> {
        let path = path.as_ref();
        if trace_types::cleanup_stale_temp_dir(path) {
            tracing::info!(?path, "removed stale duckdb temp directory");
        }
        let conn = Connection::open(path)?;
        conn.execute_batch(&trace_types::settings_sql(path, memory_bytes))
            .context("configuring duckdb")?;
        Self::init_schema(conn, READ_POOL_SIZE)
    }

    pub fn in_memory() -> Result<Self> {
        Self::init_schema(Connection::open_in_memory()?, READ_POOL_SIZE)
    }

    /// Keeps `file` until the last clone of this store is gone.
    pub fn holding(mut self, file: Arc<OpenFile>) -> Self {
        self._file = Some(file);
        self
    }

    /// Initializes a `Store` on an already-configured shared DuckDB connection
    /// (for example, when one per-project `.duckdb` file hosts otel, signals, and graph).
    pub fn from_shared_connection(conn: Connection, read_pool_size: usize) -> Result<Self> {
        Self::init_schema(conn, read_pool_size.clamp(1, 16))
    }

    /// Clones a sibling DuckDB connection pointing to the exact same database instance,
    /// allowing `SignalStore` and `GraphStore` to share this project's single `.duckdb` file.
    pub fn try_clone_connection(&self) -> Result<Connection> {
        Ok(lock(&self.writer).try_clone()?)
    }

    pub fn read_pool_size(&self) -> usize {
        self.read_pool_size
    }

    pub fn is_invalidated(&self) -> bool {
        self.invalidated.load(Ordering::Acquire)
    }

    pub fn invalidated_flag(&self) -> Arc<AtomicBool> {
        Arc::clone(&self.invalidated)
    }

    pub fn mark_invalidated(&self, reason: &str) {
        if !self.invalidated.swap(true, Ordering::AcqRel) {
            tracing::error!(
                reason = %reason,
                "CRITICAL: DuckDB database has been fatally invalidated; health probes will fail until process restart"
            );
        }
    }

    fn record_if_fatal<T>(&self, result: Result<T>) -> Result<T> {
        if let Err(ref err) = result
            && is_fatal_invalidation_error(err)
        {
            self.mark_invalidated(&err.to_string());
        }
        result
    }

    /// Lightweight liveness probe used by `/healthz`. Fails immediately when the DB
    /// has been marked fatally invalidated or when `SELECT 1` fails.
    pub fn check_health(&self) -> Result<()> {
        if self.is_invalidated() {
            anyhow::bail!("duckdb database has been fatally invalidated");
        }
        let conn = self.record_if_fatal(self.reader())?;
        let probe: Result<i64> = conn
            .query_row("SELECT 1", [], |row| row.get(0))
            .map_err(Into::into);
        self.record_if_fatal(probe)?;
        Ok(())
    }

    fn init_schema(conn: Connection, read_pool_size: usize) -> Result<Self> {
        conn.execute_batch(
            "DROP INDEX IF EXISTS spans_trace_idx;
             DROP INDEX IF EXISTS span_events_trace_idx;
             DROP INDEX IF EXISTS logs_trace_idx;",
        )
        .context("dropping old indexes")?;
        let waiting = crate::old_rows::set_aside(&conn).context("setting old rows aside")?;
        conn.execute_batch(SCHEMA).context("creating schema")?;
        conn.execute_batch(texts::SCHEMA).context("creating schema")?;
        // Drop legacy secondary ART indexes on existing databases so append-only
        // telemetry tables never keep non-spillable indexes resident in RAM.
        conn.execute_batch(
            "ALTER TABLE metric_points ADD COLUMN IF NOT EXISTS trace_id VARCHAR;
             ALTER TABLE metric_points ADD COLUMN IF NOT EXISTS span_id VARCHAR;
             DROP INDEX IF EXISTS metric_points_trace_idx;",
        )
        .context("migrating schema")?;

        // Avoid scanning a multi-million-row DB on cold open: an empty DB trivially has
        // simple roots; a non-empty DB resolves `simple_roots` lazily on first read.
        let has_spans = conn
            .query_row("SELECT 1 FROM spans LIMIT 1", [], |row| {
                row.get::<_, i64>(0)
            })
            .optional()?
            .is_some();
        let initial_simple_roots = if waiting {
            SIMPLE_ROOTS_FALSE
        } else if has_spans {
            SIMPLE_ROOTS_UNKNOWN
        } else {
            SIMPLE_ROOTS_TRUE
        };
        let last_change: i64 =
            conn.query_row("SELECT COALESCE(max(change_seq), 0) FROM spans", [], |row| {
                row.get(0)
            })?;
        let text_ids = Arc::new(TextIds::up(&conn)?);
        tracing::info!(has_spans, waiting, "initialized otel duckdb store");
        let readers = (0..read_pool_size)
            .map(|_| conn.try_clone())
            .collect::<duckdb::Result<Vec<_>>>()?;
        Ok(Self {
            writer: Arc::new(Mutex::new(conn)),
            readers: Arc::new(Mutex::new(readers)),
            read_pool_size,
            simple_roots: Arc::new(AtomicU8::new(initial_simple_roots)),
            recent_span_ids: Arc::new(Mutex::new(RecentSpanIds::new(RECENT_SPAN_IDS_CAP))),
            invalidated: Arc::new(AtomicBool::new(false)),
            complete: Arc::new(AtomicBool::new(!waiting)),
            text_ids,
            last_change: Arc::new(AtomicI64::new(last_change)),
            _file: None,
        })
    }

    fn is_simple_roots(&self, conn: &Connection) -> Result<bool> {
        match self.simple_roots.load(Ordering::Acquire) {
            SIMPLE_ROOTS_TRUE => Ok(true),
            SIMPLE_ROOTS_FALSE => Ok(false),
            _ => {
                // Single spillable GROUP BY check instead of two COUNT(DISTINCT) hash sets.
                let has_non_simple = conn
                    .query_row(
                        "SELECT 1
                         FROM spans
                         GROUP BY trace_id
                         HAVING COUNT(*) FILTER (WHERE parent_span_id IS NULL OR parent_span_id = '') <> 1
                         LIMIT 1",
                        [],
                        |row| row.get::<_, i64>(0),
                    )
                    .optional()?
                    .is_some();
                let resolved = if has_non_simple {
                    SIMPLE_ROOTS_FALSE
                } else {
                    SIMPLE_ROOTS_TRUE
                };
                match self.simple_roots.compare_exchange(
                    SIMPLE_ROOTS_UNKNOWN,
                    resolved,
                    Ordering::AcqRel,
                    Ordering::Acquire,
                ) {
                    Ok(_) => Ok(resolved == SIMPLE_ROOTS_TRUE),
                    Err(current) => Ok(current == SIMPLE_ROOTS_TRUE),
                }
            }
        }
    }

    /// The number of the next write to spans. Hold the writer until `publish_change`. It starts
    /// from the clock, so it stays ahead when the newest spans are deleted.
    fn next_change(&self) -> i64 {
        (self.last_change.load(Ordering::Acquire) + 1).max(now_ms())
    }

    /// Call it after the commit: a reader that knows the number takes the spans as readable, and
    /// never comes back for them.
    fn publish_change(&self, change: i64) {
        self.last_change.store(change, Ordering::Release);
    }

    pub(crate) fn writer(&self) -> std::sync::MutexGuard<'_, Connection> {
        lock(&self.writer)
    }

    pub(crate) fn reader(&self) -> Result<Reader<'_>> {
        let pooled = lock(&self.readers).pop();
        let conn = match pooled {
            Some(conn) => conn,
            None => lock(&self.writer).try_clone()?,
        };
        Ok(Reader {
            conn: Some(conn),
            pool: &self.readers,
            max_size: self.read_pool_size,
        })
    }

    fn summary_page(
        conn: &Connection,
        mut rows: Vec<(SpanSummary, UsageTotals)>,
        total_count: i64,
        trace_count: i64,
    ) -> Result<SpanPage> {
        restore_plain(conn, rows.iter_mut().map(|(span, _)| &mut span.status_message))?;
        for (span, _) in &mut rows {
            if let Some((end, _)) = span.status_message.char_indices().nth(SUMMARY_MESSAGE_CHARS) {
                span.status_message.truncate(end);
            }
        }
        Ok(SpanPage { rows, total_count, trace_count })
    }

    /// Upserts by `span_id`; a span exported twice keeps its latest copy and events.
    pub fn insert_spans(&self, spans: Vec<SpanRecord>) -> Result<usize> {
        if spans.is_empty() {
            return Ok(0);
        }
        Ok(self.insert_batch(spans, Vec::new(), Vec::new(), Vec::new())?.spans)
    }

    /// Loads every `span_id` currently in `spans` in one columnar scan so bulk
    /// migrations can skip already-present rows without per-batch table scans.
    pub fn existing_span_ids(&self) -> Result<HashSet<String>> {
        let conn = self.reader()?;
        let mut stmt = conn.prepare("SELECT span_id FROM spans")?;
        let mut ids = HashSet::new();
        let rows = stmt.query_map([], |row| row.get::<_, String>(0))?;
        for row in rows {
            ids.insert(row?);
        }
        Ok(ids)
    }

    /// Earliest non-empty `service_name` seen for each `trace_id`.
    pub fn trace_service_names(&self) -> Result<HashMap<String, String>> {
        let conn = self.reader()?;
        let mut stmt = conn.prepare(
            "SELECT trace_id, arg_min(service_name, start_time_ns)
             FROM spans
             WHERE service_name <> ''
             GROUP BY trace_id",
        )?;
        let rows = stmt
            .query_map([], |row| {
                Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?))
            })?
            .collect::<duckdb::Result<HashMap<_, _>>>()?;
        Ok(rows)
    }

    /// Flushes the DuckDB WAL into the main database file before closing.
    pub fn checkpoint(&self) -> Result<()> {
        let conn = lock(&self.writer);
        conn.execute_batch("CHECKPOINT;")
            .context("checkpointing otel duckdb")?;
        Ok(())
    }

    pub fn insert_metric_points(&self, points: Vec<MetricPoint>) -> Result<usize> {
        if points.is_empty() {
            return Ok(0);
        }
        Ok(self.insert_batch(Vec::new(), points, Vec::new(), Vec::new())?.metrics)
    }

    pub fn insert_logs(&self, logs: Vec<LogEntry>) -> Result<usize> {
        if logs.is_empty() {
            return Ok(0);
        }
        Ok(self.insert_batch(Vec::new(), Vec::new(), logs, Vec::new())?.logs)
    }

    pub fn insert_span_events(&self, events: Vec<SpanEventRecord>) -> Result<usize> {
        if events.is_empty() {
            return Ok(0);
        }
        Ok(self.insert_batch(Vec::new(), Vec::new(), Vec::new(), events)?.events)
    }

    /// Writes an accumulated mega-batch of spans, metric points, logs, and standalone
    /// span events in a single DuckDB transaction.
    pub fn insert_batch(
        &self,
        spans: Vec<SpanRecord>,
        metrics: Vec<MetricPoint>,
        logs: Vec<LogEntry>,
        extra_events: Vec<SpanEventRecord>,
    ) -> Result<Inserted> {
        if spans.is_empty() && metrics.is_empty() && logs.is_empty() && extra_events.is_empty() {
            return Ok(Inserted::default());
        }
        if self.is_invalidated() {
            anyhow::bail!("duckdb database has been fatally invalidated");
        }

        // Deduplicate within the incoming batch so duplicate retries keep their latest copy.
        let mut latest: HashMap<String, SpanRecord> = HashMap::with_capacity(spans.len());
        for span in spans {
            latest.insert(span.span_id.clone(), span);
        }

        let batch_preserves_simple_roots = if self.simple_roots.load(Ordering::Relaxed)
            != SIMPLE_ROOTS_FALSE
            && !latest.is_empty()
        {
            let mut root_counts: HashMap<&str, usize> = HashMap::new();
            for s in latest.values() {
                let count = root_counts.entry(s.trace_id.as_str()).or_insert(0);
                if s.parent_span_id.as_deref().is_none_or(str::is_empty) {
                    *count += 1;
                }
            }
            root_counts.values().all(|&c| c == 1)
        } else {
            true
        };

        let mut conn = lock(&self.writer);
        if self.is_invalidated() {
            anyhow::bail!("duckdb database has been fatally invalidated");
        }
        if !conn.is_autocommit() {
            let _ = conn.execute_batch("ROLLBACK;");
        }

        let mut colliding_ids = known_span_ids(&conn, latest.keys())?;
        let created = latest.len() - colliding_ids.len();
        for span_id in outdated_imports(&conn, &latest, &colliding_ids)? {
            latest.remove(&span_id);
            colliding_ids.remove(&span_id);
        }
        // The row of one that was deleted since can have left events behind.
        let recent = lock(&self.recent_span_ids);
        colliding_ids.extend(latest.keys().filter(|id| recent.contains(id)).cloned());
        drop(recent);
        let colliding_ids: Vec<&str> = colliding_ids.iter().map(String::as_str).collect();

        let change = self.next_change();
        let result = insert_rows(
            &mut conn,
            &self.text_ids,
            &latest,
            &colliding_ids,
            &metrics,
            &logs,
            &extra_events,
            change,
        );

        let result = self.record_if_fatal(result);
        if result.is_err()
            && !self.is_invalidated()
            && !conn.is_autocommit()
            && let Err(rollback_err) = conn.execute_batch("ROLLBACK;")
        {
            let rollback_err = anyhow::Error::from(rollback_err);
            if is_fatal_invalidation_error(&rollback_err) {
                self.mark_invalidated(&rollback_err.to_string());
            }
        }
        if result.is_ok() {
            if !latest.is_empty() {
                self.publish_change(change);
                let mut recent = lock(&self.recent_span_ids);
                for span_id in latest.keys() {
                    recent.record(span_id);
                }
            }
            if !batch_preserves_simple_roots {
                self.simple_roots
                    .store(SIMPLE_ROOTS_FALSE, Ordering::Release);
            }
        }
        result.map(|()| Inserted {
            spans: latest.len(),
            created,
            metrics: metrics.len(),
            logs: logs.len(),
            events: extra_events.len(),
        })
    }

    /// The final scores of `trace_ids`, or of every trace when there are none.
    pub fn list_trace_scores(
        &self,
        trace_ids: &[String],
        span_id: &str,
    ) -> Result<Vec<TraceScoreRow>> {
        if !self.table_exists("eval_scores")? {
            return Ok(Vec::new());
        }
        let conn = self.reader()?;
        let of_traces = if trace_ids.is_empty() {
            "TRUE".into()
        } else {
            format!("trace_id IN ({})", vec!["?"; trace_ids.len()].join(", "))
        };
        let mut stmt = conn.prepare(&format!(
            "SELECT source_type, source_id, trace_id, score, metrics::VARCHAR, created_at_ms,
                (SELECT e.span_count FROM trajectory_evals e
                 WHERE source_type = 'trajectory' AND e.trace_id = eval_scores.trace_id
                   AND e.updated_at_ms = eval_scores.created_at_ms)
             FROM eval_scores
             WHERE {of_traces} AND (? = '' OR source_id = ?)
               AND ((source_type = 'span' AND EXISTS (
                    SELECT 1 FROM span_evals e WHERE e.span_id = source_id AND e.has_score
               )) OR (source_type = 'trajectory' AND EXISTS (
                    SELECT 1 FROM trajectory_evals e WHERE e.trace_id = eval_scores.trace_id AND e.has_trajectory
               )))
             ORDER BY created_at_ms ASC"
        ))?;
        let args = trace_ids.iter().map(String::as_str).chain([span_id, span_id]);
        let rows = stmt
            .query_map(params_from_iter(args), |row| {
                Ok(TraceScoreRow {
                    span_count: row.get(6)?,
                    source_type: row.get(0)?,
                    source_id: row.get(1)?,
                    trace_id: row.get(2)?,
                    score: row.get(3)?,
                    metrics_json: row.get(4)?,
                    created_at_ms: row.get(5)?,
                })
            })?
            .collect::<duckdb::Result<Vec<_>>>()?;
        Ok(rows)
    }

    /// What the traces and scores since `since_ns` show, and each check's result between
    /// `previous_ns` and then.
    pub fn capability_health(
        &self,
        capability_id: &str,
        previous_ns: i64,
        since_ns: i64,
    ) -> Result<CapabilityHealth> {
        let conn = self.reader()?;
        let mut health = conn.query_row(
            "SELECT
                COUNT(DISTINCT trace_id),
                COUNT(DISTINCT trace_id) FILTER (WHERE status_code = 2),
                AVG(duration_ns) FILTER (WHERE parent_span_id IS NULL),
                COUNT(*),
                quantile_cont(duration_ns, 0.95) FILTER (WHERE parent_span_id IS NULL)
             FROM spans
             WHERE start_time_ns >= ? AND (? = '' OR capability_id = ?)",
            params![since_ns, capability_id, capability_id],
            read_health_counts,
        )?;
        if !self.table_exists("check_scores")? {
            return Ok(health);
        }
        // A span scored again counts once in a period, with its last score there. The first row,
        // without a name, is the score of the spans themselves.
        let mut stmt = conn.prepare(
            "WITH picked AS (
                SELECT source_id, created_at_ms, score, created_at_ms >= ?1 AS is_current
                FROM eval_scores
                WHERE source_type = 'span' AND created_at_ms >= ?2
                  AND (?3 = '' OR source_id IN (SELECT span_id FROM spans WHERE capability_id = ?3))
             ), latest AS MATERIALIZED (
                SELECT source_id, is_current, max(created_at_ms) AS at_ms,
                    arg_max_null(score, created_at_ms) AS score
                FROM picked GROUP BY source_id, is_current
             ), numbers AS (
                SELECT NULL AS name, score, is_current FROM latest
                UNION ALL
                SELECT c.name, c.score, is_current
                FROM latest l JOIN check_scores c ON c.span_id = l.source_id AND c.created_at_ms = l.at_ms
             )
             SELECT name,
                COUNT(score) FILTER (WHERE is_current) AS scored,
                AVG(score) FILTER (WHERE is_current),
                AVG((score >= 0.5)::INTEGER) FILTER (WHERE is_current),
                AVG(score) FILTER (WHERE NOT is_current),
                AVG((score >= 0.5)::INTEGER) FILTER (WHERE NOT is_current)
             FROM numbers GROUP BY name HAVING scored > 0 ORDER BY name NULLS FIRST",
        )?;
        let rows = stmt.query_map(
            params![since_ns / 1_000_000, previous_ns / 1_000_000, capability_id],
            |row| {
                let name: Option<String> = row.get(0)?;
                Ok((
                    name.is_none(),
                    HealthMetricRow {
                        name: name.unwrap_or_default(),
                        scored: row.get(1)?,
                        avg_score: row.get(2)?,
                        pass_rate: row.get(3)?,
                        previous_avg_score: row.get(4)?,
                        previous_pass_rate: row.get(5)?,
                    },
                ))
            },
        )?;
        for row in rows {
            let (is_total, metric) = row?;
            if is_total {
                health.scored = metric.scored;
                health.avg_score = metric.avg_score;
                health.pass_rate = metric.pass_rate;
            } else {
                health.metrics.push(metric);
            }
        }
        Ok(health)
    }

    pub fn list_failures(
        &self,
        capability_id: &str,
        since_ns: i64,
        limit: i64,
    ) -> Result<Vec<FailureRowData>> {
        let has_evals = self.table_exists("span_evals")?;
        let reader = self.reader()?;
        let conn = reader.unchecked_transaction()?;
        let cap = if capability_id.is_empty() {
            "TRUE"
        } else {
            "capability_id = ?"
        };
        let (join, metrics, failed) = if has_evals {
            (
                "LEFT JOIN span_evals e ON e.span_id = s.span_id",
                "COALESCE(e.metrics::VARCHAR, '{}')",
                "s.status_code = 2 OR e.score < 0.5 OR EXISTS (
                    SELECT 1 FROM json_each(e.metrics) m
                    WHERE try_cast(json_extract(m.value, '$.score') AS DOUBLE) < 0.5
                )",
            )
        } else {
            ("", "'{}'", "s.status_code = 2")
        };
        let sql = format!(
            "SELECT s.trace_id, s.status_message, s.name, {metrics}
             FROM spans s {join}
             WHERE s.start_time_ns >= ? AND {cap} AND ({failed})
             ORDER BY s.start_time_ns DESC LIMIT ?"
        );
        let mut stmt = conn.prepare(&sql)?;
        let map = |row: &Row<'_>| {
            let metrics: String = row.get(3)?;
            let parsed: Value = serde_json::from_str(&metrics).unwrap_or_default();
            let failed: Vec<Value> = parsed
                .as_object()
                .into_iter()
                .flatten()
                .filter_map(|(name, metric)| {
                    let score = metric.get("score")?.as_f64()?;
                    (score < 0.5).then(|| {
                        serde_json::json!({
                            "metric": name, "score": score,
                            "reason": metric.get("reason").and_then(Value::as_str).unwrap_or("")
                        })
                    })
                })
                .collect();
            let name: String = row.get(2)?;
            Ok(FailureRowData {
                trace_id: row.get(0)?,
                summary: row.get(1)?,
                tools_json: serde_json::json!([name]).to_string(),
                failed_scores_json: serde_json::json!(failed).to_string(),
            })
        };
        let mut rows = if capability_id.is_empty() {
            stmt.query_map(params![since_ns, limit], map)?
                .collect::<duckdb::Result<Vec<_>>>()?
        } else {
            stmt.query_map(params![since_ns, capability_id, limit], map)?
                .collect::<duckdb::Result<Vec<_>>>()?
        };
        restore_plain(&conn, rows.iter_mut().map(|row| &mut row.summary))?;
        Ok(rows)
    }

    /// Old rows that still wait are out of reach of a change to all spans of a connector.
    fn check_complete(&self) -> Result<()> {
        anyhow::ensure!(
            self.is_complete(),
            "the older spans of this project are being moved; try again later"
        );
        Ok(())
    }

    pub fn delete_connector_spans(&self, credential_id: &str) -> Result<i64> {
        let mut conn = lock(&self.writer);
        self.check_complete()?;
        let tx = conn.transaction()?;
        for table in ["texts", "span_events"] {
            tx.execute(
                &format!(
                    "DELETE FROM {table} WHERE span_id IN (
                         SELECT span_id FROM spans WHERE {CONNECTOR_CREDENTIAL} = ?
                     )"
                ),
                params![credential_id],
            )?;
        }
        let changed = tx.execute(
            &format!("DELETE FROM spans WHERE {CONNECTOR_CREDENTIAL} = ?"),
            params![credential_id],
        )?;
        tx.commit()?;
        Ok(changed as i64)
    }

    pub fn connector_span_groups(&self, credential_id: &str) -> Result<Vec<ConnectorSpanGroup>> {
        let conn = self.reader()?;
        let mut stmt = conn.prepare(&format!(
            "SELECT {agent}, name, {capability}, count(*)
             FROM spans
             WHERE {CONNECTOR_CREDENTIAL} = ?
             GROUP BY ALL
             ORDER BY ALL",
            agent = connector_agent(),
            capability = connector_capability(),
        ))?;
        let groups = stmt
            .query_map([credential_id], |row| {
                Ok(ConnectorSpanGroup {
                    agent_key: row.get(0)?,
                    span_name: row.get(1)?,
                    capability_id: row.get(2)?,
                    spans: row.get(3)?,
                })
            })?
            .collect::<duckdb::Result<Vec<_>>>()?;
        Ok(groups)
    }

    /// How many spans a connector imported, and the source traces that they name in
    /// `trace_attribute`.
    pub fn connector_source_traces(
        &self,
        credential_id: &str,
        trace_attribute: &str,
        start_gte: Option<i64>,
        start_lt: Option<i64>,
    ) -> Result<(i64, Vec<String>)> {
        let conn = self.reader()?;
        let mut stmt = conn.prepare(&format!(
            "SELECT json_extract_string(labels, ?), count(*)
             FROM spans
             WHERE {CONNECTOR_CREDENTIAL} = ? AND start_time_ns >= ? AND start_time_ns < ?
             GROUP BY 1"
        ))?;
        let rows = stmt.query_map(
            params![
                format!("$.\"{trace_attribute}\""),
                credential_id,
                start_gte.unwrap_or(i64::MIN),
                start_lt.unwrap_or(i64::MAX)
            ],
            |row| Ok((row.get::<_, Option<String>>(0)?, row.get::<_, i64>(1)?)),
        )?;
        let (mut spans, mut traces) = (0, Vec::new());
        for row in rows {
            let (trace, count) = row?;
            spans += count;
            traces.extend(trace);
        }
        Ok((spans, traces))
    }

    /// Returns how many spans changed capability.
    pub fn relabel_connector_spans(
        &self,
        credential_id: &str,
        groups: &[ConnectorSpanGroup],
    ) -> Result<i64> {
        if groups.is_empty() {
            return Ok(0);
        }
        let mut conn = lock(&self.writer);
        self.check_complete()?;
        let change = self.next_change();
        let tx = conn.transaction()?;
        let mut args: Vec<SqlValue> = Vec::with_capacity(groups.len() * 4 + 1);
        for group in groups {
            // A null removes the key.
            let capability = Some(&group.capability_id).filter(|id| !id.is_empty());
            let patch = serde_json::json!({ "overmind.capability.id": capability }).to_string();
            for value in [
                &group.span_name,
                &group.agent_key,
                &group.capability_id,
                &patch,
            ] {
                args.push(SqlValue::Text(value.clone()));
            }
        }
        args.push(SqlValue::Text(credential_id.to_string()));
        let rows =
            vec!["(?::VARCHAR, ?::VARCHAR, ?::VARCHAR, ?::VARCHAR)"; groups.len()].join(", ");
        let changed = tx.execute(
            &format!(
                "UPDATE spans
                 SET attributes = json_merge_patch(attributes, wanted.patch::JSON),
                     labels = json_merge_patch(labels, wanted.patch::JSON),
                     capability_id = COALESCE(
                         NULLIF(wanted.capability, ''),
                         NULLIF(json_extract_string(resource_attrs, '$.\"overmind.capability.id\"'), '')
                     ),
                     change_seq = {change}
                 FROM (VALUES {rows}) AS wanted(span_name, agent, capability, patch)
                 WHERE {CONNECTOR_CREDENTIAL} = ? AND name = wanted.span_name
                   AND {agent} = wanted.agent AND {capability} <> wanted.capability",
                agent = connector_agent(),
                capability = connector_capability(),
            ),
            params_from_iter(args),
        )?;
        tx.commit()?;
        self.publish_change(change);
        Ok(changed as i64)
    }

    pub(crate) fn table_exists(&self, name: &str) -> Result<bool> {
        let conn = self.reader()?;
        let found: Option<String> = conn
            .query_row(
                "SELECT table_name FROM information_schema.tables WHERE table_name = ?",
                params![name],
                |row| row.get(0),
            )
            .optional()?;
        Ok(found.is_some())
    }

    pub fn list_spans(&self, req: &ListTracesRequest, offset: i64, limit: i64) -> Result<SpanPage> {
        let filters = ListFilters::new(req);
        let row_where = filters.span.join(" AND ");
        let reader = self.reader()?;
        let conn = reader.unchecked_transaction()?;

        if req.all_spans {
            let usage_where = filters
                .usage
                .join(" AND ")
                .replace("u_tokens", "total_tokens")
                .replace("u_cost", "cost");
            let trace_where = filters.trace.join(" AND ").replace("{source}", "spans");
            let where_sql = format!("{row_where} AND {usage_where} AND {trace_where}");
            let mut args = Vec::new();
            args.extend(filters.span_args);
            args.extend(filters.usage_args);
            args.extend(filters.trace_args);

            let (total_count, trace_count): (i64, i64) = conn.query_row(
                &format!("SELECT count(*), count(DISTINCT trace_id) FROM spans WHERE {where_sql}"),
                params_from_iter(args.iter()),
                |row| Ok((row.get(0)?, row.get(1)?)),
            )?;
            if total_count == 0 || offset >= total_count {
                return Ok(SpanPage {
                    total_count,
                    trace_count,
                    ..Default::default()
                });
            }

            let order_sql = list_order_for(req, false);
            let mut page_args = args;
            page_args.push(SqlValue::BigInt(limit));
            page_args.push(SqlValue::BigInt(offset));
            let mut stmt = conn.prepare(&format!(
                "WITH page_ids AS (
                     SELECT span_id
                     FROM spans
                     WHERE {where_sql}
                     ORDER BY {order_sql}
                     LIMIT ? OFFSET ?
                 )
                 SELECT {SUMMARY_SELECT}, total_tokens, cost, cache_read_tokens, model
                 FROM spans
                 WHERE span_id IN (SELECT span_id FROM page_ids)
                 ORDER BY {order_sql}"
            ))?;
            let rows = stmt
                .query_map(params_from_iter(page_args.iter()), |row| {
                    Ok((read_summary(row)?, read_usage(row, SUMMARY_COLUMNS)?))
                })?
                .collect::<duckdb::Result<Vec<_>>>()?;
            return Self::summary_page(&conn, rows, total_count, trace_count);
        }

        let order_needs_usage = matches!(
            req.order_by.as_known(),
            Some(
                OrderField::ORDER_FIELD_TOTAL_TOKENS
                    | OrderField::ORDER_FIELD_TOTAL_COST
                    | OrderField::ORDER_FIELD_MODEL
            )
        );
        let has_usage_filter = filters.usage.len() > 1;
        let has_trace_filter = filters.trace.len() > 1;

        // Fast path: every trace has a single root span and no trace-usage filter/sort is active.
        // Avoids any full-table ROW_NUMBER() window partition or full-table usage aggregation.
        if !has_usage_filter
            && !has_trace_filter
            && !order_needs_usage
            && self.is_simple_roots(&conn)?
        {
            let root_where =
                format!("(parent_span_id IS NULL OR parent_span_id = '') AND {row_where}");
            let total_count: i64 = conn.query_row(
                &format!("SELECT CAST(count(*) AS BIGINT) FROM spans WHERE {root_where}"),
                params_from_iter(filters.span_args.iter()),
                |row| row.get(0),
            )?;
            if total_count == 0 || offset >= total_count {
                return Ok(SpanPage {
                    total_count,
                    trace_count: total_count,
                    ..Default::default()
                });
            }

            let order_sql = list_order_for(req, false);
            let mut page_args = filters.span_args;
            page_args.push(SqlValue::BigInt(limit));
            page_args.push(SqlValue::BigInt(offset));
            let mut stmt = conn.prepare(&format!(
                "WITH page_ids AS (
                     SELECT span_id
                     FROM spans
                     WHERE {root_where}
                     ORDER BY {order_sql}
                     LIMIT ? OFFSET ?
                 )
                 SELECT {SUMMARY_SELECT}
                 FROM spans
                 WHERE span_id IN (SELECT span_id FROM page_ids)
                 ORDER BY {order_sql}"
            ))?;
            let spans = stmt
                .query_map(params_from_iter(page_args.iter()), read_summary)?
                .collect::<duckdb::Result<Vec<_>>>()?;
            let trace_ids: Vec<String> = spans.iter().map(|s| s.trace_id.clone()).collect();
            let mut usage_map = fetch_trace_usage(&conn, &trace_ids)?;
            let rows = spans
                .into_iter()
                .map(|span| {
                    let usage = usage_map.remove(&span.trace_id).unwrap_or_default();
                    (span, usage)
                })
                .collect();
            return Self::summary_page(&conn, rows, total_count, total_count);
        }

        // Filters may reference attributes or arrival time omitted from the narrow head projection.
        let row_where = if filters.span.len() > 1 {
            format!("span_id IN (SELECT span_id FROM spans WHERE {row_where})")
        } else {
            row_where
        };

        // Narrow-column head-only path when orphan/multi-root traces exist, still avoiding
        // full-table JSON materialization and full-table usage aggregation.
        if !has_usage_filter && !has_trace_filter && !order_needs_usage {
            let order_sql = list_order_for(req, false);
            let mut page_args = filters.span_args.clone();
            page_args.push(SqlValue::BigInt(limit));
            page_args.push(SqlValue::BigInt(offset));
            let mut stmt = conn.prepare(&format!(
                "WITH heads AS (
                     SELECT span_id, trace_id, name, start_time_ns, duration_ns,
                            status_code, service_name
                     FROM spans
                     QUALIFY row_number() OVER (
                         PARTITION BY trace_id
                         ORDER BY (parent_span_id IS NULL OR parent_span_id = '') DESC,
                                  start_time_ns, span_id
                     ) = 1
                 ),
                 page AS (
                     SELECT span_id, count(*) OVER () AS total_count,
                            row_number() OVER (ORDER BY {order_sql}) AS rn
                     FROM heads
                     WHERE {row_where}
                     ORDER BY {order_sql}
                     LIMIT ? OFFSET ?
                 )
                 SELECT {SUMMARY_SELECT}, total_count
                 FROM page JOIN spans USING (span_id)
                 ORDER BY rn"
            ))?;
            let mut total_count = 0;
            let spans = stmt
                .query_map(params_from_iter(page_args.iter()), |row| {
                    total_count = row.get(SUMMARY_COLUMNS)?;
                    read_summary(row)
                })?
                .collect::<duckdb::Result<Vec<_>>>()?;
            if spans.is_empty() && offset > 0 {
                total_count = conn.query_row(
                    &format!(
                        "WITH heads AS (
                             SELECT span_id, trace_id, name, start_time_ns, duration_ns,
                                    status_code, service_name
                             FROM spans
                             QUALIFY row_number() OVER (
                                 PARTITION BY trace_id
                                 ORDER BY (parent_span_id IS NULL OR parent_span_id = '') DESC,
                                          start_time_ns, span_id
                             ) = 1
                         )
                         SELECT CAST(count(*) AS BIGINT) FROM heads WHERE {row_where}"
                    ),
                    params_from_iter(filters.span_args.iter()),
                    |row| row.get(0),
                )?;
                return Ok(SpanPage {
                    total_count,
                    trace_count: total_count,
                    ..Default::default()
                });
            }
            let trace_ids: Vec<String> = spans.iter().map(|s| s.trace_id.clone()).collect();
            let mut usage_map = fetch_trace_usage(&conn, &trace_ids)?;
            let rows = spans
                .into_iter()
                .map(|span| {
                    let usage = usage_map.remove(&span.trace_id).unwrap_or_default();
                    (span, usage)
                })
                .collect();
            return Self::summary_page(&conn, rows, total_count, total_count);
        }

        // General narrow-column path for trace-level usage/model filters or usage ordering.
        // Never carries JSON columns through window partitions or aggregations.
        let usage_where = filters.usage.join(" AND ");
        let trace_where = filters.trace.join(" AND ").replace("{source}", "spans");
        let where_sql = format!("{row_where} AND {usage_where} AND {trace_where}");
        let mut args = Vec::new();
        args.extend(filters.span_args);
        args.extend(filters.usage_args);
        args.extend(filters.trace_args);

        let with_sql = "heads AS (
                SELECT span_id, trace_id, name, start_time_ns, duration_ns,
                       status_code, service_name
                FROM spans
                QUALIFY row_number() OVER (
                    PARTITION BY trace_id
                    ORDER BY (parent_span_id IS NULL OR parent_span_id = '') DESC,
                             start_time_ns, span_id
                ) = 1
            ),
            usage_agg AS (
                SELECT trace_id,
                       SUM(total_tokens) AS u_tokens,
                       ROUND(SUM(cost), 6) AS u_cost,
                       SUM(cache_read_tokens) AS u_cache,
                       arg_min(model, start_time_ns)
                           FILTER (WHERE model IS NOT NULL) AS u_model
                FROM spans
                GROUP BY trace_id
            ),
            base AS (
                SELECT h.*, u.u_tokens, u.u_cost, u.u_cache, u.u_model
                FROM heads h
                JOIN usage_agg u USING (trace_id)
            )";
        let order_sql = list_order_for(req, true);
        let mut page_args = args.clone();
        page_args.push(SqlValue::BigInt(limit));
        page_args.push(SqlValue::BigInt(offset));
        let mut stmt = conn.prepare(&format!(
            "WITH {with_sql},
             page AS (
                 SELECT span_id, u_tokens, u_cost, u_cache, u_model,
                        count(*) OVER () AS total_count,
                        row_number() OVER (ORDER BY {order_sql}) AS rn
                 FROM base
                 WHERE {where_sql}
                 ORDER BY {order_sql}
                 LIMIT ? OFFSET ?
             )
             SELECT {SUMMARY_SELECT}, u_tokens, u_cost, u_cache, u_model, total_count
             FROM page JOIN spans USING (span_id)
             ORDER BY rn"
        ))?;
        let mut total_count = 0;
        let rows = stmt
            .query_map(params_from_iter(page_args.iter()), |row| {
                total_count = row.get(SUMMARY_COLUMNS + 4)?;
                Ok((read_summary(row)?, read_usage(row, SUMMARY_COLUMNS)?))
            })?
            .collect::<duckdb::Result<Vec<_>>>()?;

        if rows.is_empty() && offset > 0 {
            total_count = conn.query_row(
                &format!(
                    "WITH {with_sql} SELECT CAST(count(*) AS BIGINT) FROM base WHERE {where_sql}"
                ),
                params_from_iter(args.iter()),
                |row| row.get(0),
            )?;
        }
        Self::summary_page(&conn, rows, total_count, total_count)
    }

    pub fn list_metrics(
        &self,
        req: &ListMetricsRequest,
        offset: i64,
        limit: i64,
    ) -> Result<MetricPage> {
        let mut clauses = vec!["TRUE".to_string()];
        let mut args = Vec::new();
        if !req.trace_id.is_empty() {
            clauses.push("trace_id = ?".into());
            args.push(SqlValue::Text(req.trace_id.clone()));
        }
        if !req.span_id.is_empty() {
            clauses.push("span_id = ?".into());
            args.push(SqlValue::Text(req.span_id.clone()));
        }
        if !req.name_contains.is_empty() {
            clauses.push("strpos(lower(metric_name), lower(?)) > 0".into());
            args.push(SqlValue::Text(req.name_contains.clone()));
        }
        if !req.metric_type.is_empty() {
            clauses.push("metric_type = ?".into());
            args.push(SqlValue::Text(req.metric_type.clone()));
        }
        push_service_filter(&mut clauses, &mut args, &req.service_names);
        push_time_filter(
            &mut clauses,
            &mut args,
            "time_ns",
            req.start_time_ns_gte,
            req.start_time_ns_lte,
        );

        let where_sql = clauses.join(" AND ");
        let conn = self.reader()?;
        let mut page_args = args.clone();
        page_args.push(SqlValue::BigInt(limit));
        page_args.push(SqlValue::BigInt(offset));

        let mut stmt = conn.prepare(&format!(
            "SELECT {METRIC_SELECT}, count(*) OVER ()
             FROM metric_points WHERE {where_sql}
             ORDER BY time_ns DESC, metric_name ASC LIMIT ? OFFSET ?"
        ))?;
        let mut total_count = 0;
        let points = stmt
            .query_map(params_from_iter(page_args.iter()), |row| {
                total_count = row.get(23)?;
                read_metric(row)
            })?
            .collect::<duckdb::Result<Vec<_>>>()?;
        if points.is_empty() && offset > 0 {
            total_count = conn.query_row(
                &format!("SELECT count(*) FROM metric_points WHERE {where_sql}"),
                params_from_iter(args.iter()),
                |row| row.get(0),
            )?;
        }
        Ok(MetricPage {
            points,
            total_count,
        })
    }

    pub fn list_events(
        &self,
        req: &ListEventsRequest,
        offset: i64,
        limit: i64,
    ) -> Result<EventPage> {
        let mut clauses = vec!["TRUE".to_string()];
        let mut args = Vec::new();
        if !req.trace_id.is_empty() {
            clauses.push("trace_id = ?".into());
            args.push(SqlValue::Text(req.trace_id.clone()));
        }
        if !req.span_id.is_empty() {
            clauses.push("span_id = ?".into());
            args.push(SqlValue::Text(req.span_id.clone()));
        }
        if !req.name_contains.is_empty() {
            clauses.push("strpos(lower(name), lower(?)) > 0".into());
            args.push(SqlValue::Text(req.name_contains.clone()));
        }
        push_service_filter(&mut clauses, &mut args, &req.service_names);
        push_time_filter(
            &mut clauses,
            &mut args,
            "time_ns",
            req.start_time_ns_gte,
            req.start_time_ns_lte,
        );

        let where_sql = clauses.join(" AND ");
        let reader = self.reader()?;
        let conn = reader.unchecked_transaction()?;
        let mut page_args = args.clone();
        page_args.push(SqlValue::BigInt(limit));
        page_args.push(SqlValue::BigInt(offset));

        let mut stmt = conn.prepare(&format!(
            "SELECT {EVENT_SELECT}, count(*) OVER ()
             FROM span_events WHERE {where_sql}
             ORDER BY time_ns DESC, span_id DESC LIMIT ? OFFSET ?"
        ))?;
        let mut total_count = 0;
        let mut events = stmt
            .query_map(params_from_iter(page_args.iter()), |row| {
                total_count = row.get(8)?;
                read_event(row)
            })?
            .collect::<duckdb::Result<Vec<_>>>()?;
        if events.is_empty() && offset > 0 {
            total_count = conn.query_row(
                &format!("SELECT count(*) FROM span_events WHERE {where_sql}"),
                params_from_iter(args.iter()),
                |row| row.get(0),
            )?;
        }
        restore_events(&conn, &mut events)?;
        Ok(EventPage {
            events,
            total_count,
        })
    }

    pub fn list_logs(&self, req: &ListLogsRequest, offset: i64, limit: i64) -> Result<LogPage> {
        let mut clauses = vec!["TRUE".to_string()];
        let mut args = Vec::new();
        if !req.trace_id.is_empty() {
            clauses.push("trace_id = ?".into());
            args.push(SqlValue::Text(req.trace_id.clone()));
        }
        if !req.span_id.is_empty() {
            clauses.push("span_id = ?".into());
            args.push(SqlValue::Text(req.span_id.clone()));
        }
        if !req.body_contains.is_empty() {
            clauses.push(
                // The end of a match can be in the next part.
                "CASE WHEN json_extract(body, '$.\"$text\"[0]') IS NULL
                 THEN strpos(lower(body::VARCHAR), lower(?)) > 0
                 ELSE json_extract(body, '$.\"$text\"[0]')::BIGINT IN (
                     SELECT a.id
                     FROM texts a LEFT JOIN texts b
                       ON b.span_id IS NULL AND b.id = a.id AND b.part = a.part + 1
                     WHERE a.span_id IS NULL
                       AND strpos(lower(a.body || COALESCE(left(b.body, 1000), '')), lower(?)) > 0
                 ) END"
                    .into(),
            );
            args.extend([(); 2].map(|()| SqlValue::Text(req.body_contains.clone())));
        }
        if let Some(severity) = req.severity_min {
            clauses.push("severity_number >= ?".into());
            args.push(SqlValue::Int(severity));
        }
        push_service_filter(&mut clauses, &mut args, &req.service_names);
        push_time_filter(
            &mut clauses,
            &mut args,
            "time_ns",
            req.start_time_ns_gte,
            req.start_time_ns_lte,
        );

        let where_sql = clauses.join(" AND ");
        let reader = self.reader()?;
        let conn = reader.unchecked_transaction()?;
        let mut page_args = args.clone();
        page_args.push(SqlValue::BigInt(limit));
        page_args.push(SqlValue::BigInt(offset));

        let mut stmt = conn.prepare(&format!(
            "SELECT {LOG_SELECT}, count(*) OVER ()
             FROM logs WHERE {where_sql}
             ORDER BY time_ns DESC, received_at_ms DESC LIMIT ? OFFSET ?"
        ))?;
        let mut total_count = 0;
        let mut logs = stmt
            .query_map(params_from_iter(page_args.iter()), |row| {
                total_count = row.get(13)?;
                read_log(row)
            })?
            .collect::<duckdb::Result<Vec<_>>>()?;
        if logs.is_empty() && offset > 0 {
            total_count = conn.query_row(
                &format!("SELECT count(*) FROM logs WHERE {where_sql}"),
                params_from_iter(args.iter()),
                |row| row.get(0),
            )?;
        }
        restore_logs(&conn, &mut logs)?;
        Ok(LogPage { logs, total_count })
    }

    /// Every span of one trace, ordered by start time.
    pub fn trace_spans(&self, trace_id: &str) -> Result<Vec<SpanRecord>> {
        self.first_trace_spans(trace_id, i64::MAX)
    }

    pub fn first_trace_spans(&self, trace_id: &str, limit: i64) -> Result<Vec<SpanRecord>> {
        let reader = self.reader()?;
        let conn = reader.unchecked_transaction()?;
        let mut stmt = conn.prepare(&format!(
            "SELECT {SPAN_SELECT} FROM spans WHERE trace_id = ? ORDER BY start_time_ns, span_id
             LIMIT ?"
        ))?;
        let mut spans = stmt
            .query_map(params![trace_id, limit], read_span)?
            .collect::<duckdb::Result<Vec<_>>>()?;
        restore_spans(&conn, &mut spans)?;
        Ok(spans)
    }

    pub fn service_names(&self) -> Result<Vec<String>> {
        self.strings(
            "SELECT DISTINCT service_name FROM (
                 SELECT service_name FROM spans
                 UNION ALL
                 SELECT service_name FROM metric_points
                 UNION ALL
                 SELECT service_name FROM logs
             ) WHERE service_name <> '' ORDER BY 1",
        )
    }

    pub fn model_names(&self) -> Result<Vec<String>> {
        self.strings("SELECT DISTINCT model FROM spans WHERE model IS NOT NULL ORDER BY 1")
    }

    pub fn telemetry_metrics(
        &self,
        req: &GetTelemetryMetricsRequest,
    ) -> Result<TelemetryMetricsData> {
        let mut clauses = vec!["TRUE".to_string()];
        let mut args = Vec::new();
        push_service_filter(&mut clauses, &mut args, &req.service_names);
        push_string_filter(&mut clauses, &mut args, "model", &req.models);
        push_time_filter(
            &mut clauses,
            &mut args,
            "start_time_ns",
            req.start_time_ns,
            req.end_time_ns,
        );
        let where_sql = clauses.join(" AND ");
        let cte = format!(
            "WITH filtered AS (
                SELECT
                    trace_id,
                    service_name,
                    model,
                    start_time_ns,
                    CAST(duration_ns AS DOUBLE) / 1000000.0 AS duration_ms,
                    status_code,
                    CASE WHEN usage IS NOT NULL THEN COALESCE(
                        TRY_CAST(json_extract_string(usage, '$.\"gen_ai.usage.input_tokens\"') AS BIGINT),
                        0
                    ) ELSE 0 END AS input_tokens,
                    CASE WHEN usage IS NOT NULL THEN COALESCE(
                        TRY_CAST(json_extract_string(usage, '$.\"gen_ai.usage.output_tokens\"') AS BIGINT),
                        0
                    ) ELSE 0 END AS output_tokens,
                    COALESCE(total_tokens, 0) AS total_tokens,
                    cost
                FROM spans
                WHERE {where_sql}
            )"
        );

        let conn = self.reader()?;
        let (
            total_traces,
            total_spans,
            error_spans,
            p50_duration_ms,
            p95_duration_ms,
            p99_duration_ms,
            avg_duration_ms,
            total_input_tokens,
            total_output_tokens,
            total_tokens,
            total_cost_usd,
            min_t,
            max_t,
        ) = conn.query_row(
            &format!(
                "{cte}
                 SELECT
                     CAST(approx_count_distinct(trace_id) AS BIGINT),
                     CAST(COUNT(*) AS BIGINT),
                     CAST(COUNT(*) FILTER (WHERE status_code = 2) AS BIGINT),
                     CAST(COALESCE(approx_quantile(duration_ms, 0.50), 0.0) AS DOUBLE),
                     CAST(COALESCE(approx_quantile(duration_ms, 0.95), 0.0) AS DOUBLE),
                     CAST(COALESCE(approx_quantile(duration_ms, 0.99), 0.0) AS DOUBLE),
                     CAST(COALESCE(AVG(duration_ms), 0.0) AS DOUBLE),
                     CAST(COALESCE(SUM(input_tokens), 0) AS BIGINT),
                     CAST(COALESCE(SUM(output_tokens), 0) AS BIGINT),
                     CAST(COALESCE(SUM(total_tokens), 0) AS BIGINT),
                     CAST(SUM(cost) AS DOUBLE),
                     MIN(start_time_ns),
                     MAX(start_time_ns)
                 FROM filtered"
            ),
            params_from_iter(args.iter()),
            |row| {
                Ok((
                    row.get::<_, i64>(0)?,
                    row.get::<_, i64>(1)?,
                    row.get::<_, i64>(2)?,
                    row.get::<_, f64>(3)?,
                    row.get::<_, f64>(4)?,
                    row.get::<_, f64>(5)?,
                    row.get::<_, f64>(6)?,
                    row.get::<_, i64>(7)?,
                    row.get::<_, i64>(8)?,
                    row.get::<_, i64>(9)?,
                    row.get::<_, Option<f64>>(10)?,
                    row.get::<_, Option<i64>>(11)?,
                    row.get::<_, Option<i64>>(12)?,
                ))
            },
        )?;

        let bucket_seconds = resolve_bucket_seconds(
            req.bucket_seconds,
            req.start_time_ns,
            req.end_time_ns,
            min_t,
            max_t,
        );

        if total_spans == 0 {
            return Ok(TelemetryMetricsData {
                total_traces: 0,
                total_spans: 0,
                error_spans: 0,
                error_rate: 0.0,
                p50_duration_ms: 0.0,
                p95_duration_ms: 0.0,
                p99_duration_ms: 0.0,
                avg_duration_ms: 0.0,
                total_input_tokens: 0,
                total_output_tokens: 0,
                total_tokens: 0,
                total_cost_usd: None,
                bucket_seconds,
                buckets: Vec::new(),
                by_service: Vec::new(),
                by_model: Vec::new(),
            });
        }

        let bucket_ns = bucket_seconds.saturating_mul(1_000_000_000).max(1);
        let mut bucket_args = args.clone();
        bucket_args.push(SqlValue::BigInt(bucket_ns));
        bucket_args.push(SqlValue::BigInt(bucket_ns));
        let mut bucket_stmt = conn.prepare(&format!(
            "{cte},
             bucketed AS (
                 SELECT
                     (start_time_ns // ?) * ? AS bucket_start_ns,
                     trace_id,
                     status_code,
                     duration_ms,
                     input_tokens,
                     output_tokens,
                     cost
                 FROM filtered
             )
             SELECT
                 CAST(bucket_start_ns AS BIGINT),
                 CAST(COUNT(*) AS BIGINT),
                 CAST(approx_count_distinct(trace_id) AS BIGINT),
                 CAST(COUNT(*) FILTER (WHERE status_code = 2) AS BIGINT),
                 CAST(COALESCE(approx_quantile(duration_ms, 0.50), 0.0) AS DOUBLE),
                 CAST(COALESCE(approx_quantile(duration_ms, 0.95), 0.0) AS DOUBLE),
                 CAST(COALESCE(approx_quantile(duration_ms, 0.99), 0.0) AS DOUBLE),
                 CAST(COALESCE(SUM(input_tokens), 0) AS BIGINT),
                 CAST(COALESCE(SUM(output_tokens), 0) AS BIGINT),
                 CAST(SUM(cost) AS DOUBLE)
             FROM bucketed
             GROUP BY bucket_start_ns
             ORDER BY bucket_start_ns ASC"
        ))?;
        let buckets = bucket_stmt
            .query_map(params_from_iter(bucket_args.iter()), |row| {
                Ok(TelemetryBucketData {
                    bucket_start_ns: row.get(0)?,
                    span_count: row.get(1)?,
                    trace_count: row.get(2)?,
                    error_count: row.get(3)?,
                    p50_duration_ms: row.get(4)?,
                    p95_duration_ms: row.get(5)?,
                    p99_duration_ms: row.get(6)?,
                    input_tokens: row.get(7)?,
                    output_tokens: row.get(8)?,
                    cost_usd: row.get(9)?,
                })
            })?
            .collect::<duckdb::Result<Vec<_>>>()?;

        let mut svc_stmt = conn.prepare(&format!(
            "SELECT
                 service_name,
                 CAST(approx_count_distinct(trace_id) AS BIGINT),
                 CAST(COUNT(*) AS BIGINT),
                 CAST(COUNT(*) FILTER (WHERE status_code = 2) AS BIGINT),
                 CAST(COALESCE(approx_quantile(CAST(duration_ns AS DOUBLE) / 1000000.0, 0.50), 0.0) AS DOUBLE),
                 CAST(COALESCE(approx_quantile(CAST(duration_ns AS DOUBLE) / 1000000.0, 0.95), 0.0) AS DOUBLE),
                 CAST(COALESCE(SUM(COALESCE(total_tokens, 0)), 0) AS BIGINT),
                 CAST(SUM(cost) AS DOUBLE)
             FROM spans
             WHERE {where_sql}
             GROUP BY service_name
             ORDER BY 3 DESC, service_name ASC"
        ))?;
        let by_service = svc_stmt
            .query_map(params_from_iter(args.iter()), |row| {
                let span_count: i64 = row.get(2)?;
                let error_count: i64 = row.get(3)?;
                Ok(ServiceMetricSummaryData {
                    service_name: row.get(0)?,
                    trace_count: row.get(1)?,
                    span_count,
                    error_count,
                    error_rate: ratio(error_count, span_count),
                    p50_duration_ms: row.get(4)?,
                    p95_duration_ms: row.get(5)?,
                    total_tokens: row.get(6)?,
                    cost_usd: row.get(7)?,
                })
            })?
            .collect::<duckdb::Result<Vec<_>>>()?;

        let mut model_stmt = conn.prepare(&format!(
            "{cte}
             SELECT
                 model,
                 CAST(COUNT(*) AS BIGINT),
                 CAST(COUNT(*) FILTER (WHERE status_code = 2) AS BIGINT),
                 CAST(COALESCE(approx_quantile(duration_ms, 0.50), 0.0) AS DOUBLE),
                 CAST(COALESCE(approx_quantile(duration_ms, 0.95), 0.0) AS DOUBLE),
                 CAST(COALESCE(SUM(input_tokens), 0) AS BIGINT),
                 CAST(COALESCE(SUM(output_tokens), 0) AS BIGINT),
                 CAST(SUM(cost) AS DOUBLE)
             FROM filtered
             WHERE model IS NOT NULL AND model <> ''
             GROUP BY model
             ORDER BY 2 DESC, model ASC"
        ))?;
        let by_model = model_stmt
            .query_map(params_from_iter(args.iter()), |row| {
                Ok(ModelMetricSummaryData {
                    model: row.get(0)?,
                    call_count: row.get(1)?,
                    error_count: row.get(2)?,
                    p50_duration_ms: row.get(3)?,
                    p95_duration_ms: row.get(4)?,
                    input_tokens: row.get(5)?,
                    output_tokens: row.get(6)?,
                    cost_usd: row.get(7)?,
                })
            })?
            .collect::<duckdb::Result<Vec<_>>>()?;

        Ok(TelemetryMetricsData {
            total_traces,
            total_spans,
            error_spans,
            error_rate: ratio(error_spans, total_spans),
            p50_duration_ms,
            p95_duration_ms,
            p99_duration_ms,
            avg_duration_ms,
            total_input_tokens,
            total_output_tokens,
            total_tokens,
            total_cost_usd,
            bucket_seconds,
            buckets,
            by_service,
            by_model,
        })
    }

    pub fn query_metrics(&self, req: &QueryMetricsRequest) -> Result<QueryMetricsData> {
        let mut base_clauses = vec!["TRUE".to_string()];
        let mut base_args = Vec::new();
        push_service_filter(&mut base_clauses, &mut base_args, &req.service_names);
        push_time_filter(
            &mut base_clauses,
            &mut base_args,
            "time_ns",
            req.start_time_ns,
            req.end_time_ns,
        );
        let base_where = base_clauses.join(" AND ");
        let conn = self.reader()?;

        let mut catalog_stmt = conn.prepare(&format!(
            "SELECT
                 metric_name,
                 arg_max(metric_type, time_ns),
                 arg_max(unit, time_ns),
                 arg_max(description, time_ns),
                 CAST(COUNT(*) AS BIGINT),
                 CAST(arg_max({METRIC_VAL_SQL}, time_ns) AS DOUBLE),
                 CAST(MAX(time_ns) AS BIGINT)
             FROM metric_points
             WHERE {base_where}
             GROUP BY metric_name
             ORDER BY 5 DESC, metric_name ASC"
        ))?;
        let mut catalog: Vec<MetricCatalogEntryData> = catalog_stmt
            .query_map(params_from_iter(base_args.iter()), |row| {
                Ok(MetricCatalogEntryData {
                    name: row.get(0)?,
                    kind: row.get(1)?,
                    unit: row.get(2)?,
                    description: row.get(3)?,
                    services: Vec::new(),
                    point_count: row.get(4)?,
                    latest_value: row.get(5)?,
                    latest_time_ns: row.get(6)?,
                    sparkline: Vec::new(),
                    attribute_keys: Vec::new(),
                })
            })?
            .collect::<duckdb::Result<Vec<_>>>()?;

        if !catalog.is_empty() {
            let mut services_by_metric: HashMap<String, Vec<String>> = HashMap::new();
            let mut svc_stmt = conn.prepare(&format!(
                "SELECT DISTINCT metric_name, service_name
                 FROM metric_points
                 WHERE {base_where} AND service_name <> ''
                 ORDER BY metric_name, service_name"
            ))?;
            let svc_rows = svc_stmt
                .query_map(params_from_iter(base_args.iter()), |row| {
                    Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?))
                })?
                .collect::<duckdb::Result<Vec<_>>>()?;
            for (metric, svc) in svc_rows {
                services_by_metric.entry(metric).or_default().push(svc);
            }

            let mut keys_by_metric: HashMap<String, Vec<String>> = HashMap::new();
            let mut key_stmt = conn.prepare(&format!(
                "SELECT DISTINCT metric_name, k
                 FROM (
                     SELECT metric_name, unnest(json_keys(attributes)) AS k
                     FROM metric_points
                     WHERE {base_where} AND json_type(attributes) = 'OBJECT'
                 )
                 WHERE k IS NOT NULL AND k <> ''
                 ORDER BY metric_name, k"
            ))?;
            let key_rows = key_stmt
                .query_map(params_from_iter(base_args.iter()), |row| {
                    Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?))
                })?
                .collect::<duckdb::Result<Vec<_>>>()?;
            for (metric, key) in key_rows {
                keys_by_metric.entry(metric).or_default().push(key);
            }

            let mut sparks_by_metric: HashMap<String, Vec<f64>> = HashMap::new();
            let mut spark_stmt = conn.prepare(&format!(
                "WITH scoped AS (
                     SELECT metric_name, time_ns, {METRIC_VAL_SQL} AS val
                     FROM metric_points
                     WHERE {base_where} AND ({METRIC_VAL_SQL}) IS NOT NULL
                 ),
                 bounds AS (
                     SELECT metric_name, MIN(time_ns) AS min_t, MAX(time_ns) AS max_t
                     FROM scoped
                     GROUP BY metric_name
                 ),
                 bucketed AS (
                     SELECT
                         s.metric_name,
                         CASE
                             WHEN b.max_t > b.min_t THEN
                                 LEAST(23, GREATEST(0, CAST(
                                     floor(CAST(s.time_ns - b.min_t AS DOUBLE) * 24.0 / CAST(b.max_t - b.min_t + 1 AS DOUBLE))
                                     AS BIGINT
                                 )))
                             ELSE 0
                         END AS slot,
                         CAST(AVG(s.val) AS DOUBLE) AS avg_val
                     FROM scoped s
                     JOIN bounds b USING (metric_name)
                     GROUP BY s.metric_name, slot
                 )
                 SELECT metric_name, avg_val
                 FROM bucketed
                 ORDER BY metric_name, slot ASC"
            ))?;
            let spark_rows = spark_stmt
                .query_map(params_from_iter(base_args.iter()), |row| {
                    Ok((row.get::<_, String>(0)?, row.get::<_, f64>(1)?))
                })?
                .collect::<duckdb::Result<Vec<_>>>()?;
            for (metric, val) in spark_rows {
                sparks_by_metric.entry(metric).or_default().push(val);
            }

            for entry in &mut catalog {
                if let Some(svcs) = services_by_metric.remove(&entry.name) {
                    entry.services = svcs;
                }
                if let Some(keys) = keys_by_metric.remove(&entry.name) {
                    entry.attribute_keys = keys;
                }
                if let Some(spark) = sparks_by_metric.remove(&entry.name) {
                    entry.sparkline = spark;
                }
            }
        }

        let target_name = if !req.metric_name.is_empty() {
            Some(req.metric_name.clone())
        } else {
            catalog.first().map(|c| c.name.clone())
        };
        let Some(target_name) = target_name else {
            return Ok(QueryMetricsData {
                catalog,
                selected_metric: None,
                summary: None,
                series: Vec::new(),
                histogram_buckets: Vec::new(),
                exemplars: Vec::new(),
                bucket_seconds: resolve_bucket_seconds(
                    req.bucket_seconds,
                    req.start_time_ns,
                    req.end_time_ns,
                    None,
                    None,
                ),
            });
        };

        let selected_metric = catalog.iter().find(|c| c.name == target_name).cloned();
        let metric_where = format!("{base_where} AND metric_name = ?");
        let mut metric_args = base_args.clone();
        metric_args.push(SqlValue::Text(target_name.clone()));

        let (summary_data, min_t, max_t) = conn.query_row(
            &format!(
                "SELECT
                     CAST(arg_max(val, time_ns) AS DOUBLE),
                     CAST(AVG(val) AS DOUBLE),
                     CAST(MIN(COALESCE(min, val)) AS DOUBLE),
                     CAST(MAX(COALESCE(max, val)) AS DOUBLE),
                     CAST(quantile_cont(val, 0.50) AS DOUBLE),
                     CAST(quantile_cont(val, 0.95) AS DOUBLE),
                     CAST(quantile_cont(val, 0.99) AS DOUBLE),
                     CAST(COUNT(*) AS BIGINT),
                     MIN(time_ns),
                     MAX(time_ns)
                 FROM (
                     SELECT time_ns, min, max, {METRIC_VAL_SQL} AS val
                     FROM metric_points
                     WHERE {metric_where}
                 )"
            ),
            params_from_iter(metric_args.iter()),
            |row| {
                let total_points: i64 = row.get(7)?;
                let stats = (total_points > 0).then(|| MetricSummaryStatsData {
                    latest: row.get(0).ok().flatten(),
                    avg: row.get(1).ok().flatten(),
                    min: row.get(2).ok().flatten(),
                    max: row.get(3).ok().flatten(),
                    p50: row.get(4).ok().flatten(),
                    p95: row.get(5).ok().flatten(),
                    p99: row.get(6).ok().flatten(),
                    total_points,
                });
                Ok((
                    stats,
                    row.get::<_, Option<i64>>(8)?,
                    row.get::<_, Option<i64>>(9)?,
                ))
            },
        )?;

        let bucket_seconds = resolve_bucket_seconds(
            req.bucket_seconds,
            req.start_time_ns,
            req.end_time_ns,
            min_t,
            max_t,
        );
        let bucket_ns = bucket_seconds.saturating_mul(1_000_000_000).max(1);

        let agg_expr = match req.aggregation.trim().to_ascii_lowercase().as_str() {
            "sum" => "CAST(SUM(COALESCE(double_value, CAST(int_value AS DOUBLE), sum)) AS DOUBLE)",
            "min" => "CAST(MIN(COALESCE(min, val)) AS DOUBLE)",
            "max" => "CAST(MAX(COALESCE(max, val)) AS DOUBLE)",
            "p50" => "CAST(quantile_cont(val, 0.50) AS DOUBLE)",
            "p95" => "CAST(quantile_cont(val, 0.95) AS DOUBLE)",
            "p99" => "CAST(quantile_cont(val, 0.99) AS DOUBLE)",
            "count" => "CAST(COUNT(*) AS DOUBLE)",
            _ => "CAST(AVG(val) AS DOUBLE)",
        };

        let mut series_args = vec![SqlValue::BigInt(bucket_ns), SqlValue::BigInt(bucket_ns)];
        let group_expr = match req.group_by.trim() {
            "" => {
                series_args.push(SqlValue::Text(target_name.clone()));
                "?"
            }
            "service_name" | "service.name" => "COALESCE(NULLIF(service_name, ''), 'unknown')",
            attr_key => {
                series_args.push(SqlValue::Text(json_key_path(attr_key)));
                "COALESCE(NULLIF(json_extract_string(attributes, ?), ''), '(none)')"
            }
        };
        series_args.extend(metric_args.iter().cloned());

        let mut series_stmt = conn.prepare(&format!(
            "WITH pts AS (
                 SELECT
                     (time_ns // ?) * ? AS bucket_start_ns,
                     {group_expr} AS series_label,
                     double_value,
                     int_value,
                     sum,
                     min,
                     max,
                     {METRIC_VAL_SQL} AS val
                 FROM metric_points
                 WHERE {metric_where}
             )
             SELECT
                 series_label,
                 CAST(bucket_start_ns AS BIGINT),
                 {agg_expr} AS agg_val,
                 CAST(COUNT(*) AS BIGINT)
             FROM pts
             GROUP BY series_label, bucket_start_ns
             HAVING agg_val IS NOT NULL
             ORDER BY series_label ASC, bucket_start_ns ASC"
        ))?;
        let mut series_map: BTreeMap<String, Vec<MetricSeriesPointData>> = BTreeMap::new();
        let series_rows = series_stmt
            .query_map(params_from_iter(series_args.iter()), |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    MetricSeriesPointData {
                        bucket_start_ns: row.get(1)?,
                        value: row.get(2)?,
                        count: row.get(3)?,
                    },
                ))
            })?
            .collect::<duckdb::Result<Vec<_>>>()?;
        for (label, pt) in series_rows {
            series_map.entry(label).or_default().push(pt);
        }
        let series: Vec<MetricSeriesData> = series_map
            .into_iter()
            .map(|(label, points)| MetricSeriesData { label, points })
            .collect();

        let histogram_buckets = if selected_metric
            .as_ref()
            .is_some_and(|m| m.kind == "histogram")
        {
            let mut h_stmt = conn.prepare(&format!(
                "SELECT buckets::VARCHAR
                 FROM metric_points
                 WHERE {metric_where} AND buckets IS NOT NULL"
            ))?;
            let raw_buckets = h_stmt
                .query_map(params_from_iter(metric_args.iter()), |row| {
                    row.get::<_, String>(0)
                })?
                .collect::<duckdb::Result<Vec<_>>>()?;
            aggregate_histogram_buckets(&raw_buckets)
        } else {
            Vec::new()
        };

        let mut ex_stmt = conn.prepare(&format!(
            "SELECT
                 time_ns,
                 CAST(COALESCE({METRIC_VAL_SQL}, 0.0) AS DOUBLE),
                 trace_id,
                 COALESCE(span_id, ''),
                 service_name
             FROM metric_points
             WHERE {metric_where} AND trace_id IS NOT NULL AND trace_id <> ''
             ORDER BY time_ns DESC
             LIMIT 50"
        ))?;
        let exemplars = ex_stmt
            .query_map(params_from_iter(metric_args.iter()), |row| {
                Ok(MetricExemplarData {
                    time_ns: row.get(0)?,
                    value: row.get(1)?,
                    trace_id: row.get(2)?,
                    span_id: row.get(3)?,
                    service_name: row.get(4)?,
                })
            })?
            .collect::<duckdb::Result<Vec<_>>>()?;

        Ok(QueryMetricsData {
            catalog,
            selected_metric,
            summary: summary_data,
            series,
            histogram_buckets,
            exemplars,
            bucket_seconds,
        })
    }

    fn strings(&self, sql: &str) -> Result<Vec<String>> {
        let conn = self.reader()?;
        let mut stmt = conn.prepare(sql)?;
        let values = stmt
            .query_map([], |row| row.get(0))?
            .collect::<duckdb::Result<Vec<String>>>()?;
        Ok(values)
    }
}

fn now_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|elapsed| elapsed.as_millis() as i64)
        .unwrap_or_default()
}

/// Detects DuckDB fatal errors that permanently invalidate the database instance.
pub fn is_fatal_invalidation_error(err: &anyhow::Error) -> bool {
    let lower = err.to_string().to_ascii_lowercase();
    lower.contains("database has been invalidated") || lower.contains("fatal error")
}

/// The length of a span's texts.
pub(crate) fn span_bytes(span: &SpanRecord) -> usize {
    [&span.resource_attrs, &span.attributes, &span.events, &span.links]
        .map(|value| value.to_string().len())
        .iter()
        .sum::<usize>()
        + span.status_message.len()
}

/// Each span comes with the number of its change.
pub(crate) fn append_spans<'s>(
    tx: &duckdb::Transaction<'_>,
    texts: &mut TextWriter<'_>,
    spans: impl Iterator<Item = (&'s SpanRecord, i64)>,
) -> Result<()> {
    let mut appender = tx.appender("spans")?;
    for (s, change_seq) in spans {
        let payload_bytes = span_bytes(s);
        let owner = Some(s.span_id.as_str());
        let resource = texts.row_text(owner, &s.resource_attrs)?;
        let attributes = texts.row_text(owner, &s.attributes)?;
        let status_message = texts.plain_text(Some(&s.span_id), &s.status_message)?;
        let events = texts.row_text(owner, &s.events)?;
        let links = texts.row_text(owner, &s.links)?;
        appender.append_row(params![
            s.span_id,
            s.trace_id,
            s.parent_span_id,
            s.name,
            s.kind,
            s.start_time_ns,
            s.end_time_ns,
            s.duration_ns,
            s.status_code,
            status_message,
            s.service_name,
            resource,
            s.scope_name,
            s.scope_version,
            attributes,
            events,
            links,
            s.usage.slice.as_ref().map(Value::to_string),
            s.usage.total_tokens,
            s.usage.cost,
            s.usage.cache_read_tokens,
            s.usage.model,
            s.received_at_ms,
            group_key(&s.attributes, &s.trace_id),
            span_capability(&s.attributes, &s.resource_attrs),
            span_session(&s.attributes, &s.resource_attrs),
            span_labels(&s.attributes).to_string(),
            payload_bytes as i64,
            change_seq,
        ])?;
    }
    appender.flush()?;
    Ok(())
}

fn append_span_inline_events(
    tx: &duckdb::Transaction<'_>,
    texts: &mut TextWriter<'_>,
    latest: &HashMap<String, SpanRecord>,
) -> Result<()> {
    let has_inline_events = latest
        .values()
        .any(|s| s.events.as_array().is_some_and(|events| !events.is_empty()));
    if !has_inline_events {
        return Ok(());
    }
    let mut event_appender = tx.appender("span_events")?;
    for s in latest.values() {
        let Some(events) = s.events.as_array() else {
            continue;
        };
        for event in events {
            let name = event
                .get("name")
                .and_then(Value::as_str)
                .unwrap_or_default();
            let time_ns = event
                .get("time_unix_nano")
                .and_then(Value::as_i64)
                .filter(|t| *t > 0)
                .unwrap_or(s.start_time_ns);
            let attrs = event
                .get("attributes")
                .cloned()
                .unwrap_or_else(|| Value::Object(Default::default()));
            event_appender.append_row(params![
                s.trace_id,
                s.span_id,
                s.name,
                s.service_name,
                name,
                time_ns,
                texts.row_text(Some(&s.span_id), &attrs)?,
                s.received_at_ms,
            ])?;
        }
    }
    event_appender.flush()?;
    Ok(())
}

pub(crate) fn append_events(
    tx: &duckdb::Transaction<'_>,
    texts: &mut TextWriter<'_>,
    events: &[SpanEventRecord],
) -> Result<()> {
    if events.is_empty() {
        return Ok(());
    }
    let mut event_appender = tx.appender("span_events")?;
    for ev in events {
        event_appender.append_row(params![
            ev.trace_id,
            ev.span_id,
            ev.span_name,
            ev.service_name,
            ev.name,
            ev.time_ns,
            texts.row_text(Some(&ev.span_id), &ev.attributes)?,
            ev.received_at_ms,
        ])?;
    }
    event_appender.flush()?;
    Ok(())
}

fn append_metrics(
    tx: &duckdb::Transaction<'_>,
    metrics: &[MetricPoint],
) -> Result<()> {
    if metrics.is_empty() {
        return Ok(());
    }
    let mut appender = tx.appender("metric_points")?;
    for p in metrics {
        appender.append_row(params![
            p.metric_name,
            p.description,
            p.unit,
            p.metric_type,
            p.temporality,
            p.is_monotonic,
            p.service_name,
            p.resource_attrs.to_string(),
            p.scope_name,
            p.scope_version,
            p.attributes.to_string(),
            p.start_time_ns,
            p.time_ns,
            p.int_value,
            p.double_value,
            p.count,
            p.sum,
            p.min,
            p.max,
            p.buckets.as_ref().map(Value::to_string),
            p.received_at_ms,
            p.trace_id,
            p.span_id,
        ])?;
    }
    appender.flush()?;
    Ok(())
}

pub(crate) fn append_logs(
    tx: &duckdb::Transaction<'_>,
    texts: &mut TextWriter<'_>,
    logs: &[LogEntry],
) -> Result<()> {
    if logs.is_empty() {
        return Ok(());
    }
    let mut appender = tx.appender("logs")?;
    for log in logs {
        appender.append_row(params![
            log.time_ns,
            log.observed_time_ns,
            log.trace_id,
            log.span_id,
            log.severity_number,
            log.severity_text,
            texts.whole_text(None, &log.body)?,
            log.service_name,
            texts.row_text(None, &log.resource_attrs)?,
            log.scope_name,
            log.scope_version,
            texts.row_text(None, &log.attributes)?,
            log.received_at_ms,
        ])?;
    }
    appender.flush()?;
    Ok(())
}

/// Those of `ids` that have a row in `spans`.
pub(crate) fn known_span_ids<'i>(
    conn: &Connection,
    ids: impl ExactSizeIterator<Item = &'i String>,
) -> Result<HashSet<String>> {
    if ids.len() == 0 {
        return Ok(HashSet::new());
    }
    let marks = vec!["?"; ids.len()].join(", ");
    let known = conn
        .prepare(&format!("SELECT span_id FROM spans WHERE span_id IN ({marks})"))?
        .query_map(params_from_iter(ids), |row| row.get(0))?
        .collect::<duckdb::Result<_>>()?;
    Ok(known)
}

fn import_version(attributes: &Value) -> Option<i64> {
    match attributes.get("connector.version")? {
        Value::String(text) => text.trim().parse().ok(),
        other => other.as_i64(),
    }
}

fn lacks_ancestry(attributes: &Value) -> bool {
    attributes.get("connector.incomplete_ancestry").and_then(Value::as_bool) == Some(true)
}

/// The imported spans that say no more than their stored copy. A connector reads the same window
/// again and again, so a copy replaces the stored one only with a higher version, or when it brings
/// the ancestry that the stored one lacks.
fn outdated_imports(
    conn: &Connection,
    latest: &HashMap<String, SpanRecord>,
    known: &HashSet<String>,
) -> Result<Vec<String>> {
    let again: Vec<&String> = known
        .iter()
        .filter(|id| latest[*id].resource_attrs.get("connector.credential_id").is_some())
        .collect();
    if again.is_empty() {
        return Ok(Vec::new());
    }
    let stored: Vec<(String, Option<String>, Option<String>)> = conn
        .prepare(&format!(
            "SELECT span_id, {}, {} FROM spans WHERE span_id IN ({})",
            label("connector.version"),
            label("connector.incomplete_ancestry"),
            vec!["?"; again.len()].join(", ")
        ))?
        .query_map(params_from_iter(again), |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)))?
        .collect::<duckdb::Result<_>>()?;
    Ok(stored
        .into_iter()
        .filter(|(span_id, version, incomplete)| {
            let incoming = &latest[span_id].attributes;
            let version = version.as_deref().and_then(|v| v.parse().ok()).unwrap_or(0);
            let newer = import_version(incoming).is_some_and(|incoming| incoming > version);
            let repaired = incomplete.as_deref() == Some("true") && !lacks_ancestry(incoming);
            !newer && !repaired
        })
        .map(|(span_id, _, _)| span_id)
        .collect())
}

/// Appends the batch in one transaction, after the rows of `delete_ids`, which it replaces.
#[allow(clippy::too_many_arguments)]
fn insert_rows(
    conn: &mut Connection,
    text_ids: &TextIds,
    latest: &HashMap<String, SpanRecord>,
    delete_ids: &[&str],
    metrics: &[MetricPoint],
    logs: &[LogEntry],
    extra_events: &[SpanEventRecord],
    change_seq: i64,
) -> Result<()> {
    let tx = conn.transaction()?;
    if !delete_ids.is_empty() {
        let has_evals: bool = tx.query_row(
            "SELECT count(*) > 0 FROM information_schema.tables WHERE table_name = 'span_evals'",
            [],
            |row| row.get(0),
        )?;
        if has_evals {
            for span in latest.values().filter(|span| !lacks_ancestry(&span.attributes)) {
                tx.execute(
                    "UPDATE span_evals SET has_score = FALSE, score = NULL, metrics = '{}'::JSON,
                        partial = '{}'::JSON, claimed_at_ms = NULL
                     WHERE span_id = ? AND EXISTS (
                        SELECT 1 FROM spans s WHERE s.span_id = ?
                          AND json_extract(s.attributes, '$.\"connector.incomplete_ancestry\"') = 'true'::JSON
                     )",
                    params![span.span_id, span.span_id],
                )?;
            }
        }
        for chunk in delete_ids.chunks(DELETE_CHUNK_SIZE) {
            let placeholders = vec!["?"; chunk.len()].join(", ");
            let args: Vec<SqlValue> = chunk
                .iter()
                .map(|s| SqlValue::Text((*s).to_string()))
                .collect();
            tx.execute(
                &format!("DELETE FROM spans WHERE span_id IN ({placeholders})"),
                params_from_iter(args.iter()),
            )?;
            tx.execute(
                &format!("DELETE FROM span_events WHERE span_id IN ({placeholders})"),
                params_from_iter(args.iter()),
            )?;
            tx.execute(
                &format!("DELETE FROM texts WHERE span_id IN ({placeholders})"),
                params_from_iter(args.iter()),
            )?;
        }
    }
    let mut texts = TextWriter::new(&tx, text_ids)?;
    if !latest.is_empty() {
        let spans = latest.values().map(|span| (span, change_seq));
        append_spans(&tx, &mut texts, spans)?;
        append_span_inline_events(&tx, &mut texts, latest)?;
    }
    append_events(&tx, &mut texts, extra_events)?;
    append_logs(&tx, &mut texts, logs)?;
    append_metrics(&tx, metrics)?;
    texts.finish()?;
    Ok(tx.commit()?)
}

fn fetch_trace_usage(
    conn: &Connection,
    trace_ids: &[String],
) -> Result<HashMap<String, UsageTotals>> {
    if trace_ids.is_empty() {
        return Ok(HashMap::new());
    }
    let placeholders = vec!["?"; trace_ids.len()].join(", ");
    let args: Vec<SqlValue> = trace_ids.iter().cloned().map(SqlValue::Text).collect();
    let mut stmt = conn.prepare(&format!(
        "SELECT trace_id,
                SUM(total_tokens) AS total_tokens,
                ROUND(SUM(cost), 6) AS total_cost,
                SUM(cache_read_tokens) AS cache_read_tokens,
                arg_min(model, start_time_ns) FILTER (WHERE model IS NOT NULL) AS model
         FROM spans
         WHERE trace_id IN ({placeholders})
         GROUP BY trace_id"
    ))?;
    let rows = stmt
        .query_map(params_from_iter(args.iter()), |row| {
            Ok((
                row.get::<_, String>(0)?,
                read_usage(row, 1)?,
            ))
        })?
        .collect::<duckdb::Result<HashMap<_, _>>>()?;
    Ok(rows)
}

fn push_service_filter(clauses: &mut Vec<String>, args: &mut Vec<SqlValue>, services: &[String]) {
    push_string_filter(clauses, args, "service_name", services);
}

fn push_string_filter(
    clauses: &mut Vec<String>,
    args: &mut Vec<SqlValue>,
    column: &str,
    values: &[String],
) {
    if values.is_empty() {
        return;
    }
    let placeholders = vec!["?"; values.len()].join(", ");
    clauses.push(format!("{column} IN ({placeholders})"));
    args.extend(values.iter().cloned().map(SqlValue::Text));
}

fn ratio(numerator: i64, denominator: i64) -> f64 {
    if denominator <= 0 {
        0.0
    } else {
        numerator as f64 / denominator as f64
    }
}

fn resolve_bucket_seconds(
    requested: i64,
    start_ns: Option<i64>,
    end_ns: Option<i64>,
    min_ns: Option<i64>,
    max_ns: Option<i64>,
) -> i64 {
    if requested > 0 {
        return requested;
    }
    let span_ns = match (start_ns, end_ns) {
        (Some(s), Some(e)) if e > s => e - s,
        _ => match (min_ns, max_ns) {
            (Some(s), Some(e)) if e > s => e - s,
            _ => 0,
        },
    };
    let span_secs = (span_ns as f64) / 1_000_000_000.0;
    if span_secs <= 0.0 {
        return 60;
    }
    let target = span_secs / 40.0;
    const STEPS: &[i64] = &[
        1, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 14400, 21600, 43200, 86400,
        172800, 604800,
    ];
    for &step in STEPS {
        if (step as f64) >= target {
            return step;
        }
    }
    (target.ceil() as i64).max(604800)
}

fn json_key_path(key: &str) -> String {
    let escaped = key.replace('\\', "\\\\").replace('"', "\\\"");
    format!("$.\"{escaped}\"")
}

fn aggregate_histogram_buckets(raw_buckets: &[String]) -> Vec<HistogramBucketSummaryData> {
    let mut finite: BTreeMap<u64, (f64, i64)> = BTreeMap::new();
    let mut inf_count: i64 = 0;
    let mut saw_inf = false;

    for raw in raw_buckets {
        let Ok(val) = serde_json::from_str::<Value>(raw) else {
            continue;
        };
        let Some(bounds) = val.get("explicit_bounds").and_then(Value::as_array) else {
            continue;
        };
        let Some(counts) = val.get("bucket_counts").and_then(Value::as_array) else {
            continue;
        };
        for (idx, count_val) in counts.iter().enumerate() {
            let count = count_val
                .as_i64()
                .or_else(|| count_val.as_u64().map(|v| v as i64))
                .or_else(|| count_val.as_str().and_then(|s| s.parse::<i64>().ok()))
                .unwrap_or(0);
            if idx < bounds.len() {
                if let Some(bound) = bounds[idx].as_f64()
                    && bound.is_finite()
                {
                    let key = sortable_f64_key(bound);
                    finite
                        .entry(key)
                        .and_modify(|e| e.1 += count)
                        .or_insert((bound, count));
                }
            } else {
                saw_inf = true;
                inf_count += count;
            }
        }
    }

    let mut out: Vec<HistogramBucketSummaryData> = finite
        .into_values()
        .map(|(bound, count)| HistogramBucketSummaryData {
            upper_bound: Some(bound),
            label: format!("≤ {}", format_bound_label(bound)),
            count,
        })
        .collect();
    if saw_inf {
        out.push(HistogramBucketSummaryData {
            upper_bound: None,
            label: "+Inf".into(),
            count: inf_count,
        });
    }
    out
}

fn sortable_f64_key(v: f64) -> u64 {
    let bits = if v == 0.0 {
        0.0_f64.to_bits()
    } else {
        v.to_bits()
    };
    if (bits >> 63) != 0 {
        !bits
    } else {
        bits ^ (1_u64 << 63)
    }
}

fn format_bound_label(bound: f64) -> String {
    if bound.fract() == 0.0 && bound.abs() < 1e15 {
        format!("{}", bound as i64)
    } else {
        let s = format!("{bound:.4}");
        s.trim_end_matches('0').trim_end_matches('.').to_string()
    }
}

fn push_time_filter(
    clauses: &mut Vec<String>,
    args: &mut Vec<SqlValue>,
    column: &str,
    gte: Option<i64>,
    lte: Option<i64>,
) {
    if let Some(gte) = gte {
        clauses.push(format!("{column} >= ?"));
        args.push(SqlValue::BigInt(gte));
    }
    if let Some(lte) = lte {
        clauses.push(format!("{column} <= ?"));
        args.push(SqlValue::BigInt(lte));
    }
}

/// `span` predicates read the row's own columns; `usage` predicates read the
/// row's displayed usage; `trace` predicates match any span of the row's
/// trace and name their span table `{source}`.
struct ListFilters {
    span: Vec<String>,
    span_args: Vec<SqlValue>,
    usage: Vec<String>,
    usage_args: Vec<SqlValue>,
    trace: Vec<String>,
    trace_args: Vec<SqlValue>,
}

impl ListFilters {
    fn new(req: &ListTracesRequest) -> Self {
        let mut f = Self {
            span: vec!["TRUE".into()],
            span_args: Vec::new(),
            usage: vec!["TRUE".into()],
            usage_args: Vec::new(),
            trace: vec!["TRUE".into()],
            trace_args: Vec::new(),
        };
        let text = |s: &str| SqlValue::Text(s.to_string());

        if !req.trace_id.is_empty() {
            f.span("trace_id = ?", Some(text(&req.trace_id)));
        }
        if !req.trace_ids.is_empty() {
            let placeholders = vec!["?"; req.trace_ids.len()].join(", ");
            f.span.push(format!("trace_id IN ({placeholders})"));
            f.span_args.extend(req.trace_ids.iter().map(|id| text(id)));
        }
        if !req.span_id.is_empty() {
            f.span("span_id = ?", Some(text(&req.span_id)));
        }
        if !req.name_contains.is_empty() {
            f.span(
                "strpos(lower(name), lower(?)) > 0",
                Some(text(&req.name_contains)),
            );
        }
        if let Some(code) = req.status_code {
            f.span("status_code = ?", Some(SqlValue::Int(code)));
        }
        match req.has_error {
            Some(true) => f.span("status_code = 2", None),
            Some(false) => f.span("status_code <> 2", None),
            None => {}
        }
        if let Some(gte) = req.start_time_ns_gte {
            f.span("start_time_ns >= ?", Some(SqlValue::BigInt(gte)));
        }
        if let Some(lte) = req.start_time_ns_lte {
            f.span("start_time_ns <= ?", Some(SqlValue::BigInt(lte)));
        }
        if let Some(gte) = req.received_at_ms_gte {
            f.span("received_at_ms >= ?", Some(SqlValue::BigInt(gte)));
        }
        if let Some(lte) = req.received_at_ms_lte {
            f.span("received_at_ms <= ?", Some(SqlValue::BigInt(lte)));
        }
        if let Some(gte) = req.duration_ns_gte {
            f.span("duration_ns >= ?", Some(SqlValue::BigInt(gte)));
        }
        if let Some(lte) = req.duration_ns_lte {
            f.span("duration_ns <= ?", Some(SqlValue::BigInt(lte)));
        }
        if !req.service_names.is_empty() {
            let placeholders = vec!["?"; req.service_names.len()].join(", ");
            f.span.push(format!("service_name IN ({placeholders})"));
            f.span_args
                .extend(req.service_names.iter().map(|s| text(s)));
        }
        if !req.capability_id.is_empty() {
            if req.all_spans {
                f.span("capability_id = ?", Some(text(&req.capability_id)));
            } else {
                f.trace.push(
                    "trace_id IN (SELECT trace_id FROM {source} WHERE capability_id = ?)".into(),
                );
                f.trace_args.push(text(&req.capability_id));
            }
        }
        if !req.exclude_trace_ids.is_empty() {
            let placeholders = vec!["?"; req.exclude_trace_ids.len()].join(", ");
            f.span.push(format!("trace_id NOT IN ({placeholders})"));
            f.span_args.extend(req.exclude_trace_ids.iter().map(|id| text(id)));
        }
        match req.unbound_only {
            Some(true) => f.span("capability_id IS NULL", None),
            Some(false) => f.span("capability_id IS NOT NULL", None),
            None => {}
        }
        if !req.conversation_id.is_empty() {
            if req.all_spans {
                f.span(
                    "conversation_id = ?",
                    Some(text(&req.conversation_id)),
                );
            } else {
                f.trace.push(
                    "trace_id IN (SELECT trace_id FROM {source} WHERE conversation_id = ?)".into(),
                );
                f.trace_args.push(text(&req.conversation_id));
            }
        }
        if let Some(kind) = req.span_kind {
            f.span("kind = ?", Some(SqlValue::Int(kind)));
        }
        if !req.span_type.is_empty() {
            f.span(
                &format!(
                    "({} = ? OR {} = ?)",
                    label("overmind.span.type"),
                    label("overmind.span_type")
                ),
                None,
            );
            f.span_args.push(text(&req.span_type));
            f.span_args.push(text(&req.span_type));
        }
        if !req.signal_type.is_empty() {
            f.trace.push(
                "trace_id IN (SELECT trace_id FROM signal_events WHERE signal_type = ?)".into(),
            );
            f.trace_args.push(text(&req.signal_type));
        }
        match req.has_failure {
            Some(true) => f
                .trace
                .push("trace_id IN (SELECT trace_id FROM {source} WHERE status_code = 2)".into()),
            Some(false) => f.trace.push(
                "trace_id NOT IN (SELECT trace_id FROM {source} WHERE status_code = 2)".into(),
            ),
            None => {}
        }

        // Rows display a summed total, so bounds compare an unreported total as 0.
        let mut usage = |clause: &str, value: SqlValue| {
            f.usage.push(clause.into());
            f.usage_args.push(value);
        };
        if let Some(gte) = req.total_tokens_gte {
            usage("COALESCE(u_tokens, 0) >= ?", SqlValue::BigInt(gte));
        }
        if let Some(lte) = req.total_tokens_lte {
            usage("COALESCE(u_tokens, 0) <= ?", SqlValue::BigInt(lte));
        }
        if let Some(gte) = req.total_cost_gte {
            usage("COALESCE(u_cost, 0) >= ?", SqlValue::Double(gte));
        }
        if let Some(lte) = req.total_cost_lte {
            usage("COALESCE(u_cost, 0) <= ?", SqlValue::Double(lte));
        }

        if !req.model.is_empty() {
            f.trace
                .push("trace_id IN (SELECT trace_id FROM {source} WHERE model = ?)".into());
            f.trace_args.push(text(&req.model));
        }
        match req.has_model {
            Some(true) => f
                .trace
                .push("trace_id IN (SELECT trace_id FROM {source} WHERE model IS NOT NULL)".into()),
            Some(false) => f.trace.push(
                "trace_id NOT IN (SELECT trace_id FROM {source} WHERE model IS NOT NULL)".into(),
            ),
            None => {}
        }
        f
    }

    fn span(&mut self, clause: &str, value: Option<SqlValue>) {
        self.span.push(clause.into());
        self.span_args.extend(value);
    }
}

fn list_order_for(req: &ListTracesRequest, use_usage_alias: bool) -> String {
    let column = match req.order_by.as_known() {
        None | Some(OrderField::ORDER_FIELD_UNSPECIFIED | OrderField::ORDER_FIELD_START_TIME) => {
            "start_time_ns"
        }
        Some(OrderField::ORDER_FIELD_DURATION) => "duration_ns",
        Some(OrderField::ORDER_FIELD_NAME) => "name",
        Some(OrderField::ORDER_FIELD_STATUS_CODE) => "status_code",
        Some(OrderField::ORDER_FIELD_SERVICE_NAME) => "service_name",
        Some(OrderField::ORDER_FIELD_TOTAL_TOKENS) => {
            if use_usage_alias {
                "u_tokens"
            } else {
                "total_tokens"
            }
        }
        Some(OrderField::ORDER_FIELD_TOTAL_COST) => {
            if use_usage_alias {
                "u_cost"
            } else {
                "cost"
            }
        }
        Some(OrderField::ORDER_FIELD_MODEL) => {
            if use_usage_alias {
                "u_model"
            } else {
                "model"
            }
        }
    };
    let direction = if req.ascending { "ASC" } else { "DESC" };
    format!("{column} {direction} NULLS LAST, span_id {direction}")
}

fn parse_json(row: &Row<'_>, idx: usize) -> duckdb::Result<Value> {
    let text: String = row.get(idx)?;
    Ok(serde_json::from_str(&text).unwrap_or(Value::Null))
}

/// Usage from four columns that start at `at`.
fn read_usage(row: &Row<'_>, at: usize) -> duckdb::Result<UsageTotals> {
    Ok(UsageTotals {
        total_tokens: row.get(at)?,
        total_cost: row.get(at + 1)?,
        cache_read_tokens: row.get(at + 2)?,
        model: row.get(at + 3)?,
    })
}

fn read_summary(row: &Row<'_>) -> duckdb::Result<SpanSummary> {
    let labels: Option<String> = row.get(13)?;
    let labels: serde_json::Map<String, Value> =
        labels.and_then(|text| serde_json::from_str(&text).ok()).unwrap_or_default();
    let label = |key: &str| {
        labels.get(key).and_then(Value::as_str).map(str::trim).unwrap_or_default().to_string()
    };
    let name: String = row.get(3)?;
    Ok(SpanSummary {
        span_id: row.get(0)?,
        trace_id: row.get(1)?,
        parent_span_id: row.get(2)?,
        span_type: classify_span_type(&name, &labels),
        name,
        kind: row.get(4)?,
        start_time_ns: row.get(5)?,
        end_time_ns: row.get(6)?,
        duration_ns: row.get(7)?,
        status_code: row.get(8)?,
        status_message: row.get(9)?,
        service_name: row.get(10)?,
        received_at_ms: row.get(11)?,
        capability_id: row.get::<_, Option<String>>(12)?.unwrap_or_default(),
        operation: label("gen_ai.operation.name"),
        capability_name: label("overmind.capability.name"),
    })
}

pub(crate) fn read_span(row: &Row<'_>) -> duckdb::Result<SpanRecord> {
    let usage_slice: Option<String> = row.get(17)?;
    Ok(SpanRecord {
        span_id: row.get(0)?,
        trace_id: row.get(1)?,
        parent_span_id: row.get(2)?,
        name: row.get(3)?,
        kind: row.get(4)?,
        start_time_ns: row.get(5)?,
        end_time_ns: row.get(6)?,
        duration_ns: row.get(7)?,
        status_code: row.get(8)?,
        status_message: row.get(9)?,
        service_name: row.get(10)?,
        resource_attrs: parse_json(row, 11)?,
        scope_name: row.get(12)?,
        scope_version: row.get(13)?,
        attributes: parse_json(row, 14)?,
        events: parse_json(row, 15)?,
        links: parse_json(row, 16)?,
        usage: SpanUsage {
            slice: usage_slice.and_then(|text| serde_json::from_str(&text).ok()),
            total_tokens: row.get(18)?,
            cost: row.get(19)?,
            cache_read_tokens: row.get(20)?,
            model: row.get(21)?,
        },
        received_at_ms: row.get(22)?,
    })
}

fn read_metric(row: &Row<'_>) -> duckdb::Result<MetricPoint> {
    let buckets: Option<String> = row.get(19)?;
    Ok(MetricPoint {
        metric_name: row.get(0)?,
        description: row.get(1)?,
        unit: row.get(2)?,
        metric_type: row.get(3)?,
        temporality: row.get(4)?,
        is_monotonic: row.get(5)?,
        service_name: row.get(6)?,
        resource_attrs: parse_json(row, 7)?,
        scope_name: row.get(8)?,
        scope_version: row.get(9)?,
        attributes: parse_json(row, 10)?,
        start_time_ns: row.get(11)?,
        time_ns: row.get(12)?,
        int_value: row.get(13)?,
        double_value: row.get(14)?,
        count: row.get(15)?,
        sum: row.get(16)?,
        min: row.get(17)?,
        max: row.get(18)?,
        buckets: buckets.and_then(|text| serde_json::from_str(&text).ok()),
        received_at_ms: row.get(20)?,
        trace_id: row.get(21)?,
        span_id: row.get(22)?,
    })
}

pub(crate) fn read_event(row: &Row<'_>) -> duckdb::Result<SpanEventRecord> {
    Ok(SpanEventRecord {
        trace_id: row.get(0)?,
        span_id: row.get(1)?,
        span_name: row.get(2)?,
        service_name: row.get(3)?,
        name: row.get(4)?,
        time_ns: row.get(5)?,
        attributes: parse_json(row, 6)?,
        received_at_ms: row.get(7)?,
    })
}

pub(crate) fn read_log(row: &Row<'_>) -> duckdb::Result<LogEntry> {
    Ok(LogEntry {
        time_ns: row.get(0)?,
        observed_time_ns: row.get(1)?,
        trace_id: row.get(2)?,
        span_id: row.get(3)?,
        severity_number: row.get(4)?,
        severity_text: row.get(5)?,
        body: parse_json(row, 6)?,
        service_name: row.get(7)?,
        resource_attrs: parse_json(row, 8)?,
        scope_name: row.get(9)?,
        scope_version: row.get(10)?,
        attributes: parse_json(row, 11)?,
        received_at_ms: row.get(12)?,
    })
}
