//! Collectors that stop, and one that has more to score than it can do at once, on a real Postgres
//! (`DATABASE_URL`). The tests take turns: a collector takes the work of every project.

mod common;

use common::scoring::{Judge, Scoring, span};
use serde_json::Value;
use tokio::sync::{Mutex, MutexGuard};
use uuid::Uuid;

const HELPFUL: (&str, &str, &str) = ("helpful", "llm", "It helps.");
const VALID: (&str, &str, &str) = ("output_is_valid_json", "deterministic", "");

/// No test finds the work of the one before.
async fn turn() -> (Scoring, MutexGuard<'static, ()>) {
    static ONE_AT_A_TIME: Mutex<()> = Mutex::const_new(());
    let turn = ONE_AT_A_TIME.lock().await;
    let scoring = Scoring::new(Judge::start().await).await;
    sqlx::query("DELETE FROM overbae_tracework").execute(scoring.pg.pool()).await.unwrap();
    (scoring, turn)
}

fn root(project: Uuid, trace: &str, output: &str) -> Value {
    let input = format!("a question of {project}");
    span([trace, "ff", ""], 0, &[("overmind.input", &input), ("overmind.output", output)])
}

#[tokio::test(flavor = "multi_thread")]
async fn a_collector_that_stops_leaves_its_answers_to_the_next() {
    const STEPS: usize = 24;
    let (scoring, _turn) = turn().await;
    let project = scoring.project(5.0, &[]).await;
    let asked = || scoring.judge.asked_about(&project.to_string());
    let step = |n: usize| {
        let expectation = format!("Step {n:02} explains itself briefly.");
        let texts = [("overmind.output", "done"), ("overmind.expect", expectation.as_str())];
        span(["a1", &format!("{n:02x}"), "ff"], n as i64, &texts)
    };
    let spans = std::iter::once(root(project, "a1", "an answer")).chain((1..=STEPS).map(step));
    scoring.send(project, spans.collect()).await;
    let first = scoring.start_scoring();
    scoring.until("it is judged", async || !asked().is_empty()).await;
    first.stop().await;
    let answers = asked().len();
    assert!(answers < STEPS, "all {answers} were asked before the stop");
    assert_eq!(scoring.charges(project).await.len(), answers);
    assert_eq!(scoring.work(project).await.0, 1);

    scoring.until("they are stored", async || scoring.scores(project).len() >= answers).await;
    sqlx::query("UPDATE overbae_tracework SET due_at = now() WHERE project_id = $1")
        .bind(project)
        .execute(scoring.pg.pool())
        .await
        .unwrap();
    let second = scoring.start_scoring();
    scoring.all_scored(project).await;
    second.stop().await;
    let mut once = asked();
    once.dedup();
    // Each step, and the path of the whole trace.
    assert_eq!((once.len(), asked().len()), (STEPS + 1, STEPS + 1));
    let whole = scoring.scores(project).pop().unwrap();
    assert_eq!(whole.span_count, Some(STEPS as i32 + 1));
}

#[tokio::test(flavor = "multi_thread")]
async fn a_busy_project_does_not_hold_up_a_small_one() {
    let (scoring, _turn) = turn().await;
    let (busy, small) =
        (scoring.project(50.0, &[HELPFUL]).await, scoring.project(5.0, &[HELPFUL]).await);
    let many = (0..1_000).map(|n| root(busy, &format!("{n:03x}"), "said briefly"));
    scoring.send(busy, many.collect()).await;
    let collector = scoring.start_scoring();
    let judged = || scoring.judge.asked_about(&busy.to_string()).len();
    scoring.until("the busy project is scored", async || judged() > 0).await;
    scoring.send(small, vec![root(small, "a1", "an answer")]).await;
    scoring.all_scored(small).await;
    assert_eq!(scoring.scores(small).len(), 2);
    assert!(judged() < 1_000, "the busy project went first");
    collector.stop().await;
}

#[tokio::test(flavor = "multi_thread")]
async fn a_project_with_slow_checks_leaves_places_to_the_others() {
    let (scoring, _turn) = turn().await;
    let (slow, quick) =
        (scoring.project(5.0, &[HELPFUL]).await, scoring.project(5.0, &[VALID]).await);
    // More than one collector takes at once.
    let many = (0..320).map(|n| root(slow, &format!("{n:03x}"), "said at length"));
    scoring.send(slow, many.collect()).await;
    let collector = scoring.start_scoring();
    let judged = || scoring.judge.asked_about(&slow.to_string()).len();
    scoring.until("the slow project is scored", async || judged() >= 32).await;
    scoring.send(quick, vec![root(quick, "a1", "{}")]).await;
    scoring.all_scored(quick).await;
    assert_eq!(scoring.scores(quick).len(), 2);
    assert_eq!(scoring.scores(slow).len(), 0, "the quick project waited for the slow one");
    collector.die().await;
}
