//! Judging one trace with a judge that the test plays.

use std::{
    sync::Mutex,
    time::{SystemTime, UNIX_EPOCH},
};

use evals::{
    ChoiceAnswer, ChoiceQuestion, DecisionBackend, DecisionError, EvalMatrixRow, Judged, Next,
    ProjectChecks, Unanswered, jev::BoxFuture, judge_trace, span::NOT_ASKED, trace::ROOT_WAIT,
};
use serde_json::{Value, json};
use trace_types::{ScoreRecord, SpanRecord, SpanUsage};

/// Says yes to everything, and nothing about one expectation.
#[derive(Default)]
struct Judge {
    asked: Mutex<Vec<Value>>,
    silent_about: &'static str,
    error: &'static str,
}

impl Judge {
    /// The expectations it was asked about since the last call.
    fn questions(&self) -> Vec<String> {
        let asked = std::mem::take(&mut *self.asked.lock().unwrap());
        let mut asked: Vec<String> =
            asked.iter().map(|state| state["expectation"].as_str().unwrap().into()).collect();
        asked.sort();
        asked
    }
}

impl DecisionBackend for Judge {
    fn decide<'a>(
        &'a self,
        _: &'a str,
        _: &'a str,
        _: &'a str,
        state: &'a Value,
        _: &'a ChoiceQuestion,
    ) -> BoxFuture<'a, Result<ChoiceAnswer, DecisionError>> {
        self.asked.lock().unwrap().push(state.clone());
        let silent = state["expectation"] == self.silent_about;
        Box::pin(async move {
            if silent {
                return Err(DecisionError::retryable(self.error));
            }
            let shares = [("yes", 1.0), ("partial", 0.0), ("no", 0.0)];
            Ok(ChoiceAnswer {
                kind: "choice".into(),
                choice: "yes".into(),
                probabilities: shares.map(|(label, share)| (label.into(), share)).into(),
                confidence: 1.0,
            })
        })
    }

    fn explain<'a>(&'a self, _: &'a str) -> BoxFuture<'a, Result<String, String>> {
        Box::pin(async { Ok("because".into()) })
    }
}

const HELPS: &str = "It helps.";
const POLITE: &str = "It is polite.";
/// What the judge is asked about a trace with more than one span.
const PATH: &str = "Each step moves toward the intent, no step is unnecessary or out of order, and the agent recovers sensibly from errors.";
const NOTHING: [&str; 0] = [];

fn now_ms() -> i64 {
    SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_millis() as i64
}

fn span(id: &str, parent: Option<&str>, at: i64, attributes: Value) -> SpanRecord {
    SpanRecord {
        span_id: id.into(),
        trace_id: "t1".into(),
        parent_span_id: parent.map(Into::into),
        name: "step".into(),
        kind: 1,
        start_time_ns: 1_000 + at,
        end_time_ns: 2_000 + at,
        duration_ns: 1_000,
        status_code: 1,
        status_message: String::new(),
        service_name: "agent".into(),
        resource_attrs: json!({ "overmind.capability.id": "cap" }),
        scope_name: String::new(),
        scope_version: String::new(),
        usage: SpanUsage::default(),
        attributes,
        events: json!([]),
        links: json!([]),
        received_at_ms: now_ms(),
    }
}

fn root(output: &str) -> SpanRecord {
    let attributes = json!({
        "overmind.span.type": "workflow", "overmind.input": "book a flight",
        "overmind.output": output, "overmind.reference_trajectory": ["search"],
    });
    span("root", None, 0, attributes)
}

fn tool(id: &str, at: i64) -> SpanRecord {
    let attributes = json!({
        "overmind.span.type": "tool", "tool.name": "search", "overmind.input": id,
        "overmind.output": "{\"flights\": 2}",
    });
    span(id, Some("root"), at, attributes)
}

fn expects(name: &str, expectation: &str) -> EvalMatrixRow {
    EvalMatrixRow::llm(name, expectation)
}

fn valid_json() -> EvalMatrixRow {
    EvalMatrixRow::deterministic("output_is_valid_json")
}

fn checks(rows: Vec<EvalMatrixRow>) -> ProjectChecks {
    ProjectChecks { project_id: "p1".into(), rows, ..ProjectChecks::default() }
}

/// Attempts that follow each other until nothing is left to ask. Each gets what the one before
/// left, as it is stored. Returns the new records and the number of attempts.
async fn judge(
    backend: &Judge,
    checks: &ProjectChecks,
    spans: &[SpanRecord],
    earlier: &mut Vec<ScoreRecord>,
) -> (Vec<ScoreRecord>, u32) {
    let known = earlier.len();
    let (mut attempts, mut left) = (1, Unanswered::default());
    loop {
        let Judged { records, next } = judge_trace(backend, checks, spans, earlier, left, false).await;
        earlier.extend(records);
        let Next::Ask(unanswered) = next else {
            assert_eq!(next, Next::Finished);
            return (earlier[known..].to_vec(), attempts);
        };
        left = serde_json::from_value(serde_json::to_value(unanswered).unwrap()).unwrap();
        attempts += 1;
    }
}

fn ids(records: &[ScoreRecord]) -> Vec<Option<&str>> {
    records.iter().map(|record| record.span_id.as_deref()).collect()
}

#[tokio::test]
async fn a_trace_gets_a_score_for_each_span_and_one_as_a_whole() {
    let (backend, mut earlier) = (Judge::default(), Vec::new());
    let checks = checks(vec![expects("helpful", HELPS), valid_json()]);
    let spans = [root("{\"status\": \"booked\"}"), tool("s1", 1)];
    let (records, _) = judge(&backend, &checks, &spans, &mut earlier).await;

    assert_eq!(ids(&records), [Some("root"), Some("s1"), None]);
    let [root_score, tool_score, whole] = &records[..] else { panic!("{records:?}") };
    assert_eq!((root_score.score, root_score.is_root), (Some(1.0), true));
    let helpful = json!({
        "type": "llm", "expectation": HELPS, "score": 1.0, "verdict": "yes", "reason": "",
        "error": "",
    });
    assert_eq!(root_score.metrics["helpful"], helpful);
    // An expectation of the whole answer says nothing about a tool.
    assert_eq!(tool_score.checks().collect::<Vec<_>>(), [("output_is_valid_json", 1.0)]);
    let names: Vec<_> = whole.metrics.as_object().unwrap().keys().collect();
    assert_eq!(names, ["efficiency", "outcome", "path_judge", "reference", "weakest_step"]);
    assert_eq!((whole.score, whole.passed, whole.span_count), (Some(1.0), Some(true), Some(2)));
    for record in &records {
        assert_eq!((record.start_ns, record.capability_id.as_deref()), (1_000, Some("cap")));
        assert_eq!(record.reason, "");
    }
    assert_eq!(backend.questions(), [PATH, HELPS]);

    assert_eq!(judge(&backend, &checks, &spans, &mut earlier).await.0, []);
    assert_eq!(backend.questions(), NOTHING);
}

#[tokio::test]
async fn only_what_is_new_or_changed_is_judged_again() {
    let (backend, mut earlier) = (Judge::default(), Vec::new());
    let checks = checks(vec![expects("helpful", HELPS), valid_json()]);
    let mut imported = tool("s1", 1);
    imported.attributes["connector.incomplete_ancestry"] = true.into();
    let mut spans = vec![root("yes"), imported];
    judge(&backend, &checks, &spans, &mut earlier).await;
    backend.questions();

    spans.push(tool("s2", 2));
    let (grown, _) = judge(&backend, &checks, &spans, &mut earlier).await;
    assert_eq!((ids(&grown), grown[1].span_count), (vec![Some("s2"), None], Some(3)));
    assert_eq!(backend.questions(), [PATH]);

    // The connector found the ancestry that the span lacked.
    spans[1].attributes.as_object_mut().unwrap().remove("connector.incomplete_ancestry");
    let (repaired, _) = judge(&backend, &checks, &spans, &mut earlier).await;
    assert_eq!(ids(&repaired), [Some("s1"), None]);
    backend.questions();

    spans[0].attributes["overmind.output"] = "no".into();
    let (changed, _) = judge(&backend, &checks, &spans, &mut earlier).await;
    assert_eq!(ids(&changed), [Some("root"), None]);
    assert_eq!(backend.questions(), [PATH, HELPS]);
}

#[tokio::test]
async fn scores_from_before_fingerprints_stay_until_the_trace_grows() {
    let (backend, mut earlier) = (Judge::default(), Vec::new());
    let checks = checks(vec![expects("helpful", HELPS)]);
    let mut spans = vec![root("yes"), tool("s1", 1)];
    judge(&backend, &checks, &spans, &mut earlier).await;
    earlier.iter_mut().for_each(|score| score.fingerprint.clear());
    // That release also kept a row for a span that no check applied to.
    let unchecked =
        ScoreRecord { span_id: Some("s1".into()), metrics: json!({}), ..ScoreRecord::default() };
    earlier.insert(1, unchecked);
    backend.questions();

    assert_eq!(judge(&backend, &checks, &spans, &mut earlier).await.0, []);
    assert_eq!(backend.questions(), NOTHING);
    spans.push(tool("s2", 2));
    let (grown, _) = judge(&backend, &checks, &spans, &mut earlier).await;
    assert_eq!(ids(&grown), [None]);
    assert_eq!(backend.questions(), [PATH]);
}

#[tokio::test]
async fn a_silent_judge_is_asked_three_times_and_its_answers_stay() {
    let backend =
        Judge { silent_about: POLITE, error: "provider_timeout", ..Judge::default() };
    let checks = checks(vec![expects("helpful", HELPS), expects("polite", POLITE)]);
    let short = json!({ "overmind.output": "yes", "overmind.expect": "It is short." });
    let spans = [root("yes"), span("s1", Some("root"), 1, short)];
    let mut earlier = Vec::new();
    let (records, attempts) = judge(&backend, &checks, &spans, &mut earlier).await;

    // The other span did not wait for the root.
    assert_eq!((attempts, ids(&records)), (3, vec![Some("s1"), Some("root"), None]));
    assert_eq!(backend.questions(), [PATH, HELPS, POLITE, POLITE, POLITE, "It is short."]);
    assert_eq!((records[1].score, records[1].reason.as_str()), (Some(1.0), ""));
    assert_eq!(records[1].metrics["polite"]["error"], "scoring failed after 3 attempts");

    // It is final: another export of the same trace asks nothing again.
    assert_eq!(judge(&backend, &checks, &spans, &mut earlier).await.0, []);
    assert_eq!(backend.questions(), NOTHING);
}

#[tokio::test]
async fn the_path_of_a_trace_is_tried_three_times_too() {
    let backend = Judge { silent_about: PATH, error: "provider_http_500", ..Judge::default() };
    let (checks, spans) = (checks(vec![expects("helpful", HELPS)]), [root("yes"), tool("s1", 1)]);
    let (records, attempts) = judge(&backend, &checks, &spans, &mut Vec::new()).await;
    assert_eq!(attempts, 3);
    assert_eq!(backend.questions(), [PATH, PATH, PATH, HELPS]);
    let whole = records.last().unwrap();
    assert_eq!((whole.score, whole.reason.as_str()), (Some(1.0), ""));
    assert_eq!(whole.metrics["path_judge"]["error"], "scoring failed after 3 attempts");
}

#[tokio::test]
async fn an_attempt_counts_only_when_the_judge_was_asked() {
    let checks = checks(vec![expects("helpful", HELPS), expects("polite", POLITE)]);
    for (silent_about, spans) in
        [(POLITE, vec![root("yes")]), (PATH, vec![root("yes"), tool("s1", 1)])]
    {
        let backend = Judge { silent_about, error: NOT_ASKED, ..Judge::default() };
        let (mut left, mut earlier) = (Unanswered::default(), Vec::new());
        for _ in 0..5 {
            let judged = judge_trace(&backend, &checks, &spans, &earlier, left, false).await;
            earlier.extend(judged.records);
            let Next::Ask(unanswered) = judged.next else { panic!("{:?}", judged.next) };
            assert_eq!(unanswered.attempts(), 0);
            left = unanswered;
        }
        let helps = backend.questions().iter().filter(|asked| *asked == HELPS).count();
        assert_eq!(helps, 1, "an answer is kept over attempts that do not count");
    }
}

#[tokio::test]
async fn a_trace_without_a_score_says_why() {
    let divides = EvalMatrixRow {
        source: "def evaluate(span): return 1 / 0".into(),
        ..EvalMatrixRow::deterministic("own script")
    };
    let on_tools = EvalMatrixRow { span_type: "tool_call".into(), ..valid_json() };
    let both = || vec![root("text"), tool("s1", 1)];
    let cases = [
        (vec![], both(), "No enabled check applies to this trace."),
        (vec![on_tools], both(), "No enabled check applies to the root span."),
        (vec![valid_json()], vec![root("text")], "Every check abstained."),
        (
            vec![divides],
            vec![root("text")],
            "No check gave a score: ZeroDivisionError: division by zero.",
        ),
        (
            vec![expects("polite", POLITE)],
            both(),
            "The judge did not answer after 3 attempts: provider_timeout.",
        ),
    ];
    for (rows, spans, reason) in cases {
        let backend =
            Judge { silent_about: POLITE, error: "provider_timeout", ..Judge::default() };
        let (unchecked, checks) = (rows.is_empty(), checks(rows));
        let (records, _) = judge(&backend, &checks, &spans, &mut Vec::new()).await;
        let whole = records.last().unwrap();
        assert_eq!((whole.span_id.as_deref(), whole.score), (None, None));
        assert_eq!(whole.reason, reason);
        if unchecked {
            assert_eq!((records.len(), backend.questions().len()), (1, 0), "nothing is paid for");
        }
    }
}

#[tokio::test]
async fn a_trace_waits_ten_minutes_for_its_root() {
    let backend = Judge::default();
    let checks = checks(vec![expects("helpful", HELPS), valid_json()]);
    let mut spans = vec![tool("s1", 1), tool("s2", 2)];
    let judged = judge_trace(&backend, &checks, &spans, &[], Unanswered::default(), false).await;
    assert_eq!(ids(&judged.records), [Some("s1"), Some("s2")]);
    let Next::AwaitRoot(wait) = judged.next else { panic!("{:?}", judged.next) };
    assert!(wait <= ROOT_WAIT && wait.as_secs() > 590, "{wait:?}");

    let mut earlier = judged.records;
    let long_ago = now_ms() - ROOT_WAIT.as_millis() as i64;
    spans.iter_mut().for_each(|span| span.received_at_ms = long_ago);
    let (records, _) = judge(&backend, &checks, &spans, &mut earlier).await;
    assert_eq!((ids(&records), &*records[0].reason), (vec![None], "The trace has no root span."));
    assert_eq!(judge(&backend, &checks, &spans, &mut earlier).await.0, []);

    // It comes after all, and later a second one.
    spans.insert(0, root("yes"));
    let (records, _) = judge(&backend, &checks, &spans, &mut earlier).await;
    assert_eq!(ids(&records), [Some("root"), None]);
    assert_eq!((records[1].score, &*records[1].reason), (Some(1.0), ""));
    spans.push(span("root-2", None, 9, json!({ "overmind.output": "yes" })));
    spans.iter_mut().for_each(|span| span.received_at_ms = long_ago);
    let (records, _) = judge(&backend, &checks, &spans, &mut earlier).await;
    assert_eq!(ids(&records), [Some("root-2"), None]);
    assert_eq!(records[1].reason, "The trace has 2 root spans.");
}

#[tokio::test]
async fn a_capability_says_what_a_span_was_meant_to_do() {
    let backend = Judge::default();
    let checks = ProjectChecks {
        capability_descriptions: [("cap".into(), "Books flights.".into())].into(),
        ..checks(vec![expects("helpful", HELPS)])
    };
    let bare = span("root", None, 0, json!({ "overmind.output": "yes" }));
    for (root, intent) in [(bare, "Books flights."), (root("yes"), "book a flight")] {
        judge(&backend, &checks, &[root], &mut Vec::new()).await;
        let asked = std::mem::take(&mut *backend.asked.lock().unwrap());
        assert_eq!(asked[0]["intent"], intent);
    }
}
