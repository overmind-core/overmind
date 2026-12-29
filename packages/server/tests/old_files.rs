//! Moving the trace files of earlier releases, against a real Postgres given by `DATABASE_URL`.

mod common;

use std::{
    collections::BTreeMap,
    io::{self, Write},
    path::PathBuf,
    process::Command,
    sync::Mutex,
    time::{Duration, Instant},
};

use axum::http::StatusCode;
use controlplane::AuthRegistry;
use duckdb::{Connection, params};
use otel::{Batch, Catalog, Lake, LakeConfig};
use serde_json::{Map, Value, json};
use server::{
    Collector,
    old_files::{Limits, OldFiles, Step},
    signaler,
};
use sqlx::{Connection as _, PgConnection, PgPool};
use tokio::{
    sync::{RwLock, watch},
    task::{JoinSet, spawn_blocking},
};
use trace_types::{LogEntry, SpanRecord, SpanUsage};
use uuid::Uuid;

/// A project file of the release before.
const TABLES: &str = "
CREATE TABLE spans (span_id VARCHAR NOT NULL, trace_id VARCHAR NOT NULL, parent_span_id VARCHAR,
    name VARCHAR NOT NULL, kind INTEGER NOT NULL, start_time_ns BIGINT NOT NULL,
    end_time_ns BIGINT NOT NULL, duration_ns BIGINT NOT NULL, status_code INTEGER NOT NULL,
    status_message VARCHAR NOT NULL, service_name VARCHAR NOT NULL, resource_attrs JSON NOT NULL,
    scope_name VARCHAR NOT NULL, scope_version VARCHAR NOT NULL, attributes JSON NOT NULL,
    events JSON NOT NULL, links JSON NOT NULL, usage JSON, total_tokens BIGINT, cost DOUBLE,
    cache_read_tokens BIGINT, model VARCHAR, received_at_ms BIGINT NOT NULL, group_key VARCHAR,
    capability_id VARCHAR, conversation_id VARCHAR, labels JSON, payload_bytes BIGINT,
    change_seq BIGINT DEFAULT 0);
CREATE TABLE span_events (trace_id VARCHAR NOT NULL, span_id VARCHAR NOT NULL,
    span_name VARCHAR NOT NULL, service_name VARCHAR NOT NULL, name VARCHAR NOT NULL,
    time_ns BIGINT NOT NULL, attributes JSON NOT NULL, received_at_ms BIGINT NOT NULL);
CREATE TABLE metric_points (metric_name VARCHAR NOT NULL, description VARCHAR NOT NULL,
    unit VARCHAR NOT NULL, metric_type VARCHAR NOT NULL, temporality VARCHAR, is_monotonic BOOLEAN,
    service_name VARCHAR NOT NULL, resource_attrs JSON NOT NULL, scope_name VARCHAR NOT NULL,
    scope_version VARCHAR NOT NULL, attributes JSON NOT NULL, start_time_ns BIGINT,
    time_ns BIGINT NOT NULL, int_value BIGINT, double_value DOUBLE, count BIGINT, sum DOUBLE,
    min DOUBLE, max DOUBLE, buckets JSON, received_at_ms BIGINT NOT NULL, trace_id VARCHAR,
    span_id VARCHAR);
CREATE TABLE logs (time_ns BIGINT NOT NULL, observed_time_ns BIGINT NOT NULL, trace_id VARCHAR,
    span_id VARCHAR, severity_number INTEGER NOT NULL, severity_text VARCHAR NOT NULL,
    body JSON NOT NULL, service_name VARCHAR NOT NULL, resource_attrs JSON NOT NULL,
    scope_name VARCHAR NOT NULL, scope_version VARCHAR NOT NULL, attributes JSON NOT NULL,
    received_at_ms BIGINT NOT NULL);
CREATE TABLE texts (id BIGINT NOT NULL, part INTEGER NOT NULL, span_id VARCHAR,
    body VARCHAR NOT NULL);
CREATE TABLE old_rows (name VARCHAR NOT NULL, moved_from BIGINT NOT NULL);
CREATE TABLE old_replaced (span_id VARCHAR NOT NULL);
CREATE TABLE layout (version INTEGER NOT NULL);
INSERT INTO layout VALUES (2);
CREATE TABLE span_evals (span_id VARCHAR PRIMARY KEY, trace_id VARCHAR NOT NULL,
    version INTEGER NOT NULL DEFAULT 0, intent VARCHAR NOT NULL DEFAULT '',
    fingerprint VARCHAR NOT NULL DEFAULT '', has_score BOOLEAN NOT NULL DEFAULT FALSE,
    score DOUBLE, metrics JSON NOT NULL, partial JSON NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0, error VARCHAR NOT NULL DEFAULT '', claimed_at_ms BIGINT,
    updated_at_ms BIGINT NOT NULL, checked_change BIGINT DEFAULT 0);
CREATE INDEX span_evals_trace_idx ON span_evals (trace_id);
CREATE INDEX span_evals_updated_idx ON span_evals (updated_at_ms);
CREATE TABLE trajectory_evals (trace_id VARCHAR PRIMARY KEY, root_span_id VARCHAR NOT NULL,
    span_count INTEGER NOT NULL DEFAULT 0, has_trajectory BOOLEAN NOT NULL DEFAULT FALSE,
    score DOUBLE, passed BOOLEAN, metrics JSON NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
    updated_at_ms BIGINT NOT NULL);
CREATE TABLE eval_scores (source_type VARCHAR NOT NULL, source_id VARCHAR NOT NULL,
    trace_id VARCHAR NOT NULL, score DOUBLE, metrics JSON NOT NULL, created_at_ms BIGINT NOT NULL);
CREATE INDEX eval_scores_source_idx ON eval_scores (source_type, source_id);
CREATE TABLE check_scores (span_id VARCHAR NOT NULL, created_at_ms BIGINT NOT NULL,
    name VARCHAR NOT NULL, score DOUBLE NOT NULL);
CREATE TABLE signal_subscriptions (service_name VARCHAR NOT NULL, signal_type VARCHAR NOT NULL,
    enabled BOOLEAN NOT NULL, config JSON NOT NULL, updated_at_ms BIGINT NOT NULL,
    PRIMARY KEY (service_name, signal_type));
CREATE TABLE signal_events (id VARCHAR PRIMARY KEY, signal_type VARCHAR NOT NULL,
    severity VARCHAR NOT NULL, service_name VARCHAR NOT NULL, message VARCHAR NOT NULL,
    details JSON NOT NULL, trace_id VARCHAR NOT NULL, conversation_id VARCHAR,
    dedupe_key VARCHAR NOT NULL UNIQUE, occurred_at_ms BIGINT NOT NULL, seen_at_ms BIGINT);
";

/// A test that plays an earlier collector holds this alone, because its locks stop every move.
static COLLECTORS: RwLock<()> = RwLock::const_new(());

/// What the tests of this file logged so far.
static LOG: Mutex<Vec<u8>> = Mutex::new(Vec::new());

struct Log;

impl Write for Log {
    fn write(&mut self, line: &[u8]) -> io::Result<usize> {
        LOG.lock().unwrap().extend(line);
        io::stdout().write(line)
    }

    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

/// How many incidents of a project were logged.
fn incidents(project: Uuid) -> usize {
    let log = String::from_utf8(LOG.lock().unwrap().clone()).unwrap();
    let project = project.to_string();
    log.lines().filter(|line| line.contains("ERROR") && line.contains(&project)).count()
}

fn database_url() -> String {
    std::env::var("DATABASE_URL").expect("DATABASE_URL names a Postgres database")
}

/// A data folder and a store.
struct Site {
    dir: PathBuf,
    pool: PgPool,
    lake: Lake,
}

impl Site {
    async fn new() -> Self {
        let _ = tracing_subscriber::fmt().with_ansi(false).with_writer(|| Log).try_init();
        let name = format!("telemetry_test_{}", Uuid::new_v4().simple());
        let dir = std::env::temp_dir().join(&name);
        std::fs::create_dir_all(dir.join("projects")).unwrap();
        let config = LakeConfig {
            catalog: Catalog::from_url(&database_url(), &name).unwrap(),
            location: dir.join("telemetry").to_string_lossy().into_owned(),
            memory_bytes: Some(1 << 30),
        };
        let lake = spawn_blocking(move || Lake::open(&config).unwrap()).await.unwrap();
        Self { dir, pool: PgPool::connect(&database_url()).await.unwrap(), lake }
    }

    async fn project(&self) -> Uuid {
        let project = Uuid::new_v4();
        sqlx::query(
            "INSERT INTO overbae_project
                 (id, name, slug, is_active, settings, created_at, updated_at, integration_type)
             VALUES ($1, 'moved', $1::text, TRUE, '{}', now(), now(), 'sdk')",
        )
        .bind(project)
        .execute(&self.pool)
        .await
        .unwrap();
        project
    }

    fn path(&self, project: Uuid) -> PathBuf {
        self.dir.join(format!("projects/{project}.duckdb"))
    }

    /// Opens a project file as the collector that wrote it. A new one gets its tables.
    fn write(&self, project: Uuid) -> Connection {
        let is_new = !self.path(project).exists();
        let conn = Connection::open(self.path(project)).unwrap();
        if is_new {
            conn.execute_batch(TABLES).unwrap();
        }
        conn
    }

    /// Spans of which two make a trace, and logs of which two are equal.
    fn write_many(&self, project: Uuid, spans: i64, logs: i64) {
        self.write(project)
            .execute_batch(&format!(
                "INSERT INTO spans BY NAME SELECT printf('%016x', i) AS span_id,
                     printf('%032x', i // 2) AS trace_id,
                     CASE WHEN i % 2 = 1 THEN printf('%016x', i - 1) END AS parent_span_id,
                     'step' AS name, 1 AS kind, 1000 * i AS start_time_ns,
                     1000 * i + 500 AS end_time_ns, 500 AS duration_ns, 1 AS status_code,
                     '' AS status_message, 'agent' AS service_name, '{{}}' AS resource_attrs,
                     '' AS scope_name, '' AS scope_version,
                     '{{\"gen_ai.usage.total_tokens\":3}}' AS attributes, '[]' AS events,
                     '[]' AS links, '{{\"gen_ai.usage.total_tokens\":3}}' AS usage,
                     3 AS total_tokens, 5 AS received_at_ms
                 FROM range({spans}) r(i);
                 INSERT INTO logs SELECT i, i, NULL, NULL, 9, 'INFO', to_json('line ' || i // 2),
                     'agent', '{{}}', '', '', '{{}}', 5 FROM range({logs}) r(i);"
            ))
            .unwrap();
    }

    async fn open(&self) -> OldFiles {
        let files = OldFiles::open(self.dir.clone(), self.pool.clone(), self.lake.clone());
        let mut files = files.await.unwrap();
        files.limits = Limits {
            chunk_rows: 100,
            sample_traces: 3,
            rest: Duration::from_millis(300),
            ..Limits::default()
        };
        files
    }

    async fn step(&self, files: &OldFiles) -> Step {
        files.step(self.lake.position().unwrap().0).await.unwrap().1
    }

    /// Goes on until so many projects are moved, and returns them in order. Nothing else is moved
    /// then.
    async fn finish(&self, files: &OldFiles, count: usize) -> Vec<Uuid> {
        let (began, mut moved) = (Instant::now(), Vec::new());
        while moved.len() < count {
            assert!(began.elapsed() < Duration::from_secs(60), "moved only {moved:?}");
            let step = self.step(files).await;
            moved.extend(step.project);
            if !step.worked {
                tokio::time::sleep(Duration::from_millis(20)).await;
            }
        }
        moved
    }

    /// The answer of a collector that moves the files.
    async fn ask(&self, files: &OldFiles, project: Uuid, method: &str, body: Value) -> common::Sent {
        let pg = common::pg().await;
        let auth = AuthRegistry::new(pg.clone(), b"secret".to_vec(), None).unwrap();
        let collector = Collector::open(pg, self.lake.clone(), self.dir.clone(), false).await;
        let collector = Collector { old_files: files.clone(), ..collector.unwrap() };
        let app = collector.router(auth, common::judges());
        let path = format!("/api.v1.TraceService/{method}");
        common::send(&app, &path, &[("x-project-id", project.to_string())], body).await
    }

    /// What the loader does with an export.
    fn load(&self, batch: &Batch) {
        self.lake.load(&mut self.lake.position().unwrap().0, batch, &[1]).unwrap();
    }

    /// The rows of the store that `sql` finds, as JSON.
    fn stored(&self, sql: &str) -> Vec<Value> {
        let reader = self.lake.reader().unwrap();
        let sql = format!("SELECT to_json(r)::VARCHAR FROM ({sql}) r");
        let mut read = reader.prepare(&sql).unwrap();
        let rows = read.query_map([], |row| row.get::<_, String>(0)).unwrap();
        rows.map(|row| serde_json::from_str(&row.unwrap()).unwrap()).collect()
    }

    /// The spans are in start order. Their texts are equal too: a number keeps its last digit, and an
    /// object the order of its keys.
    fn assert_spans(&self, project: Uuid, expected: &[SpanRecord]) {
        let mut found = self.lake.trace_spans(project, "t1", 10).unwrap();
        found.extend(self.lake.trace_spans(project, "t2", 10).unwrap());
        assert_eq!(serde_json::to_string(&found).unwrap(), serde_json::to_string(expected).unwrap());
    }

    fn count(&self, table: &str, project: Uuid) -> i64 {
        let sql = format!("SELECT count(*) FROM {table} WHERE project = ?");
        self.lake.reader().unwrap().query_row(&sql, [project], |row| row.get(0)).unwrap()
    }

    /// Whether the project is moved, the report and the error.
    async fn outcome(&self, project: Uuid) -> (bool, Value, String) {
        let outcome = sqlx::query_as(
            "SELECT moved_at IS NOT NULL, report, error FROM overbae_tracemove
             WHERE project_id = $1",
        );
        outcome.bind(project).fetch_optional(&self.pool).await.unwrap().unwrap_or_default()
    }

    async fn is_recent(&self, project: Uuid) -> bool {
        let recent = "SELECT count(recent_at) > 0 FROM overbae_tracemove WHERE project_id = $1";
        sqlx::query_scalar(recent).bind(project).fetch_one(&self.pool).await.unwrap()
    }

    /// The name and the bytes of every file in the folder of the projects.
    fn files(&self) -> BTreeMap<String, Vec<u8>> {
        std::fs::read_dir(self.dir.join("projects"))
            .unwrap()
            .map(|entry| entry.unwrap())
            .map(|entry| {
                (entry.file_name().into_string().unwrap(), std::fs::read(entry.path()).unwrap())
            })
            .collect()
    }
}

impl Drop for Site {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

fn span(trace_id: &str, span_id: &str, parent: Option<&str>, attributes: Value) -> SpanRecord {
    let start = 1_700_000_000_000_000_000 + span_id.bytes().map(i64::from).sum::<i64>();
    SpanRecord {
        span_id: span_id.into(),
        trace_id: trace_id.into(),
        parent_span_id: parent.map(Into::into),
        name: "step".into(),
        kind: 3,
        start_time_ns: start,
        end_time_ns: start + 1_500,
        duration_ns: 1_500,
        status_code: 1,
        status_message: String::new(),
        service_name: "agent".into(),
        resource_attrs: json!({ "service.name": "agent" }),
        scope_name: "sdk".into(),
        scope_version: "1.2".into(),
        usage: SpanUsage::from_normalized(attributes.as_object().unwrap()),
        attributes,
        events: json!([]),
        links: json!([]),
        received_at_ms: 1_700_000_000_123,
    }
}

/// Stores a text apart, in parts of at most 16 KB, and returns its place.
fn write_text(conn: &Connection, text: &str) -> Value {
    let last: i64 =
        conn.query_row("SELECT COALESCE(max(id), 0) FROM texts", [], |row| row.get(0)).unwrap();
    let (mut rest, mut part) = (text, 0);
    while !rest.is_empty() {
        let mut end = rest.len().min(16 * 1024);
        while !rest.is_char_boundary(end) {
            end -= 1;
        }
        conn.execute("INSERT INTO texts VALUES (?, ?, 's', ?)", params![last + 1, part, &rest[..end]])
            .unwrap();
        (rest, part) = (&rest[end..], part + 1);
    }
    json!([last + 1, text.len()])
}

/// The JSON text of a row. Of a long object the short values stay, and the text apart has the
/// others and the order of all keys.
fn row_text(conn: &Connection, value: &Value) -> String {
    let text = value.to_string();
    let reserved = |key: &str| key == "$text" || key == "$rest";
    match value.as_object() {
        Some(object) if text.len() > 8 * 1024 || object.keys().any(|key| reserved(key)) => {
            let is_short = |(key, value): &(&String, &Value)| {
                !reserved(key) && value.to_string().len() <= 512
            };
            let pick = |short: bool| -> Map<String, Value> {
                object
                    .iter()
                    .filter(|item| is_short(item) == short)
                    .map(|(key, value)| (key.clone(), value.clone()))
                    .collect()
            };
            let keys: Vec<&String> = object.keys().collect();
            let mut kept = pick(true);
            kept.insert("$rest".into(), write_text(conn, &json!([keys, pick(false)]).to_string()));
            Value::Object(kept).to_string()
        }
        None if text.len() > 8 * 1024 => json!({ "$text": write_text(conn, &text) }).to_string(),
        _ => text,
    }
}

fn write_span(conn: &Connection, span: &SpanRecord) {
    let message = match span.status_message.len() > 8 * 1024 {
        true => row_text(conn, &span.status_message.clone().into()),
        false => span.status_message.clone(),
    };
    conn.execute(
        "INSERT INTO spans (span_id, trace_id, parent_span_id, name, kind, start_time_ns,
             end_time_ns, duration_ns, status_code, status_message, service_name, resource_attrs,
             scope_name, scope_version, attributes, events, links, usage, total_tokens, cost,
             cache_read_tokens, model, received_at_ms, capability_id)
         VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        params![
            span.span_id,
            span.trace_id,
            span.parent_span_id,
            span.name,
            span.kind,
            span.start_time_ns,
            span.end_time_ns,
            span.duration_ns,
            span.status_code,
            message,
            span.service_name,
            row_text(conn, &span.resource_attrs),
            span.scope_name,
            span.scope_version,
            row_text(conn, &span.attributes),
            row_text(conn, &span.events),
            row_text(conn, &span.links),
            span.usage.slice.as_ref().map(Value::to_string),
            span.usage.total_tokens,
            span.usage.cost,
            span.usage.cache_read_tokens,
            span.usage.model,
            span.received_at_ms,
            span.attributes["overmind.capability.id"].as_str(),
        ],
    )
    .unwrap();
}

/// Text that is longer than one part, with characters of several bytes where a part ends.
fn long_text(bytes: usize) -> String {
    "né\"\\\n漢🙂 ".chars().cycle().take(bytes / 2).collect()
}

/// Two spans whose numbers change when they are read and written again with less care, and whose
/// texts were too long for their rows.
fn awkward_spans() -> Vec<SpanRecord> {
    let mut root = span("t1", "s1", None, json!({
        "z": 0.9259338926496359, "a": [212918.90726713458, 1e300, -0.0, { "b": null, "": "" }],
        "overmind.capability.id": "c1", "big": u64::MAX, "small": i64::MIN,
        "gen_ai.usage.total_tokens": 12, "overmind.cost": 0.1234567890123456,
        "gen_ai.response.model": "openai/gpt-5-mini", "text": "nul \u{0} and 漢字",
    }));
    root.events = json!([{ "name": "exception", "time_unix_nano": 5, "attributes": { "e": 0.1 } }]);
    root.links = json!([{ "trace_id": "ab", "span_id": "cd", "attributes": {} }]);
    let mut long = span("t1", "s2", Some("s1"), json!({
        "overmind.input": long_text(50_000), "gen_ai.operation.name": "chat",
        "overmind.output": { "score": 441661.30716816644, "text": long_text(20_000) },
        "gen_ai.usage.total_tokens": 7, "last": true,
    }));
    long.status_code = 2;
    long.status_message = long_text(9_000);
    long.events = json!([{ "name": "log", "attributes": { "text": long_text(40_000) } }]);
    // A key that the old layout used itself.
    let reserved = span("t2", "s3", None, json!({ "$text": [1, 2], "x": 1, "$rest": "mine" }));
    vec![root, long, reserved, span("t2", "s4", Some("s3"), json!({}))]
}

#[tokio::test(flavor = "multi_thread")]
async fn every_row_of_a_file_arrives_and_the_file_stays_as_it_is() {
    let _new = COLLECTORS.read().await;
    let site = Site::new().await;
    let project = site.project().await;
    let conn = site.write(project);
    let spans = awkward_spans();
    // The process died before it wrote its log into the file.
    conn.execute_batch("CHECKPOINT; PRAGMA disable_checkpoint_on_shutdown").unwrap();
    for span in &spans {
        write_span(&conn, span);
    }
    let abstained = json!({ "tone": { "type": "llm", "score": null, "verdict": "abstain", "error": "" } });
    let failed = json!({ "tone": { "type": "llm", "score": null, "error": "scoring failed after 3 attempts" } });
    let good = json!({ "tone": { "type": "llm", "score": 0.9259338926496359, "reason": "kind" } });
    conn.execute_batch(&format!(
        "INSERT INTO eval_scores VALUES ('span', 's1', 't1', 0.25, '{{}}', 100),
             ('span', 's1', 't1', 0.75, '{good}', 200), ('span', 's2', 't1', NULL, '{abstained}', 201),
             ('span', 's3', 't2', NULL, '{{}}', 202), ('span', 's4', 't2', NULL, '{failed}', 203),
             ('trajectory', 't1', 't1', 0.5, '{{\"outcome\":{{\"score\":0.5}}}}', 300),
             ('span', 'gone', 'gone', 1.0, '{{}}', 400);
         INSERT INTO span_evals (span_id, trace_id, fingerprint, has_score, score, metrics, partial,
             updated_at_ms) VALUES ('s1', 't1', 'f1', TRUE, 0.75, '{good}', '{{}}', 200),
             ('s2', 't1', '', TRUE, NULL, '{abstained}', '{{}}', 201),
             ('s3', 't2', 'f3', FALSE, NULL, '{{}}', '{{}}', 210), ('never', 't2', '', FALSE, NULL, '{{}}', '{{}}', 211);
         INSERT INTO trajectory_evals VALUES ('t1', 's1', 2, TRUE, 0.5, TRUE, '{{}}', 1, 300);
         INSERT INTO metric_points VALUES
             ('tokens', '', '1', 'sum', 'delta', TRUE, 'agent', '{{}}', '', '', '{{\"k\":0.1}}', 1, 2, 3,
              NULL, NULL, NULL, NULL, NULL, NULL, 9, 't1', NULL),
             ('latency', 'd', 'ms', 'histogram', NULL, NULL, 'agent', '{{}}', '', '', '{{}}', NULL, 2,
              NULL, 0.3, 2, 0.4, 0.1, 0.3, '{{\"bucket_counts\":[1,1]}}', 9, NULL, NULL);
         INSERT INTO signal_subscriptions VALUES ('', 'errors', FALSE, '{{\"min\":3}}', 50);
         INSERT INTO signal_events VALUES
             ('sig_0123456789abcdef01234567', 'errors', 'high', 'agent', '2 errors',
              '{{\"why\":\"a \\u0000 character\"}}', 't1', 'c1', 'key-1', 70, 80),
             ('{}', 'errors', 'low', 'agent', '1 error', '{{}}', 't2',
              NULL, 'key-2', 71, NULL);",
        Uuid::new_v4()
    ))
    .unwrap();
    // The same line twice is two rows.
    for body in [json!("again"), json!("again"), json!({ "text": long_text(30_000) })] {
        conn.execute(
            "INSERT INTO logs VALUES (1, 2, 't1', 's1', 9, 'INFO', ?, 'agent', '{}', 'sdk', '', ?, 8)",
            params![
                match body.is_object() {
                    true => json!({ "$text": write_text(&conn, &body.to_string()) }).to_string(),
                    false => body.to_string(),
                },
                json!({ "n": 0.925933892649636 }).to_string()
            ],
        )
        .unwrap();
    }
    drop(conn);
    let before = site.files();
    assert_eq!(before.len(), 2, "the file and its log");

    let files = site.open().await;
    assert_eq!(site.finish(&files, 1).await, [project]);
    assert!(site.files() == before, "the old files changed");

    site.assert_spans(project, &spans);
    let of_project = format!("project = '{project}'::UUID");
    let first = spans[0].start_time_ns;
    let score = |id: &str, trace: &str, start: i64, root: bool, at: i64| {
        json!({ "span_id": (id != trace).then_some(id), "trace_id": trace, "start_ns": start,
            "is_root": root, "capability_id": null, "score": null, "passed": null, "checks": [],
            "metrics": "{}", "reason": "", "fingerprint": "", "span_count": null, "created_at_ms": at })
    };
    let with = |mut row: Value, values: Value| {
        row.as_object_mut().unwrap().extend(values.as_object().unwrap().clone());
        row
    };
    let other = spans[2].start_time_ns;
    assert_eq!(
        site.stored(&format!("SELECT * EXCLUDE (project) FROM scores WHERE {of_project} ORDER BY created_at_ms"))
            .into_iter()
            .map(|row| with(json!({}), row))
            .collect::<Vec<_>>(),
        [
            with(score("s1", "t1", first, true, 100), json!({ "score": 0.25, "capability_id": "c1" })),
            with(score("s1", "t1", first, true, 200), json!({ "score": 0.75, "capability_id": "c1",
                "fingerprint": "f1", "metrics": good.to_string(),
                "checks": [{ "name": "tone", "score": 0.9259338926496359 }] })),
            with(score("s2", "t1", first, false, 201), json!({ "metrics": abstained.to_string(),
                "reason": "Every check abstained." })),
            with(score("s3", "t2", other, true, 202), json!({ "reason": "No enabled check applies." })),
            with(score("s4", "t2", other, false, 203), json!({ "metrics": failed.to_string(),
                "reason": "No check gave a score: scoring failed after 3 attempts." })),
            with(score("s3", "t2", other, true, 211), json!({ "fingerprint": "changed",
                "reason": "The span changed after it was scored." })),
            with(score("t1", "t1", first, false, 300), json!({ "score": 0.5, "capability_id": "c1",
                "passed": true, "span_count": 2, "metrics": "{\"outcome\":{\"score\":0.5}}",
                "checks": [{ "name": "outcome", "score": 0.5 }] })),
            with(score("gone", "", 400_000_000, false, 400), json!({ "score": 1.0, "trace_id": "gone" })),
        ]
    );
    let bodies = site.stored(&format!("SELECT body, attributes FROM logs WHERE {of_project} ORDER BY strlen(body)"));
    assert_eq!(bodies.len(), 3);
    assert_eq!((&bodies[0], &bodies[0]["body"]), (&bodies[1], &json!("\"again\"")));
    assert_eq!(bodies[0]["attributes"], "{\"n\":0.925933892649636}");
    assert_eq!(bodies[2]["body"], json!({ "text": long_text(30_000) }).to_string());
    let points = site.stored(&format!("SELECT * EXCLUDE (project) FROM metric_points WHERE {of_project} ORDER BY metric_name"));
    assert_eq!(points.len(), 2);
    assert_eq!((&points[0]["buckets"], &points[0]["double_value"]), (&json!("{\"bucket_counts\":[1,1]}"), &json!(0.3)));
    assert_eq!((&points[1]["int_value"], &points[1]["trace_id"]), (&json!(3), &json!("t1")));
    let events: Vec<(String, Value, Option<i64>)> = sqlx::query_as(
        "SELECT dedupe_key, details, seen_at_ms FROM overbae_tracesignal WHERE project_id = $1
         ORDER BY dedupe_key",
    )
    .bind(project)
    .fetch_all(&site.pool)
    .await
    .unwrap();
    assert_eq!(
        events,
        [
            ("key-1".into(), json!({ "why": "a \u{fffd} character" }), Some(80)),
            ("key-2".into(), json!({}), None),
        ]
    );
    let choice: (String, bool, Value) = sqlx::query_as(
        "SELECT signal_type, enabled, config FROM overbae_signalsetting WHERE project_id = $1",
    )
    .bind(project)
    .fetch_one(&site.pool)
    .await
    .unwrap();
    assert_eq!(choice, ("errors".into(), false, json!({ "min": 3 })));

    let (moved, report, error) = site.outcome(project).await;
    assert_eq!((moved, error.as_str()), (true, ""));
    assert_eq!(report["old"], report["new"]);
    for (name, number) in [("spans", 4), ("traces", 2), ("total_tokens", 19), ("scores", 8),
        ("logs", 3), ("metric_points", 2), ("signal_events", 2), ("equal_in_sample", 4)] {
        assert_eq!(report["new"][name], number, "{name}");
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn a_move_that_stops_anywhere_starts_again_and_ends_the_same() {
    let _new = COLLECTORS.read().await;
    let site = Site::new().await;
    let project = site.project().await;
    site.write_many(project, 150, 150);
    let mut starts = 0;
    while !site.outcome(project).await.0 {
        starts += 1;
        assert!(starts < 20, "it does not end");
        let files = site.open().await;
        for _ in 0..starts {
            site.step(&files).await;
        }
    }
    assert!(starts > 2, "it never stopped in between");
    assert_eq!((site.count("spans", project), site.count("bodies", project)), (150, 150));
    assert_eq!((site.count("traces", project), site.count("logs", project)), (75, 150));
}

#[tokio::test(flavor = "multi_thread")]
async fn the_last_days_of_every_project_move_before_the_rest_of_any() {
    let _new = COLLECTORS.read().await;
    let site = Site::new().await;
    let projects = [site.project().await, site.project().await];
    for project in projects {
        site.write_many(project, 300, 150);
        // New are a span of trace 2, the score of trace 3 and a line.
        site.write(project)
            .execute_batch(
                "UPDATE spans SET received_at_ms = epoch_ms(now()) WHERE start_time_ns = 5000;
                 UPDATE logs SET received_at_ms = epoch_ms(now()) WHERE time_ns = 7;
                 INSERT INTO eval_scores VALUES ('span', printf('%016x', 6), printf('%032x', 3),
                     0.5, '{}', epoch_ms(now()));
                 INSERT INTO signal_subscriptions VALUES ('', 'errors', FALSE, '{}', 50);
                 INSERT INTO signal_events VALUES ('sig_1', 'errors', 'low', 'agent', '', '{}', 't',
                     NULL, 'key', 1, NULL);",
            )
            .unwrap();
    }
    let files = site.open().await;
    while !(site.is_recent(projects[0]).await && site.is_recent(projects[1]).await) {
        assert_eq!(site.step(&files).await, Step { project: None, worked: true });
    }
    for project in projects {
        // The traces came whole. Then the newest of the other rows filled the commit.
        let of_project = format!("project = '{project}'::UUID");
        let spans = site.stored(&format!("SELECT start_ns FROM spans WHERE {of_project} ORDER BY 1"));
        let spans: Vec<i64> = spans.iter().map(|span| span["start_ns"].as_i64().unwrap()).collect();
        assert_eq!((spans.len(), &spans[..5]), (100, &[4000, 5000, 6000, 7000, 204_000][..]));
        let logs = site.stored(&format!("SELECT time_ns FROM logs WHERE {of_project}"));
        assert_eq!(logs, [json!({ "time_ns": 7 })]);
        let scores = site.stored(&format!("SELECT start_ns, is_root FROM scores WHERE {of_project}"));
        assert_eq!(scores, [json!({ "start_ns": 6000, "is_root": true })]);
        let signals: (i64, i64) = sqlx::query_as(
            "SELECT (SELECT count(*) FROM overbae_signalsetting WHERE project_id = $1),
                 (SELECT count(*) FROM overbae_tracesignal WHERE project_id = $1)",
        )
        .bind(project)
        .fetch_one(&site.pool)
        .await
        .unwrap();
        assert_eq!(signals, (1, 1));
    }
    assert_eq!(site.finish(&files, 2).await.len(), 2);
    for project in projects {
        assert_eq!((site.count("spans", project), site.count("logs", project)), (300, 150));
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn two_collectors_that_take_turns_store_nothing_twice() {
    let _new = COLLECTORS.read().await;
    let site = Site::new().await;
    let project = site.project().await;
    site.write_many(project, 100, 250);
    let both = [site.open().await, site.open().await];
    let mut turn = 0;
    while !site.outcome(project).await.0 {
        turn += 1;
        assert!(turn < 20, "it does not end");
        for _ in 0..turn {
            site.step(&both[turn % 2]).await;
        }
    }
    assert!(turn > 2, "they took no turns");
    assert_eq!((site.count("spans", project), site.count("logs", project)), (100, 250));
    // The one that did not finish it learns that from Postgres.
    for files in both {
        assert_eq!(files.is_moved(project).await.unwrap(), (true, false));
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn what_was_deleted_after_a_move_does_not_come_back_through_another_collector() {
    let _new = COLLECTORS.read().await;
    let site = Site::new().await;
    let project = site.project().await;
    site.write_many(project, 10, 0);
    let (one, other) = (site.open().await, site.open().await);
    assert_eq!(site.finish(&one, 1).await, [project]);
    let gone = format!("DELETE FROM spans WHERE project = '{project}'::UUID AND start_ns < 4000");
    site.lake.reader().unwrap().execute_batch(&gone).unwrap();
    assert!(other.waits(project));
    assert_eq!(site.step(&other).await, Step::default());
    assert_eq!((other.waits(project), site.count("spans", project)), (false, 6));
}

#[tokio::test(flavor = "multi_thread")]
async fn a_span_that_a_connector_put_in_another_trace_is_no_difference() {
    let _new = COLLECTORS.read().await;
    let site = Site::new().await;
    let import = |trace: &str, version: i64| {
        let mut span = span(trace, "s1", None, json!({ "connector.version": version }));
        span.resource_attrs = json!({ "connector.credential_id": "cred" });
        span.start_time_ns = 1_000_000_000;
        span
    };
    // The copy with the other trace ID comes before the file is moved, or while it is.
    for comes_first in [true, false] {
        let project = site.project().await;
        site.write_many(project, 150, 0);
        let conn = site.write(project);
        write_span(&conn, &import("t1", 1));
        conn.execute_batch("INSERT INTO eval_scores VALUES ('span', 's1', 't1', 0.25, '{}', 100)").unwrap();
        drop(conn);
        let live = || {
            site.load(&Batch { spans: vec![(project, import("t2", 2))], ..Batch::default() });
        };
        if comes_first {
            live();
        }
        let files = site.open().await;
        if !comes_first {
            site.step(&files).await;
            live();
        }
        assert_eq!(site.finish(&files, 1).await, [project], "{:?}", site.outcome(project).await);
        let imported = format!(
            "SELECT trace_id FROM spans WHERE project = '{project}'::UUID AND span_id = 's1'"
        );
        assert_eq!(site.stored(&imported), [json!({ "trace_id": "t2" })]);
        assert_eq!(site.count("spans", project), 151);
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn a_newer_copy_stays_and_new_telemetry_does_not_count_as_a_difference() {
    let _new = COLLECTORS.read().await;
    let site = Site::new().await;
    let project = site.project().await;
    site.write_many(project, 200, 50);
    let arrives = |number: usize| {
        let mut span = span(
            &format!("{:032x}", number / 2),
            &format!("{number:016x}"),
            None,
            json!({ "gen_ai.usage.total_tokens": 100 }),
        );
        (span.start_time_ns, span.received_at_ms) = (number as i64 * 1_000, 9);
        (project, span)
    };
    let line = LogEntry { time_ns: 7, observed_time_ns: 7, trace_id: None, span_id: None,
        severity_number: 9, severity_text: "INFO".into(), body: json!("new"),
        service_name: "agent".into(), resource_attrs: json!({}), scope_name: String::new(),
        scope_version: String::new(), attributes: json!({}), received_at_ms: 9 };
    let load = |spans| {
        site.load(&Batch { spans, logs: vec![(project, line.clone())], ..Batch::default() });
    };
    // One copy is there before the old one moves, one comes after it, and one span is new.
    load(vec![arrives(180)]);
    let files = site.open().await;
    assert_eq!(site.step(&files).await, Step { project: None, worked: true });
    assert_eq!(site.count("spans", project), 100);
    // A loader that missed this commit must not store an old copy of what it brings.
    let (missed, _) = site.lake.position().unwrap();
    load(vec![arrives(1), arrives(150), arrives(900)]);
    assert!(files.step(missed).await.is_err());
    assert_eq!(site.count("spans", project), 102);
    tokio::time::sleep(Duration::from_millis(300)).await;
    assert_eq!(site.finish(&files, 1).await, [project]);

    assert_eq!((site.count("spans", project), site.count("logs", project)), (201, 52));
    let newer = site.stored(&format!(
        "SELECT span_id, total_tokens FROM spans WHERE project = '{project}'::UUID
         AND received_at_ms = 9 ORDER BY start_ns"
    ));
    let expected = [1, 150, 180, 900]
        .map(|number| json!({ "span_id": format!("{number:016x}"), "total_tokens": 100 }));
    assert_eq!(newer, expected);
    let (moved, report, _) = site.outcome(project).await;
    assert!(moved);
    assert_eq!((&report["new"]["replaced"], &report["new"]["spans"]), (&json!(3), &json!(200)));
}

#[tokio::test(flavor = "multi_thread")]
async fn a_difference_leaves_one_project_unmoved_and_the_others_go_on() {
    let _new = COLLECTORS.read().await;
    let site = Site::new().await;
    let (bad, good) = (site.project().await, site.project().await);
    site.write_many(bad, 150, 10);
    site.write_many(good, 10, 0);
    let files = site.open().await;
    let (began, mut moved) = (Instant::now(), Vec::new());
    while moved.is_empty() || site.outcome(bad).await.2.is_empty() {
        assert!(began.elapsed() < Duration::from_secs(60), "nobody saw the difference");
        moved.extend(site.step(&files).await.project);
        // Something takes a span of the first commit out of the store again.
        for table in ["spans", "bodies"] {
            let one = format!("DELETE FROM {table} WHERE project = '{bad}'::UUID AND start_ns = 140000");
            site.lake.reader().unwrap().execute_batch(&one).unwrap();
        }
    }
    assert_eq!(moved, [good]);
    let (is_moved, report, error) = site.outcome(bad).await;
    assert!(!is_moved);
    assert_eq!((&report["old"]["spans"], &report["new"]["spans"]), (&json!(150), &json!(149)));
    assert!(error.contains("spans: 150 in the file, 149 in the store"), "{error}");

    // The next start tries it again. Meanwhile the project stays open with what the store has, but
    // the move could bring back what a removal took out.
    let files = site.open().await;
    let trace = json!({ "traceId": format!("{:032x}", 74) });
    let list = site.ask(&files, bad, "ListTraces", trace).await;
    assert_eq!((list.status, list.body["rows"].as_array().unwrap().len()), (StatusCode::OK, 1));
    for method in COUNTS {
        assert_eq!(site.ask(&files, bad, method, json!({})).await.status, StatusCode::OK, "{method}");
    }
    for method in CHANGES {
        assert_eq!(site.ask(&files, bad, method, json!({})).await.body["message"], MOVES, "{method}");
    }
    assert_eq!(site.finish(&files, 1).await, [bad]);
    assert_eq!((site.count("spans", bad), site.outcome(bad).await.2), (150, String::new()));
}

const COUNTS: [&str; 3] = ["CountConnectorSpans", "ListConnectorSpanGroups", "ListTraceIds"];
const CHANGES: [&str; 2] = ["DeleteConnectorSpans", "RelabelConnectorSpans"];
const MOVES: &str = "The earlier traces of this project are being moved. Try again later.";

#[tokio::test(flavor = "multi_thread")]
async fn reads_answer_while_a_file_moves_and_a_removal_waits() {
    let _new = COLLECTORS.read().await;
    let site = Site::new().await;
    let project = site.project().await;
    site.write_many(project, 300, 0);
    let new = "UPDATE spans SET received_at_ms = epoch_ms(now()) WHERE start_time_ns = 5000";
    site.write(project).execute_batch(new).unwrap();
    let mut files = site.open().await;
    files.limits.request = Duration::from_secs(1);
    let traces = async |number: i64| {
        let trace = json!({ "traceId": format!("{number:032x}") });
        let list = site.ask(&files, project, "ListTraces", trace).await;
        assert_eq!(list.status, StatusCode::OK, "{}", list.body);
        list.body["rows"].as_array().map_or(0, Vec::len)
    };
    // The first request waits for a while, and nothing comes. The next ones do not wait.
    let asked = Instant::now();
    assert_eq!(traces(2).await, 0);
    assert!(asked.elapsed() >= Duration::from_secs(1));
    let asked = Instant::now();
    assert_eq!(traces(2).await, 0);
    assert!(asked.elapsed() < Duration::from_secs(1), "a later request waited");

    assert!(site.step(&files).await.worked);
    assert_eq!((traces(2).await, traces(3).await), (1, 0));
    for method in COUNTS.into_iter().chain(CHANGES) {
        let refused = site.ask(&files, project, method, json!({})).await;
        assert_eq!(refused.status, StatusCode::SERVICE_UNAVAILABLE, "{method}");
        assert_eq!(refused.body["message"], MOVES);
    }
    site.finish(&files, 1).await;
    assert_eq!(traces(3).await, 1);
    // Without groups it has nothing to change.
    for method in COUNTS.into_iter().chain(["RelabelConnectorSpans"]) {
        assert_eq!(site.ask(&files, project, method, json!({})).await.status, StatusCode::OK);
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn a_file_with_a_row_that_nobody_can_read_is_given_up() {
    let _new = COLLECTORS.read().await;
    let site = Site::new().await;
    let project = site.project().await;
    site.write_many(project, 250, 0);
    // Its text is missing. It comes after the first commit.
    site.write(project)
        .execute_batch("UPDATE spans SET attributes = '{\"$text\":[7,9]}' WHERE start_time_ns = 100000")
        .unwrap();
    let mut files = site.open().await;
    files.limits.rest = Duration::from_millis(1);
    let began = Instant::now();
    while site.outcome(project).await.2.is_empty() {
        assert!(began.elapsed() < Duration::from_secs(30), "it is tried again and again");
        site.step(&files).await;
    }
    let (moved, _, error) = site.outcome(project).await;
    assert!(!moved && error.contains("text 7 is missing"), "{error}");
    assert_eq!(incidents(project), 1);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_request_waits_for_its_project_which_goes_first() {
    let _new = COLLECTORS.read().await;
    let site = Site::new().await;
    let (large, small, deleted) = (site.project().await, site.project().await, Uuid::new_v4());
    site.write_many(large, 150, 0);
    site.write_many(small, 10, 0);
    site.write_many(deleted, 10, 0);
    let files = site.open().await;
    let asked = Instant::now();
    files.ensure_moved(Uuid::new_v4()).await.unwrap();
    assert!(asked.elapsed() < Duration::from_millis(100));

    let request = tokio::spawn({
        let files = files.clone();
        async move { files.ensure_moved(large).await.unwrap() }
    });
    tokio::time::sleep(Duration::from_millis(500)).await;
    assert!(!request.is_finished());
    assert!(site.step(&files).await.worked);
    assert!(site.is_recent(large).await && !site.is_recent(small).await);
    request.await.unwrap();
    assert_eq!(site.finish(&files, 2).await, [small, large]);
    assert_eq!(site.count("spans", deleted), 0, "nobody can read what a deleted project left");
}

#[tokio::test(flavor = "multi_thread")]
async fn work_waits_for_the_last_days_of_its_project() {
    let _new = COLLECTORS.read().await;
    let site = Site::new().await;
    let project = site.project().await;
    site.write_many(project, 10, 0);
    let files = site.open().await;
    let change = async |sql: &str| {
        sqlx::query(sql).bind(project).execute(&site.pool).await.unwrap();
    };
    change(
        "INSERT INTO overbae_tracework (kind, project_id, key, due_at, attempts, state)
         VALUES ('signals', $1, 'trace:1', now(), 2, '{\"left\": 1}')",
    )
    .await;
    // The seconds until someone takes it, if it is there.
    let work = async || -> Option<(f64, i16, Value)> {
        let work = "SELECT extract(epoch FROM due_at - now())::float8, attempts, state
                    FROM overbae_tracework WHERE project_id = $1 AND NOT held";
        sqlx::query_as(work).bind(project).fetch_optional(&site.pool).await.unwrap()
    };
    let (stop, stopped) = watch::channel(false);
    let pg = common::pg().await;
    let judging = tokio::spawn(signaler::run(site.lake.clone(), pg, files.clone(), stopped));
    let began = Instant::now();
    let (seconds, attempts, state) = loop {
        assert!(began.elapsed() < Duration::from_secs(30), "nobody put it back");
        match work().await {
            Some(work) if work.0 > 0.0 => break work,
            _ => tokio::time::sleep(Duration::from_millis(50)).await,
        }
    };
    assert!((20.0..=30.0).contains(&seconds), "{seconds}");
    assert_eq!((attempts, state), (2, json!({ "left": 1 })));

    assert!(site.step(&files).await.worked);
    change("UPDATE overbae_tracework SET due_at = now() WHERE project_id = $1").await;
    let left = async || -> i64 {
        let left = "SELECT count(*) FROM overbae_tracework WHERE project_id = $1";
        sqlx::query_scalar(left).bind(project).fetch_one(&site.pool).await.unwrap()
    };
    while left().await > 0 {
        assert!(began.elapsed() < Duration::from_secs(60), "nobody took it");
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    stop.send(true).unwrap();
    judging.await.unwrap();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_moved_file_moves_again_only_when_the_release_before_wrote_to_it() {
    let _new = COLLECTORS.read().await;
    let site = Site::new().await;
    let project = site.project().await;
    site.write_many(project, 10, 4);
    let event = |key: &str| {
        format!(
            "INSERT INTO signal_events VALUES ('sig_{key}', 'errors', 'low', 'agent', '', '{{}}', 't',
                 NULL, '{key}', 1, NULL);"
        )
    };
    site.write(project).execute_batch(&event("a")).unwrap();
    assert_eq!(site.finish(&site.open().await, 1).await, [project]);
    let files = site.open().await;
    assert_eq!(site.step(&files).await, Step::default());
    assert!(files.is_moved(project).await.unwrap().0);

    sqlx::query("UPDATE overbae_tracesignal SET seen_at_ms = 5 WHERE project_id = $1")
        .bind(project)
        .execute(&site.pool)
        .await
        .unwrap();
    // Someone went back to the release before. A span came again, and one is new.
    let conn = site.write(project);
    conn.execute_batch("DELETE FROM spans WHERE start_time_ns = 3000").unwrap();
    for number in [3, 10] {
        let mut span = span(&format!("{:032x}", number / 2), &format!("{number:016x}"), None, json!({}));
        (span.start_time_ns, span.name, span.received_at_ms) = (number * 1_000, "again".into(), 6);
        write_span(&conn, &span);
    }
    conn.execute_batch(&format!(
        "INSERT INTO eval_scores VALUES ('span', 'x', 'x', 1.0, '{{}}', 100); {}",
        event("b")
    ))
    .unwrap();
    drop(conn);

    let files = site.open().await;
    assert!(!files.is_moved(project).await.unwrap().0);
    assert_eq!(site.finish(&files, 1).await, [project]);
    assert_eq!((site.count("spans", project), site.count("logs", project)), (11, 4));
    assert_eq!(site.count("scores", project), 1);
    let again = site.stored(&format!(
        "SELECT start_ns FROM spans WHERE project = '{project}'::UUID AND name = 'again' ORDER BY 1"
    ));
    assert_eq!(again, [json!({ "start_ns": 3000 }), json!({ "start_ns": 10_000 })]);
    let seen: Vec<Option<i64>> = sqlx::query_scalar(
        "SELECT seen_at_ms FROM overbae_tracesignal WHERE project_id = $1 ORDER BY dedupe_key",
    )
    .bind(project)
    .fetch_all(&site.pool)
    .await
    .unwrap();
    assert_eq!(seen, [Some(5), None]);
}

/// The locks of an earlier collector: collector 1 of 2, and one from before there were several.
const EARLIER_LOCKS: [&str; 2] = [
    "SELECT pg_try_advisory_lock_shared(1331055940) AND bool_and(pg_try_advisory_lock(
         (1331055940::bigint << 32) | slot)) FROM generate_series(1, 15, 2) slot",
    "SELECT pg_try_advisory_lock(1331055940)",
];

async fn take(session: &mut PgConnection, locks: &str) -> bool {
    let taken: bool = sqlx::query_scalar(locks).fetch_one(&mut *session).await.unwrap();
    if !taken {
        sqlx::query("SELECT pg_advisory_unlock_all()").execute(session).await.unwrap();
    }
    taken
}

async fn earlier_collector(locks: &str) -> PgConnection {
    let mut session = PgConnection::connect(&database_url()).await.unwrap();
    while !take(&mut session, locks).await {
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    session
}

#[tokio::test(flavor = "multi_thread")]
async fn nothing_moves_until_every_earlier_collector_is_gone() {
    let _alone = COLLECTORS.write().await;
    let site = Site::new().await;
    let (project, late) = (site.project().await, site.project().await);
    site.write_many(project, 10, 4);
    let (one, two) = (site.open().await, site.open().await);
    let [slots, whole] = EARLIER_LOCKS;
    let mut earlier = earlier_collector(whole).await;
    assert_eq!(site.step(&one).await, Step::default());
    earlier.close().await.unwrap();

    earlier = earlier_collector(slots).await;
    assert_eq!(site.step(&one).await, Step::default());
    let mut both = JoinSet::new();
    for files in [one.clone(), two] {
        both.spawn(async move { files.wait_for_old_collectors().await.unwrap() });
    }
    let early = tokio::time::timeout(Duration::from_millis(1_500), both.join_next()).await;
    assert!(early.is_err(), "a new collector did not wait");
    let no_files = OldFiles::open("/nowhere".into(), site.pool.clone(), site.lake.clone()).await.unwrap();
    no_files.wait_for_old_collectors().await.unwrap();

    // Until it stops it can make another file.
    site.write_many(late, 10, 0);
    earlier.close().await.expect("nobody ended a collector that runs");
    tokio::time::timeout(Duration::from_secs(5), both.join_all()).await.expect("both go on");
    assert!(site.step(&one).await.worked);
    assert!(!one.is_moved(late).await.unwrap().0, "the late file was not found");

    // As long as a new one runs, no earlier one starts.
    for locks in EARLIER_LOCKS {
        let mut again = PgConnection::connect(&database_url()).await.unwrap();
        assert!(!take(&mut again, locks).await);
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn the_session_of_a_dead_collector_is_ended_and_a_request_does_not_wait_for_ever() {
    let _alone = COLLECTORS.write().await;
    let site = Site::new().await;
    let project = site.project().await;
    site.write_many(project, 10, 4);
    let _dead = earlier_collector(EARLIER_LOCKS[0]).await;
    let mut files = site.open().await;
    (files.limits.silent, files.limits.request) = (Duration::from_secs(2), Duration::from_secs(1));
    let began = Instant::now();
    let answered = async {
        files.ensure_moved(project).await.unwrap();
        began.elapsed().as_secs()
    };
    let (waited, answered) = tokio::join!(files.wait_for_old_collectors(), answered);
    waited.unwrap();
    assert_eq!(answered, 1);
    assert!((2..5).contains(&began.elapsed().as_secs()), "{:?}", began.elapsed());
    assert!(site.step(&files).await.worked);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_file_that_another_process_has_open_moves_later() {
    if let Ok(path) = std::env::var("HOLD_OLD_FILE") {
        let _conn = Connection::open(path).unwrap();
        println!("holds it");
        std::thread::sleep(Duration::from_secs(60));
        return;
    }
    let _new = COLLECTORS.read().await;
    let site = Site::new().await;
    let (held, free) = (site.project().await, site.project().await);
    site.write_many(held, 10, 0);
    site.write_many(free, 20, 0);
    let mut holder = Command::new(std::env::current_exe().unwrap())
        .args(["--exact", "--nocapture", "a_file_that_another_process_has_open_moves_later"])
        .env("HOLD_OLD_FILE", site.path(held))
        .stdout(std::process::Stdio::piped())
        .spawn()
        .unwrap();
    let output = std::io::BufReader::new(holder.stdout.take().unwrap());
    std::io::BufRead::lines(output).find(|line| line.as_ref().unwrap().contains("holds it")).unwrap().unwrap();
    let files = site.open().await;
    assert_eq!(site.finish(&files, 1).await, [free]);
    assert_eq!(site.outcome(held).await.0, false);
    holder.kill().unwrap();
    holder.wait().unwrap();
    assert_eq!(site.finish(&files, 1).await, [held]);
}

/// The columns that `spans` had before texts were stored apart.
const FIRST_COLUMNS: &str = "span_id, trace_id, parent_span_id, name, kind, start_time_ns,
    end_time_ns, duration_ns, status_code, status_message, service_name, resource_attrs, scope_name,
    scope_version, attributes, events, links, usage, total_tokens, cost, cache_read_tokens, model,
    received_at_ms";

/// Spans with whole texts, some of which look like the place of a text apart.
fn whole_spans() -> Vec<SpanRecord> {
    let mut spans = awkward_spans();
    spans[3].status_message = "{\"$text\":[1,5]}".into();
    spans[3].events = json!({ "$text": [1, 5] });
    spans
}

fn write_whole(conn: &Connection, table: &str, span: &SpanRecord) {
    conn.execute(
        &format!("INSERT INTO {table} ({FIRST_COLUMNS}) VALUES (?{})", ", ?".repeat(22)),
        params![
            span.span_id,
            span.trace_id,
            span.parent_span_id,
            span.name,
            span.kind,
            span.start_time_ns,
            span.end_time_ns,
            span.duration_ns,
            span.status_code,
            span.status_message,
            span.service_name,
            span.resource_attrs.to_string(),
            span.scope_name,
            span.scope_version,
            span.attributes.to_string(),
            span.events.to_string(),
            span.links.to_string(),
            span.usage.slice.as_ref().map(Value::to_string),
            span.usage.total_tokens,
            span.usage.cost,
            span.usage.cache_read_tokens,
            span.usage.model,
            span.received_at_ms,
        ],
    )
    .unwrap();
}

fn log_line(body: &str) -> String {
    format!(
        "(1, 1, NULL, NULL, 9, 'INFO', to_json('{body}'), 'agent', '{{}}', '', '', '{{}}', 8)"
    )
}

#[tokio::test(flavor = "multi_thread")]
async fn a_file_from_before_texts_were_stored_apart_arrives_with_the_latest_copy_of_each_span() {
    let _new = COLLECTORS.read().await;
    let site = Site::new().await;
    let project = site.project().await;
    let conn = site.write(project);
    conn.execute_batch(&format!(
        "CREATE TABLE first AS SELECT {FIRST_COLUMNS} FROM spans; DROP TABLE spans;
         ALTER TABLE first RENAME TO spans; DROP TABLE texts; DROP TABLE layout; DROP TABLE old_rows;
         DROP TABLE eval_scores; DROP TABLE span_evals; DROP TABLE trajectory_evals;
         INSERT INTO logs VALUES {}",
        log_line("first")
    ))
    .unwrap();
    let mut spans = whole_spans();
    let mut earlier = spans[1].clone();
    (earlier.name, earlier.received_at_ms) = ("an earlier copy".into(), 7);
    let mut later = spans[2].clone();
    (later.name, later.received_at_ms) = ("a later copy".into(), later.received_at_ms + 1);
    for span in [&spans[0], &earlier, &spans[1], &spans[2], &later, &spans[3]] {
        write_whole(&conn, "spans", span);
    }
    drop(conn);
    spans[2] = later;

    assert_eq!(site.finish(&site.open().await, 1).await, [project]);
    site.assert_spans(project, &spans);
    assert_eq!(site.count("logs", project), 1);
}

#[tokio::test(flavor = "multi_thread")]
async fn rows_that_the_release_before_had_not_converted_arrive_too() {
    let _new = COLLECTORS.read().await;
    let site = Site::new().await;
    let project = site.project().await;
    let conn = site.write(project);
    conn.execute_batch(
        "ALTER TABLE spans RENAME TO old_spans; CREATE TABLE spans AS FROM old_spans;
         ALTER TABLE logs RENAME TO old_logs; CREATE TABLE logs AS FROM old_logs;
         CREATE TABLE old_span_evals AS FROM span_evals;
         CREATE INDEX old_spans_key ON old_spans (span_id);
         INSERT INTO old_rows VALUES ('spans', 3), ('logs', 1);",
    )
    .unwrap();
    // The last two rows are converted. The second span arrived again meanwhile, and the copy that
    // waits is an earlier one.
    let mut spans = whole_spans();
    let mut earlier = spans[1].clone();
    earlier.received_at_ms -= 1;
    spans[1].attributes["again"] = json!(true);
    for span in [&spans[0], &earlier, &spans[2], &spans[3], &spans[1]] {
        write_whole(&conn, "old_spans", span);
    }
    write_span(&conn, &spans[1]);
    spans[3].status_message = "as it was converted".into();
    write_span(&conn, &spans[3]);
    conn.execute_batch(&format!(
        "INSERT INTO old_logs VALUES {}, {}; INSERT INTO logs VALUES {};
         INSERT INTO eval_scores VALUES ('span', 's1', 't1', 0.5, '{{}}', 100),
             ('span', 's2', 't1', 0.5, '{{}}', 101);
         INSERT INTO span_evals BY NAME SELECT 's1' AS span_id, 't1' AS trace_id, 'new' AS fingerprint,
             TRUE AS has_score, '{{}}' AS metrics, '{{}}' AS partial, 100 AS updated_at_ms;
         INSERT INTO old_span_evals BY NAME SELECT id AS span_id, 't1' AS trace_id, 'old' AS fingerprint,
             TRUE AS has_score, '{{}}' AS metrics, '{{}}' AS partial, ms AS updated_at_ms
             FROM (VALUES ('s1', 100), ('s2', 101)) v(id, ms);",
        log_line("waits"), log_line("converted"), log_line("converted")
    ))
    .unwrap();
    drop(conn);

    assert_eq!(site.finish(&site.open().await, 1).await, [project]);
    site.assert_spans(project, &spans);
    let of_project = format!("WHERE project = '{project}'::UUID");
    assert_eq!(
        site.stored(&format!("SELECT body FROM logs {of_project} ORDER BY body")),
        [json!({ "body": "\"converted\"" }), json!({ "body": "\"waits\"" })]
    );
    assert_eq!(
        site.stored(&format!("SELECT fingerprint FROM scores {of_project} ORDER BY created_at_ms")),
        [json!({ "fingerprint": "new" }), json!({ "fingerprint": "old" })]
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn rows_that_take_more_than_the_memory_arrive_too() {
    let _new = COLLECTORS.read().await;
    let site = Site::new().await;
    let project = site.project().await;
    let conn = site.write(project);
    // DuckDB reads these rows together or, through the index, each one alone.
    conn.execute_batch(
        "ALTER TABLE spans RENAME TO old_spans; CREATE TABLE spans AS FROM old_spans;
         INSERT INTO old_spans BY NAME
         SELECT 'w' || i AS span_id, 'wide' AS trace_id, 'wide' AS name, 1 AS kind, i AS start_time_ns,
             i AS end_time_ns, 0 AS duration_ns, 1 AS status_code, '' AS status_message,
             '' AS service_name, '{}' AS resource_attrs, '' AS scope_name, '' AS scope_version,
             json_object('i', i, 'text', array_to_string(list_transform(range(100000),
                 lambda j: md5((i * 1000003 + j)::VARCHAR)), ' ')) AS attributes,
             '[]' AS events, '[]' AS links, 5 AS received_at_ms
         FROM range(9) r(i);
         CREATE INDEX old_spans_key ON old_spans (span_id);",
    )
    .unwrap();
    let spans = awkward_spans();
    for span in &spans {
        write_span(&conn, span);
    }
    drop(conn);

    let mut files = site.open().await;
    files.limits.memory_bytes = 28 << 20;
    assert_eq!(site.finish(&files, 1).await, [project]);
    site.assert_spans(project, &spans);
    let wide = site.lake.trace_spans(project, "wide", 20).unwrap();
    assert_eq!(wide.len(), 9);
    for (number, span) in wide.iter().enumerate() {
        assert_eq!(span.attributes["i"], number);
        assert_eq!(span.attributes["text"].as_str().unwrap().len(), 33 * 100_000 - 1);
    }
}
