//! Moves the traces, scores and signals that the backend once kept in Postgres into each project's
//! own database, while the collector serves. A project gets its receipt only after every span ID
//! and every score in Postgres was read back from its database.

use std::{
    collections::{BTreeMap, HashSet},
    sync::Arc,
    time::{Duration, Instant},
};

use anyhow::{Context, Result, bail};
use controlplane::{PgControlPlaneStore, PgSignalEventRow, PgSpanId, PgSpanRow};
use evals::PastEval;
use otel::{SpanRecord, SpanUsage, semconv};
use serde_json::{Map, Value, json};
use signals::{SignalDetails, SignalEvent, SignalSeverity, SignalSubscription, rules};
use tokio::sync::watch;
use uuid::Uuid;

use crate::{
    project_pool::{ProjectContext, ProjectStorePool},
    trace_days,
};

const ID_PAGE: i64 = 5_000;
const BATCH_SPANS: usize = 500;
/// Compressed JSONB per batch. Spans can carry snapshots of several megabytes.
const BATCH_BYTES: u64 = 1024 * 1024;
const OLD_ROWS_WAIT: Duration = Duration::from_secs(1);
/// Then the other projects get their turn, and this one is tried again later.
const OLD_ROWS_PATIENCE: Duration = Duration::from_secs(60);
const RETRY_AFTER: Duration = Duration::from_secs(5 * 60);

#[derive(Debug, Default, PartialEq, Eq)]
pub struct Moved {
    pub spans: usize,
    pub scores: usize,
    pub signals: usize,
}

pub struct Backfill {
    pub pg: PgControlPlaneStore,
    pub pool: Arc<ProjectStorePool>,
    /// Turns true when the server stops; the work ends at the next batch and goes on at the next
    /// start.
    pub stop: watch::Receiver<bool>,
}

impl Backfill {
    /// Returns once Postgres holds nothing that a project's database lacks.
    pub async fn run(mut self) {
        while !*self.stop.borrow() {
            match self.pass().await {
                Ok(0) => return,
                Ok(failed) => tracing::error!(failed, "trace backfill left projects behind"),
                Err(error) => tracing::error!(?error, "trace backfill could not read postgres"),
            }
            let _ = tokio::time::timeout(RETRY_AFTER, self.stop.changed()).await;
        }
    }

    fn own(&self, mut projects: Vec<Uuid>) -> Vec<Uuid> {
        projects.retain(|project| self.pool.share().owns(*project));
        projects
    }

    /// How many projects could not be moved.
    async fn pass(&self) -> Result<usize> {
        let mut failed = 0;
        for project in self.own(self.pg.projects_to_backfill().await?) {
            match self.project(project).await {
                Ok(moved) => tracing::info!(
                    project_id = %project,
                    spans = moved.spans,
                    scores = moved.scores,
                    signals = moved.signals,
                    "trace backfill finished a project"
                ),
                Err(_) if *self.stop.borrow() => return Ok(0),
                Err(error) => {
                    failed += 1;
                    tracing::error!(
                        project_id = %project, ?error, "trace backfill failed for a project"
                    );
                }
            }
        }
        self.count_quiet_projects().await?;
        Ok(failed)
    }

    /// A project that only ever sent to the collector, and is quiet now, has no counted days:
    /// the days worker sees a project once something opens it.
    async fn count_quiet_projects(&self) -> Result<()> {
        for project in self.own(self.pg.projects_without_trace_days().await?) {
            if *self.stop.borrow() {
                break;
            }
            if !self.pool.has_database(&project.to_string()) {
                continue;
            }
            let counted = match self.open(project).await {
                Ok(ctx) => trace_days::record(&self.pg, &ctx).await,
                Err(error) => Err(error),
            };
            if let Err(error) = counted {
                tracing::error!(project_id = %project, ?error, "counting a quiet project failed");
            }
        }
        Ok(())
    }

    pub async fn project(&self, project: Uuid) -> Result<Moved> {
        let mut moved = Moved::default();
        let stored = Stored::read(&self.open(project).await?).await?;
        let mut after: Option<String> = None;
        loop {
            let page = self
                .pg
                .fetch_span_id_page(project, after.as_deref(), ID_PAGE)
                .await?;
            let Some(last) = page.last() else { break };
            after = Some(last.span_id.clone());
            let unscored: Vec<PgSpanId> = page
                .iter()
                .filter(|id| id.scored && !stored.scores.contains(&id.span_id))
                .cloned()
                .collect();
            let missing: Vec<PgSpanId> = page
                .into_iter()
                .filter(|id| !stored.spans.contains(&id.span_id))
                .collect();
            // Scores land first: the scoring worker never sees one of these spans without its own.
            // A score holds the agent's whole input as its intent, so these batches are as small.
            for batch in batches(unscored) {
                let past: Vec<PastEval> = self
                    .pg
                    .fetch_evaluations(&batch)
                    .await?
                    .into_iter()
                    .map(|row| PastEval {
                        span_id: row.span_id,
                        trace_id: row.trace_id,
                        evaluation: row.eval_attributes,
                        at_ms: row.received_at_ms,
                    })
                    .collect();
                let ctx = self.open(project).await?;
                moved.scores += blocking(move || ctx.eval_store.import_past(&past)).await?;
            }
            for batch in batches(missing) {
                let rows = self.pg.fetch_spans_by_ids(&batch).await?;
                let records: Vec<SpanRecord> = rows.into_iter().map(pg_span_to_record).collect();
                let ctx = self.open(project).await?;
                moved.spans += blocking(move || ctx.trace_store.insert_spans(records)).await?;
            }
        }
        moved.signals = self.move_signals(project).await?;
        let spans = self.verify(project).await?;
        let ctx = self.open(project).await?;
        trace_days::record(&self.pg, &ctx).await?;
        // The graph and signal workers run again over what arrived.
        self.pg.record_backfill(project, spans).await?;
        Ok(moved)
    }

    /// The project's spans in Postgres, once its database is known to hold each of them.
    async fn verify(&self, project: Uuid) -> Result<i64> {
        let ctx = self.open(project).await?;
        let checkpoint = Arc::clone(&ctx);
        blocking(move || checkpoint.trace_store.checkpoint()).await?;
        let stored = Stored::read(&ctx).await?;
        let (mut spans, mut lost_spans, mut lost_scores) = (0, 0, 0);
        let mut after: Option<String> = None;
        loop {
            let page = self
                .pg
                .fetch_span_id_page(project, after.as_deref(), ID_PAGE)
                .await?;
            let Some(last) = page.last() else { break };
            after = Some(last.span_id.clone());
            for id in &page {
                spans += 1;
                lost_spans += i64::from(!stored.spans.contains(&id.span_id));
                lost_scores += i64::from(id.scored && !stored.scores.contains(&id.span_id));
            }
        }
        if lost_spans + lost_scores > 0 {
            bail!("{lost_spans} spans and {lost_scores} scores are missing of {spans} spans");
        }
        Ok(spans)
    }

    async fn move_signals(&self, project: Uuid) -> Result<usize> {
        let subscriptions = self.pg.fetch_project_signal_subscriptions(project).await?;
        let events = self.pg.fetch_signal_events(project).await?;
        let ctx = self.open(project).await?;
        blocking(move || {
            let chosen: HashSet<String> = ctx
                .signal_store
                .list_subscriptions(Some(""))?
                .into_iter()
                .filter(|subscription| subscription.service_name.is_empty())
                .map(|subscription| subscription.signal_type)
                .collect();
            for row in subscriptions {
                if chosen.contains(&row.signal_type) {
                    continue;
                }
                ctx.signal_store.upsert_subscription(&SignalSubscription {
                    service_name: String::new(),
                    signal_type: row.signal_type,
                    enabled: row.enabled,
                    config: if row.config.is_object() {
                        row.config
                    } else {
                        json!({})
                    },
                    updated_at_ms: row.updated_at_ms,
                })?;
            }
            import_signal_events(&ctx, events)
        })
        .await
    }

    /// Called for each batch: the pool may close an idle project between two of them.
    async fn open(&self, project: Uuid) -> Result<Arc<ProjectContext>> {
        let started = Instant::now();
        loop {
            if *self.stop.borrow() {
                bail!("the server is stopping");
            }
            let ctx = self.pool.get_or_open_async(&project.to_string()).await?;
            // Until then its database seems to lack spans that it has.
            if ctx.trace_store.is_complete() {
                return Ok(ctx);
            }
            drop(ctx);
            if started.elapsed() > OLD_ROWS_PATIENCE {
                bail!("its older rows are still being moved");
            }
            tokio::time::sleep(OLD_ROWS_WAIT).await;
        }
    }
}

/// What a project's database holds.
struct Stored {
    spans: HashSet<String>,
    scores: HashSet<String>,
}

impl Stored {
    async fn read(ctx: &Arc<ProjectContext>) -> Result<Self> {
        let ctx = Arc::clone(ctx);
        blocking(move || {
            Ok(Self {
                spans: ctx.trace_store.existing_span_ids()?,
                scores: ctx.eval_store.scored_span_ids()?,
            })
        })
        .await
    }
}

/// Adds the events that the project lacks. Each names the service of its trace.
pub(crate) fn import_signal_events(
    ctx: &ProjectContext,
    events: Vec<PgSignalEventRow>,
) -> Result<usize> {
    if events.is_empty() {
        return Ok(0);
    }
    let services = ctx.trace_store.trace_service_names()?;
    let mut added = 0;
    for row in events {
        let service = services.get(&row.trace_id).cloned().unwrap_or_default();
        let event = pg_signal_event_to_model(row, service);
        added += usize::from(ctx.signal_store.insert_event(&event)?);
    }
    Ok(added)
}

pub(crate) async fn blocking<T: Send + 'static>(
    work: impl FnOnce() -> Result<T> + Send + 'static,
) -> Result<T> {
    tokio::task::spawn_blocking(work)
        .await
        .context("trace backfill task panicked")?
}

pub fn pg_span_to_record(row: PgSpanRow) -> SpanRecord {
    let mut raw_resource = json_object(row.resource_attrs);
    if !row.service_name.trim().is_empty() && !has_present_key(&raw_resource, semconv::SERVICE_NAME)
    {
        raw_resource.insert(
            semconv::SERVICE_NAME.to_string(),
            Value::String(row.service_name.clone()),
        );
    }
    let normalized_resource = semconv::normalize_attributes(&raw_resource);
    let service_name = if !row.service_name.trim().is_empty() {
        row.service_name
    } else {
        normalized_resource
            .get(semconv::SERVICE_NAME)
            .and_then(Value::as_str)
            .unwrap_or_default()
            .to_string()
    };

    let mut raw_attrs = json_object(row.attributes);

    // Seed any stamped usage keys (cost, tokens, model) that only live on `Span.usage`.
    if let Some(Value::Object(usage_map)) = row.usage {
        for (key, value) in usage_map {
            if !has_present_key(&raw_attrs, &key) && !value.is_null() {
                raw_attrs.insert(key, value);
            }
        }
    }

    if let Some(cap_id) = row.capability_id
        && !has_present_key(&raw_attrs, "overmind.capability.id")
    {
        raw_attrs.insert(
            "overmind.capability.id".to_string(),
            Value::String(cap_id.to_string()),
        );
    }

    if let Some(conv_id) = row.conversation_id {
        let has_conv = [
            semconv::GEN_AI_CONVERSATION_ID,
            "conversation.id",
            "session.id",
            "langfuse.session.id",
            "$ai_session_id",
            "traceloop.association.properties.session_id",
            "thread_id",
        ]
        .iter()
        .any(|key| has_present_key(&raw_attrs, key));
        if !has_conv {
            let value = row
                .conversation_external_id
                .as_deref()
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(ToOwned::to_owned)
                .unwrap_or_else(|| conv_id.to_string());
            raw_attrs.insert(
                semconv::GEN_AI_CONVERSATION_ID.to_string(),
                Value::String(value),
            );
        }
    }

    let mut legacy_trace_score: Option<f64> = None;
    if let Some(Value::Object(fb_map)) = &row.feedback_score {
        for (key, value) in fb_map {
            if key == "trace_scoring" {
                legacy_trace_score = value
                    .get("_execution")
                    .and_then(|exec| exec.get("score"))
                    .and_then(Value::as_f64)
                    .filter(|n| n.is_finite());
                continue;
            }
            if matches!(value, Value::Bool(_) | Value::Number(_))
                || matches!(value, Value::String(s) if !s.trim().is_empty())
            {
                let attr_key = if key.starts_with(semconv::OVERMIND_FEEDBACK_PREFIX) {
                    key.clone()
                } else {
                    format!("{}{}", semconv::OVERMIND_FEEDBACK_PREFIX, key)
                };
                if !has_present_key(&raw_attrs, &attr_key) {
                    raw_attrs.insert(attr_key, value.clone());
                }
            }
        }
    }

    let mut normalized_attrs = semconv::normalize_attributes(&raw_attrs);
    if !has_present_key(&normalized_attrs, semconv::OVERMIND_SPAN_TYPE)
        && let Some(mapped) = normalize_pg_span_type(&row.span_type)
    {
        normalized_attrs.insert(
            semconv::OVERMIND_SPAN_TYPE.to_string(),
            Value::String(mapped),
        );
    }

    let usage = SpanUsage::from_normalized(&normalized_attrs);

    let event_time_ns = if row.end_time_ns > 0 {
        row.end_time_ns
    } else {
        row.start_time_ns
    };
    let events = build_events(
        row.events,
        &row.eval_attributes,
        legacy_trace_score,
        event_time_ns,
    );
    let links = match row.links {
        Value::Array(items) => Value::Array(items),
        _ => Value::Array(Vec::new()),
    };

    let parent_span_id = row
        .parent_span_id
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty() && !s.bytes().all(|b| b == b'0'));
    let duration_ns = if row.duration_ns > 0 {
        row.duration_ns
    } else {
        (row.end_time_ns - row.start_time_ns).max(0)
    };

    SpanRecord {
        span_id: row.span_id,
        trace_id: row.trace_id,
        parent_span_id,
        name: row.name,
        kind: row.kind,
        start_time_ns: row.start_time_ns,
        end_time_ns: row.end_time_ns,
        duration_ns,
        status_code: row.status_code,
        status_message: row.status_message,
        service_name,
        resource_attrs: Value::Object(normalized_resource),
        scope_name: row.scope_name,
        scope_version: row.scope_version,
        attributes: Value::Object(normalized_attrs),
        events: Value::Array(events),
        links,
        usage,
        received_at_ms: row.received_at_ms,
    }
}

pub fn pg_signal_event_to_model(row: PgSignalEventRow, service_name: String) -> SignalEvent {
    let severity = rules::catalog_item(&row.signal_type)
        .map(|item| item.severity)
        .unwrap_or(SignalSeverity::Medium);

    let details_obj = json_object(row.details);
    let spans = details_obj
        .get("spans")
        .and_then(Value::as_u64)
        .unwrap_or(0) as usize;
    let group = details_obj
        .get("group")
        .and_then(Value::as_str)
        .map(ToOwned::to_owned)
        .unwrap_or_else(|| {
            if !row.trace_id.is_empty() {
                format!("trace:{}", row.trace_id)
            } else {
                String::new()
            }
        });
    let trace_ids = string_array(&details_obj, "trace_ids").unwrap_or_else(|| {
        if row.trace_id.is_empty() {
            Vec::new()
        } else {
            vec![row.trace_id.clone()]
        }
    });
    let group_trace_ids =
        string_array(&details_obj, "group_trace_ids").unwrap_or_else(|| trace_ids.clone());
    let span_ids = string_array(&details_obj, "span_ids").unwrap_or_default();
    let why = details_obj
        .get("why")
        .and_then(Value::as_str)
        .map(ToOwned::to_owned)
        .unwrap_or_else(|| row.message.clone());
    let parameters = details_obj
        .get("parameters")
        .cloned()
        .unwrap_or_else(|| json!({}));

    let mut extra_measurements = Map::new();
    if let Some(Value::Object(existing)) = details_obj.get("measurements") {
        extra_measurements.extend(existing.clone());
    }
    for (k, v) in &details_obj {
        if !matches!(
            k.as_str(),
            "spans"
                | "group"
                | "trace_ids"
                | "group_trace_ids"
                | "span_ids"
                | "why"
                | "parameters"
                | "measurements"
                | "evidence"
                | "evidence_truncated"
                | "recommended_actions"
        ) {
            extra_measurements.insert(k.clone(), v.clone());
        }
    }

    SignalEvent {
        id: row.id.to_string(),
        signal_type: row.signal_type,
        severity,
        service_name,
        message: row.message,
        details: SignalDetails {
            spans,
            group,
            trace_ids,
            group_trace_ids,
            span_ids,
            why,
            parameters,
            measurements: Value::Object(extra_measurements),
            evidence: Vec::new(),
            evidence_truncated: false,
            recommended_actions: Vec::new(),
        },
        trace_id: row.trace_id,
        conversation_id: row.conversation_id,
        dedupe_key: row.dedupe_key,
        occurred_at_ms: row.occurred_at_ms,
        seen_at_ms: row.seen_at_ms,
    }
}

fn build_events(
    raw_events: Value,
    eval_attributes: &Value,
    legacy_trace_score: Option<f64>,
    event_time_ns: i64,
) -> Vec<Value> {
    let mut events = Vec::new();
    let mut has_auto_quality = false;

    if let Value::Array(items) = raw_events {
        for item in items {
            let Value::Object(mut obj) = item else {
                continue;
            };
            let name = obj
                .get("name")
                .and_then(Value::as_str)
                .unwrap_or_default()
                .to_string();
            let attrs = match obj.remove("attributes") {
                Some(Value::Object(map)) => semconv::normalize_attributes(&map),
                _ => Map::new(),
            };
            if name == "overmind.score"
                && attrs.get("score.name").and_then(Value::as_str) == Some("auto_quality")
            {
                has_auto_quality = true;
            }
            let time_ns = obj
                .get("time_unix_nano")
                .and_then(Value::as_i64)
                .filter(|t| *t > 0)
                .unwrap_or(event_time_ns);
            events.push(json!({
                "name": name,
                "time_unix_nano": time_ns,
                "attributes": attrs,
            }));
        }
    }

    if let Value::Object(eval_obj) = eval_attributes {
        if let Some(Value::Object(metrics)) = eval_obj.get("metrics") {
            let sorted: BTreeMap<&String, &Value> = metrics.iter().collect();
            for (metric_name, entry) in sorted {
                let Some(entry_obj) = entry.as_object() else {
                    continue;
                };
                let Some(score) = entry_obj
                    .get("score")
                    .and_then(Value::as_f64)
                    .filter(|n| n.is_finite())
                else {
                    continue;
                };
                let mut attrs = Map::new();
                attrs.insert("name".to_string(), Value::String(metric_name.clone()));
                attrs.insert("score.name".to_string(), Value::String(metric_name.clone()));
                attrs.insert("score".to_string(), json!(score));
                attrs.insert("score.value".to_string(), json!(score));
                if let Some(verdict) = entry_obj
                    .get("verdict")
                    .and_then(Value::as_str)
                    .filter(|s| !s.trim().is_empty())
                {
                    attrs.insert("verdict".to_string(), Value::String(verdict.to_string()));
                }
                if let Some(reason) = entry_obj
                    .get("reason")
                    .and_then(Value::as_str)
                    .filter(|s| !s.trim().is_empty())
                {
                    attrs.insert("reason".to_string(), Value::String(reason.to_string()));
                    attrs.insert(
                        "score.reason".to_string(),
                        Value::String(reason.to_string()),
                    );
                }
                if let Some(kind) = entry_obj
                    .get("type")
                    .and_then(Value::as_str)
                    .filter(|s| !s.trim().is_empty())
                {
                    attrs.insert("score.type".to_string(), Value::String(kind.to_string()));
                }
                events.push(json!({
                    "name": "overmind.score",
                    "time_unix_nano": event_time_ns,
                    "attributes": attrs,
                }));
            }
        }

        if !has_auto_quality
            && let Some(overall) = eval_obj
                .get("score")
                .and_then(Value::as_f64)
                .filter(|n| n.is_finite())
        {
            events.push(json!({
                "name": "overmind.score",
                "time_unix_nano": event_time_ns,
                "attributes": {
                    "name": "auto_quality",
                    "score.name": "auto_quality",
                    "score": overall,
                    "score.value": overall,
                },
            }));
            has_auto_quality = true;
        }
    }

    if !has_auto_quality && let Some(score) = legacy_trace_score {
        events.push(json!({
            "name": "overmind.score",
            "time_unix_nano": event_time_ns,
            "attributes": {
                "name": "auto_quality",
                "score.name": "auto_quality",
                "score": score,
                "score.value": score,
            },
        }));
    }

    events
}

/// Batches of span IDs within `BATCH_SPANS` and `BATCH_BYTES`; a larger span travels alone.
fn batches(ids: Vec<PgSpanId>) -> Vec<Vec<String>> {
    let mut batches: Vec<Vec<String>> = Vec::new();
    let mut bytes = 0;
    for id in ids {
        match batches.last_mut() {
            Some(batch) if batch.len() < BATCH_SPANS && bytes + id.bytes <= BATCH_BYTES => {
                bytes += id.bytes;
                batch.push(id.span_id);
            }
            _ => {
                bytes = id.bytes;
                batches.push(vec![id.span_id]);
            }
        }
    }
    batches
}

fn normalize_pg_span_type(raw: &str) -> Option<String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return None;
    }
    let mapped = match trimmed.to_ascii_lowercase().as_str() {
        "llm_call" | "llm" => "llm",
        "tool_call" | "tool" => "tool",
        "entry_point" | "agent" => "agent",
        "retrieval" | "retriever" => "retrieval",
        "workflow" | "chain" => "workflow",
        _ => return Some(trimmed.to_string()),
    };
    Some(mapped.to_string())
}

fn json_object(value: Value) -> Map<String, Value> {
    match value {
        Value::Object(map) => map,
        _ => Map::new(),
    }
}

fn has_present_key(map: &Map<String, Value>, key: &str) -> bool {
    match map.get(key) {
        None | Some(Value::Null) => false,
        Some(Value::String(s)) => !s.trim().is_empty(),
        _ => true,
    }
}

fn string_array(map: &Map<String, Value>, key: &str) -> Option<Vec<String>> {
    let arr = map.get(key)?.as_array()?;
    Some(
        arr.iter()
            .filter_map(|v| v.as_str().map(ToOwned::to_owned))
            .collect(),
    )
}

#[cfg(test)]
mod tests {
    use controlplane::normalize_uuid;
    use otel::Store;
    use signals::{ListEventsFilter, SignalStore};

    use super::*;

    fn sample_pg_span() -> PgSpanRow {
        PgSpanRow {
            span_id: "1111111111111111".into(),
            trace_id: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa".into(),
            parent_span_id: Some("".into()),
            span_type: "llm_call".into(),
            operation: "chat".into(),
            name: "openai.chat".into(),
            kind: 3,
            start_time_ns: 1_700_000_000_000_000_000,
            end_time_ns: 1_700_000_000_500_000_000,
            duration_ns: 0,
            status_code: 1,
            status_message: String::new(),
            service_name: "support-copilot".into(),
            resource_attrs: json!({"deployment.environment": "prod"}),
            scope_name: "overmind".into(),
            scope_version: "0.2.0".into(),
            attributes: json!({
                "genai.prompt_tokens": 120,
                "genai.completion_tokens": 30,
                "gen_ai.input.messages": "[{\"role\":\"user\",\"content\":\"hi\"}]",
                "gen_ai.output.messages": "[{\"role\":\"assistant\",\"content\":\"hello\"}]"
            }),
            usage: Some(json!({
                "genai.cost": 0.00125,
                "genai.model": "openai/gpt-5-mini"
            })),
            events: json!([
                {
                    "name": "overmind.eval.intent",
                    "time_unix_nano": 1_700_000_000_100_000_000_i64,
                    "attributes": {"custom.key": "ok"}
                }
            ]),
            links: json!([]),
            capability_id: Some(normalize_uuid("68c39e19-930c-438b-b6f7-6dcfdda8938c").unwrap()),
            conversation_id: Some(normalize_uuid("149c08ff-6363-4d1f-932f-0eb1c06c1808").unwrap()),
            conversation_external_id: Some("ses_42".into()),
            eval_attributes: json!({
                "score": 0.92,
                "metrics": {
                    "helpfulness": {"score": 0.92, "verdict": "yes", "reason": "direct answer", "type": "llm"},
                    "abstained": {"score": null, "verdict": "abstain", "reason": "no output", "type": "llm"}
                }
            }),
            feedback_score: Some(json!({
                "correctness": 1.0,
                "correctness_reason": "accurate",
                "trace_scoring": {"_execution": {"score": 0.88}}
            })),
            received_at_ms: 1_700_000_001_000,
        }
    }

    #[test]
    fn converts_pg_span_preserving_usage_ids_scores_and_received_at() {
        let rec = pg_span_to_record(sample_pg_span());

        assert_eq!(rec.span_id, "1111111111111111");
        assert_eq!(rec.parent_span_id, None);
        assert_eq!(rec.duration_ns, 500_000_000);
        assert_eq!(rec.received_at_ms, 1_700_000_001_000);
        assert_eq!(rec.service_name, "support-copilot");
        assert_eq!(rec.resource_attrs["service.name"], json!("support-copilot"));
        assert_eq!(
            rec.resource_attrs["deployment.environment.name"],
            json!("prod")
        );

        // Usage seeded from Postgres `usage` and normalized into DuckDB columns
        assert_eq!(rec.usage.total_tokens, Some(150));
        assert_eq!(rec.usage.cost, Some(0.00125));
        assert_eq!(rec.usage.model.as_deref(), Some("openai/gpt-5-mini"));

        // Capability, conversation, span_type, and scalar feedback preserved
        assert_eq!(
            rec.attributes["overmind.capability.id"],
            json!("68c39e19-930c-438b-b6f7-6dcfdda8938c")
        );
        assert_eq!(rec.attributes["gen_ai.conversation.id"], json!("ses_42"));
        assert_eq!(rec.attributes["overmind.span.type"], json!("llm"));
        assert_eq!(rec.attributes["overmind.feedback.correctness"], json!(1.0));
        assert_eq!(
            rec.attributes["overmind.feedback.correctness_reason"],
            json!("accurate")
        );

        // Events keep original + scored metric + auto_quality (abstained skipped)
        let events = rec.events.as_array().unwrap();
        assert_eq!(events.len(), 3);
        assert_eq!(events[0]["name"], json!("overmind.eval.intent"));
        assert_eq!(events[1]["name"], json!("overmind.score"));
        assert_eq!(events[1]["attributes"]["score.name"], json!("helpfulness"));
        assert_eq!(events[1]["attributes"]["score"], json!(0.92));
        assert_eq!(events[2]["name"], json!("overmind.score"));
        assert_eq!(events[2]["attributes"]["score.name"], json!("auto_quality"));
        assert_eq!(events[2]["attributes"]["score"], json!(0.92));
    }

    #[test]
    fn converts_pg_signal_event_and_roundtrips_through_signal_store() {
        let store = Store::in_memory().unwrap();
        let sig_store =
            SignalStore::from_shared_connection(store.try_clone_connection().unwrap(), 1).unwrap();

        let event = pg_signal_event_to_model(
            PgSignalEventRow {
                id: normalize_uuid("550e8400-e29b-41d4-a716-446655440000").unwrap(),
                signal_type: "errors".into(),
                trace_id: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa".into(),
                message: "2 of 31 spans errored".into(),
                details: json!({"group": "conversation:123", "spans": 31}),
                dedupe_key: "dedupe-1".into(),
                occurred_at_ms: 1_700_000_002_000,
                seen_at_ms: None,
                conversation_id: Some("ses_42".into()),
            },
            "support-copilot".into(),
        );

        assert!(sig_store.insert_event(&event).unwrap());
        assert!(!sig_store.insert_event(&event).unwrap());

        let page = sig_store
            .list_events(&ListEventsFilter::default(), 0, 10)
            .unwrap();
        assert_eq!(page.total_count, 1);
        assert_eq!(page.events[0].signal_type, "errors");
        assert_eq!(page.events[0].service_name, "support-copilot");
        assert_eq!(page.events[0].details.spans, 31);
        assert_eq!(page.events[0].details.group, "conversation:123");
    }
}
