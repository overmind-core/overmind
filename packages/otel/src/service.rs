use std::{collections::HashSet, sync::Arc};

use buffa::Message;
use buffa_types::google::protobuf::{ListValue, Struct, Timestamp, Value, value::Kind};
use connectrpc::{
    ConnectError, ErrorCode, RequestContext, Response, ServiceRequest, ServiceResult,
};
use tokio::sync::Semaphore;

use crate::activity;
use crate::cache::{ReadCache, max_concurrent_reads_from_env, read_cache_ttl_from_env};
use crate::pb::{
    CapabilityActivity, ConnectorSpanGroup, CountConnectorSpansRequest,
    CountConnectorSpansResponse, DeleteConnectorSpansRequest,
    DeleteConnectorSpansResponse, FailureRow, GetCapabilityHealthRequest,
    GetCapabilityHealthResponse, GetCapabilityUsageRequest, GetCapabilityUsageResponse,
    GetTelemetryMetricsRequest, GetTelemetryMetricsResponse, GetTraceRequest, GetTraceResponse,
    HealthMetric, HistogramBucketSummary, ListCapabilityActivityRequest,
    ListCapabilityActivityResponse, ListConnectorSpanGroupsRequest,
    ListConnectorSpanGroupsResponse, ListEventsRequest, ListEventsResponse, ListFailuresRequest,
    ListFailuresResponse, ListLogsRequest, ListLogsResponse, ListMetricsRequest,
    ListMetricsResponse, ListModelsRequest, ListModelsResponse, ListRootOutcomesRequest,
    ListRootOutcomesResponse, ListServicesRequest, ListServicesResponse, ListSessionsRequest,
    ListSessionsResponse, ListTraceScoresRequest, ListTraceScoresResponse, ListTracesRequest,
    ListTracesResponse, LogRecord, MetricCatalogEntry, MetricExemplar, MetricPoint, MetricSeries,
    MetricSeriesPoint, MetricSummaryStats, ModelMetricSummary, NamedCount, QueryMetricsRequest,
    QueryMetricsResponse, ReadSpansRequest, ReadSpansResponse, RelabelConnectorSpansRequest, RelabelConnectorSpansResponse, RootOutcome,
    ServiceMetricSummary, Session, Span, SpanEvent, SpanRow, SpanSummary, TelemetryBucket, TraceScore,
    TraceService, Usage,
};
use crate::store::{
    ConnectorSpanGroup as StoreConnectorSpanGroup, LogEntry, MetricCatalogEntryData,
    MetricPoint as StoreMetricPoint, SpanEventRecord, SpanRecord, SpanSummary as StoreSpanSummary,
    Store, TraceScoreRow, UsageTotals,
};
use crate::stream::ReadIds;
use trace_types::classify_span_type;

const DEFAULT_PAGE_SIZE: i64 = 50;
const MAX_PAGE_SIZE: i64 = 500;
const MAX_READ_IDS: usize = 500;
const READ_BYTES: i64 = 16 * 1024 * 1024;

pub struct TraceServer {
    pub store: Store,
    read_semaphore: Arc<Semaphore>,
    list_traces_cache: ReadCache<ListTracesResponse>,
    telemetry_metrics_cache: ReadCache<GetTelemetryMetricsResponse>,
    query_metrics_cache: ReadCache<QueryMetricsResponse>,
    sessions_cache: ReadCache<ListSessionsResponse>,
    capability_activity_cache: ReadCache<ListCapabilityActivityResponse>,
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
            sessions_cache: ReadCache::new(ttl),
            capability_activity_cache: ReadCache::new(ttl),
        }
    }
}

#[allow(refining_impl_trait)]
impl TraceService for TraceServer {
    async fn list_traces(
        &self,
        _ctx: RequestContext,
        request: ServiceRequest<'_, ListTracesRequest>,
    ) -> ServiceResult<ListTracesResponse> {
        let req = request.to_owned_message();
        let (offset, limit) = pagination(req.page_size, &req.page_token)?;
        let key = req.encode_to_vec();
        let store = self.store.clone();
        let response = self
            .list_traces_cache
            .get_or_load(&self.read_semaphore, key, move || async move {
                let page = blocking(move || store.list_spans(&req, offset, limit)).await?;
                Ok::<_, ConnectError>(ListTracesResponse {
                    next_page_token: next_token(offset, page.rows.len(), page.total_count),
                    total_count: page.total_count,
                    trace_count: page.trace_count,
                    rows: page
                        .rows
                        .into_iter()
                        .map(|(span, usage)| SpanRow {
                            span: Some(summary_to_pb(span)).into(),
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

    async fn read_spans(
        &self,
        _ctx: RequestContext,
        request: ServiceRequest<'_, ReadSpansRequest>,
    ) -> ServiceResult<ReadSpansResponse> {
        let req = request.to_owned_message();
        let ids = match (req.trace_ids.len(), req.span_ids.len()) {
            (1..=MAX_READ_IDS, 0) => ReadIds::Traces(req.trace_ids),
            (0, 1..=MAX_READ_IDS) => ReadIds::Spans(req.span_ids),
            _ => {
                return Err(ConnectError::new(
                    ErrorCode::InvalidArgument,
                    format!("give 1 to {MAX_READ_IDS} trace_ids, or as many span_ids"),
                ));
            }
        };
        let _permit = self
            .read_semaphore
            .acquire()
            .await
            .expect("read concurrency semaphore is never closed");
        let store = self.store.clone();
        let found = blocking(move || store.read_spans(&ids, READ_BYTES)).await?;
        Response::ok(ReadSpansResponse {
            spans: found.spans.into_iter().map(span_to_pb).collect(),
            scores: found.scores.into_iter().map(score_to_pb).collect(),
            ids_read: found.ids_read as i32,
            ..Default::default()
        })
    }

    async fn get_trace(
        &self,
        _ctx: RequestContext,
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
        let spans = blocking(move || store.trace_spans(&trace_id)).await?;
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
        _ctx: RequestContext,
        _request: ServiceRequest<'_, ListServicesRequest>,
    ) -> ServiceResult<ListServicesResponse> {
        let _permit = self
            .read_semaphore
            .acquire()
            .await
            .expect("read concurrency semaphore is never closed");
        let store = self.store.clone();
        let service_names = blocking(move || store.service_names()).await?;
        Response::ok(ListServicesResponse {
            service_names,
            ..Default::default()
        })
    }

    async fn list_models(
        &self,
        _ctx: RequestContext,
        _request: ServiceRequest<'_, ListModelsRequest>,
    ) -> ServiceResult<ListModelsResponse> {
        let _permit = self
            .read_semaphore
            .acquire()
            .await
            .expect("read concurrency semaphore is never closed");
        let store = self.store.clone();
        let models = blocking(move || store.model_names()).await?;
        Response::ok(ListModelsResponse {
            models,
            ..Default::default()
        })
    }

    async fn list_metrics(
        &self,
        _ctx: RequestContext,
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
        let page = blocking(move || store.list_metrics(&req, offset, limit)).await?;
        Response::ok(ListMetricsResponse {
            next_page_token: next_token(offset, page.points.len(), page.total_count),
            total_count: page.total_count,
            points: page.points.into_iter().map(metric_to_pb).collect(),
            ..Default::default()
        })
    }

    async fn list_events(
        &self,
        _ctx: RequestContext,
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
        let page = blocking(move || store.list_events(&req, offset, limit)).await?;
        Response::ok(ListEventsResponse {
            next_page_token: next_token(offset, page.events.len(), page.total_count),
            total_count: page.total_count,
            events: page.events.into_iter().map(event_to_pb).collect(),
            ..Default::default()
        })
    }

    async fn list_logs(
        &self,
        _ctx: RequestContext,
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
        let page = blocking(move || store.list_logs(&req, offset, limit)).await?;
        Response::ok(ListLogsResponse {
            next_page_token: next_token(offset, page.logs.len(), page.total_count),
            total_count: page.total_count,
            logs: page.logs.into_iter().map(log_to_pb).collect(),
            ..Default::default()
        })
    }

    async fn get_telemetry_metrics(
        &self,
        _ctx: RequestContext,
        request: ServiceRequest<'_, GetTelemetryMetricsRequest>,
    ) -> ServiceResult<GetTelemetryMetricsResponse> {
        let req = request.to_owned_message();
        let key = req.encode_to_vec();
        let store = self.store.clone();
        let response = self
            .telemetry_metrics_cache
            .get_or_load(&self.read_semaphore, key, move || async move {
                let data = blocking(move || store.telemetry_metrics(&req)).await?;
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
        _ctx: RequestContext,
        request: ServiceRequest<'_, QueryMetricsRequest>,
    ) -> ServiceResult<QueryMetricsResponse> {
        let req = request.to_owned_message();
        let key = req.encode_to_vec();
        let store = self.store.clone();
        let response = self
            .query_metrics_cache
            .get_or_load(&self.read_semaphore, key, move || async move {
                let data = blocking(move || store.query_metrics(&req)).await?;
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
        _ctx: RequestContext,
        request: ServiceRequest<'_, ListTraceScoresRequest>,
    ) -> ServiceResult<ListTraceScoresResponse> {
        let req = request.to_owned_message();
        let store = self.store.clone();
        let mut trace_ids = req.trace_ids;
        trace_ids.extend(Some(req.trace_id).filter(|id| !id.is_empty()));
        let scores = blocking(move || store.list_trace_scores(&trace_ids, &req.span_id)).await?;
        Response::ok(ListTraceScoresResponse {
            scores: scores.into_iter().map(score_to_pb).collect(),
            ..Default::default()
        })
    }

    async fn get_capability_health(
        &self,
        _ctx: RequestContext,
        request: ServiceRequest<'_, GetCapabilityHealthRequest>,
    ) -> ServiceResult<GetCapabilityHealthResponse> {
        let req = request.to_owned_message();
        let days = i64::from(req.days.max(1));
        let now_ms = chrono_now_ms();
        let ago_ns = move |days: i64| (now_ms - days * 86_400_000).saturating_mul(1_000_000);
        let capability_id = req.capability_id.clone();
        let store = self.store.clone();
        let health = blocking(move || {
            store.capability_health(&capability_id, ago_ns(2 * days), ago_ns(days))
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
                    previous_pass_rate: m.previous_pass_rate,
                    previous_avg_score: m.previous_avg_score,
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
        _ctx: RequestContext,
        request: ServiceRequest<'_, ListFailuresRequest>,
    ) -> ServiceResult<ListFailuresResponse> {
        let req = request.to_owned_message();
        let days = i64::from(req.since_days.max(1));
        let since_ns = (chrono_now_ms() - days * 86_400_000) * 1_000_000;
        let limit = i64::from(req.limit.clamp(1, 200));
        let capability_id = req.capability_id.clone();
        let store = self.store.clone();
        let rows = blocking(move || store.list_failures(&capability_id, since_ns, limit)).await?;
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

    async fn list_sessions(
        &self,
        _ctx: RequestContext,
        request: ServiceRequest<'_, ListSessionsRequest>,
    ) -> ServiceResult<ListSessionsResponse> {
        let req = request.to_owned_message();
        let (offset, limit) = pagination(req.page_size, &req.page_token)?;
        let key = req.encode_to_vec();
        let store = self.store.clone();
        let response = self
            .sessions_cache
            .get_or_load(&self.read_semaphore, key, move || async move {
                let (rows, total_count) =
                    blocking(move || store.sessions(&req, offset, limit)).await?;
                Ok::<_, ConnectError>(ListSessionsResponse {
                    next_page_token: next_token(offset, rows.len(), total_count),
                    total_count,
                    sessions: rows
                        .into_iter()
                        .map(|row| Session {
                            conversation_id: row.conversation_id,
                            capability_id: row.capability_id,
                            trace_count: row.trace_count,
                            span_count: row.span_count,
                            start_time_ns: row.start_time_ns,
                            end_time_ns: row.end_time_ns,
                            score: row.score,
                            usage: Some(usage_to_pb(row.usage)).into(),
                            ..Default::default()
                        })
                        .collect(),
                    ..Default::default()
                })
            })
            .await?;
        Response::ok(response)
    }

    async fn list_capability_activity(
        &self,
        _ctx: RequestContext,
        _request: ServiceRequest<'_, ListCapabilityActivityRequest>,
    ) -> ServiceResult<ListCapabilityActivityResponse> {
        let store = self.store.clone();
        let response = self
            .capability_activity_cache
            .get_or_load(&self.read_semaphore, Vec::new(), move || async move {
                let traces = blocking(move || store.capability_traces()).await?;
                Ok::<_, ConnectError>(ListCapabilityActivityResponse {
                    capabilities: traces
                        .into_iter()
                        .map(|capability| CapabilityActivity {
                            capability_id: capability.capability_id,
                            trace_count: capability.trace_count,
                            span_types: capability.span_types.into_iter().collect(),
                            ..Default::default()
                        })
                        .collect(),
                    ..Default::default()
                })
            })
            .await?;
        Response::ok(response)
    }

    async fn get_capability_usage(
        &self,
        _ctx: RequestContext,
        request: ServiceRequest<'_, GetCapabilityUsageRequest>,
    ) -> ServiceResult<GetCapabilityUsageResponse> {
        let req = request.to_owned_message();
        let store = self.store.clone();
        let usage =
            blocking(move || store.capability_usage(&req.capability_id, req.start_time_ns_gte))
                .await?;
        let counts = |names: Vec<activity::NamedCount>| {
            names
                .into_iter()
                .map(|item| NamedCount {
                    name: item.name,
                    calls: item.calls,
                    errors: item.errors,
                    ..Default::default()
                })
                .collect()
        };
        Response::ok(GetCapabilityUsageResponse {
            runs: usage.runs,
            error_runs: usage.error_runs,
            avg_duration_ms: usage.avg_duration_ms,
            p95_duration_ms: usage.p95_duration_ms,
            llm_calls: usage.llm_calls,
            tool_calls: usage.tool_calls,
            input_tokens: usage.input_tokens,
            output_tokens: usage.output_tokens,
            models: counts(usage.models),
            tools: counts(usage.tools),
            ..Default::default()
        })
    }

    async fn list_root_outcomes(
        &self,
        _ctx: RequestContext,
        request: ServiceRequest<'_, ListRootOutcomesRequest>,
    ) -> ServiceResult<ListRootOutcomesResponse> {
        let req = request.to_owned_message();
        let store = self.store.clone();
        let rows = blocking(move || {
            store.root_outcomes(
                &req.capability_id,
                req.received_at_ms_gte..req.received_at_ms_lt,
                &req.after_span_id,
                i64::from(req.limit.clamp(1, 1_000)),
            )
        })
        .await?;
        Response::ok(ListRootOutcomesResponse {
            outcomes: rows
                .into_iter()
                .map(|row| RootOutcome {
                    span_id: row.span_id,
                    trace_id: row.trace_id,
                    status_code: row.status_code,
                    evaluated: row.evaluated,
                    score: row.score,
                    ..Default::default()
                })
                .collect(),
            ..Default::default()
        })
    }

    async fn delete_connector_spans(
        &self,
        _ctx: RequestContext,
        request: ServiceRequest<'_, DeleteConnectorSpansRequest>,
    ) -> ServiceResult<DeleteConnectorSpansResponse> {
        let req = request.to_owned_message();
        let store = self.store.clone();
        let deleted = blocking(move || store.delete_connector_spans(&req.credential_id)).await?;
        Response::ok(DeleteConnectorSpansResponse {
            deleted,
            ..Default::default()
        })
    }

    async fn list_connector_span_groups(
        &self,
        _ctx: RequestContext,
        request: ServiceRequest<'_, ListConnectorSpanGroupsRequest>,
    ) -> ServiceResult<ListConnectorSpanGroupsResponse> {
        let req = request.to_owned_message();
        let store = self.store.clone();
        let groups = blocking(move || store.connector_span_groups(&req.credential_id)).await?;
        Response::ok(ListConnectorSpanGroupsResponse {
            groups: groups
                .into_iter()
                .map(|group| ConnectorSpanGroup {
                    agent_key: group.agent_key,
                    span_name: group.span_name,
                    capability_id: group.capability_id,
                    spans: group.spans,
                    ..Default::default()
                })
                .collect(),
            ..Default::default()
        })
    }

    async fn count_connector_spans(
        &self,
        _ctx: RequestContext,
        request: ServiceRequest<'_, CountConnectorSpansRequest>,
    ) -> ServiceResult<CountConnectorSpansResponse> {
        let req = request.to_owned_message();
        if req.trace_attribute.is_empty() || req.trace_attribute.contains(['"', '\\']) {
            return Err(ConnectError::new(
                ErrorCode::InvalidArgument,
                "trace_attribute must be an attribute key without quotes",
            ));
        }
        let store = self.store.clone();
        let with_trace_ids = req.with_trace_ids;
        let (spans, traces) = blocking(move || {
            store.connector_source_traces(
                &req.credential_id,
                &req.trace_attribute,
                req.start_time_ns_gte,
                req.start_time_ns_lt,
            )
        })
        .await?;
        Response::ok(CountConnectorSpansResponse {
            spans,
            traces: traces.len() as i64,
            trace_ids: if with_trace_ids { traces } else { Vec::new() },
            ..Default::default()
        })
    }

    async fn relabel_connector_spans(
        &self,
        _ctx: RequestContext,
        request: ServiceRequest<'_, RelabelConnectorSpansRequest>,
    ) -> ServiceResult<RelabelConnectorSpansResponse> {
        let req = request.to_owned_message();
        let groups: Vec<StoreConnectorSpanGroup> = req
            .groups
            .into_iter()
            .map(|group| StoreConnectorSpanGroup {
                agent_key: group.agent_key,
                span_name: group.span_name,
                capability_id: group.capability_id,
                spans: 0,
            })
            .collect();
        let store = self.store.clone();
        let updated =
            blocking(move || store.relabel_connector_spans(&req.credential_id, &groups)).await?;
        Response::ok(RelabelConnectorSpansResponse {
            updated,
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
    work: impl FnOnce() -> anyhow::Result<T> + Send + 'static,
) -> Result<T, ConnectError> {
    match tokio::task::spawn_blocking(work).await {
        Ok(Ok(value)) => Ok(value),
        Ok(Err(error)) => {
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

fn summary_to_pb(span: StoreSpanSummary) -> SpanSummary {
    SpanSummary {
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
        received_at: Some(timestamp_ms(span.received_at_ms)).into(),
        span_type: span.span_type,
        operation: span.operation,
        capability_id: span.capability_id,
        capability_name: span.capability_name,
        ..Default::default()
    }
}

fn score_to_pb(row: TraceScoreRow) -> TraceScore {
    TraceScore {
        span_count: row.span_count,
        source_type: row.source_type,
        source_id: row.source_id,
        trace_id: row.trace_id,
        score: row.score,
        metrics_json: row.metrics_json,
        created_at_ms: row.created_at_ms,
        ..Default::default()
    }
}

fn span_to_pb(span: SpanRecord) -> Span {
    let span_type = match &span.attributes {
        serde_json::Value::Object(attributes) => classify_span_type(&span.name, attributes),
        _ => classify_span_type(&span.name, &serde_json::Map::new()),
    };
    Span {
        span_type,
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
