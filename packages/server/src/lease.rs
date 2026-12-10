use anyhow::Context;
use sqlx::{Connection, postgres::PgConnection};

/// One writer for the project DuckDB files. A second process blocks in
/// `acquire` and must not open those files until this session releases the
/// lock, which is after they are closed. Postgres drops the lock if this
/// connection dies.
pub const WRITER_LEASE_KEY: i64 = 0x4F56_4D44;

pub struct WriterLease {
    conn: PgConnection,
    key: i64,
}

impl WriterLease {
    pub async fn acquire(database_url: &str) -> anyhow::Result<Self> {
        Self::acquire_key(database_url, WRITER_LEASE_KEY).await
    }

    pub async fn acquire_key(database_url: &str, key: i64) -> anyhow::Result<Self> {
        let mut conn = PgConnection::connect(database_url)
            .await
            .context("connecting writer lease")?;
        sqlx::query("SELECT pg_advisory_lock($1)")
            .bind(key)
            .execute(&mut conn)
            .await
            .context("acquiring writer lease")?;
        Ok(Self { conn, key })
    }

    pub async fn release(mut self) -> anyhow::Result<()> {
        sqlx::query("SELECT pg_advisory_unlock($1)")
            .bind(self.key)
            .execute(&mut self.conn)
            .await
            .context("releasing writer lease")?;
        self.conn.close().await.context("closing writer lease")?;
        Ok(())
    }
}
