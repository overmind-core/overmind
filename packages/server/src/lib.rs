//! The collector: it receives telemetry, keeps it, and answers what is asked about it.

use std::{path::PathBuf, sync::Arc, time::Duration};

use anyhow::Result;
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
    AuthRegistry, ControlPlaneError, Inbox, PgControlPlaneStore, ProjectAccess, SERVICE_SCHEME,
    authorize_project,
};
use evals::OpenRouterJevClient;
use otel::{
    Lake,
    service::{ProjectId, TraceServer},
};
use serde_json::{Value, json};
use tower::ServiceExt;
use tower_http::cors::{AllowOrigin, Any, CorsLayer};
use uuid::Uuid;

pub mod auth;
pub mod eval_service;
pub mod ingest;
pub mod loader;
pub mod memory;
pub mod old_files;
pub mod scorer;
pub mod service;
pub mod signaler;
pub mod trace_days;
mod worker;

use auth::attach_auth_context;
pub use auth::{AuthContext, Credential};
use eval_service::EvalServer;
use ingest::{AFTER, Intake};
use old_files::OldFiles;
use service::SignalServer;

const MAX_BODY_BYTES: usize = 32 * 1024 * 1024;
/// How long a read waits for the export that it names.
const AFTER_WAIT: Duration = Duration::from_secs(30);

/// What every request needs. Any number of collectors serve the same projects.
#[derive(Clone)]
pub struct Collector {
    pub pg: PgControlPlaneStore,
    pub lake: Lake,
    pub intake: Intake,
    pub old_files: OldFiles,
    pub auth_required: bool,
}

impl Collector {
    pub async fn open(
        pg: PgControlPlaneStore,
        lake: Lake,
        data_dir: PathBuf,
        auth_required: bool,
    ) -> Result<Self> {
        Ok(Self {
            intake: Intake::new(Inbox::new(pg.pool().clone())),
            old_files: OldFiles::open(data_dir, pg.pool().clone(), lake.clone()).await?,
            pg,
            lake,
            auth_required,
        })
    }

    pub fn router(self, auth: AuthRegistry, judges: Arc<OpenRouterJevClient>) -> Router {
        let pool = self.pg.pool().clone();
        let rpcs = connectrpc::Router::new()
            .add_service(Arc::new(TraceServer::new(self.lake.clone(), pool.clone())))
            .add_service(Arc::new(SignalServer::new(self.lake.clone(), pool.clone())))
            .into_axum_service();
        let rpcs = Router::new()
            .route("/api.v1.TraceService/{*method}", any(read))
            .route("/api.v1.SignalService/{*method}", any(read))
            .with_state((self.clone(), Router::new().fallback_service(rpcs)));
        let scoring = Router::new()
            .route("/api.v1.EvalService/{*method}", any(score))
            .with_state((self.clone(), EvalServer::router(judges, pool)));
        let exports = Router::new()
            .route("/api/v1/traces", post(traces))
            .route("/v1/traces", post(traces))
            .route("/api/v1/metrics", post(metrics))
            .route("/v1/metrics", post(metrics))
            .route("/api/v1/logs", post(logs))
            .route("/v1/logs", post(logs))
            .layer(DefaultBodyLimit::max(MAX_BODY_BYTES))
            .with_state(self.clone());
        Router::new()
            .merge(exports)
            .merge(rpcs)
            .merge(scoring)
            .layer(middleware::from_fn_with_state(auth, attach_auth_context))
            .route("/healthz", get(healthz).with_state(self))
            .layer(cors_layer())
    }

    /// The project that the request may use.
    async fn project(
        &self,
        auth: &AuthContext,
        access: ProjectAccess,
        named_in_body: Option<&str>,
    ) -> controlplane::model::Result<Uuid> {
        let requested = auth.requested_project_id.as_deref();
        match auth.principal()? {
            Some(principal) => {
                authorize_project(&self.pg, principal, requested, named_in_body, access).await
            }
            None if self.auth_required => Err(ControlPlaneError::Unauthorized(
                "authentication token required".into(),
            )),
            None => {
                let raw = requested.or(named_in_body).ok_or_else(|| {
                    ControlPlaneError::InvalidArgument("X-Project-Id header required".into())
                })?;
                let project = controlplane::normalize_uuid(raw)?;
                if !self.pg.project_is_active(project).await? {
                    return Err(ControlPlaneError::NotFound(format!("project {project}")));
                }
                Ok(project)
            }
        }
    }

    /// Waits until the store holds what the project sent up to `receipt`.
    async fn loaded(&self, project: Uuid, receipt: i64) -> Result<bool> {
        let deadline = tokio::time::Instant::now() + AFTER_WAIT;
        while !self.intake.inbox.is_loaded(project, receipt).await? {
            if tokio::time::Instant::now() >= deadline {
                return Ok(false);
            }
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
        Ok(true)
    }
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
        "DeleteConnectorSpans",
        "RelabelConnectorSpans",
    ];
    if WRITE.iter().any(|method| path.ends_with(method)) {
        ProjectAccess::Write
    } else {
        ProjectAccess::Read
    }
}

/// Whether a request has to wait for the older telemetry of its project. One that changes spans
/// waits for a move that failed too, which would bring back what it removed.
fn needs_all(path: &str, move_failed: bool) -> bool {
    const CHANGES: &[&str] = &["DeleteConnectorSpans", "RelabelConnectorSpans"];
    const COUNTS: &[&str] = &["CountConnectorSpans", "ListConnectorSpanGroups", "ListTraceIds"];
    let is_one_of = |methods: &[&str]| methods.iter().any(|method| path.ends_with(method));
    is_one_of(CHANGES) || (!move_failed && is_one_of(COUNTS))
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

async fn traces(
    State(collector): State<Collector>,
    Extension(auth): Extension<AuthContext>,
    headers: HeaderMap,
    body: Bytes,
) -> Response {
    let named = project_id_from_otlp_json(&body);
    match collector.project(&auth, ProjectAccess::Ingest, named.as_deref()).await {
        Ok(project) => collector.intake.traces(project, headers, body).await,
        Err(error) => http_error(error),
    }
}

async fn metrics(
    State(collector): State<Collector>,
    Extension(auth): Extension<AuthContext>,
    headers: HeaderMap,
    body: Bytes,
) -> Response {
    let named = project_id_from_otlp_json(&body);
    match collector.project(&auth, ProjectAccess::Ingest, named.as_deref()).await {
        Ok(project) => collector.intake.metrics(project, headers, body).await,
        Err(error) => http_error(error),
    }
}

async fn logs(
    State(collector): State<Collector>,
    Extension(auth): Extension<AuthContext>,
    headers: HeaderMap,
    body: Bytes,
) -> Response {
    let named = project_id_from_otlp_json(&body);
    match collector.project(&auth, ProjectAccess::Ingest, named.as_deref()).await {
        Ok(project) => collector.intake.logs(project, headers, body).await,
        Err(error) => http_error(error),
    }
}

/// Trace and signal RPCs.
async fn read(
    State((collector, rpcs)): State<(Collector, Router)>,
    Extension(auth): Extension<AuthContext>,
    mut req: Request<Body>,
) -> Response {
    let path = req.uri().path().to_string();
    let project = match collector.project(&auth, rpc_access(&path), None).await {
        Ok(project) => project,
        Err(error) => return connect_error(error),
    };
    let receipt = req.headers().get(AFTER).and_then(|value| value.to_str().ok()?.parse().ok());
    let ready = async {
        collector.old_files.ensure_moved(project).await?;
        let (moved, failed) = collector.old_files.is_moved(project).await?;
        if !moved && needs_all(&path, failed) {
            return Ok(Some(
                "The earlier traces of this project are being moved. Try again later.",
            ));
        }
        if let Some(receipt) = receipt
            && !collector.loaded(project, receipt).await?
        {
            return Ok(Some("The export is not stored yet. Try again."));
        }
        anyhow::Ok(None)
    };
    match ready.await {
        Ok(None) => {}
        Ok(Some(wait)) => return try_again(wait),
        Err(error) => return connect_error(ControlPlaneError::Storage(error)),
    }
    req.extensions_mut().insert(ProjectId(project));
    rpcs.oneshot(req).await.unwrap_or_else(|never| match never {})
}

/// Scoring spends on the platform's provider account, so no user credential reaches it.
async fn score(
    State((collector, scoring)): State<(Collector, Router)>,
    Extension(auth): Extension<AuthContext>,
    mut req: Request<Body>,
) -> Response {
    match auth.principal() {
        Ok(Some(principal)) if principal.auth_kind() == SERVICE_SCHEME => {}
        Ok(_) => {
            return connect_error(ControlPlaneError::Forbidden("service token required".into()));
        }
        Err(error) => return connect_error(error),
    }
    match collector.project(&auth, ProjectAccess::Read, None).await {
        Ok(project) => {
            req.extensions_mut().insert(ProjectId(project));
            scoring.oneshot(req).await.unwrap_or_else(|never| match never {})
        }
        Err(error) => connect_error(error),
    }
}

fn try_again(message: &str) -> Response {
    (
        StatusCode::SERVICE_UNAVAILABLE,
        [(header::RETRY_AFTER, HeaderValue::from_static("5"))],
        Json(json!({ "code": "unavailable", "message": message })),
    )
        .into_response()
}

async fn healthz(State(collector): State<Collector>) -> Response {
    match loader::blocking(move || collector.lake.check_health()).await {
        Ok(()) => Json(json!({ "status": "ok" })).into_response(),
        Err(error) => {
            tracing::error!(?error, "the telemetry store of this collector is broken");
            (StatusCode::SERVICE_UNAVAILABLE, Json(json!({ "status": "unhealthy" }))).into_response()
        }
    }
}
