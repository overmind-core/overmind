use std::{
    collections::{BTreeMap, HashMap, HashSet},
    path::Path,
    sync::{Arc, Mutex},
};

use anyhow::{Context, Result};
use chrono::{DateTime, Duration, Utc};
use duckdb::{Connection, OptionalExt, Row, params, params_from_iter, types::Value as SqlValue};
use serde_json::{Value, json};

use crate::{
    custom::{CustomSignalDef, CustomSignalError, CustomSignalSpec, validate_custom_signal},
    model::{
        DailyCount, SignalCatalogItem, SignalDetails, SignalEvent, SignalInsight, SignalSeverity,
        SignalSubscription,
    },
    rules,
};

const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS signal_subscriptions (
    service_name VARCHAR NOT NULL,
    signal_type VARCHAR NOT NULL,
    enabled BOOLEAN NOT NULL,
    config JSON NOT NULL,
    updated_at_ms BIGINT NOT NULL,
    PRIMARY KEY (service_name, signal_type)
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
);
CREATE INDEX IF NOT EXISTS signal_events_occurred_idx ON signal_events (occurred_at_ms);
CREATE INDEX IF NOT EXISTS signal_events_type_idx ON signal_events (signal_type);
CREATE INDEX IF NOT EXISTS signal_events_service_idx ON signal_events (service_name);

CREATE TABLE IF NOT EXISTS custom_signals (
    signal_type VARCHAR PRIMARY KEY,
    title VARCHAR NOT NULL,
    description VARCHAR NOT NULL,
    severity VARCHAR NOT NULL,
    remedy VARCHAR NOT NULL,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    spec_json JSON NOT NULL,
    created_at_ns BIGINT NOT NULL,
    updated_at_ns BIGINT NOT NULL
);
";

const EVENT_SELECT: &str = "id, signal_type, severity, service_name, message, details::VARCHAR, \
    trace_id, conversation_id, dedupe_key, occurred_at_ms, seen_at_ms";

const CUSTOM_SELECT: &str = "signal_type, title, description, severity, remedy, enabled, \
    spec_json::VARCHAR, created_at_ns, updated_at_ns";

const READ_POOL_SIZE: usize = 4;
const INSIGHTS_EVENT_LIMIT: i64 = 10_000;

#[derive(Debug, Clone, Default)]
pub struct ListEventsFilter {
    pub event_id: Option<String>,
    pub service_name: Option<String>,
    pub signal_type: Option<String>,
    pub severity: Option<SignalSeverity>,
    pub unseen_only: bool,
    pub trace_id: Option<String>,
    pub since_ms: Option<i64>,
}

#[derive(Debug, Clone)]
pub struct SignalEventPage {
    pub events: Vec<SignalEvent>,
    pub total_count: i64,
    pub unseen_count: i64,
}

#[derive(Debug, Clone)]
pub struct InsightsSummary {
    pub insights: Vec<SignalInsight>,
    pub total_events: i64,
    pub total_unseen: i64,
    pub daily_counts: Vec<DailyCount>,
}

#[derive(Clone)]
pub struct SignalStore {
    writer: Arc<Mutex<Connection>>,
    readers: Arc<Mutex<Vec<Connection>>>,
    read_pool_size: usize,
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

fn lock<T>(mutex: &Mutex<T>) -> std::sync::MutexGuard<'_, T> {
    mutex
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
}

impl SignalStore {
    pub fn open(path: impl AsRef<Path>) -> Result<Self> {
        let path = path.as_ref();
        if trace_types::cleanup_stale_temp_dir(path) {
            tracing::info!(?path, "removed stale signals duckdb temp directory");
        }
        Self::init(Connection::open(path)?, Some(path))
    }

    pub fn in_memory() -> Result<Self> {
        Self::init(Connection::open_in_memory()?, None)
    }

    /// Initializes a `SignalStore` on a sibling connection to an already-open
    /// per-project DuckDB database (sharing one `.duckdb` file with `otel` and `graph`).
    pub fn from_shared_connection(conn: Connection, read_pool_size: usize) -> Result<Self> {
        Self::init_schema(conn, read_pool_size.clamp(1, 16))
    }

    fn init(conn: Connection, db_path: Option<&Path>) -> Result<Self> {
        let cfg = trace_types::DuckDbConfig::from_env("SIGNALS_DB_MEMORY_LIMIT", READ_POOL_SIZE);
        conn.execute_batch("SET preserve_insertion_order = false;")
            .context("setting signals duckdb preserve_insertion_order = false")?;
        if let Some(path) = db_path {
            let tmp_dir = trace_types::temp_dir_for_db(path);
            let escaped = trace_types::escape_sql_string(&tmp_dir.to_string_lossy());
            conn.execute_batch(&format!("SET temp_directory = '{escaped}';"))
                .with_context(|| {
                    format!(
                        "setting signals duckdb temp_directory = {}",
                        tmp_dir.display()
                    )
                })?;
            tracing::info!(temp_directory = %tmp_dir.display(), "configured signals duckdb temp_directory");
        }
        if let Some(ref limit) = cfg.memory_limit {
            conn.execute_batch(&format!("SET memory_limit = '{limit}';"))
                .with_context(|| format!("setting signals duckdb memory_limit = {limit}"))?;
            tracing::info!(memory_limit = %limit, "configured signals duckdb memory_limit");
        }
        if let Some(ref max_temp) = cfg.max_temp_directory_size {
            conn.execute_batch(&format!("SET max_temp_directory_size = '{max_temp}';"))
                .with_context(|| {
                    format!("setting signals duckdb max_temp_directory_size = {max_temp}")
                })?;
            tracing::info!(
                max_temp_directory_size = %max_temp,
                "configured signals duckdb max_temp_directory_size"
            );
        }
        if let Some(threads) = cfg.threads {
            conn.execute_batch(&format!("SET threads = {threads};"))
                .with_context(|| format!("setting signals duckdb threads = {threads}"))?;
            tracing::info!(threads, "configured signals duckdb threads");
        }
        if let Some(ref flush_threshold) = cfg.allocator_flush_threshold {
            if let Err(err) = conn.execute_batch(&format!(
                "SET allocator_flush_threshold = '{flush_threshold}';"
            )) {
                tracing::debug!(
                    ?err,
                    allocator_flush_threshold = %flush_threshold,
                    "skipping unsupported signals duckdb allocator_flush_threshold"
                );
            } else {
                tracing::info!(
                    allocator_flush_threshold = %flush_threshold,
                    "configured signals duckdb allocator_flush_threshold"
                );
            }
        }
        if let Err(err) = conn.execute_batch("SET allocator_background_threads = true;") {
            tracing::debug!(
                ?err,
                "skipping unsupported signals duckdb allocator_background_threads"
            );
        }
        if let Some(ref checkpoint_threshold) = cfg.checkpoint_threshold {
            if let Err(err) = conn.execute_batch(&format!(
                "SET checkpoint_threshold = '{checkpoint_threshold}';"
            )) {
                tracing::debug!(
                    ?err,
                    checkpoint_threshold = %checkpoint_threshold,
                    "skipping unsupported signals duckdb checkpoint_threshold"
                );
            } else {
                tracing::info!(
                    checkpoint_threshold = %checkpoint_threshold,
                    "configured signals duckdb checkpoint_threshold"
                );
            }
        }
        Self::init_schema(conn, cfg.read_pool_size)
    }

    fn init_schema(conn: Connection, read_pool_size: usize) -> Result<Self> {
        conn.execute_batch(SCHEMA)
            .context("creating signals schema")?;
        let readers = (0..read_pool_size)
            .map(|_| conn.try_clone())
            .collect::<duckdb::Result<Vec<_>>>()?;
        Ok(Self {
            writer: Arc::new(Mutex::new(conn)),
            readers: Arc::new(Mutex::new(readers)),
            read_pool_size,
        })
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

    pub fn list_custom_signals(&self) -> Result<Vec<CustomSignalDef>> {
        let conn = self.reader()?;
        let mut stmt = conn.prepare(&format!(
            "SELECT {CUSTOM_SELECT} FROM custom_signals ORDER BY created_at_ns DESC, signal_type ASC"
        ))?;
        let items = stmt
            .query_map([], read_custom_signal)?
            .collect::<duckdb::Result<Vec<_>>>()?;
        Ok(items)
    }

    pub fn get_custom_signal(&self, signal_type: &str) -> Result<Option<CustomSignalDef>> {
        let conn = self.reader()?;
        let item = conn
            .query_row(
                &format!("SELECT {CUSTOM_SELECT} FROM custom_signals WHERE signal_type = ?"),
                params![signal_type],
                read_custom_signal,
            )
            .optional()?;
        Ok(item)
    }

    pub fn create_custom_signal(&self, def: &CustomSignalDef) -> Result<CustomSignalDef> {
        validate_custom_signal(def)?;
        let spec_json = serde_json::to_string(&def.spec)?;
        let conn = lock(&self.writer);
        let exists: i64 = conn.query_row(
            "SELECT count(*) FROM custom_signals WHERE signal_type = ?",
            params![def.signal_type],
            |row| row.get(0),
        )?;
        if exists > 0 {
            return Err(CustomSignalError::AlreadyExists(format!(
                "custom signal `{}` already exists",
                def.signal_type
            ))
            .into());
        }
        conn.execute(
            "INSERT INTO custom_signals (
                signal_type, title, description, severity, remedy, enabled, spec_json,
                created_at_ns, updated_at_ns
             ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            params![
                def.signal_type,
                def.title,
                def.description,
                def.severity.as_str(),
                def.remedy,
                def.enabled,
                spec_json,
                def.created_at_ns,
                def.updated_at_ns,
            ],
        )?;
        Ok(def.clone())
    }

    /// Updates an existing custom signal. Returns `(updated_def, spec_changed)`.
    /// When `spec_changed` is true, stale `signal_events` for this signal are cleared.
    pub fn update_custom_signal(&self, def: &CustomSignalDef) -> Result<(CustomSignalDef, bool)> {
        validate_custom_signal(def)?;
        let spec_json = serde_json::to_string(&def.spec)?;
        let conn = lock(&self.writer);
        let existing: Option<CustomSignalDef> = conn
            .query_row(
                &format!("SELECT {CUSTOM_SELECT} FROM custom_signals WHERE signal_type = ?"),
                params![def.signal_type],
                read_custom_signal,
            )
            .optional()?;
        let Some(prev) = existing else {
            return Err(CustomSignalError::NotFound(format!(
                "custom signal `{}` not found",
                def.signal_type
            ))
            .into());
        };

        let spec_changed = prev.spec != def.spec;
        let updated = CustomSignalDef {
            created_at_ns: prev.created_at_ns,
            ..def.clone()
        };

        conn.execute(
            "UPDATE custom_signals SET
                title = ?,
                description = ?,
                severity = ?,
                remedy = ?,
                enabled = ?,
                spec_json = ?,
                updated_at_ns = ?
             WHERE signal_type = ?",
            params![
                updated.title,
                updated.description,
                updated.severity.as_str(),
                updated.remedy,
                updated.enabled,
                spec_json,
                updated.updated_at_ns,
                updated.signal_type,
            ],
        )?;

        // Sync global subscription enabled state if a global row exists.
        conn.execute(
            "UPDATE signal_subscriptions SET enabled = ? WHERE service_name = '' AND signal_type = ?",
            params![updated.enabled, updated.signal_type],
        )?;

        if spec_changed {
            conn.execute(
                "DELETE FROM signal_events WHERE signal_type = ?",
                params![updated.signal_type],
            )?;
        }

        Ok((updated, spec_changed))
    }

    pub fn delete_custom_signal(&self, signal_type: &str) -> Result<bool> {
        let conn = lock(&self.writer);
        let deleted = conn.execute(
            "DELETE FROM custom_signals WHERE signal_type = ?",
            params![signal_type],
        )?;
        if deleted == 0 {
            return Ok(false);
        }
        conn.execute(
            "DELETE FROM signal_subscriptions WHERE signal_type = ?",
            params![signal_type],
        )?;
        conn.execute(
            "DELETE FROM signal_events WHERE signal_type = ?",
            params![signal_type],
        )?;
        Ok(true)
    }

    pub fn has_signal_type(&self, signal_type: &str) -> Result<bool> {
        if rules::is_builtin(signal_type) {
            return Ok(true);
        }
        Ok(self.get_custom_signal(signal_type)?.is_some())
    }

    pub fn all_catalog_items(&self) -> Result<Vec<SignalCatalogItem>> {
        let mut items = rules::catalog();
        for custom in self.list_custom_signals()? {
            items.push(custom.to_catalog_item());
        }
        Ok(items)
    }

    /// Idempotently inserts an event by `dedupe_key`. Returns `true` if newly inserted.
    pub fn insert_event(&self, event: &SignalEvent) -> Result<bool> {
        let details_json = serde_json::to_string(&event.details)?;
        let conn = lock(&self.writer);
        let exists: i64 = conn.query_row(
            "SELECT count(*) FROM signal_events WHERE dedupe_key = ?",
            params![event.dedupe_key],
            |row| row.get(0),
        )?;
        if exists > 0 {
            return Ok(false);
        }
        conn.execute(
            "INSERT INTO signal_events (
                id, signal_type, severity, service_name, message, details,
                trace_id, conversation_id, dedupe_key, occurred_at_ms, seen_at_ms
             ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            params![
                event.id,
                event.signal_type,
                event.severity.as_str(),
                event.service_name,
                event.message,
                details_json,
                event.trace_id,
                event.conversation_id,
                event.dedupe_key,
                event.occurred_at_ms,
                event.seen_at_ms,
            ],
        )?;
        Ok(true)
    }

    pub fn list_events(
        &self,
        filter: &ListEventsFilter,
        offset: i64,
        limit: i64,
    ) -> Result<SignalEventPage> {
        let mut clauses = vec!["TRUE".to_string()];
        let mut args = Vec::new();
        if let Some(id) = filter.event_id.as_deref().filter(|s| !s.is_empty()) {
            clauses.push("id = ?".into());
            args.push(SqlValue::Text(id.to_string()));
        }
        if let Some(service) = filter.service_name.as_deref().filter(|s| !s.is_empty()) {
            clauses.push("service_name = ?".into());
            args.push(SqlValue::Text(service.to_string()));
        }
        if let Some(signal_type) = filter.signal_type.as_deref().filter(|s| !s.is_empty()) {
            clauses.push("signal_type = ?".into());
            args.push(SqlValue::Text(signal_type.to_string()));
        }
        if let Some(severity) = filter.severity {
            clauses.push("severity = ?".into());
            args.push(SqlValue::Text(severity.as_str().to_string()));
        }
        if filter.unseen_only {
            clauses.push("seen_at_ms IS NULL".into());
        }
        if let Some(trace_id) = filter.trace_id.as_deref().filter(|s| !s.is_empty()) {
            clauses.push("trace_id = ?".into());
            args.push(SqlValue::Text(trace_id.to_string()));
        }
        if let Some(since_ms) = filter.since_ms {
            clauses.push("occurred_at_ms >= ?".into());
            args.push(SqlValue::BigInt(since_ms));
        }

        let where_sql = clauses.join(" AND ");
        let conn = self.reader()?;
        let (total_count, unseen_count): (i64, i64) = conn.query_row(
            &format!(
                "SELECT count(*), COALESCE(SUM(CASE WHEN seen_at_ms IS NULL THEN 1 ELSE 0 END), 0)
                 FROM signal_events WHERE {where_sql}"
            ),
            params_from_iter(args.iter()),
            |row| Ok((row.get(0)?, row.get(1)?)),
        )?;

        let mut page_args = args;
        page_args.push(SqlValue::BigInt(limit));
        page_args.push(SqlValue::BigInt(offset));
        let mut stmt = conn.prepare(&format!(
            "SELECT {EVENT_SELECT} FROM signal_events
             WHERE {where_sql}
             ORDER BY occurred_at_ms DESC, id DESC
             LIMIT ? OFFSET ?"
        ))?;
        let events = stmt
            .query_map(params_from_iter(page_args.iter()), read_event)?
            .collect::<duckdb::Result<Vec<_>>>()?;

        Ok(SignalEventPage {
            events,
            total_count,
            unseen_count,
        })
    }

    pub fn mark_seen(
        &self,
        ids: &[String],
        mark_all: bool,
        service_name: Option<&str>,
        signal_type: Option<&str>,
        seen_at_ms: i64,
    ) -> Result<i64> {
        if !mark_all && ids.is_empty() {
            return Ok(0);
        }
        let mut clauses = vec!["seen_at_ms IS NULL".to_string()];
        let mut args = vec![SqlValue::BigInt(seen_at_ms)];

        if !mark_all {
            let placeholders = vec!["?"; ids.len()].join(", ");
            clauses.push(format!("id IN ({placeholders})"));
            args.extend(ids.iter().cloned().map(SqlValue::Text));
        }
        if let Some(service) = service_name.filter(|s| !s.is_empty()) {
            clauses.push("service_name = ?".into());
            args.push(SqlValue::Text(service.to_string()));
        }
        if let Some(sig_type) = signal_type.filter(|s| !s.is_empty()) {
            clauses.push("signal_type = ?".into());
            args.push(SqlValue::Text(sig_type.to_string()));
        }

        let conn = lock(&self.writer);
        let updated = conn.execute(
            &format!(
                "UPDATE signal_events SET seen_at_ms = ? WHERE {}",
                clauses.join(" AND ")
            ),
            params_from_iter(args.iter()),
        )?;
        Ok(updated as i64)
    }

    pub fn list_subscriptions(
        &self,
        service_name: Option<&str>,
    ) -> Result<Vec<SignalSubscription>> {
        let conn = self.reader()?;
        let mut subs = Vec::new();
        if let Some(service) = service_name {
            let mut stmt = conn.prepare(
                "SELECT service_name, signal_type, enabled, config::VARCHAR, updated_at_ms
                 FROM signal_subscriptions
                 WHERE service_name = ? OR service_name = ''
                 ORDER BY service_name ASC, signal_type ASC",
            )?;
            for row in stmt.query_map([service], read_subscription)? {
                subs.push(row?);
            }
        } else {
            let mut stmt = conn.prepare(
                "SELECT service_name, signal_type, enabled, config::VARCHAR, updated_at_ms
                 FROM signal_subscriptions
                 ORDER BY service_name ASC, signal_type ASC",
            )?;
            for row in stmt.query_map([], read_subscription)? {
                subs.push(row?);
            }
        }
        Ok(subs)
    }

    pub fn upsert_subscription(&self, sub: &SignalSubscription) -> Result<SignalSubscription> {
        let config_json = serde_json::to_string(&sub.config)?;
        let conn = lock(&self.writer);
        conn.execute(
            "INSERT INTO signal_subscriptions (service_name, signal_type, enabled, config, updated_at_ms)
             VALUES (?, ?, ?, ?, ?)
             ON CONFLICT (service_name, signal_type) DO UPDATE SET
                 enabled = EXCLUDED.enabled,
                 config = EXCLUDED.config,
                 updated_at_ms = EXCLUDED.updated_at_ms",
            params![
                sub.service_name,
                sub.signal_type,
                sub.enabled,
                config_json,
                sub.updated_at_ms,
            ],
        )?;
        if sub.service_name.is_empty() {
            conn.execute(
                "UPDATE custom_signals SET enabled = ?, updated_at_ns = ? WHERE signal_type = ?",
                params![sub.enabled, sub.updated_at_ms * 1_000_000, sub.signal_type],
            )?;
        }
        Ok(sub.clone())
    }

    pub fn insights(&self, days: i64, service_name: Option<&str>) -> Result<InsightsSummary> {
        let window_days = if days <= 0 { 30 } else { days.clamp(1, 365) };
        let now = Utc::now();
        let today = now.date_naive();
        let start_date = today - Duration::days(window_days - 1);
        let since_ms = start_date
            .and_hms_opt(0, 0, 0)
            .expect("valid midnight")
            .and_utc()
            .timestamp_millis();

        // Split window into two halves to determine new/rising/ongoing/falling trend.
        let recent_days = (window_days / 2).max(1);
        let recent_cutoff_date = today - Duration::days(recent_days - 1);
        let recent_cutoff_ms = recent_cutoff_date
            .and_hms_opt(0, 0, 0)
            .expect("valid midnight")
            .and_utc()
            .timestamp_millis();

        let mut clauses = vec!["occurred_at_ms >= ?".to_string()];
        let mut args = vec![SqlValue::BigInt(since_ms)];
        if let Some(service) = service_name.filter(|s| !s.is_empty()) {
            clauses.push("service_name = ?".into());
            args.push(SqlValue::Text(service.to_string()));
        }

        let conn = self.reader()?;
        args.push(SqlValue::BigInt(INSIGHTS_EVENT_LIMIT));
        let mut stmt = conn.prepare(&format!(
            "SELECT {EVENT_SELECT} FROM signal_events
             WHERE {}
             ORDER BY occurred_at_ms DESC
             LIMIT ?",
            clauses.join(" AND ")
        ))?;
        let events = stmt
            .query_map(params_from_iter(args.iter()), read_event)?
            .collect::<duckdb::Result<Vec<_>>>()?;

        let mut custom_stmt =
            conn.prepare(&format!("SELECT {CUSTOM_SELECT} FROM custom_signals"))?;
        let custom_defs = custom_stmt
            .query_map([], read_custom_signal)?
            .collect::<duckdb::Result<Vec<_>>>()?;

        let day_keys: Vec<String> = (0..window_days)
            .map(|offset| {
                (start_date + Duration::days(offset))
                    .format("%Y-%m-%d")
                    .to_string()
            })
            .collect();

        let mut overall_daily: BTreeMap<String, i64> =
            day_keys.iter().map(|d| (d.clone(), 0)).collect();
        let mut total_events = 0_i64;
        let mut total_unseen = 0_i64;

        let mut grouped: HashMap<String, Vec<SignalEvent>> = HashMap::new();
        for ev in events {
            total_events += 1;
            if ev.seen_at_ms.is_none() {
                total_unseen += 1;
            }
            let day = utc_date_from_ms(ev.occurred_at_ms);
            if let Some(slot) = overall_daily.get_mut(&day) {
                *slot += 1;
            }
            grouped.entry(ev.signal_type.clone()).or_default().push(ev);
        }

        let mut catalog_map: HashMap<String, SignalCatalogItem> = rules::catalog()
            .into_iter()
            .map(|item| (item.signal_type.clone(), item))
            .collect();
        for custom in custom_defs {
            let item = custom.to_catalog_item();
            catalog_map.insert(item.signal_type.clone(), item);
        }

        let mut insights = Vec::new();
        for (signal_type, group_events) in grouped {
            let meta = catalog_map.get(&signal_type);
            let title = meta
                .map(|m| m.title.clone())
                .unwrap_or_else(|| signal_type.clone());
            let category = meta
                .map(|m| m.category.clone())
                .unwrap_or_else(|| "custom".into());
            let is_custom = meta.map(|m| m.is_custom).unwrap_or(false);
            let severity = meta
                .map(|m| m.severity)
                .unwrap_or_else(|| group_events[0].severity);
            let remedy = meta.map(|m| m.remedy.clone()).unwrap_or_default();

            let mut unseen_count = 0_i64;
            let mut recent_count = 0_i64;
            let mut previous_count = 0_i64;
            let mut traces: HashSet<String> = HashSet::new();
            let mut causes: HashMap<String, usize> = HashMap::new();
            let mut per_day: BTreeMap<String, i64> =
                day_keys.iter().map(|d| (d.clone(), 0)).collect();

            for ev in &group_events {
                if ev.seen_at_ms.is_none() {
                    unseen_count += 1;
                }
                if ev.occurred_at_ms >= recent_cutoff_ms {
                    recent_count += 1;
                } else {
                    previous_count += 1;
                }
                if !ev.trace_id.is_empty() {
                    traces.insert(ev.trace_id.clone());
                }
                for tid in &ev.details.trace_ids {
                    traces.insert(tid.clone());
                }
                let day = utc_date_from_ms(ev.occurred_at_ms);
                if let Some(slot) = per_day.get_mut(&day) {
                    *slot += 1;
                }
                let cause = ev
                    .details
                    .evidence
                    .first()
                    .and_then(|e| e.reason.clone().or_else(|| Some(e.name.clone())))
                    .unwrap_or_else(|| ev.message.clone());
                *causes.entry(cause).or_default() += 1;
            }

            let status = classify_trend(recent_count, previous_count).to_string();
            let mut cause_list: Vec<(String, usize)> = causes.into_iter().collect();
            cause_list.sort_by(|a, b| b.1.cmp(&a.1).then_with(|| a.0.cmp(&b.0)));
            let top_causes = cause_list.into_iter().take(3).map(|(c, _)| c).collect();

            let daily_counts = per_day
                .into_iter()
                .map(|(date, count)| DailyCount { date, count })
                .collect();

            insights.push(SignalInsight {
                signal_type,
                title,
                category,
                is_custom,
                severity,
                status,
                total_count: group_events.len() as i64,
                unseen_count,
                recent_count,
                previous_count,
                affected_traces: traces.len() as i64,
                remedy,
                top_causes,
                daily_counts,
            });
        }

        insights.sort_by(|a, b| {
            b.severity
                .rank()
                .cmp(&a.severity.rank())
                .then_with(|| b.unseen_count.cmp(&a.unseen_count))
                .then_with(|| b.total_count.cmp(&a.total_count))
                .then_with(|| a.signal_type.cmp(&b.signal_type))
        });

        let daily_counts = overall_daily
            .into_iter()
            .map(|(date, count)| DailyCount { date, count })
            .collect();

        Ok(InsightsSummary {
            insights,
            total_events,
            total_unseen,
            daily_counts,
        })
    }
}

fn classify_trend(recent: i64, previous: i64) -> &'static str {
    if recent > 0 && previous == 0 {
        "new"
    } else if recent == 0 && previous > 0 {
        "falling"
    } else if recent > previous {
        "rising"
    } else if recent < previous {
        "falling"
    } else {
        "ongoing"
    }
}

pub fn utc_date_from_ms(ms: i64) -> String {
    DateTime::<Utc>::from_timestamp_millis(ms)
        .unwrap_or(DateTime::<Utc>::UNIX_EPOCH)
        .format("%Y-%m-%d")
        .to_string()
}

fn read_event(row: &Row<'_>) -> duckdb::Result<SignalEvent> {
    let severity_str: String = row.get(2)?;
    let details_text: String = row.get(5)?;
    let details: SignalDetails =
        serde_json::from_str(&details_text).unwrap_or_else(|_| SignalDetails {
            spans: 0,
            group: String::new(),
            trace_ids: Vec::new(),
            group_trace_ids: Vec::new(),
            span_ids: Vec::new(),
            why: String::new(),
            parameters: json!({}),
            measurements: json!({}),
            evidence: Vec::new(),
            evidence_truncated: false,
            recommended_actions: Vec::new(),
        });
    Ok(SignalEvent {
        id: row.get(0)?,
        signal_type: row.get(1)?,
        severity: SignalSeverity::parse(&severity_str).unwrap_or(SignalSeverity::Medium),
        service_name: row.get(3)?,
        message: row.get(4)?,
        details,
        trace_id: row.get(6)?,
        conversation_id: row.get(7)?,
        dedupe_key: row.get(8)?,
        occurred_at_ms: row.get(9)?,
        seen_at_ms: row.get(10)?,
    })
}

fn read_subscription(row: &Row<'_>) -> duckdb::Result<SignalSubscription> {
    let config_text: String = row.get(3)?;
    let config = serde_json::from_str(&config_text).unwrap_or(Value::Object(Default::default()));
    Ok(SignalSubscription {
        service_name: row.get(0)?,
        signal_type: row.get(1)?,
        enabled: row.get(2)?,
        config,
        updated_at_ms: row.get(4)?,
    })
}

fn read_custom_signal(row: &Row<'_>) -> duckdb::Result<CustomSignalDef> {
    let severity_str: String = row.get(3)?;
    let spec_text: String = row.get(6)?;
    let spec: CustomSignalSpec = serde_json::from_str(&spec_text).map_err(|err| {
        duckdb::Error::FromSqlConversionFailure(6, duckdb::types::Type::Text, Box::new(err))
    })?;
    Ok(CustomSignalDef {
        signal_type: row.get(0)?,
        title: row.get(1)?,
        description: row.get(2)?,
        severity: SignalSeverity::parse(&severity_str).unwrap_or(SignalSeverity::Medium),
        remedy: row.get(4)?,
        enabled: row.get(5)?,
        spec,
        created_at_ns: row.get(7)?,
        updated_at_ns: row.get(8)?,
    })
}
