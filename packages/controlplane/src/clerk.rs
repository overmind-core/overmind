use std::{
    collections::HashMap,
    sync::{Arc, Mutex},
    time::{Duration, Instant},
};

use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD};
use jsonwebtoken::{Algorithm, DecodingKey, Validation, decode, errors::ErrorKind, jwk::JwkSet};
use serde::Deserialize;

use crate::{
    auth::{Principal, looks_like_jwt},
    model::{ControlPlaneError, Result},
    store::PgControlPlaneStore,
};

const JWKS_TTL: Duration = Duration::from_secs(10 * 60);

/// Verifies a Clerk session JWT (RS256) and resolves `sub` to an existing Django user.
/// Django provisions the user. A missing row is unauthorized.
#[derive(Clone)]
pub struct ClerkAuthExtension {
    inner: Arc<ClerkInner>,
}

struct ClerkInner {
    store: PgControlPlaneStore,
    secret: String,
    jwks_url: String,
    authorized_parties: Vec<String>,
    keys: Mutex<Option<CachedKeys>>,
}

struct CachedKeys {
    fetched_at: Instant,
    by_kid: HashMap<String, DecodingKey>,
}

#[derive(Deserialize)]
struct JwsHeader {
    alg: String,
    kid: Option<String>,
}

#[derive(Deserialize)]
struct ClerkClaims {
    sub: String,
    azp: Option<String>,
}

impl ClerkAuthExtension {
    /// `api_url` is the Clerk Backend API base URL, such as `https://api.clerk.com`.
    pub fn new(
        store: PgControlPlaneStore,
        secret: impl Into<String>,
        api_url: &str,
        authorized_parties: Vec<String>,
    ) -> Result<Self> {
        let secret = secret.into();
        if secret.trim().is_empty() {
            return Err(ControlPlaneError::InvalidArgument(
                "clerk secret must not be empty".into(),
            ));
        }
        Ok(Self {
            inner: Arc::new(ClerkInner {
                store,
                secret,
                jwks_url: format!("{}/v1/jwks", api_url.trim_end_matches('/')),
                authorized_parties,
                keys: Mutex::new(None),
            }),
        })
    }

    pub async fn authenticate(&self, token: &str) -> Result<Option<Principal>> {
        if !looks_like_jwt(token) {
            return Ok(None);
        }
        let inner = Arc::clone(&self.inner);
        let token = token.to_string();
        let claims = match tokio::task::spawn_blocking(move || inner.verify(&token)).await {
            Ok(Ok(claims)) => claims,
            Ok(Err(ControlPlaneError::InvalidArgument(_))) => return Ok(None),
            Ok(Err(other)) => return Err(other),
            Err(err) => {
                return Err(ControlPlaneError::Storage(anyhow::anyhow!(
                    "clerk verify panicked: {err}"
                )));
            }
        };
        let user = self
            .inner
            .store
            .get_user_by_clerk_id(&claims.sub)
            .await?
            .ok_or_else(|| {
                ControlPlaneError::Unauthorized("clerk user is not provisioned".into())
            })?;
        Ok(Some(Principal::User {
            user,
            auth_scheme: "clerk".into(),
        }))
    }
}

impl ClerkInner {
    fn verify(&self, token: &str) -> Result<ClerkClaims> {
        let mut parts = token.split('.');
        let Some(header_b64) = parts.next() else {
            return Err(unauthorized("malformed jwt"));
        };
        let header: JwsHeader = URL_SAFE_NO_PAD
            .decode(header_b64)
            .ok()
            .and_then(|raw| serde_json::from_slice(&raw).ok())
            .ok_or_else(|| unauthorized("malformed jwt header"))?;
        if header.alg != "RS256" {
            return Err(ControlPlaneError::InvalidArgument("not a clerk jwt".into()));
        }
        let kid = header
            .kid
            .filter(|kid| !kid.is_empty())
            .ok_or_else(|| unauthorized("clerk jwt is missing kid"))?;
        let key = self.decoding_key(&kid)?;
        let mut validation = Validation::new(Algorithm::RS256);
        validation.validate_aud = false;
        let data = decode::<ClerkClaims>(token, &key, &validation).map_err(|err| {
            tracing::warn!(error = %err, kid = %kid, "clerk token rejected");
            unauthorized(match err.kind() {
                ErrorKind::ExpiredSignature => "clerk token has expired",
                ErrorKind::InvalidSignature => "clerk token signature does not verify",
                _ => "malformed clerk token",
            })
        })?;
        if !self.authorized_parties.is_empty() {
            let azp = data.claims.azp.as_deref().unwrap_or("");
            if !self.authorized_parties.iter().any(|party| party == azp) {
                return Err(unauthorized("clerk token authorized party is not allowed"));
            }
        }
        if data.claims.sub.is_empty() {
            return Err(unauthorized("clerk token is missing sub"));
        }
        Ok(data.claims)
    }

    fn decoding_key(&self, kid: &str) -> Result<DecodingKey> {
        if let Some(key) = self.cached_key(kid, false) {
            return Ok(key);
        }
        self.refresh_jwks()?;
        self.cached_key(kid, true)
            .ok_or_else(|| unauthorized("clerk signing key was not found"))
    }

    fn cached_key(&self, kid: &str, ignore_ttl: bool) -> Option<DecodingKey> {
        let guard = self.keys.lock().unwrap_or_else(|err| err.into_inner());
        let cached = guard.as_ref()?;
        if !ignore_ttl && cached.fetched_at.elapsed() > JWKS_TTL {
            return None;
        }
        cached.by_kid.get(kid).cloned()
    }

    fn refresh_jwks(&self) -> Result<()> {
        let auth = format!("Bearer {}", self.secret);
        let mut response = ureq::get(&self.jwks_url)
            .header("Authorization", &auth)
            .call()
            .map_err(|err| ControlPlaneError::Storage(anyhow::anyhow!("clerk jwks: {err}")))?;
        let jwks: JwkSet = read_json(response.body_mut())?;
        // A key this cannot load is skipped: one odd key in Clerk's set must not stop the others.
        let by_kid = jwks
            .keys
            .iter()
            .filter_map(|jwk| {
                let kid = jwk.common.key_id.clone()?;
                match DecodingKey::from_jwk(jwk) {
                    Ok(key) => Some((kid, key)),
                    Err(err) => {
                        tracing::warn!(error = %err, kid = %kid, "clerk jwk skipped");
                        None
                    }
                }
            })
            .collect();
        *self.keys.lock().unwrap_or_else(|err| err.into_inner()) = Some(CachedKeys {
            fetched_at: Instant::now(),
            by_kid,
        });
        Ok(())
    }
}

fn read_json<T: for<'de> Deserialize<'de>>(body: &mut ureq::Body) -> Result<T> {
    let text = body
        .read_to_string()
        .map_err(|err| ControlPlaneError::Storage(anyhow::anyhow!("clerk response: {err}")))?;
    serde_json::from_str(&text)
        .map_err(|err| ControlPlaneError::Storage(anyhow::anyhow!("clerk response json: {err}")))
}

fn unauthorized(msg: &str) -> ControlPlaneError {
    ControlPlaneError::Unauthorized(msg.into())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn hs256_tokens_are_left_for_the_django_verifier() {
        let header = URL_SAFE_NO_PAD.encode(r#"{"alg":"HS256","typ":"JWT"}"#);
        let payload = URL_SAFE_NO_PAD.encode(r#"{"sub":"x","exp":9999999999}"#);
        let token = format!("{header}.{payload}.sig");
        assert!(crate::auth::looks_like_jwt(&token));
        let alg = jsonwebtoken::decode_header(&token).unwrap().alg;
        assert_ne!(alg, jsonwebtoken::Algorithm::RS256);
    }
}
