use std::sync::Arc;

use axum::{
    Extension, Json, Router,
    body::Body,
    extract::{DefaultBodyLimit, Request, State},
    http::{HeaderMap, HeaderName, HeaderValue, StatusCode, header},
    middleware,
    response::{IntoResponse, Response},
    routing::{any, get, post},
};
use bytes::Bytes;
use controlplane::{
    AuthRegistry, ControlPlaneError, PgControlPlaneStore, ProjectAccess, SERVICE_SCHEME,
    authorize_project,
};
use evals::OpenRouterJevClient;
use graph::{GraphBuilder, GraphStore};
use serde_json::{Value, json};
use signals::{SignalRunner, SignalStore};
use tower::ServiceExt;
use tower_http::cors::{AllowOrigin, Any, CorsLayer};

pub mod auth;
pub mod backfill;
pub mod eval_service;
pub mod eval_worker;
pub mod graph_service;
pub mod lease;
pub mod memory;
pub mod project_pool;
pub mod service;
pub mod shards;
pub mod trace_days;

use auth::attach_auth_context;
pub use auth::{AuthContext, Credential};
use eval_service::{EvalServer, ScoringProject};
pub use project_pool::{ProjectContext, ProjectPoolConfig, ProjectStorePool};

pub mod pb {
    pub mod messages {
        pub mod api {
            pub mod v1 {
                include!(concat!(env!("OUT_DIR"), "/buffa/api.v1.mod.rs"));
            }
        }
    }
    include!(concat!(env!("OUT_DIR"), "/connect/api.v1.mod.rs"));
    pub use messages::api::v1::*;
}

const MAX_BODY_BYTES: usize = 32 * 1024 * 1024;

pub fn router(
    trace_store: otel::Store,
    signal_store: SignalStore,
    runner: Arc<SignalRunner>,
    graph_store: GraphStore,
    graph_builder: Arc<GraphBuilder>,
) -> Router {
    router_with_options(
        trace_store,
        signal_store,
        runner,
        graph_store,
        graph_builder,
        None,
    )
}

pub fn router_with_options(
    trace_store: otel::Store,
    signal_store: SignalStore,
    runner: Arc<SignalRunner>,
    graph_store: GraphStore,
    graph_builder: Arc<GraphBuilder>,
    ingest_queue: Option<otel::IngestQueue>,
) -> Router {
    let ingest_routes = match ingest_queue {
        Some(queue) => Router::new()
            .route("/api/v1/traces", post(otel::ingest::traces_buffered))
            .route("/v1/traces", post(otel::ingest::traces_buffered))
            .route("/api/v1/metrics", post(otel::ingest::metrics_buffered))
            .route("/v1/metrics", post(otel::ingest::metrics_buffered))
            .route("/api/v1/logs", post(otel::ingest::logs_buffered))
            .route("/v1/logs", post(otel::ingest::logs_buffered))
            .layer(DefaultBodyLimit::max(MAX_BODY_BYTES))
            .with_state(queue),
        None => Router::new()
            .route("/api/v1/traces", post(otel::ingest::traces))
            .route("/v1/traces", post(otel::ingest::traces))
            .route("/api/v1/metrics", post(otel::ingest::metrics))
            .route("/v1/metrics", post(otel::ingest::metrics))
            .route("/api/v1/logs", post(otel::ingest::logs))
            .route("/v1/logs", post(otel::ingest::logs))
            .layer(DefaultBodyLimit::max(MAX_BODY_BYTES))
            .with_state(trace_store.clone()),
    };

    let rpc_service = connectrpc::Router::new()
        .add_service(Arc::new(otel::service::TraceServer::new(
            trace_store.clone(),
        )))
        .add_service(Arc::new(service::SignalServer::new(signal_store, runner)))
        .add_service(Arc::new(graph_service::GraphServer::new(
            graph_store,
            graph_builder,
        )))
        .into_axum_service();

    let health_route = Router::new()
        .route("/healthz", get(healthz_store))
        .with_state(trace_store);

    let app = Router::new()
        .merge(health_route)
        .merge(ingest_routes)
        .route_service("/api.v1.TraceService/{*method}", rpc_service.clone())
        .route_service("/api.v1.SignalService/{*method}", rpc_service.clone())
        .route_service("/api.v1.GraphService/{*method}", rpc_service);

    app.layer(CorsLayer::permissive())
}

#[derive(Clone)]
struct MultiProjectState {
    controlplane: PgControlPlaneStore,
    pool: Arc<ProjectStorePool>,
    scoring: Router,
    auth_required: bool,
}

/// Multi-tenant router. Identity and projects come from Django's Postgres.
/// Telemetry for each project lives in `<DATA_DIR>/projects/<uuid>.duckdb`.
pub fn multi_project_router(
    controlplane: PgControlPlaneStore,
    auth: AuthRegistry,
    pool: Arc<ProjectStorePool>,
    judges: Arc<OpenRouterJevClient>,
    auth_required: bool,
) -> Router {
    let state = MultiProjectState {
        controlplane,
        scoring: EvalServer::router(judges, Arc::clone(&pool)),
        pool,
        auth_required,
    };
    let forwarder = shards::Forwarder::new(state.clone());
    let owns_all = state.pool.share().is_all();

    let ingest_routes = Router::new()
        .route("/api/v1/traces", post(ingest_traces))
        .route("/v1/traces", post(ingest_traces))
        .route("/api/v1/metrics", post(ingest_metrics))
        .route("/v1/metrics", post(ingest_metrics))
        .route("/api/v1/logs", post(ingest_logs))
        .route("/v1/logs", post(ingest_logs))
        .layer(DefaultBodyLimit::max(MAX_BODY_BYTES))
        .with_state(state.clone());

    let health_route = Router::new()
        .route("/healthz", get(healthz_pool))
        .with_state(Arc::clone(&state.pool));

    let rpc_routes = Router::new()
        .route("/api.v1.TraceService/{*method}", any(dispatch_rpc))
        .route("/api.v1.SignalService/{*method}", any(dispatch_rpc))
        .route("/api.v1.GraphService/{*method}", any(dispatch_rpc))
        .route("/api.v1.EvalService/{*method}", any(dispatch_scoring))
        .with_state(state);

    let app = Router::new()
        .merge(ingest_routes)
        .merge(rpc_routes);
    let app = if owns_all {
        app
    } else {
        app.layer(middleware::from_fn_with_state(forwarder, shards::to_owner))
    };
    let app = app
        .layer(middleware::from_fn_with_state(auth, attach_auth_context))
        .merge(health_route);

    app.layer(cors_layer())
}

fn cors_layer() -> CorsLayer {
    let headers = [
        header::AUTHORIZATION,
        header::CONTENT_TYPE,
        HeaderName::from_static("x-project-id"),
        HeaderName::from_static("x-overmind-project-id"),
        HeaderName::from_static("x-api-key"),
        HeaderName::from_static("x-overmind-api-key"),
        HeaderName::from_static("connect-protocol-version"),
        HeaderName::from_static("connect-timeout-ms"),
    ];
    match std::env::var("CORS_ALLOWED_ORIGINS") {
        Ok(raw) if !raw.trim().is_empty() && raw.trim() != "*" => {
            let origins: Vec<HeaderValue> = raw
                .split(',')
                .filter_map(|origin| origin.trim().parse().ok())
                .collect();
            CorsLayer::new()
                .allow_origin(AllowOrigin::list(origins))
                .allow_methods(Any)
                .allow_headers(headers)
        }
        _ => CorsLayer::permissive(),
    }
}

fn rpc_access(path: &str) -> ProjectAccess {
    const WRITE: &[&str] = &[
        "RunSignals",
        "MarkSignalsSeen",
        "SetSignalSubscription",
        "CreateCustomSignal",
        "UpdateCustomSignal",
        "DeleteCustomSignal",
        "TestCustomSignal",
        "RebuildGraph",
        "DeleteConnectorSpans",
        "RelabelConnectorSpans",
    ];
    if WRITE.iter().any(|method| path.ends_with(method)) {
        ProjectAccess::Write
    } else {
        ProjectAccess::Read
    }
}

fn error_status(err: &ControlPlaneError) -> (StatusCode, &'static str) {
    match err {
        ControlPlaneError::InvalidArgument(_) => (StatusCode::BAD_REQUEST, "invalid_argument"),
        ControlPlaneError::Unauthorized(_) => (StatusCode::UNAUTHORIZED, "unauthenticated"),
        ControlPlaneError::Forbidden(_) => (StatusCode::FORBIDDEN, "permission_denied"),
        ControlPlaneError::NotFound(_) => (StatusCode::NOT_FOUND, "not_found"),
        ControlPlaneError::Conflict(_) => (StatusCode::CONFLICT, "already_exists"),
        ControlPlaneError::Storage(_) => (StatusCode::INTERNAL_SERVER_ERROR, "internal"),
    }
}

fn error_message(err: ControlPlaneError) -> String {
    match err {
        ControlPlaneError::Storage(inner) => {
            tracing::error!(?inner, "project resolution failed");
            "internal error".into()
        }
        other => other.to_string(),
    }
}

fn http_error(err: ControlPlaneError) -> Response {
    let (status, _) = error_status(&err);
    (status, Json(json!({ "error": error_message(err) }))).into_response()
}

fn connect_error(err: ControlPlaneError) -> Response {
    let (status, code) = error_status(&err);
    (
        status,
        Json(json!({ "code": code, "message": error_message(err) })),
    )
        .into_response()
}

async fn resolve_project_id(
    state: &MultiProjectState,
    auth: &AuthContext,
    access: ProjectAccess,
    fallback_project_id: Option<&str>,
) -> controlplane::model::Result<String> {
    if let Some(id) = &auth.resolved_project_id {
        return Ok(id.clone());
    }
    let requested = auth.requested_project_id.clone();
    match auth.principal()? {
        Some(principal) => authorize_project(
            &state.controlplane,
            principal,
            requested.as_deref(),
            fallback_project_id,
            access,
        )
        .await
        .map(|id| id.to_string()),
        None if state.auth_required => Err(ControlPlaneError::Unauthorized(
            "authentication token required".into(),
        )),
        None => {
            let Some(raw) = requested.as_deref().or(fallback_project_id) else {
                return Err(ControlPlaneError::InvalidArgument(
                    "X-Project-Id header required".into(),
                ));
            };
            let id = controlplane::normalize_uuid(raw)?;
            if !state.controlplane.project_is_active(id).await? {
                return Err(ControlPlaneError::NotFound(format!("project {id}")));
            }
            Ok(id.to_string())
        }
    }
}

fn project_id_from_otlp_json(body: &[u8]) -> Option<String> {
    let value: Value = otel::codec::decode_json(body).ok()?;
    for key in ["resourceSpans", "resourceMetrics", "resourceLogs"] {
        let Some(resources) = value.get(key).and_then(Value::as_array) else {
            continue;
        };
        for resource in resources {
            let Some(attrs) = resource
                .get("resource")
                .and_then(|item| item.get("attributes"))
                .and_then(Value::as_array)
            else {
                continue;
            };
            for attr in attrs {
                let name = attr.get("key").and_then(Value::as_str).unwrap_or("");
                if name == "overmind.project.id" || name == "overmind.project_id" {
                    return attr
                        .get("value")
                        .and_then(|item| item.get("stringValue"))
                        .and_then(Value::as_str)
                        .map(str::to_string);
                }
            }
        }
    }
    None
}

async fn resolve_project_context(
    state: &MultiProjectState,
    auth: &AuthContext,
    access: ProjectAccess,
    fallback_project_id: Option<&str>,
) -> controlplane::model::Result<Arc<ProjectContext>> {
    let project_id = resolve_project_id(state, auth, access, fallback_project_id).await?;
    state
        .pool
        .get_or_open_async(&project_id)
        .await
        .map_err(|err| {
            ControlPlaneError::Storage(
                err.context(format!("opening project database {project_id}")),
            )
        })
}

async fn ingest_traces(
    State(state): State<MultiProjectState>,
    Extension(auth): Extension<AuthContext>,
    headers: HeaderMap,
    body: Bytes,
) -> Response {
    let fallback = project_id_from_otlp_json(&body);
    let ctx =
        match resolve_project_context(&state, &auth, ProjectAccess::Ingest, fallback.as_deref())
            .await
        {
            Ok(ctx) => ctx,
            Err(err) => return http_error(err),
        };
    state.pool.note_change(&ctx.project_id);
    // Connector cursors advance only after the imported rows are durably queryable.
    if headers
        .get("x-overmind-ingest-sync")
        .is_some_and(|value| value == "true")
    {
        return otel::ingest::traces(State(ctx.trace_store.clone()), headers, body).await;
    }
    match ctx.ingest_queue.clone() {
        Some(queue) => otel::ingest::traces_buffered(State(queue), headers, body).await,
        None => otel::ingest::traces(State(ctx.trace_store.clone()), headers, body).await,
    }
}

async fn ingest_metrics(
    State(state): State<MultiProjectState>,
    Extension(auth): Extension<AuthContext>,
    headers: HeaderMap,
    body: Bytes,
) -> Response {
    let fallback = project_id_from_otlp_json(&body);
    let ctx =
        match resolve_project_context(&state, &auth, ProjectAccess::Ingest, fallback.as_deref())
            .await
        {
            Ok(ctx) => ctx,
            Err(err) => return http_error(err),
        };
    match ctx.ingest_queue.clone() {
        Some(queue) => otel::ingest::metrics_buffered(State(queue), headers, body).await,
        None => otel::ingest::metrics(State(ctx.trace_store.clone()), headers, body).await,
    }
}

async fn ingest_logs(
    State(state): State<MultiProjectState>,
    Extension(auth): Extension<AuthContext>,
    headers: HeaderMap,
    body: Bytes,
) -> Response {
    let fallback = project_id_from_otlp_json(&body);
    let ctx =
        match resolve_project_context(&state, &auth, ProjectAccess::Ingest, fallback.as_deref())
            .await
        {
            Ok(ctx) => ctx,
            Err(err) => return http_error(err),
        };
    match ctx.ingest_queue.clone() {
        Some(queue) => otel::ingest::logs_buffered(State(queue), headers, body).await,
        None => otel::ingest::logs(State(ctx.trace_store.clone()), headers, body).await,
    }
}

async fn dispatch_rpc(
    State(state): State<MultiProjectState>,
    Extension(auth): Extension<AuthContext>,
    req: Request<Body>,
) -> Response {
    let access = rpc_access(req.uri().path());
    let ctx = match resolve_project_context(&state, &auth, access, None).await {
        Ok(ctx) => ctx,
        Err(err) => return connect_error(err),
    };
    if access == ProjectAccess::Write {
        state.pool.note_change(&ctx.project_id);
    }
    match ctx.rpc_service.clone().oneshot(req).await {
        Ok(resp) => resp,
        Err(infallible) => match infallible {},
    }
}

/// Scoring spends on the platform's provider account and an import is taken as it is, so no user
/// credential reaches either.
async fn dispatch_scoring(
    State(state): State<MultiProjectState>,
    Extension(auth): Extension<AuthContext>,
    mut req: Request<Body>,
) -> Response {
    match auth.principal() {
        Ok(Some(principal)) if principal.auth_kind() == SERVICE_SCHEME => {}
        Ok(_) => {
            return connect_error(ControlPlaneError::Forbidden(
                "service token required".into(),
            ));
        }
        Err(err) => return connect_error(err),
    }
    let project_id = match resolve_project_id(&state, &auth, ProjectAccess::Read, None).await {
        Ok(id) => id,
        Err(err) => return connect_error(err),
    };
    req.extensions_mut().insert(ScoringProject(project_id));
    match state.scoring.clone().oneshot(req).await {
        Ok(resp) => resp,
        Err(infallible) => match infallible {},
    }
}

async fn healthz_store(State(store): State<otel::Store>) -> Response {
    let probe = tokio::task::spawn_blocking(move || store.check_health()).await;
    match probe {
        Ok(Ok(())) => healthz_ok(),
        Ok(Err(err)) => healthz_unhealthy(&err.to_string()),
        Err(err) => healthz_unhealthy(&format!("health probe panicked: {err}")),
    }
}

async fn healthz_pool(State(pool): State<Arc<ProjectStorePool>>) -> Response {
    let probe = tokio::task::spawn_blocking(move || pool.check_health()).await;
    match probe {
        Ok(Ok(())) => healthz_ok(),
        Ok(Err(reason)) => healthz_unhealthy(&reason),
        Err(err) => healthz_unhealthy(&format!("health probe panicked: {err}")),
    }
}

fn healthz_ok() -> Response {
    (
        StatusCode::OK,
        [(
            header::CONTENT_TYPE,
            HeaderValue::from_static("application/json"),
        )],
        r#"{"status":"ok"}"#,
    )
        .into_response()
}

fn healthz_unhealthy(reason: &str) -> Response {
    tracing::error!(%reason, "/healthz check failed");
    (
        StatusCode::SERVICE_UNAVAILABLE,
        Json(json!({ "status": "unhealthy", "error": reason })),
    )
        .into_response()
}
