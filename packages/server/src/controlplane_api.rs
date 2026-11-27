use std::sync::Arc;

use axum::{
    Json, Router,
    extract::{Path, State},
    http::{HeaderMap, StatusCode, header},
    response::{IntoResponse, Response},
    routing::{delete, get, patch, post},
};
use controlplane::{
    ApiKeyScope, ControlPlaneError, ControlPlaneStore, MemberRole, Project, ProjectApiKey,
    ProjectMember, User,
};
use serde::{Deserialize, Serialize};
use serde_json::json;

use crate::project_pool::ProjectStorePool;

#[derive(Clone)]
pub struct ControlPlaneApiState {
    pub controlplane: ControlPlaneStore,
    pub pool: Arc<ProjectStorePool>,
    pub default_project_id: String,
    pub auth_required: bool,
}

pub fn router(state: ControlPlaneApiState) -> Router {
    Router::new()
        .route("/auth/register", post(register))
        .route("/auth/login", post(login))
        .route("/auth/logout", post(logout))
        .route("/auth/me", get(me))
        .route("/projects", get(list_projects).post(create_project))
        .route(
            "/projects/{project_id}",
            patch(update_project).delete(delete_project),
        )
        .route(
            "/projects/{project_id}/members",
            get(list_members).post(add_member),
        )
        .route(
            "/projects/{project_id}/members/{user_id}",
            delete(remove_member),
        )
        .route(
            "/projects/{project_id}/api-keys",
            get(list_api_keys).post(create_api_key),
        )
        .route(
            "/projects/{project_id}/api-keys/{key_id}",
            delete(revoke_api_key),
        )
        .with_state(state)
}

pub(crate) fn extract_bearer(headers: &HeaderMap) -> Option<&str> {
    let raw = headers.get(header::AUTHORIZATION)?.to_str().ok()?.trim();
    let token = raw
        .strip_prefix("Bearer ")
        .or_else(|| raw.strip_prefix("bearer "))?
        .trim();
    (!token.is_empty()).then_some(token)
}

fn extract_session_token(headers: &HeaderMap) -> Option<&str> {
    let token = extract_bearer(headers)?;
    token.starts_with("om_sess_").then_some(token)
}

#[derive(Debug)]
struct ApiError(ControlPlaneError);

impl From<ControlPlaneError> for ApiError {
    fn from(value: ControlPlaneError) -> Self {
        Self(value)
    }
}

impl IntoResponse for ApiError {
    fn into_response(self) -> Response {
        let (status, message) = match self.0 {
            ControlPlaneError::InvalidArgument(msg) => (StatusCode::BAD_REQUEST, msg),
            ControlPlaneError::Unauthorized(msg) => (StatusCode::UNAUTHORIZED, msg),
            ControlPlaneError::Forbidden(msg) => (StatusCode::FORBIDDEN, msg),
            ControlPlaneError::NotFound(msg) => (StatusCode::NOT_FOUND, msg),
            ControlPlaneError::Conflict(msg) => (StatusCode::CONFLICT, msg),
            ControlPlaneError::Storage(err) => {
                tracing::error!(?err, "controlplane storage error");
                (
                    StatusCode::INTERNAL_SERVER_ERROR,
                    "internal storage error".to_string(),
                )
            }
        };
        (status, Json(json!({ "error": message }))).into_response()
    }
}

async fn blocking<T: Send + 'static>(
    work: impl FnOnce() -> controlplane::model::Result<T> + Send + 'static,
) -> Result<T, ApiError> {
    match tokio::task::spawn_blocking(work).await {
        Ok(res) => res.map_err(ApiError),
        Err(err) => Err(ApiError(ControlPlaneError::Storage(anyhow::anyhow!(
            "controlplane worker panicked: {err}"
        )))),
    }
}

async fn resolve_optional_user(
    state: &ControlPlaneApiState,
    headers: &HeaderMap,
) -> Result<Option<User>, ApiError> {
    let Some(token) = extract_session_token(headers).map(ToOwned::to_owned) else {
        return Ok(None);
    };
    let cp = state.controlplane.clone();
    let verified = blocking(move || cp.verify_session(&token)).await?;
    Ok(verified.map(|(_, user)| user))
}

async fn authorize_project(
    state: &ControlPlaneApiState,
    headers: &HeaderMap,
    project_id: &str,
    require_manage: bool,
) -> Result<Project, ApiError> {
    let user = resolve_optional_user(state, headers).await?;
    let cp = state.controlplane.clone();
    let pid = project_id.to_string();
    let auth_required = state.auth_required;
    blocking(move || {
        let project = cp
            .get_project(&pid)?
            .ok_or_else(|| ControlPlaneError::NotFound(format!("project {pid}")))?;
        match user {
            Some(user) => {
                let role = cp.check_membership(&project.id, &user.id)?.ok_or_else(|| {
                    ControlPlaneError::Forbidden("not a member of this project".into())
                })?;
                if require_manage && !role.can_manage() {
                    return Err(ControlPlaneError::Forbidden(
                        "owner or admin role required".into(),
                    ));
                }
            }
            None if auth_required => {
                return Err(ControlPlaneError::Unauthorized(
                    "authentication required".into(),
                ));
            }
            None => {}
        }
        Ok(project)
    })
    .await
}

// -----------------------------------------------------------------------------
// Auth endpoints
// -----------------------------------------------------------------------------

#[derive(Deserialize)]
struct RegisterRequest {
    email: String,
    password: String,
    #[serde(default)]
    display_name: String,
}

#[derive(Serialize)]
struct AuthResponse {
    user: User,
    session_token: String,
}

async fn register(
    State(state): State<ControlPlaneApiState>,
    Json(req): Json<RegisterRequest>,
) -> Result<(StatusCode, Json<AuthResponse>), ApiError> {
    let cp = state.controlplane.clone();
    let (user, session_token) = blocking(move || {
        let user = cp.register_user(&req.email, &req.password, &req.display_name)?;
        let (_, token) = cp.create_session(&user.id, None)?;
        Ok((user, token))
    })
    .await?;
    Ok((
        StatusCode::CREATED,
        Json(AuthResponse {
            user,
            session_token,
        }),
    ))
}

#[derive(Deserialize)]
struct LoginRequest {
    email: String,
    password: String,
}

async fn login(
    State(state): State<ControlPlaneApiState>,
    Json(req): Json<LoginRequest>,
) -> Result<Json<AuthResponse>, ApiError> {
    let cp = state.controlplane.clone();
    let (user, session_token) = blocking(move || {
        let user = cp.authenticate_user(&req.email, &req.password)?;
        let (_, token) = cp.create_session(&user.id, None)?;
        Ok((user, token))
    })
    .await?;
    Ok(Json(AuthResponse {
        user,
        session_token,
    }))
}

async fn logout(
    State(state): State<ControlPlaneApiState>,
    headers: HeaderMap,
) -> Result<Json<serde_json::Value>, ApiError> {
    if let Some(token) = extract_session_token(&headers).map(ToOwned::to_owned) {
        let cp = state.controlplane.clone();
        blocking(move || cp.revoke_session(&token)).await?;
    }
    Ok(Json(json!({ "ok": true })))
}

#[derive(Serialize)]
struct MeResponse {
    user: Option<User>,
    auth_required: bool,
    default_project_id: String,
}

async fn me(
    State(state): State<ControlPlaneApiState>,
    headers: HeaderMap,
) -> Result<Json<MeResponse>, ApiError> {
    let user = resolve_optional_user(&state, &headers).await?;
    Ok(Json(MeResponse {
        user,
        auth_required: state.auth_required,
        default_project_id: state.default_project_id,
    }))
}

// -----------------------------------------------------------------------------
// Projects endpoints
// -----------------------------------------------------------------------------

#[derive(Serialize)]
struct ListProjectsResponse {
    projects: Vec<Project>,
    default_project_id: String,
}

async fn list_projects(
    State(state): State<ControlPlaneApiState>,
    headers: HeaderMap,
) -> Result<Json<ListProjectsResponse>, ApiError> {
    let user = resolve_optional_user(&state, &headers).await?;
    let cp = state.controlplane.clone();
    let auth_required = state.auth_required;
    let projects = blocking(move || match user {
        Some(u) => cp.list_projects_for_user(&u.id),
        None if !auth_required => cp.list_all_projects(),
        None => Err(ControlPlaneError::Unauthorized(
            "authentication required".into(),
        )),
    })
    .await?;
    Ok(Json(ListProjectsResponse {
        projects,
        default_project_id: state.default_project_id,
    }))
}

#[derive(Deserialize)]
struct CreateProjectRequest {
    name: String,
    #[serde(default)]
    slug: Option<String>,
}

#[derive(Serialize)]
struct ProjectResponse {
    project: Project,
}

async fn create_project(
    State(state): State<ControlPlaneApiState>,
    headers: HeaderMap,
    Json(req): Json<CreateProjectRequest>,
) -> Result<(StatusCode, Json<ProjectResponse>), ApiError> {
    let user = resolve_optional_user(&state, &headers).await?;
    if state.auth_required && user.is_none() {
        return Err(ApiError(ControlPlaneError::Unauthorized(
            "authentication required".into(),
        )));
    }
    let owner_id = user.map(|u| u.id);
    let cp = state.controlplane.clone();
    let project = blocking(move || {
        cp.create_project(&req.name, req.slug.as_deref(), owner_id.as_deref())
    })
    .await?;
    Ok((StatusCode::CREATED, Json(ProjectResponse { project })))
}

#[derive(Deserialize)]
struct UpdateProjectRequest {
    name: String,
}

async fn update_project(
    State(state): State<ControlPlaneApiState>,
    Path(project_id): Path<String>,
    headers: HeaderMap,
    Json(req): Json<UpdateProjectRequest>,
) -> Result<Json<ProjectResponse>, ApiError> {
    let project = authorize_project(&state, &headers, &project_id, true).await?;
    let cp = state.controlplane.clone();
    let updated = blocking(move || cp.update_project(&project.id, &req.name)).await?;
    Ok(Json(ProjectResponse { project: updated }))
}

async fn delete_project(
    State(state): State<ControlPlaneApiState>,
    Path(project_id): Path<String>,
    headers: HeaderMap,
) -> Result<Json<serde_json::Value>, ApiError> {
    let project = authorize_project(&state, &headers, &project_id, true).await?;
    if project.id == state.default_project_id || project.slug == "default" {
        return Err(ApiError(ControlPlaneError::InvalidArgument(
            "cannot delete the default project".into(),
        )));
    }
    let cp = state.controlplane.clone();
    let pid = project.id.clone();
    blocking(move || cp.delete_project(&pid)).await?;
    if let Err(err) = state.pool.evict_and_delete(&project.id).await {
        tracing::error!(?err, project_id = %project.id, "failed to delete project duckdb files");
    }
    Ok(Json(json!({ "ok": true })))
}

// -----------------------------------------------------------------------------
// Project members endpoints
// -----------------------------------------------------------------------------

#[derive(Serialize)]
struct ListMembersResponse {
    members: Vec<ProjectMember>,
}

async fn list_members(
    State(state): State<ControlPlaneApiState>,
    Path(project_id): Path<String>,
    headers: HeaderMap,
) -> Result<Json<ListMembersResponse>, ApiError> {
    let project = authorize_project(&state, &headers, &project_id, false).await?;
    let cp = state.controlplane.clone();
    let members = blocking(move || cp.list_members(&project.id)).await?;
    Ok(Json(ListMembersResponse { members }))
}

#[derive(Deserialize)]
struct AddMemberRequest {
    email: String,
    role: String,
}

#[derive(Serialize)]
struct MemberResponse {
    member: ProjectMember,
}

async fn add_member(
    State(state): State<ControlPlaneApiState>,
    Path(project_id): Path<String>,
    headers: HeaderMap,
    Json(req): Json<AddMemberRequest>,
) -> Result<(StatusCode, Json<MemberResponse>), ApiError> {
    let project = authorize_project(&state, &headers, &project_id, true).await?;
    let role = MemberRole::parse(&req.role)?;
    let cp = state.controlplane.clone();
    let member = blocking(move || {
        let user = cp
            .get_user_by_email(&req.email)?
            .ok_or_else(|| ControlPlaneError::NotFound(format!("user {}", req.email)))?;
        cp.add_member(&project.id, &user.id, role)
    })
    .await?;
    Ok((StatusCode::CREATED, Json(MemberResponse { member })))
}

async fn remove_member(
    State(state): State<ControlPlaneApiState>,
    Path((project_id, user_id)): Path<(String, String)>,
    headers: HeaderMap,
) -> Result<Json<serde_json::Value>, ApiError> {
    let project = authorize_project(&state, &headers, &project_id, true).await?;
    let cp = state.controlplane.clone();
    blocking(move || cp.remove_member(&project.id, &user_id)).await?;
    Ok(Json(json!({ "ok": true })))
}

// -----------------------------------------------------------------------------
// Project API keys endpoints
// -----------------------------------------------------------------------------

#[derive(Serialize)]
struct ListApiKeysResponse {
    api_keys: Vec<ProjectApiKey>,
}

async fn list_api_keys(
    State(state): State<ControlPlaneApiState>,
    Path(project_id): Path<String>,
    headers: HeaderMap,
) -> Result<Json<ListApiKeysResponse>, ApiError> {
    let project = authorize_project(&state, &headers, &project_id, false).await?;
    let cp = state.controlplane.clone();
    let api_keys = blocking(move || cp.list_api_keys(&project.id)).await?;
    Ok(Json(ListApiKeysResponse { api_keys }))
}

#[derive(Deserialize)]
struct CreateApiKeyRequest {
    name: String,
    #[serde(default)]
    scopes: Option<Vec<String>>,
}

#[derive(Serialize)]
struct CreateApiKeyResponse {
    key: ProjectApiKey,
    raw_key: String,
}

async fn create_api_key(
    State(state): State<ControlPlaneApiState>,
    Path(project_id): Path<String>,
    headers: HeaderMap,
    Json(req): Json<CreateApiKeyRequest>,
) -> Result<(StatusCode, Json<CreateApiKeyResponse>), ApiError> {
    let project = authorize_project(&state, &headers, &project_id, true).await?;
    let scopes: Vec<ApiKeyScope> = match req.scopes {
        Some(raw) if !raw.is_empty() => raw
            .iter()
            .map(|s| ApiKeyScope::parse(s))
            .collect::<controlplane::model::Result<Vec<_>>>()?,
        _ => vec![ApiKeyScope::Ingest, ApiKeyScope::Read],
    };
    let cp = state.controlplane.clone();
    let created = blocking(move || cp.create_api_key(&project.id, &req.name, &scopes)).await?;
    Ok((
        StatusCode::CREATED,
        Json(CreateApiKeyResponse {
            key: created.key,
            raw_key: created.raw_key,
        }),
    ))
}

async fn revoke_api_key(
    State(state): State<ControlPlaneApiState>,
    Path((project_id, key_id)): Path<(String, String)>,
    headers: HeaderMap,
) -> Result<Json<serde_json::Value>, ApiError> {
    let project = authorize_project(&state, &headers, &project_id, true).await?;
    let cp = state.controlplane.clone();
    blocking(move || cp.revoke_api_key(&project.id, &key_id)).await?;
    Ok(Json(json!({ "ok": true })))
}
