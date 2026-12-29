//! Looks for the built-in signals in the groups that the loader noted. A group is a conversation,
//! or a trace without one.

use std::{
    collections::HashMap,
    sync::Arc,
    time::{Duration, Instant},
};

use anyhow::Result;
use controlplane::{PgControlPlaneStore, SignalRows, WorkKind, WorkQueue};
use duckdb::{Connection, types::Value as SqlValue};
use otel::{
    Lake,
    read::{During, of_projects, spans::visit_spans, text_list},
};
use signals::{GroupJudge, SignalEvent, SignalSubscription};
use sqlx::PgPool;
use tokio::sync::{Semaphore, watch};
use uuid::Uuid;

use crate::{
    ingest::now_ms,
    loader::blocking,
    old_files::OldFiles,
    worker::{Taken, put_back, take_rounds},
};

/// Groups that are judged at the same time.
const GROUPS: usize = 256;
/// The text that is read together. Of a group with more, the latest spans count.
const READ_BYTES: i64 = 16 * 1024 * 1024;
/// Queries of the signaler that run at the same time.
const READS: usize = 2;
const DAY_MS: i64 = 24 * 60 * 60 * 1_000;
/// Spans that arrived earlier than this do not count.
const WINDOW_DAYS: i64 = 30;
/// Work with this key is to note all groups of a project. The key of a group has a colon.
const ALL_GROUPS: &str = "all";
const NOTED_TOGETHER: usize = 10_000;

/// A project and the key of one of its groups.
type Group = (Uuid, String);

/// Judges groups until `stop`.
pub async fn run(
    lake: Lake,
    pg: PgControlPlaneStore,
    old_files: OldFiles,
    stop: watch::Receiver<bool>,
) {
    let signaler = Arc::new(Signaler::new(lake, pg.pool().clone()));
    let queue = signaler.queue.clone();
    take_rounds(&queue, &old_files, GROUPS, stop, |taken| {
        tokio::spawn(Arc::clone(&signaler).round(taken));
    })
    .await;
}

pub struct Signaler {
    lake: Lake,
    rows: SignalRows,
    queue: WorkQueue,
    reads: Semaphore,
    /// Tests read less together.
    pub read_bytes: i64,
}

impl Signaler {
    pub fn new(lake: Lake, pool: PgPool) -> Self {
        let queue = WorkQueue::new(pool.clone(), WorkKind::Signals);
        let (rows, reads) = (SignalRows::new(pool), Semaphore::new(READS));
        Self { lake, rows, queue, reads, read_bytes: READ_BYTES }
    }

    async fn round(self: Arc<Self>, taken: Vec<Arc<Taken>>) {
        let (all, groups): (Vec<_>, Vec<_>) =
            taken.into_iter().partition(|taken| taken.claim.key == ALL_GROUPS);
        for taken in &all {
            let noted = self.note_all(taken.claim.project).await;
            self.end(std::slice::from_ref(taken), noted).await;
        }
        if groups.is_empty() {
            return;
        }
        let key = |taken: &Arc<Taken>| (taken.claim.project, taken.claim.key.clone());
        if self.judge(groups.iter().map(key).collect()).await.is_ok() {
            return self.end(&groups, Ok(())).await;
        }
        // One of them can be at fault, so each has its own try.
        for taken in &groups {
            let judged = self.judge(vec![key(taken)]).await.map(drop);
            self.end(std::slice::from_ref(taken), judged).await;
        }
    }

    async fn end(&self, taken: &[Arc<Taken>], result: Result<()>) {
        let ended = async {
            result?;
            Ok(self.queue.done(taken.iter().map(|taken| &taken.claim)).await?)
        };
        if let Err(error) = ended.await {
            for taken in taken {
                put_back(&self.queue, &taken.claim, &error).await;
            }
        }
    }

    /// Judges groups and keeps the signals that are new. Returns how many those are.
    async fn judge(&self, groups: Vec<Group>) -> Result<u64> {
        let mut subscriptions = HashMap::new();
        for (project, _) in &groups {
            if !subscriptions.contains_key(project) {
                subscriptions.insert(*project, self.rows.subscriptions(*project).await?);
            }
        }
        let events = {
            let _one_of_few = self.reads.acquire().await?;
            let (lake, read_bytes) = (self.lake.clone(), self.read_bytes);
            blocking(move || judge_groups(&lake, groups, &subscriptions, read_bytes)).await?
        };
        let mut added = 0;
        for (project, events) in events {
            added += self.rows.add(project, &events).await?;
        }
        Ok(added)
    }

    /// Judges the groups of a project now, the latest first, for as long as `within`.
    pub async fn judge_now(&self, project: Uuid, within: Duration) -> Result<u64> {
        let started = Instant::now();
        let mut added = 0;
        for day in 0..WINDOW_DAYS {
            for groups in self.groups_of_day(project, day).await?.chunks(GROUPS) {
                if started.elapsed() >= within {
                    return Ok(added);
                }
                added += self.judge(groups.to_vec()).await?;
            }
        }
        Ok(added)
    }

    /// Has every group of a project judged again, because its subscriptions changed.
    pub async fn judge_all_again(&self, project: Uuid) -> Result<()> {
        let all = [(project, ALL_GROUPS.to_string())];
        Ok(self.queue.note(&all, Duration::ZERO, Duration::ZERO).await?)
    }

    async fn note_all(&self, project: Uuid) -> Result<()> {
        for day in 0..WINDOW_DAYS {
            for groups in self.groups_of_day(project, day).await?.chunks(NOTED_TOGETHER) {
                self.queue.note(groups, Duration::ZERO, Duration::ZERO).await?;
            }
        }
        Ok(())
    }

    /// The groups with a span that arrived within 24 hours, `day` days ago.
    async fn groups_of_day(&self, project: Uuid, day: i64) -> Result<Vec<Group>> {
        let lake = self.lake.clone();
        blocking(move || {
            let until_ms = now_ms() - day * DAY_MS;
            let conn = lake.reader()?;
            let mut stmt = conn.prepare(&format!(
                "SELECT DISTINCT group_key FROM spans
                 WHERE {} AND received_at_ms > {} AND received_at_ms <= {until_ms}",
                of_projects([project]),
                until_ms - DAY_MS
            ))?;
            let keys = stmt.query_map([], |row| Ok((project, row.get(0)?)))?;
            Ok(keys.collect::<duckdb::Result<_>>()?)
        })
        .await
    }
}

/// Groups whose spans are read together, and the time that they cover.
struct Read {
    groups: Vec<Group>,
    during: During,
    bytes: i64,
}

fn judge_groups(
    lake: &Lake,
    groups: Vec<Group>,
    subscriptions: &HashMap<Uuid, Vec<SignalSubscription>>,
    read_bytes: i64,
) -> Result<Vec<(Uuid, Vec<SignalEvent>)>> {
    let mut events = Vec::new();
    if groups.is_empty() {
        return Ok(events);
    }
    let reader = lake.reader()?;
    let conn = reader.unchecked_transaction()?;
    let since_ms = now_ms() - WINDOW_DAYS * DAY_MS;
    let which = format!(
        "received_at_ms >= {since_ms} AND (project, group_key) IN (
             SELECT unnest($1::VARCHAR[])::UUID, unnest($2::VARCHAR[]))"
    );
    for Read { groups, during, .. } in plan(&conn, &groups, &which, read_bytes)? {
        let mut judges: HashMap<&Group, GroupJudge<'_>> = groups
            .iter()
            .map(|group| (group, GroupJudge::new(&group.1, &subscriptions[&group.0])))
            .collect();
        let latest = format!(
            "{which} QUALIFY sum(bytes) OVER (
                 PARTITION BY project, group_key ORDER BY start_ns DESC, span_id DESC
             ) - bytes < {read_bytes}"
        );
        let scope = scope_of(&groups, during);
        visit_spans(&conn, &scope, &latest, lists(&groups), &mut |project, key, span| {
            if let Some(judge) = judges.get_mut(&(project, key)) {
                judge.see(&span);
            }
        })?;
        events.extend(judges.into_iter().map(|(group, judge)| (group.0, judge.finish())));
    }
    Ok(events)
}

/// Divides groups into reads of `read_bytes`. A larger group has one of its own.
fn plan(conn: &Connection, groups: &[Group], which: &str, read_bytes: i64) -> Result<Vec<Read>> {
    let projects = of_projects(groups.iter().map(|(project, _)| *project));
    let ids = |kind: &str| text_list(groups.iter().filter_map(|(_, key)| key.strip_prefix(kind)));
    let (first_ns, last_ns): (Option<i64>, Option<i64>) = conn.query_row(
        &format!(
            "SELECT min(first_ns), max(last_ns) FROM (
                 SELECT first_ns, last_ns FROM traces
                 WHERE {projects} AND trace_key IN (SELECT md5_number_lower(unnest($1::VARCHAR[])))
                 UNION ALL
                 SELECT first_ns, last_ns FROM sessions
                 WHERE {projects}
                   AND session_key IN (SELECT md5_number_lower(unnest($2::VARCHAR[])))
             )"
        ),
        [ids("trace:"), ids("conversation:")],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    let mut reads: Vec<Read> = Vec::new();
    let (Some(first_ns), Some(last_ns)) = (first_ns, last_ns) else {
        return Ok(reads);
    };
    let mut sizes = conn.prepare(&format!(
        "SELECT project, group_key, min(start_ns) AS first_ns, max(start_ns), sum(bytes)::BIGINT
         FROM spans WHERE {} AND {which} GROUP BY ALL ORDER BY first_ns",
        scope_of(groups, During { first_ns, last_ns })
    ))?;
    let mut sizes = sizes.query(duckdb::params_from_iter(lists(groups)))?;
    while let Some(row) = sizes.next()? {
        let group = (row.get(0)?, row.get(1)?);
        let (first_ns, last_ns, bytes): (i64, i64, i64) = (row.get(2)?, row.get(3)?, row.get(4)?);
        match reads.last_mut() {
            Some(read) if read.bytes + bytes <= read_bytes => {
                read.groups.push(group);
                read.bytes += bytes;
                read.during.last_ns = read.during.last_ns.max(last_ns);
            }
            _ => reads.push(Read {
                groups: vec![group],
                during: During { first_ns, last_ns },
                bytes,
            }),
        }
    }
    Ok(reads)
}

fn scope_of(groups: &[Group], during: During) -> String {
    let projects = of_projects(groups.iter().map(|(project, _)| *project));
    format!("{projects} AND {}", during.condition())
}

/// The projects and the keys of groups, side by side.
fn lists(groups: &[Group]) -> Vec<SqlValue> {
    let projects = groups.iter().map(|(project, _)| project.to_string());
    vec![text_list(projects), text_list(groups.iter().map(|(_, key)| key))]
}
