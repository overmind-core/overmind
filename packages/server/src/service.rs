use std::{collections::HashMap, sync::Arc};

use buffa::Message;
use buffa_types::google::protobuf::{ListValue, Struct, Timestamp, Value, value::Kind};
use connectrpc::{
    ConnectError, ErrorCode, RequestContext, Response, ServiceRequest, ServiceResult,
};
use otel::{ReadCache, max_concurrent_reads_from_env, read_cache_ttl_from_env};
use serde_json::{Map as JsonMap, Value as JsonValue};
use signals::{
    ConditionOp, CustomCondition, CustomSignalDef, CustomSignalError, CustomSignalFilters,
    CustomSignalSampleMatch, CustomSignalScope, CustomSignalSpec, DailyCount, ListEventsFilter,
    MatchMode, RecommendedAction, SignalCatalogItem, SignalDetails, SignalEvent, SignalEvidence,
    SignalInsight, SignalRunner, SignalSeverity, SignalStore, SignalSubscription,
    runner::{now_ms, now_ns, resolve_config},
};
use tokio::sync::Semaphore;

use crate::pb::{
    CreateCustomSignalRequest, CreateCustomSignalResponse, CustomCondition as PbCustomCondition,
    CustomSignalFilters as PbCustomSignalFilters,
    CustomSignalSampleMatch as PbCustomSignalSampleMatch, CustomSignalSpec as PbCustomSignalSpec,
    DailyCount as PbDailyCount, DeleteCustomSignalRequest, DeleteCustomSignalResponse,
    GetSignalInsightsRequest, GetSignalInsightsResponse, ListSignalCatalogRequest,
    ListSignalCatalogResponse, ListSignalEventsRequest, ListSignalEventsResponse,
    MarkSignalsSeenRequest, MarkSignalsSeenResponse, RecommendedAction as PbRecommendedAction,
    RunSignalsRequest, RunSignalsResponse, SetSignalSubscriptionRequest,
    SetSignalSubscriptionResponse, SignalCatalogItem as PbSignalCatalogItem,
    SignalDetails as PbSignalDetails, SignalEvent as PbSignalEvent,
    SignalEvidence as PbSignalEvidence, SignalInsight as PbSignalInsight, SignalService,
    SignalSubscription as PbSignalSubscription, TestCustomSignalRequest, TestCustomSignalResponse,
    UpdateCustomSignalRequest, UpdateCustomSignalResponse,
};

const DEFAULT_PAGE_SIZE: i64 = 50;
const MAX_PAGE_SIZE: i64 = 500;

pub struct SignalServer {
    pub store: SignalStore,
    pub runner: Arc<SignalRunner>,
    read_semaphore: Arc<Semaphore>,
    insights_cache: ReadCache<GetSignalInsightsResponse>,
}

impl SignalServer {
    pub fn new(store: SignalStore, runner: Arc<SignalRunner>) -> Self {
        Self {
            store,
            runner,
            read_semaphore: Arc::new(Semaphore::new(max_concurrent_reads_from_env())),
            insights_cache: ReadCache::new(read_cache_ttl_from_env()),
        }
    }
}

#[allow(refining_impl_trait)]
impl SignalService for SignalServer {
    async fn list_signal_events(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, ListSignalEventsRequest>,
    ) -> ServiceResult<ListSignalEventsResponse> {
        let req = request.to_owned_message();
        let (offset, limit) = pagination(req.page_size, &req.page_token)?;
        let severity = if req.severity.trim().is_empty() {
            None
        } else {
            Some(SignalSeverity::parse(&req.severity).ok_or_else(|| {
                ConnectError::new(
                    ErrorCode::InvalidArgument,
                    format!("invalid severity: {}", req.severity),
                )
            })?)
        };
        let filter = ListEventsFilter {
            event_id: non_empty(req.event_id),
            service_name: non_empty(req.service_name),
            signal_type: non_empty(req.signal_type),
            severity,
            unseen_only: req.unseen_only,
            trace_id: non_empty(req.trace_id),
            since_ms: req.since_ms,
        };
        let store = self.store.clone();
        let page = blocking(&ctx, move || store.list_events(&filter, offset, limit)).await?;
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
        let req = request.to_owned_message();
        let key = req.encode_to_vec();
        let days = i64::from(req.days);
        let service_name = non_empty(req.service_name);
        let store = self.store.clone();
        let response = self
            .insights_cache
            .get_or_load(&self.read_semaphore, key, move || async move {
                let summary =
                    blocking(&ctx, move || store.insights(days, service_name.as_deref())).await?;
                Ok::<_, ConnectError>(GetSignalInsightsResponse {
                    insights: summary.insights.into_iter().map(insight_to_pb).collect(),
                    total_events: summary.total_events,
                    total_unseen: summary.total_unseen,
                    daily_counts: summary.daily_counts.into_iter().map(daily_to_pb).collect(),
                    ..Default::default()
                })
            })
            .await?;
        Response::ok(response)
    }

    async fn list_signal_catalog(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, ListSignalCatalogRequest>,
    ) -> ServiceResult<ListSignalCatalogResponse> {
        let req = request.to_owned_message();
        let service_name = req.service_name.trim().to_string();
        let store = self.store.clone();
        let (catalog_items, subs) = blocking(&ctx, move || {
            let items = store.all_catalog_items()?;
            let subs = store.list_subscriptions(None)?;
            Ok((items, subs))
        })
        .await?;
        let sub_map: HashMap<(String, String), SignalSubscription> = subs
            .iter()
            .map(|s| ((s.service_name.clone(), s.signal_type.clone()), s.clone()))
            .collect();

        let items = catalog_items
            .into_iter()
            .map(|item| {
                let (enabled, effective_config) = resolve_config(&item, &service_name, &sub_map);
                catalog_to_pb(item, enabled, effective_config)
            })
            .collect();
        let subscriptions = subs.into_iter().map(subscription_to_pb).collect();

        Response::ok(ListSignalCatalogResponse {
            items,
            subscriptions,
            ..Default::default()
        })
    }

    async fn set_signal_subscription(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, SetSignalSubscriptionRequest>,
    ) -> ServiceResult<SetSignalSubscriptionResponse> {
        let req = request.to_owned_message();
        let signal_type = req.signal_type.trim().to_string();
        let store_check = self.store.clone();
        let check_type = signal_type.clone();
        let exists = blocking(&ctx, move || store_check.has_signal_type(&check_type)).await?;
        if signal_type.is_empty() || !exists {
            return Err(ConnectError::new(
                ErrorCode::InvalidArgument,
                format!("unknown signal_type: {signal_type}"),
            ));
        }
        let config = req
            .config
            .into_option()
            .map(from_struct)
            .unwrap_or_else(|| JsonValue::Object(JsonMap::new()));
        let sub = SignalSubscription {
            service_name: req.service_name.trim().to_string(),
            signal_type,
            enabled: req.enabled,
            config,
            updated_at_ms: now_ms(),
        };
        let store = self.store.clone();
        let saved = blocking(&ctx, move || store.upsert_subscription(&sub)).await?;
        Response::ok(SetSignalSubscriptionResponse {
            subscription: Some(subscription_to_pb(saved)).into(),
            ..Default::default()
        })
    }

    async fn mark_signals_seen(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, MarkSignalsSeenRequest>,
    ) -> ServiceResult<MarkSignalsSeenResponse> {
        let req = request.to_owned_message();
        let service_name = non_empty(req.service_name);
        let signal_type = non_empty(req.signal_type);
        let ids = req.ids;
        let mark_all = req.mark_all;
        let store = self.store.clone();
        let updated_count = blocking(&ctx, move || {
            store.mark_seen(
                &ids,
                mark_all,
                service_name.as_deref(),
                signal_type.as_deref(),
                now_ms(),
            )
        })
        .await?;
        self.insights_cache.clear();
        Response::ok(MarkSignalsSeenResponse {
            updated_count,
            ..Default::default()
        })
    }

    async fn run_signals(
        &self,
        ctx: RequestContext,
        _request: ServiceRequest<'_, RunSignalsRequest>,
    ) -> ServiceResult<RunSignalsResponse> {
        let runner = Arc::clone(&self.runner);
        let created = blocking(&ctx, move || runner.run_once()).await?;
        self.insights_cache.clear();
        Response::ok(RunSignalsResponse {
            created_count: created as i64,
            ..Default::default()
        })
    }

    async fn create_custom_signal(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, CreateCustomSignalRequest>,
    ) -> ServiceResult<CreateCustomSignalResponse> {
        let req = request.to_owned_message();
        let severity = parse_severity(&req.severity, SignalSeverity::Medium)?;
        let spec = parse_pb_spec(req.spec.into_option())?;
        let now = now_ns();
        let def = CustomSignalDef {
            signal_type: req.signal_type.trim().to_string(),
            title: req.title.trim().to_string(),
            description: req.description.trim().to_string(),
            severity,
            remedy: req.remedy.trim().to_string(),
            enabled: req.enabled.unwrap_or(true),
            spec,
            created_at_ns: now,
            updated_at_ns: now,
        };
        let store = self.store.clone();
        let saved = blocking(&ctx, move || store.create_custom_signal(&def)).await?;
        let item = saved.to_catalog_item();
        let enabled = saved.enabled;
        Response::ok(CreateCustomSignalResponse {
            item: Some(catalog_to_pb(
                item,
                enabled,
                JsonValue::Object(JsonMap::new()),
            ))
            .into(),
            ..Default::default()
        })
    }

    async fn update_custom_signal(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, UpdateCustomSignalRequest>,
    ) -> ServiceResult<UpdateCustomSignalResponse> {
        let req = request.to_owned_message();
        let signal_type = req.signal_type.trim().to_string();
        let severity = parse_severity(&req.severity, SignalSeverity::Medium)?;
        let spec = parse_pb_spec(req.spec.into_option())?;
        let store = self.store.clone();
        let enabled_override = req.enabled;
        let title = req.title.trim().to_string();
        let description = req.description.trim().to_string();
        let remedy = req.remedy.trim().to_string();

        let (saved, _) = blocking(&ctx, move || {
            let existing = store.get_custom_signal(&signal_type)?.ok_or_else(|| {
                CustomSignalError::NotFound(format!("custom signal `{signal_type}` not found"))
            })?;
            let def = CustomSignalDef {
                signal_type,
                title,
                description,
                severity,
                remedy,
                enabled: enabled_override.unwrap_or(existing.enabled),
                spec,
                created_at_ns: existing.created_at_ns,
                updated_at_ns: now_ns(),
            };
            store.update_custom_signal(&def)
        })
        .await?;

        let item = saved.to_catalog_item();
        let enabled = saved.enabled;
        Response::ok(UpdateCustomSignalResponse {
            item: Some(catalog_to_pb(
                item,
                enabled,
                JsonValue::Object(JsonMap::new()),
            ))
            .into(),
            ..Default::default()
        })
    }

    async fn delete_custom_signal(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, DeleteCustomSignalRequest>,
    ) -> ServiceResult<DeleteCustomSignalResponse> {
        let req = request.to_owned_message();
        let signal_type = req.signal_type.trim().to_string();
        if signal_type.is_empty() {
            return Err(ConnectError::new(
                ErrorCode::InvalidArgument,
                "signal_type must not be empty",
            ));
        }
        let store = self.store.clone();
        let deleted = blocking(&ctx, move || store.delete_custom_signal(&signal_type)).await?;
        Response::ok(DeleteCustomSignalResponse {
            deleted,
            ..Default::default()
        })
    }

    async fn test_custom_signal(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, TestCustomSignalRequest>,
    ) -> ServiceResult<TestCustomSignalResponse> {
        let req = request.to_owned_message();
        let severity = parse_severity(&req.severity, SignalSeverity::Medium)?;
        let spec = parse_pb_spec(req.spec.into_option())?;
        let window_days = u32::try_from(req.window_days).unwrap_or(0);
        let title = if req.title.trim().is_empty() {
            "Custom signal preview".to_string()
        } else {
            req.title.trim().to_string()
        };
        let def = CustomSignalDef {
            signal_type: "_preview".into(),
            title,
            description: String::new(),
            severity,
            remedy: String::new(),
            enabled: true,
            spec,
            created_at_ns: 0,
            updated_at_ns: 0,
        };
        let runner = Arc::clone(&self.runner);
        let res = blocking(&ctx, move || runner.test_custom_signal(&def, window_days)).await?;
        Response::ok(TestCustomSignalResponse {
            matched_groups: res.matched_groups as i32,
            scanned_groups: res.scanned_groups as i32,
            samples: res.samples.into_iter().map(sample_to_pb).collect(),
            ..Default::default()
        })
    }
}

fn parse_severity(value: &str, default: SignalSeverity) -> Result<SignalSeverity, ConnectError> {
    if value.trim().is_empty() {
        return Ok(default);
    }
    SignalSeverity::parse(value).ok_or_else(|| {
        ConnectError::new(
            ErrorCode::InvalidArgument,
            format!("invalid severity `{value}` (expected low, medium, or high)"),
        )
    })
}

fn parse_pb_spec(spec: Option<PbCustomSignalSpec>) -> Result<CustomSignalSpec, ConnectError> {
    let Some(pb) = spec else {
        return Err(ConnectError::new(
            ErrorCode::InvalidArgument,
            "spec is required",
        ));
    };
    let scope = CustomSignalScope::parse(&pb.scope).ok_or_else(|| {
        ConnectError::new(
            ErrorCode::InvalidArgument,
            format!("invalid scope `{}` (expected span or trace)", pb.scope),
        )
    })?;
    let match_mode = if pb.match_mode.trim().is_empty() {
        MatchMode::All
    } else {
        MatchMode::parse(&pb.match_mode).ok_or_else(|| {
            ConnectError::new(
                ErrorCode::InvalidArgument,
                format!(
                    "invalid match_mode `{}` (expected all or any)",
                    pb.match_mode
                ),
            )
        })?
    };
    let filters = pb
        .filters
        .into_option()
        .map(|f| CustomSignalFilters {
            service_name: f.service_name.trim().to_string(),
            span_type: f.span_type.trim().to_string(),
            span_name_contains: f.span_name_contains.trim().to_string(),
            model_contains: f.model_contains.trim().to_string(),
        })
        .unwrap_or_default();

    let mut conditions = Vec::with_capacity(pb.conditions.len());
    for cond in pb.conditions {
        let op = ConditionOp::parse(&cond.op).ok_or_else(|| {
            ConnectError::new(
                ErrorCode::InvalidArgument,
                format!("invalid operator `{}`", cond.op),
            )
        })?;
        conditions.push(CustomCondition {
            field: cond.field.trim().to_string(),
            op,
            value: cond.value,
        });
    }

    Ok(CustomSignalSpec {
        scope,
        filters,
        match_mode,
        conditions,
    })
}

fn non_empty(value: String) -> Option<String> {
    let trimmed = value.trim();
    (!trimmed.is_empty()).then(|| trimmed.to_string())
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
            if let Some(custom_err) = error.downcast_ref::<CustomSignalError>() {
                let code = match custom_err {
                    CustomSignalError::Validation(_) => ErrorCode::InvalidArgument,
                    CustomSignalError::AlreadyExists(_) => ErrorCode::AlreadyExists,
                    CustomSignalError::NotFound(_) => ErrorCode::NotFound,
                };
                return Err(ConnectError::new(code, custom_err.to_string()));
            }
            tracing::error!(?error, "signals rpc failed");
            Err(ConnectError::new(ErrorCode::Internal, "internal error"))
        }
        Err(error) => {
            tracing::error!(?error, "signals rpc task panicked");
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

fn event_to_pb(e: SignalEvent) -> PbSignalEvent {
    PbSignalEvent {
        id: e.id,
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
        is_custom: i.is_custom,
        ..Default::default()
    }
}

fn spec_to_pb(spec: CustomSignalSpec) -> PbCustomSignalSpec {
    PbCustomSignalSpec {
        scope: spec.scope.as_str().to_string(),
        filters: Some(PbCustomSignalFilters {
            service_name: spec.filters.service_name,
            span_type: spec.filters.span_type,
            span_name_contains: spec.filters.span_name_contains,
            model_contains: spec.filters.model_contains,
            ..Default::default()
        })
        .into(),
        match_mode: spec.match_mode.as_str().to_string(),
        conditions: spec
            .conditions
            .into_iter()
            .map(|c| PbCustomCondition {
                field: c.field,
                op: c.op.as_str().to_string(),
                value: c.value,
                ..Default::default()
            })
            .collect(),
        ..Default::default()
    }
}

fn sample_to_pb(sample: CustomSignalSampleMatch) -> PbCustomSignalSampleMatch {
    PbCustomSignalSampleMatch {
        trace_id: sample.trace_id,
        service_name: sample.service_name,
        summary: sample.summary,
        why: sample.why,
        evidence_count: sample.evidence_count as i32,
        occurred_at_ns: sample.occurred_at_ns,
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
        is_custom: item.is_custom,
        spec: item.spec.map(spec_to_pb).into(),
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
