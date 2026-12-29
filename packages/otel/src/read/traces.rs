//! Lists of traces, and of their spans.

use anyhow::Result;
use duckdb::{OptionalExt, Row, params_from_iter, types::Value as SqlValue};
use serde::{Deserialize, Serialize};
use uuid::Uuid;

use super::{During, Which, during, line, of_project, timestamp};
use crate::{
    lake::Lake,
    pb::{ListTracesRequest, OrderField, SpanRow, SpanSummary, Usage},
};

/// What a list shows. `traces` has these columns for the head span and for the totals of the
/// trace, `spans` for each span.
const ROW: &str = "span_id, trace_id, parent_span_id, name, kind, start_ns, end_ns, duration_ns, \
    status_code, status_message, service_name, received_at_ms, span_type, operation, \
    COALESCE(capability_id, '') AS capability_id, capability_name, total_tokens, cost, \
    cache_read_tokens, model";

/// The rows that a request asks for, and their order.
pub(crate) struct TraceList {
    /// `traces`, or `spans` for one row per span.
    table: &'static str,
    which: Which,
    /// The condition on `traces` for the same traces, when the list has all spans of its traces.
    whole: Option<Which>,
    order: &'static str,
    ascending: bool,
}

/// Where a page of trace IDs ended: the last trace, and the value that gave it its place.
#[derive(Serialize, Deserialize)]
struct Last(Option<String>, String);

impl TraceList {
    fn new(
        table: &'static str,
        which: Which,
        whole: Option<Which>,
        request: &ListTracesRequest,
    ) -> Self {
        let order = match request.order_by.as_known() {
            Some(OrderField::ORDER_FIELD_DURATION) => "duration_ns",
            Some(OrderField::ORDER_FIELD_NAME) => "name",
            Some(OrderField::ORDER_FIELD_STATUS_CODE) => "status_code",
            Some(OrderField::ORDER_FIELD_SERVICE_NAME) => "service_name",
            Some(OrderField::ORDER_FIELD_TOTAL_TOKENS) => "total_tokens",
            Some(OrderField::ORDER_FIELD_TOTAL_COST) => "cost",
            Some(OrderField::ORDER_FIELD_MODEL) => "model",
            _ => "start_ns",
        };
        Self { table, which, whole, order, ascending: request.ascending }
    }

    fn direction(&self) -> &'static str {
        if self.ascending { "ASC" } else { "DESC" }
    }

    /// Compares the values of the order with one of them, or `None` when it is no such value.
    fn compare(&self, which: &mut Which, how: &str, value: &str, otherwise: &str) -> Option<()> {
        let value = match self.order {
            "name" | "service_name" | "model" => {
                which.args.push(SqlValue::Text(value.into()));
                "?".into()
            }
            "cost" => double(value.parse().ok()?),
            _ => value.parse::<i64>().ok()?.to_string(),
        };
        which.and(&format!("(value {how} {value} OR {otherwise})"));
        Some(())
    }

    /// The condition for the traces after the page that `token` ended, or `None` when no page did.
    pub(crate) fn after(&self, token: &str) -> Option<Which> {
        let mut after = Which { sql: "TRUE".into(), args: Vec::new() };
        if token.is_empty() {
            return Some(after);
        }
        let Last(value, trace_id) = serde_json::from_str(token).ok()?;
        let beyond = if self.ascending { ">" } else { "<" };
        let same = format!("trace_id {beyond} ?");
        if let Some(value) = value {
            self.compare(&mut after, &format!("{beyond}="), &value, "value IS NULL")?;
            self.compare(&mut after, "IS DISTINCT FROM", &value, &same)?;
        } else {
            // Rows without a value come last, in both directions.
            after.and(&format!("value IS NULL AND {same}"));
        }
        after.args.push(SqlValue::Text(trace_id));
        Some(after)
    }
}

fn as_text(value: SqlValue) -> Option<String> {
    match value {
        SqlValue::Int(value) => Some(value.to_string()),
        SqlValue::BigInt(value) => Some(value.to_string()),
        SqlValue::Double(value) => Some(value.to_string()),
        SqlValue::Text(value) => Some(value),
        _ => None,
    }
}

impl Which {
    /// What a request asks about all spans of a trace, as conditions on `traces`.
    fn of_all_spans(&mut self, request: &ListTracesRequest) {
        self.text("contains(models, ?)", &line(&request.model));
        self.holds("model IS NOT NULL", request.has_model);
        self.holds("failed", request.has_failure);
        self.number("last_received_ms >=", request.last_received_ms_gte);
        self.number("last_received_ms <", request.last_received_ms_lt);
    }

    fn without_traces(&mut self, trace_ids: &[String]) {
        self.list("trace_key NOT IN (SELECT md5_number_lower(unnest(?)))", trace_ids);
    }
}

fn double(value: f64) -> String {
    format!("'{value}'::DOUBLE")
}

fn read_row(row: &Row<'_>) -> duckdb::Result<SpanRow> {
    let span = SpanSummary {
        span_id: row.get("span_id")?,
        trace_id: row.get("trace_id")?,
        parent_span_id: row.get("parent_span_id")?,
        name: row.get("name")?,
        kind: row.get("kind")?,
        start_time_ns: row.get("start_ns")?,
        end_time_ns: row.get("end_ns")?,
        duration_ns: row.get("duration_ns")?,
        status_code: row.get("status_code")?,
        status_message: row.get("status_message")?,
        service_name: row.get("service_name")?,
        received_at: Some(timestamp(row.get("received_at_ms")?)).into(),
        span_type: row.get("span_type")?,
        operation: row.get("operation")?,
        capability_id: row.get("capability_id")?,
        capability_name: row.get("capability_name")?,
        ..Default::default()
    };
    let usage = Usage {
        total_tokens: row.get("total_tokens")?,
        total_cost: row.get("cost")?,
        cache_read_tokens: row.get("cache_read_tokens")?,
        model: row.get("model")?,
        ..Default::default()
    };
    Ok(SpanRow { span: Some(span).into(), usage: Some(usage).into(), ..Default::default() })
}

impl Lake {
    /// `signalled` are the traces with the signal that the request names, if it names one.
    pub(crate) fn trace_list(
        &self,
        project: Uuid,
        request: &ListTracesRequest,
        signalled: Option<&[String]>,
    ) -> Result<TraceList> {
        // These columns are the span's own, or those of the trace's head span and its totals.
        let mut which = Which::of(project);
        which.number("start_ns >=", request.start_time_ns_gte);
        which.number("start_ns <=", request.start_time_ns_lte);
        which.number("received_at_ms >=", request.received_at_ms_gte);
        which.number("received_at_ms <=", request.received_at_ms_lte);
        which.number("duration_ns >=", request.duration_ns_gte);
        which.number("duration_ns <=", request.duration_ns_lte);
        which.number("status_code =", request.status_code);
        which.holds("status_code = 2", request.has_error);
        which.number("kind =", request.span_kind);
        which.text("span_type = ?", &request.span_type);
        which.text("span_id = ?", &request.span_id);
        which.text("contains(lower(name), lower(?))", &request.name_contains);
        which.holds("capability_id IS NULL", request.unbound_only);
        which.services(&request.service_names);
        // An unreported total counts as 0.
        which.number("COALESCE(total_tokens, 0) >=", request.total_tokens_gte);
        which.number("COALESCE(total_tokens, 0) <=", request.total_tokens_lte);
        which.number("COALESCE(cost, 0) >=", request.total_cost_gte.map(double));
        which.number("COALESCE(cost, 0) <=", request.total_cost_lte.map(double));

        let mut whole = Which::of(project);
        let one = std::slice::from_ref(&request.trace_id);
        let named = [
            (!request.trace_id.is_empty()).then_some(one),
            (!request.trace_ids.is_empty()).then_some(&*request.trace_ids),
            signalled,
        ];
        let named = named.into_iter().flatten();
        let excluded = &request.exclude_trace_ids;
        if request.all_spans {
            which.text("capability_id = ?", &request.capability_id);
            which.text("conversation_id = ?", &request.conversation_id);
            // Without a condition on the spans themselves, the rows of the traces can count them.
            let has_all_spans = which.sql == of_project(project);
            whole.of_all_spans(request);
            if whole.sql != of_project(project) {
                let mut traces = whole.clone();
                traces.number("last_ns >=", request.start_time_ns_gte);
                traces.number("first_ns <=", request.start_time_ns_lte);
                which.and(&format!("trace_key IN (SELECT trace_key FROM traces WHERE {})", traces.sql));
                which.args.extend(traces.args);
            }
            for trace_ids in named {
                which.traces(trace_ids);
                whole.traces(trace_ids);
                let during = during(&*self.reader()?, project, trace_ids)?;
                which.and(&during.map_or_else(|| "FALSE".into(), During::condition));
            }
            if !excluded.is_empty() {
                which.without_traces(excluded);
                whole.without_traces(excluded);
            }
            return Ok(TraceList::new("spans", which, has_all_spans.then_some(whole), request));
        }
        which.of_all_spans(request);
        which.text("contains(capabilities, ?)", &line(&request.capability_id));
        which.text("list_contains(conversations, ?)", &request.conversation_id);
        for trace_ids in named {
            which.traces(trace_ids);
        }
        if !excluded.is_empty() {
            which.without_traces(excluded);
        }
        Ok(TraceList::new("traces", which, None, request))
    }

    /// One page of the list. Its keys come first, from few columns: with whole rows, a query that
    /// meets the rows in the opposite order holds hundreds of MB.
    pub(crate) fn trace_page(&self, list: &TraceList, offset: i64, limit: i64) -> Result<Vec<SpanRow>> {
        let (table, which, direction) = (list.table, &list.which, list.direction());
        let order = format!("ORDER BY {} {direction} NULLS LAST, span_id {direction}", list.order);
        let reader = self.reader()?;
        let conn = reader.unchecked_transaction()?;
        let keys: Vec<(i64, String)> = conn
            .prepare(&format!(
                "SELECT start_ns, span_id FROM {table} WHERE {} {order} LIMIT {limit} OFFSET {offset}",
                which.sql
            ))?
            .query_map(params_from_iter(&which.args), |row| Ok((row.get(0)?, row.get(1)?)))?
            .collect::<duckdb::Result<_>>()?;
        if keys.is_empty() {
            return Ok(Vec::new());
        }
        let starts: Vec<String> = keys.iter().map(|(start_ns, _)| start_ns.to_string()).collect();
        let mut page = which.clone();
        page.and(&format!("start_ns IN ({})", starts.join(", ")));
        page.list("span_id IN (SELECT unnest(?))", keys.iter().map(|(_, span_id)| span_id));
        let rows = conn
            .prepare(&format!(
                "SELECT {ROW} FROM {table} WHERE {} {order} LIMIT {}",
                page.sql,
                keys.len()
            ))?
            .query_map(params_from_iter(&page.args), read_row)?
            .collect::<duckdb::Result<_>>()?;
        Ok(rows)
    }

    /// How many rows the list has, and how many traces they belong to.
    pub(crate) fn trace_counts(&self, list: &TraceList) -> Result<(i64, i64)> {
        let (which, counts) = match (&list.whole, list.table) {
            (Some(whole), _) => (whole, "COALESCE(sum(spans), 0)::BIGINT, count(*) FROM traces"),
            (None, "spans") => (&list.which, "count(*), count(DISTINCT trace_key) FROM spans"),
            (None, _) => (&list.which, "count(*), count(*) FROM traces"),
        };
        let counts = self.reader()?.query_row(
            &format!("SELECT {counts} WHERE {}", which.sql),
            params_from_iter(&which.args),
            |row| Ok((row.get(0)?, row.get(1)?)),
        )?;
        Ok(counts)
    }

    /// The next `limit` trace IDs, and the token of the page after them. A trace that has several
    /// rows in the list takes the place of the first one.
    pub(crate) fn trace_ids(
        &self,
        list: &TraceList,
        mut page: Which,
        limit: usize,
    ) -> Result<(Vec<String>, String)> {
        let (which, order, direction) = (&list.which.sql, list.order, list.direction());
        let rows = if list.table == "spans" {
            let first = if list.ascending { "min" } else { "max" };
            format!(
                "SELECT trace_id, {first}({order}) AS value FROM spans WHERE {which}
                 GROUP BY trace_id"
            )
        } else {
            format!("SELECT trace_id, {order} AS value FROM traces WHERE {which}")
        };
        let reader = self.reader()?;
        let conn = reader.unchecked_transaction()?;
        let args = |page: &Which| {
            params_from_iter(list.which.args.iter().chain(&page.args).cloned().collect::<Vec<_>>())
        };
        if list.table == "traces" {
            // The value of the last trace comes first, from one column. To sort the IDs of all
            // traces of a project takes hundreds of MB.
            let last = conn
                .query_row(
                    &format!(
                        "SELECT value FROM ({rows}) WHERE {}
                         ORDER BY value {direction} NULLS LAST LIMIT 1 OFFSET {}",
                        page.sql,
                        limit - 1
                    ),
                    args(&page),
                    |row| row.get(0),
                )
                .optional()?;
            if let Some(last) = last.and_then(as_text) {
                let up_to = if list.ascending { "<=" } else { ">=" };
                list.compare(&mut page, up_to, &last, "FALSE");
            }
        }
        let mut stmt = conn.prepare(&format!(
            "SELECT trace_id, value FROM ({rows}) WHERE {}
             ORDER BY value {direction} NULLS LAST, trace_id {direction} LIMIT {limit}",
            page.sql
        ))?;
        let mut rows = stmt.query(args(&page))?;
        let mut trace_ids: Vec<String> = Vec::new();
        while let Some(row) = rows.next()? {
            trace_ids.push(row.get(0)?);
            if trace_ids.len() == limit {
                let token = serde_json::to_string(&Last(as_text(row.get(1)?), row.get(0)?))?;
                return Ok((trace_ids, token));
            }
        }
        Ok((trace_ids, String::new()))
    }

    pub(crate) fn service_names(&self, project: Uuid) -> Result<Vec<String>> {
        let of_project = of_project(project);
        self.names(&format!(
            "SELECT DISTINCT service_name FROM (
                 SELECT service_name FROM spans WHERE {of_project}
                 UNION ALL SELECT service_name FROM logs WHERE {of_project}
                 UNION ALL SELECT service_name FROM metric_points WHERE {of_project}
             ) WHERE service_name <> '' ORDER BY ALL"
        ))
    }

    pub(crate) fn model_names(&self, project: Uuid) -> Result<Vec<String>> {
        let of_project = of_project(project);
        self.names(&format!(
            "SELECT DISTINCT model FROM spans WHERE {of_project} AND model IS NOT NULL ORDER BY ALL"
        ))
    }

    fn names(&self, sql: &str) -> Result<Vec<String>> {
        let conn = self.reader()?;
        let mut stmt = conn.prepare(sql)?;
        let names = stmt.query_map([], |row| row.get(0))?.collect::<duckdb::Result<_>>()?;
        Ok(names)
    }
}
