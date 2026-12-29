//! What collectors received and the telemetry store does not hold yet, in Postgres.
//!
//! A row is durable before its sender gets an answer. Whoever has the turn loads the rows in the
//! order of their IDs, and removes them once the store holds them.

use sqlx::{PgPool, Row, postgres::PgRow};
use uuid::Uuid;

use crate::{model::Result, store::storage};

/// A holder that stopped without a goodbye is followed after this many seconds.
pub const TURN_SECONDS: i32 = 15;
/// Rows read together. Their size is limited too.
const TAKE_ROWS: i64 = 2_000;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Kind {
    Traces,
    Metrics,
    Logs,
    Scores,
    Forget,
    Relabel,
}

impl Kind {
    const ALL: [Self; 6] =
        [Self::Traces, Self::Metrics, Self::Logs, Self::Scores, Self::Forget, Self::Relabel];

    pub fn as_str(self) -> &'static str {
        match self {
            Self::Traces => "traces",
            Self::Metrics => "metrics",
            Self::Logs => "logs",
            Self::Scores => "scores",
            Self::Forget => "forget",
            Self::Relabel => "relabel",
        }
    }

    fn parse(raw: &str) -> Option<Self> {
        Self::ALL.into_iter().find(|kind| kind.as_str() == raw)
    }

    /// Whether a caller waits for a number. Such a row is loaded alone.
    pub fn is_request(self) -> bool {
        matches!(self, Self::Forget | Self::Relabel)
    }
}

#[derive(Debug, Clone)]
pub struct Received {
    pub id: i64,
    pub project: Uuid,
    pub kind: Kind,
    pub payload: Vec<u8>,
    pub received_at_ms: i64,
    pub attempts: i16,
}

#[derive(Clone)]
pub struct Inbox {
    pool: PgPool,
}

impl Inbox {
    pub fn new(pool: PgPool) -> Self {
        Self { pool }
    }

    /// Keeps an export and returns its receipt. `bytes` is the size of what is loaded from it.
    pub async fn put(
        &self,
        project: Uuid,
        kind: Kind,
        payload: &[u8],
        bytes: usize,
        received_at_ms: i64,
    ) -> Result<i64> {
        sqlx::query_scalar(
            "INSERT INTO overbae_telemetryinbox (project_id, kind, payload, bytes, received_at_ms)
             VALUES ($1, $2, $3, $4, $5) RETURNING id",
        )
        .bind(project)
        .bind(kind.as_str())
        .bind(payload)
        .bind(i32::try_from(bytes).unwrap_or(i32::MAX))
        .bind(received_at_ms)
        .fetch_one(&self.pool)
        .await
        .map_err(storage)
    }

    /// The oldest rows that wait, up to `max_bytes` of them once unpacked, and at least one.
    pub async fn waiting(&self, max_bytes: i64) -> Result<Vec<Received>> {
        let rows = sqlx::query(
            "SELECT id, project_id, kind, payload, received_at_ms, attempts
             FROM (
                 SELECT *, sum(bytes) OVER (ORDER BY id) - bytes AS before
                 FROM (
                     SELECT * FROM overbae_telemetryinbox
                     WHERE error = '' AND result IS NULL ORDER BY id LIMIT $1
                 ) oldest
             ) sized
             WHERE before < $2
             ORDER BY id",
        )
        .bind(TAKE_ROWS)
        .bind(max_bytes)
        .fetch_all(&self.pool)
        .await
        .map_err(storage)?;
        rows.iter().map(received).collect()
    }

    /// Those of these rows that nobody finished.
    pub async fn find(&self, ids: &[i64]) -> Result<Vec<Received>> {
        let rows = sqlx::query(
            "SELECT id, project_id, kind, payload, received_at_ms, attempts
             FROM overbae_telemetryinbox WHERE id = ANY($1) AND result IS NULL ORDER BY id",
        )
        .bind(ids)
        .fetch_all(&self.pool)
        .await
        .map_err(storage)?;
        rows.iter().map(received).collect()
    }

    pub async fn remove(&self, ids: &[i64]) -> Result<()> {
        sqlx::query("DELETE FROM overbae_telemetryinbox WHERE id = ANY($1)")
            .bind(ids)
            .execute(&self.pool)
            .await
            .map(drop)
            .map_err(storage)
    }

    /// Leaves the answer to a request on its row, for `answer` to take. An answer that nobody took
    /// within an hour goes.
    pub async fn finish(&self, id: i64, result: i64) -> Result<()> {
        sqlx::query(
            "WITH old AS (
                 DELETE FROM overbae_telemetryinbox
                 WHERE result IS NOT NULL
                   AND received_at_ms < extract(epoch FROM now()) * 1000 - 3600000
             )
             UPDATE overbae_telemetryinbox SET result = $2 WHERE id = $1",
        )
        .bind(id)
        .bind(result)
        .execute(&self.pool)
        .await
        .map(drop)
        .map_err(storage)
    }

    /// Takes the answer to a request, once there is one.
    pub async fn answer(&self, id: i64) -> Result<Option<i64>> {
        sqlx::query_scalar(
            "DELETE FROM overbae_telemetryinbox WHERE id = $1 AND result IS NOT NULL
             RETURNING result",
        )
        .bind(id)
        .fetch_optional(&self.pool)
        .await
        .map_err(storage)
    }

    /// Counts an attempt to load one row before it is made, so that one which ends the process
    /// counts too. With -1 the last one did not count: it said nothing about the row.
    pub async fn count_attempt(&self, id: i64, by: i16) -> Result<()> {
        sqlx::query("UPDATE overbae_telemetryinbox SET attempts = attempts + $2 WHERE id = $1")
            .bind(id)
            .bind(by)
            .execute(&self.pool)
            .await
            .map(drop)
            .map_err(storage)
    }

    /// Passes the row over from now on.
    pub async fn set_aside(&self, id: i64, error: &str) -> Result<()> {
        sqlx::query("UPDATE overbae_telemetryinbox SET error = $2 WHERE id = $1")
            .bind(id)
            // The error can repeat what a sender wrote, and Postgres takes no NUL character.
            .bind(error.replace('\0', "\u{fffd}"))
            .execute(&self.pool)
            .await
            .map(drop)
            .map_err(storage)
    }

    /// Whether the store holds everything that the project sent up to `receipt`.
    pub async fn is_loaded(&self, project: Uuid, receipt: i64) -> Result<bool> {
        let waits: bool = sqlx::query_scalar(
            "SELECT EXISTS (SELECT 1 FROM overbae_telemetryinbox
             WHERE project_id = $1 AND id <= $2 AND error = '' AND result IS NULL)",
        )
        .bind(project)
        .bind(receipt)
        .fetch_one(&self.pool)
        .await
        .map_err(storage)?;
        Ok(!waits)
    }

    /// The unpacked size of everything that waits.
    pub async fn waiting_bytes(&self) -> Result<i64> {
        sqlx::query_scalar(
            "SELECT COALESCE(sum(bytes), 0)::bigint FROM overbae_telemetryinbox WHERE error = ''",
        )
        .fetch_one(&self.pool)
        .await
        .map_err(storage)
    }

    /// Takes or keeps the turn to write. Two writers at once would still not harm the store, which
    /// refuses the second one's commit.
    pub async fn hold_turn(&self, holder: Uuid) -> Result<bool> {
        let held: Option<i32> = sqlx::query_scalar(
            "INSERT INTO overbae_telemetryturn AS turn (id, holder, until)
             VALUES (1, $1, now() + make_interval(secs => $2))
             ON CONFLICT (id) DO UPDATE SET holder = excluded.holder, until = excluded.until
             WHERE turn.holder = excluded.holder OR turn.until < now()
             RETURNING 1",
        )
        .bind(holder)
        .bind(f64::from(TURN_SECONDS))
        .fetch_optional(&self.pool)
        .await
        .map_err(storage)?;
        Ok(held.is_some())
    }

    pub async fn release_turn(&self, holder: Uuid) -> Result<()> {
        sqlx::query("DELETE FROM overbae_telemetryturn WHERE holder = $1")
            .bind(holder)
            .execute(&self.pool)
            .await
            .map(drop)
            .map_err(storage)
    }
}

fn received(row: &PgRow) -> Result<Received> {
    let kind: String = row.try_get("kind").map_err(storage)?;
    Ok(Received {
        id: row.try_get("id").map_err(storage)?,
        project: row.try_get("project_id").map_err(storage)?,
        kind: Kind::parse(&kind).ok_or_else(|| storage(format!("unknown inbox kind {kind}")))?,
        payload: row.try_get("payload").map_err(storage)?,
        received_at_ms: row.try_get("received_at_ms").map_err(storage)?,
        attempts: row.try_get("attempts").map_err(storage)?,
    })
}
