//! Each project's trace counts per day, kept in Postgres for reports that span projects.

use std::{sync::Arc, time::Duration};

use anyhow::{Context, Result};
use controlplane::{PgControlPlaneStore, PgTraceDay, normalize_uuid};

use tokio::sync::watch;

use crate::project_pool::{ProjectContext, ProjectStorePool};

const INTERVAL: Duration = Duration::from_secs(60);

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

/// Counts the open projects that received something, until the server stops. It runs apart from
/// the other workers, so a project whose graph or scores take long does not hold up the counts.
pub async fn keep(
    pg: PgControlPlaneStore,
    pool: Arc<ProjectStorePool>,
    mut stop: watch::Receiver<bool>,
) {
    while !*stop.borrow() {
        for ctx in pool.open_projects() {
            if ctx.trace_store.is_invalidated() {
                continue;
            }
            let Some(seq) = ctx.days_need_count() else {
                continue;
            };
            match record(&pg, &ctx).await {
                Ok(()) => ctx.mark_days_counted(seq),
                Err(error) => tracing::warn!(
                    project_id = %ctx.project_id, ?error, "counting trace days failed"
                ),
            }
        }
        let _ = tokio::time::timeout(INTERVAL, stop.changed()).await;
    }
}
