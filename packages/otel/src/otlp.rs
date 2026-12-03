use opentelemetry_proto::tonic::{
    collector::{
        logs::v1::ExportLogsServiceRequest, metrics::v1::ExportMetricsServiceRequest,
        trace::v1::ExportTraceServiceRequest,
    },
    common::v1::{AnyValue, InstrumentationScope, KeyValue, any_value},
    metrics::v1::{
        AggregationTemporality, Exemplar, Metric, exponential_histogram_data_point::Buckets,
        metric::Data, number_data_point,
    },
    resource::v1::Resource,
};
use serde_json::{Map, Value, json};

use crate::semconv;
use crate::store::{LogEntry, MetricPoint, SpanRecord};
use crate::usage::SpanUsage;

pub fn span_records(request: ExportTraceServiceRequest, received_at_ms: i64) -> Vec<SpanRecord> {
    let mut out = Vec::new();
    for resource_spans in request.resource_spans {
        let resource = ResourceInfo::new(resource_spans.resource.as_ref());
        for scope_spans in resource_spans.scope_spans {
            let (scope_name, scope_version) = scope_info(scope_spans.scope.as_ref());
            for span in scope_spans.spans {
                let attributes = semconv::normalize_attributes(&attributes_map(&span.attributes));
                let start = nanos(span.start_time_unix_nano);
                let end = nanos(span.end_time_unix_nano);
                let status = span.status.unwrap_or_default();
                let usage = SpanUsage::from_normalized(&attributes);
                out.push(SpanRecord {
                    span_id: hex::encode(&span.span_id),
                    trace_id: hex::encode(&span.trace_id),
                    parent_span_id: non_zero_hex(&span.parent_span_id),
                    name: span.name,
                    kind: span.kind,
                    start_time_ns: start,
                    end_time_ns: end,
                    duration_ns: (end - start).max(0),
                    status_code: status.code,
                    status_message: status.message,
                    service_name: resource.service_name.clone(),
                    resource_attrs: resource.attributes.clone(),
                    scope_name: scope_name.clone(),
                    scope_version: scope_version.clone(),
                    usage,
                    attributes: Value::Object(attributes),
                    events: span
                        .events
                        .into_iter()
                        .map(|event| {
                            let event_attrs =
                                semconv::normalize_attributes(&attributes_map(&event.attributes));
                            json!({
                                "name": event.name,
                                "time_unix_nano": nanos(event.time_unix_nano),
                                "attributes": event_attrs,
                            })
                        })
                        .collect(),
                    links: span
                        .links
                        .into_iter()
                        .map(|link| {
                            json!({
                                "trace_id": hex::encode(&link.trace_id),
                                "span_id": hex::encode(&link.span_id),
                                "trace_state": link.trace_state,
                                "attributes": attributes_map(&link.attributes),
                            })
                        })
                        .collect(),
                    received_at_ms,
                });
            }
        }
    }
    out
}

pub fn metric_points(
    request: ExportMetricsServiceRequest,
    received_at_ms: i64,
) -> Vec<MetricPoint> {
    let mut out = Vec::new();
    for resource_metrics in request.resource_metrics {
        let resource = ResourceInfo::new(resource_metrics.resource.as_ref());
        for scope_metrics in resource_metrics.scope_metrics {
            let (scope_name, scope_version) = scope_info(scope_metrics.scope.as_ref());
            for metric in scope_metrics.metrics {
                let base = MetricPoint {
                    metric_name: metric.name.clone(),
                    description: metric.description.clone(),
                    unit: metric.unit.clone(),
                    metric_type: String::new(),
                    temporality: None,
                    is_monotonic: None,
                    service_name: resource.service_name.clone(),
                    resource_attrs: resource.attributes.clone(),
                    scope_name: scope_name.clone(),
                    scope_version: scope_version.clone(),
                    attributes: Value::Null,
                    start_time_ns: None,
                    time_ns: 0,
                    int_value: None,
                    double_value: None,
                    count: None,
                    sum: None,
                    min: None,
                    max: None,
                    buckets: None,
                    received_at_ms,
                    trace_id: None,
                    span_id: None,
                };
                push_metric(&mut out, metric, base);
            }
        }
    }
    out
}

pub fn log_records(request: ExportLogsServiceRequest, received_at_ms: i64) -> Vec<LogEntry> {
    let mut out = Vec::new();
    for resource_logs in request.resource_logs {
        let resource = ResourceInfo::new(resource_logs.resource.as_ref());
        for scope_logs in resource_logs.scope_logs {
            let (scope_name, scope_version) = scope_info(scope_logs.scope.as_ref());
            for log in scope_logs.log_records {
                let observed = nanos(log.observed_time_unix_nano);
                let time = if log.time_unix_nano > 0 {
                    nanos(log.time_unix_nano)
                } else {
                    observed
                };
                let attributes = semconv::normalize_attributes(&attributes_map(&log.attributes));
                let severity_text = if log.severity_text.is_empty() {
                    default_severity_text(log.severity_number).to_string()
                } else {
                    log.severity_text
                };
                out.push(LogEntry {
                    time_ns: time,
                    observed_time_ns: observed,
                    trace_id: non_zero_hex(&log.trace_id),
                    span_id: non_zero_hex(&log.span_id),
                    severity_number: log.severity_number,
                    severity_text,
                    body: any_value(log.body.as_ref()),
                    service_name: resource.service_name.clone(),
                    resource_attrs: resource.attributes.clone(),
                    scope_name: scope_name.clone(),
                    scope_version: scope_version.clone(),
                    attributes: Value::Object(attributes),
                    received_at_ms,
                });
            }
        }
    }
    out
}

fn push_metric(out: &mut Vec<MetricPoint>, metric: Metric, base: MetricPoint) {
    let Some(data) = metric.data else { return };
    let point = |attrs: &[KeyValue],
                 exemplars: &[Exemplar],
                 start: u64,
                 time: u64,
                 metric_type: &str,
                 temporality: Option<&str>| {
        let normalized = semconv::normalize_attributes(&attributes_map(attrs));
        let (trace_id, span_id) = metric_trace_context(exemplars, &normalized);
        MetricPoint {
            metric_type: metric_type.to_string(),
            temporality: temporality.map(ToString::to_string),
            attributes: Value::Object(normalized),
            start_time_ns: (start > 0).then(|| nanos(start)),
            time_ns: nanos(time),
            trace_id,
            span_id,
            ..base.clone()
        }
    };
    match data {
        Data::Gauge(gauge) => {
            for dp in gauge.data_points {
                let (int_value, double_value) = number_value(dp.value);
                out.push(MetricPoint {
                    int_value,
                    double_value,
                    ..point(
                        &dp.attributes,
                        &dp.exemplars,
                        dp.start_time_unix_nano,
                        dp.time_unix_nano,
                        "gauge",
                        None,
                    )
                });
            }
        }
        Data::Sum(sum) => {
            let temporality = temporality(sum.aggregation_temporality);
            for dp in sum.data_points {
                let (int_value, double_value) = number_value(dp.value);
                out.push(MetricPoint {
                    int_value,
                    double_value,
                    is_monotonic: Some(sum.is_monotonic),
                    ..point(
                        &dp.attributes,
                        &dp.exemplars,
                        dp.start_time_unix_nano,
                        dp.time_unix_nano,
                        "sum",
                        temporality,
                    )
                });
            }
        }
        Data::Histogram(hist) => {
            let temporality = temporality(hist.aggregation_temporality);
            for dp in hist.data_points {
                out.push(MetricPoint {
                    count: Some(dp.count as i64),
                    sum: dp.sum,
                    min: dp.min,
                    max: dp.max,
                    buckets: Some(json!({
                        "explicit_bounds": dp.explicit_bounds,
                        "bucket_counts": dp.bucket_counts,
                    })),
                    ..point(
                        &dp.attributes,
                        &dp.exemplars,
                        dp.start_time_unix_nano,
                        dp.time_unix_nano,
                        "histogram",
                        temporality,
                    )
                });
            }
        }
        Data::ExponentialHistogram(hist) => {
            let temporality = temporality(hist.aggregation_temporality);
            for dp in hist.data_points {
                out.push(MetricPoint {
                    count: Some(dp.count as i64),
                    sum: dp.sum,
                    min: dp.min,
                    max: dp.max,
                    buckets: Some(json!({
                        "scale": dp.scale,
                        "zero_count": dp.zero_count,
                        "zero_threshold": dp.zero_threshold,
                        "positive": exp_buckets(dp.positive),
                        "negative": exp_buckets(dp.negative),
                    })),
                    ..point(
                        &dp.attributes,
                        &dp.exemplars,
                        dp.start_time_unix_nano,
                        dp.time_unix_nano,
                        "exponential_histogram",
                        temporality,
                    )
                });
            }
        }
        Data::Summary(summary) => {
            for dp in summary.data_points {
                out.push(MetricPoint {
                    count: Some(dp.count as i64),
                    sum: Some(dp.sum),
                    buckets: Some(json!({
                        "quantile_values": dp
                            .quantile_values
                            .iter()
                            .map(|q| json!({"quantile": q.quantile, "value": q.value}))
                            .collect::<Vec<_>>(),
                    })),
                    ..point(
                        &dp.attributes,
                        &[],
                        dp.start_time_unix_nano,
                        dp.time_unix_nano,
                        "summary",
                        None,
                    )
                });
            }
        }
    }
}

fn metric_trace_context(
    exemplars: &[Exemplar],
    attrs: &Map<String, Value>,
) -> (Option<String>, Option<String>) {
    let mut trace_id = None;
    let mut span_id = None;
    for exemplar in exemplars {
        let t = non_zero_hex(&exemplar.trace_id);
        let s = non_zero_hex(&exemplar.span_id);
        if t.is_some() || s.is_some() {
            trace_id = t;
            span_id = s;
            break;
        }
    }
    if trace_id.is_none() {
        trace_id = attr_id(attrs, &["trace_id", "trace.id"]);
    }
    if span_id.is_none() {
        span_id = attr_id(attrs, &["span_id", "span.id"]);
    }
    (trace_id, span_id)
}

fn attr_id(attrs: &Map<String, Value>, keys: &[&str]) -> Option<String> {
    for key in keys {
        if let Some(value) = attrs.get(*key).and_then(Value::as_str) {
            let trimmed = value.trim();
            if !trimmed.is_empty() && !trimmed.bytes().all(|b| b == b'0') {
                return Some(trimmed.to_string());
            }
        }
    }
    None
}

fn number_value(value: Option<number_data_point::Value>) -> (Option<i64>, Option<f64>) {
    match value {
        Some(number_data_point::Value::AsInt(v)) => (Some(v), None),
        Some(number_data_point::Value::AsDouble(v)) => (None, Some(v)),
        None => (None, None),
    }
}

fn exp_buckets(buckets: Option<Buckets>) -> Value {
    buckets.map_or(
        Value::Null,
        |b| json!({"offset": b.offset, "bucket_counts": b.bucket_counts}),
    )
}

fn temporality(raw: i32) -> Option<&'static str> {
    match AggregationTemporality::try_from(raw).ok()? {
        AggregationTemporality::Delta => Some("delta"),
        AggregationTemporality::Cumulative => Some("cumulative"),
        AggregationTemporality::Unspecified => None,
    }
}

fn default_severity_text(number: i32) -> &'static str {
    match number {
        1..=4 => "TRACE",
        5..=8 => "DEBUG",
        9..=12 => "INFO",
        13..=16 => "WARN",
        17..=20 => "ERROR",
        21..=24 => "FATAL",
        _ => "UNSET",
    }
}

struct ResourceInfo {
    service_name: String,
    attributes: Value,
}

impl ResourceInfo {
    fn new(resource: Option<&Resource>) -> Self {
        let attributes = resource
            .map(|r| semconv::normalize_attributes(&attributes_map(&r.attributes)))
            .unwrap_or_default();
        Self {
            service_name: attributes
                .get(semconv::SERVICE_NAME)
                .and_then(Value::as_str)
                .unwrap_or_default()
                .to_string(),
            attributes: Value::Object(attributes),
        }
    }
}

fn scope_info(scope: Option<&InstrumentationScope>) -> (String, String) {
    scope.map_or_else(Default::default, |s| (s.name.clone(), s.version.clone()))
}

// OTel marks an absent id with empty or all-zero bytes.
fn non_zero_hex(bytes: &[u8]) -> Option<String> {
    (!bytes.iter().all(|b| *b == 0)).then(|| hex::encode(bytes))
}

// u64 nanoseconds fit i64 until the year 2262.
fn nanos(value: u64) -> i64 {
    i64::try_from(value).unwrap_or(i64::MAX)
}

fn attributes_map(attributes: &[KeyValue]) -> Map<String, Value> {
    attributes
        .iter()
        .map(|kv| (kv.key.clone(), any_value(kv.value.as_ref())))
        .collect()
}

fn any_value(value: Option<&AnyValue>) -> Value {
    let Some(value) = value.and_then(|v| v.value.as_ref()) else {
        return Value::Null;
    };
    match value {
        any_value::Value::StringValue(s) => Value::String(s.clone()),
        any_value::Value::BoolValue(b) => Value::Bool(*b),
        any_value::Value::IntValue(i) => Value::from(*i),
        any_value::Value::DoubleValue(d) => Value::from(*d),
        any_value::Value::ArrayValue(array) => {
            array.values.iter().map(|v| any_value(Some(v))).collect()
        }
        any_value::Value::KvlistValue(list) => Value::Object(attributes_map(&list.values)),
        any_value::Value::BytesValue(bytes) => Value::String(hex::encode(bytes)),
        #[allow(unreachable_patterns)]
        _ => Value::Null,
    }
}
