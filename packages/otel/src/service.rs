//! The RPCs that read telemetry, for all projects, and those that change what a connector imported.

use std::{
    collections::HashSet,
    io::Write,
    sync::Arc,
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

use connectrpc::{ConnectError, RequestContext, Response, ServiceRequest, ServiceResult};
use controlplane::{Inbox, Kind, WorkKind, WorkQueue};
use flate2::{Compression, write::GzEncoder};
use serde_json::{Value, json};
use sqlx::PgPool;
use tokio::sync::Semaphore;
use uuid::Uuid;

use crate::{
    lake::Lake,
    load::ConnectorGroup,
    pb::*,
    read::{SessionList, SpansAnswer, TRAJECTORY, TraceList, WAITING},
};

const PAGE_SIZE: i64 = 50;
const MAX_PAGE_SIZE: i64 = 500;
const ID_PAGE_SIZE: i64 = 100_000;
const MAX_READ_IDS: usize = 500;
/// Queries at the same time. They share the threads and the memory of one DuckDB: more of them give
/// no more answers in a second, but at some point one finds no memory left and fails.
const QUERIES: usize = 4;

/// How long a caller waits for the loader to make a change, and how often it asks.
const CHANGE_WAIT: Duration = Duration::from_secs(50);
const CHANGE_ASK: Duration = Duration::from_millis(50);

/// The project that a request may use. Whoever authorized the request puts it in its extensions.
#[derive(Debug, Clone, Copy)]
pub struct ProjectId(pub Uuid);

#[derive(Clone)]
pub struct TraceServer {
    lake: Lake,
    pool: PgPool,
    queries: Arc<Semaphore>,
}

impl TraceServer {
    pub fn new(lake: Lake, pool: PgPool) -> Self {
        Self { lake, pool, queries: Arc::new(Semaphore::new(QUERIES)) }
    }

    /// Runs a query beside the async tasks. It keeps its place until it ends, also when its caller
    /// has gone.
    async fn query<T: Send + 'static>(
        &self,
        query: impl FnOnce(&Lake) -> anyhow::Result<T> + Send + 'static,
    ) -> Result<T, ConnectError> {
        let place = Arc::clone(&self.queries).acquire_owned().await.map_err(internal)?;
        let lake = self.lake.clone();
        let run = move || {
            let _place = place;
            query(&lake)
        };
        tokio::task::spawn_blocking(run).await.map_err(internal)?.map_err(internal)
    }

    /// The rows that a request for traces asks for.
    async fn trace_list(
        &self,
        project: Uuid,
        request: ListTracesRequest,
    ) -> Result<TraceList, ConnectError> {
        let mut signalled = None;
        if !request.signal_type.is_empty() {
            let trace_ids: Vec<String> = sqlx::query_scalar(
                "SELECT DISTINCT trace_id FROM overbae_tracesignal
                 WHERE project_id = $1 AND signal_type = $2",
            )
            .bind(project)
            .bind(&request.signal_type)
            .fetch_all(&self.pool)
            .await
            .map_err(internal)?;
            signalled = Some(trace_ids);
        }
        self.query(move |lake| lake.trace_list(project, &request, signalled.as_deref())).await
    }

    /// Has the loader change stored spans, in order with everything that was received, and returns
    /// how many it changed.
    async fn change(&self, project: Uuid, kind: Kind, payload: Value) -> Result<i64, ConnectError> {
        let body = payload.to_string();
        let mut packed = GzEncoder::new(Vec::new(), Compression::fast());
        packed.write_all(body.as_bytes()).map_err(internal)?;
        let packed = packed.finish().map_err(internal)?;
        let now = SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_millis();
        let inbox = Inbox::new(self.pool.clone());
        let id = inbox.put(project, kind, &packed, body.len(), now as i64).await;
        let id = id.map_err(internal)?;
        let asked = Instant::now();
        while asked.elapsed() < CHANGE_WAIT {
            if let Some(changed) = inbox.answer(id).await.map_err(internal)? {
                return Ok(changed);
            }
            tokio::time::sleep(CHANGE_ASK).await;
        }
        Err(ConnectError::deadline_exceeded("the spans are not changed yet"))
    }

    /// For each of these traces that has no score of its own in `scores`, adds an item that says
    /// why. `stored` has the reason of one that no work waits for.
    async fn explain_unscored(
        &self,
        project: Uuid,
        mut stored: Vec<(String, String)>,
        scores: &mut Vec<TraceScore>,
    ) -> Result<(), ConnectError> {
        stored.retain(|(trace_id, _)| !has_score(scores, trace_id));
        if stored.is_empty() {
            return Ok(());
        }
        let queue = WorkQueue::new(self.pool.clone(), WorkKind::Score);
        let trace_ids: Vec<String> = stored.iter().map(|(trace_id, _)| trace_id.clone()).collect();
        let queued: HashSet<String> =
            queue.waiting(project, &trace_ids).await.map_err(internal)?.into_iter().collect();
        scores.extend(stored.into_iter().map(|(trace_id, reason)| TraceScore {
            source_type: TRAJECTORY.into(),
            source_id: trace_id.clone(),
            reason: if queued.contains(&trace_id) { WAITING.into() } else { reason },
            trace_id,
            ..Default::default()
        }));
        Ok(())
    }
}

/// Whether `scores` has one of the trace itself.
fn has_score(scores: &[TraceScore], trace_id: &str) -> bool {
    scores.iter().any(|score| score.source_type == TRAJECTORY && score.trace_id == trace_id)
}

fn internal(error: impl std::fmt::Debug) -> ConnectError {
    tracing::error!(?error, "a trace RPC failed");
    ConnectError::internal("internal error")
}

/// The project of a request.
pub fn project(ctx: &RequestContext) -> Result<Uuid, ConnectError> {
    match ctx.extensions().get::<ProjectId>() {
        Some(ProjectId(project)) => Ok(*project),
        None => Err(ConnectError::permission_denied("no project was authorized")),
    }
}

/// The offset and the size of a page.
fn page(page_size: i32, page_token: &str) -> Result<(i64, i64), ConnectError> {
    let size = page_size_within(page_size, PAGE_SIZE, MAX_PAGE_SIZE)?;
    if page_token.is_empty() {
        return Ok((0, size));
    }
    match page_token.parse() {
        Ok(offset @ 0..) => Ok((offset, size)),
        _ => Err(ConnectError::invalid_argument("invalid page_token")),
    }
}

fn page_size_within(page_size: i32, default: i64, max: i64) -> Result<i64, ConnectError> {
    match i64::from(page_size) {
        0 => Ok(default),
        size if (1..=max).contains(&size) => Ok(size),
        _ => Err(ConnectError::invalid_argument(format!("page_size must be between 1 and {max}"))),
    }
}

/// The token of the page after `rows` rows from `offset` on. Empty on the last page.
fn next_page(offset: i64, rows: usize, total: i64) -> String {
    let next = offset + rows as i64;
    if next < total { next.to_string() } else { String::new() }
}

#[allow(refining_impl_trait)]
impl TraceService for TraceServer {
    async fn list_traces(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, ListTracesRequest>,
    ) -> ServiceResult<ListTracesResponse> {
        let project = project(&ctx)?;
        let request = request.to_owned_message();
        let (offset, limit) = page(request.page_size, &request.page_token)?;
        let list = Arc::new(self.trace_list(project, request).await?);
        let counted = Arc::clone(&list);
        let (rows, (total_count, trace_count)) = tokio::try_join!(
            self.query(move |lake| lake.trace_page(&list, offset, limit)),
            self.query(move |lake| lake.trace_counts(&counted)),
        )?;
        Response::ok(ListTracesResponse {
            next_page_token: next_page(offset, rows.len(), total_count),
            rows,
            total_count,
            trace_count,
            ..Default::default()
        })
    }

    async fn list_trace_ids(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, ListTracesRequest>,
    ) -> ServiceResult<ListTraceIdsResponse> {
        let project = project(&ctx)?;
        let request = request.to_owned_message();
        let limit = page_size_within(request.page_size, ID_PAGE_SIZE, ID_PAGE_SIZE)?;
        let token = request.page_token.clone();
        let list = self.trace_list(project, request).await?;
        let Some(page) = list.after(&token) else {
            return Err(ConnectError::invalid_argument("invalid page_token"));
        };
        let (trace_ids, next_page_token) =
            self.query(move |lake| lake.trace_ids(&list, page, limit as usize)).await?;
        Response::ok(ListTraceIdsResponse { trace_ids, next_page_token, ..Default::default() })
    }

    async fn read_spans(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, ReadSpansRequest>,
    ) -> ServiceResult<SpansAnswer> {
        let project = project(&ctx)?;
        let request = request.to_owned_message();
        if !matches!(
            (request.trace_ids.len(), request.span_ids.len()),
            (1..=MAX_READ_IDS, 0) | (0, 1..=MAX_READ_IDS)
        ) {
            return Err(ConnectError::invalid_argument(format!(
                "give 1 to {MAX_READ_IDS} trace_ids, or as many span_ids"
            )));
        }
        // The view of a trace says why it has no score. Whoever reads many wants their spans.
        let only = <[String; 1]>::try_from(request.trace_ids.clone()).ok();
        let mut answer = self.query(move |lake| lake.read_spans(project, &request)).await?;
        if let Some([trace_id]) = only
            && !answer.is_empty()
        {
            let stored = vec![(trace_id, std::mem::take(&mut answer.why_unscored))];
            self.explain_unscored(project, stored, &mut answer.scores).await?;
        }
        Response::ok(answer)
    }

    async fn list_trace_scores(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, ListTraceScoresRequest>,
    ) -> ServiceResult<ListTraceScoresResponse> {
        let project = project(&ctx)?;
        let request = request.to_owned_message();
        let mut trace_ids = request.trace_ids;
        trace_ids.extend(Some(request.trace_id).filter(|id| !id.is_empty()));
        if trace_ids.is_empty() {
            return Err(ConnectError::invalid_argument("give trace_id or trace_ids"));
        }
        let mut unscored = if request.span_id.is_empty() { trace_ids.clone() } else { Vec::new() };
        let mut scores = self
            .query(move |lake| lake.trace_scores(project, &trace_ids, &request.span_id))
            .await?;
        unscored.retain(|trace_id| !has_score(&scores, trace_id));
        if !unscored.is_empty() {
            let stored = self.query(move |lake| lake.why_unscored(project, &unscored)).await?;
            self.explain_unscored(project, stored, &mut scores).await?;
        }
        Response::ok(ListTraceScoresResponse { scores, ..Default::default() })
    }

    async fn list_services(
        &self,
        ctx: RequestContext,
        _request: ServiceRequest<'_, ListServicesRequest>,
    ) -> ServiceResult<ListServicesResponse> {
        let project = project(&ctx)?;
        let service_names = self.query(move |lake| lake.service_names(project)).await?;
        Response::ok(ListServicesResponse { service_names, ..Default::default() })
    }

    async fn list_models(
        &self,
        ctx: RequestContext,
        _request: ServiceRequest<'_, ListModelsRequest>,
    ) -> ServiceResult<ListModelsResponse> {
        let project = project(&ctx)?;
        let models = self.query(move |lake| lake.model_names(project)).await?;
        Response::ok(ListModelsResponse { models, ..Default::default() })
    }

    async fn list_metrics(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, ListMetricsRequest>,
    ) -> ServiceResult<ListMetricsResponse> {
        let project = project(&ctx)?;
        let request = request.to_owned_message();
        let (offset, limit) = page(request.page_size, &request.page_token)?;
        let (points, total_count) =
            self.query(move |lake| lake.metric_points(project, &request, offset, limit)).await?;
        Response::ok(ListMetricsResponse {
            next_page_token: next_page(offset, points.len(), total_count),
            points,
            total_count,
            ..Default::default()
        })
    }

    async fn list_logs(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, ListLogsRequest>,
    ) -> ServiceResult<ListLogsResponse> {
        let project = project(&ctx)?;
        let request = request.to_owned_message();
        let (offset, limit) = page(request.page_size, &request.page_token)?;
        let (logs, total_count) =
            self.query(move |lake| lake.logs(project, &request, offset, limit)).await?;
        Response::ok(ListLogsResponse {
            next_page_token: next_page(offset, logs.len(), total_count),
            logs,
            total_count,
            ..Default::default()
        })
    }

    async fn get_telemetry_metrics(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, GetTelemetryMetricsRequest>,
    ) -> ServiceResult<GetTelemetryMetricsResponse> {
        let project = project(&ctx)?;
        let request = request.to_owned_message();
        let chart = Arc::new(self.query(move |lake| lake.chart(project, &request)).await?);
        let counted = Arc::clone(&chart);
        let (mut metrics, traces) = tokio::try_join!(
            self.query(move |lake| lake.chart_totals(&chart)),
            self.query(move |lake| lake.chart_traces(&counted)),
        )?;
        traces.fill(&mut metrics);
        Response::ok(metrics)
    }

    async fn get_capability_health(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, GetCapabilityHealthRequest>,
    ) -> ServiceResult<GetCapabilityHealthResponse> {
        let project = project(&ctx)?;
        let request = request.to_owned_message();
        Response::ok(self.query(move |lake| lake.capability_health(project, &request)).await?)
    }

    async fn list_failures(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, ListFailuresRequest>,
    ) -> ServiceResult<ListFailuresResponse> {
        let project = project(&ctx)?;
        let request = request.to_owned_message();
        let failures = self.query(move |lake| lake.failures(project, &request)).await?;
        Response::ok(ListFailuresResponse { failures, ..Default::default() })
    }

    async fn list_sessions(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, ListSessionsRequest>,
    ) -> ServiceResult<ListSessionsResponse> {
        let project = project(&ctx)?;
        let request = request.to_owned_message();
        let (offset, limit) = page(request.page_size, &request.page_token)?;
        let list = Arc::new(SessionList::new(project, &request));
        let counted = Arc::clone(&list);
        let (sessions, total_count) = tokio::try_join!(
            self.query(move |lake| lake.session_page(&list, offset, limit)),
            self.query(move |lake| lake.session_count(&counted)),
        )?;
        Response::ok(ListSessionsResponse {
            next_page_token: next_page(offset, sessions.len(), total_count),
            sessions,
            total_count,
            ..Default::default()
        })
    }

    async fn list_capability_activity(
        &self,
        ctx: RequestContext,
        _request: ServiceRequest<'_, ListCapabilityActivityRequest>,
    ) -> ServiceResult<ListCapabilityActivityResponse> {
        let project = project(&ctx)?;
        let capabilities = self.query(move |lake| lake.capability_activity(project)).await?;
        Response::ok(ListCapabilityActivityResponse { capabilities, ..Default::default() })
    }

    async fn get_capability_usage(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, GetCapabilityUsageRequest>,
    ) -> ServiceResult<GetCapabilityUsageResponse> {
        let project = project(&ctx)?;
        let request = request.to_owned_message();
        Response::ok(self.query(move |lake| lake.capability_usage(project, &request)).await?)
    }

    async fn list_root_outcomes(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, ListRootOutcomesRequest>,
    ) -> ServiceResult<ListRootOutcomesResponse> {
        let project = project(&ctx)?;
        let request = request.to_owned_message();
        let outcomes = self.query(move |lake| lake.root_outcomes(project, &request)).await?;
        Response::ok(ListRootOutcomesResponse { outcomes, ..Default::default() })
    }

    async fn delete_connector_spans(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, DeleteConnectorSpansRequest>,
    ) -> ServiceResult<DeleteConnectorSpansResponse> {
        let project = project(&ctx)?;
        let payload = json!({ "credential": request.credential_id });
        let deleted = self.change(project, Kind::Forget, payload).await?;
        Response::ok(DeleteConnectorSpansResponse { deleted, ..Default::default() })
    }

    async fn list_connector_span_groups(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, ListConnectorSpanGroupsRequest>,
    ) -> ServiceResult<ListConnectorSpanGroupsResponse> {
        let project = project(&ctx)?;
        let credential = request.credential_id.to_string();
        let groups = self.query(move |lake| lake.connector_groups(project, &credential)).await?;
        Response::ok(ListConnectorSpanGroupsResponse { groups, ..Default::default() })
    }

    async fn relabel_connector_spans(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, RelabelConnectorSpansRequest>,
    ) -> ServiceResult<RelabelConnectorSpansResponse> {
        let project = project(&ctx)?;
        let request = request.to_owned_message();
        let mut updated = 0;
        if !request.groups.is_empty() {
            let groups = request.groups.into_iter().map(|group| ConnectorGroup {
                agent_key: group.agent_key,
                span_name: group.span_name,
                capability_id: group.capability_id,
            });
            let groups: Vec<_> = groups.collect();
            let payload = json!({ "credential": request.credential_id, "groups": groups });
            updated = self.change(project, Kind::Relabel, payload).await?;
        }
        Response::ok(RelabelConnectorSpansResponse { updated, ..Default::default() })
    }

    async fn count_connector_spans(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, CountConnectorSpansRequest>,
    ) -> ServiceResult<CountConnectorSpansResponse> {
        let project = project(&ctx)?;
        let request = request.to_owned_message();
        let with_trace_ids = request.with_trace_ids;
        let (spans, trace_ids) =
            self.query(move |lake| lake.connector_sources(project, &request)).await?;
        Response::ok(CountConnectorSpansResponse {
            spans,
            traces: trace_ids.len() as i64,
            trace_ids: if with_trace_ids { trace_ids } else { Vec::new() },
            ..Default::default()
        })
    }
}
