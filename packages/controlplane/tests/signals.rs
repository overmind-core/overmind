//! Signal rows against a real Postgres, given by `DATABASE_URL`.

use controlplane::{EventFilter, PgControlPlaneStore, SignalRows, fixtures::seed_tenant};
use serde_json::json;
use signals::{SignalDetails, SignalEvent, SignalEvidence, SignalSeverity, SignalSubscription};
use uuid::Uuid;

async fn rows() -> (PgControlPlaneStore, SignalRows) {
    let url = std::env::var("DATABASE_URL").expect("DATABASE_URL names a Postgres database");
    let pg = PgControlPlaneStore::connect(&url).await.unwrap();
    let rows = SignalRows::new(pg.pool().clone());
    (pg, rows)
}

async fn project(pg: &PgControlPlaneStore) -> Uuid {
    let email = format!("signals-{}@overmind.test", Uuid::new_v4().simple());
    seed_tenant(pg, &email, false, &["read"]).await.unwrap().project_id
}

fn event(key: &str, at: i64) -> SignalEvent {
    let trace_ids = vec!["t1".to_string(), "t2".to_string()];
    SignalEvent {
        id: Uuid::new_v4(),
        signal_type: "errors".into(),
        severity: SignalSeverity::High,
        service_name: "agent".into(),
        message: format!("{key} failed"),
        details: SignalDetails { trace_ids, spans: 3, ..SignalDetails::default() },
        trace_id: "t1".into(),
        conversation_id: None,
        dedupe_key: key.into(),
        occurred_at_ms: at,
        seen_at_ms: None,
    }
}

#[tokio::test]
async fn an_event_is_kept_once_in_each_project() {
    let (pg, rows) = rows().await;
    let (one, two) = (project(&pg).await, project(&pg).await);
    let mut events = vec![event("a", 1), event("b", 2)];
    events[1].message = "what\0ever".into();
    events[1].details.why = "a \0 b".into();
    assert_eq!(rows.add(one, &events).await.unwrap(), 2);
    let again = || [event("a", 1), event("c", 3)];
    assert_eq!(rows.add(one, &again()).await.unwrap(), 1);
    assert_eq!(rows.add(two, &again()).await.unwrap(), 2);
    assert_eq!(rows.add(Uuid::new_v4(), &[event("a", 1)]).await.unwrap(), 0, "no such project");

    let page = rows.list(one, &EventFilter::default(), 0, 10).await.unwrap();
    let messages: Vec<&str> = page.events.iter().map(|event| event.message.as_str()).collect();
    assert_eq!(messages, ["c failed", "what\u{fffd}ever", "a failed"]);
    assert_eq!(page.events[1].details.why, "a \u{fffd} b");
    assert_eq!(page.events[2], events[0]);
}

#[tokio::test]
async fn events_are_listed_by_filter_and_marked_as_seen() {
    let (pg, rows) = rows().await;
    let (project, elsewhere) = (project(&pg).await, project(&pg).await);
    let mut events: Vec<_> = (0..5).map(|n| event(&n.to_string(), n)).collect();
    events[0].service_name = "other".into();
    events[1].severity = SignalSeverity::Low;
    events[2].signal_type = "tool_loop".into();
    events[3].trace_id = "t9".into();
    rows.add(project, &events).await.unwrap();
    rows.add(elsewhere, &[event("0", 0)]).await.unwrap();

    let any = EventFilter::default;
    let cases = [
        (any(), vec!["4", "3", "2", "1", "0"]),
        (EventFilter { id: events[3].id.to_string(), ..any() }, vec!["3"]),
        (EventFilter { id: "sig_2".into(), ..any() }, vec!["2"]),
        (EventFilter { service_name: "other".into(), ..any() }, vec!["0"]),
        (EventFilter { severity: Some(SignalSeverity::Low), ..any() }, vec!["1"]),
        (EventFilter { signal_type: "tool_loop".into(), ..any() }, vec!["2"]),
        (EventFilter { trace_id: "t9".into(), ..any() }, vec!["3"]),
        (EventFilter { since_ms: Some(3), ..any() }, vec!["4", "3"]),
        (EventFilter { id: Uuid::nil().to_string(), ..any() }, vec![]),
    ];
    let list = async |filter: &EventFilter, offset, limit| {
        let page = rows.list(project, filter, offset, limit).await.unwrap();
        let keys: Vec<String> = page.events.into_iter().map(|event| event.dedupe_key).collect();
        (keys, page.total_count, page.unseen_count)
    };
    for (filter, expected) in cases {
        let count = expected.len() as i64;
        let expected: Vec<String> = expected.into_iter().map(Into::into).collect();
        assert_eq!(list(&filter, 0, 10).await, (expected, count, count), "{filter:?}");
    }
    assert_eq!(list(&any(), 1, 2).await, (vec!["3".into(), "2".into()], 5, 5));
    assert_eq!(list(&any(), 9, 2).await, (vec![], 5, 5));

    let ids = [events[4].id, events[3].id];
    assert_eq!(rows.mark_seen(project, Some(&ids), "", "", 7).await.unwrap(), 2);
    assert_eq!(rows.mark_seen(project, Some(&[]), "", "", 7).await.unwrap(), 0);
    assert_eq!(rows.mark_seen(project, None, "agent", "tool_loop", 7).await.unwrap(), 1);
    let unseen = EventFilter { unseen_only: true, ..any() };
    assert_eq!(list(&unseen, 0, 10).await, (vec!["1".into(), "0".into()], 2, 2));
    assert_eq!(list(&any(), 0, 1).await, (vec!["4".into()], 5, 2));
    assert_eq!(rows.mark_seen(project, None, "", "", 7).await.unwrap(), 2);
    let there = rows.list(elsewhere, &any(), 0, 10).await.unwrap();
    assert_eq!((there.total_count, there.unseen_count), (1, 1));
}

#[tokio::test]
async fn insights_read_the_traces_and_the_cause_of_each_event() {
    let (pg, rows) = rows().await;
    let project = project(&pg).await;
    let mut explained = event("a", 5);
    explained.trace_id = "t3".into();
    explained.details.evidence = vec![SignalEvidence {
        span_id: "s1".into(),
        trace_id: "t1".into(),
        name: "llm.chat".into(),
        span_type: None,
        status: "error".into(),
        status_message: None,
        model: None,
        tool: None,
        duration_ms: 1.0,
        tokens: None,
        cost: None,
        input: None,
        output: None,
        reason: Some("upstream 502".into()),
    }];
    let mut other = event("b", 4);
    other.service_name = "other".into();
    rows.add(project, &[explained, event("c", 3), other, event("d", 1)]).await.unwrap();
    rows.mark_seen(project, None, "other", "", 9).await.unwrap();

    let facts = rows.facts(project, 3, "").await.unwrap();
    let causes: Vec<_> = facts.iter().map(|fact| (fact.cause.as_str(), fact.seen)).collect();
    assert_eq!(causes, [("upstream 502", false), ("b failed", true), ("c failed", false)]);
    assert_eq!(facts[0].trace_ids, ["t1", "t2", "t3"]);
    assert_eq!(rows.facts(project, 0, "other").await.unwrap().len(), 1);
}

#[tokio::test]
async fn a_subscription_takes_the_place_of_the_one_before() {
    let (pg, rows) = rows().await;
    let (project, elsewhere) = (project(&pg).await, project(&pg).await);
    let subscription = |service: &str, enabled, at| SignalSubscription {
        service_name: service.into(),
        signal_type: "slow_trace".into(),
        enabled,
        config: json!({ "threshold_ms": at }),
        updated_at_ms: at,
    };
    for wanted in [
        subscription("", true, 1),
        subscription("agent", true, 2),
        subscription("", false, 3),
    ] {
        rows.subscribe(project, &wanted).await.unwrap();
    }
    let kept = [subscription("", false, 3), subscription("agent", true, 2)];
    assert_eq!(rows.subscriptions(project).await.unwrap(), kept);
    assert_eq!(rows.subscriptions(elsewhere).await.unwrap(), []);
}
