//! Each project's trace counts per day, kept in Postgres for reports that span projects.

use std::{
    collections::{BTreeMap, BTreeSet},
    sync::{Arc, Mutex},
    time::Duration,
};

use anyhow::Result;
use controlplane::{PgControlPlaneStore, PgTraceDay};
use otel::Lake;
use tokio::sync::watch;
use uuid::Uuid;

use crate::{loader::blocking, old_files::OldFiles};

const INTERVAL: Duration = Duration::from_secs(60);

/// The projects whose days have to be counted again.
#[derive(Clone, Default)]
pub struct TraceDays {
    changed: Arc<Mutex<BTreeSet<Uuid>>>,
}

impl TraceDays {
    pub fn changed(&self, projects: impl IntoIterator<Item = Uuid>) {
        self.changed.lock().unwrap_or_else(|p| p.into_inner()).extend(projects);
    }

    fn take(&self) -> Vec<Uuid> {
        std::mem::take(&mut *self.changed.lock().unwrap_or_else(|p| p.into_inner()))
            .into_iter()
            .collect()
    }

    /// Counts every day of the changed projects, so a repeated or a missed run never drifts. The
    /// first run counts all projects: nothing else remembers what changed before a stop.
    pub async fn keep(
        self,
        pg: PgControlPlaneStore,
        lake: Lake,
        old_files: OldFiles,
        mut stop: watch::Receiver<bool>,
    ) {
        let mut counts_all = true;
        loop {
            let stopping = *stop.borrow();
            let changed = self.take();
            let projects = (!counts_all).then(|| changed.clone());
            match record(&pg, &lake, &old_files, projects).await {
                Ok(()) => counts_all = false,
                Err(error) => {
                    tracing::warn!(?error, "counting trace days failed");
                    self.changed(changed);
                }
            }
            if stopping {
                return;
            }
            let _ = tokio::time::timeout(INTERVAL, stop.changed()).await;
        }
    }
}

/// Counts the days of these projects, or of all with `None`. A project whose older traces are not
/// moved keeps the counts it has.
pub async fn record(
    pg: &PgControlPlaneStore,
    lake: &Lake,
    old_files: &OldFiles,
    projects: Option<Vec<Uuid>>,
) -> Result<()> {
    if projects.as_ref().is_some_and(Vec::is_empty) {
        return Ok(());
    }
    let (lake, wanted) = (lake.clone(), projects.clone());
    let days = blocking(move || lake.trace_days(wanted.as_deref())).await?;
    let mut counted: BTreeMap<Uuid, Vec<PgTraceDay>> =
        projects.into_iter().flatten().map(|project| (project, Vec::new())).collect();
    for (project, day) in days {
        counted.entry(project).or_default().push(PgTraceDay {
            day: day.day,
            spans: day.spans,
            traces: day.traces,
            first_received_at_ms: day.first_received_at_ms,
            last_received_at_ms: day.last_received_at_ms,
        });
    }
    counted.retain(|project, _| !old_files.waits(*project));
    for (project, days) in counted {
        pg.record_trace_days(project, &days).await?;
    }
    Ok(())
}
