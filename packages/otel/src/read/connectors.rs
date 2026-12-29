//! What connectors imported.

use anyhow::Result;
use duckdb::params_from_iter;
use uuid::Uuid;

use super::Which;
use crate::{
    lake::Lake,
    pb::{ConnectorSpanGroup, CountConnectorSpansRequest},
};

impl Lake {
    pub(crate) fn connector_groups(
        &self,
        project: Uuid,
        credential: &str,
    ) -> Result<Vec<ConnectorSpanGroup>> {
        let mut which = Which::of(project);
        which.and("connector_credential = ?");
        let conn = self.reader()?;
        let mut stmt = conn.prepare(&format!(
            "SELECT COALESCE(connector_agent, ''), name, COALESCE(own_capability, ''), count(*)
             FROM spans WHERE {} GROUP BY ALL ORDER BY ALL",
            which.sql
        ))?;
        let groups = stmt
            .query_map([credential], |row| {
                Ok(ConnectorSpanGroup {
                    agent_key: row.get(0)?,
                    span_name: row.get(1)?,
                    capability_id: row.get(2)?,
                    spans: row.get(3)?,
                    ..Default::default()
                })
            })?
            .collect::<duckdb::Result<_>>()?;
        Ok(groups)
    }

    /// How many spans a connector imported, and the traces of its source that they come from.
    pub(crate) fn connector_sources(
        &self,
        project: Uuid,
        request: &CountConnectorSpansRequest,
    ) -> Result<(i64, Vec<String>)> {
        let mut which = Which::of(project);
        which.number("start_ns >=", request.start_time_ns_gte);
        which.number("start_ns <", request.start_time_ns_lt);
        which.and("connector_credential = ?");
        which.args.push(request.credential_id.clone().into());
        let conn = self.reader()?;
        let mut stmt = conn.prepare(&format!(
            "SELECT source_trace_id, count(*) FROM spans WHERE {} GROUP BY ALL ORDER BY ALL",
            which.sql
        ))?;
        let mut rows = stmt.query(params_from_iter(which.args))?;
        let (mut spans, mut traces) = (0, Vec::new());
        while let Some(row) = rows.next()? {
            traces.extend(row.get::<_, Option<String>>(0)?);
            spans += row.get::<_, i64>(1)?;
        }
        Ok((spans, traces))
    }
}
