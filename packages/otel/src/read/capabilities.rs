//! How the capabilities of a project are used.

use anyhow::Result;
use duckdb::{Connection, params_from_iter};
use uuid::Uuid;

use super::{Which, of_project};
use crate::{
    lake::Lake,
    pb::{CapabilityActivity, GetCapabilityUsageRequest, GetCapabilityUsageResponse, NamedCount},
};

const MAX_NAMES: usize = 50;
const TOOL_CALL: &str = "span_type IN ('tool_call', 'retrieval')";

/// The names that the most spans have.
fn most_used(conn: &Connection, name: &str, which: &Which) -> Result<Vec<NamedCount>> {
    let mut stmt = conn.prepare(&format!(
        "SELECT {name} AS used, count(*) AS calls, count(*) FILTER (WHERE status_code = 2)
         FROM spans WHERE {}
         GROUP BY used ORDER BY calls DESC, used LIMIT {MAX_NAMES}",
        which.sql
    ))?;
    let names = stmt
        .query_map(params_from_iter(&which.args), |row| {
            Ok(NamedCount {
                name: row.get(0)?,
                calls: row.get(1)?,
                errors: row.get(2)?,
                ..Default::default()
            })
        })?
        .collect::<duckdb::Result<_>>()?;
    Ok(names)
}

impl Lake {
    /// The number of traces and the kinds of spans of every capability that a span names.
    pub(crate) fn capability_activity(&self, project: Uuid) -> Result<Vec<CapabilityActivity>> {
        let of_project = of_project(project);
        let conn = self.reader()?;
        let mut stmt = conn.prepare(&format!(
            "SELECT capability_id, traces, span_types
             FROM (
                 -- Few traces differ in their capabilities, so each combination is split once.
                 SELECT capability_id, sum(traces)::BIGINT AS traces
                 FROM (
                     SELECT traces, unnest(string_split(trim(capabilities, chr(10)), chr(10)))
                         AS capability_id
                     FROM (
                         SELECT capabilities, count(*) AS traces FROM traces
                         WHERE {of_project} AND capabilities <> '' GROUP BY capabilities
                     )
                 )
                 GROUP BY capability_id
             )
             JOIN (
                 SELECT capability_id, string_agg(DISTINCT span_type, chr(10)) AS span_types
                 FROM spans WHERE {of_project} AND capability_id IS NOT NULL
                 GROUP BY capability_id
             ) USING (capability_id)
             ORDER BY capability_id"
        ))?;
        let capabilities = stmt
            .query_map([], |row| {
                let span_types: String = row.get(2)?;
                let mut span_types: Vec<String> = span_types.lines().map(Into::into).collect();
                span_types.sort_unstable();
                Ok(CapabilityActivity {
                    capability_id: row.get(0)?,
                    trace_count: row.get(1)?,
                    span_types,
                    ..Default::default()
                })
            })?
            .collect::<duckdb::Result<_>>()?;
        Ok(capabilities)
    }

    pub(crate) fn capability_usage(
        &self,
        project: Uuid,
        request: &GetCapabilityUsageRequest,
    ) -> Result<GetCapabilityUsageResponse> {
        let mut which = Which::of(project);
        which.number("start_ns >=", Some(request.start_time_ns_gte));
        which.and("capability_id = ?");
        which.args.push(request.capability_id.clone().into());
        let reader = self.reader()?;
        let conn = reader.unchecked_transaction()?;
        let mut usage = conn.query_row(
            &format!(
                "SELECT count(*) FILTER (WHERE is_root),
                     count(*) FILTER (WHERE is_root AND status_code = 2),
                     avg(duration_ns) FILTER (WHERE is_root) / 1e6,
                     quantile_cont(duration_ns, 0.95) FILTER (WHERE is_root) / 1e6,
                     count(*) FILTER (WHERE span_type = 'llm_call'),
                     count(*) FILTER (WHERE {TOOL_CALL}),
                     COALESCE(sum(input_tokens), 0)::BIGINT,
                     COALESCE(sum(output_tokens), 0)::BIGINT
                 FROM (SELECT *, parent_span_id IS NULL AS is_root FROM spans WHERE {})",
                which.sql
            ),
            params_from_iter(&which.args),
            |row| {
                Ok(GetCapabilityUsageResponse {
                    runs: row.get(0)?,
                    error_runs: row.get(1)?,
                    avg_duration_ms: row.get(2)?,
                    p95_duration_ms: row.get(3)?,
                    llm_calls: row.get(4)?,
                    tool_calls: row.get(5)?,
                    input_tokens: row.get(6)?,
                    output_tokens: row.get(7)?,
                    ..Default::default()
                })
            },
        )?;
        let mut with_model = which.clone();
        with_model.and("model IS NOT NULL");
        usage.models = most_used(&conn, "model", &with_model)?;
        which.and(TOOL_CALL);
        usage.tools = most_used(&conn, "COALESCE(tool, name)", &which)?;
        Ok(usage)
    }
}
