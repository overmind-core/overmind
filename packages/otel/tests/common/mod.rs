use std::sync::{Mutex, OnceLock, PoisonError};

use otel::{Batch, Catalog, Changed, Lake, LakeConfig};
use serde_json::{Value, json};
use trace_types::{SpanRecord, SpanUsage};

fn config(name: &str) -> LakeConfig {
    let url = std::env::var("DATABASE_URL").expect("DATABASE_URL names a Postgres database");
    let schema = format!("{name}_{}", uuid::Uuid::new_v4().simple());
    let location = std::env::temp_dir().join(&schema);
    LakeConfig {
        catalog: Catalog::from_url(&url, &schema).unwrap(),
        location: location.to_string_lossy().into_owned(),
        memory_bytes: Some(1 << 30),
    }
}

/// One store for all tests of a file. Each test uses projects of its own.
pub fn lake() -> &'static Lake {
    static LAKE: OnceLock<Lake> = OnceLock::new();
    LAKE.get_or_init(|| Lake::open(&config("telemetry_test")).unwrap())
}

/// Two processes, as it were, on one store of their own.
#[allow(dead_code)]
pub fn open(name: &str) -> (Lake, Lake) {
    let config = config(name);
    (Lake::open(&config).unwrap(), Lake::open(&config).unwrap())
}

/// Processes, as it were, that start in the same moment on a new database.
#[allow(dead_code)]
pub fn open_together(name: &str, count: usize) -> Vec<Lake> {
    let config = config(name);
    std::thread::scope(|scope| {
        let opening: Vec<_> =
            (0..count).map(|_| scope.spawn(|| Lake::open(&config).unwrap())).collect();
        opening.into_iter().map(|one| one.join().unwrap()).collect()
    })
}

#[allow(dead_code)]
pub fn open_with_memory(name: &str, bytes: u64) -> Lake {
    Lake::open(&LakeConfig { memory_bytes: Some(bytes), ..config(name) }).unwrap()
}

/// Stores a batch as the only writer.
#[allow(dead_code)]
pub fn load(lake: &Lake, batch: &Batch) -> Changed {
    // The tests of a file share one store, and a writer that missed a commit is refused.
    static ONE_AT_A_TIME: Mutex<()> = Mutex::new(());
    let _turn = ONE_AT_A_TIME.lock().unwrap_or_else(PoisonError::into_inner);
    let (mut at, _) = lake.position().unwrap();
    lake.load(&mut at, batch, &[]).unwrap()
}

pub fn span(
    trace_id: &str,
    span_id: &str,
    parent: Option<&str>,
    start_ns: i64,
    attributes: Value,
) -> SpanRecord {
    SpanRecord {
        span_id: span_id.into(),
        trace_id: trace_id.into(),
        parent_span_id: parent.map(Into::into),
        name: "step".into(),
        kind: 1,
        start_time_ns: start_ns,
        end_time_ns: start_ns + 1_000,
        duration_ns: 1_000,
        status_code: 1,
        status_message: String::new(),
        service_name: "agent".into(),
        resource_attrs: json!({}),
        scope_name: String::new(),
        scope_version: String::new(),
        usage: SpanUsage::from_normalized(attributes.as_object().unwrap()),
        attributes,
        events: json!([]),
        links: json!([]),
        received_at_ms: 1,
    }
}
