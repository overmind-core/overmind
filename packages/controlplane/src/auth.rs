use std::{
    io::Write,
    path::Path,
    sync::Arc,
    time::{SystemTime, UNIX_EPOCH},
};

use anyhow::Context;
use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD};
use serde::{Deserialize, Serialize};

use crate::{
    crypto::{constant_time_eq, generate_secret_hex, hmac_sha256},
    model::{ApiKeyScope, ControlPlaneError, Result, User, normalize_ulid},
    store::ControlPlaneStore,
};

pub const API_KEY_PREFIX: &str = "om_live_";
pub const SESSION_TOKEN_PREFIX: &str = "om_sess_";
pub const DEFAULT_JWT_TTL_MS: i64 = 7 * 24 * 60 * 60 * 1000;
pub const USER_SCOPES: [ApiKeyScope; 3] = [ApiKeyScope::Ingest, ApiKeyScope::Read, ApiKeyScope::Admin];

/// A pluggable credential verifier. `Ok(None)` means "not my token format", so the
/// registry moves on; `Err` means "my format, but invalid", which stops the chain.
pub trait AuthExtension: Send + Sync {
    fn scheme(&self) -> &'static str;
    fn authenticate(&self, token: &str) -> Result<Option<Principal>>;
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum Principal {
    User {
        user: User,
        auth_scheme: String,
        project_id: Option<String>,
        scopes: Vec<ApiKeyScope>,
    },
    ApiKey {
        key_id: String,
        project_id: String,
        scopes: Vec<ApiKeyScope>,
    },
}

impl Principal {
    pub fn scopes(&self) -> &[ApiKeyScope] {
        match self {
            Self::User { scopes, .. } | Self::ApiKey { scopes, .. } => scopes,
        }
    }

    pub fn has_scope(&self, required: ApiKeyScope) -> bool {
        let scopes = self.scopes();
        scopes.contains(&ApiKeyScope::Admin) || scopes.contains(&required)
    }

    pub fn bound_project_id(&self) -> Option<&str> {
        match self {
            Self::User { project_id, .. } => project_id.as_deref(),
            Self::ApiKey { project_id, .. } => Some(project_id),
        }
    }

    pub fn user(&self) -> Option<&User> {
        match self {
            Self::User { user, .. } => Some(user),
            Self::ApiKey { .. } => None,
        }
    }

    pub fn auth_kind(&self) -> &str {
        match self {
            Self::User { auth_scheme, .. } => auth_scheme,
            Self::ApiKey { .. } => "api_key",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ProjectAccess {
    Ingest,
    Read,
    Manage,
}

impl ProjectAccess {
    pub fn required_scope(self) -> ApiKeyScope {
        match self {
            Self::Ingest => ApiKeyScope::Ingest,
            Self::Read => ApiKeyScope::Read,
            Self::Manage => ApiKeyScope::Admin,
        }
    }
}

/// Resolves which project `principal` is acting on and checks that it may do so with
/// `access`. API keys never touch SQLite here, so the ingest hot path stays cache-only.
pub fn authorize_project(
    store: &ControlPlaneStore,
    principal: &Principal,
    requested_project_id: Option<&str>,
    access: ProjectAccess,
) -> Result<String> {
    let required = access.required_scope();
    if !principal.has_scope(required) {
        return Err(ControlPlaneError::Forbidden(format!(
            "credential missing '{}' scope",
            required.as_str()
        )));
    }
    let requested = requested_project_id.map(normalize_ulid).transpose()?;

    match principal {
        Principal::ApiKey { project_id, .. } => match requested {
            Some(req) if req != *project_id => Err(ControlPlaneError::Forbidden(
                "api key does not belong to requested project".into(),
            )),
            _ => Ok(project_id.clone()),
        },
        Principal::User {
            user,
            project_id: bound,
            ..
        } => {
            let target = match (requested, bound) {
                (Some(req), _) => req,
                (None, Some(bound)) => bound.clone(),
                (None, None) => {
                    let mut projects = store.list_projects_for_user(&user.id)?;
                    if projects.len() != 1 {
                        return Err(ControlPlaneError::InvalidArgument(
                            "X-Project-Id header required when user does not belong to exactly one project"
                                .into(),
                        ));
                    }
                    projects.remove(0).id
                }
            };
            if bound.as_ref().is_some_and(|b| *b != target) {
                return Err(ControlPlaneError::Forbidden(
                    "token is bound to a different project".into(),
                ));
            }
            let role = store
                .check_membership(&target, &user.id)?
                .ok_or_else(|| ControlPlaneError::Forbidden("not a member of this project".into()))?;
            if access == ProjectAccess::Manage && !role.can_manage() {
                return Err(ControlPlaneError::Forbidden(
                    "owner or admin role required".into(),
                ));
            }
            Ok(target)
        }
    }
}

// -----------------------------------------------------------------------------
// API keys and sessions
// -----------------------------------------------------------------------------

pub struct ApiKeyAuthExtension {
    store: ControlPlaneStore,
}

impl ApiKeyAuthExtension {
    pub fn new(store: ControlPlaneStore) -> Self {
        Self { store }
    }
}

impl AuthExtension for ApiKeyAuthExtension {
    fn scheme(&self) -> &'static str {
        "api_key"
    }

    fn authenticate(&self, token: &str) -> Result<Option<Principal>> {
        if !token.starts_with(API_KEY_PREFIX) {
            return Ok(None);
        }
        let verified = self
            .store
            .verify_api_key(token)?
            .ok_or_else(|| ControlPlaneError::Unauthorized("invalid or revoked api key".into()))?;
        Ok(Some(Principal::ApiKey {
            key_id: verified.key_id,
            project_id: verified.project_id,
            scopes: verified.scopes,
        }))
    }
}

pub struct SessionAuthExtension {
    store: ControlPlaneStore,
}

impl SessionAuthExtension {
    pub fn new(store: ControlPlaneStore) -> Self {
        Self { store }
    }
}

impl AuthExtension for SessionAuthExtension {
    fn scheme(&self) -> &'static str {
        "session"
    }

    fn authenticate(&self, token: &str) -> Result<Option<Principal>> {
        if !token.starts_with(SESSION_TOKEN_PREFIX) {
            return Ok(None);
        }
        let (_, user) = self.store.verify_session(token)?.ok_or_else(|| {
            ControlPlaneError::Unauthorized("invalid, expired or revoked session".into())
        })?;
        Ok(Some(Principal::User {
            user,
            auth_scheme: "session".into(),
            project_id: None,
            scopes: USER_SCOPES.to_vec(),
        }))
    }
}

// -----------------------------------------------------------------------------
// HS256 JWTs (RFC 7515 compact JWS, RFC 7519 claims)
// -----------------------------------------------------------------------------

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct JwtClaims {
    pub sub: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub email: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub name: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub project_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub scopes: Option<Vec<ApiKeyScope>>,
    pub iat: i64,
    pub exp: i64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct IssuedJwt {
    pub token: String,
    pub expires_at_ms: i64,
}

#[derive(Deserialize)]
struct JwsHeader {
    alg: String,
}

const JWS_HEADER_JSON: &str = r#"{"alg":"HS256","typ":"JWT"}"#;

pub fn looks_like_jwt(token: &str) -> bool {
    token.starts_with("eyJ") && token.split('.').count() == 3
}

fn unauthorized(msg: &str) -> ControlPlaneError {
    ControlPlaneError::Unauthorized(msg.into())
}

fn now_secs() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0)
}

pub struct JwtAuthExtension {
    store: ControlPlaneStore,
    secret: Vec<u8>,
}

impl JwtAuthExtension {
    pub fn new(store: ControlPlaneStore, secret: impl Into<Vec<u8>>) -> Result<Self> {
        let secret = secret.into();
        if secret.is_empty() {
            return Err(ControlPlaneError::InvalidArgument(
                "jwt secret must not be empty".into(),
            ));
        }
        Ok(Self { store, secret })
    }

    pub fn sign(&self, claims: &JwtClaims) -> Result<String> {
        let payload = serde_json::to_vec(claims)
            .map_err(|e| ControlPlaneError::Storage(anyhow::anyhow!("encoding jwt claims: {e}")))?;
        let signing_input = format!(
            "{}.{}",
            URL_SAFE_NO_PAD.encode(JWS_HEADER_JSON),
            URL_SAFE_NO_PAD.encode(payload)
        );
        let signature = hmac_sha256(&self.secret, signing_input.as_bytes());
        Ok(format!("{signing_input}.{}", URL_SAFE_NO_PAD.encode(signature)))
    }

    /// Checks the signature and expiry. Does not consult the store.
    pub fn verify(&self, token: &str) -> Result<JwtClaims> {
        let mut parts = token.split('.');
        let (Some(header_b64), Some(payload_b64), Some(sig_b64), None) =
            (parts.next(), parts.next(), parts.next(), parts.next())
        else {
            return Err(unauthorized("malformed jwt"));
        };
        let header: JwsHeader = URL_SAFE_NO_PAD
            .decode(header_b64)
            .ok()
            .and_then(|raw| serde_json::from_slice(&raw).ok())
            .ok_or_else(|| unauthorized("malformed jwt header"))?;
        if header.alg != "HS256" {
            return Err(unauthorized("unsupported jwt algorithm"));
        }
        let signature = URL_SAFE_NO_PAD
            .decode(sig_b64)
            .map_err(|_| unauthorized("malformed jwt signature"))?;
        let signing_input_len = header_b64.len() + 1 + payload_b64.len();
        let expected = hmac_sha256(&self.secret, &token.as_bytes()[..signing_input_len]);
        if !constant_time_eq(&signature, &expected) {
            return Err(unauthorized("invalid jwt signature"));
        }
        let claims: JwtClaims = URL_SAFE_NO_PAD
            .decode(payload_b64)
            .ok()
            .and_then(|raw| serde_json::from_slice(&raw).ok())
            .ok_or_else(|| unauthorized("malformed jwt claims"))?;
        if claims.exp <= now_secs() {
            return Err(unauthorized("jwt expired"));
        }
        Ok(claims)
    }

    pub fn issue_user_jwt(
        &self,
        user: &User,
        project_id: Option<&str>,
        scopes: Option<&[ApiKeyScope]>,
        ttl_ms: Option<i64>,
    ) -> Result<IssuedJwt> {
        let project_id = project_id.map(normalize_ulid).transpose()?;
        let ttl_secs = (ttl_ms.unwrap_or(DEFAULT_JWT_TTL_MS) / 1000).max(60);
        let iat = now_secs();
        let exp = iat + ttl_secs;
        let token = self.sign(&JwtClaims {
            sub: user.id.clone(),
            email: Some(user.email.clone()),
            name: Some(user.display_name.clone()),
            project_id,
            scopes: scopes.map(<[ApiKeyScope]>::to_vec),
            iat,
            exp,
        })?;
        Ok(IssuedJwt {
            token,
            expires_at_ms: exp * 1000,
        })
    }
}

impl AuthExtension for JwtAuthExtension {
    fn scheme(&self) -> &'static str {
        "jwt"
    }

    fn authenticate(&self, token: &str) -> Result<Option<Principal>> {
        if !looks_like_jwt(token) {
            return Ok(None);
        }
        let claims = self.verify(token)?;
        let user = match self.store.get_user(&claims.sub) {
            Ok(user) => user,
            Err(ControlPlaneError::InvalidArgument(_)) => None,
            Err(other) => return Err(other),
        }
        .filter(|u| u.disabled_at_ms.is_none())
        .ok_or_else(|| unauthorized("jwt subject is not an active user"))?;
        let project_id = claims
            .project_id
            .as_deref()
            .map(normalize_ulid)
            .transpose()
            .map_err(|_| unauthorized("invalid jwt project_id claim"))?;
        Ok(Some(Principal::User {
            user,
            auth_scheme: "jwt".into(),
            project_id,
            scopes: claims.scopes.unwrap_or_else(|| USER_SCOPES.to_vec()),
        }))
    }
}

// -----------------------------------------------------------------------------
// Registry
// -----------------------------------------------------------------------------

#[derive(Clone)]
pub struct AuthRegistry {
    extensions: Vec<Arc<dyn AuthExtension>>,
    jwt: Arc<JwtAuthExtension>,
}

impl AuthRegistry {
    /// Registers API key, JWT and session extensions, in that order.
    pub fn new(store: ControlPlaneStore, jwt_secret: impl Into<Vec<u8>>) -> Result<Self> {
        let jwt = Arc::new(JwtAuthExtension::new(store.clone(), jwt_secret)?);
        Ok(Self {
            extensions: vec![
                Arc::new(ApiKeyAuthExtension::new(store.clone())),
                jwt.clone(),
                Arc::new(SessionAuthExtension::new(store)),
            ],
            jwt,
        })
    }

    pub fn register(&mut self, ext: Arc<dyn AuthExtension>) {
        self.extensions.push(ext);
    }

    pub fn with_extension(mut self, ext: Arc<dyn AuthExtension>) -> Self {
        self.register(ext);
        self
    }

    /// Inserts an extension ahead of the local HS256 JWT verifier. Clerk session
    /// tokens are also `eyJ…` JWTs; the local verifier rejects any non-HS256
    /// algorithm and would stop the chain before a later extension ran.
    pub fn with_extension_before_jwt(mut self, ext: Arc<dyn AuthExtension>) -> Self {
        let index = self
            .extensions
            .iter()
            .position(|item| item.scheme() == "jwt")
            .unwrap_or(self.extensions.len());
        self.extensions.insert(index, ext);
        self
    }

    pub fn jwt(&self) -> &JwtAuthExtension {
        &self.jwt
    }

    pub fn authenticate_token(&self, raw_token: &str) -> Result<Principal> {
        let token = raw_token.trim();
        for ext in &self.extensions {
            if let Some(principal) = ext.authenticate(token)? {
                return Ok(principal);
            }
        }
        Err(unauthorized("unrecognized auth token format"))
    }
}

/// Reads the HS256 secret at `path`, creating it (mode 0600) with 32 random bytes on
/// first use so JWTs survive restarts without a configured `JWT_SECRET`.
pub fn load_or_create_jwt_secret(path: &Path) -> Result<Vec<u8>> {
    if let Ok(existing) = std::fs::read_to_string(path) {
        let trimmed = existing.trim();
        if !trimmed.is_empty() {
            return Ok(trimmed.as_bytes().to_vec());
        }
    }
    if let Some(parent) = path.parent()
        && !parent.as_os_str().is_empty()
    {
        std::fs::create_dir_all(parent)
            .with_context(|| format!("creating jwt secret directory {parent:?}"))?;
    }
    let secret = generate_secret_hex();
    let mut options = std::fs::OpenOptions::new();
    options.write(true).create(true).truncate(true);
    #[cfg(unix)]
    std::os::unix::fs::OpenOptionsExt::mode(&mut options, 0o600);
    let mut file = options
        .open(path)
        .with_context(|| format!("creating jwt secret at {path:?}"))?;
    file.write_all(secret.as_bytes())
        .with_context(|| format!("writing jwt secret at {path:?}"))?;
    Ok(secret.into_bytes())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::model::MemberRole;

    struct StaticTokenExtension {
        principal: Principal,
    }

    impl AuthExtension for StaticTokenExtension {
        fn scheme(&self) -> &'static str {
            "static"
        }

        fn authenticate(&self, token: &str) -> Result<Option<Principal>> {
            Ok((token == "static-test-token").then(|| self.principal.clone()))
        }
    }

    fn setup() -> (ControlPlaneStore, AuthRegistry, User, User) {
        let store = ControlPlaneStore::in_memory().unwrap();
        let registry = AuthRegistry::new(store.clone(), b"unit-test-secret".to_vec()).unwrap();
        let alice = store.register_user("alice@tenant-a.dev", "password-a-123", "Alice").unwrap();
        let bob = store.register_user("bob@tenant-b.dev", "password-b-123", "Bob").unwrap();
        (store, registry, alice, bob)
    }

    #[test]
    fn hmac_sha256_matches_rfc4231_test_case_2() {
        let mac = hmac_sha256(b"Jefe", b"what do ya want for nothing?");
        assert_eq!(
            hex::encode(mac),
            "5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843"
        );
    }

    #[test]
    fn registry_dispatches_every_extension_through_one_interface() {
        let (store, registry, alice, _) = setup();
        let proj = store.create_project("Alpha", None, Some(&alice.id)).unwrap();
        let key = store.create_api_key(&proj.id, "ingest", &[ApiKeyScope::Ingest]).unwrap();
        let (_, session) = store.create_session(&alice.id, None).unwrap();
        let jwt = registry.jwt().issue_user_jwt(&alice, None, None, None).unwrap();

        match registry.authenticate_token(&key.raw_key).unwrap() {
            Principal::ApiKey { project_id, scopes, .. } => {
                assert_eq!(project_id, proj.id);
                assert_eq!(scopes, vec![ApiKeyScope::Ingest]);
            }
            other => panic!("expected api key principal, got {other:?}"),
        }
        let from_session = registry.authenticate_token(&session).unwrap();
        assert_eq!(from_session.auth_kind(), "session");
        assert_eq!(from_session.user().unwrap().id, alice.id);
        let from_jwt = registry.authenticate_token(&jwt.token).unwrap();
        assert_eq!(from_jwt.auth_kind(), "jwt");
        assert_eq!(from_jwt.user().unwrap().id, alice.id);
        assert!(from_jwt.has_scope(ApiKeyScope::Admin));

        assert!(matches!(
            registry.authenticate_token("static-test-token"),
            Err(ControlPlaneError::Unauthorized(_))
        ));
        let custom = Principal::ApiKey {
            key_id: "custom".into(),
            project_id: proj.id.clone(),
            scopes: vec![ApiKeyScope::Read],
        };
        let registry = registry.with_extension(Arc::new(StaticTokenExtension {
            principal: custom.clone(),
        }));
        assert_eq!(registry.authenticate_token("static-test-token").unwrap(), custom);
    }

    #[test]
    fn recognised_but_invalid_tokens_are_unauthorized() {
        let (store, registry, alice, _) = setup();
        let proj = store.create_project("Alpha", None, Some(&alice.id)).unwrap();
        let key = store.create_api_key(&proj.id, "k", &[ApiKeyScope::Ingest]).unwrap();
        store.revoke_api_key(&proj.id, &key.key.id).unwrap();
        let (_, session) = store.create_session(&alice.id, None).unwrap();
        store.revoke_session(&session).unwrap();

        for token in [key.raw_key.as_str(), session.as_str(), "om_live_nope", "eyJ.a.b"] {
            assert!(
                matches!(registry.authenticate_token(token), Err(ControlPlaneError::Unauthorized(_))),
                "{token} must be rejected"
            );
        }
    }

    #[test]
    fn jwt_rejects_tampering_expiry_foreign_secrets_and_alg_none() {
        let (store, registry, alice, bob) = setup();
        let jwt = registry.jwt();
        let token = jwt.issue_user_jwt(&alice, None, None, None).unwrap().token;
        assert_eq!(jwt.verify(&token).unwrap().sub, alice.id);

        // Swap Alice's claims for Bob's while keeping Alice's signature.
        let bob_token = jwt.issue_user_jwt(&bob, None, None, None).unwrap().token;
        let alice_parts: Vec<&str> = token.split('.').collect();
        let bob_parts: Vec<&str> = bob_token.split('.').collect();
        let forged = format!("{}.{}.{}", alice_parts[0], bob_parts[1], alice_parts[2]);
        assert!(matches!(registry.authenticate_token(&forged), Err(ControlPlaneError::Unauthorized(_))));

        let other = JwtAuthExtension::new(store.clone(), b"another-secret".to_vec()).unwrap();
        let foreign = other.issue_user_jwt(&alice, None, None, None).unwrap().token;
        assert!(matches!(registry.authenticate_token(&foreign), Err(ControlPlaneError::Unauthorized(_))));

        let expired = jwt
            .sign(&JwtClaims {
                sub: alice.id.clone(),
                email: None,
                name: None,
                project_id: None,
                scopes: None,
                iat: now_secs() - 120,
                exp: now_secs() - 60,
            })
            .unwrap();
        assert!(matches!(registry.authenticate_token(&expired), Err(ControlPlaneError::Unauthorized(_))));

        let none_header = URL_SAFE_NO_PAD.encode(r#"{"alg":"none","typ":"JWT"}"#);
        let unsigned = format!("{none_header}.{}.", alice_parts[1]);
        assert!(matches!(registry.authenticate_token(&unsigned), Err(ControlPlaneError::Unauthorized(_))));
    }

    #[test]
    fn jwt_carries_project_and_scope_claims() {
        let (store, registry, alice, _) = setup();
        let proj = store.create_project("Alpha", None, Some(&alice.id)).unwrap();
        let token = registry
            .jwt()
            .issue_user_jwt(&alice, Some(&proj.id.to_ascii_lowercase()), Some(&[ApiKeyScope::Read]), None)
            .unwrap()
            .token;
        let principal = registry.authenticate_token(&token).unwrap();
        assert_eq!(principal.bound_project_id(), Some(proj.id.as_str()));
        assert!(principal.has_scope(ApiKeyScope::Read));
        assert!(!principal.has_scope(ApiKeyScope::Ingest));
    }

    #[test]
    fn authorize_project_enforces_tenant_scope_and_binding() {
        let (store, registry, alice, bob) = setup();
        let proj_a = store.create_project("Alpha", None, Some(&alice.id)).unwrap();
        let proj_a2 = store.create_project("Alpha Two", None, Some(&alice.id)).unwrap();
        let proj_b = store.create_project("Beta", None, Some(&bob.id)).unwrap();
        let alice_jwt = registry.jwt().issue_user_jwt(&alice, None, None, None).unwrap().token;
        let alice = registry.authenticate_token(&alice_jwt).unwrap();

        assert_eq!(
            authorize_project(&store, &alice, Some(&proj_a.id), ProjectAccess::Manage).unwrap(),
            proj_a.id
        );
        assert!(matches!(
            authorize_project(&store, &alice, Some(&proj_b.id), ProjectAccess::Read),
            Err(ControlPlaneError::Forbidden(_))
        ));
        assert!(matches!(
            authorize_project(&store, &alice, None, ProjectAccess::Ingest),
            Err(ControlPlaneError::InvalidArgument(_))
        ));

        let key_b = store.create_api_key(&proj_b.id, "read", &[ApiKeyScope::Read]).unwrap();
        let key_b = registry.authenticate_token(&key_b.raw_key).unwrap();
        assert_eq!(authorize_project(&store, &key_b, None, ProjectAccess::Read).unwrap(), proj_b.id);
        assert!(matches!(
            authorize_project(&store, &key_b, None, ProjectAccess::Ingest),
            Err(ControlPlaneError::Forbidden(_))
        ));
        assert!(matches!(
            authorize_project(&store, &key_b, Some(&proj_a.id), ProjectAccess::Read),
            Err(ControlPlaneError::Forbidden(_))
        ));

        let bound = registry
            .jwt()
            .issue_user_jwt(registry.authenticate_token(&alice_jwt).unwrap().user().unwrap(), Some(&proj_a.id), None, None)
            .unwrap()
            .token;
        let bound = registry.authenticate_token(&bound).unwrap();
        assert_eq!(authorize_project(&store, &bound, None, ProjectAccess::Ingest).unwrap(), proj_a.id);
        assert!(matches!(
            authorize_project(&store, &bound, Some(&proj_a2.id), ProjectAccess::Read),
            Err(ControlPlaneError::Forbidden(_))
        ));

        store.add_member(&proj_b.id, &alice.user().unwrap().id, MemberRole::Viewer).unwrap();
        assert!(authorize_project(&store, &alice, Some(&proj_b.id), ProjectAccess::Read).is_ok());
        assert!(matches!(
            authorize_project(&store, &alice, Some(&proj_b.id), ProjectAccess::Manage),
            Err(ControlPlaneError::Forbidden(_))
        ));
    }

    #[test]
    fn users_see_only_their_own_projects_never_system_or_other_tenants() {
        let (store, _, alice, bob) = setup();
        let system = store.ensure_default_project().unwrap();
        let proj_a = store.create_project("Alpha", None, Some(&alice.id)).unwrap();
        let proj_b = store.create_project("Beta", None, Some(&bob.id)).unwrap();

        let ids = |user: &User| -> Vec<String> {
            store.list_projects_for_user(&user.id).unwrap().into_iter().map(|p| p.id).collect()
        };
        assert_eq!(ids(&alice), vec![proj_a.id.clone()]);
        assert_eq!(ids(&bob), vec![proj_b.id.clone()]);
        assert_eq!(store.check_membership(&system.id, &alice.id).unwrap(), None);
        assert_eq!(store.check_membership(&proj_b.id, &alice.id).unwrap(), None);
        assert_eq!(store.check_membership(&proj_a.id, &alice.id).unwrap(), Some(MemberRole::Owner));
    }

    #[test]
    fn jwt_secret_file_is_created_once_and_reused() {
        let path = std::env::temp_dir().join(format!("om_jwt_secret_{}", crate::new_ulid()));
        let first = load_or_create_jwt_secret(&path).unwrap();
        assert_eq!(first.len(), 64);
        assert_eq!(load_or_create_jwt_secret(&path).unwrap(), first);
        let _ = std::fs::remove_file(&path);
    }
}
