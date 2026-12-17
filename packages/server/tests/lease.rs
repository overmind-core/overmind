use std::{
    path::PathBuf,
    process::{Child, Command, Stdio},
    sync::Arc,
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

use server::lease::{LeaseTiming, WriterLease};
use sqlx::{Connection, postgres::PgConnection};

/// A second process must not open a project database while the first holds the
/// lease, and it serves once the first has closed that database and released it.
#[tokio::test]
async fn second_process_does_not_open_a_project_database_until_the_lease_is_released() {
    if std::env::var("OVERMIND_LEASE_ROLE").ok().as_deref() == Some("waiter") {
        run_waiter().await;
        return;
    }

    let data_dir = std::env::temp_dir().join(format!(
        "overmind_lease_{}_{}",
        std::process::id(),
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ));
    std::fs::create_dir_all(&data_dir).unwrap();
    let project_id = project_id();
    let key = lease_key();
    let database_url = database_url();

    let holder = WriterLease::acquire_key(&database_url, key, LeaseTiming::default()).await.unwrap();
    let pool = Arc::new(server::ProjectStorePool::new(pool_config(&data_dir)));
    pool.get_or_open(&project_id).unwrap();

    let mut child = Command::new(std::env::current_exe().unwrap())
        .arg("second_process_does_not_open_a_project_database_until_the_lease_is_released")
        .arg("--exact")
        .env("OVERMIND_LEASE_ROLE", "waiter")
        .env("OVERMIND_LEASE_KEY", key.to_string())
        .env("OVERMIND_LEASE_DATA", &data_dir)
        .env("OVERMIND_LEASE_PROJECT", &project_id)
        .env("DATABASE_URL", &database_url)
        .stdin(Stdio::null())
        .stdout(Stdio::inherit())
        .stderr(Stdio::inherit())
        .spawn()
        .unwrap();
    let _kill = KillOnDrop(&mut child);

    wait_for(&data_dir.join("waiting"), Duration::from_secs(30));
    assert!(
        !data_dir.join("opened").exists(),
        "waiter opened a project database while the lease was held"
    );

    pool.shutdown_all().await;
    drop(pool);
    holder.release().await.unwrap();

    wait_for(&data_dir.join("opened"), Duration::from_secs(30));
    if let Ok(err) = std::fs::read_to_string(data_dir.join("error")) {
        panic!("waiter failed after the lease was released: {err}");
    }
    let port: u16 = wait_for_text(&data_dir.join("port"), Duration::from_secs(10))
        .trim()
        .parse()
        .unwrap();
    let body = http_get(port);
    assert!(
        body.contains("200") && body.contains("ok"),
        "waiter did not serve after the lease was released: {body}"
    );
}

/// Postgres frees the lock when the session ends, so the holder has to notice.
#[tokio::test]
async fn holder_learns_that_its_session_ended() {
    let key = lease_key();
    let mut lease = WriterLease::acquire_key(&database_url(), key, quick())
        .await
        .unwrap();
    tokio::time::timeout(Duration::from_millis(500), lease.lost())
        .await
        .expect_err("a live session was reported as lost");

    let mut admin = PgConnection::connect(&database_url()).await.unwrap();
    let ended = sqlx::query(
        "SELECT pg_terminate_backend(pid) FROM pg_locks WHERE locktype = 'advisory' \
         AND ((classid::bigint << 32) | objid::bigint) = $1",
    )
    .bind(key)
    .execute(&mut admin)
    .await
    .unwrap();
    assert_eq!(ended.rows_affected(), 1);

    tokio::time::timeout(Duration::from_secs(10), lease.lost())
        .await
        .expect("the holder did not notice that its session ended");
}

/// A proxy can keep the session of a dead process, so the lock alone never becomes free.
#[tokio::test]
async fn waiter_takes_over_from_a_silent_holder_only() {
    let key = lease_key();
    let holder = WriterLease::acquire_key(&database_url(), key, quick())
        .await
        .unwrap();
    tokio::time::timeout(
        Duration::from_secs(3),
        WriterLease::acquire_key(&database_url(), key, quick()),
    )
    .await
    .err()
    .expect("a live holder lost its lease");
    holder.release().await.unwrap();

    let mut dead = PgConnection::connect(&database_url()).await.unwrap();
    sqlx::query("SELECT pg_advisory_lock($1)")
        .bind(key)
        .execute(&mut dead)
        .await
        .unwrap();
    tokio::time::timeout(
        Duration::from_secs(10),
        WriterLease::acquire_key(&database_url(), key, quick()),
    )
    .await
    .expect("the lease of a dead process was never taken over")
    .unwrap();
}

fn quick() -> LeaseTiming {
    LeaseTiming {
        ping_every: Duration::from_millis(100),
        silent_for: Duration::from_secs(1),
    }
}

async fn run_waiter() {
    let data_dir = PathBuf::from(std::env::var("OVERMIND_LEASE_DATA").unwrap());
    let project_id = std::env::var("OVERMIND_LEASE_PROJECT").unwrap();
    let key: i64 = std::env::var("OVERMIND_LEASE_KEY")
        .unwrap()
        .parse()
        .unwrap();
    std::fs::write(data_dir.join("waiting"), "1").unwrap();
    let _lease = WriterLease::acquire_key(&database_url(), key, LeaseTiming::default())
        .await
        .unwrap();
    let pool = Arc::new(server::ProjectStorePool::new(pool_config(&data_dir)));
    if let Err(err) = pool.get_or_open(&project_id) {
        std::fs::write(data_dir.join("error"), err.to_string()).ok();
        std::process::exit(1);
    }
    std::fs::write(data_dir.join("opened"), "1").unwrap();
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let port = listener.local_addr().unwrap().port();
    std::fs::write(data_dir.join("port"), port.to_string()).unwrap();
    let project_id = project_id.clone();
    let app = axum::Router::new().route(
        "/healthz",
        axum::routing::get(move || {
            let pool = Arc::clone(&pool);
            let project_id = project_id.clone();
            async move {
                if pool.get_cached(&project_id).is_some() {
                    "ok"
                } else {
                    "closed"
                }
            }
        }),
    );
    axum::serve(listener, app).await.unwrap();
}

fn pool_config(data_dir: &std::path::Path) -> server::ProjectPoolConfig {
    server::ProjectPoolConfig {
        data_dir: data_dir.to_path_buf(),
        max_open: 2,
        ingest_buffered: false,
        ..Default::default()
    }
}

fn database_url() -> String {
    std::env::var("DATABASE_URL")
        .unwrap_or_else(|_| "postgres://overbae:overbae@127.0.0.1:5432/overbae".into())
}

fn lease_key() -> i64 {
    let mixed = (std::process::id() as u64 as i64) << 32
        | SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .subsec_nanos() as i64;
    mixed & 0x7fff_ffff_ffff_ffff
}

fn project_id() -> String {
    let mixed = (std::process::id() as u128) << 64
        | SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
    format!(
        "{:08x}-{:04x}-4{:03x}-a{:03x}-{:012x}",
        (mixed >> 96) as u32,
        ((mixed >> 80) as u16),
        ((mixed >> 68) as u16) & 0x0fff,
        ((mixed >> 56) as u16) & 0x0fff,
        mixed & 0x0000_ffff_ffff_ffff
    )
}

fn wait_for(path: &std::path::Path, timeout: Duration) {
    let text = wait_for_text(path, timeout);
    assert!(
        !text.is_empty() || path.exists(),
        "missing {}",
        path.display()
    );
}

fn wait_for_text(path: &std::path::Path, timeout: Duration) -> String {
    let deadline = Instant::now() + timeout;
    loop {
        if let Ok(text) = std::fs::read_to_string(path) {
            if !text.is_empty() {
                return text;
            }
        }
        if Instant::now() >= deadline {
            panic!("timed out waiting for {}", path.display());
        }
        std::thread::sleep(Duration::from_millis(50));
    }
}

fn http_get(port: u16) -> String {
    use std::io::{Read, Write};
    let mut stream = std::net::TcpStream::connect(("127.0.0.1", port)).unwrap();
    stream
        .write_all(b"GET /healthz HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
        .unwrap();
    let mut body = String::new();
    stream.read_to_string(&mut body).unwrap();
    body
}

struct KillOnDrop<'a>(&'a mut Child);

impl Drop for KillOnDrop<'_> {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}
