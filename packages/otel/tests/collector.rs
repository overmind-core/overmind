use std::{io::Write, ops::ControlFlow};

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
use otel::{Steps, Store, pb, router, stream::ReadIds};
use prost::Message as _;
use serde_json::{Value, json};
use tower::ServiceExt;
use trace_types::{Change, SpanKey, SpanSource};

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

    let (status, error) = rpc(&app, "GetTrace", json!({"traceId": "ff"})).await;
    assert_eq!((status, &error["code"]), (StatusCode::NOT_FOUND, &json!("not_found")));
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
    assert_eq!(all["points"][1]["temporality"], "cumulative");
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

/// An ART index cannot leave memory for the disk.
#[test]
fn telemetry_tables_have_no_indexes_also_when_an_older_release_made_them() {
    let (store, path) = small_store("no-art", 64 << 20);
    let count = |store: &Store, sql: &str| -> i64 {
        let conn = store.try_clone_connection().unwrap();
        conn.query_row(sql, [], |row| row.get(0)).unwrap()
    };
    let indexes = "SELECT count(*) FROM duckdb_indexes()
        WHERE table_name IN ('spans', 'span_events', 'logs', 'metric_points')";
    let keys = "SELECT count(*) FROM duckdb_constraints()
        WHERE table_name = 'spans' AND constraint_type = 'PRIMARY KEY'";
    assert_eq!((count(&store, indexes), count(&store, keys)), (0, 0));

    let conn = store.try_clone_connection().unwrap();
    for table in ["spans", "span_events", "logs", "metric_points"] {
        conn.execute_batch(&format!("CREATE INDEX {table}_trace_idx ON {table} (trace_id)")).unwrap();
    }
    assert_eq!(count(&store, indexes), 4);
    drop((conn, store));
    assert_eq!(count(&Store::open(&path).unwrap(), indexes), 0);
    let _ = std::fs::remove_file(&path);
}

fn stored_span(trace: &str, id: i64, attributes: Value) -> otel::SpanRecord {
    otel::SpanRecord {
        span_id: format!("{id:016x}"),
        trace_id: trace.into(),
        parent_span_id: None,
        name: format!("span-{id}"),
        kind: 1,
        start_time_ns: id * 1_000,
        end_time_ns: id * 1_000 + 500,
        duration_ns: 500,
        status_code: 1,
        status_message: String::new(),
        service_name: "svc".into(),
        resource_attrs: json!({ "overmind.capability.id": "from-resource" }),
        scope_name: "agent".into(),
        scope_version: "1.0".into(),
        attributes,
        events: json!([]),
        links: json!([]),
        usage: otel::SpanUsage::default(),
        received_at_ms: 1_000 + id,
    }
}

#[test]
fn a_group_is_read_whole_and_in_order_whatever_its_size() {
    let store = Store::in_memory().unwrap();
    let conversation = |id: i64| {
        stored_span(
            if id % 2 == 0 { TRACE_A } else { TRACE_B },
            id,
            json!({ "gen_ai.conversation.id": "c1", "overmind.input": "x".repeat(20_000) }),
        )
    };
    let mut spans: Vec<_> = (1..=1_500).rev().map(conversation).collect();
    spans.push(stored_span(TRACE_A, 2_000, json!({})));
    store.insert_spans(spans).unwrap();

    let mut seen = Vec::new();
    store
        .for_each_span(SpanKey::Group, &["conversation:c1".into()], 0, &mut |span| {
            seen.push(span.start_time_ns / 1_000);
            ControlFlow::Continue(())
        })
        .unwrap();
    assert_eq!(seen, (1..=1_500).collect::<Vec<i64>>());
}

#[test]
fn readers_find_what_changed_since_their_last_run_also_after_a_restart() {
    let path = std::env::temp_dir().join(format!("otel-changes-{}.duckdb", std::process::id()));
    let _ = std::fs::remove_file(&path);
    let changed = |store: &Store, after: &Change| -> Vec<Change> {
        let until = Change::end_of(store.latest_change().unwrap().unwrap());
        store.changed(SpanKey::Trace, after, &until, 0, 10).unwrap()
    };
    let last = {
        let store = Store::open(&path).unwrap();
        store
            .insert_spans(vec![
                stored_span(TRACE_A, 1, json!({})),
                stored_span(TRACE_B, 2, json!({})),
            ])
            .unwrap();
        let first = changed(&store, &Change::default());
        assert_eq!(first.len(), 2);
        assert_eq!(changed(&store, &first[0]), first[1..]);
        assert!(changed(&store, &first[1]).is_empty());
        first[1].clone()
    };

    let store = Store::open(&path).unwrap();
    assert!(changed(&store, &last).is_empty());
    store
        .insert_spans(vec![stored_span(TRACE_A, 3, json!({}))])
        .unwrap();
    let keys: Vec<String> = changed(&store, &last).into_iter().map(|c| c.key).collect();
    assert_eq!(keys, [TRACE_A]);
    drop(store);
    let _ = std::fs::remove_file(&path);
}

/// The number must not be out before the spans are: a reader would take them as read.
#[test]
fn a_reader_beside_a_writer_misses_no_change() {
    const WRITES: i64 = 300;
    let store = Store::in_memory().unwrap();
    let writer = store.clone();
    let writing = std::thread::spawn(move || {
        for id in 1..=WRITES {
            let span = stored_span(&format!("{id:032x}"), id, json!({}));
            writer.insert_spans(vec![span]).unwrap();
        }
    });
    let mut seen = std::collections::HashSet::new();
    let mut after = Change::default();
    loop {
        let done = writing.is_finished();
        let until = Change::end_of(store.latest_change().unwrap().unwrap());
        let found = store.changed(SpanKey::Trace, &after, &until, 0, 10_000);
        seen.extend(found.unwrap().into_iter().map(|change| change.key));
        after = until;
        if done {
            break;
        }
    }
    writing.join().unwrap();
    assert_eq!(seen.len() as i64, WRITES);
}

/// A store in a file of its own, with `bytes` of memory for its queries.
fn small_store(name: &str, bytes: u64) -> (Store, std::path::PathBuf) {
    let path = std::env::temp_dir().join(format!("otel-{name}-{}.duckdb", std::process::id()));
    let _ = std::fs::remove_file(&path);
    (Store::open_within(&path, Some(bytes)).unwrap(), path)
}

fn events_of(store: &Store, span_id: &str) -> Vec<Value> {
    let request = pb::ListEventsRequest {
        span_id: span_id.into(),
        ..Default::default()
    };
    let page = store.list_events(&request, 0, 10).unwrap();
    page.events.into_iter().map(|e| e.attributes).collect()
}

#[test]
fn long_texts_come_back_as_they_were_sent() {
    let (store, path) = small_store("texts", 64 << 20);
    let long = "é\"\n".repeat(9_000);
    let mut spans = vec![
        stored_span(
            TRACE_A,
            1,
            json!({
                "overmind.input": long,
                "overmind.capability.id": "own",
                "gen_ai.input.messages": [{ "role": "user", "content": long }],
                "last": 7,
            }),
        ),
        stored_span(TRACE_A, 2, json!({ "short": { "$text": [1, 2] }, "$text": [1, 2] })),
        stored_span(TRACE_A, 3, json!({ "$text": [1, 2] })),
        stored_span(TRACE_A, 4, json!({ "b": 1, "a": "x".repeat(600) })),
        stored_span(TRACE_A, 5, json!({ "$status_message": "mine", "$rest": [1, 2], "z": 1 })),
        stored_span(TRACE_A, 6, json!({})),
    ];
    for id in 0..300 {
        spans[5].attributes[format!("key.{}", id * 7 % 300)] = json!("y".repeat(400));
    }
    spans[1].status_message = "{\"$text\":[1,2]}".into();
    spans[0].status_code = 2;
    spans[0].status_message = format!("failed: {long}");
    spans[0].events = json!([{ "name": "said", "attributes": { "body": long } }]);
    spans[0].links = json!([{ "trace_id": long }]);
    store.insert_spans(spans.clone()).unwrap();

    let text = |spans: &[otel::SpanRecord]| -> Vec<String> {
        // Text, because a map compares equal in any order and a fingerprint does not.
        let parts = |s: &otel::SpanRecord| format!("{} {} {} {} {}", s.status_message, s.attributes, s.events, s.links, s.resource_attrs);
        spans.iter().map(parts).collect()
    };
    assert_eq!(text(&store.trace_spans(TRACE_A).unwrap()), text(&spans));
    let ids: Vec<String> = spans.iter().map(|span| span.span_id.clone()).collect();
    let read = store.read_spans(&ReadIds::Spans(ids), i64::MAX).unwrap();
    assert_eq!(text(&read.spans), text(&spans));
    assert_eq!(events_of(&store, &spans[0].span_id), [json!({ "body": long })]);

    let failures = store.list_failures("", 0, 10).unwrap();
    assert_eq!(failures[0].summary, spans[0].status_message);
    // No row keeps more than its budget, or a page of them would not fit in memory.
    let longest: i64 = store
        .try_clone_connection()
        .unwrap()
        .query_row(
            "SELECT max(strlen(attributes::VARCHAR) + strlen(labels::VARCHAR)) FROM spans",
            [],
            |row| row.get(0),
        )
        .unwrap();
    assert!(longest < 32 * 1024, "{longest}");

    // A span that arrives again takes its old texts with it.
    let texts = |store: &Store| -> i64 {
        let conn = store.try_clone_connection().unwrap();
        conn.query_row("SELECT count(DISTINCT id) FROM texts", [], |row| row.get(0)).unwrap()
    };
    let before = texts(&store);
    store.insert_spans(vec![spans[0].clone()]).unwrap();
    assert_eq!(texts(&store), before);
    assert_eq!(text(&store.trace_spans(TRACE_A).unwrap()), text(&spans));
    drop(store);
    let _ = std::fs::remove_file(&path);
}

#[test]
fn a_project_with_huge_spans_stays_within_a_small_memory_limit() {
    const SPANS: usize = 120;
    let (store, path) = small_store("huge", 64 << 20);
    // Distinct text, so that compression does not hide its size.
    let text = |id: usize| -> String {
        let mut seed = id as u64 + 1;
        let mut words = String::with_capacity(1 << 20);
        while words.len() < 1 << 20 {
            seed = seed.wrapping_mul(6_364_136_223_846_793_005).wrapping_add(1);
            words.push_str(&format!("{seed:x} "));
        }
        words
    };
    for batch in (0..SPANS).collect::<Vec<_>>().chunks(20) {
        let spans = batch
            .iter()
            .map(|id| stored_span(TRACE_A, *id as i64, json!({ "overmind.input": text(*id) })));
        store.insert_spans(spans.collect()).unwrap();
    }
    // The largest span of a real project.
    let largest = text(0).repeat(12);
    let span = stored_span(TRACE_B, 999, json!({ "overmind.input": largest }));
    store.insert_spans(vec![span]).unwrap();
    store.checkpoint().unwrap();
    let found = store.trace_spans(TRACE_B).unwrap();
    assert_eq!(found[0].attributes["overmind.input"], largest);
    let mut read = 0;
    store
        .for_each_span(SpanKey::Trace, &[TRACE_A.to_string()], 0, &mut |span| {
            let id = usize::from_str_radix(&span.span_id, 16).unwrap();
            if id % 50 == 0 {
                assert_eq!(span.attributes["overmind.input"], text(id));
            }
            read += 1;
            std::ops::ControlFlow::Continue(())
        })
        .unwrap();
    assert_eq!(read, SPANS);
    assert!(!store.is_invalidated());
    drop(store);
    let _ = std::fs::remove_file(&path);
}

#[test]
fn rows_of_an_older_layout_move_over_while_the_project_is_in_use() {
    let path = std::env::temp_dir().join(format!("otel-old-{}.duckdb", std::process::id()));
    let _ = std::fs::remove_file(&path);
    let long = "long ".repeat(20_000);
    {
        let conn = duckdb::Connection::open(&path).unwrap();
        conn.execute_batch(&format!(
            "CREATE TABLE spans (
                 span_id VARCHAR PRIMARY KEY, trace_id VARCHAR, parent_span_id VARCHAR,
                 name VARCHAR, kind INTEGER, start_time_ns BIGINT, end_time_ns BIGINT,
                 duration_ns BIGINT, status_code INTEGER, status_message VARCHAR,
                 service_name VARCHAR, resource_attrs JSON, scope_name VARCHAR,
                 scope_version VARCHAR, attributes JSON, events JSON, links JSON, usage JSON,
                 total_tokens BIGINT, cost DOUBLE, cache_read_tokens BIGINT, model VARCHAR,
                 received_at_ms BIGINT);
             CREATE INDEX spans_trace_idx ON spans (trace_id);
             CREATE TABLE span_events (
                 trace_id VARCHAR, span_id VARCHAR, span_name VARCHAR, service_name VARCHAR,
                 name VARCHAR, time_ns BIGINT, attributes JSON, received_at_ms BIGINT);
             INSERT INTO spans
             SELECT printf('%016x', i), '{TRACE_A}', NULL, 'step', 1, i, i + 1, 1, 1, '', 'agent',
                    '{{\"overmind.capability.id\":\"from-resource\"}}', '', '',
                    json_object('overmind.input', '{long}' || i, 'gen_ai.conversation.id', 'c'),
                    '[]', '[]', NULL, 1, 0.5, 0, 'm', 10
             FROM range(1200) t(i);
             INSERT INTO span_events VALUES
                 ('{TRACE_A}', '{:016x}', 'step', 'agent', 'score', 5, '{{\"score\":1}}', 10),
                 ('{TRACE_A}', '{:016x}', 'step', 'agent', 'old', 5, '{{}}', 10);",
            7, 1_190
        ))
        .unwrap();
    }
    let count = |store: &Store| {
        let request = pb::ListTracesRequest {
            capability_id: "from-resource".into(),
            conversation_id: "c".into(),
            all_spans: true,
            ..Default::default()
        };
        store.list_spans(&request, 0, 1).unwrap().total_count
    };

    let store = Store::open(&path).unwrap();
    assert!(!store.is_complete());
    assert_eq!(store.latest_change().unwrap(), None, "workers wait");
    assert!(store.delete_connector_spans("any").is_err(), "it would miss the old rows");
    // This span arrives again before its old row moves, and keeps the new copy.
    let again = stored_span(TRACE_A, 1_190, json!({ "overmind.input": "new" }));
    store.insert_spans(vec![again]).unwrap();
    assert!(store.move_old_rows(&mut Steps::default()).unwrap());
    let moved = count(&store);
    assert!(0 < moved && moved < 1_200, "{moved}");
    drop(store);

    // A block of these rows needs more than this to unpack.
    let store = Store::open_within(&path, Some(64 << 20)).unwrap();
    let mut steps = Steps::default();
    while store.move_old_rows(&mut steps).unwrap() {}
    assert!(store.is_complete());
    // A moved span arrives again, long after it was first sent.
    let again = stored_span(TRACE_A, 3, json!({ "overmind.input": format!("{long}3") }));
    store.insert_spans(vec![again]).unwrap();
    let spans = store.trace_spans(TRACE_A).unwrap();
    assert_eq!(spans.len(), 1_200);
    for span in spans {
        let id = usize::from_str_radix(&span.span_id, 16).unwrap();
        let input = if id == 1_190 { "new".into() } else { format!("{long}{id}") };
        assert_eq!(span.attributes["overmind.input"], input);
    }
    assert_eq!(events_of(&store, &format!("{:016x}", 7)), [json!({ "score": 1 })]);
    assert!(events_of(&store, &format!("{:016x}", 1_190)).is_empty(), "replaced with its span");
    let until = Change::end_of(store.latest_change().unwrap().unwrap());
    let waiting = store.changed(SpanKey::Trace, &Change::default(), &until, 0, 10);
    assert_eq!(waiting.unwrap().len(), 1, "old spans count as changed once");
    drop(store);
    assert!(Store::open(&path).unwrap().is_complete());
    let _ = std::fs::remove_file(&path);
}

#[test]
fn a_connector_reaches_its_spans_with_long_texts() {
    let (store, path) = small_store("connector", 64 << 20);
    let long = "long ".repeat(10_000);
    let attributes = json!({ "overmind.input": long, "connector.agent_key": "a", "end": 1 });
    let mut span = stored_span(TRACE_A, 1, attributes.clone());
    span.resource_attrs = json!({ "$text": [1, 2], "process": long, "connector.credential_id": "c" });
    span.events = json!([{ "name": "said", "attributes": { "body": long } }]);
    store.insert_spans(vec![span.clone()]).unwrap();

    let mut groups = store.connector_span_groups("c").unwrap();
    assert_eq!((groups.len(), groups[0].spans), (1, 1));
    let capability = |store: &Store| {
        let found = store.trace_spans(TRACE_A).unwrap().remove(0);
        assert_eq!(found.resource_attrs, span.resource_attrs);
        assert_eq!(found.attributes["overmind.input"], long);
        found.attributes.get("overmind.capability.id").cloned()
    };
    groups[0].capability_id = "mapped".into();
    assert_eq!(store.relabel_connector_spans("c", &groups).unwrap(), 1);
    assert_eq!(capability(&store), Some(json!("mapped")));
    groups[0].capability_id = String::new();
    assert_eq!(store.relabel_connector_spans("c", &groups).unwrap(), 1);
    assert_eq!(capability(&store), None);

    assert_eq!(store.delete_connector_spans("c").unwrap(), 1);
    assert!(events_of(&store, &span.span_id).is_empty());
    drop(store);
    let _ = std::fs::remove_file(&path);
}

#[test]
fn a_log_search_reads_the_body_as_it_was_sent() {
    let store = Store::in_memory().unwrap();
    // The word lies across the end of the first part, which starts with a quote.
    let long = format!("{}needle{}", "x".repeat(16 * 1024 - 4), "y".repeat(20_000));
    let log = |body: Value| otel::LogEntry {
        time_ns: 1,
        observed_time_ns: 1,
        trace_id: None,
        span_id: None,
        severity_number: 9,
        severity_text: "INFO".into(),
        body,
        service_name: "agent".into(),
        resource_attrs: json!({}),
        scope_name: String::new(),
        scope_version: String::new(),
        attributes: json!({}),
        received_at_ms: 1,
    };
    let bodies = [json!(long), json!({ "said": long }), json!("short needle"), json!("other")];
    store.insert_logs(bodies.iter().cloned().map(log).collect()).unwrap();
    let count = |text: &str| {
        let request = pb::ListLogsRequest {
            body_contains: text.into(),
            ..Default::default()
        };
        store.list_logs(&request, 0, 10).unwrap().total_count
    };
    assert_eq!((count("NEEDLE"), count("other"), count("$text")), (3, 1, 0));
}

fn read_ids(response: &Value) -> Vec<&str> {
    let spans = response["spans"].as_array().map(Vec::as_slice).unwrap_or_default();
    spans.iter().map(|span| span["spanId"].as_str().unwrap()).collect()
}

#[tokio::test]
async fn a_list_names_what_a_row_shows_and_leaves_out_the_prompts() {
    let store = Store::in_memory().unwrap();
    let mut long = stored_span(
        TRACE_A,
        1,
        json!({
            "overmind.input": "x".repeat(1 << 20),
            "gen_ai.operation.name": "execute_tool",
            "overmind.capability.id": "own",
            "overmind.capability.name": "Answers",
        }),
    );
    long.events = json!([{ "name": "said", "attributes": { "body": "y".repeat(1 << 20) } }]);
    long.status_message = "é".repeat(20_000);
    store.insert_spans(vec![long, stored_span(TRACE_B, 2, json!({}))]).unwrap();
    let app = router(store);

    for request in [json!({}), json!({ "allSpans": true }), json!({ "model": "none" })] {
        let request_text = request.to_string();
        let (status, list) = rpc(&app, "ListTraces", request).await;
        assert_eq!(status, StatusCode::OK, "{list}");
        assert!(list.to_string().len() < 5_000, "{request_text}");
    }
    let (_, list) = rpc(&app, "ListTraces", json!({ "ascending": true })).await;
    let row = &list["rows"][0]["span"];
    assert!(row.get("attributes").is_none() && row.get("events").is_none(), "{row}");
    assert_eq!(
        [&row["spanType"], &row["operation"], &row["capabilityId"], &row["capabilityName"]],
        ["tool_call", "execute_tool", "own", "Answers"]
    );
    assert_eq!(row["statusMessage"].as_str().unwrap().chars().count(), 1_000);
    let other = &list["rows"][1]["span"];
    assert_eq!([&other["spanType"], &other["capabilityId"]], ["llm_call", "from-resource"]);
}

#[tokio::test]
async fn a_selection_leaves_out_traces_and_counts_each_trace_once() {
    let app = seeded().await;
    let (_, all) = rpc(&app, "ListTraces", json!({ "allSpans": true, "pageSize": 1 })).await;
    assert_eq!((&all["totalCount"], &all["traceCount"]), (&json!("5"), &json!("2")));
    let (_, heads) = rpc(&app, "ListTraces", json!({ "excludeTraceIds": [TRACE_B] })).await;
    assert_eq!(span_ids(&heads), ["1111111111111111"]);
    assert_eq!((&heads["totalCount"], &heads["traceCount"]), (&json!("1"), &json!("1")));

    let spans = |unbound: Value| json!({ "allSpans": true, "unboundOnly": unbound });
    let (_, bound) = rpc(&app, "ListTraces", spans(json!(false))).await;
    assert_eq!(span_ids(&bound), ["2222222222222222"]);
    let (_, unbound) = rpc(&app, "ListTraces", spans(json!(true))).await;
    assert_eq!((&unbound["totalCount"], &unbound["traceCount"]), (&json!("4"), &json!("2")));
}

#[tokio::test]
async fn whole_spans_come_in_the_order_of_their_ids() {
    let app = seeded().await;
    let traces = json!({ "traceIds": [TRACE_B, "ff", TRACE_A] });
    let (status, read) = rpc(&app, "ReadSpans", traces).await;
    assert_eq!(status, StatusCode::OK, "{read}");
    assert_eq!(
        read_ids(&read),
        ["4444444444444444", "5555555555555555", "1111111111111111", "2222222222222222", "3333333333333333"]
    );
    assert_eq!(read["idsRead"], 3);
    assert_eq!(read["spans"][3]["attributes"]["gen_ai.request.model"], "model-a");
    assert_eq!(read["spans"][0]["spanType"], "tool_call");

    let some = json!({ "spanIds": ["3333333333333333", "0", "1111111111111111"] });
    let (_, read) = rpc(&app, "ReadSpans", some).await;
    assert_eq!(read_ids(&read), ["3333333333333333", "1111111111111111"]);
    assert_eq!(read["idsRead"], 3);

    let many = vec!["1"; 501];
    for refused in [json!({}), json!({ "traceIds": ["a"], "spanIds": ["b"] }), json!({ "spanIds": many })] {
        let (status, error) = rpc(&app, "ReadSpans", refused).await;
        assert_eq!((status, &error["code"]), (StatusCode::BAD_REQUEST, &json!("invalid_argument")));
    }
}

#[tokio::test]
async fn one_answer_stays_within_its_size_and_says_how_far_it_got() {
    let store = Store::in_memory().unwrap();
    let mib = |count: usize| json!({ "overmind.input": "x".repeat(count << 20) });
    let spans = vec![
        stored_span("a", 1, mib(5)),
        stored_span("a", 2, mib(5)),
        stored_span("b", 3, mib(5)),
        stored_span("c", 4, mib(5)),
        stored_span("d", 5, mib(20)),
    ];
    for span in spans {
        store.insert_spans(vec![span]).unwrap();
    }
    let app = router(store);
    let mut wanted = vec!["a", "b", "c", "d", "gone"];
    let mut answers = Vec::new();
    while !wanted.is_empty() {
        let (status, read) = rpc(&app, "ReadSpans", json!({ "traceIds": wanted })).await;
        assert_eq!(status, StatusCode::OK);
        let covered = read["idsRead"].as_u64().unwrap() as usize;
        answers.push((covered, read_ids(&read).len()));
        wanted.drain(..covered);
    }
    assert_eq!(answers, [(2, 3), (1, 1), (1, 1), (1, 0)]);
}

#[tokio::test]
async fn whole_traces_bring_their_final_scores() {
    let store = Store::in_memory().unwrap();
    let conn = store.try_clone_connection().unwrap();
    conn.execute_batch(&format!(
        "CREATE TABLE span_evals (span_id VARCHAR, has_score BOOLEAN);
         CREATE TABLE trajectory_evals (
             trace_id VARCHAR, has_trajectory BOOLEAN, span_count INTEGER, updated_at_ms BIGINT);
         CREATE TABLE eval_scores (
             source_type VARCHAR, source_id VARCHAR, trace_id VARCHAR, score DOUBLE, metrics JSON,
             created_at_ms BIGINT);
         INSERT INTO span_evals VALUES ('1', TRUE), ('2', FALSE);
         INSERT INTO trajectory_evals VALUES ('{TRACE_B}', TRUE, 4, 9);
         INSERT INTO eval_scores VALUES
             ('span', '1', '{TRACE_A}', 0.5, '{{}}', 7),
             ('span', '2', '{TRACE_A}', 0.1, '{{}}', 8),
             ('trajectory', '{TRACE_B}', '{TRACE_B}', 1.0, '{{}}', 9),
             ('trajectory', 'other', 'other', 1.0, '{{}}', 9);"
    ))
    .unwrap();
    let app = router(store);
    let ids = json!({ "traceIds": [TRACE_A, TRACE_B] });
    let scored = |answer: &Value| -> Vec<(String, f64)> {
        let scores = answer["scores"].as_array().unwrap().iter();
        scores.map(|s| (s["sourceId"].as_str().unwrap().into(), s["score"].as_f64().unwrap())).collect()
    };
    let expected = [("1".to_string(), 0.5), (TRACE_B.to_string(), 1.0)];
    for method in ["ReadSpans", "ListTraceScores"] {
        let (status, answer) = rpc(&app, method, ids.clone()).await;
        assert_eq!(status, StatusCode::OK, "{answer}");
        assert_eq!(scored(&answer), expected, "{method}");
    }
    let (_, one) = rpc(&app, "ListTraceScores", json!({ "traceId": TRACE_A })).await;
    assert_eq!(scored(&one), expected[..1]);
}

#[tokio::test]
async fn a_connector_span_changes_only_for_a_newer_or_repaired_copy() {
    let app = router(Store::in_memory().unwrap());
    let send = async |credential: &str, name: &str, attributes: Value| {
        let mut sent = span(TRACE_A, "1111111111111111", "", name, 1_000, json!({}));
        sent["attributes"] = attributes;
        let export = json!({ "resourceSpans": [{
            "resource": { "attributes": [
                { "key": credential, "value": { "stringValue": "c" } }
            ] },
            "scopeSpans": [{ "spans": [sent] }],
        }] });
        let response = app
            .clone()
            .oneshot(
                Request::post("/v1/traces")
                    .header("content-type", "application/json")
                    .body(Body::from(export.to_string()))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::OK);
        let created = response.headers()["x-overmind-spans-created"].to_str().unwrap().to_string();
        let (_, stored) = rpc(&app, "GetTrace", json!({ "traceId": TRACE_A })).await;
        (created, stored["spans"][0]["name"].as_str().unwrap().to_string())
    };
    let version = |value: Value| json!([{ "key": "connector.version", "value": value }]);
    let incomplete =
        json!([{ "key": "connector.incomplete_ancestry", "value": { "boolValue": true } }]);
    let import = "connector.credential_id";
    for (credential, name, attributes, created, stored) in [
        (import, "partial", incomplete.clone(), "1", "partial"),
        (import, "partial again", incomplete, "0", "partial"),
        (import, "repaired", json!([]), "0", "repaired"),
        (import, "same", json!([]), "0", "repaired"),
        (import, "v2", version(json!({ "intValue": "2" })), "0", "v2"),
        (import, "v10", version(json!({ "stringValue": "10" })), "0", "v10"),
        (import, "v9", version(json!({ "intValue": "9" })), "0", "v10"),
        (import, "no version", json!([]), "0", "v10"),
        ("sent.by", "sdk retry", json!([]), "0", "sdk retry"),
    ] {
        let found = send(credential, name, attributes).await;
        assert_eq!(found, (created.to_string(), stored.to_string()), "{name}");
    }
}

#[tokio::test]
async fn a_connector_counts_its_spans_and_source_traces() {
    let store = Store::in_memory().unwrap();
    let imported = |id: i64, source: Value, credential: &str| {
        let mut span = stored_span(TRACE_A, id, source);
        span.resource_attrs = json!({ "connector.credential_id": credential });
        span
    };
    store
        .insert_spans(vec![
            imported(1, json!({ "langfuse.trace_id": "s1" }), "c"),
            imported(2, json!({ "langfuse.trace_id": "s1" }), "c"),
            imported(3, json!({ "langfuse.trace_id": "s2" }), "c"),
            imported(4, json!({}), "c"),
            imported(5, json!({ "langfuse.trace_id": "s3" }), "other"),
        ])
        .unwrap();
    let app = router(store);
    let count = async |extra: Value| {
        let mut request = json!({ "credentialId": "c", "traceAttribute": "langfuse.trace_id" });
        request.as_object_mut().unwrap().extend(extra.as_object().unwrap().clone());
        let (status, answer) = rpc(&app, "CountConnectorSpans", request).await;
        assert_eq!(status, StatusCode::OK, "{answer}");
        let number = |key: &str| answer[key].as_str().unwrap_or("0").parse::<i64>().unwrap();
        (number("spans"), number("traces"))
    };
    assert_eq!(count(json!({})).await, (4, 2));
    let request = json!({
        "credentialId": "c", "traceAttribute": "langfuse.trace_id", "withTraceIds": true
    });
    let (_, answer) = rpc(&app, "CountConnectorSpans", request).await;
    let mut ids: Vec<&str> =
        answer["traceIds"].as_array().unwrap().iter().filter_map(Value::as_str).collect();
    ids.sort_unstable();
    assert_eq!(ids, ["s1", "s2"]);
    assert_eq!(count(json!({ "startTimeNsGte": "2000", "startTimeNsLt": "3000" })).await, (1, 1));
    assert_eq!(count(json!({ "credentialId": "none" })).await, (0, 0));
    let quoted = json!({ "credentialId": "c", "traceAttribute": "a\") FROM spans --" });
    let (status, _) = rpc(&app, "CountConnectorSpans", quoted).await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
}
