//! The collector over HTTP, with its loader and workers, on a real Postgres (`DATABASE_URL`).

mod common;

use std::sync::{Arc, atomic::Ordering};

use axum::{Router, http::StatusCode};
use common::{Sent, collector, export, judges, pg, send, waiting};
use controlplane::fixtures;
use serde_json::{Value, json};
use uuid::Uuid;

const LIST: &str = "/api.v1.TraceService/ListTraces";

#[tokio::test]
async fn every_credential_reaches_its_own_projects_only() {
    let store = pg().await;
    let tenant = async |name: &str| {
        let email = format!("{name}-{}@overmind.test", Uuid::new_v4());
        fixtures::seed_tenant(&store, &email, false, &["read", "write"]).await.unwrap()
    };
    let (alice, bob) = (tenant("alice").await, tenant("bob").await);
    let reads = fixtures::seed_key(&store, alice.user_id, alice.project_id, &["read"]);
    let reads = reads.await.unwrap();
    let auth =
        controlplane::AuthRegistry::new(store.clone(), b"test-secret".to_vec(), None).unwrap();
    let session = |user| auth.jwt().unwrap().sign("access", user, 4_102_444_800).unwrap();
    let (alice_session, bob_session) = (session(alice.user_id), session(bob.user_id));
    let app = collector(&store, true).await.router(auth, judges());
    let bearer = |token: &str| format!("Bearer {token}");

    for path in ["traces", "metrics", "logs"].iter().flat_map(|kind| {
        [format!("/v1/{kind}"), format!("/api/v1/{kind}")]
    }) {
        assert_eq!(send(&app, &path, &[], json!({})).await.status, StatusCode::UNAUTHORIZED);
    }
    let forged = format!("{}x", &alice_session[..alice_session.len() - 1]);
    for bad in ["ovr_not-a-real-key", &forged, "not-a-known-format"] {
        let headers = [("authorization", bearer(bad))];
        let refused = send(&app, "/v1/traces", &headers, export("d0", "x", "ok", false)).await;
        assert_eq!(refused.status, StatusCode::UNAUTHORIZED, "{bad}");
    }

    let accepted = [
        ("x-overmind-api-key", alice.raw_key.clone()),
        ("x-api-key", alice.raw_key.clone()),
        ("x-auth-token", alice.raw_key.clone()),
        ("authorization", bearer(&alice.raw_key)),
        ("authorization", bearer(&alice_session)),
    ];
    let mut last = String::new();
    for (index, header) in accepted.into_iter().enumerate() {
        let body = export(&format!("a{index}"), "alpha", "ok", false);
        let sent = send(&app, "/v1/traces", std::slice::from_ref(&header), body).await;
        assert_eq!(sent.status, StatusCode::OK, "{header:?}: {}", sent.body);
        last = sent.receipt.unwrap();
    }
    let body = export("b0", "beta", "leaked sk-live-secret9876543210", true);
    let sent = send(&app, "/api/v1/traces", &[("authorization", bearer(&bob.raw_key))], body).await;
    let bobs = sent.receipt.unwrap();
    let read_only = [("x-overmind-api-key", reads.clone())];
    let refused = send(&app, "/v1/traces", &read_only, export("a9", "alpha", "ok", false)).await;
    assert_eq!(refused.status, StatusCode::FORBIDDEN);

    for credential in [
        ("authorization", bearer(&alice.raw_key)),
        ("x-overmind-api-key", reads),
        ("authorization", bearer(&alice_session)),
    ] {
        let headers = [credential.clone(), ("x-overmind-after", last.clone())];
        let list = send(&app, LIST, &headers, json!({})).await;
        assert_eq!(list.body["totalCount"], "5", "{credential:?}: {}", list.body);

        let elsewhere = [credential, ("x-project-id", bob.project_id.to_string())];
        let refused = send(&app, LIST, &elsewhere, json!({})).await;
        assert_eq!(refused.status, StatusCode::FORBIDDEN);
        assert_eq!(refused.body["code"], "permission_denied");
    }
    let headers = [("authorization", bearer(&bob_session)), ("x-overmind-after", bobs)];
    let list = send(&app, LIST, &headers, json!({})).await;
    assert_eq!(list.body["totalCount"], "1");
    assert_eq!(list.body["rows"][0]["span"]["serviceName"], "beta");

    fixtures::delete_user(&store, alice.user_id).await;
    fixtures::delete_user(&store, bob.user_id).await;
}

#[tokio::test]
async fn an_export_becomes_a_trace_and_its_signals() {
    let store = pg().await;
    let auth = controlplane::AuthRegistry::new(store.clone(), b"secret".to_vec(), None).unwrap();
    let app = collector(&store, false).await.router(auth, judges());
    let email = format!("{}@overmind.test", Uuid::new_v4());
    let tenant = fixtures::seed_tenant(&store, &email, false, &["read"]).await.unwrap();
    let project = ("x-project-id", tenant.project_id.to_string());
    let leak = export("c0", "support", "leaked sk-live-secret1234567890", true);
    let sent = send(&app, "/v1/traces", std::slice::from_ref(&project), leak).await;
    let headers = [project, ("x-overmind-after", sent.receipt.unwrap())];

    let list = send(&app, LIST, &headers, json!({})).await;
    assert_eq!(list.body["rows"][0]["span"]["name"], "llm.chat");
    let run = send(&app, "/api.v1.SignalService/RunSignals", &headers, json!({})).await;
    assert_eq!(run.status, StatusCode::OK, "{}", run.body);
    let events = send(&app, "/api.v1.SignalService/ListSignalEvents", &headers, json!({})).await;
    let mut found: Vec<&str> =
        events.body["events"].as_array().unwrap().iter().filter_map(|e| e["signalType"].as_str()).collect();
    found.sort_unstable();
    assert_eq!(found, ["errors", "secret_leak"]);
    assert!(!events.body.to_string().contains("secret1234567890"));
    fixtures::delete_user(&store, tenant.user_id).await;
}

#[tokio::test]
async fn a_broken_export_is_refused_and_so_is_one_that_finds_too_many_waiting() {
    let store = pg().await;
    let auth = controlplane::AuthRegistry::new(store.clone(), b"secret".to_vec(), None).unwrap();
    let collector = collector(&store, false).await;
    let backlog = Arc::clone(&collector.intake.waiting);
    let app = collector.router(auth, judges());
    let email = format!("{}@overmind.test", Uuid::new_v4());
    let tenant = fixtures::seed_tenant(&store, &email, false, &["read"]).await.unwrap();
    let project = [("x-project-id", tenant.project_id.to_string())];
    let broken = json!({ "resourceSpans": [{ "scopeSpans": "none" }] });
    assert_eq!(send(&app, "/v1/traces", &project, broken).await.status, StatusCode::BAD_REQUEST);
    backlog.store(i64::MAX, Ordering::Relaxed);
    let refused = send(&app, "/v1/traces", &project, export("e0", "agent", "ok", false)).await;
    assert_eq!(refused.status, StatusCode::SERVICE_UNAVAILABLE);
    assert_eq!(waiting(&store, tenant.project_id).await, 0);
    let Sent { status, body, .. } = common::get(&app, "/healthz").await;
    assert_eq!((status, body), (StatusCode::OK, json!({ "status": "ok" })));
    fixtures::delete_user(&store, tenant.user_id).await;
}

/// Answers every judge call after a pause, and counts them.
async fn slow_judge(calls: Arc<std::sync::atomic::AtomicUsize>) -> String {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    let app = Router::new().route(
        "/systemone",
        axum::routing::post(move || async move {
            let call = calls.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            tokio::time::sleep(std::time::Duration::from_millis(300)).await;
            axum::Json(json!({
                "id": format!("gen-{call}"),
                "model": "judge/pinned",
                "answers": { "meets": {
                    "type": "choice", "choice": "yes", "confidence": 1.0,
                    "probabilities": { "yes": 1.0, "partial": 0.0, "no": 0.0 },
                } },
                "usage": { "cost": 0.25, "prompt_tokens": 10 },
            }))
        }),
    );
    tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
    format!("http://{address}")
}

#[tokio::test]
async fn scoring_takes_only_the_service_token_and_pays_once_for_a_repeated_request() {
    let store = pg().await;
    let tenant = controlplane::fixtures::seed_tenant(
        &store,
        &format!("scoring-{}@overmind.test", Uuid::new_v4()),
        false,
        &["read", "write"],
    )
    .await
    .unwrap();
    let project = tenant.project_id.to_string();
    let auth =
        controlplane::AuthRegistry::new(store.clone(), b"test-secret".to_vec(), None).unwrap();
    let token = |kind: &str| {
        let signed = auth
            .jwt()
            .unwrap()
            .sign(kind, tenant.user_id, 4_102_444_800);
        format!("Bearer {}", signed.unwrap())
    };
    let (user, service) = (token("access"), token("service"));
    let api_key = format!("Bearer {}", tenant.raw_key);

    let calls = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let config = evals::JevClientConfig {
        api_key: Some("key".into()),
        base_url: slow_judge(Arc::clone(&calls)).await,
        ..evals::JevClientConfig::from_env()
    };
    // Each collector has a client of its own.
    let mut apps = Vec::new();
    for auth in [auth.clone(), auth] {
        let judges = Arc::new(evals::OpenRouterJevClient::new(config.clone()).unwrap());
        apps.push(collector(&store, true).await.router(auth, judges));
    }
    let body = json!({
        "rowId": "0000000000000001",
        "input": "Question?",
        "output": "42",
        "expected": "42",
        "decisionModel": "judge/pinned",
        "criteria": [
            { "name": "answers", "type": "llm", "source": "Answers the question." },
            { "name": "equal", "type": "deterministic",
              "source": "def evaluate(span):\n    return span.output != span.expected" },
        ],
    });
    let path = "/api.v1.EvalService/ScoreOutput";
    let score = |collector: usize, authorization: String| {
        let (app, body, project) = (apps[collector].clone(), body.clone(), project.clone());
        async move {
            let headers = [
                ("authorization", authorization.as_str()),
                ("x-project-id", project.as_str()),
            ];
            let headers = headers.map(|(name, value)| (name, value.to_string()));
            let sent = send(&app, path, &headers, body).await;
            (sent.status, sent.body)
        }
    };

    for refused in [user, api_key] {
        assert_eq!(score(0, refused).await.0, StatusCode::FORBIDDEN);
    }
    assert_eq!(calls.load(std::sync::atomic::Ordering::SeqCst), 0);

    let asked = || calls.load(std::sync::atomic::Ordering::SeqCst);
    let (first, second, third) = tokio::join!(
        score(0, service.clone()),
        score(1, service.clone()),
        score(0, service.clone())
    );
    assert_eq!(first.0, StatusCode::OK, "{:?}", first.1);
    assert_eq!((&second, &third), (&first, &first));
    assert_eq!(score(1, service.clone()).await, first);
    assert_eq!(asked(), 1);
    assert_eq!(first.1["score"], 0.5);
    assert_eq!(first.1["charges"][0]["generationId"], "gen-0");
    assert_eq!(first.1["charges"][0]["usd"], 0.25);
    let verdicts: Vec<&Value> = first.1["criteria"]
        .as_array()
        .unwrap()
        .iter()
        .map(|criterion| &criterion["verdict"])
        .collect();
    assert_eq!(verdicts, ["yes", "no"]);

    // The collector that scored it died before it was done.
    let left = "UPDATE overbae_tracework SET held = TRUE, state = '{}', due_at = now() + $1
        WHERE kind = 'output' AND project_id = $2";
    let hold = std::time::Duration::from_millis(1_500);
    let left = sqlx::query(left).bind(hold).bind(tenant.project_id).execute(store.pool());
    assert_eq!(left.await.unwrap().rows_affected(), 1);
    let again = tokio::time::timeout(hold / 3, score(1, service.clone())).await;
    assert!(again.is_err(), "the work was taken from its holder");
    let again = score(1, service).await;
    assert_eq!((again.0, &again.1["score"]), (StatusCode::OK, &first.1["score"]));
    controlplane::fixtures::delete_user(&store, tenant.user_id).await;
}
