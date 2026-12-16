use std::{collections::HashSet, sync::Arc};

use buffa::Message;
use buffa_types::google::protobuf::{ListValue, Struct, Timestamp, Value, value::Kind};
use connectrpc::{
    ConnectError, ErrorCode, RequestContext, Response, ServiceRequest, ServiceResult,
};
use opentelemetry_proto::tonic::collector::trace::v1::ExportTraceServiceRequest;
use sha2::{Digest, Sha256};
use tokio::sync::Semaphore;

use crate::cache::{ReadCache, max_concurrent_reads_from_env, read_cache_ttl_from_env};
use crate::pb::{
    DeleteConnectorSpansRequest, DeleteConnectorSpansResponse, DemoScore, DemoSignalEvent,
    FailureRow, GetCapabilityHealthRequest, GetCapabilityHealthResponse,
    GetProjectTraceStatsRequest, GetProjectTraceStatsResponse, GetSessionRequest,
    GetSessionResponse, GetTelemetryMetricsRequest, GetTelemetryMetricsResponse, GetTraceRequest,
    GetTraceResponse, HealthMetric, HistogramBucketSummary, ImportDemoStateRequest,
    ImportDemoStateResponse, ListEventsRequest, ListEventsResponse, ListFailuresRequest,
    ListFailuresResponse, ListLogsRequest, ListLogsResponse, ListMetricsRequest,
    ListMetricsResponse, ListModelsRequest, ListModelsResponse, ListServicesRequest,
    ListServicesResponse, ListTraceScoresRequest, ListTraceScoresResponse, ListTracesRequest,
    ListTracesResponse, LogRecord, MetricCatalogEntry, MetricExemplar, MetricPoint, MetricSeries,
    MetricSeriesPoint, MetricSummaryStats, ModelMetricSummary, PublishTraceImportRequest,
    PublishTraceImportResponse, QueryMetricsRequest, QueryMetricsResponse,
    RelabelCapabilitySpansRequest, RelabelCapabilitySpansResponse, ServiceMetricSummary, Span,
    SpanEvent, SpanRow, TelemetryBucket, TraceScore, TraceService, Usage,
};
use crate::store::{
    DemoSignalRow, LogEntry, MetricCatalogEntryData, MetricPoint as StoreMetricPoint,
    SpanEventRecord, SpanRecord, Store, TraceScoreRow, UsageTotals,
};

const DEFAULT_PAGE_SIZE: i64 = 50;
const MAX_PAGE_SIZE: i64 = 500;

pub struct TraceServer {
    pub store: Store,
    read_semaphore: Arc<Semaphore>,
    list_traces_cache: ReadCache<ListTracesResponse>,
    telemetry_metrics_cache: ReadCache<GetTelemetryMetricsResponse>,
    query_metrics_cache: ReadCache<QueryMetricsResponse>,
}

impl TraceServer {
    pub fn new(store: Store) -> Self {
        let ttl = read_cache_ttl_from_env();
        let max_reads = max_concurrent_reads_from_env();
        tracing::info!(
            cache_ttl_ms = ttl.as_millis() as u64,
            max_concurrent_reads = max_reads,
            "configured otel trace rpc read cache and concurrency guard"
        );
        Self {
            store,
            read_semaphore: Arc::new(Semaphore::new(max_reads)),
            list_traces_cache: ReadCache::new(ttl),
            telemetry_metrics_cache: ReadCache::new(ttl),
            query_metrics_cache: ReadCache::new(ttl),
        }
    }
}

#[allow(refining_impl_trait)]
impl TraceService for TraceServer {
    async fn publish_trace_import(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, PublishTraceImportRequest>,
    ) -> ServiceResult<PublishTraceImportResponse> {
        let req = request.to_owned_message();
        let invalid = |message| ConnectError::new(ErrorCode::InvalidArgument, message);
        if req.request_key.len() > 200
            || req.fingerprint.len() != 64
            || !req
                .fingerprint
                .bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
            || req.otlp_json.len() > 16 * 1024 * 1024
        {
            return Err(invalid("Invalid import key, fingerprint or payload size"));
        }
        let spans = if req.cancel {
            if req.request_key.is_empty() || !req.otlp_json.is_empty() {
                return Err(invalid("Cancellation requires a key and no payload"));
            }
            Vec::new()
        } else {
            if hex::encode(Sha256::digest(&req.otlp_json)) != req.fingerprint {
                return Err(invalid("Import payload differs from its fingerprint"));
            }
            let export: ExportTraceServiceRequest = serde_json::from_slice(&req.otlp_json)
                .map_err(|_| invalid("Import payload must be OTLP JSON"))?;
            let now = std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_millis() as i64)
                .unwrap_or_default();
            let spans = crate::otlp::span_records(export, now);
            let valid_id = |id: &str, length: usize| {
                id.len() == length
                    && id.bytes().all(|b| b.is_ascii_hexdigit())
                    && id.bytes().any(|b| b != b'0')
            };
            let mut seen = std::collections::HashMap::new();
            for span in &spans {
                if !valid_id(&span.trace_id, 32)
                    || !valid_id(&span.span_id, 16)
                    || span
                        .parent_span_id
                        .as_deref()
                        .is_some_and(|id| !valid_id(id, 16))
                {
                    return Err(invalid("Import contains an invalid span identity"));
                }
                if let Some(v) = span.attributes.get("connector.version")
                    && v.as_i64()
                        .or_else(|| v.as_str().and_then(|s| s.parse::<i64>().ok()))
                        .is_none()
                {
                    return Err(invalid("Connector version must be an integer"));
                }
                if let Some(prior) = seen.insert(&span.span_id, span)
                    && prior != span
                {
                    return Err(invalid("Import contains conflicting duplicate span IDs"));
                }
            }
            spans
        };
        let store = self.store.clone();
        let key = req.request_key.clone();
        let result = blocking(&ctx, move || {
            store.publish_trace_import(&key, &req.fingerprint, spans, req.cancel)
        })
        .await?;
        Response::ok(PublishTraceImportResponse {
            request_key: req.request_key,
            fingerprint: result.fingerprint,
            state: result.state,
            created_spans: result.created_spans,
            observed_spans: result.observed_spans,
            trace_ids: result.trace_ids,
            ..Default::default()
        })
    }

    async fn list_traces(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, ListTracesRequest>,
    ) -> ServiceResult<ListTracesResponse> {
        let req = request.to_owned_message();
        let (offset, limit) = pagination(req.page_size, &req.page_token)?;
        let key = req.encode_to_vec();
        let store = self.store.clone();
        let response = self
            .list_traces_cache
            .get_or_load(&self.read_semaphore, key, move || async move {
                let page = blocking(&ctx, move || store.list_spans(&req, offset, limit)).await?;
                Ok::<_, ConnectError>(ListTracesResponse {
                    next_page_token: next_token(offset, page.rows.len(), page.total_count),
                    total_count: page.total_count,
                    rows: page
                        .rows
                        .into_iter()
                        .map(|(span, usage)| SpanRow {
                            span: Some(span_to_pb(span)).into(),
                            usage: Some(usage_to_pb(usage)).into(),
                            ..Default::default()
                        })
                        .collect(),
                    ..Default::default()
                })
            })
            .await?;
        Response::ok(response)
    }

    async fn get_trace(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, GetTraceRequest>,
    ) -> ServiceResult<GetTraceResponse> {
        let req = request.to_owned_message();
        if req.trace_id.is_empty() {
            return Err(ConnectError::new(
                ErrorCode::InvalidArgument,
                "trace_id is required",
            ));
        }
        let trace_id = req.trace_id.clone();
        let store = self.store.clone();
        let spans = blocking(&ctx, move || store.trace_spans(&trace_id)).await?;
        if spans.is_empty() {
            return Err(ConnectError::new(
                ErrorCode::NotFound,
                format!("trace {} not found", req.trace_id),
            ));
        }
        // A span whose parent is not in the set counts as a root, so broken
        // parent links across services still render a tree.
        let local: HashSet<&str> = spans.iter().map(|s| s.span_id.as_str()).collect();
        let root = spans
            .iter()
            .find(|s| {
                s.parent_span_id
                    .as_deref()
                    .is_none_or(|parent| !local.contains(parent))
            })
            .cloned();
        let usage = UsageTotals::sum(&spans);
        Response::ok(GetTraceResponse {
            trace_id: req.trace_id,
            root: root.map(span_to_pb).into(),
            span_count: spans.len() as i32,
            usage: Some(usage_to_pb(usage)).into(),
            spans: spans.into_iter().map(span_to_pb).collect(),
            ..Default::default()
        })
    }

    async fn list_services(
        &self,
        ctx: RequestContext,
        _request: ServiceRequest<'_, ListServicesRequest>,
    ) -> ServiceResult<ListServicesResponse> {
        let _permit = self
            .read_semaphore
            .acquire()
            .await
            .expect("read concurrency semaphore is never closed");
        let store = self.store.clone();
        let service_names = blocking(&ctx, move || store.service_names()).await?;
        Response::ok(ListServicesResponse {
            service_names,
            ..Default::default()
        })
    }

    async fn list_models(
        &self,
        ctx: RequestContext,
        _request: ServiceRequest<'_, ListModelsRequest>,
    ) -> ServiceResult<ListModelsResponse> {
        let _permit = self
            .read_semaphore
            .acquire()
            .await
            .expect("read concurrency semaphore is never closed");
        let store = self.store.clone();
        let models = blocking(&ctx, move || store.model_names()).await?;
        Response::ok(ListModelsResponse {
            models,
            ..Default::default()
        })
    }

    async fn list_metrics(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, ListMetricsRequest>,
    ) -> ServiceResult<ListMetricsResponse> {
        let req = request.to_owned_message();
        let (offset, limit) = pagination(req.page_size, &req.page_token)?;
        let _permit = self
            .read_semaphore
            .acquire()
            .await
            .expect("read concurrency semaphore is never closed");
        let store = self.store.clone();
        let page = blocking(&ctx, move || store.list_metrics(&req, offset, limit)).await?;
        Response::ok(ListMetricsResponse {
            next_page_token: next_token(offset, page.points.len(), page.total_count),
            total_count: page.total_count,
            points: page.points.into_iter().map(metric_to_pb).collect(),
            ..Default::default()
        })
    }

    async fn list_events(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, ListEventsRequest>,
    ) -> ServiceResult<ListEventsResponse> {
        let req = request.to_owned_message();
        let (offset, limit) = pagination(req.page_size, &req.page_token)?;
        let _permit = self
            .read_semaphore
            .acquire()
            .await
            .expect("read concurrency semaphore is never closed");
        let store = self.store.clone();
        let page = blocking(&ctx, move || store.list_events(&req, offset, limit)).await?;
        Response::ok(ListEventsResponse {
            next_page_token: next_token(offset, page.events.len(), page.total_count),
            total_count: page.total_count,
            events: page.events.into_iter().map(event_to_pb).collect(),
            ..Default::default()
        })
    }

    async fn list_logs(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, ListLogsRequest>,
    ) -> ServiceResult<ListLogsResponse> {
        let req = request.to_owned_message();
        let (offset, limit) = pagination(req.page_size, &req.page_token)?;
        let _permit = self
            .read_semaphore
            .acquire()
            .await
            .expect("read concurrency semaphore is never closed");
        let store = self.store.clone();
        let page = blocking(&ctx, move || store.list_logs(&req, offset, limit)).await?;
        Response::ok(ListLogsResponse {
            next_page_token: next_token(offset, page.logs.len(), page.total_count),
            total_count: page.total_count,
            logs: page.logs.into_iter().map(log_to_pb).collect(),
            ..Default::default()
        })
    }

    async fn get_telemetry_metrics(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, GetTelemetryMetricsRequest>,
    ) -> ServiceResult<GetTelemetryMetricsResponse> {
        let req = request.to_owned_message();
        let key = req.encode_to_vec();
        let store = self.store.clone();
        let response = self
            .telemetry_metrics_cache
            .get_or_load(&self.read_semaphore, key, move || async move {
                let data = blocking(&ctx, move || store.telemetry_metrics(&req)).await?;
                Ok::<_, ConnectError>(GetTelemetryMetricsResponse {
                    total_traces: data.total_traces,
                    total_spans: data.total_spans,
                    error_spans: data.error_spans,
                    error_rate: data.error_rate,
                    p50_duration_ms: data.p50_duration_ms,
                    p95_duration_ms: data.p95_duration_ms,
                    p99_duration_ms: data.p99_duration_ms,
                    avg_duration_ms: data.avg_duration_ms,
                    total_input_tokens: data.total_input_tokens,
                    total_output_tokens: data.total_output_tokens,
                    total_tokens: data.total_tokens,
                    total_cost_usd: data.total_cost_usd,
                    bucket_seconds: data.bucket_seconds,
                    buckets: data
                        .buckets
                        .into_iter()
                        .map(|b| TelemetryBucket {
                            bucket_start_ns: b.bucket_start_ns,
                            span_count: b.span_count,
                            trace_count: b.trace_count,
                            error_count: b.error_count,
                            p50_duration_ms: b.p50_duration_ms,
                            p95_duration_ms: b.p95_duration_ms,
                            p99_duration_ms: b.p99_duration_ms,
                            input_tokens: b.input_tokens,
                            output_tokens: b.output_tokens,
                            cost_usd: b.cost_usd,
                            ..Default::default()
                        })
                        .collect(),
                    by_service: data
                        .by_service
                        .into_iter()
                        .map(|s| ServiceMetricSummary {
                            service_name: s.service_name,
                            trace_count: s.trace_count,
                            span_count: s.span_count,
                            error_count: s.error_count,
                            error_rate: s.error_rate,
                            p50_duration_ms: s.p50_duration_ms,
                            p95_duration_ms: s.p95_duration_ms,
                            total_tokens: s.total_tokens,
                            cost_usd: s.cost_usd,
                            ..Default::default()
                        })
                        .collect(),
                    by_model: data
                        .by_model
                        .into_iter()
                        .map(|m| ModelMetricSummary {
                            model: m.model,
                            call_count: m.call_count,
                            error_count: m.error_count,
                            p50_duration_ms: m.p50_duration_ms,
                            p95_duration_ms: m.p95_duration_ms,
                            input_tokens: m.input_tokens,
                            output_tokens: m.output_tokens,
                            cost_usd: m.cost_usd,
                            ..Default::default()
                        })
                        .collect(),
                    ..Default::default()
                })
            })
            .await?;
        Response::ok(response)
    }

    async fn query_metrics(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, QueryMetricsRequest>,
    ) -> ServiceResult<QueryMetricsResponse> {
        let req = request.to_owned_message();
        let key = req.encode_to_vec();
        let store = self.store.clone();
        let response = self
            .query_metrics_cache
            .get_or_load(&self.read_semaphore, key, move || async move {
                let data = blocking(&ctx, move || store.query_metrics(&req)).await?;
                Ok::<_, ConnectError>(QueryMetricsResponse {
                    catalog: data.catalog.into_iter().map(catalog_entry_to_pb).collect(),
                    selected_metric: data.selected_metric.map(catalog_entry_to_pb).into(),
                    summary: data
                        .summary
                        .map(|s| MetricSummaryStats {
                            latest: s.latest,
                            avg: s.avg,
                            min: s.min,
                            max: s.max,
                            p50: s.p50,
                            p95: s.p95,
                            p99: s.p99,
                            total_points: s.total_points,
                            ..Default::default()
                        })
                        .into(),
                    series: data
                        .series
                        .into_iter()
                        .map(|s| MetricSeries {
                            label: s.label,
                            points: s
                                .points
                                .into_iter()
                                .map(|p| MetricSeriesPoint {
                                    bucket_start_ns: p.bucket_start_ns,
                                    value: p.value,
                                    count: p.count,
                                    ..Default::default()
                                })
                                .collect(),
                            ..Default::default()
                        })
                        .collect(),
                    histogram_buckets: data
                        .histogram_buckets
                        .into_iter()
                        .map(|b| HistogramBucketSummary {
                            upper_bound: b.upper_bound,
                            label: b.label,
                            count: b.count,
                            ..Default::default()
                        })
                        .collect(),
                    exemplars: data
                        .exemplars
                        .into_iter()
                        .map(|e| MetricExemplar {
                            time_ns: e.time_ns,
                            value: e.value,
                            trace_id: e.trace_id,
                            span_id: e.span_id,
                            service_name: e.service_name,
                            ..Default::default()
                        })
                        .collect(),
                    bucket_seconds: data.bucket_seconds,
                    ..Default::default()
                })
            })
            .await?;
        Response::ok(response)
    }

    async fn list_trace_scores(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, ListTraceScoresRequest>,
    ) -> ServiceResult<ListTraceScoresResponse> {
        let req = request.to_owned_message();
        let store = self.store.clone();
        let scores = blocking(&ctx, move || {
            store.list_trace_scores(&req.trace_id, &req.span_id)
        })
        .await?;
        Response::ok(ListTraceScoresResponse {
            scores: scores
                .into_iter()
                .map(|row| TraceScore {
                    span_count: row.span_count,
                    source_type: row.source_type,
                    source_id: row.source_id,
                    trace_id: row.trace_id,
                    score: row.score,
                    metrics_json: row.metrics_json,
                    created_at_ms: row.created_at_ms,
                    ..Default::default()
                })
                .collect(),
            ..Default::default()
        })
    }

    async fn get_capability_health(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, GetCapabilityHealthRequest>,
    ) -> ServiceResult<GetCapabilityHealthResponse> {
        let req = request.to_owned_message();
        let days = i64::from(req.days.max(1));
        let since_ns = (chrono_now_ms() - days * 86_400_000) * 1_000_000;
        let capability_id = req.capability_id.clone();
        let store = self.store.clone();
        let health = blocking(&ctx, move || {
            store.capability_health(&capability_id, since_ns)
        })
        .await?;
        let error_rate = if health.traces > 0 {
            Some(health.errors as f64 / health.traces as f64)
        } else {
            None
        };
        let coverage = if health.spans > 0 {
            Some(health.scored as f64 / health.spans as f64)
        } else {
            None
        };
        Response::ok(GetCapabilityHealthResponse {
            traces: health.traces,
            errors: health.errors,
            error_rate,
            avg_duration_ms: health.avg_duration_ms,
            p95_duration_ms: health.p95_duration_ms,
            scored: health.scored,
            metrics: health
                .metrics
                .into_iter()
                .map(|m| HealthMetric {
                    name: m.name,
                    pass_rate: m.pass_rate,
                    avg_score: m.avg_score,
                    scored: m.scored,
                    ..Default::default()
                })
                .collect(),
            spans: health.spans,
            coverage,
            avg_score: health.avg_score,
            pass_rate: health.pass_rate,
            ..Default::default()
        })
    }

    async fn list_failures(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, ListFailuresRequest>,
    ) -> ServiceResult<ListFailuresResponse> {
        let req = request.to_owned_message();
        let days = i64::from(req.since_days.max(1));
        let since_ns = (chrono_now_ms() - days * 86_400_000) * 1_000_000;
        let limit = i64::from(req.limit.clamp(1, 200));
        let capability_id = req.capability_id.clone();
        let store = self.store.clone();
        let rows = blocking(&ctx, move || {
            store.list_failures(&capability_id, since_ns, limit)
        })
        .await?;
        Response::ok(ListFailuresResponse {
            failures: rows
                .into_iter()
                .map(|row| FailureRow {
                    trace_id: row.trace_id,
                    summary: row.summary,
                    tools_json: row.tools_json,
                    failed_scores_json: row.failed_scores_json,
                    ..Default::default()
                })
                .collect(),
            ..Default::default()
        })
    }

    async fn get_project_trace_stats(
        &self,
        ctx: RequestContext,
        _request: ServiceRequest<'_, GetProjectTraceStatsRequest>,
    ) -> ServiceResult<GetProjectTraceStatsResponse> {
        let store = self.store.clone();
        let stats = blocking(&ctx, move || store.project_trace_stats()).await?;
        Response::ok(GetProjectTraceStatsResponse {
            span_count: stats.span_count,
            trace_count: stats.trace_count,
            error_traces: stats.error_traces,
            last_start_time_ns: stats.last_start_time_ns,
            ..Default::default()
        })
    }

    async fn get_session(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, GetSessionRequest>,
    ) -> ServiceResult<GetSessionResponse> {
        let req = request.to_owned_message();
        if req.conversation_id.is_empty() {
            return Err(ConnectError::new(
                ErrorCode::InvalidArgument,
                "conversation_id is required",
            ));
        }
        let conversation_id = req.conversation_id.clone();
        let store = self.store.clone();
        let summary = blocking(&ctx, move || store.session_summary(&conversation_id)).await?;
        let Some(summary) = summary else {
            return Err(ConnectError::new(
                ErrorCode::NotFound,
                format!("session {} not found", req.conversation_id),
            ));
        };
        Response::ok(GetSessionResponse {
            conversation_id: req.conversation_id,
            span_count: summary.span_count,
            trace_count: summary.trace_count,
            start_time_ns: summary.start_time_ns,
            end_time_ns: summary.end_time_ns,
            ..Default::default()
        })
    }

    async fn delete_connector_spans(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, DeleteConnectorSpansRequest>,
    ) -> ServiceResult<DeleteConnectorSpansResponse> {
        let req = request.to_owned_message();
        let store = self.store.clone();
        let deleted = blocking(&ctx, move || {
            store.delete_connector_spans(&req.credential_id)
        })
        .await?;
        Response::ok(DeleteConnectorSpansResponse {
            deleted,
            ..Default::default()
        })
    }

    async fn relabel_capability_spans(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, RelabelCapabilitySpansRequest>,
    ) -> ServiceResult<RelabelCapabilitySpansResponse> {
        let req = request.to_owned_message();
        let store = self.store.clone();
        let updated = blocking(&ctx, move || {
            store.relabel_capability_spans(&req.credential_id, &req.capability_id)
        })
        .await?;
        Response::ok(RelabelCapabilitySpansResponse {
            updated,
            ..Default::default()
        })
    }

    async fn import_demo_state(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, ImportDemoStateRequest>,
    ) -> ServiceResult<ImportDemoStateResponse> {
        let req = request.to_owned_message();
        let scores: Vec<TraceScoreRow> = req
            .scores
            .into_iter()
            .map(|score: DemoScore| TraceScoreRow {
                span_count: None,
                source_type: score.source_type,
                source_id: score.source_id,
                trace_id: score.trace_id,
                score: score.score,
                metrics_json: score.metrics_json,
                created_at_ms: 0,
            })
            .collect();
        let events: Vec<DemoSignalRow> = req
            .signal_events
            .into_iter()
            .map(|event: DemoSignalEvent| DemoSignalRow {
                id: event.id,
                signal_type: event.signal_type,
                severity: event.severity,
                service_name: event.service_name,
                message: event.message,
                trace_id: event.trace_id,
                conversation_id: event.conversation_id,
                dedupe_key: event.dedupe_key,
                occurred_at_ms: event.occurred_at_ms,
            })
            .collect();
        let store = self.store.clone();
        let (scores, signal_events) =
            blocking(&ctx, move || store.import_demo_state(&scores, &events)).await?;
        Response::ok(ImportDemoStateResponse {
            scores,
            signal_events,
            ..Default::default()
        })
    }
}

fn chrono_now_ms() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0)
}

fn pagination(page_size: i32, page_token: &str) -> Result<(i64, i64), ConnectError> {
    let limit = match i64::from(page_size) {
        0 => DEFAULT_PAGE_SIZE,
        n if (1..=MAX_PAGE_SIZE).contains(&n) => n,
        _ => {
            return Err(ConnectError::new(
                ErrorCode::InvalidArgument,
                format!("page_size must be between 1 and {MAX_PAGE_SIZE}"),
            ));
        }
    };
    let offset = match page_token {
        "" => 0,
        token => token
            .parse::<i64>()
            .ok()
            .filter(|n| *n >= 0)
            .ok_or_else(|| ConnectError::new(ErrorCode::InvalidArgument, "invalid page_token"))?,
    };
    Ok((offset, limit))
}

fn next_token(offset: i64, count: usize, total_count: i64) -> String {
    let next_offset = offset + count as i64;
    if next_offset < total_count {
        next_offset.to_string()
    } else {
        String::new()
    }
}

async fn blocking<T: Send + 'static>(
    context: &RequestContext,
    work: impl FnOnce() -> anyhow::Result<T> + Send + 'static,
) -> Result<T, ConnectError> {
    let context = context.clone();
    match tokio::task::spawn_blocking(move || {
        let _context = context;
        work()
    })
    .await
    {
        Ok(Ok(value)) => Ok(value),
        Ok(Err(error)) => {
            if error
                .downcast_ref::<crate::store::ImportConflict>()
                .is_some()
            {
                return Err(ConnectError::new(
                    ErrorCode::AlreadyExists,
                    "Import key identifies different bytes",
                ));
            }
            tracing::error!(?error, "rpc failed");
            Err(ConnectError::new(ErrorCode::Internal, "internal error"))
        }
        Err(error) => {
            tracing::error!(?error, "rpc failed");
            Err(ConnectError::new(ErrorCode::Internal, "internal error"))
        }
    }
}

fn timestamp_ms(ms: i64) -> Timestamp {
    Timestamp {
        seconds: ms.div_euclid(1000),
        nanos: (ms.rem_euclid(1000) * 1_000_000) as i32,
        ..Default::default()
    }
}

fn usage_to_pb(usage: UsageTotals) -> Usage {
    Usage {
        total_tokens: usage.total_tokens,
        total_cost: usage.total_cost,
        cache_read_tokens: usage.cache_read_tokens,
        model: usage.model,
        ..Default::default()
    }
}

fn span_to_pb(span: SpanRecord) -> Span {
    Span {
        span_id: span.span_id,
        trace_id: span.trace_id,
        parent_span_id: span.parent_span_id,
        name: span.name,
        kind: span.kind,
        start_time_ns: span.start_time_ns,
        end_time_ns: span.end_time_ns,
        duration_ns: span.duration_ns,
        status_code: span.status_code,
        status_message: span.status_message,
        service_name: span.service_name,
        resource_attributes: Some(to_struct(span.resource_attrs)).into(),
        scope_name: span.scope_name,
        scope_version: span.scope_version,
        attributes: Some(to_struct(span.attributes)).into(),
        events: Some(to_list(span.events)).into(),
        links: Some(to_list(span.links)).into(),
        received_at: Some(timestamp_ms(span.received_at_ms)).into(),
        ..Default::default()
    }
}

fn metric_to_pb(m: StoreMetricPoint) -> MetricPoint {
    MetricPoint {
        metric_name: m.metric_name,
        description: m.description,
        unit: m.unit,
        metric_type: m.metric_type,
        temporality: m.temporality,
        is_monotonic: m.is_monotonic,
        service_name: m.service_name,
        resource_attributes: Some(to_struct(m.resource_attrs)).into(),
        scope_name: m.scope_name,
        scope_version: m.scope_version,
        attributes: Some(to_struct(m.attributes)).into(),
        start_time_ns: m.start_time_ns,
        time_ns: m.time_ns,
        int_value: m.int_value,
        double_value: m.double_value,
        count: m.count,
        sum: m.sum,
        min: m.min,
        max: m.max,
        buckets: m.buckets.map(to_value).into(),
        received_at: Some(timestamp_ms(m.received_at_ms)).into(),
        trace_id: m.trace_id,
        span_id: m.span_id,
        ..Default::default()
    }
}

fn event_to_pb(e: SpanEventRecord) -> SpanEvent {
    SpanEvent {
        trace_id: e.trace_id,
        span_id: e.span_id,
        span_name: e.span_name,
        service_name: e.service_name,
        name: e.name,
        time_ns: e.time_ns,
        attributes: Some(to_struct(e.attributes)).into(),
        received_at: Some(timestamp_ms(e.received_at_ms)).into(),
        ..Default::default()
    }
}

fn catalog_entry_to_pb(c: MetricCatalogEntryData) -> MetricCatalogEntry {
    MetricCatalogEntry {
        name: c.name,
        kind: c.kind,
        unit: c.unit,
        description: c.description,
        services: c.services,
        point_count: c.point_count,
        latest_value: c.latest_value,
        latest_time_ns: c.latest_time_ns,
        sparkline: c.sparkline,
        attribute_keys: c.attribute_keys,
        ..Default::default()
    }
}

fn log_to_pb(l: LogEntry) -> LogRecord {
    LogRecord {
        time_ns: l.time_ns,
        observed_time_ns: l.observed_time_ns,
        trace_id: l.trace_id,
        span_id: l.span_id,
        severity_number: l.severity_number,
        severity_text: l.severity_text,
        body: Some(to_value(l.body)).into(),
        service_name: l.service_name,
        resource_attributes: Some(to_struct(l.resource_attrs)).into(),
        scope_name: l.scope_name,
        scope_version: l.scope_version,
        attributes: Some(to_struct(l.attributes)).into(),
        received_at: Some(timestamp_ms(l.received_at_ms)).into(),
        ..Default::default()
    }
}

fn to_struct(value: serde_json::Value) -> Struct {
    match value {
        serde_json::Value::Object(map) => {
            Struct::from_fields(map.into_iter().map(|(k, v)| (k, to_value(v))))
        }
        _ => Struct::new(),
    }
}

fn to_list(value: serde_json::Value) -> ListValue {
    match value {
        serde_json::Value::Array(items) => ListValue {
            values: items.into_iter().map(to_value).collect(),
            ..Default::default()
        },
        _ => ListValue::default(),
    }
}

fn to_value(value: serde_json::Value) -> Value {
    let kind = match value {
        serde_json::Value::Null => return Value::null(),
        serde_json::Value::Bool(b) => Kind::BoolValue(b),
        serde_json::Value::Number(n) => Kind::NumberValue(n.as_f64().unwrap_or_default()),
        serde_json::Value::String(s) => Kind::StringValue(s),
        serde_json::Value::Array(_) => Kind::ListValue(Box::new(to_list(value))),
        serde_json::Value::Object(_) => Kind::StructValue(Box::new(to_struct(value))),
    };
    Value {
        kind: Some(kind),
        ..Default::default()
    }
}

#[cfg(test)]
mod ownership_tests {
    use super::*;

    struct Pin(tokio::sync::oneshot::Sender<()>);
    impl Drop for Pin {
        fn drop(&mut self) {
            let (replacement, _) = tokio::sync::oneshot::channel();
            let _ = std::mem::replace(&mut self.0, replacement).send(());
        }
    }

    #[tokio::test]
    async fn cancelled_rpc_retains_project_until_blocking_work_finishes() {
        let (finished, observed_finish) = tokio::sync::oneshot::channel();
        let pin = Arc::new(Pin(finished));
        let weak = Arc::downgrade(&pin);
        let mut context = RequestContext::default();
        context.extensions_mut().insert(pin);
        let (started, observed_start) = tokio::sync::oneshot::channel();
        let (release, released) = std::sync::mpsc::channel();
        let caller = tokio::spawn(async move {
            blocking(&context, move || {
                let _ = started.send(());
                released.recv().unwrap();
                Ok(())
            })
            .await
        });
        observed_start.await.unwrap();
        caller.abort();
        assert!(caller.await.unwrap_err().is_cancelled());
        assert!(weak.upgrade().is_some());
        release.send(()).unwrap();
        tokio::time::timeout(std::time::Duration::from_secs(5), observed_finish)
            .await
            .unwrap()
            .unwrap();
        assert!(weak.upgrade().is_none());
    }
}
