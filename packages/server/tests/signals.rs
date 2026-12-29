//! Signals over HTTP, from exports to insights, on a real Postgres (`DATABASE_URL`).

mod common;

use std::time::Duration;

use axum::http::StatusCode;
use common::{collector, export, export_of, judges, now_ns, pg, send, text, waiting};
use controlplane::{AuthRegistry, fixtures};
use serde_json::{Value, json};
use server::signaler::Signaler;
use uuid::Uuid;

#[tokio::test]
async fn a_changed_threshold_applies_to_the_traces_that_are_there() {
    let store = pg().await;
    let auth = AuthRegistry::new(store.clone(), b"secret".to_vec(), None).unwrap();
    let app = collector(&store, false).await.router(auth, judges());
    let email = format!("signals-{}@overmind.test", Uuid::new_v4());
    let tenant = fixtures::seed_tenant(&store, &email, false, &["read"]).await.unwrap();
    let project = [("x-project-id", tenant.project_id.to_string())];
    let signals = async |method: &str, body: Value| {
        let answer = send(&app, &format!("/api.v1.SignalService/{method}"), &project, body).await;
        assert_eq!(answer.status, StatusCode::OK, "{method}: {}", answer.body);
        answer.body
    };
    let events = async |filter: Value| signals("ListSignalEvents", filter).await;
    let until = async |count: &str| {
        for _ in 0..400 {
            if events(json!({})).await["totalCount"] == count {
                return;
            }
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
        panic!("not {count} but {}", events(json!({})).await);
    };

    // A failed trace, which has a signal, and two quick ones.
    for (id, failed) in [("a1", true), ("a2", false), ("a3", false)] {
        let sent = send(&app, "/v1/traces", &project, export(id, "support", "ok", failed)).await;
        assert_eq!(sent.status, StatusCode::OK);
    }
    until("1").await;

    let catalog = signals("ListSignalCatalog", json!({ "serviceName": "support" })).await;
    let slow = catalog["items"].as_array().unwrap().iter().find(|i| i["signalType"] == "slow_trace");
    assert_eq!(slow.unwrap()["effectiveConfig"], json!({ "threshold_ms": 5000.0 }));
    let wanted = json!({
        "signalType": "slow_trace", "enabled": true, "config": { "threshold_ms": 300 }
    });
    let set = signals("SetSignalSubscription", wanted).await;
    assert_eq!(set["subscription"]["config"], json!({ "threshold_ms": 300.0 }));
    let refused = json!({ "signalType": "no_such_signal", "enabled": true });
    let refused = send(&app, "/api.v1.SignalService/SetSignalSubscription", &project, refused).await;
    assert_eq!(refused.status, StatusCode::BAD_REQUEST);
    // No trace changed, and all three are slow now.
    until("4").await;

    let slow = events(json!({ "signalType": "slow_trace", "pageSize": 2 })).await;
    assert_eq!((&slow["totalCount"], &slow["nextPageToken"]), (&json!("3"), &json!("2")));
    let first = &slow["events"][0];
    let same = events(json!({ "eventId": first["id"] })).await;
    assert_eq!((&same["totalCount"], &same["events"][0]), (&json!("1"), first));
    let other = events(json!({ "eventId": "sig_0123" })).await;
    assert_eq!(other.get("totalCount"), None);

    let insights = signals("GetSignalInsights", json!({ "days": 14 })).await;
    assert_eq!((&insights["totalEvents"], &insights["totalUnseen"]), (&json!("4"), &json!("4")));
    let types: Vec<_> =
        insights["insights"].as_array().unwrap().iter().map(|i| &i["signalType"]).collect();
    assert_eq!(types, ["errors", "slow_trace"]);

    let seen = signals("MarkSignalsSeen", json!({ "ids": [first["id"], "sig_0123"] })).await;
    assert_eq!(seen["updatedCount"], "1");
    let rest = signals("MarkSignalsSeen", json!({ "markAll": true })).await;
    assert_eq!(rest["updatedCount"], "3");
    assert_eq!(events(json!({ "unseenOnly": true })).await.get("totalCount"), None);
    fixtures::delete_user(&store, tenant.user_id).await;
}

#[tokio::test]
async fn groups_are_read_in_parts_and_of_a_huge_one_the_latest_spans_count() {
    const TEXT: usize = 60_000;
    let store = pg().await;
    let auth = AuthRegistry::new(store.clone(), b"secret".to_vec(), None).unwrap();
    let collector = collector(&store, false).await;
    let mut signaler = Signaler::new(collector.lake.clone(), store.pool().clone());
    // Room for one of these texts and a part of the next.
    signaler.read_bytes = 100_000;
    let app = collector.router(auth, judges());
    let email = format!("signals-{}@overmind.test", Uuid::new_v4());
    let tenant = fixtures::seed_tenant(&store, &email, false, &["read"]).await.unwrap();

    // Failed traces: five of one conversation, and three alone.
    let start = now_ns() - 5_000_000_000;
    let failed = |n: i64| {
        let mut attributes = vec![text("overmind.input", &"x".repeat(TEXT))];
        if n < 5 {
            attributes.push(text("gen_ai.conversation.id", "long"));
        }
        json!({
            "traceId": format!("{:032x}", n + 1), "spanId": format!("{:016x}", n + 1),
            "name": "step", "kind": 1, "status": { "code": 2, "message": "boom" },
            "startTimeUnixNano": (start + n * 1_000_000).to_string(),
            "endTimeUnixNano": (start + n * 1_000_000 + 500).to_string(),
            "attributes": attributes,
        })
    };
    let project = [("x-project-id", tenant.project_id.to_string())];
    let body = export_of("support", (0..8).map(failed).collect());
    assert_eq!(send(&app, "/v1/traces", &project, body).await.status, StatusCode::OK);
    for _ in 0..200 {
        if waiting(&store, tenant.project_id).await == 0 {
            break;
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    // The signaler of the other tests reads everything together.
    sqlx::query("DELETE FROM overbae_tracework WHERE project_id = $1")
        .bind(tenant.project_id)
        .execute(store.pool())
        .await
        .unwrap();

    let judged = signaler.judge_now(tenant.project_id, Duration::from_secs(20)).await;
    assert_eq!(judged.unwrap(), 4);
    let seen: Vec<(Option<String>, i64)> = sqlx::query_as(
        "SELECT conversation_id, (details->>'spans')::bigint AS spans FROM overbae_tracesignal
         WHERE project_id = $1 ORDER BY conversation_id NULLS LAST",
    )
    .bind(tenant.project_id)
    .fetch_all(store.pool())
    .await
    .unwrap();
    assert_eq!(seen, [(Some("long".into()), 2), (None, 1), (None, 1), (None, 1)]);
    fixtures::delete_user(&store, tenant.user_id).await;
}
