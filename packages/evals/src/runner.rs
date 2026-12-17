//! End-to-end eval runner combining span scoring (`processor`) and trajectory
//! scoring (`trajectory`) over DuckDB (`EvalStore`) and a `TraceReader`.

use std::{
    collections::{BTreeSet, HashMap, HashSet},
    ops::ControlFlow,
    sync::Arc,
};

use anyhow::Result;
use futures::future::join_all;
use serde_json::{Value, json};
use tokio::sync::Semaphore;
use trace_types::{ScoreCandidate, SpanEventRecord, SpanRecord, SpanRef};

use crate::{
    checks, evidence,
    jev::{BoxFuture, DecisionBackend},
    model::{
        EvalMatrixRow, MAX_ATTEMPTS, MAX_CONCURRENT_SPANS, SpanEvalState, TRACE_SPAN_CAP,
        TrajectoryEvalState,
    },
    processor::{SpanEvalOptions, evaluate_span},
    store::{Checked, EvalStore, now_ms},
    trajectory::{TrajectoryEvalOptions, evaluate_trajectory, is_ready, roots_of},
};

pub const DEFAULT_WINDOW_DAYS: i64 = 7;
pub const DEFAULT_SCAN_SPAN_LIMIT: usize = 5_000;
pub const DEFAULT_MAX_SPANS_PER_TICK: usize = 64;
const MS_PER_DAY: i64 = 24 * 60 * 60 * 1_000;
const TRAJECTORY_SWEEP_LIMIT: usize = 500;
const WAVE_BYTES: i64 = 16 * 1024 * 1024;

/// Read/write bridge to the project's OTel span store.
pub trait TraceReader: Send + Sync {
    /// Those of the newest `scan_limit` spans that lack a final score, or changed since theirs.
    /// The latest arrival comes first.
    fn score_candidates(
        &self,
        since_received_ms: i64,
        scan_limit: usize,
    ) -> Result<Vec<ScoreCandidate>>;
    /// Hands over the spans in the order of `refs`, one at a time.
    fn visit_spans(
        &self,
        refs: &[SpanRef],
        visit: &mut dyn FnMut(SpanRecord) -> ControlFlow<()>,
    ) -> Result<()>;
    /// The first `limit` spans of a trace, ordered by start time.
    fn trace_spans(&self, trace_id: &str, limit: usize) -> Result<Vec<SpanRecord>>;
    /// Those of `trace_ids` with one root whose first `span_cap` spans all have a final score.
    fn fully_scored_traces(&self, trace_ids: &[String], span_cap: usize) -> Result<Vec<String>>;
    fn write_score_events(&self, events: Vec<SpanEventRecord>) -> Result<()>;
}

/// Project-scoped eval matrix and capability descriptions (backed by Django Postgres in `server`).
#[derive(Debug, Clone, Default)]
pub struct ProjectEvalConfig {
    pub enabled_rows: Vec<EvalMatrixRow>,
    /// `false` when the project has no `eval_matrix` rows at all, in which case the runner
    /// falls back to the default-enabled built-in catalog (`output_is_valid_json`, `tool_selection`).
    pub has_any_rows: bool,
    pub capability_descriptions: HashMap<String, String>,
}

pub trait EvalMatrixProvider: Send + Sync {
    fn load_project_config<'a>(
        &'a self,
        project_id: &'a str,
    ) -> BoxFuture<'a, Result<ProjectEvalConfig>>;
}

/// In-memory `EvalMatrixProvider` for tests and standalone usage.
#[derive(Debug, Clone, Default)]
pub struct StaticMatrixProvider {
    pub config: ProjectEvalConfig,
}

impl StaticMatrixProvider {
    pub fn with_rows(rows: Vec<EvalMatrixRow>) -> Self {
        Self {
            config: ProjectEvalConfig {
                has_any_rows: !rows.is_empty(),
                enabled_rows: rows,
                capability_descriptions: HashMap::new(),
            },
        }
    }
}

impl EvalMatrixProvider for StaticMatrixProvider {
    fn load_project_config<'a>(
        &'a self,
        _project_id: &'a str,
    ) -> BoxFuture<'a, Result<ProjectEvalConfig>> {
        let cfg = self.config.clone();
        Box::pin(async move { Ok(cfg) })
    }
}

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct EvalTickReport {
    pub spans_evaluated: usize,
    pub spans_finalized: usize,
    pub trajectories_finalized: usize,
}

#[derive(Debug, Clone)]
pub struct TraceEvalReport {
    pub trace_id: String,
    pub span_evals: HashMap<String, SpanEvalState>,
    pub trajectory: Option<TrajectoryEvalState>,
}

pub struct EvalRunner {
    project_id: String,
    traces: Arc<dyn TraceReader>,
    eval_store: EvalStore,
    matrix_provider: Arc<dyn EvalMatrixProvider>,
    backend: Arc<dyn DecisionBackend>,
    window_ms: i64,
    scan_span_limit: usize,
    max_spans_per_tick: usize,
}

impl EvalRunner {
    pub fn new(
        project_id: impl Into<String>,
        traces: Arc<dyn TraceReader>,
        eval_store: EvalStore,
        matrix_provider: Arc<dyn EvalMatrixProvider>,
        backend: Arc<dyn DecisionBackend>,
    ) -> Self {
        Self {
            project_id: project_id.into(),
            traces,
            eval_store,
            matrix_provider,
            backend,
            window_ms: DEFAULT_WINDOW_DAYS * MS_PER_DAY,
            scan_span_limit: DEFAULT_SCAN_SPAN_LIMIT,
            max_spans_per_tick: DEFAULT_MAX_SPANS_PER_TICK,
        }
    }

    pub fn with_window_days(mut self, days: i64) -> Self {
        self.window_ms = days.max(1) * MS_PER_DAY;
        self
    }

    pub fn with_scan_span_limit(mut self, limit: usize) -> Self {
        self.scan_span_limit = limit.max(1);
        self
    }

    pub fn with_max_spans_per_tick(mut self, limit: usize) -> Self {
        self.max_spans_per_tick = limit.max(1);
        self
    }

    pub fn store(&self) -> &EvalStore {
        &self.eval_store
    }

    async fn effective_config(&self) -> Result<ProjectEvalConfig> {
        let mut cfg = self
            .matrix_provider
            .load_project_config(&self.project_id)
            .await?;
        if !cfg.has_any_rows && cfg.enabled_rows.is_empty() {
            cfg.enabled_rows = checks::default_catalog_rows(&self.project_id);
        }
        Ok(cfg)
    }

    /// Runs one bounded pass: scores up to `max_spans_per_tick` unscored spans, then scores
    /// trajectories for newly finalized traces plus any pending traces from the last 24h.
    pub async fn run_once(&self) -> Result<EvalTickReport> {
        let cfg = self.effective_config().await?;
        let since_ms = now_ms().saturating_sub(self.window_ms);
        let traces_reader = Arc::clone(&self.traces);
        let scan_limit = self.scan_span_limit;
        let candidates = tokio::task::spawn_blocking(move || {
            traces_reader.score_candidates(since_ms, scan_limit)
        })
        .await??;

        let mut report = EvalTickReport::default();
        let mut candidate_trace_ids: BTreeSet<String> = BTreeSet::new();
        let mut left = self.max_spans_per_tick;
        for wave in waves(&candidates) {
            if left == 0 {
                break;
            }
            let (unscored, seen) = self.load_unscored(wave, left).await?;
            left -= unscored.len();
            if !unscored.is_empty() {
                let (evaluated, finalized, touched_traces) = self
                    .score_span_batch(unscored, &cfg.enabled_rows, &cfg.capability_descriptions)
                    .await?;
                report.spans_evaluated += evaluated;
                report.spans_finalized += finalized;
                candidate_trace_ids.extend(touched_traces);
            }
            let eval_store = self.eval_store.clone();
            tokio::task::spawn_blocking(move || eval_store.note_checked(&seen)).await??;
        }

        // Sweep trajectories for traces whose spans finished in the last 24h.
        let traj_since = now_ms().saturating_sub(MS_PER_DAY);
        let eval_store = self.eval_store.clone();
        let sweep_traces = tokio::task::spawn_blocking(move || {
            eval_store.pending_trajectory_trace_ids(traj_since, TRAJECTORY_SWEEP_LIMIT)
        })
        .await??;
        candidate_trace_ids.extend(sweep_traces);

        let traces_reader = Arc::clone(&self.traces);
        let candidate_trace_ids: Vec<String> = candidate_trace_ids.into_iter().collect();
        let ready = tokio::task::spawn_blocking(move || {
            traces_reader.fully_scored_traces(&candidate_trace_ids, TRACE_SPAN_CAP)
        })
        .await??;
        for trace_id in ready {
            match self.score_trace_trajectory(&trace_id).await {
                Ok(true) => report.trajectories_finalized += 1,
                Ok(false) => {}
                Err(err) => {
                    tracing::warn!(
                        project_id = %self.project_id,
                        trace_id = %trace_id,
                        error = %err,
                        "scoring trajectory failed"
                    );
                }
            }
        }

        Ok(report)
    }

    /// Up to `limit` spans of the wave that need a score, and each span read with its change.
    async fn load_unscored(
        &self,
        wave: &[ScoreCandidate],
        limit: usize,
    ) -> Result<(Vec<SpanRecord>, Vec<Checked>)> {
        let wave = wave.to_vec();
        let traces_reader = Arc::clone(&self.traces);
        let eval_store = self.eval_store.clone();
        tokio::task::spawn_blocking(move || {
            let scored: Vec<String> = wave
                .iter()
                .filter(|candidate| candidate.scored)
                .map(|candidate| candidate.span.span_id.clone())
                .collect();
            let existing = eval_store.get_span_evals_for_ids(&scored)?;
            let changes: HashMap<&str, i64> = wave
                .iter()
                .map(|candidate| (candidate.span.span_id.as_str(), candidate.change_seq))
                .collect();
            let refs: Vec<SpanRef> = wave.iter().map(|c| c.span.clone()).collect();
            let (mut unscored, mut seen) = (Vec::new(), Vec::new());
            traces_reader.visit_spans(&refs, &mut |span| {
                let fingerprint = evidence::fingerprint(&span);
                let is_final = existing.get(&span.span_id).is_some_and(|scored| {
                    scored.has_score
                        && (scored.fingerprint.is_empty()
                            || scored.fingerprint == fingerprint)
                });
                if let Some(change) = changes.get(span.span_id.as_str()) {
                    seen.push(Checked {
                        span_id: span.span_id.clone(),
                        fingerprint,
                        change: *change,
                    });
                }
                if !is_final {
                    unscored.push(span);
                }
                if unscored.len() == limit {
                    ControlFlow::Break(())
                } else {
                    ControlFlow::Continue(())
                }
            })?;
            Ok((unscored, seen))
        })
        .await?
    }

    /// Evaluates every unscored span in `trace_id` and scores its trajectory if ready.
    pub async fn evaluate_trace(&self, trace_id: &str) -> Result<TraceEvalReport> {
        let cfg = self.effective_config().await?;
        let traces_reader = Arc::clone(&self.traces);
        let tid = trace_id.to_string();
        let spans = tokio::task::spawn_blocking(move || {
            traces_reader.trace_spans(&tid, TRACE_SPAN_CAP)
        })
        .await??;

        if !spans.is_empty() {
            let _ = self
                .score_span_batch(spans, &cfg.enabled_rows, &cfg.capability_descriptions)
                .await?;
            let _ = self.score_trace_trajectory(trace_id).await?;
        }

        let eval_store = self.eval_store.clone();
        let tid = trace_id.to_string();
        let (span_evals, trajectory) = tokio::task::spawn_blocking(move || {
            let s = eval_store.get_span_evals_for_trace(&tid)?;
            let t = eval_store.get_trajectory_eval(&tid)?;
            Ok::<_, anyhow::Error>((s, t))
        })
        .await??;

        Ok(TraceEvalReport {
            trace_id: trace_id.to_string(),
            span_evals,
            trajectory,
        })
    }

    async fn score_span_batch(
        &self,
        spans: Vec<SpanRecord>,
        matrix: &[EvalMatrixRow],
        capability_descriptions: &HashMap<String, String>,
    ) -> Result<(usize, usize, Vec<String>)> {
        let trace_ids: BTreeSet<String> = spans.iter().map(|s| s.trace_id.clone()).collect();
        let traces_reader = Arc::clone(&self.traces);
        let trace_id_list: Vec<String> = trace_ids.into_iter().collect();
        let trace_maps: HashMap<String, HashMap<String, SpanRecord>> =
            tokio::task::spawn_blocking(move || {
                let mut map = HashMap::new();
                for tid in trace_id_list {
                    let by_id: HashMap<String, SpanRecord> = traces_reader
                        .trace_spans(&tid, TRACE_SPAN_CAP)?
                        .into_iter()
                        .map(|s| (s.span_id.clone(), s))
                        .collect();
                    map.insert(tid, by_id);
                }
                Ok::<_, anyhow::Error>(map)
            })
            .await??;
        let trace_maps = Arc::new(trace_maps);
        let matrix = Arc::new(matrix.to_vec());
        let cap_descs = Arc::new(capability_descriptions.clone());
        let slots = Arc::new(Semaphore::new(MAX_CONCURRENT_SPANS));

        let tasks = spans.into_iter().map(|span| {
            let slots = Arc::clone(&slots);
            let eval_store = self.eval_store.clone();
            let traces_reader = Arc::clone(&self.traces);
            let backend = Arc::clone(&self.backend);
            let trace_maps = Arc::clone(&trace_maps);
            let matrix = Arc::clone(&matrix);
            let cap_descs = Arc::clone(&cap_descs);
            let project_id = self.project_id.clone();

            async move {
                let Ok(_permit) = slots.acquire().await else {
                    return (false, None);
                };

                let fp = evidence::fingerprint(&span);
                let sid = span.span_id.clone();
                let tid = span.trace_id.clone();
                let store_for_claim = eval_store.clone();
                let claimed = match tokio::task::spawn_blocking(move || {
                    store_for_claim.claim_span(&sid, &tid, &fp)
                })
                .await
                {
                    Ok(Ok(Some(state))) => state,
                    Ok(Ok(None)) => return (false, None),
                    Ok(Err(err)) => {
                        tracing::warn!(span_id = %span.span_id, error = %err, "claim_span failed");
                        return (false, None);
                    }
                    Err(err) => {
                        tracing::warn!(span_id = %span.span_id, error = %err, "claim_span panicked");
                        return (false, None);
                    }
                };

                let mut attempts = claimed.attempts;
                let spent = attempts >= MAX_ATTEMPTS;
                if !spent {
                    attempts += 1;
                    let store_for_attempt = eval_store.clone();
                    let sid = span.span_id.clone();
                    let ok = tokio::task::spawn_blocking(move || {
                        store_for_attempt.record_span_attempt(&sid, attempts)
                    })
                    .await
                    .ok()
                    .and_then(Result::ok)
                    .unwrap_or(false);
                    if !ok {
                        return (false, None);
                    }
                }
                let mut prev = claimed;
                prev.attempts = attempts;

                let fallback_intent = evidence::capability_id(&span)
                    .and_then(|cid| cap_descs.get(&cid))
                    .cloned()
                    .unwrap_or_default();
                let fallback_trace = HashMap::from([(span.span_id.clone(), span.clone())]);
                let trace_map = trace_maps.get(&span.trace_id).unwrap_or(&fallback_trace);

                let eval_result = evaluate_span(
                    backend.as_ref(),
                    &span,
                    &matrix,
                    trace_map,
                    Some(prev),
                    SpanEvalOptions {
                        project_id: &project_id,
                        fallback_intent: &fallback_intent,
                        judge: !spent,
                        last_attempt: attempts >= MAX_ATTEMPTS,
                    },
                )
                .await;

                let final_state = match eval_result {
                    Ok(state) => state,
                    Err((partial_state, err)) => {
                        tracing::warn!(
                            span_id = %span.span_id,
                            error = %err,
                            "span scoring hit transient failure; partial metrics saved for retry"
                        );
                        partial_state
                    }
                };

                let store_for_persist = eval_store.clone();
                let state_to_save = final_state.clone();
                let stored_final = match tokio::task::spawn_blocking(move || {
                    store_for_persist.persist_span_eval(&state_to_save)
                })
                .await
                {
                    Ok(Ok(b)) => b,
                    Ok(Err(err)) => {
                        tracing::warn!(span_id = %span.span_id, error = %err, "persist_span_eval failed");
                        false
                    }
                    Err(err) => {
                        tracing::warn!(span_id = %span.span_id, error = %err, "persist_span_eval panicked");
                        false
                    }
                };

                if stored_final {
                    let events = span_score_events(&span, &final_state);
                    if !events.is_empty() {
                        let _ = tokio::task::spawn_blocking(move || {
                            traces_reader.write_score_events(events)
                        })
                        .await;
                    }
                    return (true, Some(span.trace_id));
                }
                (true, None)
            }
        });

        let results = join_all(tasks).await;
        let mut evaluated = 0usize;
        let mut finalized = 0usize;
        let mut touched: BTreeSet<String> = BTreeSet::new();
        for (ran, tid) in results {
            if ran {
                evaluated += 1;
            }
            if let Some(t) = tid {
                finalized += 1;
                touched.insert(t);
            }
        }
        Ok((evaluated, finalized, touched.into_iter().collect()))
    }

    async fn score_trace_trajectory(&self, trace_id: &str) -> Result<bool> {
        let traces_reader = Arc::clone(&self.traces);
        let tid = trace_id.to_string();
        let spans = tokio::task::spawn_blocking(move || {
            traces_reader.trace_spans(&tid, TRACE_SPAN_CAP)
        })
        .await??;
        if spans.is_empty() {
            return Ok(false);
        }

        let eval_store = self.eval_store.clone();
        let tid = trace_id.to_string();
        let (span_evals, existing_traj) = tokio::task::spawn_blocking(move || {
            let s = eval_store.get_span_evals_for_trace(&tid)?;
            let t = eval_store.get_trajectory_eval(&tid)?;
            Ok::<_, anyhow::Error>((s, t))
        })
        .await??;

        if !is_ready(&spans, &span_evals, existing_traj.as_ref()) {
            return Ok(false);
        }

        let root = roots_of(&spans)[0].clone();
        let prev_attempts = existing_traj.as_ref().map(|t| t.attempts).unwrap_or(0);
        let spent = prev_attempts >= MAX_ATTEMPTS;

        let eval_store = self.eval_store.clone();
        let tid = trace_id.to_string();
        let root_sid = root.span_id.clone();
        let span_count = spans.len();
        let Some(attempts) = tokio::task::spawn_blocking(move || {
            eval_store.record_trajectory_attempt(&tid, &root_sid, span_count, MAX_ATTEMPTS)
        })
        .await??
        else {
            return Ok(false);
        };

        let result = evaluate_trajectory(
            self.backend.as_ref(),
            &spans,
            &span_evals,
            TrajectoryEvalOptions {
                project_id: &self.project_id,
                judge: !spent,
                last_attempt: attempts >= MAX_ATTEMPTS,
                attempts,
            },
        )
        .await?;

        let eval_store = self.eval_store.clone();
        let state_to_save = result.clone();
        let stored = tokio::task::spawn_blocking(move || {
            eval_store.persist_trajectory_eval(&state_to_save)
        })
        .await??;

        if stored {
            let events = trajectory_score_events(&root, &result);
            if !events.is_empty() {
                let traces_reader = Arc::clone(&self.traces);
                let _ = tokio::task::spawn_blocking(move || {
                    traces_reader.write_score_events(events)
                })
                .await;
            }
        }
        Ok(stored)
    }
}

/// Candidates that are scored together. Each span is judged with its whole trace at hand, so a wave
/// ends once its traces hold `WAVE_BYTES`.
fn waves(candidates: &[ScoreCandidate]) -> Vec<&[ScoreCandidate]> {
    let mut out = Vec::new();
    let mut start = 0;
    let mut held = 0;
    let mut traces: HashSet<&str> = HashSet::new();
    for (index, candidate) in candidates.iter().enumerate() {
        let trace_bytes = if traces.contains(candidate.trace_id.as_str()) {
            0
        } else {
            candidate.trace_bytes
        };
        let size = candidate.span.bytes + trace_bytes;
        if index > start && held + size > WAVE_BYTES {
            out.push(&candidates[start..index]);
            start = index;
            held = candidate.span.bytes + candidate.trace_bytes;
            traces.clear();
        } else {
            held += size;
        }
        traces.insert(&candidate.trace_id);
    }
    if start < candidates.len() {
        out.push(&candidates[start..]);
    }
    out
}

fn span_score_events(span: &SpanRecord, state: &SpanEvalState) -> Vec<SpanEventRecord> {
    let ts_ms = now_ms();
    let time_ns = ts_ms * 1_000_000;
    let mut events = Vec::new();

    for (name, metric) in &state.metrics {
        let Some(score) = metric.score else {
            continue;
        };
        let mut attrs = serde_json::Map::new();
        attrs.insert("score.name".into(), Value::String(name.clone()));
        attrs.insert("score.value".into(), json!(score));
        attrs.insert("score.type".into(), Value::String(metric.row_type.clone()));
        attrs.insert("score.scope".into(), Value::String("span".into()));
        if !metric.verdict.is_empty() {
            attrs.insert("score.verdict".into(), Value::String(metric.verdict.clone()));
        }
        if !metric.reason.is_empty() {
            attrs.insert("score.reason".into(), Value::String(metric.reason.clone()));
        }
        events.push(SpanEventRecord {
            trace_id: span.trace_id.clone(),
            span_id: span.span_id.clone(),
            span_name: span.name.clone(),
            service_name: span.service_name.clone(),
            name: "overmind.score".to_string(),
            time_ns,
            attributes: Value::Object(attrs),
            received_at_ms: ts_ms,
        });
    }
    events
}

fn trajectory_score_events(
    root: &SpanRecord,
    state: &TrajectoryEvalState,
) -> Vec<SpanEventRecord> {
    let ts_ms = now_ms();
    let time_ns = ts_ms * 1_000_000;
    let mut events = Vec::new();

    for (name, metric) in &state.metrics {
        let Some(score) = metric.score else {
            continue;
        };
        let mut attrs = serde_json::Map::new();
        attrs.insert(
            "score.name".into(),
            Value::String(format!("trajectory.{name}")),
        );
        attrs.insert("score.value".into(), json!(score));
        attrs.insert("score.scope".into(), Value::String("trajectory".into()));
        if let Some(passed) = state.passed {
            attrs.insert("score.passed".into(), json!(passed));
        }
        if !metric.verdict.is_empty() {
            attrs.insert("score.verdict".into(), Value::String(metric.verdict.clone()));
        }
        if !metric.reason.is_empty() {
            attrs.insert("score.reason".into(), Value::String(metric.reason.clone()));
        }
        events.push(SpanEventRecord {
            trace_id: root.trace_id.clone(),
            span_id: root.span_id.clone(),
            span_name: root.name.clone(),
            service_name: root.service_name.clone(),
            name: "overmind.score".to_string(),
            time_ns,
            attributes: Value::Object(attrs),
            received_at_ms: ts_ms,
        });
    }
    events
}

#[cfg(test)]
mod tests {
    use std::collections::BTreeMap;
    use std::sync::Mutex;

    use trace_types::SpanUsage;

    use super::*;
    use crate::jev::{ChoiceAnswer, ChoiceQuestion, DecisionError};

    struct MemoryTraces {
        spans: Mutex<Vec<SpanRecord>>,
        events: Mutex<Vec<SpanEventRecord>>,
    }

    impl MemoryTraces {
        fn new(spans: Vec<SpanRecord>) -> Self {
            Self {
                spans: Mutex::new(spans),
                events: Mutex::new(Vec::new()),
            }
        }
    }

    impl TraceReader for MemoryTraces {
        fn score_candidates(
            &self,
            _since_received_ms: i64,
            scan_limit: usize,
        ) -> Result<Vec<ScoreCandidate>> {
            let guard = self.spans.lock().unwrap();
            Ok(guard
                .iter()
                .take(scan_limit)
                .map(|span| ScoreCandidate {
                    span: SpanRef {
                        span_id: span.span_id.clone(),
                        row: 0,
                        bytes: 1,
                    },
                    trace_id: span.trace_id.clone(),
                    change_seq: 1,
                    scored: true,
                    trace_bytes: 1,
                })
                .collect())
        }

        fn visit_spans(
            &self,
            refs: &[SpanRef],
            visit: &mut dyn FnMut(SpanRecord) -> ControlFlow<()>,
        ) -> Result<()> {
            let spans = self.spans.lock().unwrap().clone();
            for wanted in refs {
                let span = spans.iter().find(|s| s.span_id == wanted.span_id).unwrap();
                if visit(span.clone()).is_break() {
                    break;
                }
            }
            Ok(())
        }

        fn trace_spans(&self, trace_id: &str, limit: usize) -> Result<Vec<SpanRecord>> {
            let guard = self.spans.lock().unwrap();
            Ok(guard
                .iter()
                .filter(|s| s.trace_id == trace_id)
                .take(limit)
                .cloned()
                .collect())
        }

        fn fully_scored_traces(
            &self,
            trace_ids: &[String],
            _span_cap: usize,
        ) -> Result<Vec<String>> {
            Ok(trace_ids.to_vec())
        }

        fn write_score_events(&self, events: Vec<SpanEventRecord>) -> Result<()> {
            self.events.lock().unwrap().extend(events);
            Ok(())
        }
    }

    struct FakeJev;

    impl DecisionBackend for FakeJev {
        fn decide<'a>(
            &'a self,
            _project_id: &'a str,
            _workload: &'a str,
            _contract: &'a str,
            _state: &'a Value,
            _question: &'a ChoiceQuestion,
        ) -> BoxFuture<'a, Result<ChoiceAnswer, DecisionError>> {
            Box::pin(async {
                Ok(ChoiceAnswer {
                    kind: "choice".into(),
                    choice: "yes".into(),
                    probabilities: BTreeMap::from([
                        ("yes".into(), 1.0),
                        ("partial".into(), 0.0),
                        ("no".into(), 0.0),
                    ]),
                    confidence: 1.0,
                })
            })
        }

        fn explain<'a>(&'a self, _prompt: &'a str) -> BoxFuture<'a, Result<String, String>> {
            Box::pin(async { Ok("looks good".into()) })
        }
    }

    #[tokio::test]
    async fn end_to_end_runner_scores_spans_and_trajectory_and_is_idempotent() {
        let now = now_ms();
        let root = SpanRecord {
            span_id: "root-1".into(),
            trace_id: "trace-1".into(),
            parent_span_id: None,
            name: "agent".into(),
            kind: 1,
            start_time_ns: 100,
            end_time_ns: 2_000_000_100,
            duration_ns: 2_000_000_000,
            status_code: 1,
            status_message: String::new(),
            service_name: "svc".into(),
            resource_attrs: json!({}),
            scope_name: String::new(),
            scope_version: String::new(),
            attributes: json!({
                "overmind.span.type": "workflow",
                "overmind.input": "book flight to Lisbon",
                "overmind.output": r#"{"status": "confirmed"}"#,
                "overmind.reference_trajectory": ["search_flights"]
            }),
            events: json!([]),
            links: json!([]),
            usage: SpanUsage::default(),
            received_at_ms: now,
        };
        let tool = SpanRecord {
            span_id: "tool-1".into(),
            trace_id: "trace-1".into(),
            parent_span_id: Some("root-1".into()),
            name: "search_flights".into(),
            kind: 1,
            start_time_ns: 200,
            end_time_ns: 500_000_200,
            duration_ns: 500_000_000,
            status_code: 1,
            status_message: String::new(),
            service_name: "svc".into(),
            resource_attrs: json!({}),
            scope_name: String::new(),
            scope_version: String::new(),
            attributes: json!({
                "overmind.span.type": "tool_call",
                "overmind.arg.destination": "LIS",
                "overmind.output": r#"[{"flight": "TP101"}]"#
            }),
            events: json!([]),
            links: json!([]),
            usage: SpanUsage::default(),
            received_at_ms: now,
        };

        let traces = Arc::new(MemoryTraces::new(vec![root, tool]));
        let eval_store = EvalStore::open_in_memory().unwrap();
        let matrix = Arc::new(StaticMatrixProvider::with_rows(vec![
            EvalMatrixRow::deterministic("proj-1", "output_is_valid_json"),
            EvalMatrixRow::deterministic("proj-1", "tool_selection"),
            EvalMatrixRow::llm("proj-1", "helpful", "Confirms booking clearly."),
        ]));
        let runner = EvalRunner::new(
            "proj-1",
            traces.clone(),
            eval_store.clone(),
            matrix,
            Arc::new(FakeJev),
        );

        let r1 = runner.run_once().await.unwrap();
        assert_eq!(r1.spans_evaluated, 2);
        assert_eq!(r1.spans_finalized, 2);
        assert_eq!(r1.trajectories_finalized, 1);

        let root_eval = eval_store.get_span_eval("root-1").unwrap().unwrap();
        assert!(root_eval.has_score);
        assert_eq!(root_eval.score, Some(1.0));
        assert_eq!(root_eval.metrics.len(), 3);

        let traj = eval_store.get_trajectory_eval("trace-1").unwrap().unwrap();
        assert!(traj.has_trajectory);
        assert_eq!(traj.passed, Some(true));
        assert_eq!(traj.metrics.len(), 5);
        assert_eq!(traj.metrics["outcome"].score, Some(1.0));
        assert_eq!(traj.metrics["reference"].verdict, "in order");

        let scores = eval_store.list_eval_scores("trace-1").unwrap();
        assert_eq!(scores.len(), 3); // 2 spans + 1 trajectory

        // Emitted `overmind.score` events for spans + trajectory.
        let events = traces.events.lock().unwrap().clone();
        assert!(events.iter().any(|e| e.attributes["score.name"] == "output_is_valid_json"));
        assert!(events.iter().any(|e| e.attributes["score.name"] == "trajectory.outcome"));

        // Second run is a no-op because fingerprints match and trajectory is recorded.
        let r2 = runner.run_once().await.unwrap();
        assert_eq!(r2, EvalTickReport::default());
    }
}
