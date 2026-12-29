//! Judges one span by the checks that apply to it.

use std::{
    borrow::Cow,
    collections::{BTreeMap, HashMap, HashSet},
};

use futures::future::join_all;
use serde_json::{Map, Value};
use trace_types::SpanRecord;

use crate::{
    checks, evidence,
    jev::{ChoiceQuestion, DecisionBackend, DecisionError, judge_expectation},
    model::{
        EvalMatrixRow, EvalRowType, MAX_ATTEMPTS, MAX_EXPECTATIONS, Metric, SpanEvalState,
        SpanMetric, answers_for_capability, mean_of,
    },
};

/// The error of a judge that was not asked at all. Such an attempt does not count.
pub const NOT_ASKED: &str = "capacity_unavailable";

/// Each check's result by name.
pub type Metrics = BTreeMap<String, SpanMetric>;

/// The spans of a trace, as the checks look at them.
pub struct Trace<'t> {
    /// In start order: a script sees its children in the order they ran.
    pub spans: Vec<&'t SpanRecord>,
    pub by_id: HashMap<&'t str, &'t SpanRecord>,
}

impl<'t> Trace<'t> {
    /// `spans` are in start order.
    pub fn new(spans: &'t [SpanRecord]) -> Self {
        Self {
            spans: spans.iter().collect(),
            by_id: spans.iter().map(|span| (span.span_id.as_str(), span)).collect(),
        }
    }
}

fn matches_row(row: &EvalMatrixRow, span: &SpanRecord) -> bool {
    if let Some(cap) = row.capability_id.as_deref().filter(|s| !s.is_empty())
        && evidence::capability_id(span).as_deref() != Some(cap)
    {
        return false;
    }
    if !row.span_type.is_empty() && row.span_type != evidence::classify_span_type(span) {
        return false;
    }
    row.span_name.is_empty() || row.span_name == span.name
}

/// One row for each expectation that the span itself declares.
fn expectation_rows(span: &SpanRecord) -> Vec<EvalMatrixRow> {
    let mut seen = HashSet::new();
    evidence::read_expectations(span)
        .into_iter()
        .chain(evidence::declared_constraints(span))
        .filter(|expectation| seen.insert(expectation.clone()))
        .take(MAX_EXPECTATIONS)
        .map(|expectation| EvalMatrixRow::llm(expectation.clone(), expectation))
        .collect()
}

/// The rows that apply to `span`: the project's, then the span's own. Of two with one name the
/// later counts, and a row of the project goes before the span's.
fn select_rows<'r>(
    span: &SpanRecord,
    matrix: &'r [EvalMatrixRow],
    trace: &Trace<'_>,
) -> Vec<Cow<'r, EvalMatrixRow>> {
    let takes_unscoped = !evidence::is_tool(span) && answers_for_capability(span, &trace.by_id);
    let mut rows: Vec<Cow<'r, EvalMatrixRow>> = Vec::new();
    for row in matrix {
        let unscoped = row.row_type == EvalRowType::Llm && row.is_unscoped();
        if unscoped && !takes_unscoped || !matches_row(row, span) {
            continue;
        }
        match rows.iter_mut().find(|known| known.name == row.name) {
            Some(known) => *known = Cow::Borrowed(row),
            None => rows.push(Cow::Borrowed(row)),
        }
    }
    for row in expectation_rows(span) {
        if !rows.iter().any(|known| known.name == row.name) {
            rows.push(Cow::Owned(row));
        }
    }
    rows
}

fn dedup_key(row: &EvalMatrixRow) -> String {
    let opts = row
        .judge_options
        .as_ref()
        .and_then(|o| serde_json::to_string(o).ok())
        .unwrap_or_default();
    format!("{}\0{}\0{}", row.row_type.as_str(), row.source, opts)
}

fn llm_evidence(span: &SpanRecord, intent: &str, expectation: &str) -> Map<String, Value> {
    [
        ("intent", intent.to_string()),
        ("expectation", expectation.to_string()),
        ("input", evidence::read_input(span)),
        ("output", evidence::read_output(span)),
        ("reference", evidence::read_expected(span)),
    ]
    .into_iter()
    .filter(|(_, text)| !text.is_empty())
    .map(|(key, text)| (key.to_string(), Value::String(text)))
    .collect()
}

async fn score_row(
    backend: &dyn DecisionBackend,
    project_id: &str,
    row: &EvalMatrixRow,
    span: &SpanRecord,
    trace: &Trace<'_>,
    intent: &str,
) -> Result<Metric, DecisionError> {
    if row.row_type == EvalRowType::Deterministic {
        return Ok(checks::evaluate_deterministic(row, span, &trace.spans).await);
    }
    let state = llm_evidence(span, intent, &row.source);
    if !state.contains_key("output") {
        return Ok(Metric::abstained(&row.source, "no output"));
    }
    let options = row.judge_options.as_deref().filter(|options| !options.is_empty());
    let question = options.map(ChoiceQuestion::from_judge_options);
    let values: Option<HashMap<String, f64>> =
        options.map(|options| options.iter().map(|o| (o.label.clone(), o.score)).collect());
    judge_expectation(backend, project_id, &state, &row.source, question.as_ref(), values.as_ref())
        .await
}

pub struct SpanEvalOptions<'a> {
    pub project_id: &'a str,
    pub fallback_intent: &'a str,
    /// A check that the judge does not answer now gets its final result, an error.
    pub last_attempt: bool,
}

/// Judges `span` by `matrix` and its own expectations. Checks that ask the same are asked once.
/// `answered` holds the results of an earlier attempt; a failure hands them back with the new ones.
pub async fn evaluate_span(
    backend: &dyn DecisionBackend,
    span: &SpanRecord,
    matrix: &[EvalMatrixRow],
    trace: &Trace<'_>,
    mut answered: Metrics,
    opts: SpanEvalOptions<'_>,
) -> Result<SpanEvalState, (Metrics, DecisionError)> {
    let intent = evidence::read_intent(span, &trace.by_id, opts.fallback_intent);
    let rows = select_rows(span, matrix, trace);
    let mut questions: BTreeMap<String, &EvalMatrixRow> = BTreeMap::new();
    for row in rows.iter().filter(|row| !answered.contains_key(&row.name)) {
        questions.entry(dedup_key(row)).or_insert(row);
    }
    let asked = questions
        .values()
        .map(|row| score_row(backend, opts.project_id, row, span, trace, &intent));
    let mut results: HashMap<&str, Metric> = HashMap::new();
    let mut failure = None;
    for (key, result) in questions.keys().zip(join_all(asked).await) {
        match result {
            Ok(metric) => {
                results.insert(key, metric);
            }
            Err(error) => failure = failure.or(Some(error)),
        }
    }
    for row in &rows {
        if let Some(metric) = results.get(dedup_key(row).as_str()) {
            answered
                .entry(row.name.clone())
                .or_insert_with(|| metric.clone().into_span_metric(row.row_type));
        }
    }
    let error = match failure {
        Some(error) if !opts.last_attempt || error.reason == NOT_ASKED => {
            return Err((answered, error));
        }
        failure => failure.map(|error| error.reason).unwrap_or_default(),
    };

    let result = |row: &Cow<'_, EvalMatrixRow>| {
        let metric = answered.remove(&row.name).unwrap_or_else(|| {
            Metric::errored(&row.name, format!("scoring failed after {MAX_ATTEMPTS} attempts"))
                .into_span_metric(row.row_type)
        });
        (row.name.clone(), metric)
    };
    let metrics: Metrics = rows.iter().map(result).collect();
    Ok(SpanEvalState {
        intent,
        score: mean_of(metrics.values().map(|m| m.score)),
        metrics,
        error,
    })
}

#[cfg(test)]
mod tests {
    use std::sync::atomic::{AtomicUsize, Ordering};

    use serde_json::json;
    use trace_types::SpanUsage;

    use super::*;
    use crate::jev::{BoxFuture, ChoiceAnswer};

    struct CountingFakeBackend {
        calls: AtomicUsize,
        fail_transient: bool,
        score_choice: &'static str,
    }

    impl DecisionBackend for CountingFakeBackend {
        fn decide<'a>(
            &'a self,
            _project_id: &'a str,
            _workload: &'a str,
            _contract: &'a str,
            _state: &'a Value,
            _question: &'a ChoiceQuestion,
        ) -> BoxFuture<'a, Result<ChoiceAnswer, DecisionError>> {
            self.calls.fetch_add(1, Ordering::SeqCst);
            let fail = self.fail_transient;
            let choice = self.score_choice;
            Box::pin(async move {
                if fail {
                    return Err(DecisionError::retryable("provider_timeout"));
                }
                let probs = match choice {
                    "yes" => BTreeMap::from([
                        ("yes".into(), 0.9),
                        ("partial".into(), 0.1),
                        ("no".into(), 0.0),
                    ]),
                    _ => BTreeMap::from([
                        ("yes".into(), 0.0),
                        ("partial".into(), 0.2),
                        ("no".into(), 0.8),
                    ]),
                };
                Ok(ChoiceAnswer {
                    kind: "choice".into(),
                    choice: choice.into(),
                    confidence: *probs.get(choice).unwrap(),
                    probabilities: probs,
                })
            })
        }

        fn explain<'a>(&'a self, _prompt: &'a str) -> BoxFuture<'a, Result<String, String>> {
            Box::pin(async { Ok("Missing required order confirmation.".to_string()) })
        }
    }

    fn make_span(id: &str, parent: Option<&str>, span_type: &str, output: &str) -> SpanRecord {
        SpanRecord {
            span_id: id.into(),
            trace_id: "t1".into(),
            parent_span_id: parent.map(ToString::to_string),
            name: id.into(),
            kind: 1,
            start_time_ns: 0,
            end_time_ns: 1_000_000,
            duration_ns: 1_000_000,
            status_code: 1,
            status_message: String::new(),
            service_name: "svc".into(),
            resource_attrs: json!({}),
            scope_name: String::new(),
            scope_version: String::new(),
            attributes: json!({
                "overmind.span.type": span_type,
                "overmind.input": "find flights",
                "overmind.output": output,
            }),
            events: json!([]),
            links: json!([]),
            usage: SpanUsage::default(),
            received_at_ms: 1_000,
        }
    }

    fn options(last_attempt: bool) -> SpanEvalOptions<'static> {
        SpanEvalOptions { project_id: "p1", fallback_intent: "", last_attempt }
    }

    #[tokio::test]
    async fn deduplicates_identical_llm_expectations_and_skips_unscoped_on_tools() {
        let spans = [
            make_span("root", None, "workflow", r#"{"ok": true}"#),
            make_span("tool1", Some("root"), "tool_call", r#"{"ok": true}"#),
        ];
        let [root, tool] = &spans;
        let trace = Trace::new(&spans);
        let matrix = vec![
            EvalMatrixRow::deterministic("output_is_valid_json"),
            EvalMatrixRow::llm("helpful_a", "Answer is helpful."),
            EvalMatrixRow::llm("helpful_b", "Answer is helpful."),
        ];

        let backend = CountingFakeBackend {
            calls: AtomicUsize::new(0),
            fail_transient: false,
            score_choice: "yes",
        };
        let res = evaluate_span(&backend, root, &matrix, &trace, Metrics::new(), options(false))
            .await
            .unwrap();

        // Both LLM rows share the same source, so Jev was called only once!
        assert_eq!(backend.calls.load(Ordering::SeqCst), 1);
        assert_eq!(res.metrics.len(), 3);
        assert!(res.score.unwrap() > 0.9);

        // Unscoped LLM rows must not run on tool_call spans.
        let tool_res =
            evaluate_span(&backend, tool, &matrix, &trace, Metrics::new(), options(false))
                .await
                .unwrap();
        assert_eq!(backend.calls.load(Ordering::SeqCst), 1);
        assert_eq!(tool_res.metrics.len(), 1);
        assert!(tool_res.metrics.contains_key("output_is_valid_json"));
    }

    #[tokio::test]
    async fn preserves_partial_results_across_transient_failure_and_explains_low_scores() {
        let root = [make_span("root", None, "llm_call", r#"{"ok": true}"#)];
        let trace = Trace::new(&root);
        let matrix = vec![
            EvalMatrixRow::deterministic("output_is_valid_json"),
            EvalMatrixRow::llm("complete", "Includes confirmation."),
        ];

        let failing = CountingFakeBackend {
            calls: AtomicUsize::new(0),
            fail_transient: true,
            score_choice: "no",
        };
        let (answered, err) =
            evaluate_span(&failing, &root[0], &matrix, &trace, Metrics::new(), options(false))
                .await
                .unwrap_err();
        assert!(err.is_retryable());
        assert_eq!(answered.keys().collect::<Vec<_>>(), ["output_is_valid_json"]);

        // Second pass succeeds and gets explanation for low score (< 0.75).
        let succeeding = CountingFakeBackend {
            calls: AtomicUsize::new(0),
            fail_transient: false,
            score_choice: "no",
        };
        let final_state =
            evaluate_span(&succeeding, &root[0], &matrix, &trace, answered, options(true))
                .await
                .unwrap();
        assert_eq!(
            final_state.metrics["complete"].reason,
            "Missing required order confirmation."
        );
        // Mean of 1.0 (json) and 0.1 (0.2*0.5) = 0.55
        assert!((final_state.score.unwrap() - 0.55).abs() < 1e-9);
    }
}
