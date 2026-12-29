//! Scores. They are only ever added, so the latest one of a span or a trace counts.

use anyhow::Result;
use duckdb::{Connection, params_from_iter};
use uuid::Uuid;

use super::{During, Which, during};
use crate::{lake::Lake, pb::TraceScore};

/// A trace that had ended longer ago than this when it arrived is history that a connector brings.
/// The loader does not queue it for a score.
pub const SCORED_DAYS: i64 = 7;

/// The source of a score that a trace has as a whole.
pub(crate) const TRAJECTORY: &str = "trajectory";
pub(crate) const WAITING: &str = "Waiting to be scored.";
const JUST_NOW_MS: i64 = 15 * 60 * 1_000;

/// Why a trace of `traces` has no score when no work waits for it. One that came just now can lack
/// both for a moment.
pub(super) fn why_unscored() -> String {
    let old_ms = SCORED_DAYS * 24 * 60 * 60 * 1_000;
    format!(
        "CASE WHEN ended_ns // 1000000 < last_received_ms - {old_ms}
             THEN 'Older than {SCORED_DAYS} days when it arrived.'
             WHEN last_received_ms > epoch_ms(now()) - {JUST_NOW_MS} THEN '{WAITING}'
             ELSE 'Received before scoring covered every trace.' END"
    )
}

/// The scores of these traces and of their spans, oldest first. `during` is the time that the
/// traces cover. A `source_id` picks the scores of one span, or of a trace itself.
pub(super) fn latest_scores(
    conn: &Connection,
    project: Uuid,
    during: During,
    trace_ids: &[String],
    source_id: &str,
) -> Result<Vec<TraceScore>> {
    let mut which = Which::of(project);
    which.and(&during.of_scores().condition());
    which.list("trace_id IN (SELECT unnest(?::VARCHAR[]))", trace_ids);
    which.text("COALESCE(span_id, trace_id) = ?", source_id);
    let mut stmt = conn.prepare(&format!(
        "SELECT IF(span_id IS NULL, '{TRAJECTORY}', 'span') AS source_type,
             COALESCE(span_id, trace_id) AS source_id, trace_id, score, metrics, created_at_ms,
             span_count, reason
         FROM scores
         WHERE {}
         QUALIFY row_number() OVER (PARTITION BY trace_id, span_id ORDER BY created_at_ms DESC) = 1
         ORDER BY created_at_ms, trace_id, source_id",
        which.sql
    ))?;
    let scores = stmt
        .query_map(params_from_iter(which.args), |row| {
            Ok(TraceScore {
                source_type: row.get("source_type")?,
                source_id: row.get("source_id")?,
                trace_id: row.get("trace_id")?,
                score: row.get("score")?,
                metrics_json: row.get("metrics")?,
                created_at_ms: row.get("created_at_ms")?,
                span_count: row.get("span_count")?,
                reason: row.get("reason")?,
                ..Default::default()
            })
        })?
        .collect::<duckdb::Result<_>>()?;
    Ok(scores)
}

impl Lake {
    /// The scores of these traces and of their spans, oldest first, or of one source in them.
    pub(crate) fn trace_scores(
        &self,
        project: Uuid,
        trace_ids: &[String],
        source_id: &str,
    ) -> Result<Vec<TraceScore>> {
        let reader = self.reader()?;
        let conn = reader.unchecked_transaction()?;
        match during(&conn, project, trace_ids)? {
            Some(during) => latest_scores(&conn, project, during, trace_ids, source_id),
            None => Ok(Vec::new()),
        }
    }

    /// Those of these traces that the store has, and why each has no score.
    pub(crate) fn why_unscored(
        &self,
        project: Uuid,
        trace_ids: &[String],
    ) -> Result<Vec<(String, String)>> {
        let mut which = Which::of(project);
        which.traces(trace_ids);
        let conn = self.reader()?;
        let mut stmt = conn.prepare(&format!(
            "SELECT trace_id, {} FROM traces WHERE {}",
            why_unscored(),
            which.sql
        ))?;
        let traces = stmt
            .query_map(params_from_iter(which.args), |row| Ok((row.get(0)?, row.get(1)?)))?
            .collect::<duckdb::Result<_>>()?;
        Ok(traces)
    }
}
