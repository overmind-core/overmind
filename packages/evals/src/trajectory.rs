//! Trace/trajectory-level evaluation, matching `overbae/innermind/trajectory.py`:
//! - Single-span trace: `outcome` only.
//! - Multi-span trace: `outcome`, `weakest_step`, `efficiency`, `path_judge`, `reference`.

use std::collections::{BTreeMap, HashMap};

use serde_json::{Map, Value, json};
use trace_types::SpanRecord;

use crate::{
    evidence,
    jev::{DecisionBackend, DecisionError, judge_expectation},
    model::{
        FAIL_BELOW, JEV_STATE_LIMIT, MAX_ATTEMPTS, Metric, SpanEvalState, TrajectoryEvalState,
        answers_for_capability, is_failing, mean_of,
    },
};

const OUTCOME_EXPECTATION: &str = "The agent achieves the intent.";
const WEAKEST_STEP_EXPECTATION: &str = "Every step meets its expectations.";
const EFFICIENCY_EXPECTATION: &str =
    "The agent makes no redundant calls and recovers from every error.";
const PATH_JUDGE_EXPECTATION: &str = "Each step moves toward the intent, no step is unnecessary or out of order, and the agent recovers sensibly from errors.";
const REFERENCE_EXPECTATION: &str = "The agent calls the reference tools in order.";
const PATH_STEP_CHARS: usize = 300;

pub fn is_in_order(expected: &[String], actual: &[String]) -> bool {
    let mut idx = 0usize;
    for want in expected {
        let mut found = false;
        while idx < actual.len() {
            let matches = &actual[idx] == want;
            idx += 1;
            if matches {
                found = true;
                break;
            }
        }
        if !found {
            return false;
        }
    }
    true
}

pub fn roots_of(spans: &[SpanRecord]) -> Vec<&SpanRecord> {
    spans.iter().filter(|s| evidence::is_root(s)).collect()
}

pub fn is_ready(
    spans: &[SpanRecord],
    span_evals: &HashMap<String, SpanEvalState>,
    existing_trajectory: Option<&TrajectoryEvalState>,
) -> bool {
    let roots = roots_of(spans);
    if roots.len() != 1 {
        return false;
    }
    if existing_trajectory.is_some_and(|t| t.has_trajectory) {
        return false;
    }
    spans
        .iter()
        .all(|s| span_evals.get(&s.span_id).is_some_and(|e| e.has_score))
}

fn eval_outcome(spans: &[SpanRecord], span_evals: &HashMap<String, SpanEvalState>) -> Metric {
    let trace_map: HashMap<String, SpanRecord> = spans
        .iter()
        .map(|s| (s.span_id.clone(), s.clone()))
        .collect();
    let score = mean_of(
        spans
            .iter()
            .filter(|s| answers_for_capability(s, &trace_map))
            .map(|s| span_evals.get(&s.span_id).and_then(|e| e.score)),
    );
    match score {
        Some(val) => Metric::scored(OUTCOME_EXPECTATION, val, "", ""),
        None => Metric::errored(OUTCOME_EXPECTATION, "no answering span has a score"),
    }
}

fn eval_weakest_step(
    spans: &[SpanRecord],
    span_evals: &HashMap<String, SpanEvalState>,
) -> Option<Metric> {
    let mut weakest: Option<(&SpanRecord, f64)> = None;
    for span in spans {
        if evidence::is_root(span) {
            continue;
        }
        let Some(score) = span_evals.get(&span.span_id).and_then(|e| e.score) else {
            continue;
        };
        if weakest.is_none_or(|(_, best)| score < best) {
            weakest = Some((span, score));
        }
    }
    let (span, score) = weakest?;
    Some(Metric::scored(
        WEAKEST_STEP_EXPECTATION,
        score,
        "",
        format!("weakest step: {}", span.name),
    ))
}

fn eval_efficiency(spans: &[SpanRecord]) -> Metric {
    let mut call_counts: HashMap<(String, String), usize> = HashMap::new();
    for span in spans {
        if evidence::is_tool(span) && evidence::status(span) == "ok" {
            let key = (evidence::tool_name(span), evidence::read_input(span));
            *call_counts.entry(key).or_insert(0) += 1;
        }
    }
    let redundant: usize = call_counts.values().map(|&n| n.saturating_sub(1)).sum();

    let mut unrecovered = 0usize;
    for (i, span) in spans.iter().enumerate() {
        if evidence::status(span) != "error" {
            continue;
        }
        let recovered = spans[i + 1..].iter().any(|later| {
            later.parent_span_id == span.parent_span_id
                && later.name == span.name
                && evidence::status(later) == "ok"
        });
        if !recovered {
            unrecovered += 1;
        }
    }

    let mut tokens_sum = 0.0;
    let mut has_tokens = false;
    let mut cost_sum = 0.0;
    let mut has_cost = false;
    let mut llm_seconds = 0.0;
    for span in spans {
        if !evidence::is_llm(span) {
            continue;
        }
        if let Some(t) = evidence::tokens(span) {
            tokens_sum += t;
            has_tokens = true;
        }
        if let Some(c) = evidence::cost(span) {
            cost_sum += c;
            has_cost = true;
        }
        llm_seconds += evidence::seconds(span);
    }

    // Usage no span reported is left out: "0 tokens, $0" would read as a measurement.
    let mut measured = vec![
        format!("{redundant} redundant calls"),
        format!("{unrecovered} unrecovered errors"),
    ];
    if has_tokens {
        measured.push(format!("{} tokens", format_g(tokens_sum)));
    }
    if has_cost {
        measured.push(format!("${}", format_g(cost_sum)));
    }
    measured.push(format!("{}s in LLM calls", format_g(llm_seconds)));

    let denom = spans.len().max(1) as f64;
    let score = (1.0 - (redundant + unrecovered) as f64 / denom).max(0.0);
    Metric::scored(EFFICIENCY_EXPECTATION, score, "", measured.join(", "))
}

async fn eval_path_judge(
    backend: &dyn DecisionBackend,
    project_id: &str,
    spans: &[SpanRecord],
    span_evals: &HashMap<String, SpanEvalState>,
) -> Result<Metric, DecisionError> {
    let root = roots_of(spans)[0];
    let intent = span_evals
        .get(&root.span_id)
        .map(|e| e.intent.as_str())
        .unwrap_or("");
    if intent.is_empty() {
        return Ok(Metric::errored(
            PATH_JUDGE_EXPECTATION,
            "root span has no intent",
        ));
    }

    let mut steps: Vec<Value> = spans
        .iter()
        .filter(|s| s.span_id != root.span_id)
        .map(|s| {
            let score = span_evals.get(&s.span_id).and_then(|e| e.score);
            json!({
                "name": s.name,
                "type": evidence::classify_span_type(s),
                "status": evidence::status(s),
                "score": score,
                "input": clip_chars(&evidence::read_input(s), PATH_STEP_CHARS),
                "output": clip_chars(&evidence::read_output(s), PATH_STEP_CHARS),
            })
        })
        .collect();

    let root_output = evidence::read_output(root);
    let state = loop {
        let mut map = Map::new();
        map.insert("intent".into(), Value::String(intent.to_string()));
        map.insert(
            "expectation".into(),
            Value::String(PATH_JUDGE_EXPECTATION.to_string()),
        );
        map.insert(
            "input".into(),
            Value::String(serde_json::to_string(&steps).unwrap_or_else(|_| "[]".into())),
        );
        map.insert("output".into(), Value::String(root_output.clone()));
        let size = serde_json::to_vec(&map).map(|b| b.len()).unwrap_or(0);
        if size <= JEV_STATE_LIMIT || steps.len() <= 2 {
            break map;
        }
        // Keep the first and last steps; the middle of a long run is the least telling.
        let mid = steps.len() / 2;
        steps.remove(mid);
    };

    judge_expectation(backend, project_id, &state, PATH_JUDGE_EXPECTATION, None, None).await
}

fn eval_reference(spans: &[SpanRecord]) -> Option<Metric> {
    let root = roots_of(spans).first().copied()?;
    let expected = evidence::read_reference(root);
    if expected.is_empty() {
        return None;
    }
    let actual: Vec<String> = spans
        .iter()
        .filter(|s| evidence::is_tool(s))
        .map(evidence::tool_name)
        .collect();
    let recall = expected.iter().filter(|name| actual.contains(name)).count() as f64
        / expected.len() as f64;
    let precision = if actual.is_empty() {
        0.0
    } else {
        actual.iter().filter(|name| expected.contains(name)).count() as f64 / actual.len() as f64
    };
    let verdict = if is_in_order(&expected, &actual) {
        "in order"
    } else {
        "out of order"
    };
    Some(Metric::scored(
        REFERENCE_EXPECTATION,
        (recall + precision) / 2.0,
        verdict,
        format!(
            "{:.0}% of reference tools called, {:.0}% of calls expected",
            recall * 100.0,
            precision * 100.0
        ),
    ))
}

fn clip_chars(s: &str, max_chars: usize) -> String {
    s.chars().take(max_chars).collect()
}

fn format_g(v: f64) -> String {
    let rounded = (v * 1e6).round() / 1e6;
    let s = format!("{rounded}");
    if s.contains('.') {
        s.trim_end_matches('0').trim_end_matches('.').to_string()
    } else {
        s
    }
}

pub struct TrajectoryEvalOptions<'a> {
    pub project_id: &'a str,
    pub judge: bool,
    pub last_attempt: bool,
    pub attempts: u32,
}

/// Evaluates a complete single-root trace.
///
/// Mirrors `overbae/innermind/trajectory.py::TrajectoryProcessor.evaluate`.
pub async fn evaluate_trajectory(
    backend: &dyn DecisionBackend,
    spans: &[SpanRecord],
    span_evals: &HashMap<String, SpanEvalState>,
    opts: TrajectoryEvalOptions<'_>,
) -> Result<TrajectoryEvalState, DecisionError> {
    let root = roots_of(spans)[0];
    let mut metrics = BTreeMap::new();

    let outcome = eval_outcome(spans, span_evals);
    let outcome_score = outcome.score;
    metrics.insert("outcome".to_string(), outcome);

    if spans.len() > 1 {
        if let Some(weakest) = eval_weakest_step(spans, span_evals) {
            metrics.insert("weakest_step".to_string(), weakest);
        }
        metrics.insert("efficiency".to_string(), eval_efficiency(spans));

        let path_metric = if !opts.judge {
            Metric::errored(
                PATH_JUDGE_EXPECTATION,
                format!("scoring failed after {MAX_ATTEMPTS} attempts"),
            )
        } else {
            match eval_path_judge(backend, opts.project_id, spans, span_evals).await {
                Ok(m) => m,
                Err(err) => {
                    if !opts.last_attempt {
                        return Err(err);
                    }
                    Metric::errored(
                        PATH_JUDGE_EXPECTATION,
                        format!("scoring failed after {MAX_ATTEMPTS} attempts"),
                    )
                }
            }
        };
        metrics.insert("path_judge".to_string(), path_metric);

        if let Some(reference) = eval_reference(spans) {
            metrics.insert("reference".to_string(), reference);
        }
    }

    let any_span_failing = spans
        .iter()
        .any(|s| is_failing(span_evals.get(&s.span_id).and_then(|e| e.score)));
    let passed = outcome_score.map(|score| score >= FAIL_BELOW && !any_span_failing);

    Ok(TrajectoryEvalState {
        trace_id: root.trace_id.clone(),
        root_span_id: root.span_id.clone(),
        span_count: spans.len(),
        has_trajectory: true,
        score: outcome_score,
        passed,
        metrics,
        attempts: opts.attempts,
    })
}

#[cfg(test)]
mod tests {
    use serde_json::json;
    use trace_types::SpanUsage;

    use super::*;
    use crate::jev::{BoxFuture, ChoiceAnswer, ChoiceQuestion};

    struct StaticBackend;

    impl DecisionBackend for StaticBackend {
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
                        ("yes".into(), 0.9),
                        ("partial".into(), 0.1),
                        ("no".into(), 0.0),
                    ]),
                    confidence: 0.9,
                })
            })
        }

        fn explain<'a>(&'a self, _prompt: &'a str) -> BoxFuture<'a, Result<String, String>> {
            Box::pin(async { Ok("ok".into()) })
        }
    }

    fn span(
        id: &str,
        parent: Option<&str>,
        name: &str,
        span_type: &str,
        status_code: i32,
        attrs: Value,
        usage: SpanUsage,
    ) -> SpanRecord {
        SpanRecord {
            span_id: id.into(),
            trace_id: "trace-1".into(),
            parent_span_id: parent.map(ToString::to_string),
            name: name.into(),
            kind: 1,
            start_time_ns: 0,
            end_time_ns: 500_000_000,
            duration_ns: 500_000_000,
            status_code,
            status_message: String::new(),
            service_name: "svc".into(),
            resource_attrs: json!({}),
            scope_name: String::new(),
            scope_version: String::new(),
            attributes: {
                let mut map = attrs.as_object().cloned().unwrap_or_default();
                map.insert("overmind.span.type".into(), Value::String(span_type.into()));
                Value::Object(map)
            },
            events: json!([]),
            links: json!([]),
            usage,
            received_at_ms: 1_000,
        }
    }

    fn final_eval(span_id: &str, score: Option<f64>, intent: &str) -> SpanEvalState {
        let mut e = SpanEvalState::empty(span_id, "trace-1");
        e.has_score = true;
        e.score = score;
        e.intent = intent.into();
        e
    }

    #[tokio::test]
    async fn single_step_runs_outcome_only() {
        let root = span("r", None, "agent", "llm_call", 1, json!({}), SpanUsage::default());
        let evals = HashMap::from([("r".into(), final_eval("r", Some(0.9), "greet"))]);
        let res = evaluate_trajectory(
            &StaticBackend,
            &[root],
            &evals,
            TrajectoryEvalOptions {
                project_id: "p1",
                judge: true,
                last_attempt: true,
                attempts: 1,
            },
        )
        .await
        .unwrap();
        assert_eq!(res.metrics.len(), 1);
        assert!(res.metrics.contains_key("outcome"));
        assert_eq!(res.passed, Some(true));
    }

    #[tokio::test]
    async fn multi_step_runs_all_five_evaluators() {
        let root = span(
            "r",
            None,
            "agent",
            "workflow",
            1,
            json!({
                "overmind.output": "Booked!",
                "overmind.reference_trajectory": ["search", "book"]
            }),
            SpanUsage::default(),
        );
        let t1 = span(
            "t1",
            Some("r"),
            "search",
            "tool_call",
            1,
            json!({"overmind.input": "LIS"}),
            SpanUsage::default(),
        );
        let t1_dup = span(
            "t1b",
            Some("r"),
            "search",
            "tool_call",
            1,
            json!({"overmind.input": "LIS"}),
            SpanUsage::default(),
        );
        let t2_err = span(
            "t2e",
            Some("r"),
            "book",
            "tool_call",
            2,
            json!({"overmind.input": "flight-1"}),
            SpanUsage::default(),
        );
        let t2_ok = span(
            "t2o",
            Some("r"),
            "book",
            "tool_call",
            1,
            json!({"overmind.input": "flight-1"}),
            SpanUsage::default(),
        );
        let llm = span(
            "l1",
            Some("r"),
            "gpt",
            "llm_call",
            1,
            json!({}),
            SpanUsage {
                total_tokens: Some(420),
                cost: Some(0.01),
                ..SpanUsage::default()
            },
        );
        let spans = vec![root, t1, t1_dup, t2_err, t2_ok, llm];
        let evals = HashMap::from([
            ("r".into(), final_eval("r", Some(0.9), "book a flight")),
            ("t1".into(), final_eval("t1", Some(1.0), "book a flight")),
            ("t1b".into(), final_eval("t1b", Some(0.4), "book a flight")),
            ("t2e".into(), final_eval("t2e", None, "book a flight")),
            ("t2o".into(), final_eval("t2o", Some(1.0), "book a flight")),
            ("l1".into(), final_eval("l1", Some(0.8), "book a flight")),
        ]);

        let res = evaluate_trajectory(
            &StaticBackend,
            &spans,
            &evals,
            TrajectoryEvalOptions {
                project_id: "p1",
                judge: true,
                last_attempt: true,
                attempts: 1,
            },
        )
        .await
        .unwrap();

        assert_eq!(res.metrics.len(), 5);
        assert_eq!(res.metrics["outcome"].score, Some(0.9));
        // t1b scored 0.4 < 0.5 -> passed must be false!
        assert_eq!(res.passed, Some(false));
        assert_eq!(res.metrics["weakest_step"].score, Some(0.4));
        assert_eq!(res.metrics["weakest_step"].reason, "weakest step: search");
        // 1 redundant search call, 0 unrecovered errors (t2_ok recovered t2_err)
        assert!(res.metrics["efficiency"].reason.contains("1 redundant calls"));
        assert!(res.metrics["efficiency"].reason.contains("0 unrecovered errors"));
        assert!(res.metrics["efficiency"].reason.contains("420 tokens"));
        assert!(res.metrics["efficiency"].reason.contains("$0.01"));
        assert_eq!(res.metrics["path_judge"].verdict, "yes");
        assert_eq!(res.metrics["reference"].verdict, "in order");
        assert_eq!(res.metrics["reference"].score, Some(1.0));
    }
}
