use std::sync::Arc;

use axum::{
    Extension, Json, Router,
    extract::{Path, State},
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    routing::{delete, get, patch, post},
};
use controlplane::{
    ApiKeyScope, AuthRegistry, ControlPlaneError, ControlPlaneStore, MemberRole, Principal,
    Project, ProjectAccess, ProjectApiKey, ProjectMember, User, auth::USER_SCOPES,
    authorize_project as authorize_principal,
};
use serde::{Deserialize, Serialize};
use serde_json::json;

use crate::{
    auth::{AuthContext, extract_token},
    project_pool::ProjectStorePool,
};

#[derive(Clone)]
pub struct ControlPlaneApiState {
    pub controlplane: ControlPlaneStore,
    pub auth: AuthRegistry,
    pub pool: Arc<ProjectStorePool>,
    pub default_project_id: String,
    pub auth_required: bool,
}

pub fn router(state: ControlPlaneApiState) -> Router {
    Router::new()
        .route("/auth/register", post(register))
        .route("/auth/login", post(login))
        .route("/auth/logout", post(logout))
        .route("/auth/config", get(auth_config))
        .route("/auth/me", get(me))
        .route("/auth/token", post(issue_token))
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

#[derive(Serialize)]
struct AuthConfigResponse {
    clerk_enabled: bool,
    clerk_publishable_key: String,
}

async fn auth_config() -> Json<AuthConfigResponse> {
    let clerk_publishable_key = std::env::var("CLERK_PUBLISHABLE_KEY")
        .unwrap_or_default()
        .trim()
        .to_string();
    Json(AuthConfigResponse {
        clerk_enabled: !clerk_publishable_key.is_empty(),
        clerk_publishable_key,
    })
}

fn authentication_required() -> ApiError {
    ApiError(ControlPlaneError::Unauthorized(
        "authentication required".into(),
    ))
}

async fn authorize_project(
    state: &ControlPlaneApiState,
    auth: &AuthContext,
    project_id: &str,
    access: ProjectAccess,
) -> Result<Project, ApiError> {
    let principal = auth.principal()?.cloned();
    if principal.is_none() && state.auth_required {
        return Err(authentication_required());
    }
    let cp = state.controlplane.clone();
    let pid = project_id.to_string();
    blocking(move || {
        let pid = match principal {
            Some(principal) => authorize_principal(&cp, &principal, Some(&pid), access)?,
            None => controlplane::normalize_ulid(&pid)?,
        };
        cp.get_project(&pid)?
            .ok_or_else(|| ControlPlaneError::NotFound(format!("project {pid}")))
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
    jwt_token: String,
    jwt_expires_at_ms: i64,
}

fn auth_response(
    state: &ControlPlaneApiState,
    user: User,
    session_token: String,
) -> Result<AuthResponse, ApiError> {
    let jwt = state.auth.jwt().issue_user_jwt(&user, None, None, None)?;
    Ok(AuthResponse {
        user,
        session_token,
        jwt_token: jwt.token,
        jwt_expires_at_ms: jwt.expires_at_ms,
    })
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
        Json(auth_response(&state, user, session_token)?),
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
    Ok(Json(auth_response(&state, user, session_token)?))
}

async fn logout(
    State(state): State<ControlPlaneApiState>,
    headers: HeaderMap,
) -> Result<Json<serde_json::Value>, ApiError> {
    if let Some(token) = extract_token(&headers)
        .filter(|t| t.starts_with(controlplane::auth::SESSION_TOKEN_PREFIX))
        .map(ToOwned::to_owned)
    {
        let cp = state.controlplane.clone();
        blocking(move || cp.revoke_session(&token)).await?;
    }
    Ok(Json(json!({ "ok": true })))
}

#[derive(Serialize)]
struct MeResponse {
    user: Option<User>,
    auth_kind: Option<String>,
    project_id: Option<String>,
    scopes: Vec<ApiKeyScope>,
    auth_required: bool,
    default_project_id: String,
}

async fn me(
    State(state): State<ControlPlaneApiState>,
    Extension(auth): Extension<AuthContext>,
) -> Result<Json<MeResponse>, ApiError> {
    let principal = auth.principal()?;
    Ok(Json(MeResponse {
        user: principal.and_then(Principal::user).cloned(),
        auth_kind: principal.map(|p| p.auth_kind().to_string()),
        project_id: principal
            .and_then(Principal::bound_project_id)
            .map(ToOwned::to_owned),
        scopes: principal.map(|p| p.scopes().to_vec()).unwrap_or_default(),
        auth_required: state.auth_required,
        default_project_id: state.default_project_id,
    }))
}

#[derive(Deserialize)]
struct IssueTokenRequest {
    #[serde(default)]
    email: Option<String>,
    #[serde(default)]
    password: Option<String>,
    #[serde(default)]
    project_id: Option<String>,
    #[serde(default)]
    scopes: Option<Vec<ApiKeyScope>>,
    #[serde(default)]
    ttl_ms: Option<i64>,
}

#[derive(Serialize)]
struct IssueTokenResponse {
    jwt_token: String,
    token_type: &'static str,
    expires_at_ms: i64,
    project_id: Option<String>,
    scopes: Vec<ApiKeyScope>,
}

/// Mints a user JWT, optionally bound to one project and narrowed to `scopes`. The new
/// token can never carry more scope or reach more projects than the credential behind it.
async fn issue_token(
    State(state): State<ControlPlaneApiState>,
    Extension(auth): Extension<AuthContext>,
    Json(req): Json<IssueTokenRequest>,
) -> Result<Json<IssueTokenResponse>, ApiError> {
    let caller = auth.principal()?.cloned();
    let cp = state.controlplane.clone();
    let registry = state.auth.clone();
    let response = blocking(move || {
        let caller = match (caller, req.email, req.password) {
            (Some(principal @ Principal::User { .. }), _, _) => principal,
            (Some(Principal::ApiKey { .. }), _, _) => {
                return Err(ControlPlaneError::Forbidden(
                    "api keys cannot mint user tokens".into(),
                ));
            }
            (None, Some(email), Some(password)) => Principal::User {
                user: cp.authenticate_user(&email, &password)?,
                auth_scheme: "password".into(),
                project_id: None,
                scopes: USER_SCOPES.to_vec(),
            },
            (None, _, _) => {
                return Err(ControlPlaneError::Unauthorized(
                    "a session, jwt, or email and password is required".into(),
                ));
            }
        };
        let scopes = req.scopes.unwrap_or_else(|| caller.scopes().to_vec());
        if scopes.is_empty() || !scopes.iter().all(|s| caller.has_scope(*s)) {
            return Err(ControlPlaneError::Forbidden(
                "requested scopes exceed the current credential".into(),
            ));
        }
        let project_id = match req.project_id.as_deref().or(caller.bound_project_id()) {
            Some(pid) => Some(authorize_principal(&cp, &caller, Some(pid), ProjectAccess::Read)?),
            None => None,
        };
        let Some(user) = caller.user() else {
            return Err(ControlPlaneError::Forbidden("only users can mint tokens".into()));
        };
        let jwt = registry
            .jwt()
            .issue_user_jwt(user, project_id.as_deref(), Some(&scopes), req.ttl_ms)?;
        Ok(IssueTokenResponse {
            jwt_token: jwt.token,
            token_type: "Bearer",
            expires_at_ms: jwt.expires_at_ms,
            project_id,
            scopes,
        })
    })
    .await?;
    Ok(Json(response))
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
    Extension(auth): Extension<AuthContext>,
) -> Result<Json<ListProjectsResponse>, ApiError> {
    let principal = auth.principal()?.cloned();
    if principal.is_none() && state.auth_required {
        return Err(authentication_required());
    }
    let cp = state.controlplane.clone();
    let projects = blocking(move || match principal {
        None => cp.list_all_projects(),
        Some(Principal::ApiKey { project_id, .. }) => {
            Ok(cp.get_project(&project_id)?.into_iter().collect())
        }
        Some(Principal::User {
            user,
            project_id: Some(pid),
            ..
        }) => {
            if cp.check_membership(&pid, &user.id)?.is_none() {
                return Ok(Vec::new());
            }
            Ok(cp.get_project(&pid)?.into_iter().collect())
        }
        Some(Principal::User {
            user,
            project_id: None,
            ..
        }) => cp.list_projects_for_user(&user.id),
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
    Extension(auth): Extension<AuthContext>,
    Json(req): Json<CreateProjectRequest>,
) -> Result<(StatusCode, Json<ProjectResponse>), ApiError> {
    let owner_id = match auth.principal()? {
        Some(
            principal @ Principal::User {
                user,
                project_id: None,
                ..
            },
        ) if principal.has_scope(ApiKeyScope::Admin) => Some(user.id.clone()),
        Some(_) => {
            return Err(ApiError(ControlPlaneError::Forbidden(
                "this credential cannot create projects".into(),
            )));
        }
        None if state.auth_required => return Err(authentication_required()),
        None => None,
    };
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
    Extension(auth): Extension<AuthContext>,
    Json(req): Json<UpdateProjectRequest>,
) -> Result<Json<ProjectResponse>, ApiError> {
    let project = authorize_project(&state, &auth, &project_id, ProjectAccess::Manage).await?;
    let cp = state.controlplane.clone();
    let updated = blocking(move || cp.update_project(&project.id, &req.name)).await?;
    Ok(Json(ProjectResponse { project: updated }))
}

async fn delete_project(
    State(state): State<ControlPlaneApiState>,
    Path(project_id): Path<String>,
    Extension(auth): Extension<AuthContext>,
) -> Result<Json<serde_json::Value>, ApiError> {
    if controlplane::normalize_ulid(&project_id)? == state.default_project_id {
        return Err(ApiError(ControlPlaneError::InvalidArgument(
            "cannot delete the default project".into(),
        )));
    }
    let project = authorize_project(&state, &auth, &project_id, ProjectAccess::Manage).await?;
    if project.slug == "default" {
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
    Extension(auth): Extension<AuthContext>,
) -> Result<Json<ListMembersResponse>, ApiError> {
    let project = authorize_project(&state, &auth, &project_id, ProjectAccess::Read).await?;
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
    Extension(auth): Extension<AuthContext>,
    Json(req): Json<AddMemberRequest>,
) -> Result<(StatusCode, Json<MemberResponse>), ApiError> {
    let project = authorize_project(&state, &auth, &project_id, ProjectAccess::Manage).await?;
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
    Extension(auth): Extension<AuthContext>,
) -> Result<Json<serde_json::Value>, ApiError> {
    let project = authorize_project(&state, &auth, &project_id, ProjectAccess::Manage).await?;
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
    Extension(auth): Extension<AuthContext>,
) -> Result<Json<ListApiKeysResponse>, ApiError> {
    let project = authorize_project(&state, &auth, &project_id, ProjectAccess::Read).await?;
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
    Extension(auth): Extension<AuthContext>,
    Json(req): Json<CreateApiKeyRequest>,
) -> Result<(StatusCode, Json<CreateApiKeyResponse>), ApiError> {
    let project = authorize_project(&state, &auth, &project_id, ProjectAccess::Manage).await?;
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
    Extension(auth): Extension<AuthContext>,
) -> Result<Json<serde_json::Value>, ApiError> {
    let project = authorize_project(&state, &auth, &project_id, ProjectAccess::Manage).await?;
    let cp = state.controlplane.clone();
    blocking(move || cp.revoke_api_key(&project.id, &key_id)).await?;
    Ok(Json(json!({ "ok": true })))
}
