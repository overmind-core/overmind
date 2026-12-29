//! The RPCs of signals: their catalog, subscriptions, events and insights.

use std::time::Duration;

use buffa_types::google::protobuf::{ListValue, Struct, Timestamp, Value, value::Kind};
use connectrpc::{
    ConnectError, ErrorCode, RequestContext, Response, ServiceRequest, ServiceResult,
};
use controlplane::{EventFilter, SignalRows};
use otel::{
    Lake,
    pb::{
        DailyCount as PbDailyCount, GetSignalInsightsRequest, GetSignalInsightsResponse,
        ListSignalCatalogRequest, ListSignalCatalogResponse, ListSignalEventsRequest,
        ListSignalEventsResponse, MarkSignalsSeenRequest, MarkSignalsSeenResponse,
        RecommendedAction as PbRecommendedAction, RunSignalsRequest, RunSignalsResponse,
        SetSignalSubscriptionRequest, SetSignalSubscriptionResponse,
        SignalCatalogItem as PbSignalCatalogItem, SignalDetails as PbSignalDetails,
        SignalEvent as PbSignalEvent, SignalEvidence as PbSignalEvidence,
        SignalInsight as PbSignalInsight, SignalService,
        SignalSubscription as PbSignalSubscription,
    },
    service::project,
};
use serde_json::Value as JsonValue;
use signals::{
    DailyCount, RecommendedAction, SignalCatalogItem, SignalDetails, SignalEvent, SignalEvidence,
    SignalInsight, SignalSeverity, SignalSubscription, Window, catalog, insights, is_builtin,
    resolve_config,
};
use sqlx::PgPool;
use uuid::Uuid;

use crate::{
    ingest::now_ms,
    signaler::Signaler,
};

const DEFAULT_PAGE_SIZE: i64 = 50;
const MAX_PAGE_SIZE: i64 = 500;
/// A load balancer drops a request that is silent for 60 seconds.
const RUN_WITHIN: Duration = Duration::from_secs(40);

pub struct SignalServer {
    rows: SignalRows,
    signaler: Signaler,
}

impl SignalServer {
    pub fn new(lake: Lake, pool: PgPool) -> Self {
        Self { rows: SignalRows::new(pool.clone()), signaler: Signaler::new(lake, pool) }
    }
}

#[allow(refining_impl_trait)]
impl SignalService for SignalServer {
    async fn list_signal_events(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, ListSignalEventsRequest>,
    ) -> ServiceResult<ListSignalEventsResponse> {
        let project = project(&ctx)?;
        let req = request.to_owned_message();
        let (offset, limit) = pagination(req.page_size, &req.page_token)?;
        let severity = match req.severity.trim() {
            "" => None,
            name => Some(
                SignalSeverity::parse(name)
                    .ok_or_else(|| invalid(format!("invalid severity: {name}")))?,
            ),
        };
        let filter = EventFilter {
            id: req.event_id.trim().into(),
            service_name: req.service_name.trim().into(),
            signal_type: req.signal_type.trim().into(),
            severity,
            unseen_only: req.unseen_only,
            trace_id: req.trace_id.trim().into(),
            since_ms: req.since_ms,
        };
        let page = self.rows.list(project, &filter, offset, limit).await.map_err(internal)?;
        Response::ok(ListSignalEventsResponse {
            next_page_token: next_token(offset, page.events.len(), page.total_count),
            total_count: page.total_count,
            unseen_count: page.unseen_count,
            events: page.events.into_iter().map(event_to_pb).collect(),
            ..Default::default()
        })
    }

    async fn get_signal_insights(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, GetSignalInsightsRequest>,
    ) -> ServiceResult<GetSignalInsightsResponse> {
        let project = project(&ctx)?;
        let req = request.to_owned_message();
        let window = Window::last(req.days);
        let events = self
            .rows
            .facts(project, window.since_ms(), req.service_name.trim())
            .await
            .map_err(internal)?;
        let summary = insights(window, &events);
        Response::ok(GetSignalInsightsResponse {
            insights: summary.insights.into_iter().map(insight_to_pb).collect(),
            total_events: summary.total_events,
            total_unseen: summary.total_unseen,
            daily_counts: summary.daily_counts.into_iter().map(daily_to_pb).collect(),
            ..Default::default()
        })
    }

    async fn list_signal_catalog(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, ListSignalCatalogRequest>,
    ) -> ServiceResult<ListSignalCatalogResponse> {
        let project = project(&ctx)?;
        let req = request.to_owned_message();
        let subscriptions = self.rows.subscriptions(project).await.map_err(internal)?;
        let items = catalog()
            .into_iter()
            .map(|item| {
                let (enabled, config) =
                    resolve_config(&item, req.service_name.trim(), &subscriptions);
                catalog_to_pb(item, enabled, config)
            })
            .collect();
        Response::ok(ListSignalCatalogResponse {
            items,
            subscriptions: subscriptions.into_iter().map(subscription_to_pb).collect(),
            ..Default::default()
        })
    }

    async fn set_signal_subscription(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, SetSignalSubscriptionRequest>,
    ) -> ServiceResult<SetSignalSubscriptionResponse> {
        let project = project(&ctx)?;
        let req = request.to_owned_message();
        let signal_type = req.signal_type.trim().to_string();
        if !is_builtin(&signal_type) {
            return Err(invalid(format!("unknown signal_type: {signal_type}")));
        }
        let subscription = SignalSubscription {
            service_name: req.service_name.trim().to_string(),
            signal_type,
            enabled: req.enabled,
            config: from_struct(req.config.into_option().unwrap_or_default()),
            updated_at_ms: now_ms(),
        };
        self.rows.subscribe(project, &subscription).await.map_err(internal)?;
        self.signaler.judge_all_again(project).await.map_err(internal)?;
        Response::ok(SetSignalSubscriptionResponse {
            subscription: Some(subscription_to_pb(subscription)).into(),
            ..Default::default()
        })
    }

    async fn mark_signals_seen(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, MarkSignalsSeenRequest>,
    ) -> ServiceResult<MarkSignalsSeenResponse> {
        let project = project(&ctx)?;
        let req = request.to_owned_message();
        let ids: Vec<Uuid> = req.ids.iter().filter_map(|id| id.trim().parse().ok()).collect();
        let marked = self.rows.mark_seen(
            project,
            (!req.mark_all).then_some(&*ids),
            req.service_name.trim(),
            req.signal_type.trim(),
            now_ms(),
        );
        Response::ok(MarkSignalsSeenResponse {
            updated_count: marked.await.map_err(internal)?,
            ..Default::default()
        })
    }

    async fn run_signals(
        &self,
        ctx: RequestContext,
        _request: ServiceRequest<'_, RunSignalsRequest>,
    ) -> ServiceResult<RunSignalsResponse> {
        let project = project(&ctx)?;
        let created = self.signaler.judge_now(project, RUN_WITHIN).await.map_err(internal)?;
        Response::ok(RunSignalsResponse { created_count: created as i64, ..Default::default() })
    }
}

fn invalid(message: String) -> ConnectError {
    ConnectError::new(ErrorCode::InvalidArgument, message)
}

fn internal(error: impl std::fmt::Debug) -> ConnectError {
    tracing::error!(?error, "signals rpc failed");
    ConnectError::new(ErrorCode::Internal, "internal error")
}

fn pagination(page_size: i32, page_token: &str) -> Result<(i64, i64), ConnectError> {
    let limit = match i64::from(page_size) {
        0 => DEFAULT_PAGE_SIZE,
        n if (1..=MAX_PAGE_SIZE).contains(&n) => n,
        _ => return Err(invalid(format!("page_size must be between 1 and {MAX_PAGE_SIZE}"))),
    };
    let offset = match page_token {
        "" => Some(0),
        token => token.parse().ok().filter(|n| *n >= 0),
    };
    Ok((offset.ok_or_else(|| invalid("invalid page_token".into()))?, limit))
}

fn next_token(offset: i64, count: usize, total_count: i64) -> String {
    let next_offset = offset + count as i64;
    if next_offset < total_count { next_offset.to_string() } else { String::new() }
}

fn timestamp_ms(ms: i64) -> Timestamp {
    Timestamp {
        seconds: ms.div_euclid(1000),
        nanos: (ms.rem_euclid(1000) * 1_000_000) as i32,
        ..Default::default()
    }
}

fn event_to_pb(e: SignalEvent) -> PbSignalEvent {
    PbSignalEvent {
        id: e.id.to_string(),
        signal_type: e.signal_type,
        severity: e.severity.as_str().to_string(),
        service_name: e.service_name,
        message: e.message,
        details: Some(details_to_pb(e.details)).into(),
        trace_id: e.trace_id,
        conversation_id: e.conversation_id,
        dedupe_key: e.dedupe_key,
        occurred_at_ms: e.occurred_at_ms,
        seen_at_ms: e.seen_at_ms,
        occurred_at: Some(timestamp_ms(e.occurred_at_ms)).into(),
        seen_at: e.seen_at_ms.map(timestamp_ms).into(),
        ..Default::default()
    }
}

fn details_to_pb(d: SignalDetails) -> PbSignalDetails {
    PbSignalDetails {
        spans: d.spans as i32,
        group: d.group,
        trace_ids: d.trace_ids,
        group_trace_ids: d.group_trace_ids,
        span_ids: d.span_ids,
        why: d.why,
        parameters: Some(to_struct(d.parameters)).into(),
        measurements: Some(to_struct(d.measurements)).into(),
        evidence: d.evidence.into_iter().map(evidence_to_pb).collect(),
        evidence_truncated: d.evidence_truncated,
        recommended_actions: d
            .recommended_actions
            .into_iter()
            .map(action_to_pb)
            .collect(),
        ..Default::default()
    }
}

fn evidence_to_pb(ev: SignalEvidence) -> PbSignalEvidence {
    PbSignalEvidence {
        span_id: ev.span_id,
        trace_id: ev.trace_id,
        name: ev.name,
        span_type: ev.span_type,
        status: ev.status,
        status_message: ev.status_message,
        model: ev.model,
        tool: ev.tool,
        duration_ms: ev.duration_ms,
        tokens: ev.tokens,
        cost: ev.cost,
        input: ev.input,
        output: ev.output,
        reason: ev.reason,
        ..Default::default()
    }
}

fn action_to_pb(action: RecommendedAction) -> PbRecommendedAction {
    PbRecommendedAction {
        kind: action.kind,
        label: action.label,
        ..Default::default()
    }
}

fn daily_to_pb(d: DailyCount) -> PbDailyCount {
    PbDailyCount {
        date: d.date,
        count: d.count,
        ..Default::default()
    }
}

fn insight_to_pb(i: SignalInsight) -> PbSignalInsight {
    PbSignalInsight {
        signal_type: i.signal_type,
        title: i.title,
        severity: i.severity.as_str().to_string(),
        status: i.status,
        total_count: i.total_count,
        unseen_count: i.unseen_count,
        recent_count: i.recent_count,
        previous_count: i.previous_count,
        affected_traces: i.affected_traces,
        remedy: i.remedy,
        top_causes: i.top_causes,
        daily_counts: i.daily_counts.into_iter().map(daily_to_pb).collect(),
        category: i.category,
        ..Default::default()
    }
}

fn catalog_to_pb(
    item: SignalCatalogItem,
    enabled: bool,
    effective_config: JsonValue,
) -> PbSignalCatalogItem {
    PbSignalCatalogItem {
        signal_type: item.signal_type,
        title: item.title,
        description: item.description,
        category: item.category,
        severity: item.severity.as_str().to_string(),
        default_enabled: item.default_enabled,
        default_params: Some(to_struct(item.default_params)).into(),
        remedy: item.remedy,
        enabled,
        effective_config: Some(to_struct(effective_config)).into(),
        ..Default::default()
    }
}

fn subscription_to_pb(s: SignalSubscription) -> PbSignalSubscription {
    PbSignalSubscription {
        service_name: s.service_name,
        signal_type: s.signal_type,
        enabled: s.enabled,
        config: Some(to_struct(s.config)).into(),
        updated_at_ms: s.updated_at_ms,
        ..Default::default()
    }
}

fn to_struct(value: JsonValue) -> Struct {
    match value {
        JsonValue::Object(map) => {
            Struct::from_fields(map.into_iter().map(|(k, v)| (k, to_value(v))))
        }
        _ => Struct::new(),
    }
}

fn to_list(value: JsonValue) -> ListValue {
    match value {
        JsonValue::Array(items) => ListValue {
            values: items.into_iter().map(to_value).collect(),
            ..Default::default()
        },
        _ => ListValue::default(),
    }
}

fn to_value(value: JsonValue) -> Value {
    let kind = match value {
        JsonValue::Null => return Value::null(),
        JsonValue::Bool(b) => Kind::BoolValue(b),
        JsonValue::Number(n) => Kind::NumberValue(n.as_f64().unwrap_or_default()),
        JsonValue::String(s) => Kind::StringValue(s),
        JsonValue::Array(_) => Kind::ListValue(Box::new(to_list(value))),
        JsonValue::Object(_) => Kind::StructValue(Box::new(to_struct(value))),
    };
    Value {
        kind: Some(kind),
        ..Default::default()
    }
}

fn from_struct(s: Struct) -> JsonValue {
    let map = s
        .fields
        .into_iter()
        .map(|(k, v)| (k, from_value(v)))
        .collect();
    JsonValue::Object(map)
}

fn from_value(v: Value) -> JsonValue {
    match v.kind {
        None | Some(Kind::NullValue(_)) => JsonValue::Null,
        Some(Kind::BoolValue(b)) => JsonValue::Bool(b),
        Some(Kind::NumberValue(n)) => serde_json::Number::from_f64(n)
            .map(JsonValue::Number)
            .unwrap_or(JsonValue::Null),
        Some(Kind::StringValue(s)) => JsonValue::String(s),
        Some(Kind::ListValue(list)) => {
            JsonValue::Array(list.values.into_iter().map(from_value).collect())
        }
        Some(Kind::StructValue(st)) => from_struct(*st),
    }
}
