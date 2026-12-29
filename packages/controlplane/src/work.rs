//! Traces to score, groups to look for signals in, and outputs that someone waits for, as rows that
//! any collector can take.

use std::{collections::HashMap, time::Duration};

use serde_json::Value;
use sqlx::{PgPool, Row};
use uuid::Uuid;

use crate::{model::Result, store::storage};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum WorkKind {
    /// The key is a trace ID.
    Score,
    /// The key is a group key: a conversation, or a trace without one.
    Signals,
    /// The key is a hash of what is asked. Its state is the answer, for some time.
    Output,
}

impl WorkKind {
    fn as_str(self) -> &'static str {
        match self {
            Self::Score => "score",
            Self::Signals => "signals",
            Self::Output => "output",
        }
    }
}

/// Work that this process holds for some time. When it stops, someone else takes the work then.
#[derive(Debug, Clone)]
pub struct Claim {
    pub project: Uuid,
    pub key: String,
    /// Failed attempts so far.
    pub attempts: i16,
    /// What an earlier attempt left behind.
    pub state: Value,
    /// Whether a change made it due, maybe before the attempt after the last one.
    pub is_changed: bool,
}

/// What became of work that someone asks for.
#[derive(Debug)]
pub enum Asked {
    /// Nobody is at it, so the caller does it.
    Mine(Claim),
    Running,
    /// The state is the answer.
    Done(Claim),
}

#[derive(Clone)]
pub struct WorkQueue {
    pool: PgPool,
    kind: WorkKind,
}

impl WorkQueue {
    pub fn new(pool: PgPool, kind: WorkKind) -> Self {
        Self { pool, kind }
    }

    /// Notes that these changed. Each falls due once it was quiet for `quiet`, and after
    /// `at_most` even when it goes on changing. Work that someone holds stays with them.
    pub async fn note(
        &self,
        changed: &[(Uuid, String)],
        quiet: Duration,
        at_most: Duration,
    ) -> Result<()> {
        let kept = changed.iter().filter(|(_, key)| can_keep(key));
        let (projects, keys) = columns(kept.map(|(project, key)| (*project, key)));
        if keys.is_empty() {
            return Ok(());
        }
        sqlx::query(
            "INSERT INTO overbae_tracework AS work (kind, project_id, key, due_at, changed_at)
             SELECT $1, project, key, now() + make_interval(secs => $4), now()
             FROM unnest($2::uuid[], $3::text[]) AS changed(project, key)
             ORDER BY project, key
             ON CONFLICT (kind, project_id, key) DO UPDATE
             SET attempts = 0, changed_at = COALESCE(work.changed_at, now()),
                 held = work.held AND work.due_at > now(),
                 due_at = CASE WHEN work.held AND work.due_at > now() THEN work.due_at
                     ELSE LEAST(excluded.due_at, COALESCE(work.changed_at, now())
                         + make_interval(secs => $5)) END",
        )
        .bind(self.kind.as_str())
        .bind(projects)
        .bind(keys)
        .bind(quiet.as_secs_f64())
        .bind(at_most.as_secs_f64())
        .execute(&self.pool)
        .await
        .map(drop)
        .map_err(storage)
    }

    /// Takes at most `limit` pieces of due work for `hold`. While others wait, a project gets no
    /// more than `each` with those that the caller has `taken` of it already, and three times as
    /// much when it is alone. So one with slow work does not hold up the others.
    pub async fn claim(
        &self,
        limit: i64,
        each: i64,
        taken: &HashMap<Uuid, i64>,
        hold: Duration,
    ) -> Result<Vec<Claim>> {
        let (projects, counts): (Vec<Uuid>, Vec<i64>) = taken.iter().unzip();
        let rows = sqlx::query(
            "WITH due AS MATERIALIZED (
                 SELECT found.project_id, found.key, found.is_changed
                 FROM (
                     SELECT project_id, min(due_at) AS oldest,
                         $3 * CASE WHEN count(*) OVER () > 1 THEN 1 ELSE 3 END AS most
                     FROM overbae_tracework
                     WHERE kind = $1 AND due_at <= now() GROUP BY project_id
                 ) project
                 LEFT JOIN unnest($4::uuid[], $5::bigint[]) AS taken(project_id, places)
                     USING (project_id)
                 CROSS JOIN LATERAL (
                     SELECT project_id, key, changed_at IS NOT NULL AS is_changed
                     FROM overbae_tracework
                     WHERE kind = $1 AND project_id = project.project_id AND due_at <= now()
                     ORDER BY due_at LIMIT greatest(project.most - COALESCE(taken.places, 0), 0)
                     FOR UPDATE SKIP LOCKED
                 ) found
                 ORDER BY project.oldest
                 LIMIT $2
             )
             UPDATE overbae_tracework work
             SET due_at = now() + make_interval(secs => $6), held = TRUE, changed_at = NULL
             FROM due
             WHERE work.kind = $1 AND work.project_id = due.project_id AND work.key = due.key
             RETURNING work.project_id, work.key, work.attempts, work.state, due.is_changed",
        )
        .bind(self.kind.as_str())
        .bind(limit)
        .bind(each)
        .bind(projects)
        .bind(counts)
        .bind(hold.as_secs_f64())
        .fetch_all(&self.pool)
        .await
        .map_err(storage)?;
        rows.iter()
            .map(|row| {
                Ok(Claim {
                    project: row.try_get("project_id").map_err(storage)?,
                    key: row.try_get("key").map_err(storage)?,
                    attempts: row.try_get("attempts").map_err(storage)?,
                    state: row.try_get("state").map_err(storage)?,
                    is_changed: row.try_get("is_changed").map_err(storage)?,
                })
            })
            .collect()
    }

    /// Asks for one piece of work. The caller holds it when nobody else does and no answer is
    /// left. An answer stays for as long as [`Self::later`] said.
    pub async fn ask(&self, project: Uuid, key: &str, hold: Duration) -> Result<Asked> {
        let claim = |state| {
            Claim { project, key: key.to_string(), attempts: 0, state, is_changed: false }
        };
        let known: Option<(bool, Value)> = sqlx::query_as(
            "SELECT held, state FROM overbae_tracework
             WHERE kind = $1 AND project_id = $2 AND key = $3 AND due_at > now()",
        )
        .bind(self.kind.as_str())
        .bind(project)
        .bind(key)
        .fetch_optional(&self.pool)
        .await
        .map_err(storage)?;
        match known {
            Some((true, _)) => return Ok(Asked::Running),
            Some((false, answer)) => return Ok(Asked::Done(claim(answer))),
            None => {}
        }
        // What is over goes, this one too when its holder died.
        sqlx::query("DELETE FROM overbae_tracework WHERE kind = $1 AND due_at <= now()")
            .bind(self.kind.as_str())
            .execute(&self.pool)
            .await
            .map_err(storage)?;
        let added = sqlx::query(
            "INSERT INTO overbae_tracework (kind, project_id, key, due_at, held)
             VALUES ($1, $2, $3, now() + make_interval(secs => $4), TRUE)
             ON CONFLICT DO NOTHING",
        )
        .bind(self.kind.as_str())
        .bind(project)
        .bind(key)
        .bind(hold.as_secs_f64())
        .execute(&self.pool)
        .await
        .map_err(storage)?;
        Ok(if added.rows_affected() == 1 { Asked::Mine(claim(Value::Null)) } else { Asked::Running })
    }

    /// Holds work for `hold` from now on.
    pub async fn keep(&self, claims: impl Iterator<Item = &Claim>, hold: Duration) -> Result<()> {
        let (projects, keys) = columns(claims.map(|claim| (claim.project, &claim.key)));
        sqlx::query(
            "UPDATE overbae_tracework work SET due_at = now() + make_interval(secs => $4)
             FROM unnest($2::uuid[], $3::text[]) AS claimed(project, key)
             WHERE kind = $1 AND project_id = claimed.project AND work.key = claimed.key AND held",
        )
        .bind(self.kind.as_str())
        .bind(projects)
        .bind(keys)
        .bind(hold.as_secs_f64())
        .execute(&self.pool)
        .await
        .map(drop)
        .map_err(storage)
    }

    /// Ends work. What changed meanwhile is due again.
    pub async fn done(&self, claims: impl Iterator<Item = &Claim>) -> Result<()> {
        let (projects, keys) = columns(claims.map(|claim| (claim.project, &claim.key)));
        let ended = sqlx::query(
            "DELETE FROM overbae_tracework work
             USING unnest($2::uuid[], $3::text[]) AS claimed(project, key)
             WHERE kind = $1 AND project_id = claimed.project AND work.key = claimed.key
               AND changed_at IS NULL",
        )
        .bind(self.kind.as_str())
        .bind(&projects)
        .bind(&keys)
        .execute(&self.pool)
        .await
        .map_err(storage)?;
        if ended.rows_affected() == keys.len() as u64 {
            return Ok(());
        }
        sqlx::query(
            "UPDATE overbae_tracework work
             SET held = FALSE, attempts = 0, state = '{}', due_at = now()
             FROM unnest($2::uuid[], $3::text[]) AS claimed(project, key)
             WHERE kind = $1 AND project_id = claimed.project AND work.key = claimed.key
               AND changed_at IS NOT NULL",
        )
        .bind(self.kind.as_str())
        .bind(projects)
        .bind(keys)
        .execute(&self.pool)
        .await
        .map(drop)
        .map_err(storage)
    }

    /// Lets go of the work until `after` has passed, or until now when it changed meanwhile, with
    /// what the attempt leaves behind. Returns whether the work is still there.
    pub async fn later(
        &self,
        claim: &Claim,
        after: Duration,
        attempts: i16,
        state: &Value,
    ) -> Result<bool> {
        sqlx::query(
            "UPDATE overbae_tracework
             SET held = FALSE, attempts = $5, state = $6,
                 due_at = CASE WHEN changed_at IS NULL THEN now() + make_interval(secs => $4)
                     ELSE now() END
             WHERE kind = $1 AND project_id = $2 AND key = $3",
        )
        .bind(self.kind.as_str())
        .bind(claim.project)
        .bind(&claim.key)
        .bind(after.as_secs_f64())
        .bind(attempts)
        .bind(state)
        .execute(&self.pool)
        .await
        .map(|done| done.rows_affected() > 0)
        .map_err(storage)
    }

    /// Whether these keys of a project still wait.
    pub async fn waiting(&self, project: Uuid, keys: &[String]) -> Result<Vec<String>> {
        let keys: Vec<&String> = keys.iter().filter(|key| can_keep(key)).collect();
        sqlx::query_scalar(
            "SELECT key FROM overbae_tracework
             WHERE kind = $1 AND project_id = $2 AND key = ANY($3)",
        )
        .bind(self.kind.as_str())
        .bind(project)
        .bind(keys)
        .fetch_all(&self.pool)
        .await
        .map_err(storage)
    }
}

/// Postgres refuses a NUL character in a text and a long text in an index. A sender chooses the ID
/// of a conversation, and one that cannot be a key gets no signals.
fn can_keep(key: &str) -> bool {
    key.len() <= 1_000 && !key.contains('\0')
}

fn columns<'k>(work: impl Iterator<Item = (Uuid, &'k String)>) -> (Vec<Uuid>, Vec<&'k str>) {
    work.map(|(project, key)| (project, key.as_str())).unzip()
}
