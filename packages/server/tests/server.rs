use std::{
    sync::Arc,
    time::{SystemTime, UNIX_EPOCH},
};

use axum::{
    Router,
    body::{Body, to_bytes},
    http::{Request, StatusCode},
};
use graph::{GraphBuilder, GraphStore};
use serde_json::{Value, json};
use signals::{SignalRunner, SignalStore};
use tower::ServiceExt;

const TRACE_ERR: &str = "0af7651916cd43dd8448eb211c80319c";
const TRACE_SLOW: &str = "4bf92f3577b34da6a3ce929d0e0e4736";

fn test_app() -> Router {
    let trace_store = otel::Store::in_memory().unwrap();
    let signal_store = SignalStore::in_memory().unwrap();
    let runner = Arc::new(SignalRunner::new(
        Arc::new(trace_store.clone()),
        signal_store.clone(),
    ));
    let graph_store = GraphStore::in_memory().unwrap();
    let graph_builder = Arc::new(GraphBuilder::new(
        Arc::new(trace_store.clone()),
        graph_store.clone(),
        30,
    ));
    server::router(
        trace_store,
        signal_store,
        runner,
        graph_store,
        graph_builder,
    )
}

async fn post_json(app: &Router, path: &str, body: Value) -> (StatusCode, Value) {
    let response = app
        .clone()
        .oneshot(
            Request::post(path)
                .header("content-type", "application/json")
                .body(Body::from(serde_json::to_vec(&body).unwrap()))
                .unwrap(),
        )
        .await
        .unwrap();
    let status = response.status();
    let bytes = to_bytes(response.into_body(), usize::MAX).await.unwrap();
    (status, serde_json::from_slice(&bytes).unwrap())
}

fn now_ns() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_nanos() as u64
}

#[tokio::test]
async fn ingests_traces_runs_signals_and_serves_signal_rpcs() {
    let app = test_app();

    let t0 = now_ns() - 10_000_000_000;
    let export = json!({
        "resourceSpans": [{
            "resource": {"attributes": [
                {"key": "service.name", "value": {"stringValue": "support-agent"}}
            ]},
            "scopeSpans": [{
                "scope": {"name": "agent", "version": "1.0"},
                "spans": [
                    {
                        "traceId": TRACE_ERR,
                        "spanId": "1111111111111111",
                        "name": "llm.chat",
                        "kind": 1,
                        "startTimeUnixNano": t0.to_string(),
                        "endTimeUnixNano": (t0 + 500_000_000).to_string(),
                        "status": {"code": 2, "message": "upstream 502"},
                        "attributes": [
                            {"key": "gen_ai.request.model", "value": {"stringValue": "openai/gpt-5-mini"}},
                            {"key": "overmind.output", "value": {"stringValue": "leaked sk-live-secret1234567890"}}
                        ]
                    },
                    {
                        "traceId": TRACE_SLOW,
                        "spanId": "2222222222222222",
                        "name": "agent.run",
                        "kind": 1,
                        "startTimeUnixNano": t0.to_string(),
                        "endTimeUnixNano": (t0 + 7_000_000_000).to_string(),
                        "status": {"code": 1},
                        "attributes": [
                            {"key": "gen_ai.request.model", "value": {"stringValue": "openai/gpt-5-mini"}}
                        ]
                    }
                ]
            }]
        }]
    });

    let (status, _) = post_json(&app, "/api/v1/traces", export).await;
    assert_eq!(status, StatusCode::OK);

    // TraceService is still mounted on the same router.
    let (status, traces) = post_json(&app, "/api.v1.TraceService/ListTraces", json!({})).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(traces["totalCount"], "2");

    // RunSignals evaluates rules over ingested traces.
    let (status, run) = post_json(&app, "/api.v1.SignalService/RunSignals", json!({})).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(run["createdCount"], "3"); // errors, secret_leak, slow_trace

    // ListSignalEvents returns all 3 events with redacted secret evidence.
    let (status, list) = post_json(
        &app,
        "/api.v1.SignalService/ListSignalEvents",
        json!({}),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(list["totalCount"], "3");
    assert_eq!(list["unseenCount"], "3");

    let secret_event = list["events"]
        .as_array()
        .unwrap()
        .iter()
        .find(|e| e["signalType"] == "secret_leak")
        .unwrap();
    let evidence_out = secret_event["details"]["evidence"][0]["output"]
        .as_str()
        .unwrap();
    assert!(!evidence_out.contains("sk-live-secret1234567890"));
    assert!(evidence_out.contains("[REDACTED]"));

    // GetSignalInsights aggregates counts and daily series.
    let (status, insights) = post_json(
        &app,
        "/api.v1.SignalService/GetSignalInsights",
        json!({"days": 14}),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(insights["totalEvents"], "3");
    assert_eq!(insights["totalUnseen"], "3");
    assert_eq!(insights["insights"].as_array().unwrap().len(), 3);

    // SetSignalSubscription disables slow_trace globally and ListSignalCatalog reflects it.
    let (status, sub) = post_json(
        &app,
        "/api.v1.SignalService/SetSignalSubscription",
        json!({
            "serviceName": "",
            "signalType": "slow_trace",
            "enabled": false,
            "config": {"threshold_ms": 8000}
        }),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    // Proto3 JSON omits false booleans; absent means false.
    assert!(!sub["subscription"]["enabled"].as_bool().unwrap_or(false));

    let (status, catalog) = post_json(
        &app,
        "/api.v1.SignalService/ListSignalCatalog",
        json!({}),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    let slow_item = catalog["items"]
        .as_array()
        .unwrap()
        .iter()
        .find(|i| i["signalType"] == "slow_trace")
        .unwrap();
    assert!(!slow_item["enabled"].as_bool().unwrap_or(false));

    // MarkSignalsSeen marks one event seen, then marks all remaining seen.
    let first_id = list["events"][0]["id"].as_str().unwrap();
    let (status, marked) = post_json(
        &app,
        "/api.v1.SignalService/MarkSignalsSeen",
        json!({"ids": [first_id]}),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(marked["updatedCount"], "1");

    let (status, marked_all) = post_json(
        &app,
        "/api.v1.SignalService/MarkSignalsSeen",
        json!({"markAll": true}),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(marked_all["updatedCount"], "2");

    let (_, after) = post_json(
        &app,
        "/api.v1.SignalService/ListSignalEvents",
        json!({"unseenOnly": true}),
    )
    .await;
    assert_eq!(after["totalCount"].as_str().unwrap_or("0"), "0");
}

#[tokio::test]
async fn custom_signal_crud_test_run_insights_and_delete() {
    let app = test_app();

    let t0 = now_ns() - 5_000_000_000;
    let export = json!({
        "resourceSpans": [{
            "resource": {"attributes": [
                {"key": "service.name", "value": {"stringValue": "checkout-agent"}}
            ]},
            "scopeSpans": [{
                "scope": {"name": "agent", "version": "1.0"},
                "spans": [
                    {
                        "traceId": TRACE_ERR,
                        "spanId": "aaaa111111111111",
                        "name": "llm.chat",
                        "kind": 1,
                        "startTimeUnixNano": t0.to_string(),
                        "endTimeUnixNano": (t0 + 1_200_000_000).to_string(),
                        "status": {"code": 1},
                        "attributes": [
                            {"key": "gen_ai.operation.name", "value": {"stringValue": "chat"}},
                            {"key": "gen_ai.request.model", "value": {"stringValue": "openai/gpt-5-mini"}},
                            {"key": "overmind.output", "value": {"stringValue": "Sorry, I cannot process this refund."}},
                            {"key": "checkout.region", "value": {"stringValue": "eu-west"}}
                        ]
                    },
                    {
                        "traceId": TRACE_SLOW,
                        "spanId": "bbbb222222222222",
                        "name": "llm.chat",
                        "kind": 1,
                        "startTimeUnixNano": t0.to_string(),
                        "endTimeUnixNano": (t0 + 250_000_000).to_string(),
                        "status": {"code": 1},
                        "attributes": [
                            {"key": "gen_ai.operation.name", "value": {"stringValue": "chat"}},
                            {"key": "gen_ai.request.model", "value": {"stringValue": "openai/gpt-5-mini"}},
                            {"key": "overmind.output", "value": {"stringValue": "Order confirmed."}},
                            {"key": "checkout.region", "value": {"stringValue": "us-east"}}
                        ]
                    }
                ]
            }]
        }]
    });
    let (status, _) = post_json(&app, "/api/v1/traces", export).await;
    assert_eq!(status, StatusCode::OK);

    // Invalid custom signal returns 400 InvalidArgument.
    let (status, err_body) = post_json(
        &app,
        "/api.v1.SignalService/CreateCustomSignal",
        json!({
            "signalType": "errors",
            "title": "Reserved slug",
            "severity": "high",
            "spec": {
                "scope": "span",
                "matchMode": "all",
                "conditions": [{"field": "duration_ms", "op": "gt", "value": "100"}]
            }
        }),
    )
    .await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(err_body["code"], "invalid_argument");

    // Dry-run TestCustomSignal previews matches without persisting events.
    let (status, test_res) = post_json(
        &app,
        "/api.v1.SignalService/TestCustomSignal",
        json!({
            "title": "EU refund refusal",
            "severity": "high",
            "windowDays": 30,
            "spec": {
                "scope": "span",
                "filters": {
                    "serviceName": "checkout-agent",
                    "spanType": "llm"
                },
                "matchMode": "all",
                "conditions": [
                    {"field": "output", "op": "regex", "value": "(?i)cannot process"},
                    {"field": "attr:checkout.region", "op": "eq", "value": "eu-west"}
                ]
            }
        }),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(test_res["scannedGroups"], 2);
    assert_eq!(test_res["matchedGroups"], 1);
    assert_eq!(test_res["samples"][0]["traceId"], TRACE_ERR);

    // CreateCustomSignal persists definition and exposes it in ListSignalCatalog.
    let (status, created) = post_json(
        &app,
        "/api.v1.SignalService/CreateCustomSignal",
        json!({
            "signalType": "eu_refund_refusal",
            "title": "EU refund refusal",
            "description": "Detects EU checkout refund refusals",
            "severity": "high",
            "remedy": "Escalate to EU support queue",
            "enabled": true,
            "spec": {
                "scope": "span",
                "filters": {
                    "serviceName": "checkout-agent",
                    "spanType": "llm"
                },
                "matchMode": "all",
                "conditions": [
                    {"field": "output", "op": "regex", "value": "(?i)cannot process"},
                    {"field": "attr:checkout.region", "op": "eq", "value": "eu-west"}
                ]
            }
        }),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(created["item"]["signalType"], "eu_refund_refusal");
    assert_eq!(created["item"]["isCustom"], true);
    assert_eq!(created["item"]["category"], "custom");

    let (status, catalog) = post_json(
        &app,
        "/api.v1.SignalService/ListSignalCatalog",
        json!({}),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    let catalog_items = catalog["items"].as_array().unwrap();
    assert!(catalog_items.len() >= 17); // 16 built-in + 1 custom
    assert!(
        catalog_items
            .iter()
            .any(|i| i["signalType"] == "eu_refund_refusal" && i["isCustom"] == true)
    );

    // RunSignals fires the custom signal.
    let (status, run) = post_json(&app, "/api.v1.SignalService/RunSignals", json!({})).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(run["createdCount"], "1");

    // GetSignalInsights and ListSignalEvents return it with custom metadata.
    let (status, insights) = post_json(
        &app,
        "/api.v1.SignalService/GetSignalInsights",
        json!({"days": 30}),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    let custom_insight = insights["insights"]
        .as_array()
        .unwrap()
        .iter()
        .find(|i| i["signalType"] == "eu_refund_refusal")
        .unwrap();
    assert_eq!(custom_insight["title"], "EU refund refusal");
    assert_eq!(custom_insight["isCustom"], true);
    assert_eq!(custom_insight["category"], "custom");

    let (status, events) = post_json(
        &app,
        "/api.v1.SignalService/ListSignalEvents",
        json!({"signalType": "eu_refund_refusal"}),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(events["totalCount"], "1");
    assert_eq!(events["events"][0]["traceId"], TRACE_ERR);

    // UpdateCustomSignal changes spec, clears stale events, and re-evaluates cleanly.
    let (status, updated) = post_json(
        &app,
        "/api.v1.SignalService/UpdateCustomSignal",
        json!({
            "signalType": "eu_refund_refusal",
            "title": "US refund refusal",
            "description": "Checks US region instead",
            "severity": "medium",
            "remedy": "Review US policy",
            "enabled": true,
            "spec": {
                "scope": "span",
                "filters": { "serviceName": "checkout-agent" },
                "matchMode": "all",
                "conditions": [
                    {"field": "attr:checkout.region", "op": "eq", "value": "us-east"},
                    {"field": "duration_ms", "op": "gte", "value": "200"}
                ]
            }
        }),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(updated["item"]["title"], "US refund refusal");

    let (status, run2) = post_json(&app, "/api.v1.SignalService/RunSignals", json!({})).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(run2["createdCount"], "1");

    let (status, events2) = post_json(
        &app,
        "/api.v1.SignalService/ListSignalEvents",
        json!({"signalType": "eu_refund_refusal"}),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(events2["totalCount"], "1");
    assert_eq!(events2["events"][0]["traceId"], TRACE_SLOW);

    // DeleteCustomSignal removes definition and cleans up its events.
    let (status, deleted) = post_json(
        &app,
        "/api.v1.SignalService/DeleteCustomSignal",
        json!({"signalType": "eu_refund_refusal"}),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(deleted["deleted"], true);

    let (status, events_after) = post_json(
        &app,
        "/api.v1.SignalService/ListSignalEvents",
        json!({"signalType": "eu_refund_refusal"}),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(events_after["totalCount"].as_str().unwrap_or("0"), "0");
}

#[tokio::test]
async fn ingests_multi_path_traces_with_loops_and_serves_graph_rpcs() {
    let app = test_app();
    let t0 = now_ns() - 10_000_000_000;

    let trace_loop = "11111111111111111111111111111111";
    let trace_linear = "22222222222222222222222222222222";
    let trace_other_svc = "33333333333333333333333333333333";

    // Trace 1 (support-agent): agent.run -> llm.chat -> tool:search_kb -> llm.chat (loop!) -> output:stop
    // Includes code context, tokens, cost, and evals.
    // Trace 2 (support-agent): agent.run -> llm.chat -> output:stop (no loop, no evals -> avgEvalScore absent).
    // Trace 3 (billing-agent): billing.run -> output:done
    let export = json!({
        "resourceSpans": [
            {
                "resource": {"attributes": [
                    {"key": "service.name", "value": {"stringValue": "support-agent"}}
                ]},
                "scopeSpans": [{
                    "scope": {"name": "agent", "version": "1.0"},
                    "spans": [
                        {
                            "traceId": trace_loop,
                            "spanId": "0000000000000001",
                            "name": "agent.run",
                            "kind": 1,
                            "startTimeUnixNano": t0.to_string(),
                            "endTimeUnixNano": (t0 + 900_000_000).to_string(),
                            "status": {"code": 1},
                            "attributes": [
                                {"key": "overmind.span.type", "value": {"stringValue": "agent"}},
                                {"key": "code.filepath", "value": {"stringValue": "src/support.py"}},
                                {"key": "code.function", "value": {"stringValue": "handle_ticket"}},
                                {"key": "overmind.capability.id", "value": {"stringValue": "cap.support.triage"}},
                                {"key": "overmind.score.helpfulness", "value": {"doubleValue": 0.92}}
                            ]
                        },
                        {
                            "traceId": trace_loop,
                            "spanId": "0000000000000002",
                            "parentSpanId": "0000000000000001",
                            "name": "llm.chat",
                            "kind": 3,
                            "startTimeUnixNano": (t0 + 50_000_000).to_string(),
                            "endTimeUnixNano": (t0 + 250_000_000).to_string(),
                            "status": {"code": 1},
                            "attributes": [
                                {"key": "gen_ai.operation.name", "value": {"stringValue": "chat"}},
                                {"key": "gen_ai.request.model", "value": {"stringValue": "openai/gpt-5-mini"}},
                                {"key": "gen_ai.usage.input_tokens", "value": {"intValue": "200"}},
                                {"key": "gen_ai.usage.output_tokens", "value": {"intValue": "50"}},
                                {"key": "gen_ai.usage.total_tokens", "value": {"intValue": "250"}},
                                {"key": "overmind.cost", "value": {"doubleValue": 0.002}}
                            ]
                        },
                        {
                            "traceId": trace_loop,
                            "spanId": "0000000000000003",
                            "parentSpanId": "0000000000000001",
                            "name": "execute_tool",
                            "kind": 1,
                            "startTimeUnixNano": (t0 + 260_000_000).to_string(),
                            "endTimeUnixNano": (t0 + 460_000_000).to_string(),
                            "status": {"code": 1},
                            "attributes": [
                                {"key": "gen_ai.tool.name", "value": {"stringValue": "search_kb"}},
                                {"key": "code.filepath", "value": {"stringValue": "src/tools/kb.py"}}
                            ]
                        },
                        {
                            "traceId": trace_loop,
                            "spanId": "0000000000000004",
                            "parentSpanId": "0000000000000001",
                            "name": "llm.chat",
                            "kind": 3,
                            "startTimeUnixNano": (t0 + 480_000_000).to_string(),
                            "endTimeUnixNano": (t0 + 800_000_000).to_string(),
                            "status": {"code": 1},
                            "attributes": [
                                {"key": "gen_ai.operation.name", "value": {"stringValue": "chat"}},
                                {"key": "gen_ai.request.model", "value": {"stringValue": "openai/gpt-5-mini"}},
                                {"key": "gen_ai.usage.input_tokens", "value": {"intValue": "300"}},
                                {"key": "gen_ai.usage.output_tokens", "value": {"intValue": "100"}},
                                {"key": "gen_ai.usage.total_tokens", "value": {"intValue": "400"}},
                                {"key": "overmind.cost", "value": {"doubleValue": 0.003}},
                                {"key": "overmind.output.label", "value": {"stringValue": "stop"}}
                            ]
                        },
                        {
                            "traceId": trace_linear,
                            "spanId": "0000000000000011",
                            "name": "agent.run",
                            "kind": 1,
                            "startTimeUnixNano": (t0 + 1_000_000_000).to_string(),
                            "endTimeUnixNano": (t0 + 1_400_000_000).to_string(),
                            "status": {"code": 1},
                            "attributes": [
                                {"key": "overmind.span.type", "value": {"stringValue": "agent"}}
                            ]
                        },
                        {
                            "traceId": trace_linear,
                            "spanId": "0000000000000012",
                            "parentSpanId": "0000000000000011",
                            "name": "llm.chat",
                            "kind": 3,
                            "startTimeUnixNano": (t0 + 1_050_000_000).to_string(),
                            "endTimeUnixNano": (t0 + 1_350_000_000).to_string(),
                            "status": {"code": 1},
                            "attributes": [
                                {"key": "gen_ai.operation.name", "value": {"stringValue": "chat"}},
                                {"key": "gen_ai.request.model", "value": {"stringValue": "openai/gpt-5-mini"}},
                                {"key": "overmind.output.label", "value": {"stringValue": "stop"}}
                            ]
                        }
                    ]
                }]
            },
            {
                "resource": {"attributes": [
                    {"key": "service.name", "value": {"stringValue": "billing-agent"}}
                ]},
                "scopeSpans": [{
                    "scope": {"name": "billing", "version": "1.0"},
                    "spans": [
                        {
                            "traceId": trace_other_svc,
                            "spanId": "0000000000000021",
                            "name": "billing.run",
                            "kind": 1,
                            "startTimeUnixNano": (t0 + 2_000_000_000).to_string(),
                            "endTimeUnixNano": (t0 + 2_200_000_000).to_string(),
                            "status": {"code": 1},
                            "attributes": [
                                {"key": "overmind.output.label", "value": {"stringValue": "done"}}
                            ]
                        }
                    ]
                }]
            }
        ]
    });

    let (status, _) = post_json(&app, "/v1/traces", export).await;
    assert_eq!(status, StatusCode::OK);

    // RebuildGraph triggers builder.amend_once() and returns AmendReport.
    let (status, rebuild) = post_json(&app, "/api.v1.GraphService/RebuildGraph", json!({})).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(rebuild["scannedTraces"], "3");
    assert_eq!(rebuild["amendedTraces"], "3");
    assert_eq!(rebuild["totalPaths"], "3");
    assert_eq!(rebuild["revision"], "1");

    // GetGraph returns merged nodes, loop edges, all 3 distinct paths, and codebase context.
    let (status, graph) = post_json(&app, "/api.v1.GraphService/GetGraph", json!({})).await;
    assert_eq!(status, StatusCode::OK);
    let nodes = graph["nodes"].as_array().unwrap();
    let edges = graph["edges"].as_array().unwrap();
    let paths = graph["paths"].as_array().unwrap();
    assert_eq!(paths.len(), 3);
    assert_eq!(graph["context"]["totalTraces"], "3");
    assert_eq!(graph["context"]["revision"], "1");

    // Merged agent.run and llm.chat nodes appear across both support-agent traces.
    let llm_node = nodes
        .iter()
        .find(|n| n["nodeId"] == "llm:llm.chat")
        .unwrap();
    assert_eq!(llm_node["traceCount"], "2");
    assert_eq!(llm_node["spanCount"], "3");

    // Loop edge from tool:search_kb back to llm:llm.chat is marked isLoop=true.
    assert!(edges.iter().any(|e| {
        e["fromNodeId"] == "tool:search_kb"
            && e["toNodeId"] == "llm:llm.chat"
            && e["isLoop"] == true
    }));

    // ListPaths filters by service_name and node_id.
    let (status, filtered) = post_json(
        &app,
        "/api.v1.GraphService/ListPaths",
        json!({"serviceName": "support-agent", "nodeId": "tool:search_kb"}),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    let filtered_paths = filtered["paths"].as_array().unwrap();
    assert_eq!(filtered_paths.len(), 1);
    let loop_path_id = filtered_paths[0]["pathId"].as_str().unwrap();

    // GetPathDetail for looped path returns LLM calls, tool calls, evals, code context, and trace.
    let (status, detail) = post_json(
        &app,
        "/api.v1.GraphService/GetPathDetail",
        json!({"pathId": loop_path_id, "traceLimit": 10}),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(detail["path"]["hasLoops"], true);
    assert_eq!(detail["path"]["loopCount"], 1);
    assert!((detail["path"]["avgEvalScore"].as_f64().unwrap() - 0.92).abs() < 1e-6);
    assert!((detail["shareOfTraces"].as_f64().unwrap() - (1.0 / 3.0)).abs() < 1e-6);
    assert_eq!(detail["llmCalls"].as_array().unwrap().len(), 1);
    assert_eq!(detail["llmCalls"][0]["callCount"], "2");
    assert_eq!(detail["llmCalls"][0]["model"], "openai/gpt-5-mini");
    assert_eq!(detail["toolCalls"].as_array().unwrap().len(), 1);
    assert_eq!(detail["toolCalls"][0]["toolName"], "search_kb");
    assert_eq!(detail["evals"].as_array().unwrap().len(), 1);
    assert_eq!(detail["evals"][0]["name"], "helpfulness");
    assert_eq!(detail["traces"].as_array().unwrap().len(), 1);
    assert_eq!(detail["traces"][0]["traceId"], trace_loop);
    assert!(
        detail["codeContext"]["capabilities"]
            .as_array()
            .unwrap()
            .iter()
            .any(|v| v == "cap.support.triage")
    );

    // Path without evals keeps avgEvalScore absent (never zero-filled).
    let linear_path = paths
        .iter()
        .find(|p| {
            !p["hasLoops"].as_bool().unwrap_or(false) && p["services"][0] == "support-agent"
        })
        .unwrap();
    assert!(linear_path.get("avgEvalScore").is_none());

    // GetPathDetail for unknown path returns NotFound.
    let (status, not_found) = post_json(
        &app,
        "/api.v1.GraphService/GetPathDetail",
        json!({"pathId": "nonexistent-path"}),
    )
    .await;
    assert_eq!(status, StatusCode::NOT_FOUND);
    assert_eq!(not_found["code"], "not_found");
}

#[tokio::test]
async fn serves_healthz_and_static_spa_alongside_connect_rpcs() {
    let tmp_dir = std::env::temp_dir().join(format!(
        "overmind_static_test_{}_{}",
        std::process::id(),
        now_ns()
    ));
    std::fs::create_dir_all(&tmp_dir).unwrap();
    std::fs::write(
        tmp_dir.join("index.html"),
        "<!doctype html><html><title>overmind</title></html>",
    )
    .unwrap();

    let trace_store = otel::Store::in_memory().unwrap();
    let signal_store = SignalStore::in_memory().unwrap();
    let runner = Arc::new(SignalRunner::new(
        Arc::new(trace_store.clone()),
        signal_store.clone(),
    ));
    let graph_store = GraphStore::in_memory().unwrap();
    let graph_builder = Arc::new(GraphBuilder::new(
        Arc::new(trace_store.clone()),
        graph_store.clone(),
        30,
    ));

    let app = server::router_with_options(
        trace_store,
        signal_store,
        runner,
        graph_store,
        graph_builder,
        None,
        Some(tmp_dir.clone()),
    );

    // GET /healthz returns 200 OK {"status":"ok"}
    let health = app
        .clone()
        .oneshot(Request::get("/healthz").body(Body::empty()).unwrap())
        .await
        .unwrap();
    assert_eq!(health.status(), StatusCode::OK);
    let health_body: Value = serde_json::from_slice(
        &to_bytes(health.into_body(), usize::MAX).await.unwrap(),
    )
    .unwrap();
    assert_eq!(health_body, json!({"status": "ok"}));

    // GET / and SPA fallback /traces serve index.html
    for path in ["/", "/traces", "/graph"] {
        let resp = app
            .clone()
            .oneshot(Request::get(path).body(Body::empty()).unwrap())
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK, "path {path}");
        let html = String::from_utf8(
            to_bytes(resp.into_body(), usize::MAX)
                .await
                .unwrap()
                .to_vec(),
        )
        .unwrap();
        assert!(html.contains("<title>overmind</title>"));
    }

    // ConnectRPC still works alongside ServeDir fallback
    let (status, traces) = post_json(&app, "/api.v1.TraceService/ListTraces", json!({})).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(traces["totalCount"].as_str().unwrap_or("0"), "0");

    let (status, catalog) = post_json(
        &app,
        "/api.v1.SignalService/ListSignalCatalog",
        json!({}),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert!(!catalog["items"].as_array().unwrap().is_empty());

    let _ = std::fs::remove_dir_all(&tmp_dir);
}

async fn send_json(
    app: &Router,
    method: &str,
    path: &str,
    headers: &[(&str, &str)],
    body: Option<Value>,
) -> (StatusCode, Value) {
    let mut builder = Request::builder().method(method).uri(path);
    for (k, v) in headers {
        builder = builder.header(*k, *v);
    }
    let req = if let Some(b) = body {
        builder
            .header("content-type", "application/json")
            .body(Body::from(serde_json::to_vec(&b).unwrap()))
            .unwrap()
    } else {
        builder.body(Body::empty()).unwrap()
    };
    let response = app.clone().oneshot(req).await.unwrap();
    let status = response.status();
    let bytes = to_bytes(response.into_body(), usize::MAX).await.unwrap();
    let parsed = if bytes.is_empty() {
        Value::Null
    } else {
        serde_json::from_slice(&bytes).unwrap_or_else(|_| json!({ "raw": String::from_utf8_lossy(&bytes) }))
    };
    (status, parsed)
}

fn single_trace_export(trace_id: &str, span_id: &str, service_name: &str, output: &str, error: bool) -> Value {
    let t0 = now_ns() - 5_000_000_000;
    json!({
        "resourceSpans": [{
            "resource": {"attributes": [
                {"key": "service.name", "value": {"stringValue": service_name}}
            ]},
            "scopeSpans": [{
                "scope": {"name": "agent", "version": "1.0"},
                "spans": [{
                    "traceId": trace_id,
                    "spanId": span_id,
                    "name": "llm.chat",
                    "kind": 1,
                    "startTimeUnixNano": t0.to_string(),
                    "endTimeUnixNano": (t0 + 400_000_000).to_string(),
                    "status": {"code": if error { 2 } else { 1 }, "message": if error { "boom" } else { "" }},
                    "attributes": [
                        {"key": "gen_ai.operation.name", "value": {"stringValue": "chat"}},
                        {"key": "gen_ai.request.model", "value": {"stringValue": "openai/gpt-5-mini"}},
                        {"key": "overmind.output", "value": {"stringValue": output}},
                        {"key": "overmind.output.label", "value": {"stringValue": "done"}}
                    ]
                }]
            }]
        }]
    })
}

#[tokio::test]
async fn multi_project_isolation_single_duckdb_per_project_and_controlplane_api() {
    let tmp_dir = std::env::temp_dir().join(format!(
        "overmind_multiproj_test_{}_{}",
        std::process::id(),
        now_ns()
    ));
    std::fs::create_dir_all(&tmp_dir).unwrap();

    let cp_path = tmp_dir.join("controlplane.sqlite");
    let controlplane = controlplane::ControlPlaneStore::open(&cp_path).unwrap();
    let default_proj = controlplane.ensure_default_project().unwrap();

    let pool_cfg = server::ProjectPoolConfig {
        data_dir: tmp_dir.clone(),
        max_open: 8,
        ingest_buffered: false,
        default_project_id: Some(default_proj.id.clone()),
        ..Default::default()
    };
    let pool = Arc::new(server::ProjectStorePool::new(pool_cfg));
    let auth = controlplane::AuthRegistry::new(controlplane.clone(), b"test-secret".to_vec()).unwrap();
    let app = server::multi_project_router(
        controlplane,
        auth,
        Arc::clone(&pool),
        default_proj.id.clone(),
        false,
        None,
    );

    // 1. Register user and receive session token.
    let (status, reg) = send_json(
        &app,
        "POST",
        "/api/controlplane/auth/register",
        &[],
        Some(json!({
            "email": "founder@overmind.dev",
            "password": "correct-horse-battery",
            "display_name": "Founder"
        })),
    )
    .await;
    assert_eq!(status, StatusCode::CREATED);
    let session_token = reg["session_token"].as_str().unwrap().to_string();
    assert!(session_token.starts_with("om_sess_"));
    let auth_header = format!("Bearer {session_token}");

    // 2. Create Project A and Project B with distinct ULIDs.
    let (status, res_a) = send_json(
        &app,
        "POST",
        "/api/controlplane/projects",
        &[("authorization", &auth_header)],
        Some(json!({ "name": "Alpha Agent", "slug": "alpha-agent" })),
    )
    .await;
    assert_eq!(status, StatusCode::CREATED);
    let proj_a = res_a["project"]["id"].as_str().unwrap().to_string();
    assert!(controlplane::is_valid_ulid(&proj_a));

    let (status, res_b) = send_json(
        &app,
        "POST",
        "/api/controlplane/projects",
        &[("authorization", &auth_header)],
        Some(json!({ "name": "Beta Agent", "slug": "beta-agent" })),
    )
    .await;
    assert_eq!(status, StatusCode::CREATED);
    let proj_b = res_b["project"]["id"].as_str().unwrap().to_string();
    assert!(controlplane::is_valid_ulid(&proj_b));
    assert_ne!(proj_a, proj_b);

    // 3. Create API Key A and API Key B.
    let (status, key_a_res) = send_json(
        &app,
        "POST",
        &format!("/api/controlplane/projects/{proj_a}/api-keys"),
        &[("authorization", &auth_header)],
        Some(json!({ "name": "alpha-ingest" })),
    )
    .await;
    assert_eq!(status, StatusCode::CREATED);
    let key_a = key_a_res["raw_key"].as_str().unwrap().to_string();

    let (status, key_b_res) = send_json(
        &app,
        "POST",
        &format!("/api/controlplane/projects/{proj_b}/api-keys"),
        &[("authorization", &auth_header)],
        Some(json!({ "name": "beta-ingest" })),
    )
    .await;
    assert_eq!(status, StatusCode::CREATED);
    let key_b = key_b_res["raw_key"].as_str().unwrap().to_string();

    // 4. Ingest Trace 1 via Bearer Key A and Trace 2 via Bearer Key B.
    let trace_a = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    let trace_b = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";

    let bearer_a = format!("Bearer {key_a}");
    let (status, _) = send_json(
        &app,
        "POST",
        "/v1/traces",
        &[("authorization", &bearer_a)],
        Some(single_trace_export(
            trace_a,
            "1111111111111111",
            "alpha-svc",
            "alpha error output",
            true,
        )),
    )
    .await;
    assert_eq!(status, StatusCode::OK);

    let bearer_b = format!("Bearer {key_b}");
    let (status, _) = send_json(
        &app,
        "POST",
        "/api/v1/traces",
        &[("authorization", &bearer_b)],
        Some(single_trace_export(
            trace_b,
            "2222222222222222",
            "beta-svc",
            "leaked sk-live-secret9876543210",
            false,
        )),
    )
    .await;
    assert_eq!(status, StatusCode::OK);

    // 5. Verify TWO separate <ulid>.duckdb files exist under <tmp>/projects/
    //    and ZERO separate signals.duckdb or graph.duckdb files exist anywhere.
    let db_a = tmp_dir.join("projects").join(format!("{proj_a}.duckdb"));
    let db_b = tmp_dir.join("projects").join(format!("{proj_b}.duckdb"));
    assert!(db_a.exists(), "expected {}", db_a.display());
    assert!(db_b.exists(), "expected {}", db_b.display());
    assert!(!tmp_dir.join("signals.duckdb").exists());
    assert!(!tmp_dir.join("graph.duckdb").exists());
    assert!(!tmp_dir.join("projects").join("signals.duckdb").exists());
    assert!(!tmp_dir.join("projects").join("graph.duckdb").exists());

    // 6. Verify ListTraces, RunSignals/ListSignalEvents, and RebuildGraph/GetGraph
    //    are strictly isolated by X-Project-Id.
    let (status, traces_a) = send_json(
        &app,
        "POST",
        "/api.v1.TraceService/ListTraces",
        &[("x-project-id", &proj_a)],
        Some(json!({})),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(traces_a["totalCount"], "1");
    assert_eq!(traces_a["rows"][0]["span"]["traceId"], trace_a);
    assert_eq!(traces_a["rows"][0]["span"]["serviceName"], "alpha-svc");

    let (status, traces_b) = send_json(
        &app,
        "POST",
        "/api.v1.TraceService/ListTraces",
        &[("x-project-id", &proj_b)],
        Some(json!({})),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(traces_b["totalCount"], "1");
    assert_eq!(traces_b["rows"][0]["span"]["traceId"], trace_b);
    assert_eq!(traces_b["rows"][0]["span"]["serviceName"], "beta-svc");

    // Signals in Project A see only errors (trace_a), while Project B sees only secret_leak (trace_b).
    let (status, run_a) = send_json(
        &app,
        "POST",
        "/api.v1.SignalService/RunSignals",
        &[("x-project-id", &proj_a)],
        Some(json!({})),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(run_a["createdCount"], "1");

    let (status, ev_a) = send_json(
        &app,
        "POST",
        "/api.v1.SignalService/ListSignalEvents",
        &[("x-project-id", &proj_a)],
        Some(json!({})),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(ev_a["totalCount"], "1");
    assert_eq!(ev_a["events"][0]["signalType"], "errors");
    assert_eq!(ev_a["events"][0]["traceId"], trace_a);

    let (status, run_b) = send_json(
        &app,
        "POST",
        "/api.v1.SignalService/RunSignals",
        &[("x-project-id", &proj_b)],
        Some(json!({})),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(run_b["createdCount"], "1");

    let (status, ev_b) = send_json(
        &app,
        "POST",
        "/api.v1.SignalService/ListSignalEvents",
        &[("x-project-id", &proj_b)],
        Some(json!({})),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(ev_b["totalCount"], "1");
    assert_eq!(ev_b["events"][0]["signalType"], "secret_leak");
    assert_eq!(ev_b["events"][0]["traceId"], trace_b);

    // Graph in Project A sees only alpha-svc, Graph in Project B sees only beta-svc.
    let (status, reb_a) = send_json(
        &app,
        "POST",
        "/api.v1.GraphService/RebuildGraph",
        &[("x-project-id", &proj_a)],
        Some(json!({})),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(reb_a["amendedTraces"], "1");

    let (status, graph_a) = send_json(
        &app,
        "POST",
        "/api.v1.GraphService/GetGraph",
        &[("x-project-id", &proj_a)],
        Some(json!({})),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(graph_a["context"]["services"], json!(["alpha-svc"]));

    let (status, reb_b) = send_json(
        &app,
        "POST",
        "/api.v1.GraphService/RebuildGraph",
        &[("x-project-id", &proj_b)],
        Some(json!({})),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(reb_b["amendedTraces"], "1");

    let (status, graph_b) = send_json(
        &app,
        "POST",
        "/api.v1.GraphService/GetGraph",
        &[("x-project-id", &proj_b)],
        Some(json!({})),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(graph_b["context"]["services"], json!(["beta-svc"]));

    // 7. Deleting the default project is refused with 400 Bad Request.
    let (status, _) = send_json(
        &app,
        "DELETE",
        &format!("/api/controlplane/projects/{}", default_proj.id),
        &[("authorization", &auth_header)],
        None,
    )
    .await;
    assert_eq!(status, StatusCode::BAD_REQUEST);

    // 8. Deleting Project B removes its .duckdb file from disk and invalidates its API key.
    let (status, _) = send_json(
        &app,
        "DELETE",
        &format!("/api/controlplane/projects/{proj_b}"),
        &[("authorization", &auth_header)],
        None,
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert!(!db_b.exists(), "deleted project db should be removed");
    assert!(db_a.exists(), "other project db must remain untouched");

    let (status, _) = send_json(
        &app,
        "POST",
        "/v1/traces",
        &[("authorization", &bearer_b)],
        Some(single_trace_export(
            "cccccccccccccccccccccccccccccccc",
            "3333333333333333",
            "beta-svc",
            "should reject",
            false,
        )),
    )
    .await;
    assert_eq!(status, StatusCode::UNAUTHORIZED);

    pool.shutdown_all().await;
    let _ = std::fs::remove_dir_all(&tmp_dir);
}

#[tokio::test]
async fn concurrent_otel_signals_and_graph_writes_on_shared_single_project_duckdb() {
    let tmp_dir = std::env::temp_dir().join(format!(
        "overmind_concurrent_shared_db_{}_{}",
        std::process::id(),
        now_ns()
    ));
    std::fs::create_dir_all(&tmp_dir).unwrap();

    let project_id = controlplane::new_ulid();
    let pool = Arc::new(server::ProjectStorePool::new(server::ProjectPoolConfig {
        data_dir: tmp_dir.clone(),
        max_open: 4,
        ingest_buffered: false,
        default_project_id: Some(project_id.clone()),
        ..Default::default()
    }));

    let ctx = pool.get_or_open(&project_id).unwrap();
    let t0 = now_ns() - 5_000_000_000;

    // Seed an initial span so signals and graph immediately have work alongside concurrent writes.
    let initial_span = otel::SpanRecord {
        span_id: "0000000000000001".into(),
        trace_id: "10000000000000000000000000000001".into(),
        parent_span_id: None,
        name: "llm.chat".into(),
        kind: 1,
        start_time_ns: t0 as i64,
        end_time_ns: (t0 + 300_000_000) as i64,
        duration_ns: 300_000_000,
        status_code: 2,
        status_message: "upstream error".into(),
        service_name: "concurrent-svc".into(),
        resource_attrs: json!({}),
        scope_name: "test".into(),
        scope_version: "1.0".into(),
        attributes: json!({"gen_ai.request.model": "openai/gpt-5-mini"}),
        events: json!([]),
        links: json!([]),
        usage: otel::SpanUsage::default(),
        received_at_ms: (t0 / 1_000_000) as i64,
    };
    ctx.trace_store.insert_spans(vec![initial_span]).unwrap();

    let otel_store = ctx.trace_store.clone();
    let signal_runner = Arc::clone(&ctx.signal_runner);
    let graph_builder = Arc::clone(&ctx.graph_builder);

    let otel_task = tokio::task::spawn_blocking(move || -> anyhow::Result<()> {
        for i in 2..=12u64 {
            let span = otel::SpanRecord {
                span_id: format!("{i:016x}"),
                trace_id: format!("100000000000000000000000000000{i:02x}"),
                parent_span_id: None,
                name: "llm.chat".into(),
                kind: 1,
                start_time_ns: (t0 + i * 1_000_000) as i64,
                end_time_ns: (t0 + i * 1_000_000 + 250_000_000) as i64,
                duration_ns: 250_000_000,
                status_code: 2,
                status_message: "concurrent error".into(),
                service_name: "concurrent-svc".into(),
                resource_attrs: json!({}),
                scope_name: "test".into(),
                scope_version: "1.0".into(),
                attributes: json!({"gen_ai.request.model": "openai/gpt-5-mini"}),
                events: json!([]),
                links: json!([]),
                usage: otel::SpanUsage::default(),
                received_at_ms: (t0 / 1_000_000) as i64,
            };
            otel_store.insert_spans(vec![span])?;
        }
        Ok(())
    });

    let signals_task = tokio::task::spawn_blocking(move || -> anyhow::Result<()> {
        for _ in 0..5 {
            signal_runner.run_once()?;
        }
        Ok(())
    });

    let graph_task = tokio::task::spawn_blocking(move || -> anyhow::Result<()> {
        for _ in 0..5 {
            graph_builder.amend_once()?;
        }
        Ok(())
    });

    let (r1, r2, r3) = tokio::join!(otel_task, signals_task, graph_task);
    r1.unwrap().unwrap();
    r2.unwrap().unwrap();
    r3.unwrap().unwrap();

    // Final convergence pass ensures all 12 traces are visible across all three subsystems in ONE file.
    ctx.signal_runner.run_once().unwrap();
    let final_graph = ctx.graph_builder.amend_once().unwrap();
    assert_eq!(final_graph.total_paths, 1);

    let graph_view = ctx.graph_store.get_graph(None, 50).unwrap();
    assert_eq!(graph_view.context.total_traces, 12);

    let events = ctx
        .signal_store
        .list_events(&signals::ListEventsFilter::default(), 0, 50)
        .unwrap();
    assert_eq!(events.total_count, 12);

    // Only the single <project_id>.duckdb file exists in projects/.
    let db_files: Vec<_> = std::fs::read_dir(tmp_dir.join("projects"))
        .unwrap()
        .filter_map(Result::ok)
        .map(|e| e.file_name().to_string_lossy().into_owned())
        .filter(|n| n.ends_with(".duckdb"))
        .collect();
    assert_eq!(db_files, vec![format!("{project_id}.duckdb")]);

    pool.shutdown_all().await;
    let _ = std::fs::remove_dir_all(&tmp_dir);
}

#[tokio::test]
async fn migrates_legacy_otel_duckdb_into_default_project_with_zero_data_loss() {
    let tmp_dir = std::env::temp_dir().join(format!(
        "overmind_legacy_migrate_{}_{}",
        std::process::id(),
        now_ns()
    ));
    std::fs::create_dir_all(&tmp_dir).unwrap();

    // Create a legacy <data_dir>/otel.duckdb with a span, then drop it cleanly.
    let legacy_path = tmp_dir.join("otel.duckdb");
    {
        let legacy_store = otel::Store::open(&legacy_path).unwrap();
        let t0 = now_ns() - 5_000_000_000;
        legacy_store
            .insert_spans(vec![otel::SpanRecord {
                span_id: "fedcba9876543210".into(),
                trace_id: "abcdef0123456789abcdef0123456789".into(),
                parent_span_id: None,
                name: "legacy.span".into(),
                kind: 1,
                start_time_ns: t0 as i64,
                end_time_ns: (t0 + 100_000_000) as i64,
                duration_ns: 100_000_000,
                status_code: 1,
                status_message: String::new(),
                service_name: "legacy-service".into(),
                resource_attrs: json!({}),
                scope_name: "legacy".into(),
                scope_version: "1.0".into(),
                attributes: json!({}),
                events: json!([]),
                links: json!([]),
                usage: otel::SpanUsage::default(),
                received_at_ms: (t0 / 1_000_000) as i64,
            }])
            .unwrap();
    }
    assert!(legacy_path.exists());

    let cp = controlplane::ControlPlaneStore::open(tmp_dir.join("controlplane.sqlite")).unwrap();
    let default_proj = cp.ensure_default_project().unwrap();
    let pool = Arc::new(server::ProjectStorePool::new(server::ProjectPoolConfig {
        data_dir: tmp_dir.clone(),
        max_open: 4,
        ingest_buffered: false,
        default_project_id: Some(default_proj.id.clone()),
        ..Default::default()
    }));

    assert!(pool.migrate_legacy_default_db(&default_proj.id).unwrap());
    assert!(!legacy_path.exists());
    let migrated_path = tmp_dir
        .join("projects")
        .join(format!("{}.duckdb", default_proj.id));
    assert!(migrated_path.exists());

    let ctx = pool.get_or_open(&default_proj.id).unwrap();
    let spans = ctx
        .trace_store
        .trace_spans("abcdef0123456789abcdef0123456789")
        .unwrap();
    assert_eq!(spans.len(), 1);
    assert_eq!(spans[0].name, "legacy.span");
    assert_eq!(spans[0].service_name, "legacy-service");

    // Re-running migration is a safe no-op.
    assert!(!pool.migrate_legacy_default_db(&default_proj.id).unwrap());

    pool.shutdown_all().await;
    let _ = std::fs::remove_dir_all(&tmp_dir);
}

#[tokio::test]
async fn healthz_returns_200_when_healthy_and_503_when_db_invalidated() {
    // 1. Single-project router /healthz
    let trace_store = otel::Store::in_memory().unwrap();
    let signal_store = SignalStore::in_memory().unwrap();
    let runner = Arc::new(SignalRunner::new(
        Arc::new(trace_store.clone()),
        signal_store.clone(),
    ));
    let graph_store = GraphStore::in_memory().unwrap();
    let graph_builder = Arc::new(GraphBuilder::new(
        Arc::new(trace_store.clone()),
        graph_store.clone(),
        30,
    ));
    let single_app = server::router(
        trace_store.clone(),
        signal_store,
        runner,
        graph_store,
        graph_builder,
    );

    let (status, body) = send_json(&single_app, "GET", "/healthz", &[], None).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body, json!({ "status": "ok" }));

    trace_store.mark_invalidated("FATAL Error: database has been invalidated");
    let (status, body) = send_json(&single_app, "GET", "/healthz", &[], None).await;
    assert_eq!(status, StatusCode::SERVICE_UNAVAILABLE);
    assert_eq!(body["status"], "unhealthy");
    assert!(body["error"].as_str().unwrap_or_default().contains("invalidated"));

    // 2. Multi-project pool router /healthz
    let tmp_dir = std::env::temp_dir().join(format!(
        "overmind_healthz_test_{}_{}",
        std::process::id(),
        now_ns()
    ));
    std::fs::create_dir_all(&tmp_dir).unwrap();
    let cp = controlplane::ControlPlaneStore::open(tmp_dir.join("controlplane.sqlite")).unwrap();
    let default_proj = cp.ensure_default_project().unwrap();
    let pool = Arc::new(server::ProjectStorePool::new(server::ProjectPoolConfig {
        data_dir: tmp_dir.clone(),
        max_open: 2,
        ingest_buffered: false,
        default_project_id: Some(default_proj.id.clone()),
        ..Default::default()
    }));
    let ctx = pool.get_or_open(&default_proj.id).unwrap();
    let auth = controlplane::AuthRegistry::new(cp.clone(), b"test-secret".to_vec()).unwrap();
    let multi_app = server::multi_project_router(
        cp,
        auth,
        Arc::clone(&pool),
        default_proj.id.clone(),
        false,
        None,
    );

    let (status, body) = send_json(&multi_app, "GET", "/healthz", &[], None).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body, json!({ "status": "ok" }));

    ctx.trace_store
        .mark_invalidated("FATAL Error: Failed: database has been invalidated");
    let (status, body) = send_json(&multi_app, "GET", "/healthz", &[], None).await;
    assert_eq!(status, StatusCode::SERVICE_UNAVAILABLE);
    assert_eq!(body["status"], "unhealthy");
    assert!(body["error"].as_str().unwrap_or_default().contains("invalidated"));

    pool.shutdown_all().await;
    let _ = std::fs::remove_dir_all(&tmp_dir);
}

fn scored_trace_export(trace_id: &str, service_name: &str, score: f64) -> Value {
    let t0 = now_ns() - 5_000_000_000;
    json!({
        "resourceSpans": [{
            "resource": {"attributes": [
                {"key": "service.name", "value": {"stringValue": service_name}}
            ]},
            "scopeSpans": [{
                "scope": {"name": "agent", "version": "1.0"},
                "spans": [{
                    "traceId": trace_id,
                    "spanId": "5555555555555555",
                    "name": "agent.run",
                    "kind": 1,
                    "startTimeUnixNano": t0.to_string(),
                    "endTimeUnixNano": (t0 + 300_000_000).to_string(),
                    "status": {"code": 1},
                    "attributes": [
                        {"key": "overmind.span.type", "value": {"stringValue": "agent"}}
                    ],
                    "events": [{
                        "name": "overmind.score",
                        "timeUnixNano": (t0 + 200_000_000).to_string(),
                        "attributes": [
                            {"key": "name", "value": {"stringValue": "helpfulness"}},
                            {"key": "score", "value": {"doubleValue": score}}
                        ]
                    }]
                }]
            }]
        }]
    })
}

async fn register_tenant(app: &Router, email: &str) -> (String, String) {
    let (status, reg) = send_json(
        app,
        "POST",
        "/api/controlplane/auth/register",
        &[],
        Some(json!({ "email": email, "password": "correct-horse-battery" })),
    )
    .await;
    assert_eq!(status, StatusCode::CREATED, "{reg}");
    let session = reg["session_token"].as_str().unwrap().to_string();
    let jwt = reg["jwt_token"].as_str().unwrap().to_string();
    assert!(session.starts_with("om_sess_"));
    assert!(jwt.starts_with("eyJ") && jwt.split('.').count() == 3);
    (session, jwt)
}

async fn create_project_as(app: &Router, bearer: &str, name: &str) -> String {
    let (status, res) = send_json(
        app,
        "POST",
        "/api/controlplane/projects",
        &[("authorization", bearer)],
        Some(json!({ "name": name })),
    )
    .await;
    assert_eq!(status, StatusCode::CREATED, "{res}");
    res["project"]["id"].as_str().unwrap().to_string()
}

async fn create_key_as(app: &Router, bearer: &str, project_id: &str, scopes: Value) -> String {
    let (status, res) = send_json(
        app,
        "POST",
        &format!("/api/controlplane/projects/{project_id}/api-keys"),
        &[("authorization", bearer)],
        Some(json!({ "name": "key", "scopes": scopes })),
    )
    .await;
    assert_eq!(status, StatusCode::CREATED, "{res}");
    res["raw_key"].as_str().unwrap().to_string()
}

async fn rpc(app: &Router, method: &str, headers: &[(&str, &str)]) -> (StatusCode, Value) {
    send_json(app, "POST", method, headers, Some(json!({}))).await
}

#[tokio::test]
async fn auth_required_isolates_tenants_across_api_keys_jwts_and_sessions() {
    let tmp_dir = std::env::temp_dir().join(format!(
        "overmind_tenant_auth_test_{}_{}",
        std::process::id(),
        now_ns()
    ));
    std::fs::create_dir_all(&tmp_dir).unwrap();
    let cp = controlplane::ControlPlaneStore::open(tmp_dir.join("controlplane.sqlite")).unwrap();
    let default_proj = cp.ensure_default_project().unwrap();
    let pool = Arc::new(server::ProjectStorePool::new(server::ProjectPoolConfig {
        data_dir: tmp_dir.clone(),
        max_open: 8,
        ingest_buffered: false,
        default_project_id: Some(default_proj.id.clone()),
        ..Default::default()
    }));
    let auth = controlplane::AuthRegistry::new(cp.clone(), b"tenant-test-secret".to_vec()).unwrap();
    let app = server::multi_project_router(cp, auth, Arc::clone(&pool), default_proj.id.clone(), true, None);

    // Tenants register and each owns one project with its own keys.
    let (alice_session, alice_jwt) = register_tenant(&app, "alice@tenant-a.dev").await;
    let (bob_session, bob_jwt) = register_tenant(&app, "bob@tenant-b.dev").await;
    let alice_bearer = format!("Bearer {alice_jwt}");
    let alice_session_bearer = format!("Bearer {alice_session}");
    let bob_bearer = format!("Bearer {bob_jwt}");
    let bob_session_bearer = format!("Bearer {bob_session}");

    let proj_a = create_project_as(&app, &alice_bearer, "Alpha").await;
    let proj_b = create_project_as(&app, &bob_session_bearer, "Beta").await;
    let key_a = create_key_as(&app, &alice_bearer, &proj_a, json!(["ingest", "read"])).await;
    let key_a_read = create_key_as(&app, &alice_session_bearer, &proj_a, json!(["read"])).await;
    let key_b = create_key_as(&app, &bob_bearer, &proj_b, json!(["ingest", "read"])).await;
    let key_a_bearer = format!("Bearer {key_a}");

    // Unauthenticated and invalid-token ingest is rejected on every signal.
    for path in ["/v1/traces", "/api/v1/traces", "/v1/metrics", "/api/v1/metrics", "/v1/logs", "/api/v1/logs"] {
        let (status, _) = send_json(&app, "POST", path, &[], Some(json!({}))).await;
        assert_eq!(status, StatusCode::UNAUTHORIZED, "{path}");
    }
    let forged = format!("{}x", &alice_jwt[..alice_jwt.len() - 1]);
    for bad in ["om_live_deadbeef_bogus", "om_sess_bogus", forged.as_str(), "not-a-known-format"] {
        let (status, _) = send_json(
            &app,
            "POST",
            "/v1/traces",
            &[("authorization", &format!("Bearer {bad}"))],
            Some(single_trace_export("dddddddddddddddddddddddddddddddd", "1111111111111111", "x", "x", false)),
        )
        .await;
        assert_eq!(status, StatusCode::UNAUTHORIZED, "{bad}");
    }

    // Every supported header carries a credential into Tenant A's store.
    let ingest_variants: [(&str, String, &str); 5] = [
        ("x-overmind-api-key", key_a.clone(), "a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1"),
        ("x-api-key", key_a.clone(), "a2a2a2a2a2a2a2a2a2a2a2a2a2a2a2a2"),
        ("x-auth-token", key_a.clone(), "a3a3a3a3a3a3a3a3a3a3a3a3a3a3a3a3"),
        ("authorization", key_a_bearer.clone(), "a4a4a4a4a4a4a4a4a4a4a4a4a4a4a4a4"),
        ("authorization", alice_bearer.clone(), "a5a5a5a5a5a5a5a5a5a5a5a5a5a5a5a5"),
    ];
    for (header, value, trace_id) in &ingest_variants {
        let (status, body) = send_json(
            &app,
            "POST",
            "/v1/traces",
            &[(header, value)],
            Some(single_trace_export(trace_id, &trace_id[..16], "alpha-svc", "ok", false)),
        )
        .await;
        assert_eq!(status, StatusCode::OK, "{header}: {body}");
    }
    let (status, _) = send_json(
        &app,
        "POST",
        "/v1/traces",
        &[("x-overmind-api-key", &key_a)],
        Some(scored_trace_export("a6a6a6a6a6a6a6a6a6a6a6a6a6a6a6a6", "alpha-svc", 0.8)),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    for (path, body) in [("/v1/metrics", json!({"resourceMetrics": []})), ("/v1/logs", json!({"resourceLogs": []}))] {
        let (status, _) = send_json(&app, "POST", path, &[("authorization", &key_a_bearer)], Some(body)).await;
        assert_eq!(status, StatusCode::OK, "{path}");
    }
    let (status, _) = send_json(
        &app,
        "POST",
        "/api/v1/traces",
        &[("authorization", &format!("Bearer {key_b}"))],
        Some(single_trace_export("b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1", "2222222222222222", "beta-svc", "leaked sk-live-secret9876543210", true)),
    )
    .await;
    assert_eq!(status, StatusCode::OK);

    // A read-only key cannot ingest.
    let (status, _) = send_json(
        &app,
        "POST",
        "/v1/traces",
        &[("x-overmind-api-key", &key_a_read)],
        Some(single_trace_export("a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7", "1111111111111111", "alpha-svc", "ok", false)),
    )
    .await;
    assert_eq!(status, StatusCode::FORBIDDEN);

    // API keys, JWTs and sessions read the same tenant data; each tenant sees only its own.
    let x_proj_a = ("x-project-id", proj_a.as_str());
    let x_proj_b = ("x-project-id", proj_b.as_str());
    for headers in [
        vec![("authorization", key_a_bearer.as_str())],
        vec![("x-overmind-api-key", key_a_read.as_str())],
        vec![("authorization", alice_bearer.as_str())],
        vec![("authorization", alice_session_bearer.as_str()), x_proj_a],
    ] {
        let (status, traces) = rpc(&app, "/api.v1.TraceService/ListTraces", &headers).await;
        assert_eq!(status, StatusCode::OK, "{headers:?}: {traces}");
        assert_eq!(traces["totalCount"], "6", "{headers:?}");
        assert!(traces["rows"].as_array().unwrap().iter().all(|r| r["span"]["serviceName"] == "alpha-svc"));
    }
    let (status, traces_b) = rpc(&app, "/api.v1.TraceService/ListTraces", &[("authorization", &bob_bearer)]).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(traces_b["totalCount"], "1");
    assert_eq!(traces_b["rows"][0]["span"]["serviceName"], "beta-svc");

    // Cross-tenant reads are forbidden for every credential type and every service.
    let cross_tenant: [Vec<(&str, &str)>; 4] = [
        vec![("authorization", alice_bearer.as_str()), x_proj_b],
        vec![("authorization", alice_session_bearer.as_str()), x_proj_b],
        vec![("authorization", key_a_bearer.as_str()), x_proj_b],
        vec![("authorization", alice_bearer.as_str()), ("x-project-id", default_proj.id.as_str())],
    ];
    for headers in &cross_tenant {
        for method in [
            "/api.v1.TraceService/ListTraces",
            "/api.v1.SignalService/ListSignalEvents",
            "/api.v1.GraphService/GetGraph",
        ] {
            let (status, body) = rpc(&app, method, headers).await;
            assert_eq!(status, StatusCode::FORBIDDEN, "{method} {headers:?}: {body}");
            assert_eq!(body["code"], "permission_denied");
        }
    }

    // Signals and evals stay inside their tenant.
    let (status, run_b) = rpc(&app, "/api.v1.SignalService/RunSignals", &[("authorization", &bob_session_bearer), x_proj_b]).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(run_b["createdCount"], "2");
    let (status, ev_a) = rpc(&app, "/api.v1.SignalService/ListSignalEvents", &[("authorization", &alice_bearer)]).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(ev_a["totalCount"].as_str().unwrap_or("0"), "0");

    for headers in [vec![("authorization", alice_bearer.as_str())], vec![("authorization", bob_bearer.as_str())]] {
        let (status, _) = rpc(&app, "/api.v1.GraphService/RebuildGraph", &headers).await;
        assert_eq!(status, StatusCode::OK);
    }
    let eval_total = |graph: &Value| -> u64 {
        graph["paths"]
            .as_array()
            .unwrap()
            .iter()
            .map(|p| p["evalCount"].as_str().unwrap_or("0").parse::<u64>().unwrap())
            .sum()
    };
    let (status, graph_a) = rpc(&app, "/api.v1.GraphService/GetGraph", &[("x-overmind-api-key", &key_a)]).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(graph_a["context"]["services"], json!(["alpha-svc"]));
    assert_eq!(eval_total(&graph_a), 1);
    let scored = graph_a["paths"].as_array().unwrap().iter().find(|p| p.get("avgEvalScore").is_some()).unwrap();
    assert!((scored["avgEvalScore"].as_f64().unwrap() - 0.8).abs() < 1e-6);
    let (status, graph_b) = rpc(&app, "/api.v1.GraphService/GetGraph", &[("authorization", &bob_bearer)]).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(graph_b["context"]["services"], json!(["beta-svc"]));
    assert_eq!(eval_total(&graph_b), 0);

    // Project listings are tenant-scoped; anonymous listing requires auth.
    let list_ids = |body: &Value| -> Vec<String> {
        body["projects"].as_array().unwrap().iter().map(|p| p["id"].as_str().unwrap().to_string()).collect()
    };
    for (bearer, expected) in [(&alice_bearer, &proj_a), (&bob_bearer, &proj_b), (&key_a_bearer, &proj_a)] {
        let (status, body) = send_json(&app, "GET", "/api/controlplane/projects", &[("authorization", bearer)], None).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(list_ids(&body), vec![expected.clone()]);
    }
    let (status, _) = send_json(&app, "GET", "/api/controlplane/projects", &[], None).await;
    assert_eq!(status, StatusCode::UNAUTHORIZED);

    // /auth/me reports the credential kind for API keys, JWTs and sessions.
    let (status, me) = send_json(&app, "GET", "/api/controlplane/auth/me", &[("x-overmind-api-key", &key_a)], None).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(me["auth_kind"], "api_key");
    assert_eq!(me["project_id"], proj_a.as_str());
    assert!(me["user"].is_null());
    let (status, me) = send_json(&app, "GET", "/api/controlplane/auth/me", &[("authorization", &alice_bearer)], None).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(me["auth_kind"], "jwt");
    assert_eq!(me["user"]["email"], "alice@tenant-a.dev");
    let (status, me) = send_json(&app, "GET", "/api/controlplane/auth/me", &[("authorization", &bob_session_bearer)], None).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(me["auth_kind"], "session");
    let (status, _) = send_json(&app, "GET", "/api/controlplane/auth/me", &[("authorization", &format!("Bearer {forged}"))], None).await;
    assert_eq!(status, StatusCode::UNAUTHORIZED);

    // Tenant A cannot manage Tenant B's project.
    let (status, _) = send_json(
        &app,
        "POST",
        &format!("/api/controlplane/projects/{proj_b}/api-keys"),
        &[("authorization", &alice_bearer)],
        Some(json!({ "name": "steal" })),
    )
    .await;
    assert_eq!(status, StatusCode::FORBIDDEN);
    let (status, _) = send_json(&app, "GET", &format!("/api/controlplane/projects/{proj_b}/members"), &[("authorization", &key_a_bearer)], None).await;
    assert_eq!(status, StatusCode::FORBIDDEN);

    // Minted JWTs can narrow but never widen the caller's reach.
    let (status, minted) = send_json(
        &app,
        "POST",
        "/api/controlplane/auth/token",
        &[("authorization", &alice_session_bearer)],
        Some(json!({ "project_id": proj_a, "scopes": ["read"] })),
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{minted}");
    let read_jwt = format!("Bearer {}", minted["jwt_token"].as_str().unwrap());
    let (status, traces) = rpc(&app, "/api.v1.TraceService/ListTraces", &[("authorization", &read_jwt)]).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(traces["totalCount"], "6");
    let (status, _) = send_json(
        &app,
        "POST",
        "/v1/traces",
        &[("authorization", &read_jwt)],
        Some(single_trace_export("a8a8a8a8a8a8a8a8a8a8a8a8a8a8a8a8", "1111111111111111", "alpha-svc", "ok", false)),
    )
    .await;
    assert_eq!(status, StatusCode::FORBIDDEN);
    let (status, _) = rpc(&app, "/api.v1.TraceService/ListTraces", &[("authorization", &read_jwt), x_proj_b]).await;
    assert_eq!(status, StatusCode::FORBIDDEN);
    for (bearer, body) in [
        (&read_jwt, json!({ "scopes": ["admin"] })),
        (&alice_bearer, json!({ "project_id": proj_b })),
        (&key_a_bearer, json!({})),
    ] {
        let (status, _) = send_json(&app, "POST", "/api/controlplane/auth/token", &[("authorization", bearer)], Some(body)).await;
        assert_eq!(status, StatusCode::FORBIDDEN);
    }
    let (status, minted) = send_json(
        &app,
        "POST",
        "/api/controlplane/auth/token",
        &[],
        Some(json!({ "email": "bob@tenant-b.dev", "password": "correct-horse-battery" })),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    let bob_minted = format!("Bearer {}", minted["jwt_token"].as_str().unwrap());
    let (status, traces) = rpc(&app, "/api.v1.TraceService/ListTraces", &[("authorization", &bob_minted)]).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(traces["totalCount"], "1");

    // With two projects, a user JWT must name the target project.
    let proj_a2 = create_project_as(&app, &alice_bearer, "Alpha Two").await;
    let (status, _) = rpc(&app, "/api.v1.TraceService/ListTraces", &[("authorization", &alice_bearer)]).await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    let (status, traces) = rpc(&app, "/api.v1.TraceService/ListTraces", &[("authorization", &alice_bearer), ("x-project-id", &proj_a2)]).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(traces["totalCount"].as_str().unwrap_or("0"), "0");

    pool.shutdown_all().await;
    let _ = std::fs::remove_dir_all(&tmp_dir);
}
