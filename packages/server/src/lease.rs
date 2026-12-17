use std::time::Duration;

use anyhow::Context;
use sqlx::{Connection, postgres::PgConnection};
use tokio::{sync::oneshot, task::JoinHandle};

/// One writer for the project DuckDB files. A second process waits in `acquire` and must not open
/// those files until this session releases the lock, which is after they are closed.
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
    pub async fn acquire(database_url: &str) -> anyhow::Result<Self> {
        Self::acquire_key(database_url, WRITER_LEASE_KEY, LeaseTiming::default()).await
    }

    pub async fn acquire_key(
        database_url: &str,
        key: i64,
        timing: LeaseTiming,
    ) -> anyhow::Result<Self> {
        let mut conn = PgConnection::connect(database_url)
            .await
            .context("connecting writer lease")?;
        loop {
            let acquired: bool = sqlx::query_scalar("SELECT pg_try_advisory_lock($1)")
                .bind(key)
                .fetch_one(&mut conn)
                .await
                .context("acquiring writer lease")?;
            if acquired {
                let (release, released) = oneshot::channel();
                let keeper = tokio::spawn(keep(conn, key, timing.ping_every, released));
                return Ok(Self { release, keeper });
            }
            let ended: Vec<bool> = sqlx::query_scalar(
                "SELECT pg_terminate_backend(a.pid)
                 FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid
                 WHERE l.locktype = 'advisory' AND l.granted AND l.objsubid = 1
                   AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database())
                   AND ((l.classid::bigint << 32) | l.objid::bigint) = $1
                   AND a.state = 'idle'
                   AND a.state_change < clock_timestamp() - make_interval(secs => $2)",
            )
            .bind(key)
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

/// Pings so that a waiting process knows that this one is alive.
async fn keep(
    mut conn: PgConnection,
    key: i64,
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
    sqlx::query("SELECT pg_advisory_unlock($1)")
        .bind(key)
        .execute(&mut conn)
        .await
        .context("releasing writer lease")?;
    conn.close().await.context("closing writer lease")
}
