use std::{
    collections::HashMap,
    ops::ControlFlow,
    sync::Arc,
    time::{Duration, Instant},
};

use anyhow::Result;
use trace_types::{Change, SpanKey, SpanRecord, SpanSource};

use crate::{
    extract::{extract_trace, forget_payload},
    model::AmendReport,
    store::{GraphStore, now_ns},
};

const MS_PER_DAY: i64 = 24 * 60 * 60 * 1_000;
/// Traces read together. Their spans stay in memory without prompts and outputs.
const TRACES_PER_PASS: usize = 64;
/// Finding the traces that changed reads a few columns of every recent span.
const TRACES_PER_LOOKUP: usize = 4_096;

pub struct GraphBuilder {
    source: Arc<dyn SpanSource>,
    store: GraphStore,
    window_ms: i64,
}

impl GraphBuilder {
    pub fn new(source: Arc<dyn SpanSource>, store: GraphStore, window_days: u32) -> Self {
        Self {
            source,
            store,
            window_ms: i64::from(window_days.max(1)) * MS_PER_DAY,
        }
    }

    pub fn store(&self) -> &GraphStore {
        &self.store
    }

    /// Adds every trace that changed since the last run.
    pub fn amend_once(&self) -> Result<AmendReport> {
        self.amend_for(Duration::MAX)
    }

    /// As `amend_once`, but starts no further traces after `budget`. The next run goes on from
    /// there.
    pub fn amend_for(&self, budget: Duration) -> Result<AmendReport> {
        let started = Instant::now();
        let mut report = AmendReport::default();
        if let Some(latest) = self.source.latest_change()? {
            let until = Change::end_of(latest);
            let mut read_to = self.store.progress()?;
            'reading: while read_to < until {
                let since_ms = (now_ns() / 1_000_000).saturating_sub(self.window_ms);
                let changed = self.source.changed(
                    SpanKey::Trace,
                    &read_to,
                    &until,
                    since_ms,
                    TRACES_PER_LOOKUP,
                )?;
                for traces in changed.chunks(TRACES_PER_PASS) {
                    read_to = traces[traces.len() - 1].clone();
                    report.scanned_traces += traces.len();
                    report.amended_traces += self.store_traces(traces, &read_to)?;
                    // Not before the first pass: finding the traces can take the whole budget.
                    if started.elapsed() >= budget {
                        break 'reading;
                    }
                }
                if changed.len() < TRACES_PER_LOOKUP {
                    read_to = until.clone();
                    self.store.store_traces(&[], &read_to)?;
                }
            }
        }
        report.skipped_traces = report.scanned_traces - report.amended_traces;
        (
            report.total_nodes,
            report.total_edges,
            report.total_paths,
            report.revision,
        ) = self.store.refresh()?;
        Ok(report)
    }

    fn store_traces(&self, changes: &[Change], read_to: &Change) -> Result<usize> {
        let ids: Vec<String> = changes.iter().map(|change| change.key.clone()).collect();
        let mut spans: HashMap<String, Vec<SpanRecord>> = HashMap::new();
        self.source
            .for_each_span(SpanKey::Trace, &ids, 0, &mut |mut span| {
                forget_payload(&mut span);
                spans.entry(span.trace_id.clone()).or_default().push(span);
                ControlFlow::Continue(())
            })?;
        let traces: Vec<_> = ids
            .iter()
            .filter(|id| !id.trim().is_empty())
            .filter_map(|id| extract_trace(&spans.remove(id)?))
            .collect();
        self.store.store_traces(&traces, read_to)
    }
}
