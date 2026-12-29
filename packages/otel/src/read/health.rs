//! How well the spans of a capability do.

use std::{
    collections::HashMap,
    time::{SystemTime, UNIX_EPOCH},
};

use anyhow::Result;
use duckdb::params_from_iter;
use serde_json::{Map, Value, json};
use uuid::Uuid;

use super::{During, Which, during, of_project, scores::latest_scores};
use crate::{
    lake::Lake,
    pb::{
        FailureRow, GetCapabilityHealthRequest, GetCapabilityHealthResponse, HealthMetric,
        ListFailuresRequest, ListRootOutcomesRequest, RootOutcome,
    },
};

/// A lower score is a failure.
const PASS: f64 = 0.5;

/// The time some days ago, in ms.
fn days_ago(days: i32) -> i64 {
    let now = SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default();
    now.as_millis() as i64 - i64::from(days.max(1)) * 24 * 60 * 60 * 1_000
}

fn ratio(part: i64, whole: i64) -> Option<f64> {
    (whole > 0).then(|| part as f64 / whole as f64)
}

impl Lake {
    /// The spans of the last days and their scores, and each check beside the days before.
    pub(crate) fn capability_health(
        &self,
        project: Uuid,
        request: &GetCapabilityHealthRequest,
    ) -> Result<GetCapabilityHealthResponse> {
        let since_ms = days_ago(request.days);
        let previous_ms = days_ago(request.days.max(1).saturating_mul(2));
        let reader = self.reader()?;
        let conn = reader.unchecked_transaction()?;
        let mut which = Which::of(project);
        which.number("start_ns >=", Some(since_ms.saturating_mul(1_000_000)));
        which.text("capability_id = ?", &request.capability_id);
        let mut health = conn.query_row(
            &format!(
                "SELECT count(DISTINCT trace_key),
                     count(DISTINCT trace_key) FILTER (WHERE status_code = 2), count(*),
                     avg(duration_ns) FILTER (WHERE parent_span_id IS NULL) / 1e6,
                     quantile_cont(duration_ns, 0.95) FILTER (WHERE parent_span_id IS NULL) / 1e6
                 FROM spans WHERE {}",
                which.sql
            ),
            params_from_iter(which.args),
            |row| {
                Ok(GetCapabilityHealthResponse {
                    traces: row.get(0)?,
                    errors: row.get(1)?,
                    spans: row.get(2)?,
                    avg_duration_ms: row.get(3)?,
                    p95_duration_ms: row.get(4)?,
                    ..Default::default()
                })
            },
        )?;
        health.error_rate = ratio(health.errors, health.traces);

        // A span that was scored again counts once in a period, with its last score there. The
        // row without a name is about the scores of the spans themselves.
        let mut which = Which::of(project);
        which.number("created_at_ms >=", Some(previous_ms));
        which.text("capability_id = ?", &request.capability_id);
        let mut stmt = conn.prepare(&format!(
            "WITH latest AS MATERIALIZED (
                 SELECT created_at_ms >= {since_ms} AS is_current,
                     arg_max_null(score, created_at_ms) AS score,
                     arg_max(checks, created_at_ms) AS checks
                 FROM scores WHERE {} AND span_id IS NOT NULL
                 GROUP BY trace_id, span_id, is_current
             ), numbers AS (
                 SELECT NULL AS name, score, is_current FROM latest
                 UNION ALL
                 SELECT checked.name, checked.score, is_current
                 FROM (SELECT is_current, unnest(checks) AS checked FROM latest)
             )
             SELECT name, count(score) FILTER (WHERE is_current) AS scored,
                 avg(score) FILTER (WHERE is_current),
                 avg((score >= {PASS})::INTEGER) FILTER (WHERE is_current),
                 avg(score) FILTER (WHERE NOT is_current),
                 avg((score >= {PASS})::INTEGER) FILTER (WHERE NOT is_current)
             FROM numbers GROUP BY name HAVING scored > 0 ORDER BY name NULLS FIRST",
            which.sql
        ))?;
        let mut rows = stmt.query(params_from_iter(which.args))?;
        while let Some(row) = rows.next()? {
            let (scored, avg_score, pass_rate) = (row.get(1)?, row.get(2)?, row.get(3)?);
            match row.get(0)? {
                None => {
                    health.scored = scored;
                    health.coverage = ratio(scored, health.spans);
                    (health.avg_score, health.pass_rate) = (avg_score, pass_rate);
                }
                Some(name) => health.metrics.push(HealthMetric {
                    name,
                    scored,
                    avg_score,
                    pass_rate,
                    previous_avg_score: row.get(4)?,
                    previous_pass_rate: row.get(5)?,
                    ..Default::default()
                }),
            }
        }
        Ok(health)
    }

    /// The newest spans that ended in an error, or whose score or one of its checks is low.
    pub(crate) fn failures(
        &self,
        project: Uuid,
        request: &ListFailuresRequest,
    ) -> Result<Vec<FailureRow>> {
        let since_ns = days_ago(request.since_days).saturating_mul(1_000_000);
        let limit = request.limit.clamp(1, 200);
        let of_project = of_project(project);
        let reader = self.reader()?;
        let conn = reader.unchecked_transaction()?;
        // A score has the start of its trace, which can lie before that of the span.
        let first_ns: i64 = conn.query_row(
            &format!(
                "SELECT COALESCE(min(first_ns), {since_ns}) FROM traces
                 WHERE {of_project} AND last_ns >= {since_ns}"
            ),
            [],
            |row| row.get(0),
        )?;
        let scored = During { first_ns, last_ns: i64::MAX }.of_scores().condition();
        let mut which = Which::of(project);
        which.number("start_ns >=", Some(since_ns));
        which.text("capability_id = ?", &request.capability_id);
        let found: Vec<(String, String, String, String)> = conn
            .prepare(&format!(
                "WITH latest AS (
                     SELECT trace_id, span_id, arg_max_null(
                         least(score, list_min([checked.score FOR checked IN checks])),
                         created_at_ms
                     ) AS lowest
                     FROM scores
                     WHERE {of_project} AND {scored} AND span_id IS NOT NULL
                     GROUP BY trace_id, span_id
                 )
                 SELECT trace_id, span_id, name, status_message
                 FROM spans LEFT JOIN latest USING (trace_id, span_id)
                 WHERE {} AND (status_code = 2 OR lowest < {PASS})
                 ORDER BY start_ns DESC LIMIT {limit}",
                which.sql
            ))?
            .query_map(params_from_iter(which.args), |row| {
                Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?))
            })?
            .collect::<duckdb::Result<_>>()?;

        let trace_ids: Vec<String> = found.iter().map(|(trace_id, ..)| trace_id.clone()).collect();
        let mut metrics: HashMap<(String, String), String> = HashMap::new();
        if let Some(during) = during(&conn, project, &trace_ids)? {
            for score in latest_scores(&conn, project, during, &trace_ids, "")? {
                metrics.insert((score.trace_id, score.source_id), score.metrics_json);
            }
        }
        Ok(found
            .into_iter()
            .map(|(trace_id, span_id, name, summary)| {
                let metrics = metrics.get(&(trace_id.clone(), span_id));
                FailureRow {
                    trace_id,
                    summary,
                    tools_json: json!([name]).to_string(),
                    failed_scores_json: metrics.map_or_else(|| "[]".into(), |text| failed_checks(text)),
                    ..Default::default()
                }
            })
            .collect())
    }

    /// Root spans of a capability that arrived in a window, in the order of their IDs.
    pub(crate) fn root_outcomes(
        &self,
        project: Uuid,
        request: &ListRootOutcomesRequest,
    ) -> Result<Vec<RootOutcome>> {
        let from_ms = request.received_at_ms_gte;
        let mut which = Which::of(project);
        which.number("received_at_ms >=", Some(from_ms));
        which.number("received_at_ms <", Some(request.received_at_ms_lt));
        which.and("parent_span_id IS NULL AND capability_id = ? AND span_id > ?");
        which.args.push(request.capability_id.clone().into());
        which.args.push(request.after_span_id.clone().into());
        let conn = self.reader()?;
        // A span is scored after it arrived. One that no check applies to has the record of its
        // trace.
        let mut stmt = conn.prepare(&format!(
            "WITH roots AS (
                 SELECT span_id, trace_id, status_code FROM spans WHERE {}
                 ORDER BY span_id LIMIT {}
             ), final AS (
                 SELECT span_id, trace_id, score, created_at_ms FROM scores
                 WHERE {} AND created_at_ms >= {from_ms}
             ), judged AS (
                 SELECT DISTINCT trace_id, TRUE AS is_judged FROM final WHERE span_id IS NULL
             )
             SELECT span_id, trace_id, status_code,
                 count(created_at_ms) > 0 OR bool_or(is_judged) IS NOT NULL,
                 arg_max_null(score, created_at_ms)
             FROM roots LEFT JOIN final USING (trace_id, span_id) LEFT JOIN judged USING (trace_id)
             GROUP BY span_id, trace_id, status_code ORDER BY span_id",
            which.sql,
            request.limit.clamp(1, 1_000),
            of_project(project)
        ))?;
        let outcomes = stmt
            .query_map(params_from_iter(which.args), |row| {
                Ok(RootOutcome {
                    span_id: row.get(0)?,
                    trace_id: row.get(1)?,
                    status_code: row.get(2)?,
                    evaluated: row.get(3)?,
                    score: row.get(4)?,
                    ..Default::default()
                })
            })?
            .collect::<duckdb::Result<_>>()?;
        Ok(outcomes)
    }
}

/// The checks with a low score, with their reasons.
fn failed_checks(metrics: &str) -> String {
    let metrics: Map<String, Value> = serde_json::from_str(metrics).unwrap_or_default();
    let failed = metrics.into_iter().filter_map(|(name, metric)| {
        let score = metric.get("score")?.as_f64().filter(|score| *score < PASS)?;
        let reason = metric.get("reason").and_then(Value::as_str).unwrap_or_default();
        Some(json!({ "metric": name, "score": score, "reason": reason }))
    });
    Value::Array(failed.collect()).to_string()
}
