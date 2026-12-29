//! Scores the traces that the loader noted. Every collector does, many traces of many projects at
//! once. The results go into the inbox like everything else, and the work on a trace stays until
//! the store holds them: whoever looks at the trace next sees what was paid for already.

use std::{
    collections::{HashMap, HashSet},
    future::Future,
    iter,
    sync::{Arc, Mutex},
    time::{Duration, Instant},
};

use anyhow::{Context, Result};
use controlplane::{
    Claim, Kind, PgControlPlaneStore, PgProjectEvalConfig, WorkKind, WorkQueue,
    signals::without_nul,
};
use duckdb::Connection;
use evals::{
    ChoiceAnswer, ChoiceQuestion, DecisionBackend, DecisionError, EvalMatrixRow, EvalRowType,
    Next, OpenRouterJevClient, ProjectChecks, ProviderSpend, SpendQueue, Unanswered,
    default_catalog_rows,
    jev::BoxFuture,
    judge_trace,
    model::TRACE_SPAN_CAP,
    span::NOT_ASKED,
};
use otel::{
    Lake,
    read::{During, of_projects, spans::visit_spans, text_list},
};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use tokio::sync::{OnceCell, Semaphore, watch};
use trace_types::{ScoreRecord, SpanRecord};
use uuid::Uuid;

use crate::{
    ingest::{Intake, now_ms},
    loader::blocking,
    old_files::OldFiles,
    worker::{Taken, put_back, take_rounds},
};

/// Traces that are judged at the same time.
const TRACES: usize = 256;
/// Traces with less text than this are read together. The others wait for room, one by one.
const SMALL_BYTES: i64 = 256 * 1024;
/// The text of larger traces that is in memory at the same time.
const ROOM_BYTES: i64 = 64 * 1024 * 1024;
/// Of a trace with more text than this only the first spans are judged.
const TRACE_BYTES: i64 = ROOM_BYTES / 2;
/// Queries of the scorer that run at the same time.
const READS: usize = 2;
/// Changed checks and new credits count after this.
pub const PROJECT_TTL: Duration = Duration::from_secs(5);
/// After the first and the second time that the judge did not answer.
const ASK_AGAIN: [Duration; 2] = [Duration::from_secs(30), Duration::from_secs(5 * 60)];
/// The scores that a collector left in the inbox when it stopped are in the store after this.
const LOADED_AFTER: Duration = Duration::from_secs(60);
/// A trace of a project without credits is looked at this often, for this long.
const CREDITS_AGAIN: Duration = Duration::from_secs(60 * 60);
const CREDITS_FOR_MS: i64 = 7 * 24 * 60 * 60 * 1_000;

/// Scores traces until `stop`. The traces it is at then are finished or put back with their answers.
pub async fn run(
    lake: Lake,
    pg: PgControlPlaneStore,
    intake: Intake,
    judges: Arc<OpenRouterJevClient>,
    old_files: OldFiles,
    stop: watch::Receiver<bool>,
) {
    let queue = WorkQueue::new(pg.pool().clone(), WorkKind::Score);
    let scorer = Arc::new(Scorer {
        lake,
        pg,
        intake,
        judges,
        queue: queue.clone(),
        projects: Mutex::default(),
        reads: Semaphore::new(READS),
        room: Semaphore::new((ROOM_BYTES / 1024) as usize),
        stop: stop.clone(),
    });
    take_rounds(&queue, &old_files, TRACES, stop, |taken| {
        tokio::spawn(Arc::clone(&scorer).round(taken));
    })
    .await;
}

struct Scorer {
    lake: Lake,
    pg: PgControlPlaneStore,
    intake: Intake,
    judges: Arc<OpenRouterJevClient>,
    queue: WorkQueue,
    projects: Mutex<HashMap<Uuid, (Instant, Arc<OnceCell<Arc<Project>>>)>>,
    reads: Semaphore,
    /// In kilobytes.
    room: Semaphore,
    stop: watch::Receiver<bool>,
}

struct Project {
    is_active: bool,
    can_spend: bool,
    checks: ProjectChecks,
}

/// What the work on a trace carries from one look to the next.
#[derive(Debug, Default, Serialize, Deserialize)]
#[serde(default)]
struct State {
    unanswered: Unanswered,
    /// Since when the project had no credits at any look.
    #[serde(skip_serializing_if = "Option::is_none")]
    no_credits_since_ms: Option<i64>,
}

impl State {
    fn of(claim: &Claim) -> Self {
        serde_json::from_value(claim.state.clone()).unwrap_or_default()
    }
}

/// A trace as the store has it.
#[derive(Default)]
struct Stored {
    first_ns: i64,
    last_ns: i64,
    bytes: i64,
    capability_id: Option<String>,
    /// None yet for a large trace, which is read once there is room for it.
    spans: Vec<SpanRecord>,
    /// The latest score of each span, and of the trace.
    scores: Vec<ScoreRecord>,
}

type Traces = HashMap<(Uuid, String), Stored>;

impl Scorer {
    async fn round(self: Arc<Self>, taken: Vec<Arc<Taken>>) {
        let (mut ready, mut projects) = (Vec::new(), Vec::new());
        for taken in taken {
            match self.without_reading(&taken.claim).await {
                Ok(Some(project)) => {
                    ready.push(taken);
                    projects.push(project);
                }
                Ok(None) => {}
                Err(error) => put_back(&self.queue, &taken.claim, &error).await,
            }
        }
        let key = |taken: &Arc<Taken>| (taken.claim.project, taken.claim.key.clone());
        let mut stored = match self.read(ready.iter().map(key).collect(), SMALL_BYTES).await {
            Ok(stored) => stored,
            Err(error) => {
                for taken in &ready {
                    put_back(&self.queue, &taken.claim, &error).await;
                }
                return;
            }
        };
        for (taken, project) in ready.into_iter().zip(projects) {
            let trace = stored.remove(&key(&taken));
            let scorer = Arc::clone(&self);
            tokio::spawn(async move {
                // On a task of its own, so that a panic is a failure like others.
                let look = tokio::spawn({
                    let (scorer, taken) = (Arc::clone(&scorer), Arc::clone(&taken));
                    async move { scorer.look(&taken.claim, &project, trace).await }
                });
                if let Err(error) = look.await.context("judging panicked").flatten() {
                    put_back(&scorer.queue, &taken.claim, &error).await;
                }
            });
        }
    }

    /// The project of a trace, or `None` when there is nothing to do for the trace now.
    async fn without_reading(&self, claim: &Claim) -> Result<Option<Arc<Project>>> {
        let project = self.project(claim.project).await?;
        if !project.is_active {
            self.queue.done(iter::once(claim)).await?;
            return Ok(None);
        }
        let state = State::of(claim);
        match state.no_credits_since_ms {
            Some(since_ms) if !project.can_spend => {
                if now_ms() - since_ms < CREDITS_FOR_MS {
                    self.leave(claim, CREDITS_AGAIN, &state).await?;
                } else {
                    self.queue.done(iter::once(claim)).await?;
                }
                Ok(None)
            }
            _ => Ok(Some(project)),
        }
    }

    /// One look at one trace. It ends the work, or leaves it with what the next look needs.
    async fn look(&self, claim: &Claim, project: &Project, trace: Option<Stored>) -> Result<()> {
        // A connector that was removed takes its traces with it.
        let Some(mut trace) = trace else {
            return Ok(self.queue.done(iter::once(claim)).await?);
        };
        if !project.can_spend {
            return self.say_no_credits(claim, trace).await;
        }
        let mut room = None;
        if trace.spans.is_empty() {
            let kilobytes = (trace.bytes.min(TRACE_BYTES) / 1024) as u32;
            room = Some(self.room.acquire_many(kilobytes).await?);
            if *self.stop.borrow() {
                return self.leave(claim, Duration::ZERO, &State::of(claim)).await;
            }
            let key = (claim.project, claim.key.clone());
            let mut read = self.read(vec![key.clone()], i64::MAX).await?;
            trace = read.remove(&key).unwrap_or_default();
        }
        let judges = PaidJudges::new(self, claim.project);
        let before = State::of(claim).unanswered;
        let judging = judge_trace(
            &judges, &project.checks, &trace.spans, &trace.scores, before, claim.is_changed,
        );
        let judged = judging.await;
        drop((trace, room));
        let stored = self.keep(claim.project, &judged.records).await?;
        let (wait, unanswered) = match judged.next {
            Next::Finished if stored => return Ok(self.queue.done(iter::once(claim)).await?),
            Next::Finished => (Duration::ZERO, Unanswered::default()),
            Next::AwaitRoot(wait) => (wait, Unanswered::default()),
            // The next collector asks what this one did not ask any more.
            Next::Ask(unanswered) if *self.stop.borrow() => (Duration::ZERO, unanswered),
            Next::Ask(unanswered) => {
                let asked = unanswered.attempts().saturating_sub(1) as usize;
                (ASK_AGAIN[asked.min(ASK_AGAIN.len() - 1)], unanswered)
            }
        };
        // The next look must find the scores in the store.
        let wait = if stored { wait } else { wait.max(LOADED_AFTER) };
        self.leave(claim, wait, &State { unanswered, no_credits_since_ms: None }).await
    }

    /// Says why the trace has no score, unless it has a result from before.
    async fn say_no_credits(&self, claim: &Claim, trace: Stored) -> Result<()> {
        let has_result = trace.scores.iter().any(|score| {
            score.span_id.is_none() && (score.score.is_some() || score.metrics != json!({}))
        });
        if !has_result {
            let record = ScoreRecord {
                trace_id: claim.key.clone(),
                start_ns: trace.first_ns,
                capability_id: trace.capability_id,
                metrics: json!({}),
                reason: "The project has no credits.".into(),
                created_at_ms: now_ms(),
                ..ScoreRecord::default()
            };
            self.keep(claim.project, &[record]).await?;
        }
        let state = State { no_credits_since_ms: Some(now_ms()), ..State::of(claim) };
        self.leave(claim, CREDITS_AGAIN, &state).await
    }

    /// Hands new scores to the loader and waits until the store holds them. `false` when the
    /// collector stops before that.
    async fn keep(&self, project: Uuid, records: &[ScoreRecord]) -> Result<bool> {
        if records.is_empty() {
            return Ok(true);
        }
        let body = serde_json::to_vec(records)?;
        let receipt = insist(|| self.intake.put(project, Kind::Scores, body.clone())).await?;
        let is_loaded = || async { Ok(self.intake.inbox.is_loaded(project, receipt).await?) };
        let mut stop = self.stop.clone();
        while !insist(is_loaded).await? {
            if *stop.borrow_and_update() {
                return Ok(false);
            }
            let _ = tokio::time::timeout(Duration::from_millis(250), stop.changed()).await;
        }
        Ok(true)
    }

    async fn leave(&self, claim: &Claim, wait: Duration, state: &State) -> Result<()> {
        let state = without_nul(serde_json::to_value(state)?);
        insist(|| async { Ok(drop(self.queue.later(claim, wait, 0, &state).await?)) }).await
    }

    /// The project's settings. Traces that ask at the same time share one answer.
    async fn project(&self, id: Uuid) -> Result<Arc<Project>> {
        let known = {
            let mut projects = self.projects.lock().unwrap_or_else(|p| p.into_inner());
            projects.retain(|_, (since, _)| since.elapsed() < PROJECT_TTL);
            let (_, known) = projects.entry(id).or_insert_with(|| (Instant::now(), Arc::default()));
            Arc::clone(known)
        };
        let project = known.get_or_try_init(|| async {
            anyhow::Ok(Arc::new(Project {
                is_active: self.pg.project_is_active(id).await?,
                can_spend: self.pg.can_spend(id).await?,
                checks: checks_of(id, self.pg.load_project_eval_config(id).await?),
            }))
        });
        project.await.cloned()
    }

    /// These traces with their scores, and the spans of those that have at most `whole_up_to`
    /// bytes of text. One that the store does not have is left out.
    async fn read(&self, keys: Vec<(Uuid, String)>, whole_up_to: i64) -> Result<Traces> {
        if keys.is_empty() {
            return Ok(Traces::new());
        }
        let _one_of_few = self.reads.acquire().await?;
        let lake = self.lake.clone();
        blocking(move || {
            let reader = lake.reader()?;
            // One snapshot for all statements.
            let conn = reader.unchecked_transaction()?;
            read_traces(&conn, &keys, whole_up_to)
        })
        .await
    }
}

fn read_traces(conn: &Connection, keys: &[(Uuid, String)], whole_up_to: i64) -> Result<Traces> {
    let projects = of_projects(keys.iter().map(|(project, _)| *project));
    let mut traces = Traces::new();
    let mut found = conn.prepare(&format!(
        "SELECT project, trace_id, first_ns, last_ns, bytes, capability_id FROM traces
         WHERE {projects} AND trace_key IN (SELECT md5_number_lower(unnest(?::VARCHAR[])))"
    ))?;
    let mut found = found.query([text_list(keys.iter().map(|(_, id)| id))])?;
    while let Some(row) = found.next()? {
        let trace = Stored {
            first_ns: row.get(2)?,
            last_ns: row.get(3)?,
            bytes: row.get(4)?,
            capability_id: row.get(5)?,
            ..Stored::default()
        };
        traces.insert((row.get(0)?, row.get(1)?), trace);
    }
    // Two projects can have a trace with the same ID.
    let wanted: HashSet<&(Uuid, String)> = keys.iter().collect();
    traces.retain(|key, _| wanted.contains(key));
    let during = |traces: &Traces, up_to: i64| {
        let read = || traces.values().filter(|trace| trace.bytes <= up_to);
        let first_ns = read().map(|trace| trace.first_ns).min()?;
        let last_ns = read().map(|trace| trace.last_ns).max()?;
        Some(During { first_ns, last_ns })
    };
    if let Some(time) = during(&traces, whole_up_to) {
        let scope = format!("{projects} AND {}", time.condition());
        let which = format!(
            "trace_id IN (SELECT unnest($1::VARCHAR[]))
             WINDOW in_trace AS (PARTITION BY project, trace_id ORDER BY start_ns, span_id)
             QUALIFY row_number() OVER in_trace <= {TRACE_SPAN_CAP}
                 AND sum(bytes) OVER in_trace - bytes < {TRACE_BYTES}"
        );
        let ids = traces.iter().filter(|(_, trace)| trace.bytes <= whole_up_to);
        let args = vec![text_list(ids.map(|((_, id), _)| id))];
        visit_spans(conn, &scope, &which, args, &mut |project, _, span| {
            // A large trace can have the ID of a small one of another project.
            if let Some(trace) = traces.get_mut(&(project, span.trace_id.clone()))
                && trace.bytes <= whole_up_to
            {
                trace.spans.push(span);
            }
        })?;
    }
    if let Some(time) = during(&traces, i64::MAX) {
        let scope = format!("{projects} AND {}", time.of_scores().condition());
        let mut scores = conn.prepare(&format!(
            "SELECT project, trace_id, span_id, start_ns, is_root, capability_id, score, passed,
                 metrics, reason, fingerprint, span_count, created_at_ms
             FROM scores
             WHERE {scope} AND trace_id IN (SELECT unnest(?::VARCHAR[]))
             QUALIFY row_number() OVER (
                 PARTITION BY project, trace_id, span_id ORDER BY created_at_ms DESC) = 1"
        ))?;
        let mut scores = scores.query([text_list(traces.keys().map(|(_, id)| id))])?;
        while let Some(row) = scores.next()? {
            let Some(trace) = traces.get_mut(&(row.get(0)?, row.get(1)?)) else {
                continue;
            };
            trace.scores.push(ScoreRecord {
                trace_id: row.get(1)?,
                span_id: row.get(2)?,
                start_ns: row.get(3)?,
                is_root: row.get(4)?,
                capability_id: row.get(5)?,
                score: row.get(6)?,
                passed: row.get(7)?,
                metrics: serde_json::from_str(row.get_ref(8)?.as_str()?)?,
                reason: row.get(9)?,
                fingerprint: row.get(10)?,
                span_count: row.get(11)?,
                created_at_ms: row.get(12)?,
            });
        }
    }
    Ok(traces)
}

/// A project that never touched its checks gets those that are on by default.
fn checks_of(id: Uuid, config: PgProjectEvalConfig) -> ProjectChecks {
    let rows = config.enabled_rows.into_iter().filter_map(|row| {
        Some(EvalMatrixRow {
            capability_id: row.capability_id.map(|id| id.to_string()),
            name: row.name,
            row_type: EvalRowType::parse(&row.row_type)?,
            source: row.source,
            span_type: row.span_type,
            span_name: row.span_name,
            // Live rows have no options column. The default scale applies.
            judge_options: None,
        })
    });
    ProjectChecks {
        rows: if config.has_any_rows { rows.collect() } else { default_catalog_rows() },
        capability_descriptions: config
            .capability_descriptions
            .into_iter()
            .map(|(id, description)| (id.to_string(), description))
            .collect(),
        project_id: id.to_string(),
    }
}

/// The platform's judges for one project. What an answer cost is recorded before it is used.
struct PaidJudges {
    judges: OpenRouterJevClient,
    spend: SpendQueue,
    pg: PgControlPlaneStore,
    project: Uuid,
    stop: watch::Receiver<bool>,
}

impl PaidJudges {
    fn new(scorer: &Scorer, project: Uuid) -> Self {
        let judges = scorer.judges.with_judges("", Vec::new());
        Self {
            spend: judges.spend_queue(),
            judges,
            pg: scorer.pg.clone(),
            project,
            stop: scorer.stop.clone(),
        }
    }

    async fn record(&self) {
        let charges = std::mem::take(&mut *self.spend.lock().unwrap_or_else(|p| p.into_inner()));
        if !charges.is_empty() {
            // On a task of its own: it goes on when the look at the trace is given up.
            let _ = tokio::spawn(record_charges(self.pg.clone(), self.project, charges)).await;
        }
    }
}

impl DecisionBackend for PaidJudges {
    fn decide<'a>(
        &'a self,
        project_id: &'a str,
        workload: &'a str,
        contract: &'a str,
        state: &'a Value,
        question: &'a ChoiceQuestion,
    ) -> BoxFuture<'a, Result<ChoiceAnswer, DecisionError>> {
        Box::pin(async move {
            // The collector that comes next asks. The answers so far go with the work.
            if *self.stop.borrow() {
                return Err(DecisionError::retryable(NOT_ASKED));
            }
            let answer =
                self.judges.decide(project_id, workload, contract, state, question).await;
            self.record().await;
            answer
        })
    }

    fn explain<'a>(&'a self, prompt: &'a str) -> BoxFuture<'a, Result<String, String>> {
        Box::pin(async move {
            let answer = self.judges.explain(prompt).await;
            self.record().await;
            answer
        })
    }
}

async fn record_charges(pg: PgControlPlaneStore, project: Uuid, charges: Vec<ProviderSpend>) {
    for charge in charges {
        let ProviderSpend { model, kind, provider_ref, .. } = &charge;
        let Some(usd) = charge.usd else {
            tracing::warn!(project_id = %project, generation = provider_ref, "scoring answer came without a price");
            continue;
        };
        // Charges with the same cause are one charge.
        let cause = if provider_ref.is_empty() {
            Uuid::new_v4().to_string()
        } else {
            provider_ref.clone()
        };
        let (prompt, completion) = (charge.prompt_tokens, charge.completion_tokens);
        let recorded = insist(|| async {
            let recorded = pg.record_scoring_charge(
                project, usd, kind, &cause, model, provider_ref, prompt, completion,
            );
            Ok(recorded.await?)
        });
        if let Err(error) = recorded.await {
            tracing::error!(project_id = %project, usd, model, kind, generation = provider_ref, ?error, "a scoring charge was not recorded");
        }
    }
}

/// Tries for several minutes: what these writes keep was paid for.
pub async fn insist<T, F>(mut write: impl FnMut() -> F) -> Result<T>
where
    F: Future<Output = Result<T>>,
{
    let mut wait = Duration::from_millis(250);
    loop {
        match write().await {
            Err(error) if wait < Duration::from_secs(120) => {
                tracing::warn!(?error, "a write of the scorer failed; it is tried again");
                tokio::time::sleep(wait).await;
                wait *= 2;
            }
            done => return done,
        }
    }
}
