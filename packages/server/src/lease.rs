use std::time::Duration;

use anyhow::Context;
use sqlx::{Connection, postgres::PgConnection};
use tokio::{sync::oneshot, task::JoinHandle};

use crate::shards::{SLOTS, Share, session_name, slot_key};

/// One writer for each project DuckDB file. A process holds the lock of every slot whose projects
/// it opens (see [`crate::shards`]), all in one session. Another waits in `acquire` and must not
/// open those files until this session releases the locks, which is after they are closed.
///
/// Every collector also shares this lock. A collector from before the slots takes it alone, so
/// neither starts while the other one runs.
pub const WRITER_LEASE_KEY: i64 = 0x4F56_4D44;

const PING_EVERY: Duration = Duration::from_secs(5);
const PING_TIMEOUT: Duration = Duration::from_secs(10);
/// A holder is silent this long only when it is gone. RDS Proxy can keep the session of a dead
/// task, and with it the lock, for minutes after the task.
const SILENT_FOR: Duration = Duration::from_secs(30);
const RETRY_EVERY: Duration = Duration::from_secs(1);

/// Held from `acquire` to `release`, also while the process drains its projects.
pub struct WriterLease {
    release: oneshot::Sender<()>,
    keeper: JoinHandle<anyhow::Result<()>>,
    share: Share,
}

/// How a process keeps a lease and when it takes over from a silent one.
#[derive(Debug, Clone, Copy)]
pub struct LeaseTiming {
    pub ping_every: Duration,
    pub silent_for: Duration,
}

impl Default for LeaseTiming {
    fn default() -> Self {
        Self {
            ping_every: PING_EVERY,
            silent_for: SILENT_FOR,
        }
    }
}

impl WriterLease {
    /// Waits until one of the `count` shares is free. The others pass requests on to `address`.
    pub async fn acquire(
        database_url: &str,
        count: u32,
        address: Option<&str>,
    ) -> anyhow::Result<Self> {
        let timing = LeaseTiming::default();
        Self::acquire_share(database_url, WRITER_LEASE_KEY, count, address, timing).await
    }

    pub async fn acquire_key(
        database_url: &str,
        key: i64,
        timing: LeaseTiming,
    ) -> anyhow::Result<Self> {
        Self::acquire_share(database_url, key, 1, None, timing).await
    }

    pub async fn acquire_share(
        database_url: &str,
        key: i64,
        count: u32,
        address: Option<&str>,
        timing: LeaseTiming,
    ) -> anyhow::Result<Self> {
        anyhow::ensure!((1..=SLOTS).contains(&count), "{count} collectors for {SLOTS} slots");
        let mut conn = PgConnection::connect(database_url)
            .await
            .context("connecting writer lease")?;
        sqlx::query("SELECT set_config('application_name', $1, false)")
            .bind(session_name(address)?)
            .execute(&mut conn)
            .await
            .context("naming the writer lease")?;
        let all_keys: Vec<i64> = std::iter::once(key)
            .chain((0..SLOTS).map(|slot| slot_key(key, slot)))
            .collect();
        loop {
            for index in 0..count {
                let share = Share::new(key, index, count);
                if take(&mut conn, key, &share).await? {
                    let (release, released) = oneshot::channel();
                    let keeper = tokio::spawn(keep(conn, timing.ping_every, released));
                    return Ok(Self {
                        release,
                        keeper,
                        share,
                    });
                }
            }
            let ended: Vec<bool> = sqlx::query_scalar(
                "SELECT pg_terminate_backend(silent.pid)
                 FROM (
                     SELECT DISTINCT a.pid
                     FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid
                     WHERE l.locktype = 'advisory' AND l.granted AND l.objsubid = 1
                       AND l.database =
                           (SELECT oid FROM pg_database WHERE datname = current_database())
                       AND ((l.classid::bigint << 32) | l.objid::bigint) = ANY($1)
                       AND a.state = 'idle'
                       AND a.state_change < clock_timestamp() - make_interval(secs => $2)
                 ) silent",
            )
            .bind(&all_keys)
            .bind(timing.silent_for.as_secs_f64())
            .fetch_all(&mut conn)
            .await
            .context("looking for a silent lease holder")?;
            if !ended.is_empty() {
                tracing::warn!("ended the session of a collector that stopped without a goodbye");
            }
            tokio::time::sleep(RETRY_EVERY.min(timing.ping_every)).await;
        }
    }

    /// The projects that this process may open.
    pub fn share(&self) -> Share {
        self.share
    }

    /// Resolves once the session is gone, and the lock with it.
    pub async fn lost(&mut self) -> anyhow::Error {
        match (&mut self.keeper).await {
            Ok(Err(error)) => error,
            Ok(Ok(())) => anyhow::anyhow!("the writer lease was released"),
            Err(error) => error.into(),
        }
    }

    pub async fn release(self) -> anyhow::Result<()> {
        let _ = self.release.send(());
        self.keeper.await?
    }
}

/// Takes the lock of every slot of `share`, or none.
async fn take(conn: &mut PgConnection, key: i64, share: &Share) -> anyhow::Result<bool> {
    let taken: bool = sqlx::query_scalar(
        "SELECT pg_try_advisory_lock_shared($1)
            AND (SELECT bool_and(pg_try_advisory_lock(slot)) FROM unnest($2::bigint[]) slot)",
    )
    .bind(key)
    .bind(share.slot_keys())
    .fetch_one(&mut *conn)
    .await
    .context("acquiring writer lease")?;
    if !taken {
        sqlx::query("SELECT pg_advisory_unlock_all()")
            .execute(conn)
            .await
            .context("giving back a part of the writer lease")?;
    }
    Ok(taken)
}

/// Pings so that a waiting process knows that this one is alive.
async fn keep(
    mut conn: PgConnection,
    ping_every: Duration,
    mut released: oneshot::Receiver<()>,
) -> anyhow::Result<()> {
    loop {
        tokio::select! {
            _ = &mut released => break,
            () = tokio::time::sleep(ping_every) => {}
        }
        let ping = sqlx::query("SELECT 1").execute(&mut conn);
        tokio::time::timeout(PING_TIMEOUT, ping).await??;
    }
    sqlx::query("SELECT pg_advisory_unlock_all()")
        .execute(&mut conn)
        .await
        .context("releasing writer lease")?;
    conn.close().await.context("closing writer lease")
}
