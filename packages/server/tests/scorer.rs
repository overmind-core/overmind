//! Scoring by two collectors at once, with judges behind HTTP, on a real Postgres (`DATABASE_URL`).

mod common;

use std::{sync::Arc, time::Duration};

use common::scoring::{Judge, Scoring, span};
use controlplane::{WorkKind, WorkQueue};
use serde_json::Value;
use server::scorer::PROJECT_TTL;
use tokio::sync::OnceCell;
use trace_types::ScoreRecord;
use uuid::Uuid;

const HELPFUL: (&str, &str, &str) = ("helpful", "llm", "It helps.");
const VALID: (&str, &str, &str) = ("output_is_valid_json", "deterministic", "");
const SILENT: (&str, &str, &str) = ("silent", "llm", "Status 504");
/// What the judge is asked about a trace of more than one step.
const PATH: &str = "Each step moves toward the intent, no step is unnecessary or out of order, and the agent recovers sensibly from errors.";

/// All tests share two collectors that score, on a thread of their own.
async fn scoring() -> Scoring {
    static JUDGE: OnceCell<Arc<Judge>> = OnceCell::const_new();
    let judge = JUDGE.get_or_init(|| async {
        let (started, judge) = tokio::sync::oneshot::channel();
        std::thread::spawn(move || {
            let runtime = tokio::runtime::Builder::new_multi_thread().enable_all().build();
            runtime.unwrap().block_on(async {
                let scoring = Scoring::new(Judge::start().await).await;
                let _both = [scoring.start_scoring(), scoring.start_scoring()];
                started.send(Arc::clone(&scoring.judge)).ok().unwrap();
                std::future::pending::<()>().await;
            });
        });
        judge.await.unwrap()
    });
    Scoring::new(Arc::clone(judge.await)).await
}

/// The root of a trace. The project is in every question about the trace.
fn root(project: Uuid, trace: &str, output: &str) -> Value {
    let input = format!("a question of {project}");
    span([trace, "ff", ""], 0, &[
        ("overmind.span.type", "workflow"),
        ("overmind.input", &input),
        ("overmind.output", output),
    ])
}

fn tool(trace: &str, id: &str, at: i64) -> Value {
    let output = format!("{{\"found\": \"{id}\"}}");
    span([trace, id, "ff"], at, &[("overmind.span.type", "tool"), ("overmind.output", &output)])
}

/// The rows of a span, or of the trace itself, the oldest first.
fn of(scores: &[ScoreRecord], trace: &str, span: Option<&str>) -> Vec<ScoreRecord> {
    let named = |score: &&ScoreRecord| {
        score.trace_id == format!("{trace:0<32}")
            && score.span_id == span.map(|id| format!("{id:0<16}"))
    };
    scores.iter().filter(named).cloned().collect()
}

#[tokio::test]
async fn a_trace_is_scored_and_paid_for_once() {
    let scoring = scoring().await;
    let project = scoring.project(5.0, &[HELPFUL, VALID]).await;
    let spans = vec![root(project, "a1", "a wrong answer"), tool("a1", "01", 1)];
    scoring.send(project, spans.clone()).await;
    scoring.all_scored(project).await;

    let scores = scoring.scores(project);
    assert_eq!(scores.len(), 3);
    let [root_score] = &of(&scores, "a1", Some("ff"))[..] else { panic!("{scores:?}") };
    assert_eq!(root_score.metrics["helpful"]["reason"], "The answer is missing.");
    let [whole] = &of(&scores, "a1", None)[..] else { panic!("{scores:?}") };
    assert_eq!((whole.score, whole.passed, whole.span_count), (Some(0.0), Some(false), Some(2)));
    // Two decisions, and an explanation of each low score.
    assert_eq!(scoring.judge.asked_about(&project.to_string()), [PATH, HELPFUL.2]);
    assert_eq!(scoring.charges(project).await, [1, 1, 2, 2]);

    // The same export again changes nothing.
    scoring.send(project, spans).await;
    scoring.all_scored(project).await;
    assert_eq!(scoring.scores(project), scores);
    assert_eq!(scoring.judge.asked_about(&project.to_string()).len(), 2);
}

#[tokio::test]
async fn a_trace_that_changes_while_it_is_scored_pays_only_for_what_changed() {
    let scoring = scoring().await;
    let project = scoring.project(5.0, &[HELPFUL, VALID]).await;
    let name = project.to_string();
    let first = vec![root(project, "a1", "an answer given slowly"), tool("a1", "01", 1)];
    scoring.send(project, first).await;
    scoring.until("it is judged", async || !scoring.judge.asked_about(&name).is_empty()).await;
    scoring.send(project, vec![tool("a1", "02", 2)]).await;
    assert_eq!(scoring.scores(project).len(), 0, "the first look goes on");
    scoring.all_scored(project).await;

    let scores = scoring.scores(project);
    for span in ["ff", "01", "02"] {
        assert_eq!(of(&scores, "a1", Some(span)).len(), 1, "{span}");
    }
    let counts: Vec<_> = of(&scores, "a1", None).iter().map(|score| score.span_count).collect();
    assert_eq!(counts, [Some(2), Some(3)]);
    assert_eq!(scoring.judge.asked_about(&name), [PATH, PATH, HELPFUL.2]);
    assert_eq!(scoring.charges(project).await, [1, 1, 1]);
}

#[tokio::test]
async fn both_collectors_score_and_no_trace_is_judged_twice() {
    let scoring = scoring().await;
    let project = scoring.project(5.0, &[HELPFUL]).await;
    let traces = (0..400).map(|n| root(project, &format!("{n:03x}"), &format!("answer {n}")));
    scoring.send(project, traces.collect()).await;
    scoring.all_scored(project).await;
    assert_eq!(scoring.judge.asked_about(&project.to_string()).len(), 400);
    assert_eq!(scoring.charges(project).await, [1; 400]);
    // The span and the trace.
    assert_eq!(scoring.scores(project).len(), 800);
}

#[tokio::test]
async fn a_judge_that_does_not_answer_is_asked_three_times_and_every_answer_is_paid_for_once() {
    let scoring = scoring().await;
    let both = scoring.project(5.0, &[HELPFUL, SILENT]).await;
    // The account of the provider has no money, or asks too much.
    let mut projects = vec![(both, "Status 504", 1)];
    for (expectation, asks) in [("Status 504", 1), ("Status 402", 1), ("Status 429", 3)] {
        projects.push((scoring.project(5.0, &[("only", "llm", expectation)]).await, expectation, asks));
    }
    for (project, ..) in &projects {
        scoring.send(*project, vec![root(*project, "a1", "an answer")]).await;
    }
    let tried = |project: Uuid, about: &str| {
        let asked = scoring.judge.asked_about(&project.to_string());
        asked.iter().filter(|expectation| *expectation == about).count()
    };
    for attempt in 1..=2 {
        for (project, expectation, asks) in &projects {
            scoring.until("it was put back", async || scoring.work(*project).await.1 == 1).await;
            assert_eq!(tried(*project, expectation), attempt * asks, "{expectation}");
            assert_eq!(scoring.scores(*project).len(), 0, "{expectation}");
            // A failed attempt costs what was answered.
            assert_eq!(scoring.charges(*project).await.len(), usize::from(*project == both));
            scoring.make_due(*project).await;
        }
    }
    for (project, expectation, asks) in &projects {
        scoring.all_scored(*project).await;
        assert_eq!(tried(*project, expectation), 3 * asks);
        let scores = scoring.scores(*project);
        assert_eq!(scores.len(), 2);
        if *project == both {
            let [answered] = &of(&scores, "a1", Some("ff"))[..] else { panic!() };
            assert_eq!((answered.score, answered.reason.as_str()), (Some(1.0), ""));
            assert_eq!(answered.metrics["silent"]["error"], "scoring failed after 3 attempts");
            assert_eq!(scoring.charges(*project).await, [1]);
            continue;
        }
        let error = expectation.replace("Status ", "provider_http_");
        for score in scores {
            assert_eq!(score.score, None);
            let reason = format!("The judge did not answer after 3 attempts: {error}.");
            assert_eq!(score.reason, reason);
        }
        assert_eq!(scoring.charges(*project).await.len(), 0);
    }
}

#[tokio::test]
async fn a_trace_that_grows_does_not_use_up_its_attempts() {
    let scoring = scoring().await;
    let project = scoring.project(5.0, &[SILENT]).await;
    let put_back = async || {
        scoring.until("it was put back", async || scoring.work(project).await.1 == 1).await;
        assert_eq!(scoring.scores(project).len(), 0, "the judge was given up");
    };
    scoring.send(project, vec![root(project, "a1", "an answer")]).await;
    // Each span brings the work forward, before the wait is over.
    for (at, step) in ["01", "02", "03"].into_iter().enumerate() {
        put_back().await;
        scoring.send(project, vec![tool("a1", step, at as i64 + 1)]).await;
    }
    for _ in 0..2 {
        put_back().await;
        scoring.make_due(project).await;
    }
    scoring.all_scored(project).await;
    let [root] = &of(&scoring.scores(project), "a1", Some("ff"))[..] else { panic!() };
    assert_eq!(root.reason, "The judge did not answer after 3 attempts: provider_http_504.");
}

#[tokio::test]
async fn a_project_without_credits_is_told_once_and_scored_when_it_has_some() {
    let scoring = scoring().await;
    let project = scoring.project(0.0, &[HELPFUL]).await;
    let before = scoring.keep_score(project, "a1", 0.4).await;
    let spans = ["a1", "b1"].map(|trace| root(project, trace, "an answer"));
    scoring.send(project, spans.to_vec()).await;
    for _ in 0..2 {
        scoring.until("both were put back", async || scoring.work(project).await.1 == 2).await;
        let scores = scoring.scores(project);
        // The trace that has a score keeps it.
        assert_eq!(of(&scores, "a1", None), [before.clone()]);
        let [told] = &of(&scores, "b1", None)[..] else { panic!("{scores:?}") };
        assert_eq!((told.score, told.reason.as_str()), (None, "The project has no credits."));
        assert_eq!(scores.len(), 2);
        scoring.make_due(project).await;
    }
    assert_eq!(scoring.judge.asked_about(&project.to_string()).len(), 0);

    scoring.add_credit(project, 1.0).await;
    tokio::time::sleep(PROJECT_TTL).await;
    scoring.make_due(project).await;
    scoring.all_scored(project).await;
    let scores = scoring.scores(project);
    for trace in ["a1", "b1"] {
        let last = of(&scores, trace, None).pop().unwrap();
        assert_eq!((last.score, last.reason.as_str()), (Some(1.0), ""), "{trace}");
    }
}

#[tokio::test]
async fn a_trace_with_much_text_is_scored_whole() {
    let scoring = scoring().await;
    // Two projects can have a trace with the same ID.
    let small = scoring.project(5.0, &[HELPFUL]).await;
    let large = scoring.project(5.0, &[HELPFUL]).await;
    let words = "words ".repeat(100_000);
    let long = span(["a1", "02", "ff"], 2, &[("overmind.input", &words)]);
    let spans = |project| vec![root(project, "a1", "an answer"), tool("a1", "01", 1)];
    tokio::join!(
        scoring.send(small, spans(small)),
        scoring.send(large, spans(large).into_iter().chain([long]).collect()),
    );
    for (project, spans) in [(small, 2), (large, 3)] {
        scoring.all_scored(project).await;
        let [whole] = &of(&scoring.scores(project), "a1", None)[..] else { panic!() };
        assert_eq!((whole.score, whole.span_count), (Some(1.0), Some(spans)));
    }
}

#[tokio::test]
async fn work_on_what_was_deleted_ends() {
    let scoring = scoring().await;
    let project = scoring.project(5.0, &[]).await;
    let queue = WorkQueue::new(scoring.pg.pool().clone(), WorkKind::Score);
    let (no_trace, no_project) = ((project, "a1".to_string()), (Uuid::new_v4(), "a1".to_string()));
    queue.note(&[no_trace, no_project.clone()], Duration::ZERO, Duration::ZERO).await.unwrap();
    scoring.all_scored(project).await;
    scoring.all_scored(no_project.0).await;
}
