//! The queue of work against a real Postgres, given by `DATABASE_URL`.

use std::{
    collections::{HashMap, HashSet},
    time::Duration,
};

use controlplane::{Claim, PgControlPlaneStore, WorkKind, WorkQueue};
use serde_json::json;
use tokio::sync::{Mutex, MutexGuard};
use uuid::Uuid;

const NOW: Duration = Duration::ZERO;
const LONG: Duration = Duration::from_secs(60);

/// The queue is for all projects, so the tests take turns.
static ALONE: Mutex<()> = Mutex::const_new(());

async fn queue() -> (WorkQueue, MutexGuard<'static, ()>) {
    let alone = ALONE.lock().await;
    let url = std::env::var("DATABASE_URL").expect("DATABASE_URL names a Postgres database");
    let pg = PgControlPlaneStore::connect(&url).await.unwrap();
    sqlx::query("DELETE FROM overbae_tracework").execute(pg.pool()).await.unwrap();
    (WorkQueue::new(pg.pool().clone(), WorkKind::Score), alone)
}

fn work(project: Uuid, count: usize) -> Vec<(Uuid, String)> {
    (0..count).map(|n| (project, format!("t{n}"))).collect()
}

fn keys(claims: &[Claim]) -> Vec<&str> {
    claims.iter().map(|claim| claim.key.as_str()).collect()
}

#[tokio::test(flavor = "multi_thread")]
async fn two_collectors_never_get_the_same_work() {
    let (queue, _alone) = queue().await;
    let noted: Vec<_> = (0..4).flat_map(|_| work(Uuid::new_v4(), 250)).collect();
    queue.note(&noted, NOW, NOW).await.unwrap();
    let collectors: Vec<_> = (0..8)
        .map(|_| {
            let queue = queue.clone();
            tokio::spawn(async move {
                let mut taken = Vec::new();
                loop {
                    let claims = queue.claim(20, 7, &HashMap::new(), LONG).await.unwrap();
                    if claims.is_empty() {
                        return taken;
                    }
                    taken.extend(claims.into_iter().map(|claim| (claim.project, claim.key)));
                }
            })
        })
        .collect();
    let mut taken = Vec::new();
    for collector in collectors {
        taken.extend(collector.await.unwrap());
    }
    assert_eq!(taken.len(), noted.len());
    assert_eq!(taken.into_iter().collect::<HashSet<_>>(), noted.into_iter().collect());
}

#[tokio::test]
async fn work_comes_back_when_its_collector_died() {
    let (queue, _alone) = queue().await;
    queue.note(&work(Uuid::new_v4(), 2), NOW, NOW).await.unwrap();
    let hold = Duration::from_millis(500);
    let claims = queue.claim(10, 10, &HashMap::new(), hold).await.unwrap();
    assert_eq!(claims.len(), 2);
    assert_eq!(queue.claim(10, 10, &HashMap::new(), hold).await.unwrap().len(), 0);

    // One collector goes on and says so. The other is gone.
    queue.keep(claims[..1].iter(), LONG).await.unwrap();
    tokio::time::sleep(hold * 2).await;
    assert_eq!(keys(&queue.claim(10, 10, &HashMap::new(), hold).await.unwrap()), [&claims[1].key]);
}

#[tokio::test]
async fn work_that_changed_while_someone_held_it_is_due_again() {
    let (queue, _alone) = queue().await;
    let noted = work(Uuid::new_v4(), 1);
    queue.note(&noted, NOW, NOW).await.unwrap();
    for ends in [true, false, true] {
        let [claim] = &queue.claim(1, 1, &HashMap::new(), LONG).await.unwrap()[..] else { panic!() };
        queue.note(&noted, NOW, NOW).await.unwrap();
        assert_eq!(queue.claim(1, 1, &HashMap::new(), LONG).await.unwrap().len(), 0, "it was taken from its holder");
        if ends {
            queue.done(std::iter::once(claim)).await.unwrap();
        } else {
            queue.later(claim, LONG, 0, &json!({})).await.unwrap();
        }
    }
    let [claim] = &queue.claim(1, 1, &HashMap::new(), LONG).await.unwrap()[..] else { panic!() };
    queue.done(std::iter::once(claim)).await.unwrap();
    assert_eq!(queue.waiting(noted[0].0, &["t0".into()]).await.unwrap(), [] as [&str; 0]);
}

#[tokio::test]
async fn work_that_waits_comes_forward_when_it_changes() {
    let (queue, _alone) = queue().await;
    let noted = work(Uuid::new_v4(), 1);
    queue.note(&noted, NOW, NOW).await.unwrap();
    let [claim] = &queue.claim(1, 1, &HashMap::new(), LONG).await.unwrap()[..] else { panic!() };
    queue.later(claim, LONG, 0, &json!({ "asked": 1 })).await.unwrap();
    assert_eq!(queue.claim(1, 1, &HashMap::new(), LONG).await.unwrap().len(), 0);
    queue.note(&noted, NOW, LONG).await.unwrap();
    let [again] = &queue.claim(1, 1, &HashMap::new(), LONG).await.unwrap()[..] else { panic!() };
    assert_eq!(again.state, json!({ "asked": 1 }));
}

#[tokio::test]
async fn a_busy_project_leaves_room_for_a_small_one() {
    let (queue, _alone) = queue().await;
    let busy = Uuid::new_v4();
    // What a collector gets of the busy project and of another, when it has so much of the first.
    let gets = async |busy_has: i64, other: Uuid| {
        let has = HashMap::from([(busy, busy_has)]);
        let claims = queue.claim(100, 10, &has, LONG).await.unwrap();
        let of = |project| claims.iter().filter(|claim| claim.project == project).count();
        (of(busy), of(other))
    };
    queue.note(&work(busy, 5_000), NOW, NOW).await.unwrap();
    assert_eq!(gets(0, busy).await.0, 30, "alone it gets three shares");
    assert_eq!(gets(25, busy).await.0, 5);
    for (busy_has, busy_gets) in [(0, 10), (7, 3), (30, 0)] {
        let small = Uuid::new_v4();
        queue.note(&work(small, 1), NOW, NOW).await.unwrap();
        assert_eq!(gets(busy_has, small).await, (busy_gets, 1));
    }
}
