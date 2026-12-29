//! The telemetry store against a real Postgres, given by `DATABASE_URL`.

mod common;

use common::{lake, load, open, open_together, open_with_memory, span};
use otel::{Batch, Changed, ConnectorGroup, FILES_TOGETHER, Lake};
use serde_json::{Value, json};
use trace_types::{ScoreRecord, SpanRecord, semconv::normalize_attributes};
use uuid::Uuid;

fn spans(project: Uuid, spans: impl IntoIterator<Item = SpanRecord>) -> Batch {
    Batch { spans: spans.into_iter().map(|span| (project, span)).collect(), ..Batch::default() }
}

/// The capabilities, the number of spans and the tokens of each trace, by trace ID.
fn traces(lake: &Lake, project: Uuid) -> Vec<(String, String, i64, Option<i64>)> {
    let conn = lake.reader().unwrap();
    let mut stmt = conn
        .prepare(
            "SELECT trace_id, trim(replace(capabilities, chr(10), ','), ','), spans, total_tokens
             FROM traces WHERE project = ? ORDER BY trace_id",
        )
        .unwrap();
    let rows = stmt.query_map([project], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)));
    rows.unwrap().map(Result::unwrap).collect()
}

#[test]
fn a_trace_is_made_from_all_its_spans_and_a_repeated_one_counts_once() {
    let lake = lake();
    let project = Uuid::new_v4();
    let child = span("t1", "s2", Some("s1"), 2_000, json!({ "gen_ai.usage.total_tokens": 5 }));
    assert_eq!(load(lake, &spans(project, [child.clone()])).traces.len(), 1);

    let root = span("t1", "s1", None, 1_000, json!({}));
    let batch = Batch { spans: vec![(project, root), (project, child)], ..Batch::default() };
    load(lake, &batch);
    let conn = lake.reader().unwrap();
    let row: (String, i64, i64, i64, i64) = conn
        .query_row(
            "SELECT span_id, spans, total_tokens, first_ns, last_ns FROM traces WHERE project = ?",
            [project],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?)),
        )
        .unwrap();
    assert_eq!(row, ("s1".into(), 2, 5, 1_000, 2_000));
}

/// The conversation, traces, spans, tokens, start, end and capability of each session.
type SessionRow = (String, i64, i64, Option<i64>, i64, i64, Option<String>);

fn sessions(lake: &Lake, project: Uuid) -> Vec<SessionRow> {
    let conn = lake.reader().unwrap();
    let mut stmt = conn
        .prepare(
            "SELECT conversation, traces, spans, total_tokens, first_ns, ended_ns, capability_id
             FROM sessions WHERE project = ? ORDER BY conversation",
        )
        .unwrap();
    let rows = stmt.query_map([project], |r| {
        Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?, r.get(5)?, r.get(6)?))
    });
    rows.unwrap().map(Result::unwrap).collect()
}

#[test]
fn the_row_of_a_session_is_always_made_from_all_its_traces() {
    let lake = lake();
    let (project, elsewhere) = (Uuid::new_v4(), Uuid::new_v4());
    let step = |trace: &str, id: &str, at: i64, session: &str, capability: &str| {
        span(trace, id, None, at, json!({
            "gen_ai.conversation.id": session, "overmind.capability.id": capability,
            "gen_ai.usage.total_tokens": 2,
        }))
    };
    let row = |session: &str, counts: (i64, i64), time: (i64, i64), capability: &str| -> SessionRow {
        let (traces, spans) = counts;
        let capability = Some(capability.into());
        (session.into(), traces, spans, Some(2 * spans), time.0, time.1 + 1_000, capability)
    };
    let first = [step("t1", "s1", 5_000, "c1", "late"), step("t2", "s2", 3_000, "c1", "early")];
    load(lake, &spans(elsewhere, first.clone()));
    load(lake, &spans(project, first.into_iter().chain([span("t3", "s3", None, 1, json!({}))])));
    assert_eq!(sessions(lake, project), [row("c1", (2, 2), (3_000, 5_000), "early")]);

    load(lake, &spans(project, [step("t1", "s4", 9_000, "c1", "late")]));
    assert_eq!(sessions(lake, project), [row("c1", (2, 3), (3_000, 9_000), "early")]);

    // The earliest trace moves to another session.
    load(lake, &spans(project, [step("t2", "s2", 3_000, "c2", "early")]));
    assert_eq!(sessions(lake, project), [
        row("c1", (1, 2), (5_000, 9_000), "late"),
        row("c2", (1, 1), (3_000, 3_000), "early"),
    ]);
    assert_eq!(sessions(lake, elsewhere), [row("c1", (2, 2), (3_000, 5_000), "early")]);

    // Its score is the mean of the latest ones of its traces: each its own, or that of its root.
    let score = |trace: &str, span: Option<&str>, score: f64, at_ms: i64| ScoreRecord {
        trace_id: trace.into(),
        span_id: span.map(Into::into),
        is_root: span.is_some(),
        start_ns: 3_000,
        score: Some(score),
        metrics: json!({}),
        created_at_ms: at_ms,
        ..ScoreRecord::default()
    };
    let scored = |scores: &[ScoreRecord]| -> Option<f64> {
        let scores = scores.iter().map(|score| (elsewhere, score.clone())).collect();
        load(lake, &Batch { scores, ..Batch::default() });
        let of_session = "SELECT score FROM sessions WHERE project = ?";
        lake.reader().unwrap().query_row(of_session, [elsewhere], |row| row.get(0)).unwrap()
    };
    assert_eq!(scored(&[score("t1", None, 1.0, 1), score("t2", Some("s2"), 0.5, 1)]), Some(0.75));
    assert_eq!(scored(&[score("t2", None, 0.0, 2), score("t1", Some("s1"), 0.0, 2)]), Some(0.5));
    load(lake, &spans(elsewhere, [step("t1", "s4", 9_000, "c1", "late")]));
    assert_eq!(scored(&[score("unknown", None, 0.0, 3)]), Some(0.5));
}

#[test]
fn a_whole_span_comes_back_as_it_was_sent() {
    let lake = lake();
    let project = Uuid::new_v4();
    let mut sent = span("t1", "s1", None, 1_000, json!({
        "gen_ai.conversation.id": "c1\0", "gen_ai.usage.total_tokens": 7,
        "z": [1, { "b": null }], "a": 1.5
    }));
    // Senders write what they want, a NUL character too.
    sent.name = "step\0".into();
    sent.status_message = "é".repeat(3_000);
    sent.resource_attrs = json!({ "service.name": "agent" });
    sent.events = json!([{ "name": "exception", "attributes": { "exception.type": "E" } }]);
    let mut other = sent.clone();
    (other.trace_id, other.span_id) = ("t2".into(), "s2".into());
    load(lake, &spans(project, [sent.clone(), other]));
    assert_eq!(lake.trace_spans(project, "t1", 10).unwrap(), [sent]);
    assert!(lake.trace_spans(Uuid::new_v4(), "t1", 10).unwrap().is_empty());
}

#[test]
fn an_import_replaces_a_span_only_when_it_says_more() {
    let lake = lake();
    let project = Uuid::new_v4();
    let import = |output: &str, version: Value, incomplete: bool| {
        let mut span = span("t1", "s1", None, 1_000, json!({
            "overmind.output": output, "connector.version": version,
            "connector.incomplete_ancestry": incomplete,
        }));
        span.resource_attrs = json!({ "connector.credential_id": "cred" });
        span
    };
    let stored = || {
        lake.trace_spans(project, "t1", 10).unwrap()[0].attributes["overmind.output"].clone()
    };
    for (sent, changes) in [
        (import("first", json!("3"), true), true),
        (import("same version", json!(3), true), false),
        (import("older", json!(2), true), false),
        (import("repaired", json!(3), false), true),
        (import("broken again", json!(3), true), false),
        (import("newer", json!("4"), false), true),
    ] {
        let expected = if changes { sent.attributes["overmind.output"].clone() } else { stored() };
        let changed = load(lake, &spans(project, [sent]));
        assert_eq!(changed == Changed::default(), !changes);
        assert_eq!(stored(), expected);
    }
    // One that no connector imported always takes the place of its earlier copy.
    load(lake, &spans(project, [span("t1", "s1", None, 9, json!({ "overmind.output": "x" }))]));
    assert_eq!(stored(), "x");
    assert_eq!(traces(lake, project).len(), 1);
}

#[test]
fn an_absurd_token_count_does_not_stop_the_next_spans_of_its_trace() {
    let lake = lake();
    let project = Uuid::new_v4();
    let step = |id: &str, tokens: Value| {
        let raw = json!({ "gen_ai.usage.total_tokens": tokens });
        let attributes = normalize_attributes(raw.as_object().unwrap());
        span("t1", id, None, 1_000, Value::Object(attributes))
    };
    // -1 as an unsigned number.
    load(lake, &spans(project, [step("s1", json!(u64::MAX))]));
    load(lake, &spans(project, [step("s2", json!(5))]));
    assert_eq!(traces(lake, project), [("t1".into(), String::new(), 2, Some(5))]);
}

#[test]
fn an_imported_span_is_stored_once_also_when_its_trace_changes() {
    let (lake, _) = &open("telemetry_moved_spans");
    let (project, elsewhere) = (Uuid::new_v4(), Uuid::new_v4());
    let import = |trace: &str, id: &str, version: i64| {
        let mut span = span(trace, id, None, 1_000, json!({
            "gen_ai.usage.total_tokens": 5, "connector.version": version,
        }));
        span.resource_attrs = json!({ "connector.credential_id": "cred" });
        span
    };
    let own = span("t1", "s3", None, 1_000, json!({}));
    let stored = |project| -> Vec<(String, i64)> {
        traces(lake, project).into_iter().map(|(id, _, spans, _)| (id, spans)).collect()
    };
    let first = [import("t1", "s1", 1), import("t1", "s2", 1)];
    load(lake, &spans(project, first.clone()));
    load(lake, &spans(elsewhere, first.into_iter().chain([own])));
    let score = ScoreRecord { trace_id: "t1".into(), start_ns: 1_000, ..ScoreRecord::default() };
    let scores = vec![(project, score.clone()), (elsewhere, score)];
    load(lake, &Batch { scores, ..Batch::default() });

    assert_eq!(load(lake, &spans(project, [import("t2", "s1", 1)])), Changed::default());
    load(lake, &spans(project, [import("t2", "s1", 2), import("t2", "s2", 2)]));
    assert_eq!(stored(project), [("t2".into(), 2)]);
    // Of two copies in one load the later one counts, but only when it says more.
    load(lake, &spans(project, [import("t3", "s1", 3), import("t4", "s1", 4), import("t5", "s1", 4)]));
    assert_eq!(stored(project), [("t2".into(), 1), ("t4".into(), 1)]);
    // A span of the project itself is another one, whatever its ID.
    load(lake, &spans(elsewhere, [import("t9", "s3", 9), import("t9", "s1", 9)]));
    assert_eq!(stored(elsewhere), [("t1".into(), 2), ("t9".into(), 2)]);

    let scored = "SELECT project FROM scores";
    let left: Uuid = lake.reader().unwrap().query_row(scored, [], |row| row.get(0)).unwrap();
    assert_eq!(left, elsewhere);
}

#[test]
fn a_connector_can_name_capabilities_again_and_forget_its_spans() {
    let (lake, _) = &open("telemetry_connector");
    let (project, elsewhere) = (Uuid::new_v4(), Uuid::new_v4());
    let import = |trace: &str, id: &str, agent: &str| {
        let mut span = span(trace, id, None, 1_000, json!({
            "connector.agent_key": agent, "overmind.capability.id": "old", "note": "kept",
            "gen_ai.conversation.id": "chat",
        }));
        span.resource_attrs = json!({ "connector.credential_id": "cred" });
        span
    };
    let own = span("mine", "s9", None, 1_000, json!({ "overmind.capability.id": "old" }));
    let imported = [import("t1", "s1", "a"), import("t2", "s2", "b")];
    load(lake, &spans(project, imported.iter().cloned().chain([own])));
    load(lake, &spans(elsewhere, imported.clone()));
    let score = ScoreRecord {
        trace_id: "t1".into(),
        span_id: Some("s1".into()),
        start_ns: 1_000,
        capability_id: Some("old".into()),
        metrics: json!({ "valid": { "score": 1.0 }, "unsure": { "score": null } }),
        ..ScoreRecord::default()
    };
    load(lake, &Batch { scores: vec![(project, score)], ..Batch::default() });

    let group = |agent: &str, capability: &str| ConnectorGroup {
        agent_key: agent.into(),
        span_name: "step".into(),
        capability_id: capability.into(),
    };
    // Of two groups for the same spans the later one counts.
    let groups = [group("a", "other"), group("a", "new"), group("b", "")];
    let (mut at, _) = lake.position().unwrap();
    let (changed, relabelled) = lake.relabel_connector(&mut at, project, "cred", &groups).unwrap();
    assert_eq!((changed.traces.len(), relabelled), (2, 2));
    let again = lake.relabel_connector(&mut at, project, "cred", &groups).unwrap();
    assert_eq!(again, (Changed::default(), 0));
    let row = |trace: &str, capability: &str| (trace.into(), capability.into(), 1, None);
    assert_eq!(traces(lake, project), [row("mine", "old"), row("t1", "new"), row("t2", "")]);
    assert_eq!(traces(lake, elsewhere), [row("t1", "old"), row("t2", "old")]);
    let session = |capability: &str| -> SessionRow {
        ("chat".into(), 2, 2, None, 1_000, 2_000, Some(capability.into()))
    };
    assert_eq!(sessions(lake, project), [session("new")]);
    let relabeled = &lake.trace_spans(project, "t1", 10).unwrap()[0].attributes;
    assert_eq!(relabeled["overmind.capability.id"], "new");
    assert_eq!(relabeled["note"], "kept");
    let bare = &lake.trace_spans(project, "t2", 10).unwrap()[0].attributes;
    assert!(bare.get("overmind.capability.id").is_none());
    let scored: (String, i64) = lake
        .reader()
        .unwrap()
        .query_row("SELECT capability_id, len(checks) FROM scores WHERE project = ?", [project], |r| {
            Ok((r.get(0)?, r.get(1)?))
        })
        .unwrap();
    assert_eq!(scored, ("new".into(), 1));

    assert_eq!(lake.forget_connector(&mut at, project, "cred", 9).unwrap(), 2);
    assert_eq!(lake.position().unwrap().1, [9]);
    assert_eq!(traces(lake, project), [row("mine", "old")]);
    assert_eq!(sessions(lake, project), []);
    assert_eq!(sessions(lake, elsewhere), [session("old")]);
    let left = |table: &str| -> i64 {
        let sql = format!("SELECT count(*) FROM {table} WHERE project = ?");
        lake.reader().unwrap().query_row(&sql, [project], |r| r.get(0)).unwrap()
    };
    assert_eq!((left("bodies"), left("scores")), (1, 0));
}

#[test]
fn stores_that_open_together_on_a_new_database_share_its_tables() {
    let project = Uuid::new_v4();
    let stores = open_together("telemetry_together", 4);
    for (number, lake) in stores.iter().enumerate() {
        let id = number.to_string();
        load(lake, &spans(project, [span(&id, &id, None, 1, json!({}))]));
    }
    assert!(stores.iter().all(|lake| traces(lake, project).len() == 4));
}

#[test]
fn of_two_writers_the_second_one_fails_and_leaves_nothing() {
    let (ours, theirs) = open("telemetry_two_writers");
    let project = Uuid::new_v4();
    let step = |id: i64| spans(project, [span("t1", &format!("s{id}"), None, 1_000, json!({}))]);

    // One that slept through the other's commit does not write what it read before.
    let ((mut awake, _), (mut asleep, _)) = (ours.position().unwrap(), theirs.position().unwrap());
    ours.load(&mut awake, &step(0), &[1, 2]).unwrap();
    assert!(theirs.load(&mut asleep, &step(1), &[2]).is_err());
    assert_eq!(theirs.position().unwrap().1, [1, 2]);

    std::thread::scope(|threads| {
        for (lake, first) in [(&ours, 1), (&theirs, 100)] {
            threads.spawn(move || {
                for id in first..first + 20 {
                    let mut stored = false;
                    while !stored {
                        let (mut at, _) = lake.position().unwrap();
                        stored = lake.load(&mut at, &step(id), &[id]).is_ok();
                    }
                }
            });
        }
    });
    let conn = ours.reader().unwrap();
    let (rows, ids): (i64, i64) = conn
        .query_row("SELECT count(*), count(DISTINCT span_id) FROM spans", [], |r| {
            Ok((r.get(0)?, r.get(1)?))
        })
        .unwrap();
    assert_eq!((rows, ids), (41, 41));
    assert_eq!(traces(&ours, project), [("t1".into(), String::new(), 41, None)]);
}

#[test]
fn small_files_are_put_together_while_a_trace_grows() {
    let (lake, _) = open("telemetry_small_files");
    let project = Uuid::new_v4();
    let files = |table: &str| -> i64 {
        let count = "SELECT file_count FROM ducklake_table_info('lake') WHERE table_name = ?";
        lake.reader().unwrap().query_row(count, [table], |row| row.get(0)).unwrap()
    };
    for id in 0..FILES_TOGETHER as i64 {
        let tokens = json!({ "gen_ai.usage.total_tokens": 1 });
        // Each load also deletes the row that the trace had, and replaces its first span.
        let steps = [0, id].map(|id| span("t1", &format!("s{id}"), None, id, tokens.clone()));
        let other = span(&format!("other-{id}"), "s", None, id, json!({}));
        load(&lake, &spans(project, [&steps[..], &[other]].concat()));
        lake.merge_small_files().unwrap();
    }
    assert_eq!(["spans", "bodies", "traces"].map(files), [1, 1, 1]);
    let (all, mut stored) = (FILES_TOGETHER as i64, traces(&lake, project));
    assert_eq!(stored.len(), 1 + FILES_TOGETHER);
    assert_eq!(stored.pop(), Some(("t1".into(), String::new(), all, Some(all))));
    assert_eq!(lake.trace_spans(project, "t1", 100).unwrap().len(), FILES_TOGETHER);
    for upkeep in [Lake::drop_deleted_rows, Lake::clean_up, Lake::tidy] {
        upkeep(&lake).unwrap();
    }
    assert_eq!(traces(&lake, project).len(), 1 + FILES_TOGETHER);
}

#[test]
fn huge_spans_are_stored_and_read_within_a_small_memory_limit() {
    const SPANS: usize = 60;
    let lake = open_with_memory("telemetry_huge_spans", 256 << 20);
    let project = Uuid::new_v4();
    // Distinct text, so that compression does not hide its size.
    let text = |id: usize| -> String {
        let mut seed = id as u64 + 1;
        let mut words = String::with_capacity(1 << 20);
        while words.len() < 1 << 20 {
            seed = seed.wrapping_mul(6_364_136_223_846_793_005).wrapping_add(1);
            words.push_str(&format!("{seed:x} "));
        }
        words
    };
    let step = |trace: &str, id: usize, input: String| {
        span(trace, &id.to_string(), None, id as i64, json!({ "overmind.input": input }))
    };
    for batch in (0..SPANS).collect::<Vec<_>>().chunks(10) {
        load(&lake, &spans(project, batch.iter().map(|id| step("many", *id, text(*id)))));
        lake.merge_small_files().unwrap();
    }
    let largest = text(0).repeat(12);
    load(&lake, &spans(project, [step("one", 0, largest.clone())]));
    for upkeep in [Lake::drop_deleted_rows, Lake::clean_up, Lake::tidy] {
        upkeep(&lake).unwrap();
    }

    let one = lake.trace_spans(project, "one", 10).unwrap();
    assert_eq!(one[0].attributes["overmind.input"], largest);
    let many = lake.trace_spans(project, "many", SPANS).unwrap();
    assert_eq!(many.len(), SPANS);
    for (id, found) in many.iter().enumerate() {
        assert_eq!(found.attributes["overmind.input"], text(id), "span {id}");
    }
}
