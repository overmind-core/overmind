use std::{path::PathBuf, sync::Arc};

use axum::{
    Extension, Json, Router,
    body::Body,
    extract::{DefaultBodyLimit, Request, State},
    http::{HeaderMap, HeaderValue, StatusCode, header},
    middleware,
    response::{IntoResponse, Response},
    routing::{any, get, post},
};
use bytes::Bytes;
use controlplane::{
    AuthRegistry, ControlPlaneError, ControlPlaneStore, Principal, ProjectAccess,
    authorize_project,
};
use graph::{GraphBuilder, GraphStore};
use serde_json::json;
use signals::{SignalRunner, SignalStore};
use tower::ServiceExt;
use tower_http::{
    cors::CorsLayer,
    services::{ServeDir, ServeFile},
};

pub mod auth;
pub mod controlplane_api;
pub mod eval_worker;
pub mod graph_service;
pub mod project_pool;
pub mod service;

use auth::attach_auth_context;
pub use auth::{AuthContext, Credential};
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
        .route_service("/api.v1.TraceService/{*method}", rpc_service.clone())
        .route_service(
            "/api.v1.SignalService/{*method}",
            rpc_service.clone(),
        )
        .route_service("/api.v1.GraphService/{*method}", rpc_service.clone());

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
/// Every route sees an [`AuthContext`] built by `auth` from the request's token headers.
pub fn multi_project_router(
    controlplane: ControlPlaneStore,
    auth: AuthRegistry,
    pool: Arc<ProjectStorePool>,
    default_project_id: String,
    auth_required: bool,
    static_dir: Option<PathBuf>,
) -> Router {
    let cp_api = controlplane_api::router(controlplane_api::ControlPlaneApiState {
        controlplane: controlplane.clone(),
        auth: auth.clone(),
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
        .route("/api.v1.TraceService/{*method}", any(dispatch_rpc))
        .route(
            "/api.v1.SignalService/{*method}",
            any(dispatch_rpc),
        )
        .route("/api.v1.GraphService/{*method}", any(dispatch_rpc))
        .with_state(state);

    let app = Router::new()
        .nest("/api/controlplane", cp_api)
        .merge(ingest_routes)
        .merge(rpc_routes)
        .layer(middleware::from_fn_with_state(auth, attach_auth_context))
        .merge(health_route);

    let app = match static_dir.filter(|dir| dir.is_dir()) {
        Some(dir) => {
            let spa = ServeDir::new(&dir).fallback(ServeFile::new(dir.join("index.html")));
            app.fallback_service(spa)
        }
        None => app,
    };

    app.layer(CorsLayer::permissive())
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
    (status, Json(json!({ "code": code, "message": error_message(err) }))).into_response()
}

async fn blocking<T: Send + 'static>(
    work: impl FnOnce() -> controlplane::model::Result<T> + Send + 'static,
) -> controlplane::model::Result<T> {
    tokio::task::spawn_blocking(work).await.unwrap_or_else(|err| {
        Err(ControlPlaneError::Storage(anyhow::anyhow!(
            "controlplane task panicked: {err}"
        )))
    })
}

async fn resolve_project_id(
    state: &MultiProjectState,
    auth: &AuthContext,
    access: ProjectAccess,
) -> controlplane::model::Result<String> {
    let requested = auth.requested_project_id.clone();
    match auth.principal()? {
        // API keys resolve from the in-memory key cache alone: no SQLite on the ingest path.
        Some(principal @ Principal::ApiKey { .. }) => {
            authorize_project(&state.controlplane, principal, requested.as_deref(), access)
        }
        Some(principal) => {
            let cp = state.controlplane.clone();
            let principal = principal.clone();
            blocking(move || authorize_project(&cp, &principal, requested.as_deref(), access))
                .await
        }
        None if state.auth_required => Err(ControlPlaneError::Unauthorized(
            "authentication token required".into(),
        )),
        None => {
            let Some(raw) = requested else {
                return Ok(state.default_project_id.clone());
            };
            let ulid = controlplane::normalize_ulid(&raw)?;
            if ulid == state.default_project_id {
                return Ok(ulid);
            }
            let cp = state.controlplane.clone();
            blocking(move || {
                cp.get_project(&ulid)?
                    .map(|p| p.id)
                    .ok_or_else(|| ControlPlaneError::NotFound(format!("project {ulid}")))
            })
            .await
        }
    }
}

async fn resolve_project_context(
    state: &MultiProjectState,
    auth: &AuthContext,
    access: ProjectAccess,
) -> controlplane::model::Result<Arc<ProjectContext>> {
    let project_id = resolve_project_id(state, auth, access).await?;
    state
        .pool
        .get_or_open_async(&project_id)
        .await
        .map_err(|err| {
            ControlPlaneError::Storage(err.context(format!("opening project database {project_id}")))
        })
}

async fn ingest_traces(
    State(state): State<MultiProjectState>,
    Extension(auth): Extension<AuthContext>,
    headers: HeaderMap,
    body: Bytes,
) -> Response {
    let ctx = match resolve_project_context(&state, &auth, ProjectAccess::Ingest).await {
        Ok(ctx) => ctx,
        Err(err) => return http_error(err),
    };
    ctx.mark_ingested();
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
    let ctx = match resolve_project_context(&state, &auth, ProjectAccess::Ingest).await {
        Ok(ctx) => ctx,
        Err(err) => return http_error(err),
    };
    ctx.mark_ingested();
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
    let ctx = match resolve_project_context(&state, &auth, ProjectAccess::Ingest).await {
        Ok(ctx) => ctx,
        Err(err) => return http_error(err),
    };
    ctx.mark_ingested();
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
    let ctx = match resolve_project_context(&state, &auth, ProjectAccess::Read).await {
        Ok(ctx) => ctx,
        Err(err) => return connect_error(err),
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
