//! How many spans arrived on each day.

use anyhow::Result;
use uuid::Uuid;

use crate::lake::Lake;

/// Spans of one project received on one UTC day.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TraceDay {
    /// Days since 1970-01-01.
    pub day: i64,
    pub spans: i64,
    /// Root spans.
    pub traces: i64,
    pub first_received_at_ms: i64,
    pub last_received_at_ms: i64,
}

impl Lake {
    /// The days of these projects, or of all with `None`.
    pub fn trace_days(&self, projects: Option<&[Uuid]>) -> Result<Vec<(Uuid, TraceDay)>> {
        let which = projects.map_or_else(
            || "TRUE".to_string(),
            |ids| {
                let ids: Vec<String> = ids.iter().map(|id| format!("'{id}'::UUID")).collect();
                format!("project IN ({})", ids.join(", "))
            },
        );
        let conn = self.reader()?;
        let mut stmt = conn.prepare(&format!(
            "SELECT project, received_at_ms // 86400000 AS day, count(*),
                 count(*) FILTER (WHERE parent_span_id IS NULL),
                 min(received_at_ms), max(received_at_ms)
             FROM spans WHERE {which}
             GROUP BY project, day ORDER BY project, day"
        ))?;
        let days = stmt
            .query_map([], |row| {
                Ok((
                    row.get(0)?,
                    TraceDay {
                        day: row.get(1)?,
                        spans: row.get(2)?,
                        traces: row.get(3)?,
                        first_received_at_ms: row.get(4)?,
                        last_received_at_ms: row.get(5)?,
                    },
                ))
            })?
            .collect::<duckdb::Result<_>>()?;
        Ok(days)
    }
}
