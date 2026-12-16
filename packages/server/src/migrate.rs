use std::{
    collections::{BTreeMap, HashSet},
    path::PathBuf,
    sync::Arc,
    time::{Instant, SystemTime, UNIX_EPOCH},
};

use anyhow::{Context, Result, bail};
use controlplane::{
    PgControlPlaneStore, PgProjectSummary, PgSignalEventRow, PgSpanIdSize, PgSpanRow,
    normalize_uuid, project_db_path,
};
use graph::{GraphBuilder, GraphStore};
use otel::{PgMigrationState, SpanRecord, SpanUsage, Store, semconv};
use serde_json::{Map, Value, json};
use signals::{SignalDetails, SignalEvent, SignalSeverity, SignalStore, SignalSubscription, rules};

use crate::project_pool::{DEFAULT_GRAPH_SPAN_LIMIT, DEFAULT_GRAPH_WINDOW_DAYS};

pub const DEFAULT_BATCH_SIZE: usize = 2000;
/// Cap on summed Postgres `pg_column_size` (compressed JSONB bytes) per fetched sub-batch.
/// Keeps peak memory bounded even when legacy spans carry multi-MB snapshot blobs.
pub const DEFAULT_MAX_BATCH_BYTES: u64 = 4 * 1024 * 1024;
const ID_PAGE_SIZE: usize = 5000;

#[derive(Debug, Clone)]
pub struct MigrateConfig {
    pub database_url: String,
    pub data_dir: PathBuf,
    pub project_ids: Vec<String>,
    pub batch_size: usize,
    pub max_batch_bytes: u64,
    pub dry_run: bool,
    pub force: bool,
    pub include_signals: bool,
    pub build_graph: bool,
}

#[derive(Debug, Clone, Default)]
pub struct ProjectMigrationReport {
    pub project_id: String,
    pub skipped_unchanged: bool,
    pub pg_spans: i64,
    pub spans_inserted: usize,
    pub spans_skipped: usize,
    pub signal_subscriptions_inserted: usize,
    pub signal_events_inserted: usize,
    pub signal_events_skipped: usize,
    pub graph_traces_amended: usize,
}

#[derive(Debug, Clone, Default)]
pub struct MigrationReport {
    pub projects: Vec<ProjectMigrationReport>,
    pub projects_migrated: usize,
    pub projects_skipped_unchanged: usize,
    pub spans_inserted: usize,
    pub spans_skipped: usize,
    pub signal_subscriptions_inserted: usize,
    pub signal_events_inserted: usize,
    pub signal_events_skipped: usize,
    pub graph_traces_amended: usize,
}

pub enum CliAction {
    Run(MigrateConfig),
    Help,
}

pub const CLI_USAGE: &str = "\
Migrate existing tracing data from Django Postgres into per-project DuckDB files.

USAGE:
    server migrate-from-postgres [OPTIONS]

OPTIONS:
    --database-url <URL>     Postgres connection string (defaults to DATABASE_URL)
    --data-dir <PATH>        Collector data directory (defaults to DATA_DIR or '.')
    --project <UUID>         Migrate only this project UUID (repeatable)
    --batch-size <N>         Max spans fetched and written per batch (default: 2000)
    --max-batch-bytes <N>    Max compressed JSONB bytes per batch (default: 4194304)
    --dry-run                Report Postgres counts per project without writing to DuckDB
    --force                  Re-scan every span even when pg_migration_state matches
    --skip-signals           Migrate spans and span events only (skip signal tables)
    --build-graph            Run GraphBuilder::amend_once after migrating each project
    -h, --help               Print this help message
";

impl MigrateConfig {
    pub fn from_env_if_enabled() -> Result<Option<Self>> {
        if !env_flag("MIGRATE_FROM_POSTGRES", false) {
            return Ok(None);
        }
        let database_url = required_env("DATABASE_URL")?;
        let data_dir = env_path("DATA_DIR").unwrap_or_else(|| PathBuf::from("."));
        let batch_size = std::env::var("MIGRATE_BATCH_SIZE")
            .ok()
            .and_then(|v| v.trim().parse::<usize>().ok())
            .unwrap_or(DEFAULT_BATCH_SIZE)
            .max(1);
        let max_batch_bytes = std::env::var("MIGRATE_MAX_BATCH_BYTES")
            .ok()
            .and_then(|v| v.trim().parse::<u64>().ok())
            .unwrap_or(DEFAULT_MAX_BATCH_BYTES)
            .max(1);
        Ok(Some(Self {
            database_url,
            data_dir,
            project_ids: Vec::new(),
            batch_size,
            max_batch_bytes,
            dry_run: false,
            force: env_flag("MIGRATE_FORCE", false),
            include_signals: !env_flag("MIGRATE_SKIP_SIGNALS", false),
            build_graph: env_flag("MIGRATE_BUILD_GRAPH", false),
        }))
    }
}

pub fn parse_cli_args<I, S>(args: I) -> Result<CliAction>
where
    I: IntoIterator<Item = S>,
    S: Into<String>,
{
    let mut database_url: Option<String> = None;
    let mut data_dir: Option<PathBuf> = None;
    let mut project_ids: Vec<String> = Vec::new();
    let mut batch_size: usize = DEFAULT_BATCH_SIZE;
    let mut max_batch_bytes: u64 = DEFAULT_MAX_BATCH_BYTES;
    let mut dry_run = false;
    let mut force = false;
    let mut include_signals = true;
    let mut build_graph = false;

    let mut iter = args.into_iter().map(Into::into);
    while let Some(arg) = iter.next() {
        match arg.as_str() {
            "-h" | "--help" => return Ok(CliAction::Help),
            "--dry-run" => dry_run = true,
            "--force" => force = true,
            "--skip-signals" => include_signals = false,
            "--build-graph" => build_graph = true,
            "--database-url" => {
                let value = iter.next().context("--database-url requires a value")?;
                database_url = Some(value);
            }
            "--data-dir" => {
                let value = iter.next().context("--data-dir requires a value")?;
                data_dir = Some(PathBuf::from(value));
            }
            "--project" => {
                let value = iter.next().context("--project requires a UUID value")?;
                let normalized = normalize_uuid(&value)
                    .map_err(|e| anyhow::anyhow!("invalid --project value: {e}"))?;
                project_ids.push(normalized.to_string());
            }
            "--batch-size" => {
                let value = iter.next().context("--batch-size requires an integer")?;
                let parsed: usize = value
                    .trim()
                    .parse()
                    .with_context(|| format!("invalid --batch-size: {value}"))?;
                if parsed == 0 {
                    bail!("--batch-size must be >= 1");
                }
                batch_size = parsed;
            }
            "--max-batch-bytes" => {
                let value = iter
                    .next()
                    .context("--max-batch-bytes requires an integer")?;
                let parsed: u64 = value
                    .trim()
                    .parse()
                    .with_context(|| format!("invalid --max-batch-bytes: {value}"))?;
                if parsed == 0 {
                    bail!("--max-batch-bytes must be >= 1");
                }
                max_batch_bytes = parsed;
            }
            other => bail!("unknown option `{other}`\n\n{CLI_USAGE}"),
        }
    }

    let database_url = match database_url {
        Some(v) if !v.trim().is_empty() => v.trim().to_string(),
        _ => required_env("DATABASE_URL")?,
    };
    let data_dir = data_dir
        .or_else(|| env_path("DATA_DIR"))
        .unwrap_or_else(|| PathBuf::from("."));

    Ok(CliAction::Run(MigrateConfig {
        database_url,
        data_dir,
        project_ids,
        batch_size,
        max_batch_bytes,
        dry_run,
        force,
        include_signals,
        build_graph,
    }))
}

pub async fn run(config: MigrateConfig) -> Result<MigrationReport> {
    let started = Instant::now();
    let filter_uuids = config
        .project_ids
        .iter()
        .map(|raw| normalize_uuid(raw).map_err(|e| anyhow::anyhow!("{e}")))
        .collect::<Result<Vec<_>>>()?;

    let pg = PgControlPlaneStore::connect(&config.database_url)
        .await
        .context("connecting to django postgres")?;

    let summaries = pg
        .list_migration_projects(&filter_uuids, config.include_signals)
        .await
        .context("listing projects with tracing data in postgres")?;

    tracing::info!(
        projects = summaries.len(),
        data_dir = %config.data_dir.display(),
        batch_size = config.batch_size,
        dry_run = config.dry_run,
        force = config.force,
        include_signals = config.include_signals,
        build_graph = config.build_graph,
        "starting postgres -> duckdb tracing migration"
    );

    let mut report = MigrationReport::default();

    for summary in summaries {
        let project_id = summary.project_id.to_string();
        if config.dry_run {
            tracing::info!(
                project_id = %project_id,
                pg_spans = summary.span_count,
                pg_signal_events = summary.signal_event_count,
                pg_signal_subscriptions = summary.signal_subscription_count,
                "dry-run: project would be migrated"
            );
            report.projects.push(ProjectMigrationReport {
                project_id,
                pg_spans: summary.span_count,
                ..Default::default()
            });
            continue;
        }

        let proj_report = migrate_project(&pg, &config, &summary)
            .await
            .with_context(|| format!("migrating project {project_id}"))?;

        if proj_report.skipped_unchanged {
            report.projects_skipped_unchanged += 1;
        } else {
            report.projects_migrated += 1;
        }
        report.spans_inserted += proj_report.spans_inserted;
        report.spans_skipped += proj_report.spans_skipped;
        report.signal_subscriptions_inserted += proj_report.signal_subscriptions_inserted;
        report.signal_events_inserted += proj_report.signal_events_inserted;
        report.signal_events_skipped += proj_report.signal_events_skipped;
        report.graph_traces_amended += proj_report.graph_traces_amended;
        report.projects.push(proj_report);
    }

    tracing::info!(
        projects_scanned = report.projects.len(),
        projects_migrated = report.projects_migrated,
        projects_skipped_unchanged = report.projects_skipped_unchanged,
        spans_inserted = report.spans_inserted,
        spans_skipped = report.spans_skipped,
        signal_subscriptions_inserted = report.signal_subscriptions_inserted,
        signal_events_inserted = report.signal_events_inserted,
        signal_events_skipped = report.signal_events_skipped,
        graph_traces_amended = report.graph_traces_amended,
        elapsed_ms = started.elapsed().as_millis() as u64,
        "finished postgres -> duckdb tracing migration"
    );

    Ok(report)
}

async fn migrate_project(
    pg: &PgControlPlaneStore,
    config: &MigrateConfig,
    summary: &PgProjectSummary,
) -> Result<ProjectMigrationReport> {
    let project_id = summary.project_id.to_string();
    let db_path =
        project_db_path(&config.data_dir, &project_id).map_err(|e| anyhow::anyhow!("{e}"))?;
    if let Some(parent) = db_path.parent() {
        std::fs::create_dir_all(parent)
            .with_context(|| format!("creating projects directory {}", parent.display()))?;
    }

    let open_path = db_path.clone();
    let (trace_store, signal_store, graph_store, existing_state) =
        tokio::task::spawn_blocking(move || -> Result<_> {
            let trace_store = Store::open(&open_path).map_err(|err| {
                let msg = err.to_string();
                if msg.contains("Could not set lock on file")
                    || msg.contains("Conflicting lock")
                {
                    anyhow::anyhow!(
                        "duckdb file {} is locked by another process (stop the running collector before running migrate-from-postgres, or run on boot via MIGRATE_FROM_POSTGRES=1): {err}",
                        open_path.display()
                    )
                } else {
                    err.context(format!("opening project duckdb {}", open_path.display()))
                }
            })?;
            let read_pool_size = trace_store.read_pool_size();
            let signal_conn = trace_store
                .try_clone_connection()
                .context("cloning duckdb connection for signals")?;
            let signal_store = SignalStore::from_shared_connection(signal_conn, read_pool_size)
                .context("initializing signal store")?;
            let graph_conn = trace_store
                .try_clone_connection()
                .context("cloning duckdb connection for graph")?;
            let graph_store = GraphStore::from_shared_connection(graph_conn, read_pool_size)
                .context("initializing graph store")?;
            let state = trace_store.pg_migration_state()?;
            Ok((trace_store, signal_store, graph_store, state))
        })
        .await
        .context("opening duckdb task panicked")??;

    let expected_state = PgMigrationState {
        pg_span_count: summary.span_count,
        max_received_at_ms: summary.max_received_at_ms,
        pg_signal_event_count: if config.include_signals {
            summary.signal_event_count
        } else {
            0
        },
        pg_signal_subscription_count: if config.include_signals {
            summary.signal_subscription_count
        } else {
            0
        },
        migrated_at_ms: now_ms(),
    };

    if !config.force
        && let Some(prev) = existing_state
        && prev.pg_span_count == expected_state.pg_span_count
        && prev.max_received_at_ms == expected_state.max_received_at_ms
        && (!config.include_signals
            || (prev.pg_signal_event_count == expected_state.pg_signal_event_count
                && prev.pg_signal_subscription_count
                    == expected_state.pg_signal_subscription_count))
    {
        tracing::info!(
            project_id = %project_id,
            pg_spans = summary.span_count,
            "skipping unchanged project (already migrated)"
        );
        return Ok(ProjectMigrationReport {
            project_id,
            skipped_unchanged: true,
            pg_spans: summary.span_count,
            ..Default::default()
        });
    }

    let mut proj_report = ProjectMigrationReport {
        project_id: project_id.clone(),
        pg_spans: summary.span_count,
        ..Default::default()
    };

    if summary.span_count > 0 {
        let store_for_ids = trace_store.clone();
        let mut existing_ids =
            tokio::task::spawn_blocking(move || store_for_ids.existing_span_ids())
                .await
                .context("loading existing span ids panicked")??;

        let mut cursor: Option<String> = None;
        let id_page_limit = i64::try_from(ID_PAGE_SIZE.max(config.batch_size)).unwrap_or(i64::MAX);
        let mut last_logged = 0usize;

        loop {
            let id_page = pg
                .fetch_span_id_page(summary.project_id, cursor.as_deref(), id_page_limit)
                .await
                .context("fetching span id page from postgres")?;
            if id_page.is_empty() {
                break;
            }
            let page_len = id_page.len();
            cursor = id_page.last().map(|row| row.span_id.clone());

            let mut missing = Vec::with_capacity(page_len);
            for item in id_page {
                if existing_ids.contains(&item.span_id) {
                    proj_report.spans_skipped += 1;
                } else {
                    missing.push(item);
                }
            }

            for id_batch in pack_span_batches(missing, config.batch_size, config.max_batch_bytes) {
                let rows = pg
                    .fetch_spans_by_ids(&id_batch)
                    .await
                    .context("fetching span payload batch from postgres")?;
                if rows.is_empty() {
                    continue;
                }
                let mut to_insert = Vec::with_capacity(rows.len());
                for row in rows {
                    if existing_ids.insert(row.span_id.clone()) {
                        to_insert.push(pg_span_to_record(row));
                    } else {
                        proj_report.spans_skipped += 1;
                    }
                }
                if !to_insert.is_empty() {
                    let store_for_write = trace_store.clone();
                    let inserted = tokio::task::spawn_blocking(move || {
                        store_for_write.insert_spans(to_insert)
                    })
                    .await
                    .context("inserting spans into duckdb panicked")??;
                    proj_report.spans_inserted += inserted;
                }

                let processed = proj_report.spans_inserted + proj_report.spans_skipped;
                if processed.saturating_sub(last_logged) >= config.batch_size
                    || processed as i64 >= summary.span_count
                {
                    last_logged = processed;
                    tracing::info!(
                        project_id = %project_id,
                        processed,
                        total = summary.span_count,
                        inserted = proj_report.spans_inserted,
                        skipped = proj_report.spans_skipped,
                        "migrating spans"
                    );
                }
            }

            if (page_len as i64) < id_page_limit {
                break;
            }
        }
    }

    if config.include_signals {
        if summary.signal_subscription_count > 0 {
            let subs = pg
                .fetch_project_signal_subscriptions(summary.project_id)
                .await
                .context("fetching signal subscriptions from postgres")?;
            let sig_store = signal_store.clone();
            let inserted = tokio::task::spawn_blocking(move || -> Result<usize> {
                let existing: HashSet<String> = sig_store
                    .list_subscriptions(Some(""))?
                    .into_iter()
                    .filter(|s| s.service_name.is_empty())
                    .map(|s| s.signal_type)
                    .collect();
                let mut count = 0usize;
                for row in subs {
                    if existing.contains(&row.signal_type) {
                        continue;
                    }
                    sig_store.upsert_subscription(&SignalSubscription {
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
                    count += 1;
                }
                Ok(count)
            })
            .await
            .context("migrating signal subscriptions panicked")??;
            proj_report.signal_subscriptions_inserted = inserted;
        }

        if summary.signal_event_count > 0 {
            let events = pg
                .fetch_signal_events(summary.project_id)
                .await
                .context("fetching signal events from postgres")?;
            let trace_store_clone = trace_store.clone();
            let sig_store = signal_store.clone();
            let (inserted, skipped) =
                tokio::task::spawn_blocking(move || -> Result<(usize, usize)> {
                    let services = trace_store_clone.trace_service_names()?;
                    let mut inserted = 0usize;
                    let mut skipped = 0usize;
                    for row in events {
                        let service_name = services.get(&row.trace_id).cloned().unwrap_or_default();
                        let model = pg_signal_event_to_model(row, service_name);
                        if sig_store.insert_event(&model)? {
                            inserted += 1;
                        } else {
                            skipped += 1;
                        }
                    }
                    Ok((inserted, skipped))
                })
                .await
                .context("migrating signal events panicked")??;
            proj_report.signal_events_inserted = inserted;
            proj_report.signal_events_skipped = skipped;
        }
    }

    if config.build_graph && proj_report.spans_inserted > 0 {
        let trace_arc = Arc::new(trace_store.clone());
        let graph_store_clone = graph_store.clone();
        let amended = tokio::task::spawn_blocking(move || -> Result<usize> {
            let builder =
                GraphBuilder::new(trace_arc, graph_store_clone, DEFAULT_GRAPH_WINDOW_DAYS)
                    .with_span_limit(DEFAULT_GRAPH_SPAN_LIMIT);
            let report = builder.amend_once()?;
            Ok(report.amended_traces)
        })
        .await
        .context("building execution graph panicked")??;
        proj_report.graph_traces_amended = amended;
    }

    let store_for_finish = trace_store.clone();
    tokio::task::spawn_blocking(move || -> Result<()> {
        store_for_finish.record_pg_migration_state(&expected_state)?;
        store_for_finish.checkpoint()?;
        Ok(())
    })
    .await
    .context("checkpointing duckdb panicked")??;

    // Close all connections for this project before opening the next one.
    drop(graph_store);
    drop(signal_store);
    drop(trace_store);

    tracing::info!(
        project_id = %proj_report.project_id,
        spans_inserted = proj_report.spans_inserted,
        spans_skipped = proj_report.spans_skipped,
        signal_subscriptions_inserted = proj_report.signal_subscriptions_inserted,
        signal_events_inserted = proj_report.signal_events_inserted,
        signal_events_skipped = proj_report.signal_events_skipped,
        graph_traces_amended = proj_report.graph_traces_amended,
        "migrated project to duckdb"
    );

    Ok(proj_report)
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

fn pack_span_batches(
    items: Vec<PgSpanIdSize>,
    max_count: usize,
    max_bytes: u64,
) -> Vec<Vec<String>> {
    let cap_count = max_count.max(1);
    let cap_bytes = max_bytes.max(1);
    let mut batches = Vec::new();
    let mut current: Vec<String> = Vec::new();
    let mut current_bytes: u64 = 0;

    for item in items {
        let item_bytes = item.est_bytes.max(1);
        if !current.is_empty()
            && (current.len() >= cap_count || current_bytes.saturating_add(item_bytes) > cap_bytes)
        {
            batches.push(std::mem::take(&mut current));
            current_bytes = 0;
        }
        current.push(item.span_id);
        current_bytes = current_bytes.saturating_add(item_bytes);
    }
    if !current.is_empty() {
        batches.push(current);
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

fn required_env(name: &str) -> Result<String> {
    std::env::var(name)
        .ok()
        .map(|v| v.trim().to_string())
        .filter(|v| !v.is_empty())
        .with_context(|| format!("{name} is required"))
}

fn env_path(name: &str) -> Option<PathBuf> {
    std::env::var(name)
        .ok()
        .map(|v| v.trim().to_string())
        .filter(|v| !v.is_empty())
        .map(PathBuf::from)
}

fn env_flag(name: &str, default: bool) -> bool {
    std::env::var(name)
        .ok()
        .map(|v| {
            let low = v.trim().to_ascii_lowercase();
            matches!(low.as_str(), "1" | "true" | "yes" | "on")
        })
        .unwrap_or(default)
}

fn now_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0)
}

#[cfg(test)]
mod tests {
    use super::*;
    use otel::pb::ListTracesRequest;
    use signals::ListEventsFilter;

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

    #[test]
    fn store_dedup_and_migration_state_are_idempotent() {
        let store = Store::in_memory().unwrap();
        let rec = pg_span_to_record(sample_pg_span());

        assert!(store.pg_migration_state().unwrap().is_none());
        assert_eq!(store.insert_spans(vec![rec.clone()]).unwrap(), 1);

        let existing = store.existing_span_ids().unwrap();
        assert!(existing.contains(&rec.span_id));
        assert_eq!(existing.len(), 1);

        // Migrated span is immediately queryable and not re-queued for eval_worker
        let page = store
            .list_spans(&ListTracesRequest::default(), 0, 10)
            .unwrap();
        assert_eq!(page.total_count, 1);
        assert_eq!(page.rows[0].1.total_tokens, Some(150));
        assert_eq!(page.rows[0].1.model.as_deref(), Some("openai/gpt-5-mini"));
        assert!(store.recent_eval_candidates(10).unwrap().is_empty());

        let state = PgMigrationState {
            pg_span_count: 1,
            max_received_at_ms: Some(1_700_000_001_000),
            pg_signal_event_count: 0,
            pg_signal_subscription_count: 0,
            migrated_at_ms: 1_700_000_005_000,
        };
        store.record_pg_migration_state(&state).unwrap();
        assert_eq!(store.pg_migration_state().unwrap(), Some(state));
    }

    #[test]
    fn parses_cli_flags_and_validates_project_uuid() {
        let action = parse_cli_args([
            "--database-url",
            "postgresql://u:p@localhost/db",
            "--data-dir",
            "/tmp/otel-data",
            "--project",
            "550E8400-E29B-41D4-A716-446655440000",
            "--batch-size",
            "500",
            "--dry-run",
            "--force",
            "--skip-signals",
            "--build-graph",
        ])
        .unwrap();

        let CliAction::Run(cfg) = action else {
            panic!("expected Run");
        };
        assert_eq!(cfg.database_url, "postgresql://u:p@localhost/db");
        assert_eq!(cfg.data_dir, PathBuf::from("/tmp/otel-data"));
        assert_eq!(
            cfg.project_ids,
            vec!["550e8400-e29b-41d4-a716-446655440000".to_string()]
        );
        assert_eq!(cfg.batch_size, 500);
        assert_eq!(cfg.max_batch_bytes, DEFAULT_MAX_BATCH_BYTES);
        assert!(cfg.dry_run);
        assert!(cfg.force);
        assert!(!cfg.include_signals);
        assert!(cfg.build_graph);

        let CliAction::Run(custom) = parse_cli_args([
            "--database-url",
            "postgresql://x",
            "--max-batch-bytes",
            "1048576",
        ])
        .unwrap() else {
            panic!("expected Run");
        };
        assert_eq!(custom.max_batch_bytes, 1_048_576);

        assert!(parse_cli_args(["--database-url", "postgresql://x", "--project", "bad"]).is_err());
        assert!(parse_cli_args(["--database-url", "postgresql://x", "--batch-size", "0"]).is_err());
        assert!(
            parse_cli_args(["--database-url", "postgresql://x", "--max-batch-bytes", "0"]).is_err()
        );
    }

    #[test]
    fn packs_span_batches_by_count_and_byte_budget() {
        let items = vec![
            PgSpanIdSize {
                span_id: "s1".into(),
                est_bytes: 100,
            },
            PgSpanIdSize {
                span_id: "s2".into(),
                est_bytes: 100,
            },
            PgSpanIdSize {
                span_id: "s3".into(),
                est_bytes: 500,
            }, // exceeds budget alone -> own batch
            PgSpanIdSize {
                span_id: "s4".into(),
                est_bytes: 50,
            },
            PgSpanIdSize {
                span_id: "s5".into(),
                est_bytes: 50,
            },
            PgSpanIdSize {
                span_id: "s6".into(),
                est_bytes: 50,
            },
        ];
        let batches = pack_span_batches(items, 2, 250);
        assert_eq!(
            batches,
            vec![
                vec!["s1".to_string(), "s2".to_string()],
                vec!["s3".to_string()],
                vec!["s4".to_string(), "s5".to_string()],
                vec!["s6".to_string()],
            ]
        );
    }
}
