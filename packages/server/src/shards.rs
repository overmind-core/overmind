//! Shares the projects between several collectors. Every project belongs to one of 16 slots, and
//! collector `index` of `count` owns the slots whose number leaves `index` when divided by
//! `count`. Who owns a slot is who holds its lock in Postgres (see [`crate::lease`]).

use std::{
    collections::HashMap,
    sync::{Arc, Mutex},
    time::{Duration, Instant},
};

use anyhow::{Context, Result, bail};
use axum::{
    Json,
    body::{Body, Bytes, to_bytes},
    extract::{Request, State},
    http::{HeaderMap, HeaderName, HeaderValue, StatusCode, header, request::Parts},
    middleware::Next,
    response::{IntoResponse, Response},
};
use controlplane::{ProjectAccess, normalize_uuid};
use serde_json::{Value, json};
use uuid::Uuid;

use crate::{
    AuthContext, MAX_BODY_BYTES, MultiProjectState, lease::WRITER_LEASE_KEY,
    project_id_from_otlp_json, resolve_project_id, rpc_access,
};

/// Fixed, so that a file never has two writers while `COLLECTOR_COUNT` changes.
pub const SLOTS: u32 = 16;
/// A request that a collector passed on. A client that sends it can only get a 503.
const PASSED_ON: HeaderName = HeaderName::from_static("x-overmind-passed-on");
/// The lease session is named so, and `pg_stat_activity` shows the first 63 bytes of the name.
const SESSION_NAME: &str = "collector ";
const MAX_ADDRESS: usize = 63 - SESSION_NAME.len();
const KEEP_ADDRESS: Duration = Duration::from_secs(10);
/// A deployment gives a slot its next owner within seconds.
const FIND_OWNER: Duration = Duration::from_secs(10);
const RETRY_EVERY: Duration = Duration::from_millis(250);
/// For the whole answer. The load balancer in front gives up after 60 seconds without a byte.
const ANSWER_WITHIN: Duration = Duration::from_secs(120);

/// The projects of one collector.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Share {
    /// The lock that the slots' locks are named after.
    key: i64,
    index: u32,
    count: u32,
}

impl Share {
    pub const ALL: Self = Self {
        key: WRITER_LEASE_KEY,
        index: 0,
        count: 1,
    };

    pub(crate) fn new(key: i64, index: u32, count: u32) -> Self {
        Self { key, index, count }
    }

    pub fn index(&self) -> u32 {
        self.index
    }

    pub fn is_all(&self) -> bool {
        self.count == 1
    }

    pub fn owns(&self, project: Uuid) -> bool {
        slot(project) % self.count == self.index
    }

    pub(crate) fn slot_keys(&self) -> Vec<i64> {
        (self.index..SLOTS)
            .step_by(self.count as usize)
            .map(|slot| slot_key(self.key, slot))
            .collect()
    }
}

/// The last byte of a project ID is random in every UUID version that Django or a client makes.
fn slot(project: Uuid) -> u32 {
    u32::from(project.as_bytes()[15]) % SLOTS
}

/// Postgres shows a 64-bit lock key as two halves: here the lease key, then the slot.
pub(crate) fn slot_key(key: i64, slot: u32) -> i64 {
    ((key & 0x7fff_ffff) << 32) | i64::from(slot)
}

pub fn count_from_env() -> Result<u32> {
    let Ok(raw) = std::env::var("COLLECTOR_COUNT") else {
        return Ok(1);
    };
    let raw = raw.trim();
    if raw.is_empty() {
        return Ok(1);
    }
    match raw.parse() {
        Ok(count) if (1..=SLOTS).contains(&count) => Ok(count),
        _ => bail!("COLLECTOR_COUNT must be a number from 1 to {SLOTS}, not `{raw}`"),
    }
}

/// Where the other collectors reach this one: `COLLECTOR_ADDRESS`, or the private IP of the ECS
/// task with the port of `listen`.
pub async fn own_address(listen: &str) -> Result<String> {
    if let Ok(address) = std::env::var("COLLECTOR_ADDRESS")
        && !address.trim().is_empty()
    {
        return Ok(address.trim().to_string());
    }
    let uri = std::env::var("ECS_CONTAINER_METADATA_URI_V4")
        .context("several collectors need COLLECTOR_ADDRESS outside ECS")?;
    let container: Value = reqwest::Client::new()
        .get(uri)
        .timeout(Duration::from_secs(5))
        .send()
        .await?
        .error_for_status()?
        .json()
        .await?;
    let ip = container
        .pointer("/Networks/0/IPv4Addresses/0")
        .and_then(Value::as_str)
        .context("the task metadata names no IPv4 address")?;
    let (_, port) = listen.rsplit_once(':').context("OTEL_LISTEN_ADDR has no port")?;
    Ok(format!("{ip}:{port}"))
}

/// The name of a lease session, which tells the others where its holder listens. It lives exactly
/// as long as the locks do.
pub(crate) fn session_name(address: Option<&str>) -> Result<String> {
    let address = address.unwrap_or_default();
    anyhow::ensure!(
        address.len() <= MAX_ADDRESS,
        "the collector address `{address}` is longer than {MAX_ADDRESS} bytes"
    );
    Ok(format!("{SESSION_NAME}{address}"))
}

#[derive(Clone)]
pub(crate) struct Forwarder {
    state: MultiProjectState,
    client: reqwest::Client,
    owners: Arc<Mutex<HashMap<u32, (Instant, String)>>>,
}

impl Forwarder {
    pub(crate) fn new(state: MultiProjectState) -> Self {
        let client = reqwest::Client::builder()
            .connect_timeout(Duration::from_secs(2))
            .timeout(ANSWER_WITHIN)
            .no_proxy()
            .redirect(reqwest::redirect::Policy::none())
            .build()
            .expect("the HTTP client has no invalid setting");
        Self {
            state,
            client,
            owners: Arc::default(),
        }
    }

    async fn owner(&self, slot: u32) -> Result<Option<String>> {
        let known = {
            let owners = self.owners.lock().unwrap_or_else(|p| p.into_inner());
            owners.get(&slot).cloned()
        };
        if let Some((seen, address)) = known
            && seen.elapsed() < KEEP_ADDRESS
        {
            return Ok(Some(address));
        }
        let name: Option<String> = sqlx::query_scalar(
            "SELECT a.application_name
             FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid
             WHERE l.locktype = 'advisory' AND l.granted AND l.objsubid = 1
               AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database())
               AND ((l.classid::bigint << 32) | l.objid::bigint) = $1",
        )
        .bind(slot_key(self.state.pool.share().key, slot))
        .fetch_optional(self.state.controlplane.pool())
        .await
        .context("looking for the owner of a slot")?;
        let address = name
            .as_deref()
            .and_then(|name| name.strip_prefix(SESSION_NAME))
            .filter(|address| !address.is_empty())
            .map(str::to_string);
        let mut owners = self.owners.lock().unwrap_or_else(|p| p.into_inner());
        match &address {
            Some(address) => owners.insert(slot, (Instant::now(), address.clone())),
            None => owners.remove(&slot),
        };
        Ok(address)
    }

    fn forget(&self, slot: u32) {
        let mut owners = self.owners.lock().unwrap_or_else(|p| p.into_inner());
        owners.remove(&slot);
    }

    /// Only a request that never reached the owner is sent again.
    async fn pass_on(&self, project: Uuid, parts: &Parts, body: Bytes) -> Response {
        let slot = slot(project);
        let headers = passed_headers(&parts.headers);
        let path = parts.uri.path_and_query().map_or("/", |path| path.as_str());
        let started = Instant::now();
        loop {
            let address = match self.owner(slot).await {
                Ok(address) => address,
                Err(error) => {
                    tracing::warn!(?error, "the owner of a project is unknown");
                    None
                }
            };
            if let Some(address) = address {
                let sent = self
                    .client
                    .request(parts.method.clone(), format!("http://{address}{path}"))
                    .headers(headers.clone())
                    .body(body.clone())
                    .send()
                    .await;
                match sent {
                    Ok(response) => return passed_response(response),
                    Err(error) if error.is_connect() => self.forget(slot),
                    Err(error) => {
                        tracing::warn!(%project, ?error, "passing a request on failed");
                        self.forget(slot);
                        return refusal(StatusCode::BAD_GATEWAY);
                    }
                }
            }
            if started.elapsed() >= FIND_OWNER {
                tracing::warn!(%project, "no collector owns this project now");
                return refusal(StatusCode::SERVICE_UNAVAILABLE);
            }
            tokio::time::sleep(RETRY_EVERY).await;
        }
    }
}

fn is_between_two_hosts(name: &HeaderName) -> bool {
    [
        header::HOST,
        header::CONTENT_LENGTH,
        header::CONNECTION,
        header::TRANSFER_ENCODING,
        header::TE,
        header::TRAILER,
        header::UPGRADE,
        header::EXPECT,
    ]
    .contains(name)
        || name == "keep-alive"
}

fn passed_headers(headers: &HeaderMap) -> HeaderMap {
    let mut passed = headers.clone();
    let dropped: Vec<HeaderName> = passed.keys().filter(|n| is_between_two_hosts(n)).cloned().collect();
    for name in dropped {
        passed.remove(name);
    }
    passed.insert(PASSED_ON, HeaderValue::from_static("1"));
    passed
}

/// The owner's answer as it arrives. This collector adds the CORS headers itself.
fn passed_response(response: reqwest::Response) -> Response {
    let (mut parts, body) = axum::http::Response::<reqwest::Body>::from(response).into_parts();
    let dropped: Vec<HeaderName> = parts
        .headers
        .keys()
        .filter(|name| {
            name.as_str().starts_with("access-control-")
                || (is_between_two_hosts(name) && **name != header::CONTENT_LENGTH)
        })
        .cloned()
        .collect();
    for name in dropped {
        parts.headers.remove(name);
    }
    Response::from_parts(parts, Body::new(body))
}

fn refusal(status: StatusCode) -> Response {
    (
        status,
        [(header::RETRY_AFTER, HeaderValue::from_static("1"))],
        Json(json!({ "code": "unavailable", "message": "the project's collector is not ready" })),
    )
        .into_response()
}

/// Lets a request for an own project through and passes the others on. A request that names no
/// valid project goes through too, so that its handler refuses it as it does without shares.
pub(crate) async fn to_owner(
    State(forwarder): State<Forwarder>,
    req: Request,
    next: Next,
) -> Response {
    let (mut parts, mut body) = req.into_parts();
    let Some(mut auth) = parts.extensions.get::<AuthContext>().cloned() else {
        return next.run(Request::from_parts(parts, body)).await;
    };
    let is_rpc = parts.uri.path().starts_with("/api.v1.");
    let access = if is_rpc {
        rpc_access(parts.uri.path())
    } else {
        ProjectAccess::Ingest
    };
    let mut fallback = None;
    if !is_rpc && auth.requested_project_id.is_none() {
        let bytes = match to_bytes(body, MAX_BODY_BYTES).await {
            Ok(bytes) => bytes,
            Err(_) => return StatusCode::PAYLOAD_TOO_LARGE.into_response(),
        };
        fallback = project_id_from_otlp_json(&bytes);
        body = Body::from(bytes);
    }
    let state = &forwarder.state;
    let resolved = resolve_project_id(state, &auth, access, fallback.as_deref()).await;
    let Some(project) = resolved.ok().and_then(|id| normalize_uuid(&id).ok()) else {
        return next.run(Request::from_parts(parts, body)).await;
    };
    if state.pool.share().owns(project) {
        auth.resolved_project_id = Some(project.to_string());
        parts.extensions.insert(auth);
        return next.run(Request::from_parts(parts, body)).await;
    }
    if parts.headers.contains_key(PASSED_ON) {
        return refusal(StatusCode::SERVICE_UNAVAILABLE);
    }
    match to_bytes(body, MAX_BODY_BYTES).await {
        Ok(body) => forwarder.pass_on(project, &parts, body).await,
        Err(_) => StatusCode::PAYLOAD_TOO_LARGE.into_response(),
    }
}
