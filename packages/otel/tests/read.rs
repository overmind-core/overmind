//! The RPCs that read telemetry, over a store in a real Postgres, given by `DATABASE_URL`.

mod common;

use std::{io::Read, sync::Arc, time::Duration};

use axum::{
    Extension, Router,
    body::{Body, to_bytes},
    http::{Request, StatusCode},
};
use buffa::Message;
use common::{lake, load, span};
use controlplane::Inbox;
use flate2::read::GzDecoder;
use otel::{
    Batch, pb,
    service::{ProjectId, TraceServer},
};
use serde_json::{Value, json};
use sqlx::PgPool;
use tokio::task::JoinSet;
use tower::ServiceExt;
use trace_types::{LogEntry, MetricPoint, ScoreRecord, SpanRecord};
use uuid::Uuid;

/// The service, as the server mounts it for a request that may use one project.
struct Api {
    app: Router,
    project: Uuid,
    pool: PgPool,
}

fn service(pool: &PgPool) -> Router {
    let server = TraceServer::new(lake().clone(), pool.clone());
    let service = connectrpc::Router::new().add_service(Arc::new(server)).into_axum_service();
    Router::new().fallback_service(service)
}

impl Api {
    fn new() -> Self {
        let pool = PgPool::connect_lazy(&std::env::var("DATABASE_URL").unwrap()).unwrap();
        let project = Uuid::new_v4();
        Self { app: service(&pool).layer(Extension(ProjectId(project))), project, pool }
    }

    fn load(&self, spans: impl IntoIterator<Item = SpanRecord>) {
        self.load_scored(spans, []);
    }

    fn load_scored(
        &self,
        spans: impl IntoIterator<Item = SpanRecord>,
        scores: impl IntoIterator<Item = ScoreRecord>,
    ) {
        load(lake(), &Batch {
            spans: spans.into_iter().map(|span| (self.project, span)).collect(),
            scores: scores.into_iter().map(|score| (self.project, score)).collect(),
            ..Batch::default()
        });
    }

    async fn post(&self, method: &str, codec: &str, body: Vec<u8>) -> (StatusCode, Vec<u8>) {
        post(&self.app, method, codec, body).await
    }

    async fn call(&self, method: &str, request: Value) -> Value {
        let (status, answer) = self.post(method, "json", request.to_string().into()).await;
        let answer: Value = serde_json::from_slice(&answer).unwrap();
        assert_eq!(status, StatusCode::OK, "{method} {request}: {answer}");
        answer
    }

    /// The code of the refusal.
    async fn refused(&self, method: &str, request: Value) -> String {
        let (status, answer) = self.post(method, "json", request.to_string().into()).await;
        assert!(!status.is_success(), "{method} {request}");
        serde_json::from_slice::<Value>(&answer).unwrap()["code"].as_str().unwrap().into()
    }
}

async fn post(app: &Router, method: &str, codec: &str, body: Vec<u8>) -> (StatusCode, Vec<u8>) {
    let request = Request::post(format!("/api.v1.TraceService/{method}"))
        .header("content-type", format!("application/{codec}"))
        .body(Body::from(body))
        .unwrap();
    let response = app.clone().oneshot(request).await.unwrap();
    let status = response.status();
    (status, to_bytes(response.into_body(), usize::MAX).await.unwrap().to_vec())
}

/// One field of each item of a list, or nothing when the answer leaves the empty list out.
fn each<'a>(answer: &'a Value, list: &str, field: &str) -> Vec<&'a str> {
    let items = answer[list].as_array().map(Vec::as_slice).unwrap_or_default();
    items.iter().map(|item| item.pointer(field).and_then(Value::as_str).unwrap_or("")).collect()
}

/// Trace `a` has a root and two calls of a model. Trace `b` still runs: its root has not arrived,
/// so its earliest span stands for it.
fn two_traces() -> [SpanRecord; 5] {
    let mut spans = [
        span("a", "a1", None, 1_000, json!({})),
        span("a", "a2", Some("a1"), 2_000, json!({
            "gen_ai.request.model": "model-a", "gen_ai.usage.total_tokens": 15,
            "overmind.capability.id": "answer", "gen_ai.conversation.id": "c1"
        })),
        span("a", "a3", Some("a1"), 3_000, json!({
            "gen_ai.request.model": "model-b", "gen_ai.usage.total_tokens": 7, "overmind.cost": 0.01
        })),
        span("b", "b1", Some("gone"), 5_000, json!({ "gen_ai.tool.name": "search" })),
        span("b", "b2", Some("gone"), 6_000, json!({})),
    ];
    spans[3].status_code = 2;
    spans[3].name = "Look up".into();
    for (at, span) in spans.iter_mut().enumerate() {
        span.received_at_ms = 100 + at as i64;
    }
    spans
}

#[tokio::test]
async fn a_list_shows_each_trace_once_by_its_head_with_the_totals_of_all_its_spans() {
    let api = Api::new();
    api.load(two_traces());
    let list = api.call("ListTraces", json!({})).await;
    assert_eq!(each(&list, "rows", "/span/spanId"), ["b1", "a1"]);
    assert_eq!([&list["totalCount"], &list["traceCount"]], ["2", "2"]);
    let usage = json!({ "totalTokens": "22", "totalCost": 0.01, "model": "model-a" });
    assert_eq!(list["rows"][1]["usage"], usage);
    // What no span reported stays unknown.
    assert_eq!(list["rows"][0]["usage"], json!({}));

    let first = api.call("ListTraces", json!({ "pageSize": 1 })).await;
    assert_eq!((each(&first, "rows", "/span/spanId"), &first["nextPageToken"]), (vec!["b1"], &json!("1")));
    let last = api.call("ListTraces", json!({ "pageSize": 1, "pageToken": "1" })).await;
    assert_eq!(each(&last, "rows", "/span/spanId"), ["a1"]);
    assert_eq!((last.get("nextPageToken"), &last["totalCount"]), (None, &json!("2")));
}

/// ListTraces answers with these spans, and ListTraceIds with their traces in the same order.
async fn shows(api: &Api, mut request: Value, expected: &[&str]) {
    let list = api.call("ListTraces", request.clone()).await;
    assert_eq!(each(&list, "rows", "/span/spanId"), expected, "{request}");
    let mut traces: Vec<&str> = Vec::new();
    for id in each(&list, "rows", "/span/traceId") {
        if !traces.contains(&id) {
            traces.push(id);
        }
    }
    let count = |key: &str| list[key].as_str().unwrap_or("0").parse::<usize>().unwrap();
    assert_eq!((count("totalCount"), count("traceCount")), (expected.len(), traces.len()));

    // With an order, one to a page: the next page starts after the value of the last trace.
    if request.get("orderBy").is_some() {
        request["pageSize"] = json!(1);
    }
    let mut paged = Vec::new();
    loop {
        let page = api.call("ListTraceIds", request.clone()).await;
        paged.extend(page["traceIds"].as_array().into_iter().flatten().cloned());
        let Some(token) = page.get("nextPageToken") else { break };
        request["pageToken"] = token.clone();
    }
    assert_eq!(paged, traces, "{request}");
}

#[tokio::test]
async fn filters_and_orders_match_what_a_row_shows() {
    type Spans = &'static [&'static str];
    let api = Arc::new(Api::new());
    api.load(two_traces());
    let (all, only_a): (Spans, Spans) = (&["b2", "b1", "a3", "a2", "a1"], &["a3", "a2", "a1"]);
    let cases: Vec<(Value, Spans, Spans)> = vec![
        (json!({}), &["b1", "a1"], all),
        (json!({ "traceId": "a" }), &["a1"], only_a),
        (json!({ "traceId": "unknown" }), &[], &[]),
        (json!({ "traceIds": ["a", "unknown"] }), &["a1"], only_a),
        (json!({ "excludeTraceIds": ["b", "unknown"] }), &["a1"], only_a),
        (json!({ "spanId": "a1" }), &["a1"], &["a1"]),
        (json!({ "nameContains": "LOOK" }), &["b1"], &["b1"]),
        (json!({ "serviceNames": ["agent", "other"] }), &["b1", "a1"], all),
        (json!({ "serviceNames": ["other"] }), &[], &[]),
        (json!({ "statusCode": 2 }), &["b1"], &["b1"]),
        (json!({ "hasError": false }), &["a1"], &["b2", "a3", "a2", "a1"]),
        (json!({ "startTimeNsGte": "2000", "startTimeNsLte": "5000" }), &["b1"], &["b1", "a3", "a2"]),
        (json!({ "receivedAtMsGte": "101", "receivedAtMsLte": "103" }), &["b1"], &["b1", "a3", "a2"]),
        (json!({ "durationNsGte": "1001" }), &[], &[]),
        (json!({ "durationNsLte": "1000" }), &["b1", "a1"], all),
        (json!({ "spanKind": 1 }), &["b1", "a1"], all),
        (json!({ "spanType": "tool_call" }), &["b1"], &["b1"]),
        (json!({ "unboundOnly": true }), &["b1", "a1"], &["b2", "b1", "a3", "a1"]),
        (json!({ "unboundOnly": false }), &[], &["a2"]),
        // A trace counts with its totals and a span with its own. An unreported total is 0.
        (json!({ "totalTokensGte": "8" }), &["a1"], &["a2"]),
        (json!({ "totalTokensLte": "7" }), &["b1"], &["b2", "b1", "a3", "a1"]),
        (json!({ "totalCostGte": 0.01 }), &["a1"], &["a3"]),
        (json!({ "totalCostLte": 0.001 }), &["b1"], &["b2", "b1", "a2", "a1"]),
        // Any span of a trace answers for it.
        (json!({ "capabilityId": "answer" }), &["a1"], &["a2"]),
        (json!({ "conversationId": "c1" }), &["a1"], &["a2"]),
        (json!({ "model": "model-b" }), &["a1"], only_a),
        (json!({ "hasModel": false }), &["b1"], &["b2", "b1"]),
        (json!({ "hasFailure": true }), &["b1"], &["b2", "b1"]),
        (json!({ "hasFailure": false }), &["a1"], only_a),
        (json!({ "lastReceivedMsGte": "104" }), &["b1"], &["b2", "b1"]),
        (json!({ "lastReceivedMsLt": "104" }), &["a1"], only_a),
        (json!({ "model": "model-b", "startTimeNsGte": "2500" }), &[], &["a3"]),
        // An unknown value comes last in both directions.
        (json!({ "orderBy": "ORDER_FIELD_TOTAL_TOKENS" }), &["a1", "b1"], &["a2", "a3", "b2", "b1", "a1"]),
        (json!({ "orderBy": "ORDER_FIELD_TOTAL_TOKENS", "ascending": true }), &["a1", "b1"], &["a3", "a2", "a1", "b1", "b2"]),
        (json!({ "orderBy": "ORDER_FIELD_TOTAL_COST" }), &["a1", "b1"], &["a3", "b2", "b1", "a2", "a1"]),
        (json!({ "orderBy": "ORDER_FIELD_MODEL" }), &["a1", "b1"], &["a3", "a2", "b2", "b1", "a1"]),
        (json!({ "orderBy": "ORDER_FIELD_NAME", "ascending": true }), &["b1", "a1"], &["b1", "a1", "a2", "a3", "b2"]),
        (json!({ "orderBy": "ORDER_FIELD_STATUS_CODE" }), &["b1", "a1"], &["b1", "b2", "a3", "a2", "a1"]),
    ];
    let mut checks = JoinSet::new();
    for (filter, traces, spans) in cases {
        for (all_spans, expected) in [(false, traces), (true, spans)] {
            let (api, mut request) = (Arc::clone(&api), filter.clone());
            request["allSpans"] = json!(all_spans);
            checks.spawn(async move { shows(&api, request, expected).await });
        }
    }
    while let Some(checked) = checks.join_next().await {
        checked.unwrap();
    }
    for request in [json!({ "pageSize": 501 }), json!({ "pageToken": "x" }), json!({ "pageToken": "-1" })] {
        assert_eq!(api.refused("ListTraces", request).await, "invalid_argument");
    }
    for request in [json!({ "pageSize": 100_001 }), json!({ "pageToken": "7" })] {
        assert_eq!(api.refused("ListTraceIds", request).await, "invalid_argument");
    }
}

#[tokio::test]
async fn whole_spans_come_in_the_order_of_their_ids_and_only_of_the_named_project() {
    let (api, other) = (Api::new(), Api::new());
    api.load(two_traces());
    other.load(two_traces());
    let traces = api.call("ReadSpans", json!({ "traceIds": ["b", "unknown", "a"] })).await;
    assert_eq!(each(&traces, "spans", "/spanId"), ["b1", "b2", "a1", "a2", "a3"]);
    assert_eq!(traces["idsRead"], 3);
    let spans = api.call("ReadSpans", json!({ "spanIds": ["a3", "unknown", "a1"] })).await;
    assert_eq!(each(&spans, "spans", "/spanId"), ["a3", "a1"]);
    assert_eq!(spans["idsRead"], 3);

    let many = vec!["1"; 501];
    for request in [json!({}), json!({ "traceIds": ["a"], "spanIds": ["b"] }), json!({ "spanIds": many })] {
        assert_eq!(api.refused("ReadSpans", request).await, "invalid_argument");
    }
    let nobody = service(&api.pool);
    let (status, _) = post(&nobody, "ReadSpans", "json", br#"{"traceIds":["a"]}"#.to_vec()).await;
    assert_eq!(status, StatusCode::FORBIDDEN);
}

/// The same value with every number as protobuf has it.
fn as_doubles(value: Value) -> Value {
    match value {
        Value::Number(number) => json!(number.as_f64()),
        Value::Array(items) => items.into_iter().map(as_doubles).collect(),
        Value::Object(fields) => {
            fields.into_iter().map(|(name, value)| (name, as_doubles(value))).collect()
        }
        other => other,
    }
}

#[tokio::test]
async fn whole_spans_are_the_same_in_json_as_in_protobuf() {
    let api = Api::new();
    let mut awkward = span("t", "s1", None, 1_700_000_000_000_000_001, json!({
        "text": "é \"quoted\" \\ \n\u{1} \u{2028} 🦀 </script>", "empty": "", "none": null,
        "nested": { "none": [null, { "none": null }], "empty": {}, "list": [] },
        "large": 9_007_199_254_740_993_i64, "larger": u64::MAX, "small": -1.5e-9, "whole": 2.0,
        "": "no name", "$text": [1, 2], "yes": true,
    }));
    awkward.name = "naïve \"name\"\n".into();
    awkward.status_code = 2;
    awkward.status_message = "ü\"\n".repeat(1_000);
    awkward.resource_attrs = json!({ "service.name": "agent" });
    awkward.scope_name = "scope".into();
    awkward.events = json!([{ "name": "exception", "attributes": { "at": 1 } }, {}]);
    awkward.links = json!([{ "trace_id": "t0", "attributes": {} }]);
    awkward.received_at_ms = 1_700_000_000_120;
    let mut bare = span("t", "s2", Some("s1"), 1_700_000_000_000_000_002, json!({}));
    (bare.name, bare.service_name) = (String::new(), String::new());
    (bare.kind, bare.status_code, bare.duration_ns) = (0, 0, 0);
    api.load_scored([awkward, bare], [ScoreRecord {
        trace_id: "t".into(),
        span_id: Some("s1".into()),
        start_ns: 1_700_000_000_000_000_001,
        score: Some(0.5),
        metrics: json!({ "polite": { "score": 0.5, "reason": "\"fine\"" } }),
        created_at_ms: 5,
        ..ScoreRecord::default()
    }]);

    for request in [
        pb::ReadSpansRequest { trace_ids: vec!["t".into()], ..Default::default() },
        pb::ReadSpansRequest { span_ids: vec!["s2".into(), "s1".into()], ..Default::default() },
        pb::ReadSpansRequest { span_ids: vec!["unknown".into()], ..Default::default() },
    ] {
        let as_json = serde_json::to_vec(&request).unwrap();
        let (_, answer) = api.post("ReadSpans", "json", as_json).await;
        let (_, message) = api.post("ReadSpans", "proto", request.encode_to_vec()).await;
        let message = pb::ReadSpansResponse::decode_from_slice(&message).unwrap();
        let generic = serde_json::to_value(&message).unwrap();
        let direct: Value = serde_json::from_slice(&answer).unwrap();
        assert_eq!(as_doubles(direct.clone()), as_doubles(generic));
        if !request.trace_ids.is_empty() {
            assert_eq!(direct["spans"].as_array().unwrap().len(), 2);
            // Protobuf has only doubles. JSON keeps the number that was sent.
            let attributes = &direct["spans"][0]["attributes"];
            assert_eq!(attributes["large"], 9_007_199_254_740_993_i64);
            assert_eq!(attributes["larger"], u64::MAX);
        }
    }
}

#[tokio::test]
async fn an_answer_stops_growing_at_16_mb_and_says_how_far_it_got() {
    let api = Api::new();
    let mib = |trace: &str, id: &str, count: usize| {
        span(trace, id, None, 1_000, json!({ "overmind.input": "x".repeat(count << 20) }))
    };
    api.load([mib("a", "1", 5), mib("a", "2", 5), mib("b", "3", 5), mib("c", "4", 5), mib("d", "5", 20)]);
    let mut wanted = vec!["a", "b", "c", "d", "unknown"];
    let mut answers = Vec::new();
    while !wanted.is_empty() {
        let answer = api.call("ReadSpans", json!({ "traceIds": wanted })).await;
        let covered = answer["idsRead"].as_u64().unwrap() as usize;
        answers.push((covered, each(&answer, "spans", "/spanId").len()));
        wanted.drain(..covered);
    }
    assert_eq!(answers, [(2, 3), (1, 1), (2, 1)]);
}

const UNSCORED_EARLY: &str = "Received before scoring covered every trace.";

#[tokio::test]
async fn the_latest_score_of_a_span_and_of_a_trace_counts() {
    let api = Api::new();
    let score = |trace: &str, span: Option<&str>, score: Option<f64>, at: i64| ScoreRecord {
        trace_id: trace.into(),
        span_id: span.map(Into::into),
        start_ns: if trace == "a" { 1_000 } else { 5_000 },
        score,
        reason: if score.is_none() { "The judge gave no verdict.".into() } else { String::new() },
        span_count: span.is_none().then_some(3),
        created_at_ms: at,
        ..ScoreRecord::default()
    };
    api.load_scored(two_traces(), [
        score("a", Some("a1"), Some(0.1), 1),
        score("a", None, Some(1.0), 3),
        score("b", Some("b1"), None, 4),
        score("a", Some("a1"), Some(0.9), 5),
    ]);
    let found = |answer: Value| -> Vec<Value> {
        let fields = |s: &Value| json!([s["sourceType"], s["sourceId"], s["score"], s["reason"], s["spanCount"]]);
        answer["scores"].as_array().into_iter().flatten().map(fields).collect()
    };
    let whole = json!(["trajectory", "a", 1.0, null, 3]);
    let first = json!(["span", "a1", 0.9, null, null]);
    let failed = json!(["span", "b1", null, "The judge gave no verdict.", null]);
    let both = json!({ "traceIds": ["a", "b"] });
    let stored = [whole, failed, first.clone()];
    assert_eq!(found(api.call("ReadSpans", both.clone()).await), stored);
    // The second trace has the score of a span only.
    let listed = found(api.call("ListTraceScores", both).await);
    assert_eq!(listed[..3], stored);
    assert_eq!(listed[3], json!(["trajectory", "b", null, UNSCORED_EARLY, null]));
    let one = api.call("ListTraceScores", json!({ "traceId": "a", "spanId": "a1" })).await;
    assert_eq!(found(one), [first]);
    // That one span has no score says nothing about the trace.
    let none = api.call("ListTraceScores", json!({ "traceId": "a", "spanId": "a2" })).await;
    assert_eq!(none, json!({}));
    assert_eq!(api.refused("ListTraceScores", json!({})).await, "invalid_argument");
}

#[tokio::test]
async fn a_trace_without_a_score_says_why() {
    const DAY: i64 = 24 * 60 * 60 * 1_000;
    let api = Api::new();
    let arrived_after = |trace: &str, days: i64| {
        let mut span = span(trace, trace, None, 1_000_000 * DAY, json!({}));
        span.received_at_ms = (1 + days) * DAY + 1;
        span
    };
    // Its score and its work can both be missing for a moment.
    let now_ms = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap().as_millis();
    let mut new = span("new", "new", None, now_ms as i64 * 1_000_000, json!({}));
    new.received_at_ms = now_ms as i64;
    let early = arrived_after("early", 6);
    api.load([arrived_after("queued", 8), arrived_after("old", 8), early, new]);
    sqlx::query("INSERT INTO overbae_tracework (kind, project_id, key, due_at) VALUES ('score', $1, 'queued', now())")
        .bind(api.project)
        .execute(&api.pool)
        .await
        .unwrap();
    for (trace, reason) in [
        ("queued", "Waiting to be scored."),
        ("old", "Older than 7 days when it arrived."),
        ("early", UNSCORED_EARLY),
        ("new", "Waiting to be scored."),
    ] {
        let expected = json!([{ "sourceType": "trajectory", "sourceId": trace, "traceId": trace, "reason": reason }]);
        for (method, request) in [
            ("ListTraceScores", json!({ "traceId": trace })),
            ("ReadSpans", json!({ "traceIds": [trace] })),
        ] {
            assert_eq!(api.call(method, request).await["scores"], expected, "{method}");
        }
    }
    let several = json!({ "traceIds": ["queued", "old", "early", "unknown"] });
    let listed = api.call("ListTraceScores", several.clone()).await;
    let mut said = each(&listed, "scores", "/traceId");
    said.sort_unstable();
    assert_eq!(said, ["early", "old", "queued"]);
    // Whoever reads the spans of several traces gets scores only.
    assert_eq!(api.call("ReadSpans", several).await.get("scores"), None);
    sqlx::query("DELETE FROM overbae_tracework WHERE project_id = $1")
        .bind(api.project)
        .execute(&api.pool)
        .await
        .unwrap();
}

#[tokio::test]
async fn a_session_is_the_traces_that_share_a_conversation() {
    let (api, other) = (Api::new(), Api::new());
    let step = |trace: &str, id: &str, parent: Option<&str>, at: i64, attributes: Value| {
        let mut span = span(trace, id, parent, at, attributes);
        span.end_time_ns = at + 100;
        span
    };
    let usage = json!({
        "gen_ai.usage.total_tokens": 10, "gen_ai.usage.cache_read.input_tokens": 4,
        "overmind.cost": 0.01, "gen_ai.request.model": "model-a", "gen_ai.conversation.id": "Shared"
    });
    let shared = [
        step("t1", "r1", None, 1_000, json!({ "gen_ai.conversation.id": "Shared", "overmind.capability.id": "one" })),
        step("t1", "c1", Some("r1"), 1_500, usage.clone()),
        step("t2", "r2", None, 2_000, json!({ "gen_ai.conversation.id": "Shared" })),
        step("t2", "c2", Some("r2"), 2_500, usage),
    ];
    other.load(shared.clone());
    let spans = shared.into_iter().chain([
        // Only a child names the conversation. The whole trace belongs to it.
        step("t3", "r3", None, 5_000, json!({ "overmind.capability.id": "two" })),
        step("t3", "c3", Some("r3"), 9_000, json!({ "gen_ai.conversation.id": "deep" })),
        step("t4", "r4", None, 7_000, json!({ "conversation.id": "quiet" })),
        step("t5", "r5", None, 8_000, json!({})),
    ]);
    let score = |trace: &str, span: Option<&str>, score: f64, at: i64| ScoreRecord {
        trace_id: trace.into(),
        span_id: span.map(Into::into),
        is_root: span.is_some_and(|id| id.starts_with('r')),
        start_ns: if trace == "t1" { 1_000 } else { 2_000 },
        score: Some(score),
        created_at_ms: at,
        ..ScoreRecord::default()
    };
    // A trace counts with its own score, else with that of its root, and the latest one counts.
    api.load_scored(spans, [
        score("t1", Some("r1"), 0.9, 1),
        score("t1", None, 0.6, 2),
        score("t1", None, 0.2, 3),
        score("t2", Some("r2"), 0.8, 4),
        score("t2", Some("r2"), 0.4, 5),
        score("t2", Some("c2"), 1.0, 6),
    ]);

    let list = api.call("ListSessions", json!({})).await;
    assert_eq!(each(&list, "sessions", "/conversationId"), ["deep", "quiet", "Shared"]);
    assert_eq!(list["totalCount"], "3");
    let mut shared = list["sessions"][2].clone();
    assert!((shared["score"].take().as_f64().unwrap() - 0.3).abs() < 1e-9);
    assert_eq!(shared, json!({
        "conversationId": "Shared", "capabilityId": "one", "traceCount": "2", "spanCount": "4",
        "startTimeNs": "1000", "endTimeNs": "2600", "score": null,
        "usage": { "totalTokens": "20", "totalCost": 0.02, "cacheReadTokens": "8", "model": "model-a" },
    }));
    assert_eq!((&list["sessions"][0]["spanCount"], list["sessions"][0].get("score")), (&json!("2"), None));

    for (request, expected) in [
        (json!({ "conversationId": "Shared" }), &["Shared"][..]),
        (json!({ "conversationId": "shared" }), &[]),
        (json!({ "conversationIdContains": "sHAR" }), &["Shared"]),
        (json!({ "capabilityId": "two" }), &["deep"]),
        (json!({ "ascending": true }), &["Shared", "quiet", "deep"]),
        (json!({ "orderBy": "SESSION_ORDER_STARTED" }), &["quiet", "deep", "Shared"]),
        (json!({ "orderBy": "SESSION_ORDER_CONVERSATION_ID" }), &["quiet", "deep", "Shared"]),
        (json!({ "orderBy": "SESSION_ORDER_TRACES" }), &["Shared", "deep", "quiet"]),
        (json!({ "orderBy": "SESSION_ORDER_SPANS", "ascending": true }), &["quiet", "deep", "Shared"]),
        (json!({ "orderBy": "SESSION_ORDER_SCORE", "ascending": true }), &["Shared", "deep", "quiet"]),
        (json!({ "orderBy": "SESSION_ORDER_TOTAL_TOKENS" }), &["Shared", "deep", "quiet"]),
        (json!({ "orderBy": "SESSION_ORDER_TOTAL_COST" }), &["Shared", "deep", "quiet"]),
        (json!({ "orderBy": "SESSION_ORDER_MODEL" }), &["Shared", "deep", "quiet"]),
        (json!({ "orderBy": "SESSION_ORDER_DURATION" }), &["deep", "Shared", "quiet"]),
    ] {
        let list = api.call("ListSessions", request.clone()).await;
        assert_eq!(each(&list, "sessions", "/conversationId"), expected, "{request}");
    }
    let page = api.call("ListSessions", json!({ "pageSize": 1, "pageToken": "1" })).await;
    assert_eq!(each(&page, "sessions", "/conversationId"), ["quiet"]);
    assert_eq!([&page["nextPageToken"], &page["totalCount"]], ["2", "3"]);
}

#[tokio::test]
async fn charts_count_spans_traces_and_what_they_cost() {
    const START: i64 = 1_700_000_040_000_000_000;
    let api = Api::new();
    let call = |id: &str, parent: Option<&str>, at_s: i64, ms: i64, input: i64, cost: f64| {
        let mut span = span("a", id, parent, START + at_s * 1_000_000_000, json!({
            "gen_ai.request.model": "model-a", "gen_ai.usage.input_tokens": input,
            "gen_ai.usage.output_tokens": 50, "gen_ai.usage.total_tokens": input + 50, "overmind.cost": cost,
        }));
        span.duration_ns = ms * 1_000_000;
        span
    };
    let mut failed = call("2", Some("1"), 60, 300, 200, 0.004);
    failed.status_code = 2;
    let mut search = span("b", "3", None, START + 61_000_000_000, json!({}));
    (search.service_name, search.duration_ns) = ("search".into(), 50_000_000);
    api.load([call("1", None, 0, 100, 100, 0.002), failed, search]);

    let mut chart = api.call("GetTelemetryMetrics", json!({ "bucketSeconds": "60" })).await;
    // The sum of two doubles, and of a third of the spans.
    assert!((chart["totalCostUsd"].take().as_f64().unwrap() - 0.006).abs() < 1e-9);
    assert!((chart["byService"][0]["costUsd"].take().as_f64().unwrap() - 0.006).abs() < 1e-9);
    assert!((chart["byModel"][0]["costUsd"].take().as_f64().unwrap() - 0.006).abs() < 1e-9);
    let third = 1.0 / 3.0;
    assert_eq!(chart, json!({
        "totalTraces": "2", "totalSpans": "3", "errorSpans": "1", "errorRate": third,
        "p50DurationMs": 100.0, "p95DurationMs": 300.0, "p99DurationMs": 300.0, "avgDurationMs": 150.0,
        "totalInputTokens": "300", "totalOutputTokens": "100", "totalTokens": "400",
        "totalCostUsd": null, "bucketSeconds": "60",
        "buckets": [
            { "bucketStartNs": START.to_string(), "spanCount": "1", "traceCount": "1",
              "p50DurationMs": 100.0, "p95DurationMs": 100.0, "p99DurationMs": 100.0,
              "inputTokens": "100", "outputTokens": "50", "costUsd": 0.002 },
            { "bucketStartNs": (START + 60_000_000_000).to_string(), "spanCount": "2", "traceCount": "2",
              "errorCount": "1", "p50DurationMs": 50.0, "p95DurationMs": 300.0, "p99DurationMs": 300.0,
              "inputTokens": "200", "outputTokens": "50", "costUsd": 0.004 },
        ],
        "byService": [
            { "serviceName": "agent", "traceCount": "1", "spanCount": "2", "errorCount": "1", "errorRate": 0.5,
              "p50DurationMs": 100.0, "p95DurationMs": 300.0, "totalTokens": "400", "costUsd": null },
            // A cost that nobody reported stays unknown.
            { "serviceName": "search", "traceCount": "1", "spanCount": "1", "p50DurationMs": 50.0, "p95DurationMs": 50.0 },
        ],
        "byModel": [
            { "model": "model-a", "callCount": "2", "errorCount": "1", "p50DurationMs": 100.0, "p95DurationMs": 300.0,
              "inputTokens": "300", "outputTokens": "100", "costUsd": null },
        ],
    }));

    let from = |at_s: i64| (START + at_s * 1_000_000_000).to_string();
    for (request, spans, bucket_seconds) in [
        (json!({}), json!("3"), "5"),
        // A filter keeps the buckets.
        (json!({ "serviceNames": ["search"] }), json!("1"), "5"),
        (json!({ "models": ["model-a"] }), json!("2"), "5"),
        (json!({ "startTimeNs": from(60) }), json!("2"), "1"),
        (json!({ "startTimeNs": from(0), "endTimeNs": from(3_600) }), json!("3"), "120"),
        (json!({ "endTimeNs": from(-1) }), Value::Null, "60"),
    ] {
        let chart = api.call("GetTelemetryMetrics", request.clone()).await;
        assert_eq!((&chart["totalSpans"], &chart["bucketSeconds"]), (&spans, &json!(bucket_seconds)), "{request}");
    }
}

#[tokio::test]
async fn a_capability_shows_its_runs_calls_and_kinds_of_spans() {
    let api = Api::new();
    let of = |id: &str, parent: Option<&str>, at: i64, attributes: Value| {
        let mut span = span("t", id, parent, at, attributes);
        span.resource_attrs = json!({ "overmind.capability.id": "one" });
        span
    };
    let mut failed = of("4", Some("1"), 4_000, json!({ "gen_ai.tool.name": "search" }));
    failed.status_code = 2;
    let mut run = of("1", None, 1_000, json!({ "overmind.span.type": "workflow" }));
    run.duration_ns = 3_000_000;
    let usage = json!({
        "gen_ai.request.model": "model-a", "gen_ai.usage.input_tokens": 7, "gen_ai.usage.output_tokens": 3
    });
    api.load([
        run,
        of("2", Some("1"), 2_000, usage),
        of("3", Some("1"), 3_000, json!({ "gen_ai.tool.name": "search" })),
        failed,
        of("5", Some("1"), 5_000, json!({ "openinference.span.kind": "RETRIEVER" })),
        of("6", Some("1"), 6_000, json!({ "overmind.capability.id": "two" })),
        span("u", "7", None, 7_000, json!({ "overmind.capability.id": "two" })),
        span("v", "8", None, 8_000, json!({})),
    ]);
    let activity = api.call("ListCapabilityActivity", json!({})).await;
    assert_eq!(activity["capabilities"], json!([
        { "capabilityId": "one", "traceCount": "1", "spanTypes": ["llm_call", "retrieval", "tool_call", "workflow"] },
        { "capabilityId": "two", "traceCount": "2", "spanTypes": ["llm_call"] },
    ]));
    let usage = api.call("GetCapabilityUsage", json!({ "capabilityId": "one" })).await;
    assert_eq!(usage, json!({
        "runs": "1", "avgDurationMs": 3.0, "p95DurationMs": 3.0, "llmCalls": "1", "toolCalls": "3",
        "inputTokens": "7", "outputTokens": "3", "models": [{ "name": "model-a", "calls": "1" }],
        "tools": [{ "name": "search", "calls": "2", "errors": "1" }, { "name": "step", "calls": "1" }],
    }));
    let recent = json!({ "capabilityId": "one", "startTimeNsGte": "4500" });
    assert_eq!(api.call("GetCapabilityUsage", recent).await, json!({
        "toolCalls": "1", "tools": [{ "name": "step", "calls": "1" }],
    }));
}

#[tokio::test]
async fn health_compares_the_checks_of_two_periods_and_failures_say_what_failed() {
    const DAY_MS: i64 = 24 * 60 * 60 * 1_000;
    let now = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap();
    let now = now.as_millis() as i64;
    let api = Api::new();
    let at = |id: &str, parent: Option<&str>, days: i64, capability: &str| {
        let start = (now - days * DAY_MS) * 1_000_000 - 1_000_000_000;
        let mut span = span("t", id, parent, start, json!({ "overmind.capability.id": capability }));
        span.name = format!("call {id}");
        span
    };
    let mut failed = at("s2", Some("s1"), 1, "one");
    (failed.status_code, failed.status_message) = (2, "x".repeat(2_000));
    let spans = [
        at("s1", None, 9, "one"),
        failed,
        at("s3", Some("s1"), 2, "one"),
        at("s4", Some("s1"), 3, "one"),
        at("s5", Some("s1"), 3, "two"),
    ];
    let score = |span: &str, score: Option<f64>, polite: Value, days: i64| ScoreRecord {
        trace_id: "t".into(),
        span_id: Some(span.into()),
        start_ns: (now - 9 * DAY_MS) * 1_000_000 - 1_000_000_000,
        capability_id: Some(if span == "s5" { "two" } else { "one" }.into()),
        score,
        metrics: json!({ "polite": polite }),
        created_at_ms: now - days * DAY_MS,
        ..ScoreRecord::default()
    };
    let check = |score: f64| json!({ "score": score, "reason": "said so" });
    api.load_scored(spans, [
        score("s1", Some(0.2), check(0.2), 8),
        score("s3", Some(0.1), check(0.1), 2),
        // Scored again in the same days: only the last one counts.
        score("s3", Some(0.8), check(0.4), 1),
        score("s4", Some(0.6), json!({ "score": null }), 1),
        score("s5", Some(0.0), check(0.0), 1),
    ]);
    let request = json!({ "capabilityId": "one", "days": 7 });
    let mut health = api.call("GetCapabilityHealth", request).await;
    assert!((health["avgScore"].take().as_f64().unwrap() - 0.7).abs() < 1e-9);
    assert_eq!(health, json!({
        "traces": "1", "errors": "1", "errorRate": 1.0, "spans": "3", "scored": "2",
        "coverage": 2.0 / 3.0, "avgScore": null, "passRate": 1.0,
        "metrics": [{
            "name": "polite", "scored": "1", "avgScore": 0.4, "passRate": 0.0,
            "previousAvgScore": 0.2, "previousPassRate": 0.0,
        }],
    }));
    let all = api.call("GetCapabilityHealth", json!({ "days": 7 })).await;
    assert_eq!([&all["spans"], &all["scored"]], ["4", "3"]);

    let failures = |request: Value| {
        let api = &api;
        async move {
            let answer = api.call("ListFailures", request).await;
            let fields = |f: &Value| (f["toolsJson"].clone(), f["failedScoresJson"].clone(), f["summary"].clone());
            answer["failures"].as_array().into_iter().flatten().map(fields).collect::<Vec<_>>()
        }
    };
    let checks = |score: f64| json!(json!([{ "metric": "polite", "score": score, "reason": "said so" }]).to_string());
    let errored = (json!(r#"["call s2"]"#), json!("[]"), json!("x".repeat(1_000)));
    let low = (json!(r#"["call s3"]"#), checks(0.4), Value::Null);
    let request = json!({ "capabilityId": "one", "sinceDays": 7, "limit": 10 });
    assert_eq!(failures(request).await, [errored.clone(), low.clone()]);
    let everything = json!({ "sinceDays": 7, "limit": 10 });
    let other = (json!(r#"["call s5"]"#), checks(0.0), Value::Null);
    assert_eq!(failures(everything).await, [errored.clone(), low, other]);
    assert_eq!(failures(json!({ "sinceDays": 7, "limit": 1 })).await, [errored]);
}

#[tokio::test]
async fn root_outcomes_come_in_the_order_of_their_ids() {
    let api = Api::new();
    let run = |id: &str, received: i64, status: i32, capability: &str| {
        let mut span = span(&format!("t-{id}"), id, None, 1_000, json!({ "overmind.capability.id": capability }));
        (span.received_at_ms, span.status_code) = (received, status);
        span
    };
    let mut child = run("e", 20, 1, "one");
    child.parent_span_id = Some("a".into());
    let spans = [
        run("c", 20, 1, "one"), run("a", 10, 2, "one"), run("b", 29, 1, "one"),
        run("d", 30, 1, "one"), run("f", 20, 1, "two"), child,
    ];
    let score = |id: &str, score: Option<f64>, at: i64| ScoreRecord {
        trace_id: format!("t-{id}"),
        span_id: Some(id.into()),
        start_ns: 1_000,
        is_root: true,
        score,
        created_at_ms: at,
        ..ScoreRecord::default()
    };
    api.load_scored(spans, [score("a", None, 40), score("c", Some(0.9), 40), score("c", Some(0.1), 50)]);
    let outcomes = |after: &str, limit: i32| {
        let request = json!({
            "capabilityId": "one", "receivedAtMsGte": "10", "receivedAtMsLt": "30", "afterSpanId": after, "limit": limit
        });
        let api = &api;
        async move { api.call("ListRootOutcomes", request).await["outcomes"].clone() }
    };
    let a = json!({ "spanId": "a", "traceId": "t-a", "statusCode": 2, "evaluated": true });
    let mut b = json!({ "spanId": "b", "traceId": "t-b", "statusCode": 1 });
    let c = json!({ "spanId": "c", "traceId": "t-c", "statusCode": 1, "evaluated": true, "score": 0.1 });
    assert_eq!(outcomes("", 2).await, json!([a, b]));
    assert_eq!(outcomes("b", 2).await, json!([c]));
    // No check applies to it, so its trace alone has a record.
    api.load_scored([], [ScoreRecord { span_id: None, ..score("b", None, 40) }]);
    b["evaluated"] = json!(true);
    assert_eq!(outcomes("", 2).await, json!([a, b]));
}

#[tokio::test]
async fn a_connector_counts_what_it_imported_and_has_the_loader_change_it() {
    let api = Api::new();
    let imported = |id: &str, at: i64, credential: &str, attributes: Value| {
        let mut span = span("t", id, None, at, attributes);
        span.resource_attrs = json!({ "connector.credential_id": credential });
        span
    };
    api.load([
        imported("1", 1_000, "c", json!({ "langfuse.trace_id": "s1", "connector.agent_key": "x" })),
        imported("2", 2_000, "c", json!({ "langfuse.trace_id": "s1", "overmind.capability.id": "one" })),
        imported("3", 3_000, "c", json!({ "langfuse.trace_id": "s2" })),
        imported("4", 4_000, "c", json!({})),
        imported("5", 5_000, "other", json!({ "langfuse.trace_id": "s3" })),
    ]);
    for (request, expected) in [
        (json!({ "credentialId": "c" }), json!({ "spans": "4", "traces": "2" })),
        (
            json!({ "credentialId": "c", "withTraceIds": true }),
            json!({ "spans": "4", "traces": "2", "traceIds": ["s1", "s2"] }),
        ),
        (
            json!({ "credentialId": "c", "startTimeNsGte": "2000", "startTimeNsLt": "3000" }),
            json!({ "spans": "1", "traces": "1" }),
        ),
        (json!({ "credentialId": "none" }), json!({})),
    ] {
        assert_eq!(api.call("CountConnectorSpans", request.clone()).await, expected, "{request}");
    }
    let groups = api.call("ListConnectorSpanGroups", json!({ "credentialId": "c" })).await;
    assert_eq!(groups["groups"], json!([
        { "spanName": "step", "spans": "2" },
        { "spanName": "step", "capabilityId": "one", "spans": "1" },
        { "agentKey": "x", "spanName": "step", "spans": "1" },
    ]));

    let relabel = json!({ "credentialId": "c", "groups": [{ "agentKey": "x", "spanName": "step", "capabilityId": "two" }] });
    let group = json!({ "agent_key": "x", "span_name": "step", "capability_id": "two" });
    for (method, request, kind, payload, answer) in [
        ("DeleteConnectorSpans", json!({ "credentialId": "c" }), "forget", json!({ "credential": "c" }), json!({ "deleted": "7" })),
        ("RelabelConnectorSpans", relabel, "relabel", json!({ "credential": "c", "groups": [group] }), json!({ "updated": "7" })),
    ] {
        let loader = async {
            let waiting = "SELECT id, kind, payload FROM overbae_telemetryinbox WHERE project_id = $1";
            let (id, asked, packed): (i64, String, Vec<u8>) = loop {
                if let Some(row) = sqlx::query_as(waiting).bind(api.project).fetch_optional(&api.pool).await.unwrap() {
                    break row;
                }
                tokio::time::sleep(Duration::from_millis(5)).await;
            };
            let mut body = String::new();
            GzDecoder::new(&*packed).read_to_string(&mut body).unwrap();
            assert_eq!((&*asked, serde_json::from_str::<Value>(&body).unwrap()), (kind, payload));
            Inbox::new(api.pool.clone()).finish(id, 7).await.unwrap();
        };
        let (answered, ()) = tokio::join!(api.call(method, request), loader);
        assert_eq!(answered, answer);
    }
    let left: i64 = sqlx::query_scalar("SELECT count(*) FROM overbae_telemetryinbox WHERE project_id = $1")
        .bind(api.project)
        .fetch_one(&api.pool)
        .await
        .unwrap();
    assert_eq!(left, 0);
    let nothing = json!({ "credentialId": "c" });
    assert_eq!(api.call("RelabelConnectorSpans", nothing).await, json!({}));
}

#[tokio::test]
async fn a_signal_picks_the_traces_in_which_it_was_seen() {
    let store = controlplane::PgControlPlaneStore::connect(&std::env::var("DATABASE_URL").unwrap()).await.unwrap();
    let email = format!("{}@example.com", Uuid::new_v4());
    let tenant = controlplane::fixtures::seed_tenant(&store, &email, false, &[]).await.unwrap();
    let mut api = Api::new();
    (api.project, api.app) = (tenant.project_id, service(&api.pool).layer(Extension(ProjectId(tenant.project_id))));
    api.load(two_traces());
    for signal in ["loop", "loop", "refusal"] {
        sqlx::query(
            "INSERT INTO overbae_tracesignal (id, project_id, signal_type, severity, service_name, message, details,
                 trace_id, dedupe_key, occurred_at_ms)
             VALUES ($1, $2, $3, 'low', '', '', '{}', $4, $5, 0)",
        )
        .bind(Uuid::new_v4())
        .bind(tenant.project_id)
        .bind(signal)
        .bind(if signal == "loop" { "a" } else { "unknown" })
        .bind(Uuid::new_v4().to_string())
        .execute(&api.pool)
        .await
        .unwrap();
    }
    for (request, expected) in [
        (json!({ "signalType": "loop" }), &["a1"][..]),
        (json!({ "signalType": "loop", "allSpans": true }), &["a3", "a2", "a1"]),
        (json!({ "signalType": "loop", "excludeTraceIds": ["a"] }), &[]),
        (json!({ "signalType": "refusal" }), &[]),
        (json!({ "signalType": "other" }), &[]),
        (json!({ "signalType": "other", "allSpans": true }), &[]),
    ] {
        let list = api.call("ListTraces", request.clone()).await;
        assert_eq!(each(&list, "rows", "/span/spanId"), expected, "{request}");
    }
    sqlx::query("DELETE FROM overbae_tracesignal WHERE project_id = $1").bind(tenant.project_id).execute(&api.pool).await.unwrap();
    controlplane::fixtures::delete_user(&store, tenant.user_id).await;
}

#[tokio::test]
async fn logs_and_metric_points_are_listed_and_name_their_services() {
    let api = Api::new();
    let log = |at: i64, body: Value, severity: i32| LogEntry {
        time_ns: at,
        observed_time_ns: at + 5,
        trace_id: Some("a".into()),
        span_id: (at == 1).then(|| "a1".into()),
        severity_number: severity,
        severity_text: "INFO".into(),
        body,
        service_name: "logger".into(),
        resource_attrs: json!({ "host": "h" }),
        scope_name: "scope".into(),
        scope_version: "1".into(),
        attributes: json!({ "n": 1 }),
        received_at_ms: 1_500,
    };
    let point = |at: i64, name: &str, kind: &str| MetricPoint {
        metric_name: name.into(),
        description: "d".into(),
        unit: "ms".into(),
        metric_type: kind.into(),
        temporality: Some("delta".into()),
        is_monotonic: None,
        service_name: "meter".into(),
        resource_attrs: json!({}),
        scope_name: String::new(),
        scope_version: String::new(),
        attributes: json!({}),
        start_time_ns: None,
        time_ns: at,
        int_value: None,
        double_value: Some(1.5),
        count: Some(2),
        sum: None,
        min: None,
        max: None,
        buckets: (kind == "histogram").then(|| json!([[5.0, 2]])),
        received_at_ms: 1_500,
        trace_id: None,
        span_id: (at == 1).then(|| "a1".into()),
    };
    let logs = [log(1, json!("Started the agent"), 9), log(2, json!({ "said": "timeout" }), 17)];
    let points = [point(1, "agent.Latency", "histogram"), point(2, "agent.tokens", "sum")];
    load(lake(), &Batch {
        logs: logs.into_iter().map(|log| (api.project, log)).collect(),
        metrics: points.into_iter().map(|point| (api.project, point)).collect(),
        spans: two_traces().into_iter().map(|span| (api.project, span)).collect(),
        ..Batch::default()
    });

    let list = api.call("ListLogs", json!({})).await;
    assert_eq!((&list["totalCount"], &list["logs"][0]["body"]), (&json!("2"), &json!({ "said": "timeout" })));
    assert_eq!(list["logs"][1], json!({
        "timeNs": "1", "observedTimeNs": "6", "traceId": "a", "spanId": "a1", "severityNumber": 9,
        "severityText": "INFO", "body": "Started the agent", "serviceName": "logger",
        "resourceAttributes": { "host": "h" }, "scopeName": "scope", "scopeVersion": "1",
        "attributes": { "n": 1.0 }, "receivedAt": "1970-01-01T00:00:01.500Z",
    }));
    for (request, times) in [
        (json!({ "bodyContains": "AGENT" }), &["1"][..]),
        (json!({ "severityMin": 17 }), &["2"]),
        (json!({ "spanId": "a1", "traceId": "a" }), &["1"]),
        (json!({ "serviceNames": ["other"] }), &[]),
        (json!({ "startTimeNsGte": "1", "startTimeNsLte": "1" }), &["1"]),
        (json!({ "pageSize": 1, "pageToken": "1" }), &["1"]),
    ] {
        assert_eq!(each(&api.call("ListLogs", request.clone()).await, "logs", "/timeNs"), times, "{request}");
    }

    let list = api.call("ListMetrics", json!({})).await;
    assert_eq!(list["totalCount"], "2");
    assert_eq!(list["points"][1], json!({
        "metricName": "agent.Latency", "description": "d", "unit": "ms", "metricType": "histogram",
        "temporality": "delta", "serviceName": "meter", "resourceAttributes": {}, "attributes": {},
        "timeNs": "1", "doubleValue": 1.5, "count": "2", "buckets": [[5.0, 2.0]],
        "receivedAt": "1970-01-01T00:00:01.500Z", "spanId": "a1",
    }));
    for (request, times) in [
        (json!({ "nameContains": "latency" }), &["1"][..]),
        (json!({ "metricType": "sum" }), &["2"]),
        (json!({ "spanId": "a1" }), &["1"]),
        (json!({ "traceId": "a" }), &[]),
    ] {
        assert_eq!(each(&api.call("ListMetrics", request.clone()).await, "points", "/timeNs"), times, "{request}");
    }

    let services = api.call("ListServices", json!({})).await;
    assert_eq!(services["serviceNames"], json!(["agent", "logger", "meter"]));
    let models = api.call("ListModels", json!({})).await;
    assert_eq!(models["models"], json!(["model-a", "model-b"]));
}
