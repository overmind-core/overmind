use std::{path::PathBuf, sync::Arc};

use axum::{
    Json, Router,
    body::Body,
    extract::{DefaultBodyLimit, Request, State},
    http::{HeaderMap, HeaderValue, StatusCode, header},
    response::{IntoResponse, Response},
    routing::{any, get, post},
};
use bytes::Bytes;
use controlplane::{ApiKeyScope, ControlPlaneError, ControlPlaneStore};
use graph::{GraphBuilder, GraphStore};
use serde_json::json;
use signals::{SignalRunner, SignalStore};
use tower::ServiceExt;
use tower_http::{
    cors::CorsLayer,
    services::{ServeDir, ServeFile},
};

pub mod controlplane_api;
pub mod eval_worker;
pub mod graph_service;
pub mod project_pool;
pub mod service;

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
const HEADER_API_KEY: &str = "x-overmind-api-key";
const HEADER_PROJECT_ID: &str = "x-project-id";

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
    static_dir: Option<PathBuf>,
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
        .add_service(Arc::new(otel::service::TraceServer::new(trace_store.clone())))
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
        .route_service("/otel.trace.v1.TraceService/{*method}", rpc_service.clone())
        .route_service(
            "/otel.signals.v1.SignalService/{*method}",
            rpc_service.clone(),
        )
        .route_service("/otel.graph.v1.GraphService/{*method}", rpc_service.clone());

    let app = match static_dir.filter(|dir| dir.is_dir()) {
        Some(dir) => {
            let spa = ServeDir::new(&dir).fallback(ServeFile::new(dir.join("index.html")));
            app.fallback_service(spa)
        }
        None => app.fallback_service(rpc_service),
    };

    app.layer(CorsLayer::permissive())
}

#[derive(Clone)]
struct MultiProjectState {
    controlplane: ControlPlaneStore,
    pool: Arc<ProjectStorePool>,
    default_project_id: String,
    auth_required: bool,
}

/// Multi-tenant router backed by SQLite controlplane (`controlplane.sqlite`) and
/// one unified DuckDB file per project (`<DATA_DIR>/projects/<ULID>.duckdb`).
pub fn multi_project_router(
    controlplane: ControlPlaneStore,
    pool: Arc<ProjectStorePool>,
    default_project_id: String,
    auth_required: bool,
    static_dir: Option<PathBuf>,
) -> Router {
    let cp_api = controlplane_api::router(controlplane_api::ControlPlaneApiState {
        controlplane: controlplane.clone(),
        pool: Arc::clone(&pool),
        default_project_id: default_project_id.clone(),
        auth_required,
    });

    let state = MultiProjectState {
        controlplane,
        pool,
        default_project_id,
        auth_required,
    };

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
        .route("/otel.trace.v1.TraceService/{*method}", any(dispatch_rpc))
        .route(
            "/otel.signals.v1.SignalService/{*method}",
            any(dispatch_rpc),
        )
        .route("/otel.graph.v1.GraphService/{*method}", any(dispatch_rpc))
        .with_state(state);

    let app = Router::new()
        .merge(health_route)
        .nest("/api/controlplane", cp_api)
        .merge(ingest_routes)
        .merge(rpc_routes);

    let app = match static_dir.filter(|dir| dir.is_dir()) {
        Some(dir) => {
            let spa = ServeDir::new(&dir).fallback(ServeFile::new(dir.join("index.html")));
            app.fallback_service(spa)
        }
        None => app,
    };

    app.layer(CorsLayer::permissive())
}

enum ResolveError {
    BadRequest(String),
    Unauthorized(String),
    Forbidden(String),
    NotFound(String),
    Internal(String),
}

impl ResolveError {
    fn into_http_response(self) -> Response {
        let (status, msg) = match self {
            Self::BadRequest(m) => (StatusCode::BAD_REQUEST, m),
            Self::Unauthorized(m) => (StatusCode::UNAUTHORIZED, m),
            Self::Forbidden(m) => (StatusCode::FORBIDDEN, m),
            Self::NotFound(m) => (StatusCode::NOT_FOUND, m),
            Self::Internal(m) => (StatusCode::INTERNAL_SERVER_ERROR, m),
        };
        (status, Json(json!({ "error": msg }))).into_response()
    }

    fn into_connect_response(self) -> Response {
        let (status, code, msg) = match self {
            Self::BadRequest(m) => (StatusCode::BAD_REQUEST, "invalid_argument", m),
            Self::Unauthorized(m) => (StatusCode::UNAUTHORIZED, "unauthenticated", m),
            Self::Forbidden(m) => (StatusCode::FORBIDDEN, "permission_denied", m),
            Self::NotFound(m) => (StatusCode::NOT_FOUND, "not_found", m),
            Self::Internal(m) => (StatusCode::INTERNAL_SERVER_ERROR, "internal", m),
        };
        (status, Json(json!({ "code": code, "message": msg }))).into_response()
    }
}

fn extract_api_key(headers: &HeaderMap) -> Option<&str> {
    if let Some(raw) = headers.get(HEADER_API_KEY).and_then(|v| v.to_str().ok()) {
        let trimmed = raw.trim();
        if !trimmed.is_empty() {
            return Some(trimmed);
        }
    }
    if let Some(bearer) = controlplane_api::extract_bearer(headers)
        && bearer.starts_with("om_live_")
    {
        return Some(bearer);
    }
    None
}

fn extract_session_token(headers: &HeaderMap) -> Option<&str> {
    let bearer = controlplane_api::extract_bearer(headers)?;
    bearer.starts_with("om_sess_").then_some(bearer)
}

fn extract_project_id_header(headers: &HeaderMap) -> Option<&str> {
    headers
        .get(HEADER_PROJECT_ID)
        .and_then(|v| v.to_str().ok())
        .map(str::trim)
        .filter(|s| !s.is_empty())
}

async fn resolve_project_id(
    state: &MultiProjectState,
    headers: &HeaderMap,
    required_scope: ApiKeyScope,
) -> Result<String, ResolveError> {
    // 1. Project API key (cached in memory: 0 SQLite queries on hot path).
    if let Some(raw_key) = extract_api_key(headers) {
        let verified = state
            .controlplane
            .verify_api_key(raw_key)
            .map_err(|err| {
                tracing::error!(?err, "api key verification failed");
                ResolveError::Internal("api key verification failed".into())
            })?
            .ok_or_else(|| ResolveError::Unauthorized("invalid or revoked api key".into()))?;
        if !verified.has_scope(required_scope) {
            return Err(ResolveError::Forbidden(format!(
                "api key missing '{}' scope",
                required_scope.as_str()
            )));
        }
        return Ok(verified.project_id);
    }

    // 2. Explicit X-Project-Id header.
    if let Some(raw_pid) = extract_project_id_header(headers) {
        let ulid = controlplane::normalize_ulid(raw_pid).map_err(|e| match e {
            ControlPlaneError::InvalidArgument(msg) => ResolveError::BadRequest(msg),
            other => ResolveError::BadRequest(other.to_string()),
        })?;

        if !state.auth_required && ulid == state.default_project_id {
            return Ok(ulid);
        }

        let cp = state.controlplane.clone();
        let auth_required = state.auth_required;
        let session_token = extract_session_token(headers).map(ToOwned::to_owned);
        let check_ulid = ulid.clone();

        tokio::task::spawn_blocking(move || -> Result<(), ResolveError> {
            let project = cp
                .get_project(&check_ulid)
                .map_err(|e| {
                    tracing::error!(?e, "project lookup failed");
                    ResolveError::Internal("project lookup failed".into())
                })?
                .ok_or_else(|| ResolveError::NotFound(format!("project {check_ulid} not found")))?;

            if auth_required {
                let token = session_token.ok_or_else(|| {
                    ResolveError::Unauthorized("authentication required".into())
                })?;
                let (_, user) = cp
                    .verify_session(&token)
                    .map_err(|e| {
                        tracing::error!(?e, "session verification failed");
                        ResolveError::Internal("session verification failed".into())
                    })?
                    .ok_or_else(|| {
                        ResolveError::Unauthorized("invalid or expired session".into())
                    })?;
                let membership = cp
                    .check_membership(&project.id, &user.id)
                    .map_err(|e| {
                        tracing::error!(?e, "membership lookup failed");
                        ResolveError::Internal("membership lookup failed".into())
                    })?;
                if membership.is_none() {
                    return Err(ResolveError::Forbidden(
                        "not a member of this project".into(),
                    ));
                }
            }
            Ok(())
        })
        .await
        .map_err(|e| {
            tracing::error!(?e, "project auth task panicked");
            ResolveError::Internal("internal error".into())
        })??;

        return Ok(ulid);
    }

    // 3. Default project fallback when auth is not required.
    if !state.auth_required {
        return Ok(state.default_project_id.clone());
    }

    Err(ResolveError::Unauthorized(
        "authentication required".into(),
    ))
}

async fn resolve_project_context(
    state: &MultiProjectState,
    headers: &HeaderMap,
    required_scope: ApiKeyScope,
) -> Result<Arc<ProjectContext>, ResolveError> {
    let project_id = resolve_project_id(state, headers, required_scope).await?;
    state
        .pool
        .get_or_open_async(&project_id)
        .await
        .map_err(|err| {
            tracing::error!(?err, %project_id, "failed to open project database");
            ResolveError::Internal("failed to open project database".into())
        })
}

async fn ingest_traces(
    State(state): State<MultiProjectState>,
    headers: HeaderMap,
    body: Bytes,
) -> Response {
    let ctx = match resolve_project_context(&state, &headers, ApiKeyScope::Ingest).await {
        Ok(ctx) => ctx,
        Err(err) => return err.into_http_response(),
    };
    ctx.mark_ingested();
    match ctx.ingest_queue.clone() {
        Some(queue) => otel::ingest::traces_buffered(State(queue), headers, body).await,
        None => otel::ingest::traces(State(ctx.trace_store.clone()), headers, body).await,
    }
}

async fn ingest_metrics(
    State(state): State<MultiProjectState>,
    headers: HeaderMap,
    body: Bytes,
) -> Response {
    let ctx = match resolve_project_context(&state, &headers, ApiKeyScope::Ingest).await {
        Ok(ctx) => ctx,
        Err(err) => return err.into_http_response(),
    };
    ctx.mark_ingested();
    match ctx.ingest_queue.clone() {
        Some(queue) => otel::ingest::metrics_buffered(State(queue), headers, body).await,
        None => otel::ingest::metrics(State(ctx.trace_store.clone()), headers, body).await,
    }
}

async fn ingest_logs(
    State(state): State<MultiProjectState>,
    headers: HeaderMap,
    body: Bytes,
) -> Response {
    let ctx = match resolve_project_context(&state, &headers, ApiKeyScope::Ingest).await {
        Ok(ctx) => ctx,
        Err(err) => return err.into_http_response(),
    };
    ctx.mark_ingested();
    match ctx.ingest_queue.clone() {
        Some(queue) => otel::ingest::logs_buffered(State(queue), headers, body).await,
        None => otel::ingest::logs(State(ctx.trace_store.clone()), headers, body).await,
    }
}

async fn dispatch_rpc(
    State(state): State<MultiProjectState>,
    req: Request<Body>,
) -> Response {
    let ctx = match resolve_project_context(&state, req.headers(), ApiKeyScope::Read).await {
        Ok(ctx) => ctx,
        Err(err) => return err.into_connect_response(),
    };
    match ctx.rpc_service.clone().oneshot(req).await {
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
