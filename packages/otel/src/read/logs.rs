//! Logs and metric points, as they were received.

use anyhow::Result;
use duckdb::{Row, params_from_iter};
use uuid::Uuid;

use super::{Which, parsed, timestamp};
use crate::{
    lake::Lake,
    pb::{ListLogsRequest, ListMetricsRequest, LogRecord, MetricPoint},
};

impl Lake {
    pub(crate) fn logs(
        &self,
        project: Uuid,
        request: &ListLogsRequest,
        offset: i64,
        limit: i64,
    ) -> Result<(Vec<LogRecord>, i64)> {
        let mut which = Which::of(project);
        which.number("time_ns >=", request.start_time_ns_gte);
        which.number("time_ns <=", request.start_time_ns_lte);
        which.number("severity_number >=", request.severity_min);
        which.text("trace_id = ?", &request.trace_id);
        which.text("span_id = ?", &request.span_id);
        which.text("contains(lower(body), lower(?))", &request.body_contains);
        which.services(&request.service_names);
        let page = format!(
            "ORDER BY time_ns DESC, received_at_ms DESC, trace_id, span_id, service_name, body,
                 attributes, resource_attrs
             LIMIT {limit} OFFSET {offset}"
        );
        self.received("logs", &which, &page, |row| {
            Ok(LogRecord {
                time_ns: row.get("time_ns")?,
                observed_time_ns: row.get("observed_time_ns")?,
                trace_id: row.get("trace_id")?,
                span_id: row.get("span_id")?,
                severity_number: row.get("severity_number")?,
                severity_text: row.get("severity_text")?,
                body: Some(parsed(&row.get::<_, String>("body")?)).into(),
                service_name: row.get("service_name")?,
                resource_attributes: Some(parsed(&row.get::<_, String>("resource_attrs")?)).into(),
                scope_name: row.get("scope_name")?,
                scope_version: row.get("scope_version")?,
                attributes: Some(parsed(&row.get::<_, String>("attributes")?)).into(),
                received_at: Some(timestamp(row.get("received_at_ms")?)).into(),
                ..Default::default()
            })
        })
    }

    pub(crate) fn metric_points(
        &self,
        project: Uuid,
        request: &ListMetricsRequest,
        offset: i64,
        limit: i64,
    ) -> Result<(Vec<MetricPoint>, i64)> {
        let mut which = Which::of(project);
        which.number("time_ns >=", request.start_time_ns_gte);
        which.number("time_ns <=", request.start_time_ns_lte);
        which.text("trace_id = ?", &request.trace_id);
        which.text("span_id = ?", &request.span_id);
        which.text("contains(lower(metric_name), lower(?))", &request.name_contains);
        which.text("metric_type = ?", &request.metric_type);
        which.services(&request.service_names);
        let page = format!(
            "ORDER BY time_ns DESC, metric_name, service_name, attributes, resource_attrs, trace_id,
                 span_id, received_at_ms
             LIMIT {limit} OFFSET {offset}"
        );
        self.received("metric_points", &which, &page, |row| {
            Ok(MetricPoint {
                metric_name: row.get("metric_name")?,
                description: row.get("description")?,
                unit: row.get("unit")?,
                metric_type: row.get("metric_type")?,
                temporality: row.get("temporality")?,
                is_monotonic: row.get("is_monotonic")?,
                service_name: row.get("service_name")?,
                resource_attributes: Some(parsed(&row.get::<_, String>("resource_attrs")?)).into(),
                scope_name: row.get("scope_name")?,
                scope_version: row.get("scope_version")?,
                attributes: Some(parsed(&row.get::<_, String>("attributes")?)).into(),
                start_time_ns: row.get("start_time_ns")?,
                time_ns: row.get("time_ns")?,
                int_value: row.get("int_value")?,
                double_value: row.get("double_value")?,
                count: row.get("count")?,
                sum: row.get("sum")?,
                min: row.get("min")?,
                max: row.get("max")?,
                buckets: row.get::<_, Option<String>>("buckets")?.map(|text| parsed(&text)).into(),
                received_at: Some(timestamp(row.get("received_at_ms")?)).into(),
                trace_id: row.get("trace_id")?,
                span_id: row.get("span_id")?,
                ..Default::default()
            })
        })
    }

    /// One page of a table, and how many rows there are in all.
    fn received<T>(
        &self,
        table: &str,
        which: &Which,
        page: &str,
        read: fn(&Row<'_>) -> duckdb::Result<T>,
    ) -> Result<(Vec<T>, i64)> {
        let conn = self.reader()?;
        let total = conn.query_row(
            &format!("SELECT count(*) FROM {table} WHERE {}", which.sql),
            params_from_iter(&which.args),
            |row| row.get(0),
        )?;
        let mut stmt = conn.prepare(&format!("SELECT * FROM {table} WHERE {} {page}", which.sql))?;
        let rows = stmt
            .query_map(params_from_iter(&which.args), read)?
            .collect::<duckdb::Result<_>>()?;
        Ok((rows, total))
    }
}
