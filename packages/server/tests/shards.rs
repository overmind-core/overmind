//! Two collectors share the projects of one data directory.

use std::{
    net::SocketAddr,
    path::{Path, PathBuf},
    sync::Arc,
    time::{Duration, SystemTime, UNIX_EPOCH},
};

use axum::{Router, extract::Request, middleware::Next};
use controlplane::{AuthRegistry, PgControlPlaneStore, fixtures};
use server::{
    ProjectPoolConfig, ProjectStorePool,
    lease::{LeaseTiming, WriterLease},
};
use serde_json::{Value, json};
use sqlx::{Connection, postgres::PgConnection};

struct Collector {
    address: SocketAddr,
    pool: Arc<ProjectStorePool>,
    lease: WriterLease,
    server: tokio::task::JoinHandle<()>,
}

impl Collector {
    /// As `main` does it: the address is known, the lease comes next, and then it serves.
    async fn start(store: &PgControlPlaneStore, key: i64, data_dir: &Path) -> Self {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let lease = acquire(key, 2, Some(&address.to_string())).await;
        let pool = Arc::new(ProjectStorePool::new(ProjectPoolConfig {
            data_dir: data_dir.to_path_buf(),
            max_open: 8,
            ingest_buffered: false,
            share: lease.share(),
            ..Default::default()
        }));
        let judges = evals::OpenRouterJevClient::new(evals::JevClientConfig::from_env()).unwrap();
        let auth = AuthRegistry::new(store.clone(), b"shards-test-secret".to_vec(), None).unwrap();
        let app: Router = server::multi_project_router(
            store.clone(),
            auth,
            Arc::clone(&pool),
            Arc::new(judges),
            true,
        );
        let name = address.to_string();
        let app = app.layer(axum::middleware::from_fn(move |req: Request, next: Next| {
            let name = name.clone();
            async move {
                let mut response = next.run(req).await;
                response.headers_mut().append("x-test-served-by", name.parse().unwrap());
                response
            }
        }));
        let server = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        Self {
            address,
            pool,
            lease,
            server,
        }
    }

    async fn stop(self) {
        self.server.abort();
        let _ = self.server.await;
        self.pool.shutdown_all().await;
        assert!(self.pool.all_closed(Duration::from_secs(5)).await);
        self.lease.release().await.unwrap();
    }

    fn owns(&self, project: uuid::Uuid) -> bool {
        self.lease.share().owns(project)
    }

    fn request(&self, tenant: &fixtures::SeededTenant, path: &str, body: &Value) -> reqwest::RequestBuilder {
        reqwest::Client::new()
            .post(format!("http://{}{path}", self.address))
            .header("authorization", format!("Bearer {}", tenant.raw_key))
            .json(body)
    }
}

fn export(trace: &str, span: &str) -> Value {
    let now = SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_nanos();
    json!({"resourceSpans": [{
        "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "agent"}}]},
        "scopeSpans": [{"scope": {"name": "test"}, "spans": [{
            "traceId": trace, "spanId": span, "name": "llm.chat", "kind": 1,
            "startTimeUnixNano": now.to_string(), "endTimeUnixNano": (now + 1_000_000).to_string(),
        }]}]
    }]})
}

fn served_by(response: &reqwest::Response) -> Vec<String> {
    response
        .headers()
        .get_all("x-test-served-by")
        .iter()
        .map(|value| value.to_str().unwrap().to_string())
        .collect()
}

#[tokio::test]
async fn a_request_reaches_the_owner_of_its_project_through_either_collector() {
    let store = PgControlPlaneStore::connect(&database_url()).await.unwrap();
    let data_dir = data_dir();
    let key = lease_key();
    let one = Collector::start(&store, key, &data_dir).await;
    let two = Collector::start(&store, key, &data_dir).await;
    assert_ne!(one.lease.share().index(), two.lease.share().index());

    let mut tenants = Vec::new();
    for number in 0.. {
        let email = format!("shards-{key}-{number}@test.local");
        let tenant = fixtures::seed_tenant(&store, &email, false, &["read", "write", "ingest"])
            .await
            .unwrap();
        assert_ne!(one.owns(tenant.project_id), two.owns(tenant.project_id));
        tenants.push(tenant);
        let of_one = tenants.iter().filter(|t| one.owns(t.project_id)).count();
        if of_one > 0 && of_one < tenants.len() {
            break;
        }
    }

    for tenant in &tenants {
        let project = tenant.project_id.to_string();
        let (owner, other) = if one.owns(tenant.project_id) { (&one, &two) } else { (&two, &one) };
        for (collector, trace, span) in [
            (other, "0af7651916cd43dd8448eb211c80319c", "1111111111111111"),
            (owner, "4bf92f3577b34da6a3ce929d0e0e4736", "2222222222222222"),
        ] {
            let sent = collector
                .request(tenant, "/v1/traces", &export(trace, span))
                .send()
                .await
                .unwrap();
            assert_eq!(sent.status(), 200);
        }
        for (collector, hops) in [(other, vec![owner, other]), (owner, vec![owner])] {
            let list = collector
                .request(tenant, "/api.v1.TraceService/ListTraces", &json!({}))
                .send()
                .await
                .unwrap();
            let expected: Vec<String> = hops.iter().map(|c| c.address.to_string()).collect();
            assert_eq!(served_by(&list), expected);
            assert_eq!(list.headers().get_all("access-control-allow-origin").iter().count(), 1);
            assert_eq!(list.status(), 200);
            let list: Value = list.json().await.unwrap();
            assert_eq!(list["totalCount"], "2");
        }
        assert!(owner.pool.get_cached(&project).is_some());
        assert!(other.pool.get_cached(&project).is_none());
        let refused = other.pool.get_or_open(&project).err().expect("two writers for one file");
        assert!(refused.to_string().contains("another collector"), "{refused}");

        // An unknown caller gets its answer from the collector that it asked.
        let stranger = reqwest::Client::new()
            .post(format!("http://{}/api.v1.TraceService/ListTraces", other.address))
            .header("x-project-id", &project)
            .json(&json!({}))
            .send()
            .await
            .unwrap();
        assert_eq!(stranger.status(), 401);
        assert_eq!(served_by(&stranger), [other.address.to_string()]);

        // The mark of a passed request only ever stops one.
        let marked = |collector: &Collector| {
            collector
                .request(tenant, "/api.v1.TraceService/ListTraces", &json!({}))
                .header("x-overmind-passed-on", "1")
                .send()
        };
        let stopped = marked(other).await.unwrap();
        assert_eq!(stopped.status(), 503);
        assert_eq!(stopped.headers()["retry-after"], "1");
        assert_eq!(marked(owner).await.unwrap().status(), 200);
    }

    // The next collector takes over the share, and requests find it at its new address.
    let moved = tenants.iter().find(|t| two.owns(t.project_id)).unwrap();
    let index = two.lease.share().index();
    two.stop().await;
    let three = Collector::start(&store, key, &data_dir).await;
    assert_eq!(three.lease.share().index(), index);
    let list = one
        .request(moved, "/api.v1.TraceService/ListTraces", &json!({}))
        .send()
        .await
        .unwrap();
    assert_eq!(list.status(), 200);
    let list: Value = list.json().await.unwrap();
    assert_eq!(list["totalCount"], "2");

    one.stop().await;
    three.stop().await;
    for tenant in tenants {
        fixtures::delete_user(&store, tenant.user_id).await;
    }
    std::fs::remove_dir_all(data_dir).unwrap();
}

/// While `COLLECTOR_COUNT` changes, collectors of the old and the new count run side by side.
#[tokio::test]
async fn a_share_waits_until_every_one_of_its_slots_is_free() {
    let key = lease_key();
    let whole = acquire(key, 1, None).await;
    assert!(whole.share().is_all());
    refused(key, 2).await;
    whole.release().await.unwrap();

    let first = acquire(key, 2, None).await;
    let second = acquire(key, 2, None).await;
    let mut indexes = [first.share().index(), second.share().index()];
    indexes.sort_unstable();
    assert_eq!(indexes, [0, 1]);
    refused(key, 2).await;
    first.release().await.unwrap();
    refused(key, 1).await;
    second.release().await.unwrap();
    acquire(key, 1, None).await.release().await.unwrap();
}

/// The release before the slots takes one lock for itself alone.
#[tokio::test]
async fn an_older_collector_and_a_new_one_never_run_together() {
    let key = lease_key();
    let mut older = PgConnection::connect(&database_url()).await.unwrap();
    let try_lock = "SELECT pg_try_advisory_lock($1)";
    let held: bool = sqlx::query_scalar(try_lock).bind(key).fetch_one(&mut older).await.unwrap();
    assert!(held);
    refused(key, 1).await;
    refused(key, 2).await;
    sqlx::query("SELECT pg_advisory_unlock($1)").bind(key).execute(&mut older).await.unwrap();

    let new = acquire(key, 2, None).await;
    let held: bool = sqlx::query_scalar(try_lock).bind(key).fetch_one(&mut older).await.unwrap();
    assert!(!held);
    new.release().await.unwrap();
    let held: bool = sqlx::query_scalar(try_lock).bind(key).fetch_one(&mut older).await.unwrap();
    assert!(held);
}

/// Silence counts from 3 seconds, so that nobody takes over within `refused`.
fn timing() -> LeaseTiming {
    LeaseTiming {
        ping_every: Duration::from_millis(100),
        silent_for: Duration::from_secs(3),
    }
}

async fn acquire(key: i64, count: u32, address: Option<&str>) -> WriterLease {
    let url = database_url();
    let lease = WriterLease::acquire_share(&url, key, count, address, timing());
    tokio::time::timeout(Duration::from_secs(10), lease)
        .await
        .expect("the lease is not free")
        .unwrap()
}

async fn refused(key: i64, count: u32) {
    let url = database_url();
    let lease = WriterLease::acquire_share(&url, key, count, None, timing());
    let taken = tokio::time::timeout(Duration::from_millis(700), lease).await;
    assert!(taken.is_err(), "{count} collectors got a lease that another one holds");
}

fn database_url() -> String {
    std::env::var("DATABASE_URL")
        .unwrap_or_else(|_| "postgres://overbae:overbae@127.0.0.1:5432/overbae".into())
}

fn lease_key() -> i64 {
    (uuid::Uuid::new_v4().as_u128() & 0x7fff_ffff) as i64
}

fn data_dir() -> PathBuf {
    let dir = std::env::temp_dir().join(format!("overmind_shards_{}", uuid::Uuid::new_v4()));
    std::fs::create_dir_all(&dir).unwrap();
    dir
}
