use chrono::{DateTime, Utc};
use serde_json::Value;
use sqlx::Row;
use uuid::Uuid;

use crate::{
    model::{ControlPlaneError, Result},
    store::PgControlPlaneStore,
};

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PgSpanId {
    pub span_id: String,
    /// Compressed size of the payload.
    pub bytes: u64,
    pub scored: bool,
}

#[derive(Debug, Clone)]
pub struct PgEvaluation {
    pub span_id: String,
    pub trace_id: String,
    pub eval_attributes: Value,
    pub received_at_ms: i64,
}

#[derive(Debug, Clone)]
pub struct PgSpanRow {
    pub span_id: String,
    pub trace_id: String,
    pub parent_span_id: Option<String>,
    pub span_type: String,
    pub operation: String,
    pub name: String,
    pub kind: i32,
    pub start_time_ns: i64,
    pub end_time_ns: i64,
    pub duration_ns: i64,
    pub status_code: i32,
    pub status_message: String,
    pub service_name: String,
    pub resource_attrs: Value,
    pub scope_name: String,
    pub scope_version: String,
    pub attributes: Value,
    pub usage: Option<Value>,
    pub events: Value,
    pub links: Value,
    pub capability_id: Option<Uuid>,
    pub conversation_id: Option<Uuid>,
    pub conversation_external_id: Option<String>,
    pub eval_attributes: Value,
    pub feedback_score: Option<Value>,
    pub received_at_ms: i64,
}

#[derive(Debug, Clone)]
pub struct PgSignalEventRow {
    pub id: Uuid,
    pub signal_type: String,
    pub trace_id: String,
    pub message: String,
    pub details: Value,
    pub dedupe_key: String,
    pub occurred_at_ms: i64,
    pub seen_at_ms: Option<i64>,
    pub conversation_id: Option<String>,
}

#[derive(Debug, Clone)]
pub struct PgSignalSubscriptionRow {
    pub signal_type: String,
    pub enabled: bool,
    pub config: Value,
    pub updated_at_ms: i64,
}

impl PgControlPlaneStore {
    /// Projects that hold traces or signals without a receipt for this many spans. None when the
    /// backend dropped those tables.
    pub async fn projects_to_backfill(&self) -> Result<Vec<Uuid>> {
        let exists: bool = sqlx::query_scalar("SELECT to_regclass('overbae_span') IS NOT NULL")
            .fetch_one(self.pool())
            .await
            .map_err(storage)?;
        if !exists {
            return Ok(Vec::new());
        }
        sqlx::query(
            "CREATE TABLE IF NOT EXISTS overbae_spanbackfill (
                 project_id UUID PRIMARY KEY,
                 spans BIGINT NOT NULL,
                 finished_at TIMESTAMPTZ NOT NULL
             )",
        )
        .execute(self.pool())
        .await
        .map_err(storage)?;
        sqlx::query_scalar(
            "SELECT p.id FROM overbae_project p
             LEFT JOIN overbae_spanbackfill f ON f.project_id = p.id
             LEFT JOIN (
                 SELECT project_id, count(*) AS spans FROM overbae_span GROUP BY project_id
             ) s ON s.project_id = p.id
             WHERE (s.spans IS NOT NULL
                 OR EXISTS (SELECT 1 FROM overbae_signalevent e WHERE e.project_id = p.id)
                 OR EXISTS (SELECT 1 FROM overbae_signalsubscription b WHERE b.project_id = p.id))
               AND f.spans IS DISTINCT FROM COALESCE(s.spans, 0)
             ORDER BY p.created_at",
        )
        .fetch_all(self.pool())
        .await
        .map_err(storage)
    }

    /// The receipt the backend needs before it drops a project's rows.
    pub async fn record_backfill(&self, project_id: Uuid, spans: i64) -> Result<()> {
        sqlx::query(
            "INSERT INTO overbae_spanbackfill (project_id, spans, finished_at)
             VALUES ($1, $2, NOW())
             ON CONFLICT (project_id) DO UPDATE
             SET spans = EXCLUDED.spans, finished_at = EXCLUDED.finished_at",
        )
        .bind(project_id)
        .bind(spans)
        .execute(self.pool())
        .await
        .map_err(storage)?;
        Ok(())
    }

    /// One page of span IDs in order, with no payload read.
    pub async fn fetch_span_id_page(
        &self,
        project_id: Uuid,
        after_span_id: Option<&str>,
        limit: i64,
    ) -> Result<Vec<PgSpanId>> {
        let rows = sqlx::query(
            "SELECT
                 span_id,
                 (COALESCE(pg_column_size(attributes), 0)
                  + COALESCE(pg_column_size(eval_attributes), 0)
                  + COALESCE(pg_column_size(events), 0))::BIGINT AS bytes,
                 COALESCE(eval_attributes ? 'score', FALSE) AS scored
             FROM overbae_span
             WHERE project_id = $1
               AND ($2::text IS NULL OR span_id > $2)
             ORDER BY span_id ASC
             LIMIT $3",
        )
        .bind(project_id)
        .bind(after_span_id)
        .bind(limit)
        .fetch_all(self.pool())
        .await
        .map_err(storage)?;

        rows.into_iter()
            .map(|row| {
                let bytes: i64 = row.try_get("bytes").map_err(storage)?;
                Ok(PgSpanId {
                    span_id: row.try_get("span_id").map_err(storage)?,
                    bytes: u64::try_from(bytes).unwrap_or(0),
                    scored: row.try_get("scored").map_err(storage)?,
                })
            })
            .collect()
    }

    pub async fn fetch_evaluations(&self, span_ids: &[String]) -> Result<Vec<PgEvaluation>> {
        let rows = sqlx::query(
            "SELECT span_id, trace_id, eval_attributes, received_at
             FROM overbae_span
             WHERE span_id = ANY($1)",
        )
        .bind(span_ids)
        .fetch_all(self.pool())
        .await
        .map_err(storage)?;
        rows.into_iter()
            .map(|row| {
                let received_at: DateTime<Utc> = row.try_get("received_at").map_err(storage)?;
                Ok(PgEvaluation {
                    span_id: row.try_get("span_id").map_err(storage)?,
                    trace_id: row.try_get("trace_id").map_err(storage)?,
                    eval_attributes: row.try_get("eval_attributes").map_err(storage)?,
                    received_at_ms: received_at.timestamp_millis(),
                })
            })
            .collect()
    }

    /// Fetches full span rows for an exact set of `span_id`s via the primary key index.
    pub async fn fetch_spans_by_ids(&self, span_ids: &[String]) -> Result<Vec<PgSpanRow>> {
        if span_ids.is_empty() {
            return Ok(Vec::new());
        }
        let rows = sqlx::query(
            "SELECT
                 s.span_id,
                 s.trace_id,
                 s.parent_span_id,
                 s.span_type,
                 s.operation,
                 s.name,
                 s.kind,
                 s.start_time_ns,
                 s.end_time_ns,
                 s.duration_ns,
                 s.status_code,
                 s.status_message,
                 s.service_name,
                 s.resource_attrs,
                 s.scope_name,
                 s.scope_version,
                 s.attributes,
                 s.usage,
                 s.events,
                 s.links,
                 s.capability_id,
                 s.conversation_id,
                 c.external_id AS conversation_external_id,
                 s.eval_attributes,
                 s.feedback_score,
                 s.received_at
             FROM overbae_span s
             LEFT JOIN overbae_conversation c ON c.id = s.conversation_id
             WHERE s.span_id = ANY($1)
             ORDER BY s.span_id ASC",
        )
        .bind(span_ids)
        .fetch_all(self.pool())
        .await
        .map_err(storage)?;

        rows.into_iter()
            .map(|row| {
                let kind: i16 = row.try_get("kind").map_err(storage)?;
                let status_code: i16 = row.try_get("status_code").map_err(storage)?;
                let received_at: DateTime<Utc> = row.try_get("received_at").map_err(storage)?;
                Ok(PgSpanRow {
                    span_id: row.try_get("span_id").map_err(storage)?,
                    trace_id: row.try_get("trace_id").map_err(storage)?,
                    parent_span_id: row.try_get("parent_span_id").map_err(storage)?,
                    span_type: row.try_get("span_type").map_err(storage)?,
                    operation: row.try_get("operation").map_err(storage)?,
                    name: row.try_get("name").map_err(storage)?,
                    kind: i32::from(kind),
                    start_time_ns: row.try_get("start_time_ns").map_err(storage)?,
                    end_time_ns: row.try_get("end_time_ns").map_err(storage)?,
                    duration_ns: row.try_get("duration_ns").map_err(storage)?,
                    status_code: i32::from(status_code),
                    status_message: row.try_get("status_message").map_err(storage)?,
                    service_name: row.try_get("service_name").map_err(storage)?,
                    resource_attrs: row.try_get("resource_attrs").map_err(storage)?,
                    scope_name: row.try_get("scope_name").map_err(storage)?,
                    scope_version: row.try_get("scope_version").map_err(storage)?,
                    attributes: row.try_get("attributes").map_err(storage)?,
                    usage: row.try_get("usage").map_err(storage)?,
                    events: row.try_get("events").map_err(storage)?,
                    links: row.try_get("links").map_err(storage)?,
                    capability_id: row.try_get("capability_id").map_err(storage)?,
                    conversation_id: row.try_get("conversation_id").map_err(storage)?,
                    conversation_external_id: row
                        .try_get("conversation_external_id")
                        .map_err(storage)?,
                    eval_attributes: row.try_get("eval_attributes").map_err(storage)?,
                    feedback_score: row.try_get("feedback_score").map_err(storage)?,
                    received_at_ms: received_at.timestamp_millis(),
                })
            })
            .collect()
    }

    pub async fn fetch_signal_events(&self, project_id: Uuid) -> Result<Vec<PgSignalEventRow>> {
        let rows = sqlx::query(
            "SELECT
                 e.id,
                 e.signal_type,
                 e.trace_id,
                 e.message,
                 e.details,
                 e.dedupe_key,
                 e.occurred_at,
                 e.seen_at,
                 COALESCE(NULLIF(c.external_id, ''), c.id::text) AS conversation_id
             FROM overbae_signalevent e
             LEFT JOIN overbae_conversation c ON c.id = e.conversation_id
             WHERE e.project_id = $1
             ORDER BY e.occurred_at ASC, e.id ASC",
        )
        .bind(project_id)
        .fetch_all(self.pool())
        .await
        .map_err(storage)?;

        rows.into_iter()
            .map(|row| {
                let occurred_at: DateTime<Utc> = row.try_get("occurred_at").map_err(storage)?;
                let seen_at: Option<DateTime<Utc>> = row.try_get("seen_at").map_err(storage)?;
                Ok(PgSignalEventRow {
                    id: row.try_get("id").map_err(storage)?,
                    signal_type: row.try_get("signal_type").map_err(storage)?,
                    trace_id: row.try_get("trace_id").map_err(storage)?,
                    message: row.try_get("message").map_err(storage)?,
                    details: row.try_get("details").map_err(storage)?,
                    dedupe_key: row.try_get("dedupe_key").map_err(storage)?,
                    occurred_at_ms: occurred_at.timestamp_millis(),
                    seen_at_ms: seen_at.map(|ts| ts.timestamp_millis()),
                    conversation_id: row.try_get("conversation_id").map_err(storage)?,
                })
            })
            .collect()
    }

    pub async fn fetch_project_signal_subscriptions(
        &self,
        project_id: Uuid,
    ) -> Result<Vec<PgSignalSubscriptionRow>> {
        let rows = sqlx::query(
            "SELECT signal_type, enabled, config, updated_at
             FROM overbae_signalsubscription
             WHERE project_id = $1 AND capability_id IS NULL
             ORDER BY signal_type ASC",
        )
        .bind(project_id)
        .fetch_all(self.pool())
        .await
        .map_err(storage)?;

        rows.into_iter()
            .map(|row| {
                let updated_at: DateTime<Utc> = row.try_get("updated_at").map_err(storage)?;
                Ok(PgSignalSubscriptionRow {
                    signal_type: row.try_get("signal_type").map_err(storage)?,
                    enabled: row.try_get("enabled").map_err(storage)?,
                    config: row.try_get("config").map_err(storage)?,
                    updated_at_ms: updated_at.timestamp_millis(),
                })
            })
            .collect()
    }
}

fn storage(err: sqlx::Error) -> ControlPlaneError {
    ControlPlaneError::Storage(anyhow::anyhow!(err))
}
