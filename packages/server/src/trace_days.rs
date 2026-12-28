//! Each project's trace counts per day, kept in Postgres for reports that span projects.

use std::{sync::Arc, time::Duration};

use anyhow::{Context, Result};
use controlplane::{PgControlPlaneStore, PgTraceDay, normalize_uuid};

use tokio::sync::watch;

use crate::project_pool::{ProjectContext, ProjectStorePool};

const INTERVAL: Duration = Duration::from_secs(60);
const SETTLE: Duration = Duration::from_secs(30);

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

/// Counts the projects whose spans changed, until the server stops. It runs apart from the other
/// workers, so a project whose signals or scores take long does not hold up the counts.
pub async fn keep(
    pg: PgControlPlaneStore,
    pool: Arc<ProjectStorePool>,
    mut stop: watch::Receiver<bool>,
) {
    loop {
        // What changed before a stop is counted after it: nothing remembers it for the next start.
        let stopping = *stop.borrow();
        for project in pool.changed_projects() {
            let counted = match pool.get_or_open_async(&project).await {
                // Its counts wait for its older rows.
                Ok(ctx) if !ctx.trace_store.is_complete() => continue,
                Ok(ctx) => record(&pg, &ctx).await,
                Err(error) => Err(error),
            };
            match counted {
                Ok(()) => pool.note_counted(&project, SETTLE),
                Err(error) => {
                    tracing::warn!(project_id = %project, ?error, "counting trace days failed");
                }
            }
        }
        if stopping {
            return;
        }
        let _ = tokio::time::timeout(INTERVAL, stop.changed()).await;
    }
}
