// Every test file uses another part of it.
#![allow(dead_code)]

pub mod scoring;

use std::{
    ffi::{c_int, c_void},
    path::PathBuf,
    sync::{Arc, OnceLock},
    time::{SystemTime, UNIX_EPOCH},
};

use axum::{
    Router,
    body::{Body, to_bytes},
    http::{Request, StatusCode},
};
use controlplane::{PgControlPlaneStore, WorkKind, WorkQueue};
use otel::{Catalog, Lake, LakeConfig};
use serde_json::{Value, json};
use server::{Collector, loader::Loader, signaler, trace_days::TraceDays};
use tokio::sync::watch;
use tower::ServiceExt;
use uuid::Uuid;

pub fn database_url() -> String {
    std::env::var("DATABASE_URL").expect("DATABASE_URL names a migrated Django database")
}

pub async fn pg() -> PgControlPlaneStore {
    // The logs of a test that fails.
    let _ = tracing_subscriber::fmt().with_test_writer().try_init();
    PgControlPlaneStore::connect(&database_url()).await.unwrap()
}

pub fn open_lake() -> Lake {
    open_lake_in(1 << 30).0
}

/// A store with so much memory, and the folder of its files.
pub fn open_lake_in(memory_bytes: u64) -> (Lake, PathBuf) {
    let schema = format!("telemetry_test_{}", Uuid::new_v4().simple());
    let location = std::env::temp_dir().join(&schema);
    let lake = Lake::open(&LakeConfig {
        catalog: Catalog::from_url(&database_url(), &schema).unwrap(),
        location: location.to_string_lossy().into_owned(),
        memory_bytes: Some(memory_bytes),
    });
    (lake.unwrap(), location)
}

pub async fn loader(lake: &Lake, pg: &PgControlPlaneStore) -> Loader {
    let collector = Collector::open(pg.clone(), lake.clone(), PathBuf::from("/nowhere"), true);
    let collector = collector.await.unwrap();
    let queue = |kind| WorkQueue::new(pg.pool().clone(), kind);
    Loader {
        lake: lake.clone(),
        intake: collector.intake,
        scores: queue(WorkKind::Score),
        signals: queue(WorkKind::Signals),
        days: TraceDays::default(),
        old_files: collector.old_files,
    }
}

unsafe extern "C" {
    fn on_exit(last: extern "C" fn(c_int, *mut c_void), with: *mut c_void) -> c_int;
    fn _exit(status: c_int) -> !;
}

/// Ends the process before the destructors of DuckDB run. The loader still uses what they remove,
/// and the process would crash after its last test.
extern "C" fn end_now(status: c_int, _: *mut c_void) {
    unsafe { _exit(status) }
}

/// The store of all tests of a file. The inbox of the database has one, so one loader for all of
/// them runs on a thread of its own, beside the runtimes of the tests.
fn lake() -> &'static Lake {
    static LAKE: OnceLock<Lake> = OnceLock::new();
    LAKE.get_or_init(|| {
        let lake = open_lake();
        unsafe { on_exit(end_now, std::ptr::null_mut()) };
        let loading = lake.clone();
        std::thread::spawn(move || {
            let runtime = tokio::runtime::Builder::new_current_thread().enable_all().build();
            runtime.unwrap().block_on(async {
                let pg = pg().await;
                // The test file before this one ended with the turn in its hands.
                let turn = sqlx::query("DELETE FROM overbae_telemetryturn");
                turn.execute(pg.pool()).await.unwrap();
                let (_stop, stopped) = watch::channel(false);
                let loader = loader(&loading, &pg).await;
                let old_files = loader.old_files.clone();
                let signals = signaler::run(loading.clone(), pg, old_files, stopped.clone());
                tokio::join!(loader.run(stopped), signals);
            });
        });
        lake
    })
}

pub async fn collector(pg: &PgControlPlaneStore, auth_required: bool) -> Collector {
    let lake = tokio::task::spawn_blocking(lake).await.unwrap().clone();
    Collector::open(pg.clone(), lake, PathBuf::from("/nowhere"), auth_required).await.unwrap()
}

pub fn judges() -> Arc<evals::OpenRouterJevClient> {
    Arc::new(evals::OpenRouterJevClient::new(evals::JevClientConfig::from_env()).unwrap())
}

pub fn now_ns() -> i64 {
    SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_nanos() as i64
}

pub fn text(key: &str, value: &str) -> Value {
    json!({ "key": key, "value": { "stringValue": value } })
}

/// One trace with one model call. `id` is the start of its trace ID.
pub fn export(id: &str, service: &str, output: &str, failed: bool) -> Value {
    let start = now_ns() - 5_000_000_000;
    export_of(service, vec![json!({
        "traceId": format!("{id:0<32}"),
        "spanId": format!("{id:0<16}"),
        "name": "llm.chat",
        "kind": 1,
        "startTimeUnixNano": start.to_string(),
        "endTimeUnixNano": (start + 400_000_000).to_string(),
        "status": { "code": if failed { 2 } else { 1 }, "message": if failed { "boom" } else { "" } },
        "attributes": [
            text("gen_ai.operation.name", "chat"),
            text("gen_ai.request.model", "openai/gpt-5-mini"),
            text("overmind.output", output),
        ],
    })])
}

pub fn export_of(service: &str, spans: Vec<Value>) -> Value {
    json!({ "resourceSpans": [{
        "resource": { "attributes": [text("service.name", service)] },
        "scopeSpans": [{ "scope": { "name": "agent", "version": "1.0" }, "spans": spans }],
    }] })
}

pub struct Sent {
    pub status: StatusCode,
    pub body: Value,
    pub receipt: Option<String>,
}

async fn answer(app: &Router, request: Request<Body>) -> Sent {
    let response = app.clone().oneshot(request).await.unwrap();
    let receipt = response.headers().get("x-overmind-receipt");
    let receipt = receipt.map(|value| value.to_str().unwrap().to_string());
    let status = response.status();
    let bytes = to_bytes(response.into_body(), usize::MAX).await.unwrap();
    let text = || Value::from(String::from_utf8_lossy(&bytes).into_owned());
    Sent { status, body: serde_json::from_slice(&bytes).unwrap_or_else(|_| text()), receipt }
}

pub async fn send(app: &Router, path: &str, headers: &[(&str, String)], body: Value) -> Sent {
    let mut request = Request::post(path).header("content-type", "application/json");
    for (name, value) in headers {
        request = request.header(*name, value);
    }
    answer(app, request.body(Body::from(body.to_string())).unwrap()).await
}

pub async fn get(app: &Router, path: &str) -> Sent {
    answer(app, Request::get(path).body(Body::empty()).unwrap()).await
}

/// How many exports of a project wait to be loaded.
pub async fn waiting(pg: &PgControlPlaneStore, project: Uuid) -> i64 {
    sqlx::query_scalar("SELECT count(*) FROM overbae_telemetryinbox WHERE project_id = $1")
        .bind(project)
        .fetch_one(pg.pool())
        .await
        .unwrap()
}
