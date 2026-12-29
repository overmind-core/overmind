//! Signal subscriptions, and the events that the built-in rules found.

use serde_json::Value;
use signals::{EventFacts, SignalEvent, SignalSeverity, SignalSubscription};
use sqlx::{PgPool, Row, postgres::PgRow};
use uuid::Uuid;

use crate::{model::Result, store::storage};

/// Insights look at no more than the newest of these.
const INSIGHT_EVENTS: i64 = 10_000;

/// An empty text matches everything.
#[derive(Debug, Clone, Default)]
pub struct EventFilter {
    /// Also one of a release before this one: `sig_` and the start of the `dedupe_key`.
    pub id: String,
    pub service_name: String,
    pub signal_type: String,
    pub severity: Option<SignalSeverity>,
    pub unseen_only: bool,
    pub trace_id: String,
    pub since_ms: Option<i64>,
}

#[derive(Debug, Clone)]
pub struct SignalEventPage {
    pub events: Vec<SignalEvent>,
    pub total_count: i64,
    pub unseen_count: i64,
}

#[derive(Clone)]
pub struct SignalRows {
    pool: PgPool,
}

impl SignalRows {
    pub fn new(pool: PgPool) -> Self {
        Self { pool }
    }

    pub async fn subscriptions(&self, project: Uuid) -> Result<Vec<SignalSubscription>> {
        let rows = sqlx::query(
            "SELECT service_name, signal_type, enabled, config, updated_at_ms
             FROM overbae_signalsetting WHERE project_id = $1
             ORDER BY service_name, signal_type",
        )
        .bind(project)
        .fetch_all(&self.pool)
        .await
        .map_err(storage)?;
        let read = |row: &PgRow| -> sqlx::Result<_> {
            Ok(SignalSubscription {
                service_name: row.try_get("service_name")?,
                signal_type: row.try_get("signal_type")?,
                enabled: row.try_get("enabled")?,
                config: row.try_get("config")?,
                updated_at_ms: row.try_get("updated_at_ms")?,
            })
        };
        rows.iter().map(read).collect::<sqlx::Result<_>>().map_err(storage)
    }

    pub async fn subscribe(&self, project: Uuid, wanted: &SignalSubscription) -> Result<()> {
        sqlx::query(
            "INSERT INTO overbae_signalsetting
                 (project_id, service_name, signal_type, enabled, config, updated_at_ms)
             VALUES ($1, $2, $3, $4, $5, $6)
             ON CONFLICT (project_id, service_name, signal_type) DO UPDATE
             SET enabled = EXCLUDED.enabled, config = EXCLUDED.config,
                 updated_at_ms = EXCLUDED.updated_at_ms",
        )
        .bind(project)
        .bind(&wanted.service_name)
        .bind(&wanted.signal_type)
        .bind(wanted.enabled)
        .bind(&wanted.config)
        .bind(wanted.updated_at_ms)
        .execute(&self.pool)
        .await
        .map(drop)
        .map_err(storage)
    }

    /// Keeps the events that the project does not have yet, and returns how many those are.
    pub async fn add(&self, project: Uuid, events: &[SignalEvent]) -> Result<u64> {
        if events.is_empty() {
            return Ok(0);
        }
        let rows = serde_json::to_value(events).map_err(storage)?;
        let added = sqlx::query(
            "INSERT INTO overbae_tracesignal
                 (id, project_id, signal_type, severity, service_name, message, details, trace_id,
                  conversation_id, dedupe_key, occurred_at_ms, seen_at_ms)
             SELECT event.id, project.id, signal_type, severity, service_name, message, details,
                 trace_id, conversation_id, dedupe_key, occurred_at_ms, seen_at_ms
             FROM jsonb_to_recordset($2) AS event(id uuid, signal_type text, severity text,
                 service_name text, message text, details jsonb, trace_id text,
                 conversation_id text, dedupe_key text, occurred_at_ms bigint, seen_at_ms bigint)
             -- A project that is gone gets none.
             JOIN overbae_project project ON project.id = $1
             ON CONFLICT (project_id, dedupe_key) DO NOTHING",
        )
        .bind(project)
        .bind(without_nul(rows))
        .execute(&self.pool)
        .await
        .map_err(storage)?;
        Ok(added.rows_affected())
    }

    /// The newest matching events first, with the counts of all that match.
    pub async fn list(
        &self,
        project: Uuid,
        filter: &EventFilter,
        offset: i64,
        limit: i64,
    ) -> Result<SignalEventPage> {
        let rows = sqlx::query(
            "WITH matching AS NOT MATERIALIZED (
                 SELECT * FROM overbae_tracesignal
                 WHERE project_id = $1
                   AND ($2 = '' OR id::text = $2 OR 'sig_' || left(dedupe_key, 24) = $2)
                   AND ($3 = '' OR service_name = $3)
                   AND ($4 = '' OR signal_type = $4)
                   AND ($5::text IS NULL OR severity = $5)
                   AND (NOT $6 OR seen_at_ms IS NULL)
                   AND ($7 = '' OR trace_id = $7)
                   AND ($8::bigint IS NULL OR occurred_at_ms >= $8)
             ), page AS (
                 SELECT * FROM matching ORDER BY occurred_at_ms DESC, id DESC LIMIT $9 OFFSET $10
             )
             SELECT total, unseen, page.*
             FROM (
                 SELECT count(*) AS total, count(*) FILTER (WHERE seen_at_ms IS NULL) AS unseen
                 FROM matching
             ) counted
             LEFT JOIN page ON TRUE
             ORDER BY page.occurred_at_ms DESC, page.id DESC",
        )
        .bind(project)
        .bind(&filter.id)
        .bind(&filter.service_name)
        .bind(&filter.signal_type)
        .bind(filter.severity.map(SignalSeverity::as_str))
        .bind(filter.unseen_only)
        .bind(&filter.trace_id)
        .bind(filter.since_ms)
        .bind(limit)
        .bind(offset)
        .fetch_all(&self.pool)
        .await
        .map_err(storage)?;
        let read = || -> sqlx::Result<_> {
            Ok(SignalEventPage {
                total_count: rows[0].try_get("total")?,
                unseen_count: rows[0].try_get("unseen")?,
                // A page past the end still has the row with the counts.
                events: rows.iter().filter_map(|row| event(row).transpose()).collect::<sqlx::Result<_>>()?,
            })
        };
        read().map_err(storage)
    }

    /// Marks unseen events as seen: those of `ids`, or all of them without any.
    pub async fn mark_seen(
        &self,
        project: Uuid,
        ids: Option<&[Uuid]>,
        service_name: &str,
        signal_type: &str,
        at_ms: i64,
    ) -> Result<i64> {
        let marked = sqlx::query(
            "UPDATE overbae_tracesignal SET seen_at_ms = $2
             WHERE project_id = $1 AND seen_at_ms IS NULL
               AND ($3::uuid[] IS NULL OR id = ANY($3))
               AND ($4 = '' OR service_name = $4)
               AND ($5 = '' OR signal_type = $5)",
        )
        .bind(project)
        .bind(at_ms)
        .bind(ids)
        .bind(service_name)
        .bind(signal_type)
        .execute(&self.pool)
        .await
        .map_err(storage)?;
        Ok(marked.rows_affected() as i64)
    }

    /// What the insights read of the events since `since_ms`.
    pub async fn facts(
        &self,
        project: Uuid,
        since_ms: i64,
        service_name: &str,
    ) -> Result<Vec<EventFacts>> {
        let rows = sqlx::query(
            "SELECT signal_type, severity, occurred_at_ms, seen_at_ms IS NOT NULL AS seen,
                 jsonb_path_query_array(details, '$.trace_ids[*]') || to_jsonb(trace_id) AS traces,
                 COALESCE(details #>> '{evidence,0,reason}', details #>> '{evidence,0,name}',
                     message) AS cause
             FROM overbae_tracesignal
             WHERE project_id = $1 AND occurred_at_ms >= $2 AND ($3 = '' OR service_name = $3)
             ORDER BY occurred_at_ms DESC
             LIMIT $4",
        )
        .bind(project)
        .bind(since_ms)
        .bind(service_name)
        .bind(INSIGHT_EVENTS)
        .fetch_all(&self.pool)
        .await
        .map_err(storage)?;
        let read = |row: &PgRow| -> sqlx::Result<_> {
            let traces: Value = row.try_get("traces")?;
            let traces = traces.as_array().into_iter().flatten().filter_map(Value::as_str);
            Ok(EventFacts {
                signal_type: row.try_get("signal_type")?,
                severity: severity(row)?,
                occurred_at_ms: row.try_get("occurred_at_ms")?,
                seen: row.try_get("seen")?,
                trace_ids: traces.filter(|id| !id.is_empty()).map(Into::into).collect(),
                cause: row.try_get("cause")?,
            })
        };
        rows.iter().map(read).collect::<sqlx::Result<_>>().map_err(storage)
    }
}

fn severity(row: &PgRow) -> sqlx::Result<SignalSeverity> {
    let name: String = row.try_get("severity")?;
    Ok(SignalSeverity::parse(&name).unwrap_or(SignalSeverity::Medium))
}

fn event(row: &PgRow) -> sqlx::Result<Option<SignalEvent>> {
    let Some(id) = row.try_get("id")? else {
        return Ok(None);
    };
    Ok(Some(SignalEvent {
        id,
        signal_type: row.try_get("signal_type")?,
        severity: severity(row)?,
        service_name: row.try_get("service_name")?,
        message: row.try_get("message")?,
        // Events from before the collector have details of another shape.
        details: serde_json::from_value(row.try_get("details")?).unwrap_or_default(),
        trace_id: row.try_get("trace_id")?,
        conversation_id: row.try_get("conversation_id")?,
        dedupe_key: row.try_get("dedupe_key")?,
        occurred_at_ms: row.try_get("occurred_at_ms")?,
        seen_at_ms: row.try_get("seen_at_ms")?,
    }))
}

/// Postgres refuses the NUL character in a text, and what an agent wrote can hold one.
pub fn without_nul(value: Value) -> Value {
    match value {
        Value::String(text) if text.contains('\0') => text.replace('\0', "\u{fffd}").into(),
        Value::Array(items) => items.into_iter().map(without_nul).collect(),
        Value::Object(fields) => fields
            .into_iter()
            .map(|(key, value)| (key.replace('\0', "\u{fffd}"), without_nul(value)))
            .collect(),
        other => other,
    }
}
