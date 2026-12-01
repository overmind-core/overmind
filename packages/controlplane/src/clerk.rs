use std::{
    collections::HashMap,
    sync::Mutex,
    time::{Duration, Instant},
};

use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD};
use jsonwebtoken::{Algorithm, DecodingKey, Validation, decode};
use serde::Deserialize;

use crate::{
    auth::{AuthExtension, Principal, USER_SCOPES, looks_like_jwt},
    model::{ControlPlaneError, Result, User},
    store::ControlPlaneStore,
};

const JWKS_URL: &str = "https://api.clerk.com/v1/jwks";
const JWKS_TTL: Duration = Duration::from_secs(10 * 60);

/// Verifies a Clerk session JWT (RS256) and links or creates the local user by email.
pub struct ClerkAuthExtension {
    store: ControlPlaneStore,
    secret: String,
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

#[derive(Deserialize)]
struct Jwks {
    keys: Vec<Jwk>,
}

#[derive(Deserialize)]
struct Jwk {
    kid: String,
    n: String,
    e: String,
}

#[derive(Deserialize)]
struct ClerkUser {
    first_name: Option<String>,
    last_name: Option<String>,
    email_addresses: Vec<ClerkEmail>,
}

#[derive(Deserialize)]
struct ClerkEmail {
    email_address: String,
}

impl ClerkAuthExtension {
    pub fn new(
        store: ControlPlaneStore,
        secret: impl Into<String>,
        authorized_parties: Vec<String>,
    ) -> Result<Self> {
        let secret = secret.into();
        if secret.trim().is_empty() {
            return Err(ControlPlaneError::InvalidArgument(
                "clerk secret must not be empty".into(),
            ));
        }
        Ok(Self {
            store,
            secret,
            authorized_parties,
            keys: Mutex::new(None),
        })
    }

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
        let data = decode::<ClerkClaims>(token, &key, &validation)
            .map_err(|_| unauthorized("invalid clerk token"))?;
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
        let mut response = ureq::get(JWKS_URL)
            .header("Authorization", &auth)
            .call()
            .map_err(|err| ControlPlaneError::Storage(anyhow::anyhow!("clerk jwks: {err}")))?;
        let jwks: Jwks = read_json(response.body_mut())?;
        let mut by_kid = HashMap::new();
        for key in jwks.keys {
            let decoding = DecodingKey::from_rsa_components(&key.n, &key.e).map_err(|err| {
                ControlPlaneError::Storage(anyhow::anyhow!("clerk jwk {}: {err}", key.kid))
            })?;
            by_kid.insert(key.kid, decoding);
        }
        *self.keys.lock().unwrap_or_else(|err| err.into_inner()) = Some(CachedKeys {
            fetched_at: Instant::now(),
            by_kid,
        });
        Ok(())
    }

    fn profile(&self, clerk_user_id: &str) -> Result<(String, String)> {
        let auth = format!("Bearer {}", self.secret);
        let url = format!("https://api.clerk.com/v1/users/{clerk_user_id}");
        let mut response = ureq::get(&url)
            .header("Authorization", &auth)
            .call()
            .map_err(|err| ControlPlaneError::Storage(anyhow::anyhow!("clerk user lookup: {err}")))?;
        let user: ClerkUser = read_json(response.body_mut())?;
        let email = user
            .email_addresses
            .into_iter()
            .map(|item| item.email_address)
            .find(|email| !email.trim().is_empty())
            .ok_or_else(|| unauthorized("clerk account has no email address"))?;
        let display_name = format!(
            "{} {}",
            user.first_name.unwrap_or_default(),
            user.last_name.unwrap_or_default()
        )
        .trim()
        .to_string();
        Ok((email, display_name))
    }

    fn local_user(&self, clerk_user_id: &str) -> Result<User> {
        if let Some(user) = self.store.get_user_by_clerk_id(clerk_user_id)? {
            if user.disabled_at_ms.is_some() {
                return Err(unauthorized("user inactive or deleted"));
            }
            return Ok(user);
        }
        let (email, display_name) = self.profile(clerk_user_id)?;
        if let Some(user) = self.store.get_user_by_email(&email)? {
            if user.disabled_at_ms.is_some() {
                return Err(unauthorized("user inactive or deleted"));
            }
            self.store.link_clerk_user(&user.id, clerk_user_id)?;
            return Ok(user);
        }
        self.store
            .create_clerk_user(&email, &display_name, clerk_user_id)
    }
}

impl AuthExtension for ClerkAuthExtension {
    fn scheme(&self) -> &'static str {
        "clerk"
    }

    fn authenticate(&self, token: &str) -> Result<Option<Principal>> {
        if !looks_like_jwt(token) {
            return Ok(None);
        }
        match self.verify(token) {
            Err(ControlPlaneError::InvalidArgument(_)) => Ok(None),
            Err(other) => Err(other),
            Ok(claims) => {
                let user = self.local_user(&claims.sub)?;
                Ok(Some(Principal::User {
                    user,
                    auth_scheme: "clerk".into(),
                    project_id: None,
                    scopes: USER_SCOPES.to_vec(),
                }))
            }
        }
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

    #[test]
    fn hs256_tokens_are_left_for_the_local_verifier() {
        let store = ControlPlaneStore::in_memory().unwrap();
        let ext = ClerkAuthExtension::new(store, "sk_test_clerk", Vec::new()).unwrap();
        let header = URL_SAFE_NO_PAD.encode(r#"{"alg":"HS256","typ":"JWT"}"#);
        let payload = URL_SAFE_NO_PAD.encode(r#"{"sub":"x","exp":9999999999}"#);
        let token = format!("{header}.{payload}.sig");
        assert!(ext.authenticate(&token).unwrap().is_none());
    }
}
