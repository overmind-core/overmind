//! Judges one trace: the spans whose evidence has no final result yet, then the trace as a whole.

use std::{
    collections::{BTreeMap, HashMap},
    time::{Duration, SystemTime, UNIX_EPOCH},
};

use futures::{StreamExt, stream};
use serde::{Deserialize, Serialize};
use serde_json::json;
use sha2::{Digest, Sha256};
use trace_types::{ScoreRecord, SpanRecord};

use crate::{
    evidence,
    jev::{DecisionBackend, DecisionError},
    model::{EvalMatrixRow, MAX_ATTEMPTS, SpanEvalState},
    span::{Metrics, NOT_ASKED, SpanEvalOptions, Trace, evaluate_span},
    trajectory::{evaluate_trajectory, roots_of},
};

/// The root of a trace often comes last. A trace that has none, or more than one, this long after
/// its last span arrived is final without a score of its own.
pub const ROOT_WAIT: Duration = Duration::from_secs(10 * 60);
/// A long trace leaves room at the judge for the others.
const SPANS_AT_ONCE: usize = 8;

/// What the traces of a project are judged by.
#[derive(Debug, Clone, Default)]
pub struct ProjectChecks {
    pub project_id: String,
    pub rows: Vec<EvalMatrixRow>,
    /// By capability ID: what a span was meant to do, when nothing in its trace says it.
    pub capability_descriptions: HashMap<String, String>,
}

#[derive(Debug, Default)]
pub struct Judged {
    /// The new final results.
    pub records: Vec<ScoreRecord>,
    pub next: Next,
}

#[derive(Debug, Default, PartialEq)]
pub enum Next {
    #[default]
    Finished,
    /// The judge has to be asked again. This belongs to the next attempt.
    Ask(Unanswered),
    /// The root may still arrive for this long.
    AwaitRoot(Duration),
}

/// What the judge has not answered, and the answers beside it.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct Unanswered {
    /// By span ID.
    spans: BTreeMap<String, Attempts>,
    trace: Option<Attempts>,
}

impl Unanswered {
    /// The most attempts that one of them had.
    pub fn attempts(&self) -> u32 {
        self.spans.values().chain(&self.trace).map(|attempts| attempts.made).max().unwrap_or(0)
    }
}

#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
struct Attempts {
    /// With other evidence it starts again.
    fingerprint: String,
    made: u32,
    /// The checks that have their result.
    answered: Metrics,
}

impl Attempts {
    /// Those made on this evidence.
    fn on(fingerprint: &str, before: Option<&Self>) -> Self {
        before.filter(|attempts| attempts.fingerprint == fingerprint).cloned().unwrap_or_else(|| {
            Self { fingerprint: fingerprint.to_string(), ..Self::default() }
        })
    }

    /// The first one always counts, and the others once their wait is over.
    fn fail(&mut self, error: &DecisionError, is_early: bool) {
        let counts = error.reason != NOT_ASKED && !(is_early && self.made > 0);
        self.made += u32::from(counts);
    }
}

/// The final result of a span.
struct Final {
    state: SpanEvalState,
    /// Whether any check applies.
    checked: bool,
    reason: String,
    /// Set on a new result.
    record: Option<ScoreRecord>,
}

/// Judges what is new in a trace. `spans` are its first ones, whole and in start order. `earlier`
/// are its score rows, the latest last, and `before` is what the last attempt left. When new spans
/// brought this look forward, it `is_early` for what waits.
pub async fn judge_trace(
    backend: &dyn DecisionBackend,
    checks: &ProjectChecks,
    spans: &[SpanRecord],
    earlier: &[ScoreRecord],
    before: Unanswered,
    is_early: bool,
) -> Judged {
    let Some(first) = spans.first() else {
        return Judged::default();
    };
    let trace = Trace::new(spans);
    let scores: HashMap<&str, &ScoreRecord> =
        earlier.iter().filter_map(|score| Some((score.span_id.as_deref()?, score))).collect();
    let mut results: Vec<_> = stream::iter(0..spans.len())
        .map(|at| {
            let id = spans[at].span_id.as_str();
            let (score, before) = (scores.get(id).copied(), before.spans.get(id));
            let judging = judge_span(backend, checks, &spans[at], &trace, score, before, is_early);
            async move { (at, judging.await) }
        })
        .buffer_unordered(SPANS_AT_ONCE)
        .collect()
        .await;
    results.sort_by_key(|(at, _)| *at);

    let mut finals = HashMap::new();
    let mut records = Vec::new();
    let mut left = Unanswered { spans: BTreeMap::new(), trace: before.trace };
    let mut evidence = Sha256::new();
    let (mut checked, mut root_reason) = (false, String::new());
    for (span, (_, (fingerprint, result))) in spans.iter().zip(results) {
        evidence.update(&span.span_id);
        evidence.update(&fingerprint);
        match result {
            Ok(result) => {
                checked |= result.checked;
                if evidence::is_root(span) {
                    root_reason = result.reason;
                }
                records.extend(result.record);
                finals.insert(span.span_id.clone(), result.state);
            }
            Err(attempts) => {
                left.spans.insert(span.span_id.clone(), attempts);
            }
        }
    }
    if !left.spans.is_empty() {
        return Judged { records, next: Next::Ask(left) };
    }

    let evidence = evidence::hex_lower(&evidence.finalize()[..16]);
    let whole = earlier.iter().rev().find(|score| score.span_id.is_none());
    let same = |whole: &ScoreRecord| {
        // One from before traces had a fingerprint has none.
        whole.span_count == Some(spans.len() as i32)
            && (whole.fingerprint == evidence || whole.fingerprint.is_empty())
    };
    if records.is_empty() && whole.is_some_and(same) {
        return Judged::default();
    }
    let roots = roots_of(spans);
    let mut record = ScoreRecord {
        trace_id: first.trace_id.clone(),
        start_ns: first.start_time_ns,
        capability_id: evidence::capability_id(roots.first().copied().unwrap_or(first)),
        metrics: json!({}),
        fingerprint: evidence,
        span_count: Some(spans.len() as i32),
        created_at_ms: now_ms(),
        ..ScoreRecord::default()
    };
    if roots.len() != 1 {
        let arrived_ms = spans.iter().map(|span| span.received_at_ms).max().unwrap_or_default();
        let waited = Duration::from_millis((now_ms() - arrived_ms).max(0) as u64);
        if let Some(wait) = ROOT_WAIT.checked_sub(waited).filter(|wait| !wait.is_zero()) {
            return Judged { records, next: Next::AwaitRoot(wait) };
        }
        record.reason = match roots.len() {
            0 => "The trace has no root span.".into(),
            count => format!("The trace has {count} root spans."),
        };
    } else if !checked {
        record.reason = "No enabled check applies to this trace.".into();
    } else {
        let mut attempts = Attempts::on(&record.fingerprint, left.trace.as_ref());
        let judging = |judge| evaluate_trajectory(judge, &checks.project_id, spans, &finals);
        let state = match judging(Some(backend)).await {
            Ok(state) => Some(state),
            Err(error) => {
                attempts.fail(&error, is_early);
                if attempts.made < MAX_ATTEMPTS {
                    left.trace = Some(attempts);
                    return Judged { records, next: Next::Ask(left) };
                }
                judging(None).await.ok()
            }
        };
        if let Some(state) = state {
            record.score = state.score;
            record.passed = state.passed;
            record.metrics = json!(state.metrics);
        }
        if record.score.is_none() {
            record.reason = root_reason;
        }
    }
    records.push(record);
    Judged { records, next: Next::Finished }
}

/// The fingerprint of a span with its final result, or with what is left to ask.
async fn judge_span(
    backend: &dyn DecisionBackend,
    checks: &ProjectChecks,
    span: &SpanRecord,
    trace: &Trace<'_>,
    score: Option<&ScoreRecord>,
    before: Option<&Attempts>,
    is_early: bool,
) -> (String, Result<Final, Attempts>) {
    // Checks that ask no judge never wait, and this thread has other work too.
    tokio::task::yield_now().await;
    let fingerprint = evidence::fingerprint(span);
    let fallback_intent = evidence::capability_id(span)
        .and_then(|id| checks.capability_descriptions.get(&id))
        .map_or("", String::as_str);
    // One from before spans had a fingerprint is final.
    let same = |score: &&ScoreRecord| {
        score.fingerprint == fingerprint || score.fingerprint.is_empty()
    };
    if let Some(score) = score.filter(same) {
        let mut state = SpanEvalState { score: score.score, ..SpanEvalState::default() };
        let mut reason = score.reason.clone();
        if evidence::is_root(span) {
            state.intent = evidence::read_intent(span, &trace.by_id, fallback_intent);
            if score.score.is_none() && reason.is_empty() {
                let metrics = serde_json::from_value(score.metrics.clone()).unwrap_or_default();
                reason = why_no_score(&metrics, "");
            }
        }
        let checked = score.metrics.as_object().is_some_and(|metrics| !metrics.is_empty());
        return (fingerprint, Ok(Final { state, checked, reason, record: None }));
    }

    let mut attempts = Attempts::on(&fingerprint, before);
    let options = SpanEvalOptions {
        project_id: &checks.project_id,
        fallback_intent,
        last_attempt: attempts.made + 1 >= MAX_ATTEMPTS && !is_early,
    };
    let answered = std::mem::take(&mut attempts.answered);
    match evaluate_span(backend, span, &checks.rows, trace, answered, options).await {
        Ok(state) => {
            let checked = !state.metrics.is_empty();
            let reason = match state.score {
                Some(_) => String::new(),
                None => why_no_score(&state.metrics, &state.error),
            };
            let record = checked.then(|| ScoreRecord {
                trace_id: span.trace_id.clone(),
                span_id: Some(span.span_id.clone()),
                start_ns: trace.spans[0].start_time_ns,
                is_root: evidence::is_root(span),
                capability_id: evidence::capability_id(span),
                score: state.score,
                passed: None,
                metrics: json!(state.metrics),
                reason: reason.clone(),
                fingerprint: fingerprint.clone(),
                span_count: None,
                created_at_ms: now_ms(),
            });
            (fingerprint, Ok(Final { state, checked, reason, record }))
        }
        Err((answered, error)) => {
            attempts.answered = answered;
            attempts.fail(&error, is_early);
            (fingerprint, Err(attempts))
        }
    }
}

/// Why the checks of a span gave no number. `silent` is the last error of a judge that gave up.
fn why_no_score(metrics: &Metrics, silent: &str) -> String {
    if !silent.is_empty() {
        return format!("The judge did not answer after {MAX_ATTEMPTS} attempts: {silent}.");
    }
    if metrics.is_empty() {
        return "No enabled check applies to the root span.".into();
    }
    match metrics.values().find(|metric| !metric.error.is_empty()) {
        Some(metric) => {
            format!("No check gave a score: {}.", metric.error.trim_end_matches('.'))
        }
        None => "Every check abstained.".into(),
    }
}

fn now_ms() -> i64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map_or(0, |since| since.as_millis() as i64)
}
