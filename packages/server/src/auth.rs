use axum::{
    extract::{Request, State},
    http::{HeaderMap, header},
    middleware::Next,
    response::Response,
};
use controlplane::{AuthRegistry, ControlPlaneError, Principal};

pub const HEADER_PROJECT_ID: &str = "x-project-id";
const TOKEN_HEADERS: [&str; 3] = ["x-overmind-api-key", "x-api-key", "x-auth-token"];
const AUTHORIZATION_SCHEMES: [&str; 3] = ["bearer", "apikey", "token"];

#[derive(Debug, Clone)]
pub enum Credential {
    Anonymous,
    Authenticated(Principal),
    /// A token was sent but no extension accepted it.
    Rejected(String),
    /// Verification itself failed (storage error), so the request cannot be judged.
    Unavailable,
}

#[derive(Debug, Clone)]
pub struct AuthContext {
    pub credential: Credential,
    pub requested_project_id: Option<String>,
}

impl AuthContext {
    /// `Ok(None)` for anonymous callers; a sent-but-invalid token is always an error,
    /// whether or not the server requires authentication.
    pub fn principal(&self) -> Result<Option<&Principal>, ControlPlaneError> {
        match &self.credential {
            Credential::Anonymous => Ok(None),
            Credential::Authenticated(principal) => Ok(Some(principal)),
            Credential::Rejected(msg) => Err(ControlPlaneError::Unauthorized(msg.clone())),
            Credential::Unavailable => Err(ControlPlaneError::Storage(anyhow::anyhow!(
                "credential verification failed"
            ))),
        }
    }
}

fn header_str<'a>(headers: &'a HeaderMap, name: impl header::AsHeaderName) -> Option<&'a str> {
    headers
        .get(name)
        .and_then(|v| v.to_str().ok())
        .map(str::trim)
        .filter(|s| !s.is_empty())
}

/// Token headers in priority order, then `Authorization: Bearer|ApiKey|Token <token>`.
pub fn extract_token(headers: &HeaderMap) -> Option<&str> {
    if let Some(token) = TOKEN_HEADERS.iter().find_map(|name| header_str(headers, *name)) {
        return Some(token);
    }
    let (scheme, token) = header_str(headers, header::AUTHORIZATION)?.split_once(' ')?;
    let token = token.trim();
    (AUTHORIZATION_SCHEMES.contains(&scheme.to_ascii_lowercase().as_str()) && !token.is_empty())
        .then_some(token)
}

pub async fn attach_auth_context(
    State(registry): State<AuthRegistry>,
    mut req: Request,
    next: Next,
) -> Response {
    let credential = match extract_token(req.headers()).map(ToOwned::to_owned) {
        None => Credential::Anonymous,
        Some(token) => {
            match tokio::task::spawn_blocking(move || registry.authenticate_token(&token)).await {
                Ok(Ok(principal)) => Credential::Authenticated(principal),
                Ok(Err(ControlPlaneError::Storage(err))) => {
                    tracing::error!(?err, "credential verification failed");
                    Credential::Unavailable
                }
                Ok(Err(err)) => Credential::Rejected(err.to_string()),
                Err(err) => {
                    tracing::error!(?err, "credential verification task panicked");
                    Credential::Unavailable
                }
            }
        }
    };
    let requested_project_id = header_str(req.headers(), HEADER_PROJECT_ID).map(ToOwned::to_owned);
    req.extensions_mut().insert(AuthContext {
        credential,
        requested_project_id,
    });
    next.run(req).await
}
