use std::{
    collections::{BTreeMap, HashMap, HashSet, VecDeque},
    path::Path,
    sync::{
        Arc, Mutex,
        atomic::{AtomicBool, AtomicU8, Ordering},
    },
};

use anyhow::{Context, Result};
use duckdb::{Connection, OptionalExt, Row, params, params_from_iter, types::Value as SqlValue};
use serde_json::Value;

use crate::pb::{
    GetTelemetryMetricsRequest, ListEventsRequest, ListLogsRequest, ListMetricsRequest,
    ListTracesRequest, OrderField, QueryMetricsRequest,
};
pub use trace_types::{
    LogEntry, MetricPoint, SpanEventRecord, SpanRecord, SpanSource, SpanUsage, UsageTotals,
};

const IMPORT_MARKER: &str = "overmind.connector.import_page";

#[derive(Debug, Clone, PartialEq)]
pub struct TraceImportReceipt {
    pub fingerprint: String,
    pub state: String,
    pub created_spans: i64,
    pub observed_spans: i64,
    pub trace_ids: Vec<String>,
}

#[derive(Debug)]
pub struct ImportConflict;

impl std::fmt::Display for ImportConflict {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("The import key identifies different bytes")
    }
}

impl std::error::Error for ImportConflict {}

const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS trace_import_receipts (
    request_key VARCHAR PRIMARY KEY,
    fingerprint VARCHAR NOT NULL,
    state VARCHAR NOT NULL,
    created_spans BIGINT NOT NULL,
    observed_spans BIGINT NOT NULL,
    trace_ids JSON NOT NULL
);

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
    received_at_ms BIGINT NOT NULL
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
const SIMPLE_ROOTS_UNKNOWN: u8 = 2;

const RECENT_SPAN_IDS_CAP: usize = 16_384;
const DELETE_CHUNK_SIZE: usize = 500;

// JSON columns come back as text so the row reader parses them uniformly.
const SPAN_SELECT: &str = "span_id, trace_id, parent_span_id, name, kind, start_time_ns, \
    end_time_ns, duration_ns, status_code, status_message, service_name, \
    resource_attrs::VARCHAR, scope_name, scope_version, attributes::VARCHAR, events::VARCHAR, \
    links::VARCHAR, usage::VARCHAR, total_tokens, cost, cache_read_tokens, model, received_at_ms";

// Fetch payload-bearing attributes one row at a time for provider response model fallback.
const WORKLOAD_SELECT: &str = "span_id, trace_id, parent_span_id, name, kind, start_time_ns, \
    end_time_ns, duration_ns, status_code, '', service_name, \
    json_object('deployment.environment.name', json_extract(resource_attrs, '$.\"deployment.environment.name\"'))::VARCHAR, \
    '', '', attributes::VARCHAR, '[]', '[]', NULL, total_tokens, cost, cache_read_tokens, model, received_at_ms";

const SPAN_SELECT_S: &str = "s.span_id, s.trace_id, s.parent_span_id, s.name, s.kind, \
    s.start_time_ns, s.end_time_ns, s.duration_ns, s.status_code, s.status_message, \
    s.service_name, s.resource_attrs::VARCHAR, s.scope_name, s.scope_version, \
    s.attributes::VARCHAR, s.events::VARCHAR, s.links::VARCHAR, s.usage::VARCHAR, \
    s.total_tokens, s.cost, s.cache_read_tokens, s.model, s.received_at_ms";

const METRIC_SELECT: &str = "metric_name, description, unit, metric_type, temporality, \
    is_monotonic, service_name, resource_attrs::VARCHAR, scope_name, scope_version, \
    attributes::VARCHAR, start_time_ns, time_ns, int_value, double_value, count, sum, \
    min, max, buckets::VARCHAR, received_at_ms, trace_id, span_id";

const EVENT_SELECT: &str = "trace_id, span_id, span_name, service_name, name, time_ns, \
    attributes::VARCHAR, received_at_ms";

const LOG_SELECT: &str = "time_ns, observed_time_ns, trace_id, span_id, severity_number, \
    severity_text, body::VARCHAR, service_name, resource_attrs::VARCHAR, scope_name, \
    scope_version, attributes::VARCHAR, received_at_ms";

const METRIC_VAL_SQL: &str = "COALESCE(double_value, CAST(int_value AS DOUBLE), \
    CASE WHEN count > 0 AND sum IS NOT NULL THEN sum / CAST(count AS DOUBLE) ELSE sum END)";

const READ_POOL_SIZE: usize = 8;

pub struct SpanPage {
    pub rows: Vec<(SpanRecord, UsageTotals)>,
    pub total_count: i64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PgMigrationState {
    pub pg_span_count: i64,
    pub max_received_at_ms: Option<i64>,
    pub pg_signal_event_count: i64,
    pub pg_signal_subscription_count: i64,
    pub migrated_at_ms: i64,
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
    simple_roots: Arc<AtomicU8>,
    recent_span_ids: Arc<Mutex<RecentSpanIds>>,
    /// Set to true when DuckDB reports a fatal database invalidation so callers and
    /// `/healthz` stop hitting a permanently poisoned instance.
    invalidated: Arc<AtomicBool>,
}

struct Reader<'a> {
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

#[derive(Debug, Clone)]
pub struct ProjectTraceStats {
    pub span_count: i64,
    pub trace_count: i64,
    pub error_traces: i64,
    pub last_start_time_ns: i64,
}

#[derive(Debug, Clone)]
pub struct SessionSummary {
    pub span_count: i64,
    pub trace_count: i64,
    pub start_time_ns: i64,
    pub end_time_ns: i64,
}

#[derive(Debug, Clone)]
pub struct DemoSignalRow {
    pub id: String,
    pub signal_type: String,
    pub severity: String,
    pub service_name: String,
    pub message: String,
    pub trace_id: String,
    pub conversation_id: String,
    pub dedupe_key: String,
    pub occurred_at_ms: i64,
}

fn read_health_counts(row: &Row<'_>) -> duckdb::Result<CapabilityHealth> {
    let avg_ns: Option<f64> = row.get(2)?;
    Ok(CapabilityHealth {
        traces: row.get(0)?,
        errors: row.get(1)?,
        avg_duration_ms: avg_ns.map(|v| v / 1_000_000.0),
        spans: row.get(3)?,
        ..CapabilityHealth::default()
    })
}

fn read_score_metric(row: &Row<'_>) -> duckdb::Result<(Option<f64>, String)> {
    Ok((row.get(0)?, row.get(1)?))
}

fn lock<T>(mutex: &Mutex<T>) -> std::sync::MutexGuard<'_, T> {
    mutex
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
}

impl Store {
    pub fn open(path: impl AsRef<Path>) -> Result<Self> {
        let path = path.as_ref();
        if trace_types::cleanup_stale_temp_dir(path) {
            tracing::info!(?path, "removed stale otel duckdb temp directory");
        }
        Self::init(Connection::open(path)?, Some(path))
    }

    pub fn in_memory() -> Result<Self> {
        Self::init(Connection::open_in_memory()?, None)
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

    fn init(conn: Connection, db_path: Option<&Path>) -> Result<Self> {
        let cfg = trace_types::DuckDbConfig::from_env("PROJECT_DB_MEMORY_LIMIT", READ_POOL_SIZE);
        let cfg = if cfg.memory_limit.is_none() {
            trace_types::DuckDbConfig::from_env("OTEL_DB_MEMORY_LIMIT", READ_POOL_SIZE)
        } else {
            cfg
        };
        conn.execute_batch("SET preserve_insertion_order = false;")
            .context("setting otel duckdb preserve_insertion_order = false")?;
        if let Some(path) = db_path {
            let tmp_dir = trace_types::temp_dir_for_db(path);
            let escaped = trace_types::escape_sql_string(&tmp_dir.to_string_lossy());
            conn.execute_batch(&format!("SET temp_directory = '{escaped}';"))
                .with_context(|| {
                    format!("setting otel duckdb temp_directory = {}", tmp_dir.display())
                })?;
            tracing::info!(temp_directory = %tmp_dir.display(), "configured otel duckdb temp_directory");
        }
        if let Some(ref limit) = cfg.memory_limit {
            conn.execute_batch(&format!("SET memory_limit = '{limit}';"))
                .with_context(|| format!("setting otel duckdb memory_limit = {limit}"))?;
            tracing::info!(memory_limit = %limit, "configured otel duckdb memory_limit");
        }
        if let Some(ref max_temp) = cfg.max_temp_directory_size {
            conn.execute_batch(&format!("SET max_temp_directory_size = '{max_temp}';"))
                .with_context(|| {
                    format!("setting otel duckdb max_temp_directory_size = {max_temp}")
                })?;
            tracing::info!(
                max_temp_directory_size = %max_temp,
                "configured otel duckdb max_temp_directory_size"
            );
        }
        if let Some(threads) = cfg.threads {
            conn.execute_batch(&format!("SET threads = {threads};"))
                .with_context(|| format!("setting otel duckdb threads = {threads}"))?;
            tracing::info!(threads, "configured otel duckdb threads");
        }
        if let Some(ref flush_threshold) = cfg.allocator_flush_threshold {
            if let Err(err) = conn.execute_batch(&format!(
                "SET allocator_flush_threshold = '{flush_threshold}';"
            )) {
                tracing::debug!(
                    ?err,
                    allocator_flush_threshold = %flush_threshold,
                    "skipping unsupported otel duckdb allocator_flush_threshold"
                );
            } else {
                tracing::info!(
                    allocator_flush_threshold = %flush_threshold,
                    "configured otel duckdb allocator_flush_threshold"
                );
            }
        }
        if let Err(err) = conn.execute_batch("SET allocator_background_threads = true;") {
            tracing::debug!(
                ?err,
                "skipping unsupported otel duckdb allocator_background_threads"
            );
        }
        if let Some(ref checkpoint_threshold) = cfg.checkpoint_threshold {
            if let Err(err) = conn.execute_batch(&format!(
                "SET checkpoint_threshold = '{checkpoint_threshold}';"
            )) {
                tracing::debug!(
                    ?err,
                    checkpoint_threshold = %checkpoint_threshold,
                    "skipping unsupported otel duckdb checkpoint_threshold"
                );
            } else {
                tracing::info!(
                    checkpoint_threshold = %checkpoint_threshold,
                    "configured otel duckdb checkpoint_threshold"
                );
            }
        }
        Self::init_schema(conn, cfg.read_pool_size)
    }

    fn init_schema(conn: Connection, read_pool_size: usize) -> Result<Self> {
        conn.execute_batch(SCHEMA).context("creating schema")?;
        // Drop legacy secondary ART indexes on existing databases so append-only
        // telemetry tables never keep non-spillable indexes resident in RAM.
        conn.execute_batch(
            "ALTER TABLE metric_points ADD COLUMN IF NOT EXISTS trace_id VARCHAR;
             ALTER TABLE metric_points ADD COLUMN IF NOT EXISTS span_id VARCHAR;
             DROP INDEX IF EXISTS spans_trace_idx;
             DROP INDEX IF EXISTS span_events_trace_idx;
             DROP INDEX IF EXISTS logs_trace_idx;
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
        let initial_simple_roots = if has_spans {
            SIMPLE_ROOTS_UNKNOWN
        } else {
            SIMPLE_ROOTS_TRUE
        };
        tracing::info!(has_spans, "initialized otel duckdb store");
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

    fn reader(&self) -> Result<Reader<'_>> {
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

    pub fn publish_trace_import(
        &self,
        key: &str,
        fingerprint: &str,
        spans: Vec<SpanRecord>,
        cancel: bool,
    ) -> Result<TraceImportReceipt> {
        let mut latest = HashMap::new();
        for span in spans {
            if let Some(prior) = latest.insert(span.span_id.clone(), span.clone())
                && prior != span
            {
                anyhow::bail!("Conflicting duplicate span IDs in an import");
            }
        }
        let observed_ids: Vec<_> = latest.keys().cloned().collect();
        let mut conn = lock(&self.writer);
        if self.is_invalidated() {
            anyhow::bail!("duckdb database has been fatally invalidated");
        }
        let tx = conn.transaction()?;
        if !key.is_empty() {
            let previous = tx
                .query_row(
                    "SELECT fingerprint, state, created_spans, observed_spans, trace_ids::VARCHAR
                 FROM trace_import_receipts WHERE request_key = ?",
                    [key],
                    |row| {
                        Ok((
                            row.get::<_, String>(0)?,
                            row.get::<_, String>(1)?,
                            row.get::<_, i64>(2)?,
                            row.get::<_, i64>(3)?,
                            row.get::<_, String>(4)?,
                        ))
                    },
                )
                .optional()?;
            if let Some((saved, state, created_spans, observed_spans, traces)) = previous {
                if saved != fingerprint {
                    return Err(ImportConflict.into());
                }
                return Ok(TraceImportReceipt {
                    fingerprint: saved,
                    state,
                    created_spans,
                    observed_spans,
                    trace_ids: serde_json::from_str(&traces)?,
                });
            }
        }
        let mut receipt = TraceImportReceipt {
            fingerprint: fingerprint.into(),
            state: if cancel { "cancelled" } else { "published" }.into(),
            created_spans: 0,
            observed_spans: 0,
            trace_ids: Vec::new(),
        };
        if !cancel {
            let ids: Vec<_> = latest.keys().cloned().collect();
            let mut previous: HashMap<String, SpanRecord> = HashMap::new();
            let mut markers: HashMap<String, String> = HashMap::new();
            for chunk in ids.chunks(DELETE_CHUNK_SIZE) {
                let placeholders = vec!["?"; chunk.len()].join(", ");
                let mut query = tx.prepare(&format!(
                    "SELECT {SPAN_SELECT} FROM spans WHERE span_id IN ({placeholders})"
                ))?;
                let rows = query.query_map(params_from_iter(chunk.iter()), read_span)?;
                for row in rows {
                    let span = row?;
                    if let Some(marker) = span.attributes.get(IMPORT_MARKER).and_then(Value::as_str)
                        && !marker.is_empty()
                    {
                        if let Some(old) = markers.insert(span.span_id.clone(), marker.into())
                            && old != marker
                        {
                            anyhow::bail!("Stored span has conflicting import provenance");
                        }
                    }
                    let rank = |value: &SpanRecord| -> Result<_> {
                        Ok((
                            value.received_at_ms,
                            value.end_time_ns,
                            serde_json::to_string(value)?,
                        ))
                    };
                    if let Some(prior) = previous.get(&span.span_id)
                        && rank(prior)? >= rank(&span)?
                    {
                        continue;
                    }
                    previous.insert(span.span_id.clone(), span);
                }
            }
            let mut accepted = HashMap::new();
            let mut traces = std::collections::BTreeSet::new();
            for (id, mut incoming) in latest {
                let attributes = incoming
                    .attributes
                    .as_object_mut()
                    .ok_or_else(|| anyhow::anyhow!("Span attributes must be an object"))?;
                attributes.remove(IMPORT_MARKER);
                if let Some(old) = previous.get(&id) {
                    let repaired = old.attributes.get("connector.incomplete_ancestry")
                        == Some(&Value::Bool(true))
                        && attributes.get("connector.incomplete_ancestry")
                            != Some(&Value::Bool(true));
                    let version = |value: Option<&Value>| -> Result<Option<i64>> {
                        value
                            .map(|v| {
                                v.as_i64()
                                    .or_else(|| v.as_str().and_then(|s| s.parse().ok()))
                                    .ok_or_else(|| {
                                        anyhow::anyhow!("Connector version must be an integer")
                                    })
                            })
                            .transpose()
                    };
                    let old_version =
                        version(old.attributes.get("connector.version"))?.unwrap_or(0);
                    let newer = version(attributes.get("connector.version"))?
                        .is_some_and(|n| n > old_version);
                    if !repaired && !newer {
                        traces.insert(old.trace_id.clone());
                        continue;
                    }
                    if let Some(marker) = markers.get(&id) {
                        attributes.insert(IMPORT_MARKER.into(), Value::String(marker.clone()));
                    }
                } else {
                    receipt.created_spans += 1;
                    if !key.is_empty() {
                        attributes.insert(IMPORT_MARKER.into(), Value::String(key.into()));
                    }
                }
                traces.insert(incoming.trace_id.clone());
                accepted.insert(id, incoming);
            }
            receipt.observed_spans = ids.len() as i64;
            receipt.trace_ids = traces.into_iter().collect();
            let replace_ids: Vec<_> = accepted
                .keys()
                .filter(|id| previous.contains_key(*id))
                .map(String::as_str)
                .collect();
            replace_spans(&tx, &accepted, &replace_ids)?;
        }
        if !key.is_empty() {
            tx.execute(
                "INSERT INTO trace_import_receipts VALUES (?, ?, ?, ?, ?, ?)",
                params![
                    key,
                    receipt.fingerprint,
                    receipt.state,
                    receipt.created_spans,
                    receipt.observed_spans,
                    serde_json::to_string(&receipt.trace_ids)?,
                ],
            )?;
        }
        tx.commit()?;
        if !observed_ids.is_empty() {
            let mut recent = lock(&self.recent_span_ids);
            for id in observed_ids {
                recent.record(&id);
            }
            self.simple_roots
                .store(SIMPLE_ROOTS_FALSE, Ordering::Release);
        }
        Ok(receipt)
    }

    /// Upserts by `span_id`; a span exported twice keeps its latest copy and events.
    pub fn insert_spans(&self, spans: Vec<SpanRecord>) -> Result<usize> {
        if spans.is_empty() {
            return Ok(0);
        }
        let (count, _, _, _) = self.insert_batch(spans, Vec::new(), Vec::new(), Vec::new())?;
        Ok(count)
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

    pub fn pg_migration_state(&self) -> Result<Option<PgMigrationState>> {
        let conn = lock(&self.writer);
        ensure_pg_migration_table(&conn)?;
        let row = conn
            .query_row(
                "SELECT pg_span_count, max_received_at_ms, pg_signal_event_count,
                        pg_signal_subscription_count, migrated_at_ms
                 FROM pg_migration_state
                 WHERE id = 1",
                [],
                |row| {
                    Ok(PgMigrationState {
                        pg_span_count: row.get(0)?,
                        max_received_at_ms: row.get(1)?,
                        pg_signal_event_count: row.get(2)?,
                        pg_signal_subscription_count: row.get(3)?,
                        migrated_at_ms: row.get(4)?,
                    })
                },
            )
            .optional()?;
        Ok(row)
    }

    pub fn record_pg_migration_state(&self, state: &PgMigrationState) -> Result<()> {
        let conn = lock(&self.writer);
        ensure_pg_migration_table(&conn)?;
        conn.execute(
            "INSERT INTO pg_migration_state (
                 id, pg_span_count, max_received_at_ms, pg_signal_event_count,
                 pg_signal_subscription_count, migrated_at_ms
             ) VALUES (1, ?, ?, ?, ?, ?)
             ON CONFLICT (id) DO UPDATE SET
                 pg_span_count = EXCLUDED.pg_span_count,
                 max_received_at_ms = EXCLUDED.max_received_at_ms,
                 pg_signal_event_count = EXCLUDED.pg_signal_event_count,
                 pg_signal_subscription_count = EXCLUDED.pg_signal_subscription_count,
                 migrated_at_ms = EXCLUDED.migrated_at_ms",
            params![
                state.pg_span_count,
                state.max_received_at_ms,
                state.pg_signal_event_count,
                state.pg_signal_subscription_count,
                state.migrated_at_ms,
            ],
        )?;
        Ok(())
    }

    pub fn insert_metric_points(&self, points: Vec<MetricPoint>) -> Result<usize> {
        if points.is_empty() {
            return Ok(0);
        }
        let (_, count, _, _) = self.insert_batch(Vec::new(), points, Vec::new(), Vec::new())?;
        Ok(count)
    }

    pub fn insert_logs(&self, logs: Vec<LogEntry>) -> Result<usize> {
        if logs.is_empty() {
            return Ok(0);
        }
        let (_, _, count, _) = self.insert_batch(Vec::new(), Vec::new(), logs, Vec::new())?;
        Ok(count)
    }

    pub fn insert_span_events(&self, events: Vec<SpanEventRecord>) -> Result<usize> {
        if events.is_empty() {
            return Ok(0);
        }
        let (_, _, _, count) = self.insert_batch(Vec::new(), Vec::new(), Vec::new(), events)?;
        Ok(count)
    }

    /// Writes an accumulated mega-batch of spans, metric points, logs, and standalone
    /// span events in a single DuckDB transaction.
    pub fn insert_batch(
        &self,
        spans: Vec<SpanRecord>,
        metrics: Vec<MetricPoint>,
        logs: Vec<LogEntry>,
        extra_events: Vec<SpanEventRecord>,
    ) -> Result<(usize, usize, usize, usize)> {
        if spans.is_empty() && metrics.is_empty() && logs.is_empty() && extra_events.is_empty() {
            return Ok((0, 0, 0, 0));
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

        let colliding_ids: Vec<&str> = if latest.is_empty() {
            Vec::new()
        } else {
            let recent = lock(&self.recent_span_ids);
            latest
                .keys()
                .filter(|id| recent.contains(id))
                .map(String::as_str)
                .collect()
        };

        let result = if colliding_ids.is_empty() {
            let fast_result =
                insert_batch_direct(&mut conn, &latest, &metrics, &logs, &extra_events);
            match fast_result {
                Ok(counts) => Ok(counts),
                Err(err) if !latest.is_empty() && is_constraint_error(&err) => {
                    // Fallback for legacy databases whose `spans` table still has a PRIMARY KEY.
                    if !conn.is_autocommit() {
                        let _ = conn.execute_batch("ROLLBACK;");
                    }
                    let all_ids: Vec<&str> = latest.keys().map(String::as_str).collect();
                    insert_batch_replace(
                        &mut conn,
                        &latest,
                        &all_ids,
                        &metrics,
                        &logs,
                        &extra_events,
                    )
                }
                Err(err) => Err(err),
            }
        } else {
            insert_batch_replace(
                &mut conn,
                &latest,
                &colliding_ids,
                &metrics,
                &logs,
                &extra_events,
            )
        };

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
        result
    }

    /// Queries up to `limit` recent root/LLM spans that have both input and output
    /// attributes and do not yet have an `overmind.score` event for `auto_quality`.
    pub fn recent_eval_candidates(&self, limit: usize) -> Result<Vec<SpanRecord>> {
        if limit == 0 {
            return Ok(Vec::new());
        }
        let scan_window = (limit.saturating_mul(200)).max(2000) as i64;
        let conn = self.reader()?;
        let mut stmt = conn.prepare(&format!(
            "WITH recent_ids AS (
                 SELECT span_id
                 FROM spans
                 ORDER BY received_at_ms DESC, start_time_ns DESC
                 LIMIT ?
             ),
             recent AS (
                 SELECT s.*
                 FROM spans s
                 JOIN recent_ids r ON s.span_id = r.span_id
             )
             SELECT {SPAN_SELECT_S}
             FROM recent s
             WHERE (
                 s.parent_span_id IS NULL
                 OR s.model IS NOT NULL
                 OR json_extract_string(s.attributes, '$.\"gen_ai.operation.name\"') IS NOT NULL
             )
             AND (
                 NULLIF(json_extract_string(s.attributes, '$.\"overmind.input\"'), '') IS NOT NULL
                 OR NULLIF(json_extract_string(s.attributes, '$.\"gen_ai.input.messages\"'), '') IS NOT NULL
             )
             AND (
                 NULLIF(json_extract_string(s.attributes, '$.\"overmind.output\"'), '') IS NOT NULL
                 OR NULLIF(json_extract_string(s.attributes, '$.\"gen_ai.output.messages\"'), '') IS NOT NULL
             )
             AND NOT EXISTS (
                 SELECT 1 FROM span_events e
                 WHERE e.trace_id = s.trace_id
                   AND e.name = 'overmind.score'
                   AND json_extract_string(e.attributes, '$.\"score.name\"') = 'auto_quality'
             )
             QUALIFY row_number() OVER (
                 PARTITION BY s.trace_id
                 ORDER BY (s.model IS NOT NULL) DESC, (s.parent_span_id IS NULL) DESC, s.start_time_ns DESC
             ) = 1
             ORDER BY s.received_at_ms DESC, s.start_time_ns DESC
             LIMIT ?"
        ))?;
        let spans = stmt
            .query_map(params![scan_window, limit as i64], read_span)?
            .collect::<duckdb::Result<Vec<_>>>()?;
        Ok(spans)
    }

    pub fn list_trace_scores(&self, trace_id: &str, span_id: &str) -> Result<Vec<TraceScoreRow>> {
        if !self.table_exists("eval_scores")? {
            return Ok(Vec::new());
        }
        let conn = self.reader()?;
        let mut stmt = conn.prepare(
            "SELECT source_type, source_id, trace_id, score, metrics::VARCHAR, created_at_ms,
                (SELECT e.span_count FROM trajectory_evals e
                 WHERE source_type = 'trajectory' AND e.trace_id = eval_scores.trace_id
                   AND e.updated_at_ms = eval_scores.created_at_ms)
             FROM eval_scores
             WHERE (? = '' OR trace_id = ?) AND (? = '' OR source_id = ?)
               AND ((source_type = 'span' AND EXISTS (
                    SELECT 1 FROM span_evals e WHERE e.span_id = source_id AND e.has_score
               )) OR (source_type = 'trajectory' AND EXISTS (
                    SELECT 1 FROM trajectory_evals e WHERE e.trace_id = eval_scores.trace_id AND e.has_trajectory
               )))
             ORDER BY created_at_ms ASC",
        )?;
        let rows = stmt
            .query_map(params![trace_id, trace_id, span_id, span_id], |row| {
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

    pub fn capability_health(
        &self,
        capability_id: &str,
        since_ns: i64,
    ) -> Result<CapabilityHealth> {
        let conn = self.reader()?;
        let cap_clause = if capability_id.is_empty() {
            "TRUE"
        } else {
            "json_extract_string(attributes, '$.\"overmind.capability.id\"') = ?"
        };
        let sql = format!(
            "SELECT
                COUNT(DISTINCT trace_id),
                COUNT(DISTINCT trace_id) FILTER (WHERE status_code = 2),
                AVG(duration_ns) FILTER (WHERE parent_span_id IS NULL),
                COUNT(*),
                COUNT(*) FILTER (WHERE status_code = 2)
             FROM spans
             WHERE start_time_ns >= ? AND {cap_clause}"
        );
        let mut stmt = conn.prepare(&sql)?;
        let row = if capability_id.is_empty() {
            stmt.query_row(params![since_ns], read_health_counts)?
        } else {
            stmt.query_row(params![since_ns, capability_id], read_health_counts)?
        };
        let mut health = row;
        if health.traces > 0 {
            let p95_sql = format!(
                "SELECT quantile_cont(duration_ns, 0.95)
                 FROM spans
                 WHERE parent_span_id IS NULL AND start_time_ns >= ? AND {cap_clause}"
            );
            let mut p95 = conn.prepare(&p95_sql)?;
            let ns: Option<f64> = if capability_id.is_empty() {
                p95.query_row(params![since_ns], |r| r.get(0))?
            } else {
                p95.query_row(params![since_ns, capability_id], |r| r.get(0))?
            };
            health.p95_duration_ms = ns.map(|v| v / 1_000_000.0);
        }
        if self.table_exists("eval_scores")? {
            let score_sql = format!(
                "SELECT score, metrics::VARCHAR
                 FROM eval_scores
                 WHERE source_type = 'span' AND created_at_ms >= ?
                   AND (? = '' OR source_id IN (
                       SELECT span_id FROM spans
                       WHERE json_extract_string(attributes, '$.\"overmind.capability.id\"') = ?
                   ))
                 QUALIFY row_number() OVER (
                     PARTITION BY source_type, source_id ORDER BY created_at_ms DESC
                 ) = 1"
            );
            let since_ms = since_ns / 1_000_000;
            let mut scores = conn.prepare(&score_sql)?;
            let mapped = scores.query_map(
                params![since_ms, capability_id, capability_id],
                read_score_metric,
            )?;
            let mut values = Vec::new();
            let mut by_name: BTreeMap<String, Vec<f64>> = BTreeMap::new();
            for item in mapped {
                let (score, metrics) = item?;
                if let Some(score) = score {
                    values.push(score);
                }
                if let Ok(parsed) = serde_json::from_str::<Value>(&metrics) {
                    if let Some(obj) = parsed.as_object() {
                        for (name, metric) in obj {
                            if let Some(s) = metric.get("score").and_then(|v| v.as_f64()) {
                                by_name.entry(name.clone()).or_default().push(s);
                            }
                        }
                    }
                }
            }
            health.scored = values.len() as i64;
            if !values.is_empty() {
                let sum: f64 = values.iter().sum();
                health.avg_score = Some(sum / values.len() as f64);
                let passed = values.iter().filter(|s| **s >= 0.5).count();
                health.pass_rate = Some(passed as f64 / values.len() as f64);
            }
            health.metrics = by_name
                .into_iter()
                .map(|(name, scores)| {
                    let avg = scores.iter().sum::<f64>() / scores.len() as f64;
                    let passed = scores.iter().filter(|s| **s >= 0.5).count();
                    HealthMetricRow {
                        name,
                        pass_rate: Some(passed as f64 / scores.len() as f64),
                        avg_score: Some(avg),
                        scored: scores.len() as i64,
                    }
                })
                .collect();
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
        let conn = self.reader()?;
        let cap = if capability_id.is_empty() {
            "TRUE"
        } else {
            "json_extract_string(s.attributes, '$.\"overmind.capability.id\"') = ?"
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
        let rows = if capability_id.is_empty() {
            stmt.query_map(params![since_ns, limit], map)?
                .collect::<duckdb::Result<Vec<_>>>()?
        } else {
            stmt.query_map(params![since_ns, capability_id, limit], map)?
                .collect::<duckdb::Result<Vec<_>>>()?
        };
        Ok(rows)
    }

    pub fn project_trace_stats(&self) -> Result<ProjectTraceStats> {
        let conn = self.reader()?;
        let mut stmt = conn.prepare(
            "SELECT
                COUNT(*),
                COUNT(*) FILTER (WHERE parent_span_id IS NULL),
                COUNT(*) FILTER (WHERE parent_span_id IS NULL AND status_code = 2),
                COALESCE(MAX(start_time_ns), 0)
             FROM spans",
        )?;
        Ok(stmt.query_row([], |row| {
            Ok(ProjectTraceStats {
                span_count: row.get(0)?,
                trace_count: row.get(1)?,
                error_traces: row.get(2)?,
                last_start_time_ns: row.get(3)?,
            })
        })?)
    }

    pub fn session_summary(&self, conversation_id: &str) -> Result<Option<SessionSummary>> {
        let conn = self.reader()?;
        let mut stmt = conn.prepare(
            "SELECT COUNT(*), COUNT(DISTINCT trace_id), COALESCE(MIN(start_time_ns), 0), COALESCE(MAX(end_time_ns), 0)
             FROM spans
             WHERE json_extract_string(attributes, '$.\"conversation.id\"') = ?
                OR json_extract_string(attributes, '$.\"gen_ai.conversation.id\"') = ?",
        )?;
        let summary = stmt.query_row(params![conversation_id, conversation_id], |row| {
            let spans: i64 = row.get(0)?;
            Ok(SessionSummary {
                span_count: spans,
                trace_count: row.get(1)?,
                start_time_ns: row.get(2)?,
                end_time_ns: row.get(3)?,
            })
        })?;
        if summary.span_count == 0 {
            return Ok(None);
        }
        Ok(Some(summary))
    }

    pub fn delete_connector_spans(&self, credential_id: &str) -> Result<i64> {
        let conn = self.writer.lock().unwrap_or_else(|err| err.into_inner());
        let changed = conn.execute(
            "DELETE FROM spans
             WHERE json_extract_string(resource_attrs, '$.\"connector.credential_id\"') = ?",
            params![credential_id],
        )?;
        Ok(changed as i64)
    }

    pub fn relabel_capability_spans(
        &self,
        credential_id: &str,
        capability_id: &str,
    ) -> Result<i64> {
        let conn = self.writer.lock().unwrap_or_else(|err| err.into_inner());
        let patch = serde_json::json!({"overmind.capability.id": capability_id}).to_string();
        let changed = conn.execute(
            "UPDATE spans
             SET attributes = json_merge_patch(attributes, ?::JSON)
             WHERE json_extract_string(resource_attrs, '$.\"connector.credential_id\"') = ?",
            params![patch, credential_id],
        )?;
        Ok(changed as i64)
    }

    pub fn import_demo_state(
        &self,
        scores: &[TraceScoreRow],
        events: &[DemoSignalRow],
    ) -> Result<(i64, i64)> {
        let conn = self.writer.lock().unwrap_or_else(|err| err.into_inner());
        conn.execute_batch(
            "CREATE TABLE IF NOT EXISTS span_evals (
                span_id VARCHAR PRIMARY KEY,
                trace_id VARCHAR NOT NULL,
                version INTEGER NOT NULL DEFAULT 0,
                intent VARCHAR NOT NULL DEFAULT '',
                fingerprint VARCHAR NOT NULL DEFAULT '',
                has_score BOOLEAN NOT NULL DEFAULT FALSE,
                score DOUBLE,
                metrics JSON NOT NULL,
                partial JSON NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                error VARCHAR NOT NULL DEFAULT '',
                claimed_at_ms BIGINT,
                updated_at_ms BIGINT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS trajectory_evals (
                trace_id VARCHAR PRIMARY KEY,
                root_span_id VARCHAR NOT NULL,
                span_count INTEGER NOT NULL DEFAULT 0,
                has_trajectory BOOLEAN NOT NULL DEFAULT FALSE,
                score DOUBLE,
                passed BOOLEAN,
                metrics JSON NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                updated_at_ms BIGINT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS eval_scores (
                source_type VARCHAR NOT NULL,
                source_id VARCHAR NOT NULL,
                trace_id VARCHAR NOT NULL,
                score DOUBLE,
                metrics JSON NOT NULL,
                created_at_ms BIGINT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS signal_events (
                id VARCHAR PRIMARY KEY,
                signal_type VARCHAR NOT NULL,
                severity VARCHAR NOT NULL,
                service_name VARCHAR NOT NULL,
                message VARCHAR NOT NULL,
                details JSON NOT NULL,
                trace_id VARCHAR NOT NULL,
                conversation_id VARCHAR,
                dedupe_key VARCHAR NOT NULL UNIQUE,
                occurred_at_ms BIGINT NOT NULL,
                seen_at_ms BIGINT
            );",
        )?;
        let now = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_millis() as i64)
            .unwrap_or(0);
        let mut n_scores = 0i64;
        for score in scores {
            let metrics = if score.metrics_json.is_empty() {
                "{}".to_string()
            } else {
                score.metrics_json.clone()
            };
            conn.execute(
                "INSERT INTO eval_scores (source_type, source_id, trace_id, score, metrics, created_at_ms)
                 VALUES (?, ?, ?, ?, ?::JSON, ?)",
                params![
                    score.source_type,
                    score.source_id,
                    score.trace_id,
                    score.score,
                    metrics,
                    score.created_at_ms.max(now)
                ],
            )?;
            if score.source_type == "span" {
                conn.execute(
                    "INSERT INTO span_evals (
                        span_id, trace_id, version, has_score, score, metrics, partial, updated_at_ms
                     ) VALUES (?, ?, 1, TRUE, ?, ?::JSON, '{}'::JSON, ?)
                     ON CONFLICT (span_id) DO UPDATE SET has_score = TRUE, score = excluded.score",
                    params![score.source_id, score.trace_id, score.score, metrics, now],
                )?;
            }
            if score.source_type == "trajectory" {
                conn.execute(
                    "INSERT INTO trajectory_evals (
                        trace_id, root_span_id, has_trajectory, score, passed, metrics, updated_at_ms
                     ) VALUES (?, ?, TRUE, ?, ?, ?::JSON, ?)
                     ON CONFLICT (trace_id) DO UPDATE SET has_trajectory = TRUE, score = excluded.score",
                    params![
                        score.trace_id,
                        score.source_id,
                        score.score,
                        score.score.unwrap_or(0.0) >= 0.5,
                        metrics,
                        now
                    ],
                )?;
            }
            n_scores += 1;
        }
        let mut n_events = 0i64;
        for event in events {
            conn.execute(
                "INSERT INTO signal_events (
                    id, signal_type, severity, service_name, message, details, trace_id,
                    conversation_id, dedupe_key, occurred_at_ms
                 ) VALUES (?, ?, ?, ?, ?, '{}'::JSON, ?, ?, ?, ?)
                 ON CONFLICT (id) DO NOTHING",
                params![
                    event.id,
                    event.signal_type,
                    event.severity,
                    event.service_name,
                    event.message,
                    event.trace_id,
                    event.conversation_id,
                    event.dedupe_key,
                    event.occurred_at_ms
                ],
            )?;
            n_events += 1;
        }
        Ok((n_scores, n_events))
    }

    fn table_exists(&self, name: &str) -> Result<bool> {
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
        let conn = self.reader()?;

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

            let total_count: i64 = conn.query_row(
                &format!("SELECT CAST(count(*) AS BIGINT) FROM spans WHERE {where_sql}"),
                params_from_iter(args.iter()),
                |row| row.get(0),
            )?;
            if total_count == 0 || offset >= total_count {
                return Ok(SpanPage {
                    rows: Vec::new(),
                    total_count,
                });
            }

            let columns = if req.workload_identity_only {
                WORKLOAD_SELECT
            } else {
                SPAN_SELECT
            };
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
                 SELECT {columns}, total_tokens, cost, cache_read_tokens, model
                 FROM spans
                 WHERE span_id IN (SELECT span_id FROM page_ids)
                 ORDER BY {order_sql}"
            ))?;
            let rows = stmt
                .query_map(params_from_iter(page_args.iter()), |row| {
                    let mut span = read_span(row)?;
                    if req.workload_identity_only {
                        retain_workload_attributes(&mut span.attributes);
                    }
                    Ok((
                        span,
                        UsageTotals {
                            total_tokens: row.get(23)?,
                            total_cost: row.get(24)?,
                            cache_read_tokens: row.get(25)?,
                            model: row.get(26)?,
                        },
                    ))
                })?
                .collect::<duckdb::Result<Vec<_>>>()?;
            return Ok(SpanPage { rows, total_count });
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
                    rows: Vec::new(),
                    total_count,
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
                 SELECT {SPAN_SELECT}
                 FROM spans
                 WHERE span_id IN (SELECT span_id FROM page_ids)
                 ORDER BY {order_sql}"
            ))?;
            let spans = stmt
                .query_map(params_from_iter(page_args.iter()), read_span)?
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
            return Ok(SpanPage { rows, total_count });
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
                 SELECT {SPAN_SELECT_S}, p.total_count
                 FROM page p
                 JOIN spans s ON s.span_id = p.span_id
                 ORDER BY p.rn"
            ))?;
            let mut total_count = 0;
            let spans = stmt
                .query_map(params_from_iter(page_args.iter()), |row| {
                    total_count = row.get(23)?;
                    read_span(row)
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
                    rows: Vec::new(),
                    total_count,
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
            return Ok(SpanPage { rows, total_count });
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
             SELECT {SPAN_SELECT_S}, p.u_tokens, p.u_cost, p.u_cache, p.u_model, p.total_count
             FROM page p
             JOIN spans s ON s.span_id = p.span_id
             ORDER BY p.rn"
        ))?;
        let mut total_count = 0;
        let rows = stmt
            .query_map(params_from_iter(page_args.iter()), |row| {
                total_count = row.get(27)?;
                Ok((
                    read_span(row)?,
                    UsageTotals {
                        total_tokens: row.get(23)?,
                        total_cost: row.get(24)?,
                        cache_read_tokens: row.get(25)?,
                        model: row.get(26)?,
                    },
                ))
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
        Ok(SpanPage { rows, total_count })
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
        let conn = self.reader()?;
        let mut page_args = args.clone();
        page_args.push(SqlValue::BigInt(limit));
        page_args.push(SqlValue::BigInt(offset));

        let mut stmt = conn.prepare(&format!(
            "SELECT {EVENT_SELECT}, count(*) OVER ()
             FROM span_events WHERE {where_sql}
             ORDER BY time_ns DESC, span_id DESC LIMIT ? OFFSET ?"
        ))?;
        let mut total_count = 0;
        let events = stmt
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
            clauses.push("strpos(lower(body::VARCHAR), lower(?)) > 0".into());
            args.push(SqlValue::Text(req.body_contains.clone()));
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
        let conn = self.reader()?;
        let mut page_args = args.clone();
        page_args.push(SqlValue::BigInt(limit));
        page_args.push(SqlValue::BigInt(offset));

        let mut stmt = conn.prepare(&format!(
            "SELECT {LOG_SELECT}, count(*) OVER ()
             FROM logs WHERE {where_sql}
             ORDER BY time_ns DESC, received_at_ms DESC LIMIT ? OFFSET ?"
        ))?;
        let mut total_count = 0;
        let logs = stmt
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
        Ok(LogPage { logs, total_count })
    }

    /// Every span of one trace, ordered by start time.
    pub fn trace_spans(&self, trace_id: &str) -> Result<Vec<SpanRecord>> {
        let conn = self.reader()?;
        let mut stmt = conn.prepare(&format!(
            "SELECT {SPAN_SELECT} FROM spans WHERE trace_id = ? ORDER BY start_time_ns, span_id"
        ))?;
        let spans = stmt
            .query_map([trace_id], read_span)?
            .collect::<duckdb::Result<Vec<_>>>()?;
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

impl SpanSource for Store {
    fn recent_spans(&self, since_received_ms: i64, limit: usize) -> Result<Vec<SpanRecord>> {
        let conn = self.reader()?;
        // Select the newest `limit` spans via TopN descending, then return them in
        // chronological ascending order for signal rules and graph path extraction.
        let mut stmt = conn.prepare(&format!(
            "WITH top_ids AS (
                 SELECT span_id
                 FROM spans
                 WHERE received_at_ms >= ?
                 ORDER BY start_time_ns DESC, span_id DESC
                 LIMIT ?
             )
             SELECT {SPAN_SELECT}
             FROM spans
             WHERE span_id IN (SELECT span_id FROM top_ids)
             ORDER BY start_time_ns ASC, span_id ASC"
        ))?;
        let spans = stmt
            .query_map(params![since_received_ms, limit as i64], read_span)?
            .collect::<duckdb::Result<Vec<_>>>()?;
        Ok(spans)
    }
}

fn ensure_pg_migration_table(conn: &Connection) -> Result<()> {
    conn.execute_batch(
        "CREATE TABLE IF NOT EXISTS pg_migration_state (
             id INTEGER PRIMARY KEY,
             pg_span_count BIGINT NOT NULL,
             max_received_at_ms BIGINT,
             pg_signal_event_count BIGINT NOT NULL,
             pg_signal_subscription_count BIGINT NOT NULL,
             migrated_at_ms BIGINT NOT NULL
         );",
    )
    .context("creating pg_migration_state table")?;
    Ok(())
}

/// Detects DuckDB fatal errors that permanently invalidate the database instance.
pub fn is_fatal_invalidation_error(err: &anyhow::Error) -> bool {
    let lower = err.to_string().to_ascii_lowercase();
    lower.contains("database has been invalidated") || lower.contains("fatal error")
}

fn is_constraint_error(err: &anyhow::Error) -> bool {
    let msg = err.to_string();
    msg.contains("Constraint Error")
        || msg.contains("Duplicate key")
        || msg.contains("PRIMARY KEY")
        || msg.contains("UNIQUE")
}

fn append_spans_to_table(
    tx: &duckdb::Transaction<'_>,
    table: &str,
    latest: &HashMap<String, SpanRecord>,
) -> Result<()> {
    let mut appender = tx.appender(table)?;
    for s in latest.values() {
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
            s.status_message,
            s.service_name,
            s.resource_attrs.to_string(),
            s.scope_name,
            s.scope_version,
            s.attributes.to_string(),
            s.events.to_string(),
            s.links.to_string(),
            s.usage.slice.as_ref().map(Value::to_string),
            s.usage.total_tokens,
            s.usage.cost,
            s.usage.cache_read_tokens,
            s.usage.model,
            s.received_at_ms,
        ])?;
    }
    appender.flush()?;
    Ok(())
}

fn append_span_inline_events(
    tx: &duckdb::Transaction<'_>,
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
                attrs.to_string(),
                s.received_at_ms,
            ])?;
        }
    }
    event_appender.flush()?;
    Ok(())
}

fn append_non_span_batches(
    tx: &duckdb::Transaction<'_>,
    metrics: &[MetricPoint],
    logs: &[LogEntry],
    extra_events: &[SpanEventRecord],
) -> Result<()> {
    if !extra_events.is_empty() {
        let mut event_appender = tx.appender("span_events")?;
        for ev in extra_events {
            event_appender.append_row(params![
                ev.trace_id,
                ev.span_id,
                ev.span_name,
                ev.service_name,
                ev.name,
                ev.time_ns,
                ev.attributes.to_string(),
                ev.received_at_ms,
            ])?;
        }
        event_appender.flush()?;
    }

    if !metrics.is_empty() {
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
    }

    if !logs.is_empty() {
        let mut appender = tx.appender("logs")?;
        for log in logs {
            appender.append_row(params![
                log.time_ns,
                log.observed_time_ns,
                log.trace_id,
                log.span_id,
                log.severity_number,
                log.severity_text,
                log.body.to_string(),
                log.service_name,
                log.resource_attrs.to_string(),
                log.scope_name,
                log.scope_version,
                log.attributes.to_string(),
                log.received_at_ms,
            ])?;
        }
        appender.flush()?;
    }

    Ok(())
}

/// Fast path: streams brand-new spans straight into `spans` via DuckDB's Appender,
/// bypassing the staging-table double copy and `DELETE FROM span_events` scan.
fn insert_batch_direct(
    conn: &mut Connection,
    latest: &HashMap<String, SpanRecord>,
    metrics: &[MetricPoint],
    logs: &[LogEntry],
    extra_events: &[SpanEventRecord],
) -> Result<(usize, usize, usize, usize)> {
    let tx = conn.transaction()?;
    if !latest.is_empty() {
        append_spans_to_table(&tx, "spans", latest)?;
        append_span_inline_events(&tx, latest)?;
    }
    append_non_span_batches(&tx, metrics, logs, extra_events)?;
    tx.commit()?;
    Ok((latest.len(), metrics.len(), logs.len(), extra_events.len()))
}

/// Replaces re-ingested `span_id`s via targeted `DELETE` + `Appender`, which works
/// cleanly without a `PRIMARY KEY` (no ART index) as well as on legacy PK tables.
fn insert_batch_replace(
    conn: &mut Connection,
    latest: &HashMap<String, SpanRecord>,
    delete_ids: &[&str],
    metrics: &[MetricPoint],
    logs: &[LogEntry],
    extra_events: &[SpanEventRecord],
) -> Result<(usize, usize, usize, usize)> {
    let tx = conn.transaction()?;
    replace_spans(&tx, latest, delete_ids)?;
    append_non_span_batches(&tx, metrics, logs, extra_events)?;
    tx.commit()?;
    Ok((latest.len(), metrics.len(), logs.len(), extra_events.len()))
}

fn replace_spans(
    tx: &duckdb::Transaction<'_>,
    latest: &HashMap<String, SpanRecord>,
    delete_ids: &[&str],
) -> Result<()> {
    if !latest.is_empty() {
        let has_evals: bool = tx.query_row(
            "SELECT count(*) > 0 FROM information_schema.tables WHERE table_name = 'span_evals'",
            [],
            |row| row.get(0),
        )?;
        if has_evals {
            for span in delete_ids
                .iter()
                .filter_map(|id| latest.get(*id))
                .filter(|span| {
                    span.attributes
                        .get("connector.incomplete_ancestry")
                        .and_then(Value::as_bool)
                        != Some(true)
                })
            {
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
        }
        append_spans_to_table(tx, "spans", latest)?;
        append_span_inline_events(tx, latest)?;
    }
    Ok(())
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
                UsageTotals {
                    total_tokens: row.get(1)?,
                    total_cost: row.get(2)?,
                    cache_read_tokens: row.get(3)?,
                    model: row.get(4)?,
                },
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
        let cap = "json_extract_string(attributes, '$.\"overmind.capability.id\"')";
        if !req.capability_id.is_empty() {
            if req.all_spans {
                f.span(&format!("{cap} = ?"), Some(text(&req.capability_id)));
            } else {
                f.trace.push(format!(
                    "trace_id IN (SELECT trace_id FROM {{source}} WHERE {cap} = ?)"
                ));
                f.trace_args.push(text(&req.capability_id));
            }
        }
        if req.unbound_only {
            f.span(&format!("COALESCE({cap}, '') = ''"), None);
        }
        if !req.conversation_id.is_empty() {
            f.span(
                "(json_extract_string(attributes, '$.\"conversation.id\"') = ? \
                 OR json_extract_string(attributes, '$.\"gen_ai.conversation.id\"') = ?)",
                None,
            );
            f.span_args.push(text(&req.conversation_id));
            f.span_args.push(text(&req.conversation_id));
        }
        if let Some(kind) = req.span_kind {
            f.span("kind = ?", Some(SqlValue::Int(kind)));
        }
        if !req.span_type.is_empty() {
            f.span(
                "(json_extract_string(attributes, '$.\"overmind.span.type\"') = ? \
                 OR json_extract_string(attributes, '$.\"overmind.span_type\"') = ?)",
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

fn retain_workload_attributes(value: &mut Value) {
    let Some(attrs) = value.as_object_mut() else {
        return;
    };
    attrs.retain(|key, value| match key.as_str() {
        "gen_ai.request.model"
        | "genai.model"
        | "gen_ai.response.model"
        | "genai.response.model"
        | "gen_ai.operation.name"
        | "overmind.span.type"
        | "overmind.unit_kind"
        | "overmind.capability.id"
        | "research.agent.role"
        | "research.assignment.id"
        | "overmind.orchestration.kind"
        | "overmind.delivery" => true,
        "outputs" | "overmind.output" | "overmind.output.data" => {
            let envelope = match value.take() {
                Value::String(text) => serde_json::from_str(&text).unwrap_or(Value::Null),
                object => object,
            };
            let Some(model) = envelope.pointer("/body/model").and_then(Value::as_str) else {
                return false;
            };
            *value = serde_json::json!({
                "status": envelope.get("status"),
                "body": {"model": model, "object": envelope.pointer("/body/object")},
            });
            true
        }
        _ => false,
    });
}

fn read_span(row: &Row<'_>) -> duckdb::Result<SpanRecord> {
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

fn read_event(row: &Row<'_>) -> duckdb::Result<SpanEventRecord> {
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

fn read_log(row: &Row<'_>) -> duckdb::Result<LogEntry> {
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
