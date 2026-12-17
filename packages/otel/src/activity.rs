//! Totals over many spans: sessions, capabilities, trigger evidence and daily counts.

use std::collections::{BTreeMap, BTreeSet};

use anyhow::Result;
use duckdb::{params, params_from_iter, types::Value as SqlValue};
use serde_json::{Map, Value};
use trace_types::classify_span_type;

use crate::{
    pb::{ListSessionsRequest, SessionOrder},
    store::{Store, UsageTotals},
};

const ROOT: &str = "(parent_span_id IS NULL OR parent_span_id = '')";
/// Attributes that decide a span's type, in the order they are selected.
const TYPE_KEYS: [&str; 6] = [
    "overmind.span.type",
    "overmind.span_type",
    "type",
    "openinference.span.kind",
    "gen_ai.operation.name",
    "gen_ai.tool.name",
];
const MAX_NAMES: usize = 50;

#[derive(Debug, Clone, PartialEq)]
pub struct SessionRow {
    pub conversation_id: String,
    pub capability_id: String,
    pub trace_count: i64,
    pub span_count: i64,
    pub start_time_ns: i64,
    pub end_time_ns: i64,
    pub score: Option<f64>,
    pub usage: UsageTotals,
}

#[derive(Debug, Clone, Default, PartialEq)]
pub struct CapabilityUsage {
    pub runs: i64,
    pub error_runs: i64,
    pub avg_duration_ms: Option<f64>,
    pub p95_duration_ms: Option<f64>,
    pub llm_calls: i64,
    pub tool_calls: i64,
    pub input_tokens: i64,
    pub output_tokens: i64,
    pub models: Vec<NamedCount>,
    pub tools: Vec<NamedCount>,
}

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct CapabilityTraces {
    pub capability_id: String,
    pub trace_count: i64,
    pub span_types: BTreeSet<String>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct NamedCount {
    pub name: String,
    pub calls: i64,
    pub errors: i64,
}

#[derive(Debug, Clone, PartialEq)]
pub struct RootOutcomeRow {
    pub span_id: String,
    pub trace_id: String,
    pub status_code: i32,
    pub evaluated: bool,
    pub score: Option<f64>,
}

/// Spans received on one UTC day.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DayCount {
    /// Days since 1970-01-01.
    pub day: i64,
    pub spans: i64,
    pub traces: i64,
    pub first_received_at_ms: i64,
    pub last_received_at_ms: i64,
}

/// The selected [`TYPE_KEYS`], which start at column `first`.
fn type_attributes(row: &duckdb::Row<'_>, first: usize) -> duckdb::Result<Map<String, Value>> {
    let mut attributes = Map::new();
    for (index, key) in TYPE_KEYS.iter().enumerate() {
        if let Some(value) = row.get::<_, Option<String>>(first + index)? {
            attributes.insert((*key).to_string(), Value::String(value));
        }
    }
    Ok(attributes)
}

impl Store {
    pub fn sessions(
        &self,
        req: &ListSessionsRequest,
        offset: i64,
        limit: i64,
    ) -> Result<(Vec<SessionRow>, i64)> {
        let mut having = vec!["TRUE"];
        let mut args: Vec<SqlValue> = Vec::new();
        if !req.conversation_id.is_empty() {
            having.push("conversation_id = ?");
            args.push(SqlValue::Text(req.conversation_id.clone()));
        }
        if !req.conversation_id_contains.is_empty() {
            having.push("strpos(lower(conversation_id), lower(?)) > 0");
            args.push(SqlValue::Text(req.conversation_id_contains.clone()));
        }
        if !req.capability_id.is_empty() {
            having.push("count(*) FILTER (WHERE capability_id = ?) > 0");
            args.push(SqlValue::Text(req.capability_id.clone()));
        }
        let scores = if self.table_exists("span_evals")? && self.table_exists("trajectory_evals")? {
            "SELECT t.conversation_id, avg(COALESCE(p.score, e.score)) AS score
             FROM tagged t
             LEFT JOIN trajectory_evals p ON p.trace_id = t.trace_id AND p.has_trajectory
             LEFT JOIN span_evals e ON e.span_id = t.span_id AND e.has_score
             WHERE t.is_root
             GROUP BY t.conversation_id"
        } else {
            "SELECT NULL::VARCHAR AS conversation_id, NULL::DOUBLE AS score WHERE FALSE"
        };
        let order = match req.order_by.as_known() {
            Some(SessionOrder::SESSION_ORDER_STARTED) => "started",
            Some(SessionOrder::SESSION_ORDER_CONVERSATION_ID) => "conversation_id",
            Some(SessionOrder::SESSION_ORDER_TRACES) => "traces",
            Some(SessionOrder::SESSION_ORDER_SPANS) => "spans",
            Some(SessionOrder::SESSION_ORDER_SCORE) => "score",
            Some(SessionOrder::SESSION_ORDER_TOTAL_TOKENS) => "tokens",
            Some(SessionOrder::SESSION_ORDER_TOTAL_COST) => "cost",
            Some(SessionOrder::SESSION_ORDER_MODEL) => "model",
            Some(SessionOrder::SESSION_ORDER_DURATION) => "ended - started",
            _ => "ended",
        };
        let direction = if req.ascending { "ASC" } else { "DESC" };
        args.push(SqlValue::BigInt(limit));
        args.push(SqlValue::BigInt(offset));
        let conn = self.reader()?;
        let conversation = self.columns().conversation;
        let capability = self.columns().capability;
        let mut stmt = conn.prepare(&format!(
            "WITH tagged AS (
                 SELECT {conversation} AS conversation_id, {capability} AS capability_id,
                        trace_id, span_id, {ROOT} AS is_root, start_time_ns, end_time_ns,
                        total_tokens, cost, cache_read_tokens, model
                 FROM spans
                 WHERE {conversation} IS NOT NULL
             ),
             sessions AS (
                 SELECT conversation_id,
                        arg_min(capability_id, start_time_ns)
                            FILTER (WHERE capability_id IS NOT NULL) AS capability_id,
                        count(DISTINCT trace_id) AS traces, count(*) AS spans,
                        min(start_time_ns) AS started, max(end_time_ns) AS ended,
                        CAST(sum(total_tokens) AS BIGINT) AS tokens, round(sum(cost), 6) AS cost,
                        CAST(sum(cache_read_tokens) AS BIGINT) AS cache_read,
                        arg_min(model, start_time_ns) FILTER (WHERE model IS NOT NULL) AS model
                 FROM tagged
                 GROUP BY conversation_id
                 HAVING {having}
             ),
             scores AS ({scores})
             SELECT s.conversation_id, COALESCE(s.capability_id, ''), s.traces, s.spans,
                    s.started, s.ended, score, s.tokens, s.cost, s.cache_read, s.model,
                    count(*) OVER ()
             FROM sessions s LEFT JOIN scores USING (conversation_id)
             ORDER BY {order} {direction} NULLS LAST, s.conversation_id
             LIMIT ? OFFSET ?",
            having = having.join(" AND "),
        ))?;
        let mut total = 0;
        let rows = stmt
            .query_map(params_from_iter(args.iter()), |row| {
                total = row.get(11)?;
                Ok(SessionRow {
                    conversation_id: row.get(0)?,
                    capability_id: row.get(1)?,
                    trace_count: row.get(2)?,
                    span_count: row.get(3)?,
                    start_time_ns: row.get(4)?,
                    end_time_ns: row.get(5)?,
                    score: row.get(6)?,
                    usage: UsageTotals {
                        total_tokens: row.get(7)?,
                        total_cost: row.get(8)?,
                        cache_read_tokens: row.get(9)?,
                        model: row.get(10)?,
                    },
                })
            })?
            .collect::<duckdb::Result<Vec<_>>>()?;
        Ok((rows, total))
    }

    pub fn capability_traces(&self) -> Result<Vec<CapabilityTraces>> {
        let conn = self.reader()?;
        let columns = self.columns();
        let capability = columns.capability;
        let mut stmt = conn.prepare(&format!(
            "SELECT capability_id, count(DISTINCT trace_id)
             FROM (SELECT {capability} AS capability_id, trace_id FROM spans)
             WHERE capability_id IS NOT NULL
             GROUP BY capability_id"
        ))?;
        let mut found: BTreeMap<String, CapabilityTraces> = stmt
            .query_map([], |row| {
                let capability_id: String = row.get(0)?;
                Ok((
                    capability_id.clone(),
                    CapabilityTraces {
                        capability_id,
                        trace_count: row.get(1)?,
                        ..CapabilityTraces::default()
                    },
                ))
            })?
            .collect::<duckdb::Result<_>>()?;

        let keys = TYPE_KEYS.map(|key| columns.label(key)).join(", ");
        let mut stmt = conn.prepare(&format!(
            "SELECT DISTINCT {capability} AS capability_id, name, {keys}
             FROM spans
             WHERE {capability} IS NOT NULL"
        ))?;
        let mut rows = stmt.query([])?;
        while let Some(row) = rows.next()? {
            let (capability_id, name): (String, String) = (row.get(0)?, row.get(1)?);
            if let Some(capability) = found.get_mut(&capability_id) {
                let span_type = classify_span_type(&name, &type_attributes(row, 2)?);
                capability.span_types.insert(span_type);
            }
        }
        Ok(found.into_values().collect())
    }

    pub fn capability_usage(&self, capability_id: &str, since_ns: i64) -> Result<CapabilityUsage> {
        let conn = self.reader()?;
        let columns = self.columns();
        let capability = columns.capability;
        let mut usage = conn.query_row(
            &format!(
                "SELECT count(*), count(*) FILTER (WHERE status_code = 2), avg(duration_ns) / 1e6,
                        quantile_cont(duration_ns, 0.95) / 1e6
                 FROM spans
                 WHERE {ROOT} AND start_time_ns >= ? AND {capability} = ?"
            ),
            params![since_ns, capability_id],
            |row| {
                Ok(CapabilityUsage {
                    runs: row.get(0)?,
                    error_runs: row.get(1)?,
                    avg_duration_ms: row.get(2)?,
                    p95_duration_ms: row.get(3)?,
                    ..CapabilityUsage::default()
                })
            },
        )?;

        let keys = TYPE_KEYS.map(|key| columns.label(key)).join(", ");
        // Grouped by what decides the type, so it is classified once for each kind of span.
        let mut stmt = conn.prepare(&format!(
            "SELECT name, model, {keys}, count(*), count(*) FILTER (WHERE status_code = 2),
                    CAST(COALESCE(sum(TRY_CAST({input} AS BIGINT)), 0) AS BIGINT),
                    CAST(COALESCE(sum(TRY_CAST({output} AS BIGINT)), 0) AS BIGINT)
             FROM spans
             WHERE start_time_ns >= ? AND {capability} = ?
             GROUP BY ALL",
            input = columns.label("gen_ai.usage.input_tokens"),
            output = columns.label("gen_ai.usage.output_tokens"),
        ))?;
        let mut rows = stmt.query(params![since_ns, capability_id])?;
        let mut models: BTreeMap<String, (i64, i64)> = BTreeMap::new();
        let mut tools: BTreeMap<String, (i64, i64)> = BTreeMap::new();
        while let Some(row) = rows.next()? {
            let name: String = row.get(0)?;
            let model: Option<String> = row.get(1)?;
            let attributes = type_attributes(row, 2)?;
            let (calls, errors): (i64, i64) = (row.get(8)?, row.get(9)?);
            usage.input_tokens += row.get::<_, i64>(10)?;
            usage.output_tokens += row.get::<_, i64>(11)?;
            let span_type = classify_span_type(&name, &attributes);
            let count = |names: &mut BTreeMap<String, (i64, i64)>, name: String| {
                let entry = names.entry(name).or_default();
                entry.0 += calls;
                entry.1 += errors;
            };
            match span_type.as_str() {
                "llm_call" => usage.llm_calls += calls,
                "tool_call" | "retrieval" => {
                    usage.tool_calls += calls;
                    let tool = attributes
                        .get("gen_ai.tool.name")
                        .and_then(Value::as_str)
                        .unwrap_or(&name);
                    count(&mut tools, tool.to_string());
                }
                _ => {}
            }
            if let Some(model) = model.filter(|model| !model.trim().is_empty()) {
                count(&mut models, model.trim().to_string());
            }
        }
        usage.models = most_used(models);
        usage.tools = most_used(tools);
        Ok(usage)
    }

    /// Root spans of a capability received in a window, in span ID order.
    pub fn root_outcomes(
        &self,
        capability_id: &str,
        received_at_ms: std::ops::Range<i64>,
        after_span_id: &str,
        limit: i64,
    ) -> Result<Vec<RootOutcomeRow>> {
        let (evaluation, join) = if self.table_exists("span_evals")? {
            (
                "COALESCE(e.has_score, FALSE), e.score",
                "LEFT JOIN span_evals e ON e.span_id = s.span_id",
            )
        } else {
            ("FALSE, NULL::DOUBLE", "")
        };
        let conn = self.reader()?;
        let capability = self.columns().capability;
        let mut stmt = conn.prepare(&format!(
            "SELECT s.span_id, s.trace_id, s.status_code, {evaluation}
             FROM (
                 SELECT span_id, trace_id, status_code FROM spans
                 WHERE {ROOT} AND received_at_ms >= ? AND received_at_ms < ? AND span_id > ?
                   AND {capability} = ?
             ) s {join}
             ORDER BY s.span_id
             LIMIT ?"
        ))?;
        let rows = stmt
            .query_map(
                params![
                    received_at_ms.start,
                    received_at_ms.end,
                    after_span_id,
                    capability_id,
                    limit
                ],
                |row| {
                    Ok(RootOutcomeRow {
                        span_id: row.get(0)?,
                        trace_id: row.get(1)?,
                        status_code: row.get(2)?,
                        evaluated: row.get(3)?,
                        score: row.get(4)?,
                    })
                },
            )?
            .collect::<duckdb::Result<Vec<_>>>()?;
        Ok(rows)
    }

    pub fn daily_counts(&self) -> Result<Vec<DayCount>> {
        let conn = self.reader()?;
        let mut stmt = conn.prepare(&format!(
            "SELECT received_at_ms // 86400000 AS day, count(*), count(*) FILTER (WHERE {ROOT}),
                    min(received_at_ms), max(received_at_ms)
             FROM spans
             GROUP BY day
             ORDER BY day"
        ))?;
        let rows = stmt
            .query_map([], |row| {
                Ok(DayCount {
                    day: row.get(0)?,
                    spans: row.get(1)?,
                    traces: row.get(2)?,
                    first_received_at_ms: row.get(3)?,
                    last_received_at_ms: row.get(4)?,
                })
            })?
            .collect::<duckdb::Result<Vec<_>>>()?;
        Ok(rows)
    }
}

fn most_used(names: BTreeMap<String, (i64, i64)>) -> Vec<NamedCount> {
    let mut counts: Vec<NamedCount> = names
        .into_iter()
        .map(|(name, (calls, errors))| NamedCount {
            name,
            calls,
            errors,
        })
        .collect();
    counts.sort_by(|a, b| b.calls.cmp(&a.calls).then_with(|| a.name.cmp(&b.name)));
    counts.truncate(MAX_NAMES);
    counts
}
