//! Loads what the inbox holds into the telemetry store.
//!
//! Every collector runs this loop and one of them has the turn. A load is one commit in the store,
//! which also holds the IDs of its inbox rows. When the process stops between that commit and the
//! removal of the rows, the next one finds the IDs there and does not load the rows again.

use std::{
    collections::BTreeSet,
    convert::Infallible,
    sync::atomic::Ordering,
    time::{Duration, Instant},
};

use anyhow::{Context, Result};
use controlplane::{Kind, Received, TURN_SECONDS, WorkQueue};
use opentelemetry_proto::tonic::collector::{
    logs::v1::ExportLogsServiceRequest, metrics::v1::ExportMetricsServiceRequest,
    trace::v1::ExportTraceServiceRequest,
};
use otel::{
    Batch, Changed, ConnectorGroup, FILES_TOGETHER, Lake, Position, otlp, read::SCORED_DAYS,
};
use prost::Message;
use serde::Deserialize;
use tokio::sync::watch;
use uuid::Uuid;

use crate::{
    ingest::{Intake, now_ms, unpack},
    old_files::OldFiles,
    trace_days::TraceDays,
};

/// Telemetry in one commit, unless one export alone is larger.
const LOAD_BYTES: i64 = 48 * 1024 * 1024;
/// Every commit makes files, so they come at least this far apart.
const PACE: Duration = Duration::from_millis(500);
/// How often a collector looks for exports that another one received.
const LOOK: Duration = Duration::from_millis(250);
/// A row that fails this often, while the store takes others, is set aside.
const ATTEMPTS: i16 = 5;
/// The turn is renewed this often while the work of a round goes on.
const RENEW: Duration = Duration::from_secs(TURN_SECONDS as u64 / 3);
/// Failed rounds in a row after which someone has to look.
const FAILED_ROUNDS: u32 = 20;
/// How often files that lost many rows are written again, first some minutes after the start.
const REWRITE_EVERY: Duration = Duration::from_secs(24 * 60 * 60);
const REWRITE_FIRST: Duration = Duration::from_secs(10 * 60);

/// A trace is scored once it was quiet for this long, or after `SCORE_AT_MOST` anyway.
const SCORE_QUIET: Duration = Duration::from_secs(10);
const SCORE_AT_MOST: Duration = Duration::from_secs(5 * 60);
const SIGNALS_QUIET: Duration = Duration::from_secs(5);
const SIGNALS_AT_MOST: Duration = Duration::from_secs(60);

pub struct Loader {
    pub lake: Lake,
    pub intake: Intake,
    pub scores: WorkQueue,
    pub signals: WorkQueue,
    pub days: TraceDays,
    pub old_files: OldFiles,
}

/// What the loop knows from one round to the next.
struct State {
    /// `None` after a failure, and while another collector has the turn.
    at: Option<Position>,
    has_turn: bool,
    /// The most rows to load together. It starts with one: the collector before may have ended
    /// because of a row, which has to be found.
    most: usize,
    /// Commits since the small files were looked at.
    commits: usize,
    /// The spans that the parts of a relabel changed so far.
    relabelled: i64,
    /// When files that lost many rows are written again.
    rewrite_at: Instant,
}

#[derive(Deserialize)]
struct Forget {
    credential: String,
}

#[derive(Deserialize)]
struct Relabel {
    credential: String,
    groups: Vec<ConnectorGroup>,
}

impl Loader {
    /// Runs until `stop`, and leaves what it did not get to for another collector.
    pub async fn run(self, mut stop: watch::Receiver<bool>) {
        let me = Uuid::new_v4();
        let rewrite_at = Instant::now() + REWRITE_FIRST;
        let mut state =
            State { at: None, has_turn: false, most: 1, commits: 0, relabelled: 0, rewrite_at };
        let mut failed_rounds = 0;
        while !*stop.borrow() {
            let started = Instant::now();
            let round = tokio::select! {
                worked = self.round(me, &mut state) => worked,
                never = self.keep_turn(me) => match never {},
            };
            let worked = match round {
                Ok(worked) => {
                    failed_rounds = 0;
                    worked
                }
                Err(error) => {
                    failed_rounds += 1;
                    if failed_rounds == FAILED_ROUNDS {
                        tracing::error!(?error, "received telemetry cannot be stored");
                    } else {
                        tracing::warn!(?error, "loading telemetry failed; it is tried again");
                    }
                    false
                }
            };
            let pause = match (worked, failed_rounds) {
                (true, _) => PACE.saturating_sub(started.elapsed()),
                (false, 0) => LOOK,
                (false, rounds) => Duration::from_secs(rounds.min(15).into()),
            };
            tokio::select! {
                () = tokio::time::sleep(pause) => {}
                () = self.intake.arrived.notified(), if !worked && failed_rounds == 0 => {}
                _ = stop.changed() => {}
            }
        }
        if let Err(error) = self.intake.inbox.release_turn(me).await {
            tracing::warn!(?error, "the turn to load telemetry was not given back");
        }
    }

    /// Loads once, and moves some older telemetry, when it is this collector's turn. Returns
    /// whether there was something to do.
    async fn round(&self, me: Uuid, state: &mut State) -> Result<bool> {
        let inbox = &self.intake.inbox;
        self.intake.waiting.store(inbox.waiting_bytes().await?, Ordering::Relaxed);
        // Until this round has gone well, nobody knows where the store is.
        let at = state.at.take();
        if !inbox.hold_turn(me).await? {
            state.has_turn = false;
            return Ok(false);
        }
        if !std::mem::replace(&mut state.has_turn, true) {
            state.most = 1;
        }
        let mut at = match at {
            Some(at) => at,
            None => self.settle().await?,
        };
        let mut rows = inbox.waiting(LOAD_BYTES).await?;
        let loads = !rows.is_empty();
        if let Some(first) = rows.first() {
            let together = if first.kind.is_request() {
                1
            } else {
                rows.iter().position(|row| row.kind.is_request()).unwrap_or(rows.len())
            };
            rows.truncate(together.min(state.most));
            if let [alone] = &rows[..] {
                if alone.attempts >= ATTEMPTS {
                    self.set_aside(alone, "the collector stopped each time it loaded this").await?;
                    return Ok(true);
                }
                inbox.count_attempt(alone.id, 1).await?;
            }
            at = match self.store(at, &rows, state).await {
                Ok(at) => at,
                Err(error) => {
                    self.narrow(&rows, error, state).await?;
                    return Ok(true);
                }
            };
            state.most = state.most.saturating_mul(2);
        }
        let (at, step) = self.old_files.step(at).await?;
        self.days.changed(step.project);
        let worked = loads || step.worked;
        if worked {
            state.commits += 1;
        }
        self.keep_few_files(state).await?;
        state.at = Some(at);
        Ok(worked)
    }

    async fn keep_few_files(&self, state: &mut State) -> Result<()> {
        // A commit makes at most one file in a table.
        if state.commits >= FILES_TOGETHER {
            state.commits = 0;
            let lake = self.lake.clone();
            blocking(move || lake.merge_small_files()).await?;
        }
        if state.rewrite_at <= Instant::now() {
            state.rewrite_at = Instant::now() + REWRITE_EVERY;
            let lake = self.lake.clone();
            blocking(move || lake.drop_deleted_rows()).await?;
        }
        Ok(())
    }

    /// Keeps the turn while a round works, which can take longer than the turn lasts.
    async fn keep_turn(&self, me: Uuid) -> Infallible {
        loop {
            tokio::time::sleep(RENEW).await;
            if let Err(error) = self.intake.inbox.hold_turn(me).await {
                tracing::warn!(?error, "the turn to load telemetry was not renewed");
            }
        }
    }

    /// After a failure fewer rows go together, until the one that does not load is alone, and one
    /// that fails often enough is set aside. A store that takes nothing now fails the round, and
    /// that says nothing about the rows.
    async fn narrow(&self, rows: &[Received], error: anyhow::Error, state: &mut State) -> Result<()> {
        let (lake, ids) = (self.lake.clone(), rows.iter().map(|row| row.id).collect::<Vec<_>>());
        let bytes = rows.iter().map(|row| row.payload.len()).sum();
        let takes_others = blocking(move || {
            let (mut at, held) = lake.position()?;
            anyhow::ensure!(!ids.iter().any(|id| held.contains(id)), "another collector stored it");
            lake.check_storage(bytes)?;
            lake.load(&mut at, &Batch::default(), &[])
        });
        if let Err(broken) = takes_others.await {
            if let [alone] = rows {
                self.intake.inbox.count_attempt(alone.id, -1).await?;
            }
            return Err(broken.context(format!("{error:#}")));
        }
        match rows {
            [alone] if alone.attempts + 1 >= ATTEMPTS => {
                self.set_aside(alone, &format!("{error:#}")).await?;
            }
            // What it lacks can come back, such as memory that large reads take now.
            [alone] => tokio::time::sleep(Duration::from_secs(1 << alone.attempts)).await,
            _ => {
                tracing::warn!(?error, rows = rows.len(), "telemetry did not load together");
                state.most = rows.len() / 2;
            }
        }
        Ok(())
    }

    async fn set_aside(&self, row: &Received, error: &str) -> Result<()> {
        self.intake.inbox.set_aside(row.id, error).await?;
        tracing::error!(project_id = %row.project, inbox_id = row.id, error, "an export cannot be stored and is set aside");
        Ok(())
    }

    /// Finds out where the store is, and finishes the rows that its last commit holds already.
    async fn settle(&self) -> Result<Position> {
        let lake = self.lake.clone();
        let (at, loaded) = blocking(move || lake.position()).await?;
        let held = self.intake.inbox.find(&loaded).await?;
        if !held.is_empty() {
            let (held, changes) =
                blocking(move || decode(&held).map(|batch| (held, batch.changes()))).await?;
            self.finish(&held, changes, Some(0)).await?;
        }
        Ok(at)
    }

    /// Loads these rows in one commit: exports together, or one request. A large request takes
    /// several rounds.
    async fn store(&self, mut at: Position, rows: &[Received], state: &mut State) -> Result<Position> {
        let (lake, taken) = (self.lake.clone(), rows.to_vec());
        let (at, (changed, loaded)) = blocking(move || {
            let loaded = load(&lake, &mut at, &taken)?;
            Ok((at, loaded))
        })
        .await?;
        let result = match loaded {
            Loaded::All(count) => Some(count + std::mem::take(&mut state.relabelled)),
            Loaded::Part(count) => {
                state.relabelled += count;
                None
            }
        };
        self.finish(rows, changed, result).await?;
        Ok(at)
    }

    /// Notes the work that the rows bring, and lets go of them once there is a result.
    async fn finish(&self, rows: &[Received], changed: Changed, result: Option<i64>) -> Result<()> {
        let recent = (now_ms() - SCORED_DAYS * 24 * 60 * 60 * 1_000) * 1_000_000;
        let traces: Vec<_> = changed
            .traces
            .into_iter()
            .filter_map(|(trace, ended_ns)| (ended_ns >= recent).then_some(trace))
            .collect();
        self.scores.note(&traces, SCORE_QUIET, SCORE_AT_MOST).await?;
        let groups: Vec<_> = changed.groups.into_iter().collect();
        self.signals.note(&groups, SIGNALS_QUIET, SIGNALS_AT_MOST).await?;
        self.days.changed(rows.iter().map(|row| row.project).collect::<BTreeSet<_>>());
        match (rows, result) {
            ([request], Some(result)) if request.kind.is_request() => {
                self.intake.inbox.finish(request.id, result).await?;
            }
            // The attempt went well, and the next round goes on with the rest.
            ([request], None) => self.intake.inbox.count_attempt(request.id, -1).await?,
            _ => {
                let ids: Vec<i64> = rows.iter().map(|row| row.id).collect();
                self.intake.inbox.remove(&ids).await?;
            }
        }
        Ok(())
    }
}

/// How much of the rows a commit stored, with what a request changed.
enum Loaded {
    All(i64),
    Part(i64),
}

/// Runs work that blocks beside the async tasks.
pub async fn blocking<T: Send + 'static>(
    work: impl FnOnce() -> Result<T> + Send + 'static,
) -> Result<T> {
    tokio::task::spawn_blocking(work).await.context("the work panicked")?
}

fn load(lake: &Lake, at: &mut Position, rows: &[Received]) -> Result<(Changed, Loaded)> {
    if let [row] = rows {
        match row.kind {
            Kind::Forget => {
                let request: Forget = serde_json::from_slice(&unpack(&row.payload)?)?;
                let forgot = lake.forget_connector(at, row.project, &request.credential, row.id)?;
                return Ok((Changed::default(), Loaded::All(forgot)));
            }
            Kind::Relabel => {
                let request: Relabel = serde_json::from_slice(&unpack(&row.payload)?)?;
                let (credential, groups) = (&request.credential, &request.groups);
                let (changed, count) =
                    lake.relabel_connector(at, row.project, credential, groups)?;
                if count > 0 {
                    return Ok((changed, Loaded::Part(count)));
                }
                // Only now that nothing is left to change does the store note the request.
                lake.load(at, &Batch::default(), &[row.id])?;
                return Ok((changed, Loaded::All(0)));
            }
            _ => {}
        }
    }
    let ids: Vec<i64> = rows.iter().map(|row| row.id).collect();
    Ok((lake.load(at, &decode(rows)?, &ids)?, Loaded::All(0)))
}

/// The telemetry in these rows. A request holds none.
fn decode(rows: &[Received]) -> Result<Batch> {
    let mut batch = Batch::default();
    for row in rows {
        let of_project = |project| move |record| (project, record);
        let body = unpack(&row.payload)?;
        match row.kind {
            Kind::Traces => {
                let export = ExportTraceServiceRequest::decode(&*body)?;
                let spans = otlp::span_records(export, row.received_at_ms);
                batch.spans.extend(spans.into_iter().map(of_project(row.project)));
            }
            Kind::Metrics => {
                let export = ExportMetricsServiceRequest::decode(&*body)?;
                let points = otlp::metric_points(export, row.received_at_ms);
                batch.metrics.extend(points.into_iter().map(|point| (row.project, point)));
            }
            Kind::Logs => {
                let export = ExportLogsServiceRequest::decode(&*body)?;
                let logs = otlp::log_records(export, row.received_at_ms);
                batch.logs.extend(logs.into_iter().map(|log| (row.project, log)));
            }
            Kind::Scores => {
                let scores: Vec<trace_types::ScoreRecord> = serde_json::from_slice(&body)?;
                batch.scores.extend(scores.into_iter().map(|score| (row.project, score)));
            }
            Kind::Forget | Kind::Relabel => {}
        }
    }
    Ok(batch)
}
