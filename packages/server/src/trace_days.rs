//! Each project's trace counts per day, kept in Postgres for reports that span projects.

use std::sync::Arc;

use anyhow::{Context, Result};
use controlplane::{PgControlPlaneStore, PgTraceDay, normalize_uuid};

use crate::project_pool::ProjectContext;

/// Counts every day again, so a repeated or a missed run never drifts.
pub async fn record(pg: &PgControlPlaneStore, ctx: &Arc<ProjectContext>) -> Result<()> {
    let project = normalize_uuid(&ctx.project_id)?;
    let store = ctx.trace_store.clone();
    let days = tokio::task::spawn_blocking(move || store.daily_counts())
        .await
        .context("counting trace days panicked")??;
    let days: Vec<PgTraceDay> = days
        .into_iter()
        .map(|day| PgTraceDay {
            day: day.day,
            spans: day.spans,
            traces: day.traces,
            first_received_at_ms: day.first_received_at_ms,
            last_received_at_ms: day.last_received_at_ms,
        })
        .collect();
    pg.record_trace_days(project, &days).await?;
    Ok(())
}
