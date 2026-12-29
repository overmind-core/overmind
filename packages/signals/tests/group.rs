//! The built-in rules on groups of spans, and what the insights make of their events.

use std::collections::{BTreeMap, BTreeSet};

use chrono::{Days, Utc};
use serde_json::{Value, json};
use signals::{
    EventFacts, GroupJudge, SignalEvent, SignalSeverity, SignalSubscription, Window, insights,
};
use trace_types::{SpanRecord, SpanUsage, group_key, semconv};

const DAY_MS: i64 = 24 * 60 * 60 * 1_000;

fn now_ms() -> i64 {
    Utc::now().timestamp_millis()
}

/// A span of the service `bot` that starts `at` milliseconds from now.
fn span(trace: &str, id: &str, at: i64, takes_ms: i64, attributes: Value) -> SpanRecord {
    let attributes = semconv::normalize_attributes(attributes.as_object().unwrap());
    let start = (now_ms() + at) * 1_000_000;
    SpanRecord {
        span_id: id.into(),
        trace_id: trace.into(),
        parent_span_id: None,
        name: "llm.chat".into(),
        kind: 1,
        start_time_ns: start,
        end_time_ns: start + takes_ms * 1_000_000,
        duration_ns: takes_ms * 1_000_000,
        status_code: 1,
        status_message: String::new(),
        service_name: "bot".into(),
        resource_attrs: json!({}),
        scope_name: String::new(),
        scope_version: String::new(),
        usage: SpanUsage::from_normalized(&attributes),
        attributes: Value::Object(attributes),
        events: json!([]),
        links: json!([]),
        received_at_ms: now_ms(),
    }
}

fn failed(span: SpanRecord, message: &str) -> SpanRecord {
    SpanRecord { status_code: 2, status_message: message.into(), ..span }
}

/// Judges the spans group by group, as the store hands them over.
fn judge(spans: &[SpanRecord], subscriptions: &[SignalSubscription]) -> Vec<SignalEvent> {
    let mut groups: BTreeMap<String, Vec<&SpanRecord>> = BTreeMap::new();
    for span in spans {
        groups.entry(group_key(&span.attributes, &span.trace_id)).or_default().push(span);
    }
    let judge_group = |(key, spans): (String, Vec<&SpanRecord>)| {
        let mut judge = GroupJudge::new(&key, subscriptions);
        spans.into_iter().for_each(|span| judge.see(span));
        judge.finish()
    };
    groups.into_iter().flat_map(judge_group).collect()
}

/// One trace or conversation for each thing that a rule looks for.
fn a_bad_day() -> Vec<SpanRecord> {
    let chat = |extra: Value| {
        let mut attributes = json!({
            "gen_ai.operation.name": "chat", "gen_ai.request.model": "openai/gpt-5-mini",
        });
        attributes.as_object_mut().unwrap().extend(extra.as_object().unwrap().clone());
        attributes
    };
    let costly = chat(json!({
        "gen_ai.usage.input_tokens": 15_000,
        "gen_ai.usage.output_tokens": 5_000,
        "gen_ai.usage.total_tokens": 20_000,
        "gen_ai.response.finish_reasons": ["length"],
        "overmind.cost": 0.12,
        "overmind.input": "help me",
        "overmind.output": "try key sk-live-secret12345678",
        "overmind.score.helpfulness": 0.4,
    }));
    let judged = chat(json!({
        "overmind.input": "summarize ticket",
        "overmind.expectations": [
            { "name": "mentions_refund", "passed": true },
            { "name": "valid_json", "passed": false, "reason": "missing closing brace" }
        ],
        "overmind.feedback.rating": "thumbs_down",
        "overmind.feedback.comment": "unhelpful answer",
    }));
    let blocked = chat(json!({ "gen_ai.response.finish_reasons": ["safety"] }));
    let search = || json!({ "gen_ai.tool.name": "search_kb" });
    let mut spans = vec![
        failed(span("t1", "s1", -10_000, 6_500, costly), "upstream 500 internal error"),
        failed(span("t2", "c1", -5_000, 100, search()), "504 search backend timeout"),
        span("t2", "c2", -4_500, 100, search()),
        span("t2", "c3", -4_000, 100, search()),
        span("t3", "e1", -3_000, 200, judged),
        failed(span("t4", "b1", -2_000, 150, blocked), "403: Gemini blocked the request: SAFETY"),
    ];
    spans[4].events = json!([
        { "name": "overmind.score", "attributes": { "score": 0.5, "reason": "no summary" } },
        { "name": "overmind.feedback", "attributes": { "score": 0.2, "reason": "wrong tone" } }
    ]);
    let step = chat(json!({ "overmind.input": "step", "overmind.output": "ok" }));
    spans.extend(
        (0..8).map(|n| span("t5", &format!("llm-{n}"), -1_500 + n * 50, 40, step.clone())),
    );
    spans
}

#[test]
fn every_built_in_rule_finds_its_signal_once_a_day() {
    let spans = a_bad_day();
    let events = judge(&spans, &[]);
    let found: BTreeSet<&str> = events.iter().map(|event| event.signal_type.as_str()).collect();
    let rules = signals::catalog();
    assert_eq!(found, rules.iter().map(|item| item.signal_type.as_str()).collect());

    let leak = events.iter().find(|event| event.signal_type == "secret_leak").unwrap();
    let excerpt = leak.details.evidence[0].output.as_deref().unwrap();
    assert!(excerpt.contains("[REDACTED]") && !excerpt.contains("secret12345678"), "{excerpt}");
    assert_eq!((leak.trace_id.as_str(), &leak.conversation_id), ("t1", &None));

    let identity = |events: &[SignalEvent]| -> BTreeSet<String> {
        events.iter().map(|event| event.dedupe_key.clone()).collect()
    };
    assert_eq!(identity(&events).len(), events.len());
    assert_eq!(identity(&judge(&spans, &[])), identity(&events));
}

#[test]
fn a_clean_trace_has_no_signals() {
    let attributes = json!({
        "gen_ai.operation.name": "chat",
        "gen_ai.request.model": "openai/gpt-5-mini",
        "gen_ai.usage.input_tokens": 500,
        "gen_ai.usage.output_tokens": 200,
        "gen_ai.usage.total_tokens": 700,
        "gen_ai.response.finish_reasons": ["stop"],
        "overmind.cost": 0.001,
        "overmind.input": "Explain HTTP 504 timeout and safety filters",
        "overmind.output": "A 504 means gateway timeout and safety filters block harmful content.",
        "overmind.score.quality": 0.95,
        "overmind.expectations": [{ "name": "helpful", "passed": true, "status": "passed" }],
        "overmind.feedback.rating": "thumbs_up",
        "overmind.feedback.score": 1.0,
        "overmind.feedback.user_id": "0"
    });
    assert_eq!(judge(&[span("clean", "s1", -1_000, 400, attributes)], &[]), []);
}

#[test]
fn a_subscription_switches_a_signal_and_sets_its_threshold() {
    let subscription = |service: &str, enabled, config| SignalSubscription {
        service_name: service.into(),
        signal_type: "slow_trace".into(),
        enabled,
        config,
        updated_at_ms: 0,
    };
    let slow = |service: &str, takes_ms| SpanRecord {
        service_name: service.into(),
        ..span(service, service, -9_000, takes_ms, json!({}))
    };
    let spans = [slow("a", 2_500), slow("b", 9_000), slow("c", 2_500)];
    let services = |subscriptions: &[SignalSubscription]| -> Vec<String> {
        judge(&spans, subscriptions).into_iter().map(|event| event.service_name).collect()
    };
    assert_eq!(services(&[]), ["b"]);
    let everywhere = subscription("", true, json!({ "threshold_ms": 2_000 }));
    // What is set for one service goes before what is set for all.
    let not_for_b = subscription("b", false, json!({}));
    assert_eq!(services(&[everywhere, not_for_b]), ["a", "c"]);
}

#[test]
fn a_long_conversation_counts_in_full() {
    const SPANS: usize = 4_000;
    let attributes = json!({ "gen_ai.conversation.id": "long", "gen_ai.usage.total_tokens": 5 });
    let spans: Vec<_> = (0..SPANS)
        .map(|n| span(&format!("t{}", n / 50), &n.to_string(), n as i64, 1, attributes.clone()))
        .collect();
    let events = judge(&spans, &[]);
    let tokens = events.iter().find(|event| event.signal_type == "high_tokens").unwrap();
    assert_eq!(tokens.conversation_id.as_deref(), Some("long"));
    assert_eq!(tokens.details.measurements["total_tokens"], json!(5 * SPANS));
    assert_eq!((tokens.details.spans, tokens.details.evidence.len()), (SPANS, 10));
}

#[test]
fn insights_compare_the_later_half_of_the_days_with_the_earlier_one() {
    let event = |signal: &str, days_ago: i64, cause: &str, seen| EventFacts {
        signal_type: signal.into(),
        severity: SignalSeverity::Low,
        occurred_at_ms: now_ms() - days_ago * DAY_MS,
        seen,
        trace_ids: vec![format!("{cause}-{days_ago}"), "shared".into()],
        cause: cause.into(),
    };
    let events = [
        event("errors", 0, "db", false),
        event("errors", 1, "db", true),
        event("errors", 2, "api", false),
        event("errors", 10, "disk", true),
        event("slow_trace", 9, "agent", true),
        event("slow_trace", 0, "agent", true),
        event("low_score", 1, "short", false),
        event("gone_rule", 12, "old", true),
    ];
    let summary = insights(Window::last(14), &events);
    assert_eq!((summary.total_events, summary.total_unseen), (8, 3));
    let trends: Vec<_> = summary
        .insights
        .iter()
        .map(|i| (i.signal_type.as_str(), i.status.as_str(), i.recent_count, i.previous_count))
        .collect();
    let expected = [
        ("low_score", "new", 1, 0),
        ("errors", "rising", 3, 1),
        ("slow_trace", "ongoing", 1, 1),
        ("gone_rule", "falling", 0, 1),
    ];
    assert_eq!(trends.iter().collect::<BTreeSet<_>>(), expected.iter().collect());
    // The severest signal comes first, and among equals the one with the most unseen events.
    assert_eq!(trends.iter().map(|trend| trend.0).collect::<Vec<_>>(), [
        "errors", "low_score", "slow_trace", "gone_rule"
    ]);
    let errors = &summary.insights[0];
    assert_eq!((errors.severity, errors.title.as_str()), (SignalSeverity::High, "Span errors"));
    assert_eq!((errors.unseen_count, errors.affected_traces), (2, 5));
    assert_eq!(errors.top_causes, ["db", "api", "disk"]);

    let today = Utc::now().date_naive();
    let days = &summary.daily_counts;
    assert_eq!((days.len(), &days[0].date), (14, &(today - Days::new(13)).to_string()));
    assert_eq!((&days[13].date, days[13].count), (&today.to_string(), 2));
}
