//! From the inbox to the store, whatever happens to the collector that does it. These tests take
//! turns: a database has one inbox, and a loader takes everything in it.

mod common;

use std::time::Duration;

use axum::http::HeaderMap;
use common::{export, export_of, loader, open_lake, open_lake_in, pg, text, waiting};
use controlplane::{Kind, PgControlPlaneStore, WorkKind, WorkQueue};
use opentelemetry_proto::tonic::collector::{
    logs::v1::ExportLogsServiceRequest, trace::v1::ExportTraceServiceRequest,
};
use otel::{Batch, Lake, otlp};
use prost::Message;
use serde_json::json;
use server::ingest::Intake;
use tokio::sync::{Mutex, watch};
use uuid::Uuid;

static ONE_AT_A_TIME: Mutex<()> = Mutex::const_new(());

fn count(lake: &Lake, table: &str, project: Uuid) -> i64 {
    let sql = format!("SELECT count(*) FROM {table} WHERE project = ?");
    lake.reader().unwrap().query_row(&sql, [project], |row| row.get(0)).unwrap()
}

async fn until_empty(pg: &PgControlPlaneStore, project: Uuid) {
    for _ in 0..600 {
        if waiting(pg, project).await == 0 {
            return;
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    panic!("{} exports still wait", waiting(pg, project).await);
}

async fn send(intake: &Intake, project: Uuid, id: &str) {
    let mut headers = HeaderMap::new();
    headers.insert("content-type", "application/json".parse().unwrap());
    let body = export(id, "agent", "ok", false).to_string();
    let answer = intake.traces(project, headers, body.into()).await;
    assert!(answer.status().is_success());
}

fn log(project: Uuid) -> Vec<u8> {
    let line = json!({ "timeUnixNano": "5", "body": { "stringValue": project.to_string() } });
    let export = json!({ "resourceLogs": [{ "scopeLogs": [{ "logRecords": [line] }] }] });
    serde_json::from_value::<ExportLogsServiceRequest>(export).unwrap().encode_to_vec()
}

#[tokio::test(flavor = "multi_thread")]
async fn what_a_dead_collector_had_stored_is_not_stored_twice() {
    let _turn = ONE_AT_A_TIME.lock().await;
    let (pg, project) = (pg().await, Uuid::new_v4());
    let lake = tokio::task::spawn_blocking(open_lake).await.unwrap();
    let next = loader(&lake, &pg).await;
    let intake = next.intake.clone();

    // The commit of a collector that stopped before it could remove the rows.
    let spans: ExportTraceServiceRequest =
        serde_json::from_value(export("a1", "agent", "ok", false)).unwrap();
    let (traces, logs) = (spans.encode_to_vec(), log(project));
    let held = [
        intake.put(project, Kind::Traces, traces).await.unwrap(),
        intake.put(project, Kind::Logs, logs.clone()).await.unwrap(),
    ];
    let logs = otlp::log_records(ExportLogsServiceRequest::decode(&*logs).unwrap(), 1);
    let batch = Batch {
        spans: otlp::span_records(spans, 1).into_iter().map(|span| (project, span)).collect(),
        logs: logs.into_iter().map(|log| (project, log)).collect(),
        ..Batch::default()
    };
    let (mut at, _) = lake.position().unwrap();
    lake.load(&mut at, &batch, &held).unwrap();
    send(&intake, project, "a2").await;

    let (stop, stopped) = watch::channel(false);
    let running = tokio::spawn(next.run(stopped));
    until_empty(&pg, project).await;
    stop.send(true).unwrap();
    running.await.unwrap();
    assert_eq!((count(&lake, "traces", project), count(&lake, "logs", project)), (2, 1));
    // The trace of the dead collector is still scored.
    let scores = WorkQueue::new(pg.pool().clone(), WorkKind::Score);
    let traces = ["a1", "a2"].map(|id| format!("{id:0<32}"));
    let mut waits = scores.waiting(project, &traces).await.unwrap();
    waits.sort_unstable();
    assert_eq!(waits, traces);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_row_that_never_loads_is_set_aside_and_the_others_load() {
    let _turn = ONE_AT_A_TIME.lock().await;
    let (pg, project) = (pg().await, Uuid::new_v4());
    let lake = tokio::task::spawn_blocking(open_lake).await.unwrap();
    let loader = loader(&lake, &pg).await;
    let intake = loader.intake.clone();
    let broken = intake.put(project, Kind::Scores, b"no scores".to_vec()).await.unwrap();
    send(&intake, project, "b1").await;
    let (stop, stopped) = watch::channel(false);
    let running = tokio::spawn(loader.run(stopped));
    let kept = "SELECT error <> '' FROM overbae_telemetryinbox WHERE id = $1";
    while !sqlx::query_scalar::<_, bool>(kept).bind(broken).fetch_one(pg.pool()).await.unwrap() {
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    send(&intake, project, "b2").await;
    while waiting(&pg, project).await > 1 {
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    stop.send(true).unwrap();
    running.await.unwrap();
    assert_eq!(count(&lake, "traces", project), 2);
    intake.inbox.remove(&[broken]).await.unwrap();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_store_that_takes_nothing_for_a_while_loses_no_export() {
    let _turn = ONE_AT_A_TIME.lock().await;
    let (pg, project) = (pg().await, Uuid::new_v4());
    let (lake, location) = tokio::task::spawn_blocking(|| open_lake_in(1 << 30)).await.unwrap();
    let loader = loader(&lake, &pg).await;
    let intake = loader.intake.clone();
    // The folder is away, as with a disk that is full or not mounted.
    let away = location.with_extension("away");
    let _ = std::fs::rename(&location, &away);
    std::fs::write(&location, "no folder").unwrap();
    send(&intake, project, "d1").await;
    let (stop, stopped) = watch::channel(false);
    let running = tokio::spawn(loader.run(stopped));
    // More rounds than it takes to set an export aside.
    tokio::time::sleep(Duration::from_secs(12)).await;
    let kept = "SELECT error = '' AND attempts <= 1 FROM overbae_telemetryinbox WHERE project_id = $1";
    let waits: bool = sqlx::query_scalar(kept).bind(project).fetch_one(pg.pool()).await.unwrap();
    assert!(waits, "the export was blamed for the disk");
    std::fs::remove_file(&location).unwrap();
    let _ = std::fs::rename(&away, &location);
    until_empty(&pg, project).await;
    stop.send(true).unwrap();
    running.await.unwrap();
    assert_eq!(count(&lake, "traces", project), 1);
}

#[tokio::test(flavor = "multi_thread")]
async fn an_export_that_ends_the_collector_each_time_is_set_aside() {
    let _turn = ONE_AT_A_TIME.lock().await;
    let (pg, project) = (pg().await, Uuid::new_v4());
    let lake = tokio::task::spawn_blocking(open_lake).await.unwrap();
    let loader = loader(&lake, &pg).await;
    let intake = loader.intake.clone();
    send(&intake, project, "f1").await;
    // Five collectors took it, and none lived to say what happened.
    let taken = "UPDATE overbae_telemetryinbox SET attempts = 5 WHERE project_id = $1 RETURNING id";
    let deadly: i64 = sqlx::query_scalar(taken).bind(project).fetch_one(pg.pool()).await.unwrap();
    send(&intake, project, "f2").await;
    let (stop, stopped) = watch::channel(false);
    let running = tokio::spawn(loader.run(stopped));
    for _ in 0..600 {
        if waiting(&pg, project).await == 1 {
            break;
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    stop.send(true).unwrap();
    running.await.unwrap();
    let aside = "SELECT id FROM overbae_telemetryinbox WHERE project_id = $1 AND error <> ''";
    let aside: i64 = sqlx::query_scalar(aside).bind(project).fetch_one(pg.pool()).await.unwrap();
    assert_eq!((aside, count(&lake, "traces", project)), (deadly, 1));
    intake.inbox.remove(&[deadly]).await.unwrap();
}

#[tokio::test(flavor = "multi_thread")]
async fn an_export_counts_with_the_attributes_that_its_items_share() {
    let _turn = ONE_AT_A_TIME.lock().await;
    let (pg, project) = (pg().await, Uuid::new_v4());
    let lake = tokio::task::spawn_blocking(open_lake).await.unwrap();
    let intake = loader(&lake, &pg).await.intake;
    let spans = |count: usize| {
        let one = export("9", "agent", "ok", false)["resourceSpans"][0]["scopeSpans"][0]["spans"][0].clone();
        let mut export = export_of("agent", vec![one; count]);
        let long = text("process.command_line", &"x".repeat(100_000));
        export["resourceSpans"][0]["resource"]["attributes"].as_array_mut().unwrap().push(long);
        export.to_string()
    };
    let mut headers = HeaderMap::new();
    headers.insert("content-type", "application/json".parse().unwrap());
    let sent = intake.traces(project, headers.clone(), spans(20).into()).await;
    assert!(sent.status().is_success());
    let bytes = "DELETE FROM overbae_telemetryinbox WHERE project_id = $1 RETURNING bytes";
    let bytes: i32 = sqlx::query_scalar(bytes).bind(project).fetch_one(pg.pool()).await.unwrap();
    assert!((2_000_000..2_300_000).contains(&bytes), "{bytes}");
    let refused = intake.traces(project, headers, spans(3_000).into()).await;
    assert_eq!(refused.status().as_u16(), 413);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_large_relabel_goes_in_parts_and_every_trace_of_it_is_judged_again() {
    let _turn = ONE_AT_A_TIME.lock().await;
    let (pg, project) = (pg().await, Uuid::new_v4());
    // One part takes 8 MB of text.
    let (lake, _) = tokio::task::spawn_blocking(|| open_lake_in(256 << 20)).await.unwrap();
    let loader = loader(&lake, &pg).await;
    let intake = loader.intake.clone();
    let traces: Vec<String> = (0..7).map(|n| format!("{:0<32}", format!("a{n}"))).collect();
    for n in 0..7 {
        let mut body = export(&format!("a{n}"), "agent", &"word ".repeat(600_000), false);
        let resource = &mut body["resourceSpans"][0]["resource"]["attributes"];
        resource.as_array_mut().unwrap().push(text("connector.credential_id", "cred"));
        let export: ExportTraceServiceRequest = serde_json::from_value(body).unwrap();
        intake.put(project, Kind::Traces, export.encode_to_vec()).await.unwrap();
    }
    let (stop, stopped) = watch::channel(false);
    let running = tokio::spawn(loader.run(stopped));
    until_empty(&pg, project).await;
    let forget = "DELETE FROM overbae_tracework WHERE project_id = $1";
    sqlx::query(forget).bind(project).execute(pg.pool()).await.unwrap();

    let group = json!({ "agent_key": "", "span_name": "llm.chat", "capability_id": "new" });
    let request = json!({ "credential": "cred", "groups": [group] }).to_string();
    let asked = intake.put(project, Kind::Relabel, request.into_bytes()).await.unwrap();
    let mut answer = None;
    for _ in 0..600 {
        answer = intake.inbox.answer(asked).await.unwrap();
        if answer.is_some() {
            break;
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    stop.send(true).unwrap();
    running.await.unwrap();
    assert_eq!(answer, Some(7));
    let scores = WorkQueue::new(pg.pool().clone(), WorkKind::Score);
    let mut waits = scores.waiting(project, &traces).await.unwrap();
    waits.sort_unstable();
    assert_eq!(waits, traces);
    let labelled = "SELECT count(*) FROM traces WHERE project = ? AND capability_id = 'new'";
    let labelled: i64 =
        lake.reader().unwrap().query_row(labelled, [project], |row| row.get(0)).unwrap();
    assert_eq!((labelled, count(&lake, "spans", project)), (7, 7));
}

#[tokio::test(flavor = "multi_thread")]
async fn no_conversation_id_can_hold_up_the_loader() {
    let _turn = ONE_AT_A_TIME.lock().await;
    let (pg, project) = (pg().await, Uuid::new_v4());
    let lake = tokio::task::spawn_blocking(open_lake).await.unwrap();
    let loader = loader(&lake, &pg).await;
    let intake = loader.intake.clone();
    for (trace, conversation) in [("e1", "a\0b".to_string()), ("e2", "long ".repeat(10_000))] {
        let mut body = export(trace, "agent", "ok", false);
        let span = &mut body["resourceSpans"][0]["scopeSpans"][0]["spans"][0];
        let id = json!({ "key": "gen_ai.conversation.id", "value": { "stringValue": conversation } });
        span["attributes"].as_array_mut().unwrap().push(id);
        let export: ExportTraceServiceRequest = serde_json::from_value(body).unwrap();
        intake.put(project, Kind::Traces, export.encode_to_vec()).await.unwrap();
    }
    let (stop, stopped) = watch::channel(false);
    let running = tokio::spawn(loader.run(stopped));
    until_empty(&pg, project).await;
    stop.send(true).unwrap();
    running.await.unwrap();
    assert_eq!((count(&lake, "traces", project), count(&lake, "sessions", project)), (2, 2));
}

#[tokio::test(flavor = "multi_thread")]
async fn collectors_that_come_and_go_store_every_export_once() {
    let _turn = ONE_AT_A_TIME.lock().await;
    let (pg, project) = (pg().await, Uuid::new_v4());
    let lake = tokio::task::spawn_blocking(open_lake).await.unwrap();
    let intake = loader(&lake, &pg).await.intake;
    let sender = {
        let intake = intake.clone();
        tokio::spawn(async move {
            for id in 0..60 {
                send(&intake, project, &format!("c{id:03}")).await;
                tokio::time::sleep(Duration::from_millis(20)).await;
            }
        })
    };
    for _ in 0..3 {
        let (stop, stopped) = watch::channel(false);
        let both = [loader(&lake, &pg).await, loader(&lake, &pg).await]
            .map(|loader| tokio::spawn(loader.run(stopped.clone())));
        tokio::time::sleep(Duration::from_millis(500)).await;
        // One dies in the middle of its work and keeps the turn. The other one stops properly.
        both[0].abort();
        stop.send(true).unwrap();
        let [_, stopping] = both;
        stopping.await.unwrap();
        sqlx::query("UPDATE overbae_telemetryturn SET until = now()").execute(pg.pool()).await.unwrap();
    }
    sender.await.unwrap();
    let (stop, stopped) = watch::channel(false);
    let last = tokio::spawn(loader(&lake, &pg).await.run(stopped));
    until_empty(&pg, project).await;
    stop.send(true).unwrap();
    last.await.unwrap();
    assert_eq!((count(&lake, "traces", project), count(&lake, "spans", project)), (60, 60));
}
