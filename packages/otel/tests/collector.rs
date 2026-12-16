use std::io::Write;

use axum::{
    Router,
    body::{Body, to_bytes},
    http::{Request, StatusCode},
};
use buffa::Message;
use flate2::{Compression, write::GzEncoder};
use opentelemetry_proto::tonic::{
    collector::trace::v1::ExportTraceServiceRequest,
    common::v1::{AnyValue, KeyValue, any_value},
    resource::v1::Resource,
    trace::v1::{ResourceSpans, ScopeSpans, Span},
};
use otel::{Store, pb, router};
use prost::Message as _;
use serde_json::{Value, json};
use tower::ServiceExt;

const TRACE_A: &str = "0af7651916cd43dd8448eb211c80319c";
const TRACE_B: &str = "4bf92f3577b34da6a3ce929d0e0e4736";

fn span(trace: &str, id: &str, parent: &str, name: &str, start: u64, attrs: Value) -> Value {
    let attributes: Vec<Value> = attrs
        .as_object()
        .unwrap()
        .iter()
        .map(|(k, v)| {
            let value = match v {
                Value::String(s) => json!({"stringValue": s}),
                Value::Number(n) if n.is_i64() => json!({"intValue": n.to_string()}),
                Value::Number(n) => json!({"doubleValue": n}),
                other => panic!("unsupported fixture value {other}"),
            };
            json!({"key": k, "value": value})
        })
        .collect();
    json!({
        "traceId": trace,
        "spanId": id,
        "parentSpanId": parent,
        "name": name,
        "kind": 1,
        "startTimeUnixNano": start.to_string(),
        "endTimeUnixNano": (start + 1_000).to_string(),
        "attributes": attributes,
        "status": {"code": if name == "tool.fail" { 2 } else { 0 }},
    })
}

/// Trace A has a root and two LLM children. Trace B is still in flight: its
/// root has not arrived, so its head is the earliest span.
fn otlp_json_export() -> Value {
    json!({
        "resourceSpans": [{
            "resource": {"attributes": [
                {"key": "service.name", "value": {"stringValue": "support-bot"}}
            ]},
            "scopeSpans": [{
                "scope": {"name": "agent", "version": "1.0"},
                "spans": [
                    span(TRACE_A, "1111111111111111", "", "agent.run", 1_000, json!({})),
                    span(TRACE_A, "2222222222222222", "1111111111111111", "llm.chat", 2_000, json!({
                        "gen_ai.request.model": "model-a",
                        "overmind.capability.id": "answer",
                        "gen_ai.usage.input_tokens": 10,
                        "gen_ai.usage.output_tokens": 5,
                    })),
                    span(TRACE_A, "3333333333333333", "1111111111111111", "llm.chat", 3_000, json!({
                        "genai.model": "model-b",
                        "genai.total_tokens": 7,
                        "cost": 0.01,
                    })),
                    span(TRACE_B, "4444444444444444", "9999999999999999", "tool.fail", 5_000, json!({})),
                    span(TRACE_B, "5555555555555555", "9999999999999999", "tool.ok", 6_000, json!({})),
                ],
            }],
        }],
    })
}

async fn post(
    app: &Router,
    path: &str,
    content_type: &str,
    body: Vec<u8>,
) -> (StatusCode, Vec<u8>) {
    let response = app
        .clone()
        .oneshot(
            Request::post(path)
                .header("content-type", content_type)
                .body(Body::from(body))
                .unwrap(),
        )
        .await
        .unwrap();
    let status = response.status();
    (
        status,
        to_bytes(response.into_body(), usize::MAX)
            .await
            .unwrap()
            .to_vec(),
    )
}

async fn rpc(app: &Router, method: &str, request: Value) -> (StatusCode, Value) {
    let (status, body) = post(
        app,
        &format!("/api.v1.TraceService/{method}"),
        "application/json",
        serde_json::to_vec(&request).unwrap(),
    )
    .await;
    (status, serde_json::from_slice(&body).unwrap())
}

async fn seeded() -> Router {
    let app = router(Store::in_memory().unwrap());
    let (status, _) = post(
        &app,
        "/api/v1/traces",
        "application/json",
        serde_json::to_vec(&otlp_json_export()).unwrap(),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    app
}

fn span_ids(response: &Value) -> Vec<&str> {
    response["rows"]
        .as_array()
        .unwrap()
        .iter()
        .map(|row| row["span"]["spanId"].as_str().unwrap())
        .collect()
}

#[tokio::test]
async fn list_traces_returns_one_head_per_trace_with_trace_usage() {
    let app = seeded().await;
    let (status, list) = rpc(&app, "ListTraces", json!({})).await;
    assert_eq!(status, StatusCode::OK);

    assert_eq!(list["totalCount"], "2");
    assert_eq!(span_ids(&list), ["4444444444444444", "1111111111111111"]);

    let head_a = &list["rows"][1];
    assert_eq!(head_a["usage"]["totalTokens"], "22");
    assert_eq!(head_a["usage"]["totalCost"], 0.01);
    assert_eq!(head_a["usage"]["model"], "model-a");
    assert_eq!(head_a["span"]["serviceName"], "support-bot");

    let head_b = &list["rows"][0];
    assert!(head_b["usage"].get("totalTokens").is_none());
}

#[tokio::test]
async fn get_trace_returns_ordered_spans_root_and_usage() {
    let app = seeded().await;
    let (status, trace) = rpc(&app, "GetTrace", json!({"traceId": TRACE_A})).await;
    assert_eq!(status, StatusCode::OK);

    assert_eq!(trace["spanCount"], 3);
    assert_eq!(trace["root"]["spanId"], "1111111111111111");
    let names: Vec<&str> = trace["spans"]
        .as_array()
        .unwrap()
        .iter()
        .map(|s| s["name"].as_str().unwrap())
        .collect();
    assert_eq!(names, ["agent.run", "llm.chat", "llm.chat"]);
    assert_eq!(trace["usage"]["totalTokens"], "22");
    assert_eq!(
        trace["spans"][1]["attributes"]["gen_ai.request.model"],
        "model-a"
    );
}

#[tokio::test]
async fn get_trace_for_unknown_id_is_not_found() {
    let app = seeded().await;
    let (status, error) = rpc(&app, "GetTrace", json!({"traceId": "ff"})).await;
    assert_eq!(status, StatusCode::NOT_FOUND);
    assert_eq!(error["code"], "not_found");
}

#[tokio::test]
async fn filters_match_the_row_they_display() {
    let before = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_millis() as i64;
    let app = seeded().await;

    let (_, by_model) = rpc(&app, "ListTraces", json!({"model": "model-b"})).await;
    assert_eq!(span_ids(&by_model), ["1111111111111111"]);
    let (_, selected_traces) = rpc(&app, "ListTraces", json!({"traceIds": [TRACE_A]})).await;
    assert_eq!(span_ids(&selected_traces), ["1111111111111111"]);
    let (_, by_capability) = rpc(&app, "ListTraces", json!({"capabilityId": "answer"})).await;
    assert_eq!(span_ids(&by_capability), ["1111111111111111"]);
    let (_, capability_spans) = rpc(
        &app,
        "ListTraces",
        json!({"capabilityId": "answer", "allSpans": true}),
    )
    .await;
    assert_eq!(span_ids(&capability_spans), ["2222222222222222"]);

    let (_, errors) = rpc(
        &app,
        "ListTraces",
        json!({"allSpans": true, "hasError": true}),
    )
    .await;
    assert_eq!(span_ids(&errors), ["4444444444444444"]);

    let (_, heavy) = rpc(&app, "ListTraces", json!({"totalTokensGte": "20"})).await;
    assert_eq!(span_ids(&heavy), ["1111111111111111"]);

    let (_, per_span) = rpc(
        &app,
        "ListTraces",
        json!({"allSpans": true, "totalTokensGte": "8", "orderBy": "ORDER_FIELD_TOTAL_TOKENS"}),
    )
    .await;
    assert_eq!(span_ids(&per_span), ["2222222222222222"]);
    let (_, arrived) = rpc(
        &app,
        "ListTraces",
        json!({"receivedAtMsGte": before.to_string()}),
    )
    .await;
    assert_eq!(arrived["totalCount"], "2");
    let (status, older) = rpc(
        &app,
        "ListTraces",
        json!({"receivedAtMsLte": (before - 1).to_string()}),
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{older}");
    assert!(
        older
            .get("rows")
            .and_then(Value::as_array)
            .is_none_or(Vec::is_empty)
    );
    let (status, arrived_with_model) = rpc(
        &app,
        "ListTraces",
        json!({"receivedAtMsGte": before.to_string(), "model": "model-b"}),
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{arrived_with_model}");
    assert_eq!(span_ids(&arrived_with_model), ["1111111111111111"]);
}

#[tokio::test]
async fn pages_through_all_spans() {
    let app = seeded().await;
    let request = json!({"allSpans": true, "pageSize": 2, "ascending": true});
    let (_, first) = rpc(&app, "ListTraces", request.clone()).await;
    assert_eq!(span_ids(&first), ["1111111111111111", "2222222222222222"]);
    assert_eq!(first["nextPageToken"], "2");

    let mut next = request;
    next["pageToken"] = json!("4");
    let (_, last) = rpc(&app, "ListTraces", next).await;
    assert_eq!(span_ids(&last), ["5555555555555555"]);
    assert!(last.get("nextPageToken").is_none());
}

#[tokio::test]
async fn lists_services_and_models() {
    let app = seeded().await;
    let (_, services) = rpc(&app, "ListServices", json!({})).await;
    assert_eq!(services["serviceNames"], json!(["support-bot"]));
    let (_, models) = rpc(&app, "ListModels", json!({})).await;
    assert_eq!(models["models"], json!(["model-a", "model-b"]));
}

#[tokio::test]
async fn gzipped_protobuf_export_upserts_and_reads_back_over_proto() {
    let app = seeded().await;
    let renamed = ExportTraceServiceRequest {
        resource_spans: vec![ResourceSpans {
            resource: Some(Resource {
                attributes: vec![KeyValue {
                    key: "service.name".into(),
                    value: Some(AnyValue {
                        value: Some(any_value::Value::StringValue("support-bot".into())),
                    }),
                    ..Default::default()
                }],
                ..Default::default()
            }),
            scope_spans: vec![ScopeSpans {
                spans: vec![Span {
                    trace_id: hex::decode(TRACE_A).unwrap(),
                    span_id: hex::decode("1111111111111111").unwrap(),
                    name: "agent.run.renamed".into(),
                    start_time_unix_nano: 1_000,
                    end_time_unix_nano: 9_000,
                    ..Default::default()
                }],
                ..Default::default()
            }],
            ..Default::default()
        }],
    };
    let mut gz = GzEncoder::new(Vec::new(), Compression::default());
    gz.write_all(&renamed.encode_to_vec()).unwrap();
    let response = app
        .clone()
        .oneshot(
            Request::post("/v1/traces")
                .header("content-type", "application/x-protobuf")
                .header("content-encoding", "gzip")
                .body(Body::from(gz.finish().unwrap()))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::OK);

    let (status, body) = post(
        &app,
        "/api.v1.TraceService/GetTrace",
        "application/proto",
        pb::GetTraceRequest {
            trace_id: TRACE_A.into(),
            ..Default::default()
        }
        .encode_to_vec(),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    let trace = pb::GetTraceResponse::decode_from_slice(body.as_slice()).unwrap();
    assert_eq!(trace.span_count, 3);
    let root = trace.root.into_option().unwrap();
    assert_eq!(
        (root.name.as_str(), root.duration_ns),
        ("agent.run.renamed", 8_000)
    );
}

type MetricRow = (
    String,
    String,
    Option<String>,
    Option<i64>,
    Option<i64>,
    Option<String>,
    Option<String>,
);

#[tokio::test]
async fn metrics_export_stores_one_row_per_data_point() {
    let path = std::env::temp_dir().join(format!("otel-metrics-{}.duckdb", std::process::id()));
    let _ = std::fs::remove_file(&path);
    {
        let app = router(Store::open(&path).unwrap());
        let export = json!({
            "resourceMetrics": [{
                "resource": {"attributes": [
                    {"key": "service.name", "value": {"stringValue": "support-bot"}}
                ]},
                "scopeMetrics": [{
                    "scope": {"name": "agent"},
                    "metrics": [
                        {"name": "requests", "unit": "1", "sum": {
                            "aggregationTemporality": 2,
                            "isMonotonic": true,
                            "dataPoints": [
                                {"timeUnixNano": "10", "asInt": "3",
                                 "attributes": [{"key": "route", "value": {"stringValue": "/a"}}]},
                                {"timeUnixNano": "10", "asInt": "4",
                                 "attributes": [{"key": "route", "value": {"stringValue": "/b"}}]}
                            ]
                        }},
                        {"name": "latency", "unit": "ms", "histogram": {
                            "aggregationTemporality": 1,
                            "dataPoints": [{
                                "timeUnixNano": "10", "count": "3", "sum": 12.5,
                                "bucketCounts": ["1", "2"], "explicitBounds": [5.0]
                            }]
                        }}
                    ]
                }]
            }]
        });
        let (status, _) = post(
            &app,
            "/api/v1/metrics",
            "application/json",
            serde_json::to_vec(&export).unwrap(),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
    }

    let conn = duckdb::Connection::open(&path).unwrap();
    let mut stmt = conn
        .prepare(
            "SELECT metric_name, metric_type, temporality, int_value, count, \
             attributes->>'route', buckets->>'explicit_bounds' \
             FROM metric_points ORDER BY metric_name, int_value",
        )
        .unwrap();
    let rows: Vec<MetricRow> = stmt
        .query_map([], |r| {
            Ok((
                r.get(0)?,
                r.get(1)?,
                r.get(2)?,
                r.get(3)?,
                r.get(4)?,
                r.get(5)?,
                r.get(6)?,
            ))
        })
        .unwrap()
        .collect::<Result<_, _>>()
        .unwrap();
    drop(stmt);
    drop(conn);
    let _ = std::fs::remove_file(&path);

    assert_eq!(
        rows,
        vec![
            (
                "latency".into(),
                "histogram".into(),
                Some("delta".into()),
                None,
                Some(3),
                None,
                Some("[5.0]".into())
            ),
            (
                "requests".into(),
                "sum".into(),
                Some("cumulative".into()),
                Some(3),
                None,
                Some("/a".into()),
                None
            ),
            (
                "requests".into(),
                "sum".into(),
                Some("cumulative".into()),
                Some(4),
                None,
                Some("/b".into()),
                None
            ),
        ]
    );
}

#[tokio::test]
async fn normalizes_framework_attributes_and_lists_span_events() {
    let app = router(Store::in_memory().unwrap());
    let export = json!({
        "resourceSpans": [{
            "resource": {"attributes": [
                {"key": "service.name", "value": {"stringValue": "research-agent"}},
                {"key": "langfuse.environment", "value": {"stringValue": "staging"}}
            ]},
            "scopeSpans": [{
                "scope": {"name": "agent", "version": "1.0"},
                "spans": [
                    {
                        "traceId": TRACE_A,
                        "spanId": "aaaaaaaaaaaaaaaa",
                        "name": "agent.run",
                        "kind": 1,
                        "startTimeUnixNano": "1000",
                        "endTimeUnixNano": "5000",
                        "attributes": [
                            {"key": "langfuse.observation.model.name", "value": {"stringValue": "openai/gpt-5-mini"}},
                            {"key": "$ai_input_tokens", "value": {"intValue": "12"}},
                            {"key": "$ai_output_tokens", "value": {"intValue": "8"}},
                            {"key": "$ai_cache_read_input_tokens", "value": {"intValue": "3"}},
                            {"key": "langfuse.cost.total", "value": {"doubleValue": 0.004}},
                            {"key": "traceloop.input", "value": {"stringValue": "where is my order?"}},
                            {"key": "openai.output", "value": {"stringValue": "it arrives tomorrow"}},
                            {"key": "openinference.span.kind", "value": {"stringValue": "AGENT"}},
                            {"key": "overmind.expectations", "value": {"stringValue": "[{\"type\":\"contains\",\"value\":\"tomorrow\"}]"}}
                        ],
                        "events": [
                            {
                                "name": "overmind.score",
                                "timeUnixNano": "3000",
                                "attributes": [
                                    {"key": "score", "value": {"doubleValue": 0.95}},
                                    {"key": "reason", "value": {"stringValue": "answered clearly"}}
                                ]
                            },
                            {
                                "name": "checkpoint",
                                "timeUnixNano": "4000",
                                "attributes": []
                            }
                        ],
                        "status": {"code": 1}
                    }
                ]
            }]
        }]
    });

    let (status, _) = post(
        &app,
        "/api/v1/traces",
        "application/json",
        serde_json::to_vec(&export).unwrap(),
    )
    .await;
    assert_eq!(status, StatusCode::OK);

    // Re-ingesting the same span upserts without duplicating span events.
    let (status, _) = post(
        &app,
        "/api/v1/traces",
        "application/json",
        serde_json::to_vec(&export).unwrap(),
    )
    .await;
    assert_eq!(status, StatusCode::OK);

    let (_, trace) = rpc(&app, "GetTrace", json!({"traceId": TRACE_A})).await;
    assert_eq!(trace["usage"]["totalTokens"], "20");
    assert_eq!(trace["usage"]["cacheReadTokens"], "3");
    assert_eq!(trace["usage"]["totalCost"], 0.004);
    assert_eq!(trace["usage"]["model"], "openai/gpt-5-mini");

    let attrs = &trace["spans"][0]["attributes"];
    assert_eq!(attrs["overmind.input"], "where is my order?");
    assert_eq!(attrs["overmind.output"], "it arrives tomorrow");
    assert_eq!(attrs["overmind.span.type"], "agent");
    assert_eq!(
        trace["spans"][0]["resourceAttributes"]["deployment.environment.name"],
        "staging"
    );

    let (status, events) = rpc(&app, "ListEvents", json!({"traceId": TRACE_A})).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(events["totalCount"], "2");
    assert_eq!(events["events"][0]["name"], "checkpoint");
    assert_eq!(events["events"][1]["name"], "overmind.score");
    assert_eq!(events["events"][1]["attributes"]["score"], 0.95);

    let (_, filtered) = rpc(&app, "ListEvents", json!({"nameContains": "score"})).await;
    assert_eq!(filtered["totalCount"], "1");
}

#[tokio::test]
async fn lists_metrics_via_rpc() {
    let app = router(Store::in_memory().unwrap());
    let export = json!({
        "resourceMetrics": [{
            "resource": {"attributes": [
                {"key": "service.name", "value": {"stringValue": "billing-agent"}}
            ]},
            "scopeMetrics": [{
                "scope": {"name": "meter"},
                "metrics": [
                    {"name": "agent.tokens", "unit": "1", "sum": {
                        "aggregationTemporality": 2,
                        "isMonotonic": true,
                        "dataPoints": [{
                            "timeUnixNano": "2000",
                            "asInt": "42",
                            "attributes": [{"key": "$ai_model", "value": {"stringValue": "openai/gpt-5-mini"}}]
                        }]
                    }},
                    {"name": "agent.latency", "unit": "ms", "gauge": {
                        "dataPoints": [{
                            "timeUnixNano": "3000",
                            "asDouble": 125.5
                        }]
                    }}
                ]
            }]
        }]
    });
    let (status, _) = post(
        &app,
        "/v1/metrics",
        "application/json",
        serde_json::to_vec(&export).unwrap(),
    )
    .await;
    assert_eq!(status, StatusCode::OK);

    let (status, all) = rpc(&app, "ListMetrics", json!({})).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(all["totalCount"], "2");
    assert_eq!(all["points"][0]["metricName"], "agent.latency");
    assert_eq!(all["points"][0]["doubleValue"], 125.5);
    assert_eq!(all["points"][1]["metricName"], "agent.tokens");
    assert_eq!(all["points"][1]["intValue"], "42");
    assert_eq!(
        all["points"][1]["attributes"]["gen_ai.request.model"],
        "openai/gpt-5-mini"
    );

    let (_, gauges) = rpc(&app, "ListMetrics", json!({"metricType": "gauge"})).await;
    assert_eq!(gauges["totalCount"], "1");
}

#[tokio::test]
async fn ingests_and_lists_logs_with_filters() {
    let app = router(Store::in_memory().unwrap());
    let export = json!({
        "resourceLogs": [{
            "resource": {"attributes": [
                {"key": "service.name", "value": {"stringValue": "log-agent"}}
            ]},
            "scopeLogs": [{
                "scope": {"name": "logger", "version": "1.0"},
                "logRecords": [
                    {
                        "timeUnixNano": "1000",
                        "observedTimeUnixNano": "1005",
                        "severityNumber": 9,
                        "severityText": "INFO",
                        "body": {"stringValue": "started agent run"},
                        "traceId": TRACE_A,
                        "spanId": "1111111111111111",
                        "attributes": [
                            {"key": "$ai_session_id", "value": {"stringValue": "sess-99"}}
                        ]
                    },
                    {
                        "timeUnixNano": "2000",
                        "observedTimeUnixNano": "2005",
                        "severityNumber": 17,
                        "body": {"stringValue": "tool search timeout"},
                        "traceId": TRACE_B,
                        "spanId": "4444444444444444",
                        "attributes": [
                            {"key": "tool.error", "value": {"stringValue": "TimeoutError"}}
                        ]
                    }
                ]
            }]
        }]
    });
    let (status, _) = post(
        &app,
        "/api/v1/logs",
        "application/json",
        serde_json::to_vec(&export).unwrap(),
    )
    .await;
    assert_eq!(status, StatusCode::OK);

    let (status, all) = rpc(&app, "ListLogs", json!({})).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(all["totalCount"], "2");
    assert_eq!(all["logs"][0]["severityText"], "ERROR");
    assert_eq!(all["logs"][0]["body"], "tool search timeout");
    assert_eq!(all["logs"][0]["attributes"]["error.type"], "TimeoutError");
    assert_eq!(
        all["logs"][1]["attributes"]["gen_ai.conversation.id"],
        "sess-99"
    );

    let (_, errors_only) = rpc(&app, "ListLogs", json!({"severityMin": 17})).await;
    assert_eq!(errors_only["totalCount"], "1");

    let (_, by_trace) = rpc(&app, "ListLogs", json!({"traceId": TRACE_A})).await;
    assert_eq!(by_trace["totalCount"], "1");

    let (_, services) = rpc(&app, "ListServices", json!({})).await;
    assert_eq!(services["serviceNames"], json!(["log-agent"]));
}

#[tokio::test]
async fn lists_metrics_filtered_by_trace_and_span_from_exemplars_and_attributes() {
    let app = router(Store::in_memory().unwrap());
    let export = json!({
        "resourceMetrics": [{
            "resource": {"attributes": [
                {"key": "service.name", "value": {"stringValue": "metric-agent"}}
            ]},
            "scopeMetrics": [{
                "scope": {"name": "meter"},
                "metrics": [
                    {"name": "agent.exemplar.latency", "unit": "ms", "histogram": {
                        "aggregationTemporality": 2,
                        "dataPoints": [{
                            "timeUnixNano": "4000",
                            "count": "1",
                            "sum": 42.5,
                            "exemplars": [
                                {
                                    "timeUnixNano": "3999",
                                    "asDouble": 0.0,
                                    "traceId": "00000000000000000000000000000000",
                                    "spanId": "0000000000000000"
                                },
                                {
                                    "timeUnixNano": "4000",
                                    "asDouble": 42.5,
                                    "traceId": TRACE_A,
                                    "spanId": "2222222222222222"
                                }
                            ]
                        }]
                    }},
                    {"name": "agent.attr.tokens", "unit": "1", "sum": {
                        "aggregationTemporality": 2,
                        "isMonotonic": true,
                        "dataPoints": [{
                            "timeUnixNano": "3000",
                            "asInt": "15",
                            "attributes": [
                                {"key": "trace_id", "value": {"stringValue": TRACE_A}},
                                {"key": "span_id", "value": {"stringValue": "1111111111111111"}}
                            ]
                        }]
                    }},
                    {"name": "agent.dotted.score", "unit": "1", "gauge": {
                        "dataPoints": [{
                            "timeUnixNano": "2000",
                            "asDouble": 0.9,
                            "attributes": [
                                {"key": "trace.id", "value": {"stringValue": TRACE_B}},
                                {"key": "span.id", "value": {"stringValue": "4444444444444444"}}
                            ]
                        }]
                    }},
                    {"name": "agent.unbound", "unit": "1", "gauge": {
                        "dataPoints": [{
                            "timeUnixNano": "1000",
                            "asInt": "1"
                        }]
                    }}
                ]
            }]
        }]
    });

    let (status, _) = post(
        &app,
        "/api/v1/metrics",
        "application/json",
        serde_json::to_vec(&export).unwrap(),
    )
    .await;
    assert_eq!(status, StatusCode::OK);

    let (status, trace_a) = rpc(&app, "ListMetrics", json!({"traceId": TRACE_A})).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(trace_a["totalCount"], "2");
    assert_eq!(trace_a["points"][0]["metricName"], "agent.exemplar.latency");
    assert_eq!(trace_a["points"][0]["traceId"], TRACE_A);
    assert_eq!(trace_a["points"][0]["spanId"], "2222222222222222");
    assert_eq!(trace_a["points"][1]["metricName"], "agent.attr.tokens");
    assert_eq!(trace_a["points"][1]["traceId"], TRACE_A);
    assert_eq!(trace_a["points"][1]["spanId"], "1111111111111111");

    let (_, span_only) = rpc(
        &app,
        "ListMetrics",
        json!({"traceId": TRACE_A, "spanId": "2222222222222222"}),
    )
    .await;
    assert_eq!(span_only["totalCount"], "1");
    assert_eq!(
        span_only["points"][0]["metricName"],
        "agent.exemplar.latency"
    );

    let (_, trace_b) = rpc(&app, "ListMetrics", json!({"traceId": TRACE_B})).await;
    assert_eq!(trace_b["totalCount"], "1");
    assert_eq!(trace_b["points"][0]["metricName"], "agent.dotted.score");
    assert_eq!(trace_b["points"][0]["spanId"], "4444444444444444");
}

#[tokio::test]
async fn migrates_existing_metric_points_table_without_losing_data() {
    let path = std::env::temp_dir().join(format!(
        "otel-metrics-migrate-{}.duckdb",
        std::process::id()
    ));
    let _ = std::fs::remove_file(&path);
    {
        let conn = duckdb::Connection::open(&path).unwrap();
        conn.execute_batch(
            "CREATE TABLE metric_points (
                metric_name VARCHAR NOT NULL,
                description VARCHAR NOT NULL,
                unit VARCHAR NOT NULL,
                metric_type VARCHAR NOT NULL,
                temporality VARCHAR,
                is_monotonic BOOLEAN,
                service_name VARCHAR NOT NULL,
                resource_attrs JSON NOT NULL,
                scope_name VARCHAR NOT NULL,
                scope_version VARCHAR NOT NULL,
                attributes JSON NOT NULL,
                start_time_ns BIGINT,
                time_ns BIGINT NOT NULL,
                int_value BIGINT,
                double_value DOUBLE,
                count BIGINT,
                sum DOUBLE,
                min DOUBLE,
                max DOUBLE,
                buckets JSON,
                received_at_ms BIGINT NOT NULL
            );
            INSERT INTO metric_points VALUES (
                'legacy.metric', '', '1', 'gauge', NULL, NULL, 'legacy-svc',
                '{}', 'meter', '', '{}', NULL, 1000, 7, NULL, NULL, NULL, NULL, NULL, NULL, 100
            );",
        )
        .unwrap();
    }

    let app = router(Store::open(&path).unwrap());
    let export = json!({
        "resourceMetrics": [{
            "resource": {"attributes": [
                {"key": "service.name", "value": {"stringValue": "new-svc"}}
            ]},
            "scopeMetrics": [{
                "scope": {"name": "meter"},
                "metrics": [{
                    "name": "bound.metric",
                    "unit": "ms",
                    "gauge": {
                        "dataPoints": [{
                            "timeUnixNano": "2000",
                            "asDouble": 12.5,
                            "attributes": [
                                {"key": "trace_id", "value": {"stringValue": TRACE_A}},
                                {"key": "span_id", "value": {"stringValue": "1111111111111111"}}
                            ]
                        }]
                    }
                }]
            }]
        }]
    });
    let (status, _) = post(
        &app,
        "/api/v1/metrics",
        "application/json",
        serde_json::to_vec(&export).unwrap(),
    )
    .await;
    assert_eq!(status, StatusCode::OK);

    let (status, all) = rpc(&app, "ListMetrics", json!({})).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(all["totalCount"], "2");
    assert_eq!(all["points"][0]["metricName"], "bound.metric");
    assert_eq!(all["points"][0]["traceId"], TRACE_A);
    assert_eq!(all["points"][1]["metricName"], "legacy.metric");
    assert!(all["points"][1].get("traceId").is_none());

    let (_, filtered) = rpc(&app, "ListMetrics", json!({"traceId": TRACE_A})).await;
    assert_eq!(filtered["totalCount"], "1");
    assert_eq!(filtered["points"][0]["metricName"], "bound.metric");

    drop(app);
    let _ = std::fs::remove_file(&path);
}

#[tokio::test]
async fn telemetry_metrics_computes_red_genai_buckets_and_breakdowns() {
    let app = router(Store::in_memory().unwrap());
    let base: u64 = 1_700_000_000_000_000_000;
    let export = json!({
        "resourceSpans": [
            {
                "resource": {"attributes": [
                    {"key": "service.name", "value": {"stringValue": "support-bot"}}
                ]},
                "scopeSpans": [{
                    "scope": {"name": "agent"},
                    "spans": [
                        {
                            "traceId": TRACE_A,
                            "spanId": "1111111111111111",
                            "name": "llm.chat",
                            "kind": 1,
                            "startTimeUnixNano": base.to_string(),
                            "endTimeUnixNano": (base + 100_000_000).to_string(),
                            "attributes": [
                                {"key": "gen_ai.request.model", "value": {"stringValue": "openai/gpt-5-mini"}},
                                {"key": "gen_ai.usage.input_tokens", "value": {"intValue": "100"}},
                                {"key": "gen_ai.usage.output_tokens", "value": {"intValue": "50"}},
                                {"key": "overmind.cost", "value": {"doubleValue": 0.002}}
                            ],
                            "status": {"code": 1}
                        },
                        {
                            "traceId": TRACE_A,
                            "spanId": "2222222222222222",
                            "parentSpanId": "1111111111111111",
                            "name": "llm.chat",
                            "kind": 1,
                            "startTimeUnixNano": (base + 60_000_000_000).to_string(),
                            "endTimeUnixNano": (base + 60_300_000_000).to_string(),
                            "attributes": [
                                {"key": "gen_ai.request.model", "value": {"stringValue": "openai/gpt-5-mini"}},
                                {"key": "gen_ai.usage.input_tokens", "value": {"intValue": "200"}},
                                {"key": "gen_ai.usage.output_tokens", "value": {"intValue": "100"}},
                                {"key": "overmind.cost", "value": {"doubleValue": 0.004}}
                            ],
                            "status": {"code": 2}
                        }
                    ]
                }]
            },
            {
                "resource": {"attributes": [
                    {"key": "service.name", "value": {"stringValue": "search-worker"}}
                ]},
                "scopeSpans": [{
                    "scope": {"name": "worker"},
                    "spans": [
                        {
                            "traceId": TRACE_B,
                            "spanId": "3333333333333333",
                            "name": "tool.search",
                            "kind": 1,
                            "startTimeUnixNano": (base + 60_000_000_000).to_string(),
                            "endTimeUnixNano": (base + 60_050_000_000).to_string(),
                            "attributes": [],
                            "status": {"code": 1}
                        }
                    ]
                }]
            }
        ]
    });
    let (status, _) = post(
        &app,
        "/api/v1/traces",
        "application/json",
        serde_json::to_vec(&export).unwrap(),
    )
    .await;
    assert_eq!(status, StatusCode::OK);

    let (status, res) = rpc(&app, "GetTelemetryMetrics", json!({"bucketSeconds": "60"})).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(res["totalTraces"], "2");
    assert_eq!(res["totalSpans"], "3");
    assert_eq!(res["errorSpans"], "1");
    assert!((res["errorRate"].as_f64().unwrap() - (1.0 / 3.0)).abs() < 1e-6);
    assert!((res["p50DurationMs"].as_f64().unwrap() - 100.0).abs() < 1e-6);
    assert_eq!(res["totalInputTokens"], "300");
    assert_eq!(res["totalOutputTokens"], "150");
    assert_eq!(res["totalTokens"], "450");
    assert!((res["totalCostUsd"].as_f64().unwrap() - 0.006).abs() < 1e-9);
    assert_eq!(res["buckets"].as_array().unwrap().len(), 2);
    assert_eq!(res["byService"].as_array().unwrap().len(), 2);
    assert_eq!(res["byService"][0]["serviceName"], "support-bot");
    assert_eq!(res["byService"][0]["spanCount"], "2");
    assert_eq!(res["byService"][1]["serviceName"], "search-worker");
    assert!(res["byService"][1].get("costUsd").is_none());
    assert_eq!(res["byModel"].as_array().unwrap().len(), 1);
    assert_eq!(res["byModel"][0]["model"], "openai/gpt-5-mini");
    assert_eq!(res["byModel"][0]["callCount"], "2");
    assert_eq!(res["byModel"][0]["errorCount"], "1");

    // Service without measured cost must keep totalCostUsd unset (never zero-filled).
    let (status, no_cost) = rpc(
        &app,
        "GetTelemetryMetrics",
        json!({"serviceNames": ["search-worker"]}),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(no_cost["totalSpans"], "1");
    assert!(no_cost.get("totalCostUsd").is_none());
    assert!(no_cost["buckets"][0].get("costUsd").is_none());
}

#[tokio::test]
async fn query_metrics_returns_catalog_grouped_series_histograms_and_exemplars() {
    let app = router(Store::in_memory().unwrap());
    let base: u64 = 1_700_000_000_000_000_000;
    let export = json!({
        "resourceMetrics": [{
            "resource": {"attributes": [
                {"key": "service.name", "value": {"stringValue": "gateway"}}
            ]},
            "scopeMetrics": [{
                "scope": {"name": "meter"},
                "metrics": [
                    {
                        "name": "http.requests",
                        "description": "HTTP request count",
                        "unit": "1",
                        "sum": {
                            "aggregationTemporality": 1,
                            "isMonotonic": true,
                            "dataPoints": [
                                {
                                    "timeUnixNano": base.to_string(),
                                    "asInt": "10",
                                    "attributes": [{"key": "http.route", "value": {"stringValue": "/chat"}}]
                                },
                                {
                                    "timeUnixNano": (base + 60_000_000_000).to_string(),
                                    "asInt": "20",
                                    "attributes": [{"key": "http.route", "value": {"stringValue": "/chat"}}]
                                },
                                {
                                    "timeUnixNano": base.to_string(),
                                    "asInt": "5",
                                    "attributes": [{"key": "http.route", "value": {"stringValue": "/health"}}]
                                }
                            ]
                        }
                    },
                    {
                        "name": "http.duration",
                        "description": "Request latency",
                        "unit": "ms",
                        "histogram": {
                            "aggregationTemporality": 1,
                            "dataPoints": [
                                {
                                    "timeUnixNano": base.to_string(),
                                    "count": "3",
                                    "sum": 30.0,
                                    "min": 2.0,
                                    "max": 20.0,
                                    "explicitBounds": [5.0, 15.0],
                                    "bucketCounts": ["1", "1", "1"],
                                    "exemplars": [{
                                        "timeUnixNano": base.to_string(),
                                        "asDouble": 20.0,
                                        "traceId": TRACE_A,
                                        "spanId": "1111111111111111"
                                    }]
                                },
                                {
                                    "timeUnixNano": (base + 60_000_000_000).to_string(),
                                    "count": "2",
                                    "sum": 50.0,
                                    "min": 10.0,
                                    "max": 40.0,
                                    "explicitBounds": [5.0, 15.0],
                                    "bucketCounts": ["0", "1", "1"]
                                }
                            ]
                        }
                    }
                ]
            }]
        }]
    });
    let (status, _) = post(
        &app,
        "/api/v1/metrics",
        "application/json",
        serde_json::to_vec(&export).unwrap(),
    )
    .await;
    assert_eq!(status, StatusCode::OK);

    // Empty metricName returns full catalog and auto-selects top metric (http.requests, 3 pts).
    let (status, auto) = rpc(
        &app,
        "QueryMetrics",
        json!({"aggregation": "sum", "groupBy": "http.route", "bucketSeconds": "60"}),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(auto["catalog"].as_array().unwrap().len(), 2);
    assert_eq!(auto["selectedMetric"]["name"], "http.requests");
    assert_eq!(
        auto["selectedMetric"]["attributeKeys"],
        json!(["http.route"])
    );
    assert!(
        !auto["selectedMetric"]["sparkline"]
            .as_array()
            .unwrap()
            .is_empty()
    );
    assert_eq!(auto["summary"]["totalPoints"], "3");

    let series = auto["series"].as_array().unwrap();
    assert_eq!(series.len(), 2);
    assert_eq!(series[0]["label"], "/chat");
    assert_eq!(series[0]["points"].as_array().unwrap().len(), 2);
    assert_eq!(series[0]["points"][0]["value"], 10.0);
    assert_eq!(series[0]["points"][1]["value"], 20.0);
    assert_eq!(series[1]["label"], "/health");
    assert_eq!(series[1]["points"][0]["value"], 5.0);

    // Histogram query returns aggregated buckets and exemplars linked to trace.
    let (status, hist) = rpc(
        &app,
        "QueryMetrics",
        json!({"metricName": "http.duration", "bucketSeconds": "60"}),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(hist["selectedMetric"]["kind"], "histogram");
    let buckets = hist["histogramBuckets"].as_array().unwrap();
    assert_eq!(buckets.len(), 3);
    assert_eq!(buckets[0]["label"], "≤ 5");
    assert_eq!(buckets[0]["count"], "1");
    assert_eq!(buckets[1]["label"], "≤ 15");
    assert_eq!(buckets[1]["count"], "2");
    assert_eq!(buckets[2]["label"], "+Inf");
    assert_eq!(buckets[2]["count"], "2");
    assert!(buckets[2].get("upperBound").is_none());

    let exemplars = hist["exemplars"].as_array().unwrap();
    assert_eq!(exemplars.len(), 1);
    assert_eq!(exemplars[0]["traceId"], TRACE_A);
    assert_eq!(exemplars[0]["spanId"], "1111111111111111");
    assert_eq!(exemplars[0]["serviceName"], "gateway");
}

#[tokio::test]
async fn buffered_ingest_flushes_batches_and_returns_503_on_backpressure() {
    use std::time::Duration;

    use otel::{IngestConfig, IngestQueue, router_buffered};

    // 1. End-to-end buffered flush + graceful drain.
    let store = Store::in_memory().unwrap();
    let cfg = IngestConfig {
        queue_cap: 16,
        flush_interval: Duration::from_millis(20),
        max_batch_spans: 500,
        ..Default::default()
    };
    let (queue, flusher) = IngestQueue::spawn(store.clone(), cfg);
    let app = router_buffered(store.clone(), queue);

    let (status, _) = post(
        &app,
        "/v1/traces",
        "application/json",
        serde_json::to_vec(&otlp_json_export()).unwrap(),
    )
    .await;
    assert_eq!(status, StatusCode::OK);

    // Graceful shutdown drains all queued batches into DuckDB deterministically.
    flusher.shutdown().await;

    let (status, list) = rpc(&app, "ListTraces", json!({})).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(list["totalCount"], "2");

    // 2. Backpressure: full queue returns 503 Service Unavailable with Retry-After: 1.
    let bp_store = Store::in_memory().unwrap();
    let (bp_queue, _rx_held_open) = IngestQueue::channel(1);
    let bp_app = router_buffered(bp_store, bp_queue);

    let payload = serde_json::to_vec(&otlp_json_export()).unwrap();
    let (status1, _) = post(&bp_app, "/v1/traces", "application/json", payload.clone()).await;
    assert_eq!(status1, StatusCode::OK);

    let resp2 = bp_app
        .clone()
        .oneshot(
            Request::post("/v1/traces")
                .header("content-type", "application/json")
                .body(Body::from(payload))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(resp2.status(), StatusCode::SERVICE_UNAVAILABLE);
    assert_eq!(
        resp2
            .headers()
            .get("retry-after")
            .and_then(|v| v.to_str().ok()),
        Some("1")
    );
}

#[tokio::test]
async fn list_traces_root_fast_path_paginates_and_aggregates_usage() {
    let app = router(Store::in_memory().unwrap());
    let export = json!({
        "resourceSpans": [{
            "resource": {"attributes": [
                {"key": "service.name", "value": {"stringValue": "support-bot"}}
            ]},
            "scopeSpans": [{
                "scope": {"name": "agent", "version": "1.0"},
                "spans": [
                    span(TRACE_A, "1111111111111111", "", "agent.run", 1_000, json!({})),
                    span(TRACE_A, "2222222222222222", "1111111111111111", "llm.chat", 2_000, json!({
                        "gen_ai.request.model": "openai/gpt-5-mini",
                        "gen_ai.usage.input_tokens": 100,
                        "gen_ai.usage.output_tokens": 25,
                        "cost": 0.005,
                    })),
                    span(TRACE_B, "3333333333333333", "", "agent.run", 5_000, json!({})),
                    span(TRACE_B, "4444444444444444", "3333333333333333", "llm.chat", 6_000, json!({
                        "gen_ai.request.model": "anthropic/claude-sonnet-4.5",
                        "gen_ai.usage.input_tokens": 40,
                        "gen_ai.usage.output_tokens": 10,
                        "cost": 0.002,
                    })),
                ],
            }],
        }],
    });
    let (status, _) = post(
        &app,
        "/api/v1/traces",
        "application/json",
        serde_json::to_vec(&export).unwrap(),
    )
    .await;
    assert_eq!(status, StatusCode::OK);

    let (status, page1) = rpc(&app, "ListTraces", json!({"pageSize": 1})).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(page1["totalCount"], "2");
    assert_eq!(page1["nextPageToken"], "1");
    assert_eq!(span_ids(&page1), ["3333333333333333"]);
    assert_eq!(page1["rows"][0]["usage"]["totalTokens"], "50");
    assert_eq!(page1["rows"][0]["usage"]["totalCost"], 0.002);
    assert_eq!(
        page1["rows"][0]["usage"]["model"],
        "anthropic/claude-sonnet-4.5"
    );

    let (status, page2) = rpc(&app, "ListTraces", json!({"pageSize": 1, "pageToken": "1"})).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(page2["totalCount"], "2");
    assert!(page2.get("nextPageToken").is_none());
    assert_eq!(span_ids(&page2), ["1111111111111111"]);
    assert_eq!(page2["rows"][0]["usage"]["totalTokens"], "125");
    assert_eq!(page2["rows"][0]["usage"]["totalCost"], 0.005);
    assert_eq!(page2["rows"][0]["usage"]["model"], "openai/gpt-5-mini");
}

#[test]
fn telemetry_tables_have_no_art_indexes_and_drop_legacy_secondary_indexes() {
    let pid = std::process::id();
    let fresh_path = std::env::temp_dir().join(format!("otel-no-art-fresh-{pid}.duckdb"));
    let _ = std::fs::remove_file(&fresh_path);
    {
        let store = Store::open(&fresh_path).unwrap();
        let conn = store.try_clone_connection().unwrap();
        let index_count: i64 = conn
            .query_row(
                "SELECT CAST(COUNT(*) AS BIGINT)
                 FROM duckdb_indexes()
                 WHERE table_name IN ('spans', 'span_events', 'logs', 'metric_points')",
                [],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(
            index_count, 0,
            "append-only telemetry tables must not create ART indexes"
        );

        let pk_count: i64 = conn
            .query_row(
                "SELECT CAST(COUNT(*) AS BIGINT)
                 FROM duckdb_constraints()
                 WHERE table_name = 'spans' AND constraint_type = 'PRIMARY KEY'",
                [],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(
            pk_count, 0,
            "spans table must not have a PRIMARY KEY ART index"
        );
    }
    let _ = std::fs::remove_file(&fresh_path);
    let _ = std::fs::remove_dir_all(trace_types::temp_dir_for_db(&fresh_path));

    // Existing database containing legacy secondary ART indexes should drop them on open.
    let legacy_path = std::env::temp_dir().join(format!("otel-no-art-legacy-{pid}.duckdb"));
    let _ = std::fs::remove_file(&legacy_path);
    {
        let store = Store::open(&legacy_path).unwrap();
        let conn = store.try_clone_connection().unwrap();
        conn.execute_batch(
            "CREATE INDEX spans_trace_idx ON spans (trace_id);
             CREATE INDEX span_events_trace_idx ON span_events (trace_id);
             CREATE INDEX logs_trace_idx ON logs (trace_id);
             CREATE INDEX metric_points_trace_idx ON metric_points (trace_id);",
        )
        .unwrap();
        let before: i64 = conn
            .query_row(
                "SELECT CAST(COUNT(*) AS BIGINT)
                 FROM duckdb_indexes()
                 WHERE table_name IN ('spans', 'span_events', 'logs', 'metric_points')",
                [],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(before, 4);
    }
    {
        let reopened = Store::open(&legacy_path).unwrap();
        let conn = reopened.try_clone_connection().unwrap();
        let after: i64 = conn
            .query_row(
                "SELECT CAST(COUNT(*) AS BIGINT)
                 FROM duckdb_indexes()
                 WHERE table_name IN ('spans', 'span_events', 'logs', 'metric_points')",
                [],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(
            after, 0,
            "legacy secondary ART indexes must be dropped on open"
        );
    }
    let _ = std::fs::remove_file(&legacy_path);
    let _ = std::fs::remove_dir_all(trace_types::temp_dir_for_db(&legacy_path));
}

#[test]
fn recent_spans_returns_newest_spans_in_chronological_order_when_exceeding_limit() {
    use otel::{SpanRecord, SpanSource, SpanUsage};

    let store = Store::in_memory().unwrap();
    let spans: Vec<SpanRecord> = (1..=10)
        .map(|i| SpanRecord {
            span_id: format!("{i:016x}"),
            trace_id: format!("{i:032x}"),
            parent_span_id: None,
            name: format!("span-{i}"),
            kind: 1,
            start_time_ns: i * 1_000,
            end_time_ns: i * 1_000 + 500,
            duration_ns: 500,
            status_code: 1,
            status_message: String::new(),
            service_name: "bench-svc".into(),
            resource_attrs: json!({}),
            scope_name: "agent".into(),
            scope_version: "1.0".into(),
            attributes: json!({}),
            events: json!([]),
            links: json!([]),
            usage: SpanUsage::default(),
            received_at_ms: 1_000 + i,
        })
        .collect();
    store.insert_spans(spans).unwrap();

    let recent = store.recent_spans(0, 3).unwrap();
    let start_times: Vec<i64> = recent.iter().map(|s| s.start_time_ns).collect();
    assert_eq!(
        start_times,
        vec![8_000, 9_000, 10_000],
        "recent_spans must return the newest N spans in ascending chronological order"
    );
}

fn import_request(key: &str, export: &Value, cancel: bool) -> pb::PublishTraceImportRequest {
    use sha2::{Digest, Sha256};
    let data = serde_json::to_vec(export).unwrap();
    pb::PublishTraceImportRequest {
        request_key: key.into(),
        fingerprint: hex::encode(Sha256::digest(&data)),
        otlp_json: if cancel { Vec::new() } else { data }.into(),
        cancel,
        ..Default::default()
    }
}

async fn publish_import(
    app: &Router,
    request: pb::PublishTraceImportRequest,
) -> (StatusCode, Vec<u8>) {
    post(
        app,
        "/api.v1.TraceService/PublishTraceImport",
        "application/proto",
        request.encode_to_vec(),
    )
    .await
}

#[tokio::test]
async fn import_receipt_fences_delayed_writes_and_recovers_lost_replies() {
    for cancel_first in [true, false] {
        let store = Store::in_memory().unwrap();
        let app = router(store.clone());
        let export = otlp_json_export();
        let (status, body) =
            publish_import(&app, import_request("page", &export, cancel_first)).await;
        assert_eq!(status, StatusCode::OK);
        let receipt = pb::PublishTraceImportResponse::decode_from_slice(&body).unwrap();
        for cancel in [false, true, false] {
            let (status, repeated) =
                publish_import(&app, import_request("page", &export, cancel)).await;
            assert_eq!(status, StatusCode::OK);
            assert_eq!(
                pb::PublishTraceImportResponse::decode_from_slice(&repeated).unwrap(),
                receipt
            );
        }
        assert_eq!(receipt.created_spans, if cancel_first { 0 } else { 5 });
        assert_eq!(
            store.trace_spans(TRACE_A).unwrap().len(),
            if cancel_first { 0 } else { 3 }
        );
        let (status, _) = publish_import(&app, import_request("page", &json!({}), false)).await;
        assert_eq!(status, StatusCode::CONFLICT);
    }
}

#[tokio::test]
async fn import_validation_rejects_changed_bytes_invalid_ids_and_conflicting_duplicates() {
    let store = Store::in_memory().unwrap();
    let app = router(store.clone());
    let export = otlp_json_export();
    let mut mismatch = import_request("page", &export, false);
    mismatch.fingerprint = "0".repeat(64);
    assert_eq!(
        publish_import(&app, mismatch).await.0,
        StatusCode::BAD_REQUEST
    );
    let mut invalid = export.clone();
    invalid["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["spanId"] = json!("bad");
    assert_eq!(
        publish_import(&app, import_request("page", &invalid, false))
            .await
            .0,
        StatusCode::BAD_REQUEST
    );
    let mut duplicate = export.clone();
    let rows = duplicate["resourceSpans"][0]["scopeSpans"][0]["spans"]
        .as_array_mut()
        .unwrap();
    let mut changed = rows[0].clone();
    changed["name"] = json!("different");
    rows.push(changed);
    assert_eq!(
        publish_import(&app, import_request("page", &duplicate, false))
            .await
            .0,
        StatusCode::BAD_REQUEST
    );
    assert!(store.trace_spans(TRACE_A).unwrap().is_empty());
    let (status, body) = publish_import(&app, import_request("page", &json!({}), false)).await;
    assert_eq!(status, StatusCode::OK);
    let receipt = pb::PublishTraceImportResponse::decode_from_slice(&body).unwrap();
    assert_eq!((receipt.created_spans, receipt.observed_spans), (0, 0));
}

#[tokio::test]
async fn import_counts_use_project_wide_span_identity_and_preserve_provenance() {
    let store = Store::in_memory().unwrap();
    let app = router(store.clone());
    let mut export = otlp_json_export();
    let rows = export["resourceSpans"][0]["scopeSpans"][0]["spans"]
        .as_array_mut()
        .unwrap();
    rows.truncate(1);
    rows[0]["attributes"] = json!([{"key":"connector.version","value":{"intValue":"1"}}]);
    assert_eq!(
        publish_import(&app, import_request("first", &export, false))
            .await
            .0,
        StatusCode::OK
    );
    export["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["traceId"] = json!(TRACE_B);
    let (_, older) = publish_import(&app, import_request("older", &export, false)).await;
    let older = pb::PublishTraceImportResponse::decode_from_slice(&older).unwrap();
    assert_eq!(older.created_spans, 0);
    assert_eq!(older.trace_ids, [TRACE_A]);
    export["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["attributes"][0]["value"]["intValue"] =
        json!("2");
    let (_, moved) = publish_import(&app, import_request("moved", &export, false)).await;
    let moved = pb::PublishTraceImportResponse::decode_from_slice(&moved).unwrap();
    assert_eq!((moved.created_spans, moved.observed_spans), (0, 1));
    assert_eq!(moved.trace_ids, [TRACE_B]);
    assert!(store.trace_spans(TRACE_A).unwrap().is_empty());
    assert_eq!(
        store.trace_spans(TRACE_B).unwrap()[0].attributes["overmind.connector.import_page"],
        "first"
    );
}

#[test]
fn independent_imports_serialize_creation_counts() {
    let store = Store::in_memory().unwrap();
    let spans = otel::otlp::span_records(serde_json::from_value(otlp_json_export()).unwrap(), 1);
    let workers: Vec<_> = (0..4)
        .map(|n| {
            let store = store.clone();
            let spans = spans.clone();
            std::thread::spawn(move || {
                store
                    .publish_trace_import(&format!("page-{n}"), &"a".repeat(64), spans, false)
                    .unwrap()
            })
        })
        .collect();
    let receipts: Vec<_> = workers.into_iter().map(|w| w.join().unwrap()).collect();
    assert_eq!(receipts.iter().map(|r| r.created_spans).sum::<i64>(), 5);
    assert!(receipts.iter().all(|r| r.observed_spans == 5));
}

#[test]
fn receipt_and_spans_commit_together_and_cancel_fence_survives_reopen() {
    let path = std::env::temp_dir().join(format!(
        "receipt-{}-{}.duckdb",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ));
    let connection = duckdb::Connection::open(&path).unwrap();
    connection.execute_batch("CREATE TABLE trace_import_receipts (request_key VARCHAR PRIMARY KEY, fingerprint VARCHAR, state VARCHAR CHECK (state = 'cancelled'), created_spans BIGINT, observed_spans BIGINT, trace_ids JSON)").unwrap();
    drop(connection);
    let store = Store::open(&path).unwrap();
    let spans = otel::otlp::span_records(serde_json::from_value(otlp_json_export()).unwrap(), 1);
    assert!(
        store
            .publish_trace_import("rollback", &"a".repeat(64), spans.clone(), false)
            .is_err()
    );
    assert!(store.trace_spans(TRACE_A).unwrap().is_empty());
    let cancelled = store
        .publish_trace_import("cancel", &"b".repeat(64), vec![], true)
        .unwrap();
    drop(store);
    let store = Store::open(&path).unwrap();
    assert_eq!(
        store
            .publish_trace_import("cancel", &"b".repeat(64), spans, false)
            .unwrap(),
        cancelled
    );
    assert!(store.trace_spans(TRACE_A).unwrap().is_empty());
    drop(store);
    std::fs::remove_file(path).unwrap();
}

#[tokio::test]
async fn import_payload_limit_applies_to_decoded_bytes_in_json_and_proto() {
    use sha2::{Digest, Sha256};
    let app = router(Store::in_memory().unwrap());
    let mut data = vec![b' '; 6 * 1024 * 1024];
    data.extend_from_slice(b"{}");
    let fingerprint = hex::encode(Sha256::digest(&data));
    let request = pb::PublishTraceImportRequest {
        request_key: "large-proto".into(),
        fingerprint: fingerprint.clone(),
        otlp_json: data.into(),
        ..Default::default()
    };
    assert_eq!(publish_import(&app, request).await.0, StatusCode::OK);
    let (status, _) = rpc(
        &app,
        "PublishTraceImport",
        json!({
            "requestKey": "large-json", "fingerprint": fingerprint,
            "otlpJson": "ICAg".repeat(2 * 1024 * 1024) + "e30="
        }),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    let oversized = pb::PublishTraceImportRequest {
        request_key: "oversized".into(),
        fingerprint: "0".repeat(64),
        otlp_json: vec![b' '; 16 * 1024 * 1024 + 1].into(),
        ..Default::default()
    };
    assert_eq!(
        publish_import(&app, oversized).await.0,
        StatusCode::BAD_REQUEST
    );
}

#[test]
fn same_import_requests_share_one_receipt_and_deleted_data_stays_deleted() {
    let store = Store::in_memory().unwrap();
    let mut spans =
        otel::otlp::span_records(serde_json::from_value(otlp_json_export()).unwrap(), 1);
    for span in &mut spans {
        span.resource_attrs["connector.credential_id"] = json!("source");
    }
    let workers: Vec<_> = (0..4)
        .map(|_| {
            let store = store.clone();
            let spans = spans.clone();
            std::thread::spawn(move || {
                store
                    .publish_trace_import("same-page", &"a".repeat(64), spans, false)
                    .unwrap()
            })
        })
        .collect();
    let receipts: Vec<_> = workers
        .into_iter()
        .map(|worker| worker.join().unwrap())
        .collect();
    assert!(receipts.iter().all(|receipt| receipt == &receipts[0]));
    assert_eq!(receipts[0].created_spans, 5);
    assert_eq!(store.delete_connector_spans("source").unwrap(), 5);
    assert_eq!(
        store
            .publish_trace_import("same-page", &"a".repeat(64), spans, false)
            .unwrap(),
        receipts[0]
    );
    assert!(store.trace_spans(TRACE_A).unwrap().is_empty());
}

#[test]
fn import_rejects_conflicting_stored_creation_provenance_without_mutation() {
    let store = Store::in_memory().unwrap();
    let spans = otel::otlp::span_records(serde_json::from_value(otlp_json_export()).unwrap(), 1);
    store
        .publish_trace_import("original", &"a".repeat(64), spans.clone(), false)
        .unwrap();
    let connection = store.try_clone_connection().unwrap();
    connection
        .execute_batch("INSERT INTO spans SELECT * FROM spans")
        .unwrap();
    connection.execute_batch("UPDATE spans SET attributes = json_merge_patch(attributes, '{\"overmind.connector.import_page\":\"conflicting\"}'::JSON) WHERE rowid = (SELECT max(rowid) FROM spans)").unwrap();
    assert!(
        store
            .publish_trace_import("conflict", &"b".repeat(64), spans, false)
            .is_err()
    );
    let count: i64 = connection
        .query_row("SELECT count(*) FROM trace_import_receipts", [], |row| {
            row.get(0)
        })
        .unwrap();
    assert_eq!(count, 1);
}
