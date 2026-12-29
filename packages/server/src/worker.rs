//! What the scorer and the signaler have in common. They take due work, some of every project, and
//! hold it until they are done. They take it in rounds, because to open the store costs more than
//! to read a few traces more.

use std::{
    collections::HashMap,
    sync::{Arc, Mutex, Weak},
    time::Duration,
};

use controlplane::{Claim, WorkQueue};
use tokio::sync::{OwnedSemaphorePermit, Semaphore, watch};
use uuid::Uuid;

use crate::old_files::OldFiles;

/// The work of a collector that died is due again after this. One that lives keeps its work while
/// the database is away for two minutes.
const HOLD: Duration = Duration::from_secs(3 * 60);
const LOOK: Duration = Duration::from_millis(250);
/// Work of a project whose last days still come from its old file goes back for this long.
const MOVES: Duration = Duration::from_secs(30);
/// Failures in a row after which someone has to look.
const FAILED_LOOKS: i16 = 5;

/// Work that nobody else gets until this is dropped, and its place among what this process does at
/// the same time.
pub struct Taken {
    pub claim: Claim,
    _place: OwnedSemaphorePermit,
}

/// Takes work until `stop` and hands it over in rounds. Returns once all of it was dropped.
pub async fn take_rounds(
    queue: &WorkQueue,
    old_files: &OldFiles,
    places: usize,
    mut stop: watch::Receiver<bool>,
    mut start: impl FnMut(Vec<Arc<Taken>>),
) {
    let free = Arc::new(Semaphore::new(places));
    let held = Mutex::new(Vec::<Weak<Taken>>::new());
    let alive = || -> Vec<Arc<Taken>> {
        let mut held = held.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
        held.retain(|taken| taken.strong_count() > 0);
        held.iter().filter_map(Weak::upgrade).collect()
    };
    let holding = async {
        loop {
            tokio::time::sleep(HOLD / 3).await;
            let taken = alive();
            if let Err(error) = queue.keep(taken.iter().map(|taken| &taken.claim), HOLD).await {
                tracing::warn!(?error, "work could not be held");
            }
        }
    };
    let taking = async {
        // While others wait, a project never has more than this.
        let share = (places / 4) as i64;
        let mut each = share;
        while !*stop.borrow() {
            tokio::select! {
                // A round is worth it with some room only.
                _ = free.acquire_many((places / 4) as u32) => {}
                _ = stop.changed() => break,
            }
            let room = free.available_permits();
            let mut of_project = HashMap::<Uuid, i64>::new();
            for taken in alive() {
                *of_project.entry(taken.claim.project).or_default() += 1;
            }
            let claims = queue.claim(room as i64, each, &of_project, HOLD).await;
            let claims = claims.unwrap_or_else(|error| {
                tracing::warn!(?error, "work could not be taken; the next round does it");
                Vec::new()
            });
            // The claim starts with the project that waits longest. When it leaves no room for the
            // others, the next round takes fewer of each.
            let full = claims.len() == room;
            each = if full { (each / 2).max(1) } else { (each * 2).min(share) };
            let taken: Vec<Arc<Taken>> = put_early_back(queue, old_files, claims)
                .await
                .into_iter()
                .zip(std::iter::from_fn(|| Arc::clone(&free).try_acquire_owned().ok()))
                .map(|(claim, place)| Arc::new(Taken { claim, _place: place }))
                .collect();
            if !taken.is_empty() {
                let mut held = held.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
                held.extend(taken.iter().map(Arc::downgrade));
                drop(held);
                start(taken);
            }
            if !full {
                let _ = tokio::time::timeout(LOOK, stop.changed()).await;
            }
        }
        let _ = free.acquire_many(places as u32).await;
    };
    tokio::select! {
        () = taking => {}
        () = holding => {}
    }
}

/// Puts the work of projects whose last days are still to come back as it was, and returns the
/// rest. When something fails, the work comes back by itself.
async fn put_early_back(
    queue: &WorkQueue,
    old_files: &OldFiles,
    claims: Vec<Claim>,
) -> Vec<Claim> {
    let projects = claims.iter().map(|claim| claim.project).collect();
    let behind = match old_files.behind(projects).await {
        Ok(behind) => behind,
        Err(error) => {
            tracing::warn!(?error, "nobody knows which projects are moved; work waits");
            return Vec::new();
        }
    };
    let (early, ready): (Vec<_>, _) =
        claims.into_iter().partition(|claim| behind.contains(&claim.project));
    for claim in &early {
        let _ = queue.later(claim, MOVES, claim.attempts, &claim.state).await;
    }
    ready
}

/// Puts work back after a failure that says nothing about it.
pub async fn put_back(queue: &WorkQueue, claim: &Claim, error: &anyhow::Error) {
    let attempts = claim.attempts.saturating_add(1);
    if attempts == FAILED_LOOKS {
        tracing::error!(project_id = %claim.project, key = claim.key, ?error, "a trace cannot be judged");
    } else {
        tracing::warn!(project_id = %claim.project, key = claim.key, ?error, "judging failed; it is tried again");
    }
    let wait = Duration::from_secs(5) * 2u32.pow(attempts.min(9) as u32);
    // When this fails too, the work comes back by itself.
    let _ = queue.later(claim, wait, attempts, &claim.state).await;
}
