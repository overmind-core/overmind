//! What a test of scoring needs beside the collector: judges that it plays, projects with checks
//! and credits, and a look at what came out.

use std::{
    sync::{Arc, LazyLock, Mutex},
    time::Duration,
};

use axum::{Json, Router, extract::State, http::StatusCode, routing::post};
use controlplane::{AuthRegistry, Kind, PgControlPlaneStore, fixtures};
use evals::{JevClientConfig, OpenRouterJevClient};
use otel::Lake;
use serde_json::{Value, json};
use server::{ingest::Intake, old_files::OldFiles, scorer};
use tokio::{sync::watch, task::JoinHandle};
use trace_types::ScoreRecord;
use uuid::Uuid;

use super::{collector, export_of, judges, now_ns, pg, send, text, waiting};

/// The provider of the judges. What it answers is written in what it is asked about: "wrong" gets
/// a no, "briefly" takes a quarter of a second, "slowly" two seconds and "at length" ten, and the
/// expectation "Status 402" gets that status.
pub struct Judge {
    address: String,
    asked: Mutex<Vec<Value>>,
}

impl Judge {
    /// Runs as long as the runtime of the caller.
    pub async fn start() -> Arc<Self> {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = format!("http://{}", listener.local_addr().unwrap());
        let judge = Arc::new(Self { address, asked: Mutex::default() });
        let app = Router::new()
            .route("/systemone", post(decide))
            .route("/chat/completions", post(explain))
            .with_state(Arc::clone(&judge));
        tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        judge
    }

    /// The expectations it was asked about so far where `words` were in the evidence.
    pub fn asked_about(&self, words: &str) -> Vec<String> {
        let asked = self.asked.lock().unwrap();
        let states = asked.iter().filter(|state| state.to_string().contains(words));
        let mut expectations: Vec<String> =
            states.map(|state| state["expectation"].as_str().unwrap().into()).collect();
        expectations.sort();
        expectations
    }
}

async fn decide(
    State(judge): State<Arc<Judge>>,
    Json(request): Json<Value>,
) -> Result<Json<Value>, StatusCode> {
    let state = request["state"].to_string();
    judge.asked.lock().unwrap().push(request["state"].clone());
    for (word, takes) in [("briefly", 250), ("slowly", 2_000), ("at length", 10_000)] {
        if state.contains(word) {
            tokio::time::sleep(Duration::from_millis(takes)).await;
        }
    }
    let expectation = request["state"]["expectation"].as_str().unwrap();
    if let Some(status) = expectation.strip_prefix("Status ") {
        return Err(status.parse().unwrap());
    }
    let choice = if state.contains("wrong") { "no" } else { "yes" };
    let share = |label: &str| f64::from(u8::from(label == choice));
    Ok(Json(json!({
        "id": format!("gen-{}", Uuid::new_v4()),
        "model": request["model"],
        "answers": { "meets": {
            "type": "choice", "choice": choice, "confidence": 1.0,
            "probabilities": { "yes": share("yes"), "partial": 0.0, "no": share("no") },
        } },
        "usage": { "cost": 0.01, "prompt_tokens": 10, "completion_tokens": 1 },
    })))
}

async fn explain() -> Json<Value> {
    Json(json!({
        "id": format!("gen-{}", Uuid::new_v4()),
        "choices": [{ "message": { "content": "The answer is missing." } }],
        "usage": { "cost": 0.02, "prompt_tokens": 20, "completion_tokens": 5 },
    }))
}

pub struct Scoring {
    pub pg: PgControlPlaneStore,
    pub lake: Lake,
    pub judge: Arc<Judge>,
    intake: Intake,
    old_files: OldFiles,
    app: Router,
}

/// A collector that scores.
pub struct Scorer {
    stop: watch::Sender<bool>,
    running: JoinHandle<()>,
}

impl Scorer {
    /// Returns once it has let go of its work.
    pub async fn stop(self) {
        self.stop.send(true).unwrap();
        self.running.await.unwrap();
    }

    /// It takes no more work, and lets go of none.
    pub async fn die(self) {
        self.running.abort();
        let _ = self.running.await;
    }
}

impl Scoring {
    /// The collector of the tests of a file. Nobody scores yet.
    pub async fn new(judge: Arc<Judge>) -> Self {
        // Credits count only where Stripe is set up.
        static STRIPE: LazyLock<()> =
            LazyLock::new(|| unsafe { std::env::set_var("STRIPE_SECRET_KEY", "test") });
        LazyLock::force(&STRIPE);
        let pg = pg().await;
        let auth = AuthRegistry::new(pg.clone(), b"secret".to_vec(), None).unwrap();
        let collector = collector(&pg, false).await;
        let (lake, intake) = (collector.lake.clone(), collector.intake.clone());
        let old_files = collector.old_files.clone();
        Self { pg, lake, judge, intake, old_files, app: collector.router(auth, judges()) }
    }

    pub fn start_scoring(&self) -> Scorer {
        let config = JevClientConfig {
            api_key: Some("key".into()),
            base_url: self.judge.address.clone(),
            decision_model: "judge/pinned".into(),
            explanation_models: vec!["writer/pinned".into()],
            timeout: Duration::from_secs(20),
            requests_per_minute: 1e9,
            tokens_per_second: 1e12,
        };
        let judges = Arc::new(OpenRouterJevClient::new(config).unwrap());
        let (stop, stopped) = watch::channel(false);
        let (lake, pg, intake) = (self.lake.clone(), self.pg.clone(), self.intake.clone());
        let running = scorer::run(lake, pg, intake, judges, self.old_files.clone(), stopped);
        Scorer { stop, running: tokio::spawn(running) }
    }

    /// A project whose owner has this much credit, with checks: a name, "llm" or "deterministic",
    /// and the sentence or the script.
    pub async fn project(&self, credit: f64, checks: &[(&str, &str, &str)]) -> Uuid {
        let email = format!("scoring-{}@overmind.test", Uuid::new_v4().simple());
        let tenant = fixtures::seed_tenant(&self.pg, &email, false, &["read"]).await.unwrap();
        sqlx::query("UPDATE overbae_project SET owner_id = $1 WHERE id = $2")
            .bind(tenant.user_id)
            .bind(tenant.project_id)
            .execute(self.pg.pool())
            .await
            .unwrap();
        self.add_credit(tenant.project_id, credit).await;
        for (name, kind, source) in checks {
            sqlx::query(
                "INSERT INTO eval_matrix (id, name, type, source, span_type, span_name, enabled,
                     created_at, updated_at, project_id)
                 VALUES (gen_random_uuid(), $1, $2, $3, '', '', TRUE, now(), now(), $4)",
            )
            .bind(name)
            .bind(kind)
            .bind(source)
            .bind(tenant.project_id)
            .execute(self.pg.pool())
            .await
            .unwrap();
        }
        tenant.project_id
    }

    /// Gives a trace a score from before, and returns it as the store has it.
    pub async fn keep_score(&self, project: Uuid, trace: &str, score: f64) -> ScoreRecord {
        let record = ScoreRecord {
            trace_id: format!("{trace:0<32}"),
            start_ns: *BEGIN,
            score: Some(score),
            metrics: json!({ "outcome": { "score": score } }),
            span_count: Some(1),
            ..ScoreRecord::default()
        };
        let body = serde_json::to_vec(&[&record]).unwrap();
        self.intake.put(project, Kind::Scores, body).await.unwrap();
        self.until("it is stored", async || waiting(&self.pg, project).await == 0).await;
        self.scores(project).pop().unwrap()
    }

    pub async fn add_credit(&self, project: Uuid, credit: f64) {
        sqlx::query(
            "INSERT INTO overbae_billingtelemetry (id, user_id, amount, timestamp, service,
                 cause_kind, cause_id, resource, unit, provider_ref, metadata)
             SELECT gen_random_uuid(), owner_id, $1::float8::numeric, now(), 'credit', '', '', '',
                 '', '', '{}'
             FROM overbae_project WHERE id = $2",
        )
        .bind(credit)
        .bind(project)
        .execute(self.pg.pool())
        .await
        .unwrap();
    }

    /// What each answer of the judges cost the project, in cents.
    pub async fn charges(&self, project: Uuid) -> Vec<i64> {
        sqlx::query_scalar(
            "SELECT (-amount * 100)::bigint AS cents FROM overbae_billingtelemetry
             WHERE project_id = $1 AND service = 'scoring' ORDER BY cents",
        )
        .bind(project)
        .fetch_all(self.pg.pool())
        .await
        .unwrap()
    }

    /// Sends spans, waits until they are stored, and lets the time pass until they are scored.
    pub async fn send(&self, project: Uuid, spans: Vec<Value>) {
        let headers = [("x-project-id", project.to_string())];
        let sent = send(&self.app, "/v1/traces", &headers, export_of("agent", spans)).await;
        assert_eq!(sent.status, StatusCode::OK, "{}", sent.body);
        self.until("the spans are stored", async || waiting(&self.pg, project).await == 0).await;
        self.make_due(project).await;
    }

    /// Lets the time pass until the work that waits is due.
    pub async fn make_due(&self, project: Uuid) {
        sqlx::query(
            "UPDATE overbae_tracework SET due_at = now() WHERE project_id = $1 AND NOT held",
        )
        .bind(project)
        .execute(self.pg.pool())
        .await
        .unwrap();
    }

    /// How many traces of a project wait to be scored, and how many of them a collector put back.
    pub async fn work(&self, project: Uuid) -> (i64, i64) {
        sqlx::query_as(
            "SELECT count(*),
                 count(*) FILTER (WHERE NOT held AND due_at > now() AND state <> '{}')
             FROM overbae_tracework WHERE kind = 'score' AND project_id = $1",
        )
        .bind(project)
        .fetch_one(self.pg.pool())
        .await
        .unwrap()
    }

    /// Waits until no trace of the project waits to be scored.
    pub async fn all_scored(&self, project: Uuid) {
        self.until("all is scored", async || self.work(project).await.0 == 0).await;
    }

    /// Every score row of a project, the oldest first.
    pub fn scores(&self, project: Uuid) -> Vec<ScoreRecord> {
        let conn = self.lake.reader().unwrap();
        let mut stmt = conn
            .prepare(
                "SELECT trace_id, span_id, score, passed, metrics, reason, span_count
                 FROM scores WHERE project = ? ORDER BY created_at_ms, span_id NULLS LAST",
            )
            .unwrap();
        let rows = stmt.query_map([project], |row| {
            Ok(ScoreRecord {
                trace_id: row.get(0)?,
                span_id: row.get(1)?,
                score: row.get(2)?,
                passed: row.get(3)?,
                metrics: serde_json::from_str(&row.get::<_, String>(4)?).unwrap(),
                reason: row.get(5)?,
                span_count: row.get(6)?,
                ..ScoreRecord::default()
            })
        });
        rows.unwrap().map(Result::unwrap).collect()
    }

    pub async fn until(&self, what: &str, met: impl AsyncFn() -> bool) {
        for _ in 0..600 {
            if met().await {
                return;
            }
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
        panic!("30 seconds passed before {what}");
    }
}

/// When the traces begin. The same span sent again has the same times.
static BEGIN: LazyLock<i64> = LazyLock::new(|| now_ns() - 10_000_000_000);

/// A span that starts `at` milliseconds into its trace. The trace, the span and its parent are
/// named by the first digits of their IDs.
pub fn span([trace, id, parent]: [&str; 3], at: i64, texts: &[(&str, &str)]) -> Value {
    let start = *BEGIN + at * 1_000_000;
    let parent = if parent.is_empty() { String::new() } else { format!("{parent:0<16}") };
    json!({
        "traceId": format!("{trace:0<32}"),
        "spanId": format!("{id:0<16}"),
        "parentSpanId": parent,
        "name": "step",
        "kind": 1,
        "startTimeUnixNano": start.to_string(),
        "endTimeUnixNano": (start + 1_000_000).to_string(),
        "status": { "code": 1 },
        "attributes": texts.iter().map(|(key, value)| text(key, value)).collect::<Vec<_>>(),
    })
}
