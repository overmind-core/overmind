//! The checks of a whole trace. One with a single span has its `outcome` only, the others have
//! `weakest_step`, `efficiency`, `path_judge` and, when the root names one, `reference` too.

use std::{
    cmp::Reverse,
    collections::{BTreeMap, HashMap, HashSet},
};

use serde::Serialize;
use serde_json::{Map, Value, json};
use trace_types::SpanRecord;

use crate::{
    evidence,
    jev::{ChoiceQuestion, DecisionBackend, DecisionError, judge_expectation},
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
/// The question and its options are sent beside the state.
const PATH_STATE_BYTES: usize = JEV_STATE_LIMIT - 2_000;
const PATH_INTENT_CHARS: usize = 4_000;
const PATH_ERROR_CHARS: usize = 300;
/// The longest output shown of a step: the first of these at which every step fits.
const PATH_OUTPUT_CHARS: [usize; 4] = [1_500, 1_000, 600, 300];
/// Room for the entry that counts the steps left out.
const PATH_OMITTED_BYTES: usize = 60;
/// A shorter output can occur in a message by chance.
const PATH_REPEAT_CHARS: usize = 20;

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

fn eval_outcome(spans: &[SpanRecord], span_evals: &HashMap<String, SpanEvalState>) -> Metric {
    let trace_map: HashMap<&str, &SpanRecord> =
        spans.iter().map(|s| (s.span_id.as_str(), s)).collect();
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

/// What one span added to the run.
struct PathStep<'a> {
    span: &'a SpanRecord,
    input: String,
    output: String,
}

impl PathStep<'_> {
    fn shown(&self, output_chars: usize) -> Value {
        let mut step = Map::new();
        step.insert("name".into(), json!(self.span.name));
        step.insert(
            "type".into(),
            json!(evidence::classify_span_type(self.span)),
        );
        if evidence::status(self.span) == "error" {
            step.insert("status".into(), json!("error"));
            if !self.span.status_message.is_empty() {
                let error = clip_middle(&self.span.status_message, PATH_ERROR_CHARS);
                step.insert("error".into(), json!(error));
            }
        }
        if !self.input.is_empty() {
            let input = clip_middle(&self.input, output_chars / 2);
            step.insert("input".into(), json!(input));
        }
        if !self.output.is_empty() {
            let output = clip_middle(&self.output, output_chars);
            step.insert("output".into(), json!(output));
        }
        Value::Object(step)
    }
}

/// The steps in the order they finished, so a group's result follows the work inside it and the
/// root's answer comes last.
fn path_steps<'a>(spans: &'a [SpanRecord], intent: &str) -> Vec<PathStep<'a>> {
    let groups: HashSet<&str> = spans
        .iter()
        .filter_map(|span| span.parent_span_id.as_deref())
        .collect();
    let mut finished: Vec<&SpanRecord> = spans.iter().collect();
    finished.sort_by_key(|span| {
        (
            span.end_time_ns.max(span.start_time_ns),
            Reverse(span.start_time_ns),
            evidence::is_root(span),
        )
    });

    let mut steps: Vec<PathStep> = Vec::new();
    // What a model call can be told that is listed already: the request, then any result since the
    // call before.
    let (mut request, mut since) = (Some(intent), 0);
    for span in finished {
        let is_group = groups.contains(span.span_id.as_str());
        let is_model = !is_group && evidence::is_llm(span);
        let failed = evidence::status(span) == "error";
        let output = evidence::read_output(span);
        // A group, or a step that hands text on, is plumbing unless it brings a new output.
        if !failed && !is_model && (is_group || !evidence::is_tool(span)) {
            let adds_nothing = if output.is_empty() {
                is_group
            } else {
                steps.iter().any(|step| step.output == output)
            };
            if adds_nothing {
                continue;
            }
        }
        let input = if is_group {
            String::new()
        } else if is_model {
            // The whole conversation so far would show every call as the same system prompt.
            let told = evidence::newest_message(span).unwrap_or_else(|| evidence::read_input(span));
            let listed = steps[since..]
                .iter()
                .map(|step| step.output.as_str())
                .chain(request.take())
                .filter(|text| !text.is_empty())
                .any(|text| {
                    text.contains(&told)
                        || (text.chars().nth(PATH_REPEAT_CHARS - 1).is_some()
                            && told.contains(text))
                });
            since = steps.len();
            if listed { String::new() } else { told }
        } else {
            evidence::read_input(span)
        };
        if failed || !input.is_empty() || !output.is_empty() {
            steps.push(PathStep {
                span,
                input,
                output,
            });
        }
    }
    steps
}

/// As much of every step as fits in `room` bytes. A run that is still too long loses its middle.
fn fit_steps(steps: &[PathStep], room: usize) -> Vec<Value> {
    let mut shown = Vec::new();
    for output_chars in PATH_OUTPUT_CHARS {
        shown = steps.iter().map(|step| step.shown(output_chars)).collect();
        if json_bytes(&shown) <= room {
            return shown;
        }
    }
    let mut used = PATH_OMITTED_BYTES;
    let (mut head, mut tail) = (0, shown.len());
    while head < tail {
        let from_head = head <= shown.len() - tail;
        let next = if from_head { head } else { tail - 1 };
        used += json_bytes(&shown[next]) + 1;
        if used > room {
            break;
        }
        if from_head { head += 1 } else { tail -= 1 }
    }
    if head < tail {
        shown.splice(head..tail, [json!({ "omitted_steps": tail - head })]);
    }
    shown
}

async fn eval_path_judge(
    backend: &dyn DecisionBackend,
    project_id: &str,
    spans: &[SpanRecord],
    span_evals: &HashMap<String, SpanEvalState>,
) -> Result<Metric, DecisionError> {
    let root = roots_of(spans)[0];
    // A root that only wraps the agent has no input; the agent below it does.
    let intent = span_evals
        .get(&root.span_id)
        .map(|eval| eval.intent.trim().to_string())
        .filter(|intent| !intent.is_empty())
        .or_else(|| {
            spans
                .iter()
                .map(evidence::read_input)
                .find(|input| !input.is_empty())
        });
    let Some(intent) = intent else {
        return Ok(Metric::abstained(
            PATH_JUDGE_EXPECTATION,
            "no input recorded",
        ));
    };
    let steps = path_steps(spans, &intent);
    if steps.len() < 2 {
        return Ok(Metric::abstained(
            PATH_JUDGE_EXPECTATION,
            "fewer than two steps recorded",
        ));
    }

    let mut state = Map::new();
    state.insert(
        "intent".into(),
        json!(clip_middle(&intent, PATH_INTENT_CHARS)),
    );
    state.insert("expectation".into(), json!(PATH_JUDGE_EXPECTATION));
    state.insert("steps".into(), json!([]));
    let room = PATH_STATE_BYTES.saturating_sub(json_bytes(&state));
    state.insert("steps".into(), Value::Array(fit_steps(&steps, room)));
    let question = ChoiceQuestion::path();
    judge_expectation(
        backend,
        project_id,
        &state,
        PATH_JUDGE_EXPECTATION,
        Some(&question),
        None,
    )
    .await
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

fn json_bytes(value: &impl Serialize) -> usize {
    serde_json::to_vec(value).map_or(0, |bytes| bytes.len())
}

/// The first two thirds and the last third of a text over `max_chars`, and how much is gone.
fn clip_middle(text: &str, max_chars: usize) -> String {
    let count = text.chars().count();
    if count <= max_chars {
        return text.to_string();
    }
    let head_chars = max_chars * 2 / 3;
    let tail_chars = max_chars - head_chars;
    let head: String = text.chars().take(head_chars).collect();
    let tail: String = text.chars().skip(count - tail_chars).collect();
    let cut = count - max_chars;
    format!("{head} …[{cut} characters cut]… {tail}")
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

/// Judges a trace with one root whose spans all have their result. Without a `judge` the check
/// that needs one gets an error in place of a score.
pub async fn evaluate_trajectory(
    judge: Option<&dyn DecisionBackend>,
    project_id: &str,
    spans: &[SpanRecord],
    span_evals: &HashMap<String, SpanEvalState>,
) -> Result<TrajectoryEvalState, DecisionError> {
    let mut metrics = BTreeMap::new();

    let outcome = eval_outcome(spans, span_evals);
    let outcome_score = outcome.score;
    metrics.insert("outcome".to_string(), outcome);

    if spans.len() > 1 {
        if let Some(weakest) = eval_weakest_step(spans, span_evals) {
            metrics.insert("weakest_step".to_string(), weakest);
        }
        metrics.insert("efficiency".to_string(), eval_efficiency(spans));

        let path_metric = match judge {
            Some(judge) => eval_path_judge(judge, project_id, spans, span_evals).await?,
            None => Metric::errored(
                PATH_JUDGE_EXPECTATION,
                format!("scoring failed after {MAX_ATTEMPTS} attempts"),
            ),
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

    Ok(TrajectoryEvalState { score: outcome_score, passed, metrics })
}

#[cfg(test)]
mod tests {
    use std::sync::Mutex;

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

    fn final_eval(score: Option<f64>, intent: &str) -> SpanEvalState {
        SpanEvalState { score, intent: intent.into(), ..SpanEvalState::default() }
    }

    /// Keeps what it is asked, and finds every path bad.
    #[derive(Default)]
    struct StrictJudge {
        states: Mutex<Vec<Value>>,
        prompts: Mutex<Vec<String>>,
    }

    impl DecisionBackend for StrictJudge {
        fn decide<'a>(
            &'a self,
            _project_id: &'a str,
            _workload: &'a str,
            _contract: &'a str,
            state: &'a Value,
            question: &'a ChoiceQuestion,
        ) -> BoxFuture<'a, Result<ChoiceAnswer, DecisionError>> {
            self.states.lock().unwrap().push(state.clone());
            Box::pin(async move {
                Ok(ChoiceAnswer {
                    kind: "choice".into(),
                    choice: "no".into(),
                    probabilities: question
                        .criteria
                        .iter()
                        .map(|(label, _)| (label.clone(), f64::from(u8::from(label == "no"))))
                        .collect(),
                    confidence: 1.0,
                })
            })
        }

        fn explain<'a>(&'a self, prompt: &'a str) -> BoxFuture<'a, Result<String, String>> {
            self.prompts.lock().unwrap().push(prompt.into());
            Box::pin(async { Ok("because".into()) })
        }
    }

    /// The path metric of a run whose spans have no other score, and what the judge was asked.
    async fn judged_path(spans: &[SpanRecord]) -> (Metric, Vec<Value>, Vec<String>) {
        let trace: HashMap<&str, &SpanRecord> =
            spans.iter().map(|s| (s.span_id.as_str(), s)).collect();
        let evals = spans
            .iter()
            .map(|s| {
                (
                    s.span_id.clone(),
                    final_eval(None, &evidence::read_intent(s, &trace, "")),
                )
            })
            .collect();
        let judge = StrictJudge::default();
        let mut result = evaluate_trajectory(Some(&judge), "p1", spans, &evals)
            .await
            .unwrap();
        (
            result.metrics.remove("path_judge").unwrap(),
            judge.states.into_inner().unwrap(),
            judge.prompts.into_inner().unwrap(),
        )
    }

    fn timed(
        (id, parent): (&str, Option<&str>),
        name: &str,
        span_type: &str,
        (start, end): (i64, i64),
        attrs: Value,
    ) -> SpanRecord {
        SpanRecord {
            start_time_ns: start,
            end_time_ns: end,
            ..span(id, parent, name, span_type, 1, attrs, SpanUsage::default())
        }
    }

    fn chat(messages: &[(&str, &str)]) -> String {
        let messages: Vec<Value> = messages
            .iter()
            .map(|(role, text)| json!({ "role": role, "parts": [{ "type": "text", "content": text }] }))
            .collect();
        json!(messages).to_string()
    }

    #[tokio::test]
    async fn the_path_judge_reads_what_each_step_did() {
        let order = format!("order 42 {} status: delivered", "x".repeat(20_000));
        let asked = [
            ("system", "You are a support agent."),
            ("user", "Refund order 42"),
        ];
        let told = [
            asked[0],
            asked[1],
            ("assistant", "I look it up."),
            ("tool", &order),
        ];
        let spans = [
            timed(("r", None), "main", "workflow", (0, 100), json!({})),
            timed(
                ("a", Some("r")),
                "agent",
                "workflow",
                (1, 99),
                json!({ "overmind.input": "Refund order 42", "overmind.output": "Refunded." }),
            ),
            timed(
                ("m1", Some("a")),
                "plan",
                "llm_call",
                (2, 10),
                json!({ "gen_ai.input.messages": chat(&asked), "overmind.output": "I look it up." }),
            ),
            timed(
                ("t", Some("a")),
                "lookup_order",
                "tool_call",
                (11, 20),
                json!({ "overmind.input": "42", "overmind.output": order }),
            ),
            timed(
                ("m2", Some("a")),
                "reply",
                "llm_call",
                (21, 98),
                json!({ "gen_ai.input.messages": chat(&told), "overmind.output": "Refunded." }),
            ),
        ];

        let (metric, states, prompts) = judged_path(&spans).await;

        assert_eq!(metric.score, Some(0.0), "{metric:?}");
        assert_eq!(states[0]["intent"], "Refund order 42");
        let steps = states[0]["steps"].as_array().unwrap();
        // The agent's own answer is the last call's, and the root recorded nothing.
        let names: Vec<_> = steps
            .iter()
            .map(|step| step["name"].as_str().unwrap())
            .collect();
        assert_eq!(names, ["plan", "lookup_order", "reply"]);
        let found = steps[1]["output"].as_str().unwrap();
        assert!(found.starts_with("order 42") && found.ends_with("status: delivered"));
        // Neither the system prompt nor the result above is shown as the reply's input.
        assert_eq!(steps[2].get("input"), None);
        assert!(prompts[0].contains("the path falls short"));
    }

    #[tokio::test]
    async fn a_run_without_a_path_is_not_judged() {
        let root = |attrs| timed(("r", None), "agent", "workflow", (0, 100), attrs);
        let step = timed(
            ("s", Some("r")),
            "classify",
            "function",
            (1, 2),
            json!({ "overmind.output": "billing" }),
        );
        let request = json!({ "overmind.input": "Sort this ticket" });
        let answered =
            json!({ "overmind.input": "Sort this ticket", "overmind.output": "Sent to billing." });

        for (root, reason) in [
            (root(request), "fewer than two steps recorded"),
            (root(json!({})), "no input recorded"),
        ] {
            let (metric, states, _) = judged_path(&[root, step.clone()]).await;
            assert_eq!((metric.verdict.as_str(), metric.score), ("abstain", None));
            assert_eq!(metric.reason, reason);
            assert!(states.is_empty());
        }

        let (metric, states, _) = judged_path(&[root(answered), step]).await;
        assert_eq!(metric.verdict, "no");
        assert_eq!(states[0]["steps"][1]["output"], "Sent to billing.");
    }

    #[tokio::test]
    async fn a_long_run_loses_its_middle_and_says_so() {
        let request = json!({ "overmind.input": "r".repeat(700_000) });
        let mut spans = vec![timed(("r", None), "agent", "workflow", (0, 9_999), request)];
        for i in 0..900 {
            let attrs = json!({ "overmind.input": "q".repeat(5_000), "overmind.output": format!("{i}é").repeat(900) });
            let id = i.to_string();
            spans.push(timed(
                (&id, Some("r")),
                &format!("step {i}"),
                "tool_call",
                (i, i + 1),
                attrs,
            ));
        }

        let (_, states, _) = judged_path(&spans).await;

        assert!(serde_json::to_vec(&states[0]).unwrap().len() <= JEV_STATE_LIMIT);
        let steps = states[0]["steps"].as_array().unwrap();
        assert_eq!(steps[0]["name"], "step 0");
        assert_eq!(steps.last().unwrap()["name"], "step 899");
        let omitted = steps
            .iter()
            .find_map(|step| step["omitted_steps"].as_u64())
            .unwrap();
        assert!(steps.len() > 20, "{}", steps.len());
        assert_eq!(steps.len() as u64 - 1 + omitted, 900);
    }

    #[tokio::test]
    async fn single_step_runs_outcome_only() {
        let root = span("r", None, "agent", "llm_call", 1, json!({}), SpanUsage::default());
        let evals = HashMap::from([("r".into(), final_eval(Some(0.9), "greet"))]);
        let res =
            evaluate_trajectory(Some(&StaticBackend), "p1", &[root], &evals).await.unwrap();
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
            ("r".into(), final_eval(Some(0.9), "book a flight")),
            ("t1".into(), final_eval(Some(1.0), "book a flight")),
            ("t1b".into(), final_eval(Some(0.4), "book a flight")),
            ("t2e".into(), final_eval(None, "book a flight")),
            ("t2o".into(), final_eval(Some(1.0), "book a flight")),
            ("l1".into(), final_eval(Some(0.8), "book a flight")),
        ]);

        let res =
            evaluate_trajectory(Some(&StaticBackend), "p1", &spans, &evals).await.unwrap();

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
