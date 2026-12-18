//! Background and CLI runner wiring `packages/evals` into `packages/server`,
//! `packages/otel`, and `packages/controlplane`.

use std::{ops::ControlFlow, path::PathBuf, sync::Arc, time::Duration};

use anyhow::{Context, Result};
use controlplane::{PgControlPlaneStore, normalize_uuid};
use evals::{
    DEFAULT_MAX_SPANS_PER_TICK, DEFAULT_SCAN_SPAN_LIMIT, DEFAULT_WINDOW_DAYS, DecisionBackend,
    EvalMatrixProvider, EvalMatrixRow, EvalRowType, EvalRunner, EvalTickReport, JevClientConfig,
    OpenRouterJevClient, ProjectEvalConfig, TraceReader, jev::BoxFuture,
};
use otel::{IngestQueue, Store};
use trace_types::{ScoreCandidate, SpanEventRecord, SpanRecord, SpanRef};

use crate::project_pool::{ProjectContext, ProjectPoolConfig, ProjectStorePool};

const DEFAULT_EVAL_INTERVAL_SECS: u64 = 30;

pub const CLI_USAGE: &str = "\
Usage: server run-evals [OPTIONS]

Run live span and trajectory evaluations in Rust against project DuckDB stores.

Options:
  --project <UUID>     Evaluate a single project (default: all active projects with a DuckDB file)
  --trace <TRACE_ID>   Evaluate only one trace (requires --project)
  --limit <N>          Maximum spans to evaluate per project (default: 64)
  --data-dir <PATH>    Override DATA_DIR
  -h, --help           Show this help message
";

#[derive(Debug, Clone)]
pub struct EvalWorkerConfig {
    pub interval: Duration,
    pub window_days: i64,
    pub scan_span_limit: usize,
    pub max_spans_per_tick: usize,
    pub jev: JevClientConfig,
}

impl EvalWorkerConfig {
    pub fn from_env() -> Option<Self> {
        let enabled = std::env::var("EVALS_ENABLED")
            .ok()
            .map(|v| {
                let low = v.trim().to_ascii_lowercase();
                !(low == "0" || low == "false" || low == "off" || low == "no")
            })
            .unwrap_or(true);
        if !enabled {
            return None;
        }

        let interval_secs = std::env::var("EVALS_INTERVAL_SECS")
            .ok()
            .and_then(|v| v.trim().parse::<u64>().ok())
            .unwrap_or(DEFAULT_EVAL_INTERVAL_SECS)
            .max(5);

        let window_days = std::env::var("EVALS_WINDOW_DAYS")
            .ok()
            .and_then(|v| v.trim().parse::<i64>().ok())
            .unwrap_or(DEFAULT_WINDOW_DAYS)
            .max(1);

        let scan_span_limit = std::env::var("EVALS_SCAN_SPAN_LIMIT")
            .ok()
            .and_then(|v| v.trim().parse::<usize>().ok())
            .unwrap_or(DEFAULT_SCAN_SPAN_LIMIT)
            .max(1);

        let max_spans_per_tick = std::env::var("EVALS_MAX_SPANS_PER_TICK")
            .ok()
            .and_then(|v| v.trim().parse::<usize>().ok())
            .or_else(|| {
                std::env::var("EVALS_MAX_PER_TICK")
                    .ok()
                    .and_then(|v| v.trim().parse::<usize>().ok())
            })
            .unwrap_or(DEFAULT_MAX_SPANS_PER_TICK)
            .clamp(1, 512);

        Some(Self {
            interval: Duration::from_secs(interval_secs),
            window_days,
            scan_span_limit,
            max_spans_per_tick,
            jev: JevClientConfig::from_env(),
        })
    }
}

pub struct OtelTraceReader {
    store: Store,
    ingest_queue: Option<IngestQueue>,
}

impl OtelTraceReader {
    pub fn new(store: Store, ingest_queue: Option<IngestQueue>) -> Self {
        Self {
            store,
            ingest_queue,
        }
    }
}

impl TraceReader for OtelTraceReader {
    fn score_candidates(
        &self,
        since_received_ms: i64,
        scan_limit: usize,
    ) -> Result<Vec<ScoreCandidate>> {
        self.store.score_candidates(since_received_ms, scan_limit)
    }

    fn visit_spans(
        &self,
        refs: &[SpanRef],
        visit: &mut dyn FnMut(SpanRecord) -> ControlFlow<()>,
    ) -> Result<()> {
        self.store.visit_spans(refs, visit)
    }

    fn trace_spans(&self, trace_id: &str, limit: usize) -> Result<Vec<SpanRecord>> {
        self.store.first_trace_spans(trace_id, limit as i64)
    }

    fn fully_scored_traces(&self, trace_ids: &[String], span_cap: usize) -> Result<Vec<String>> {
        self.store.fully_scored_traces(trace_ids, span_cap)
    }

    fn write_score_events(&self, events: Vec<SpanEventRecord>) -> Result<()> {
        if events.is_empty() {
            return Ok(());
        }
        if let Some(queue) = &self.ingest_queue {
            if let Err(err) = queue.try_enqueue_events(events.clone()) {
                tracing::warn!(error = %err, "eval worker ingest queue full; writing score events directly");
                let _ = self.store.insert_span_events(events)?;
            }
            return Ok(());
        }
        let _ = self.store.insert_span_events(events)?;
        Ok(())
    }
}

pub struct PgEvalMatrixProvider {
    controlplane: PgControlPlaneStore,
}

impl PgEvalMatrixProvider {
    pub fn new(controlplane: PgControlPlaneStore) -> Self {
        Self { controlplane }
    }
}

impl EvalMatrixProvider for PgEvalMatrixProvider {
    fn load_project_config<'a>(
        &'a self,
        project_id: &'a str,
    ) -> BoxFuture<'a, Result<ProjectEvalConfig>> {
        let store = self.controlplane.clone();
        let pid = project_id.to_string();
        Box::pin(async move {
            let uuid = normalize_uuid(&pid).map_err(|e| anyhow::anyhow!("{e}"))?;
            let pg = store
                .load_project_eval_config(uuid)
                .await
                .map_err(|e| anyhow::anyhow!("{e}"))?;
            let enabled_rows = pg
                .enabled_rows
                .into_iter()
                .filter_map(|row| {
                    let row_type = EvalRowType::parse(&row.row_type)?;
                    Some(EvalMatrixRow {
                        id: Some(row.id.to_string()),
                        project_id: row.project_id.to_string(),
                        capability_id: row.capability_id.map(|id| id.to_string()),
                        name: row.name,
                        row_type,
                        source: row.source,
                        span_type: row.span_type,
                        span_name: row.span_name,
                        enabled: row.enabled,
                        // Live `eval_matrix` rows have no options column. The default scale applies.
                        judge_options: None,
                    })
                })
                .collect();
            let capability_descriptions = pg
                .capability_descriptions
                .into_iter()
                .map(|(k, v)| (k.to_string(), v))
                .collect();
            Ok(ProjectEvalConfig {
                enabled_rows,
                has_any_rows: pg.has_any_rows,
                capability_descriptions,
            })
        })
    }
}

/// The live worker's share of the process's judge client.
pub fn live_backend(judges: &OpenRouterJevClient) -> (Arc<dyn DecisionBackend>, evals::SpendQueue) {
    let client = judges.with_judges("", Vec::new());
    let spend = client.spend_queue();
    (Arc::new(client), spend)
}

pub async fn flush_scoring_charges(
    controlplane: &PgControlPlaneStore,
    project_id: &str,
    spend: &evals::SpendQueue,
) {
    let charges = std::mem::take(&mut *spend.lock().unwrap_or_else(|err| err.into_inner()));
    let Ok(project_uuid) = normalize_uuid(project_id) else {
        return;
    };
    for charge in charges {
        let Some(usd) = charge.usd else {
            tracing::warn!(generation = %charge.provider_ref, "scoring answer came without a price");
            continue;
        };
        let cause_id = if charge.provider_ref.is_empty() {
            format!("{}:{}", charge.kind, charge.model)
        } else {
            charge.provider_ref.clone()
        };
        if let Err(error) = controlplane
            .record_scoring_charge(
                project_uuid,
                usd,
                charge.kind,
                &cause_id,
                &charge.model,
                &charge.provider_ref,
                charge.prompt_tokens,
                charge.completion_tokens,
            )
            .await
        {
            tracing::warn!(?error, "scoring charge was not recorded");
        }
    }
}

pub fn runner_for_project(
    ctx: &ProjectContext,
    matrix_provider: Arc<dyn EvalMatrixProvider>,
    backend: Arc<dyn DecisionBackend>,
    config: &EvalWorkerConfig,
) -> EvalRunner {
    let reader = Arc::new(OtelTraceReader::new(
        ctx.trace_store.clone(),
        ctx.ingest_queue.clone(),
    ));
    EvalRunner::new(
        ctx.project_id.clone(),
        reader,
        ctx.eval_store.clone(),
        matrix_provider,
        backend,
    )
    .with_window_days(config.window_days)
    .with_scan_span_limit(config.scan_span_limit)
    .with_max_spans_per_tick(config.max_spans_per_tick)
}

pub async fn tick_project(
    ctx: &ProjectContext,
    matrix_provider: Arc<dyn EvalMatrixProvider>,
    backend: Arc<dyn DecisionBackend>,
    config: &EvalWorkerConfig,
    controlplane: Option<&PgControlPlaneStore>,
    spend: Option<&evals::SpendQueue>,
) -> Option<EvalTickReport> {
    if let Some(controlplane) = controlplane {
        match normalize_uuid(&ctx.project_id) {
            Ok(project_id) => match controlplane.can_spend(project_id).await {
                Ok(false) => return None,
                Ok(true) => {}
                Err(error) => tracing::warn!(?error, "scoring credit check failed; continuing"),
            },
            Err(error) => tracing::warn!(?error, "scoring credit check skipped"),
        }
    }
    let runner = runner_for_project(ctx, matrix_provider, backend, config);
    let report = match runner.run_once().await {
        Ok(report) => {
            if report.spans_finalized > 0 || report.trajectories_finalized > 0 {
                tracing::info!(
                    project_id = %ctx.project_id,
                    spans_evaluated = report.spans_evaluated,
                    spans_finalized = report.spans_finalized,
                    trajectories_finalized = report.trajectories_finalized,
                    "background evals tick completed"
                );
            }
            Some(report)
        }
        Err(error) => {
            tracing::warn!(project_id = %ctx.project_id, ?error, "background evals tick failed");
            None
        }
    };
    if let (Some(controlplane), Some(spend)) = (controlplane, spend) {
        flush_scoring_charges(controlplane, &ctx.project_id, spend).await;
    }
    report
}

#[derive(Debug)]
pub enum CliAction {
    Help,
    Run(RunEvalsCliConfig),
}

#[derive(Debug)]
pub struct RunEvalsCliConfig {
    pub project_id: Option<String>,
    pub trace_id: Option<String>,
    pub limit: usize,
    pub data_dir: Option<PathBuf>,
}

pub fn parse_cli_args(mut args: impl Iterator<Item = String>) -> Result<CliAction> {
    let mut project_id = None;
    let mut trace_id = None;
    let mut limit = DEFAULT_MAX_SPANS_PER_TICK;
    let mut data_dir = None;

    while let Some(arg) = args.next() {
        match arg.as_str() {
            "-h" | "--help" => return Ok(CliAction::Help),
            "--project" => {
                let value = args
                    .next()
                    .ok_or_else(|| anyhow::anyhow!("--project requires a UUID argument"))?;
                project_id = Some(value);
            }
            "--trace" => {
                let value = args
                    .next()
                    .ok_or_else(|| anyhow::anyhow!("--trace requires a trace_id argument"))?;
                trace_id = Some(value);
            }
            "--limit" => {
                let value = args
                    .next()
                    .ok_or_else(|| anyhow::anyhow!("--limit requires a positive integer"))?;
                limit = value.parse::<usize>().context("parsing --limit")?.max(1);
            }
            "--data-dir" => {
                let value = args
                    .next()
                    .ok_or_else(|| anyhow::anyhow!("--data-dir requires a path"))?;
                data_dir = Some(PathBuf::from(value));
            }
            other => anyhow::bail!("unknown option `{other}` (pass --help for usage)"),
        }
    }

    if trace_id.is_some() && project_id.is_none() {
        anyhow::bail!("--trace requires --project <UUID>");
    }

    Ok(CliAction::Run(RunEvalsCliConfig {
        project_id,
        trace_id,
        limit,
        data_dir,
    }))
}

/// One-shot CLI entrypoint: `server run-evals`.
pub async fn run_cli(cli: RunEvalsCliConfig) -> Result<()> {
    let mut pool_cfg = ProjectPoolConfig::from_env();
    pool_cfg.ingest_buffered = false;
    if let Some(dir) = cli.data_dir {
        pool_cfg.data_dir = dir;
    }

    let database_url = std::env::var("DATABASE_URL")
        .ok()
        .map(|v| v.trim().to_string())
        .filter(|v| !v.is_empty());

    let (controlplane, matrix_provider): (
        Option<PgControlPlaneStore>,
        Arc<dyn EvalMatrixProvider>,
    ) = match database_url {
        Some(url) => {
            let pg = PgControlPlaneStore::connect(&url)
                .await
                .context("connecting to django postgres")?;
            let provider = Arc::new(PgEvalMatrixProvider::new(pg.clone()));
            (Some(pg), provider)
        }
        None => (None, Arc::new(evals::StaticMatrixProvider::default())),
    };

    let mut worker_cfg = EvalWorkerConfig::from_env().unwrap_or(EvalWorkerConfig {
        interval: Duration::from_secs(DEFAULT_EVAL_INTERVAL_SECS),
        window_days: DEFAULT_WINDOW_DAYS,
        scan_span_limit: DEFAULT_SCAN_SPAN_LIMIT,
        max_spans_per_tick: cli.limit,
        jev: JevClientConfig::from_env(),
    });
    worker_cfg.max_spans_per_tick = cli.limit;
    let (backend, spend) = live_backend(&OpenRouterJevClient::new(worker_cfg.jev.clone())?);

    let project_ids: Vec<String> = if let Some(pid) = cli.project_id {
        vec![
            normalize_uuid(&pid)
                .map_err(|e| anyhow::anyhow!("{e}"))?
                .to_string(),
        ]
    } else if let Some(pg) = &controlplane {
        pg.list_active_project_ids()
            .await
            .map_err(|e| anyhow::anyhow!("{e}"))?
            .into_iter()
            .map(|u| u.to_string())
            .filter(|id| {
                controlplane::project_db_path(&pool_cfg.data_dir, id)
                    .map(|p| p.exists())
                    .unwrap_or(false)
            })
            .collect()
    } else {
        anyhow::bail!("--project <UUID> is required when DATABASE_URL is not set");
    };

    let pool = Arc::new(ProjectStorePool::new(pool_cfg));

    for pid in project_ids {
        let ctx = pool.get_or_open_async(&pid).await?;
        // Until its old rows move, a project lacks scores that it has.
        while !ctx.trace_store.is_complete() {
            let (moving, config) = (Arc::clone(&ctx), pool.config().clone());
            tokio::task::spawn_blocking(move || moving.move_old_rows(&config, Duration::from_secs(60)))
                .await??;
        }
        let runner = runner_for_project(
            &ctx,
            Arc::clone(&matrix_provider),
            Arc::clone(&backend),
            &worker_cfg,
        );
        if let Some(trace_id) = cli.trace_id.as_deref() {
            let report = runner.evaluate_trace(trace_id).await?;
            println!(
                "project={pid} trace={trace_id} spans={} trajectory_score={:?} passed={:?}",
                report.span_evals.len(),
                report.trajectory.as_ref().and_then(|t| t.score),
                report.trajectory.as_ref().and_then(|t| t.passed),
            );
        } else {
            let report = runner.run_once().await?;
            if let Some(pg) = &controlplane {
                flush_scoring_charges(pg, &pid, &spend).await;
            }
            println!(
                "project={pid} spans_evaluated={} spans_finalized={} trajectories_finalized={}",
                report.spans_evaluated, report.spans_finalized, report.trajectories_finalized,
            );
        }
    }

    pool.shutdown_all().await;
    Ok(())
}

#[cfg(test)]
mod tests {
    use std::collections::BTreeMap;

    use evals::{ChoiceAnswer, ChoiceQuestion, DecisionError, EvalStore, StaticMatrixProvider};
    use serde_json::{Value, json};
    use trace_types::{SpanRecord, SpanUsage};

    use super::*;

    struct FakeDecisionBackend;

    impl DecisionBackend for FakeDecisionBackend {
        fn decide<'a>(
            &'a self,
            _project_id: &'a str,
            _workload: &'a str,
            _contract: &'a str,
            _state: &'a Value,
            _question: &'a ChoiceQuestion,
        ) -> BoxFuture<'a, Result<ChoiceAnswer, DecisionError>> {
            Box::pin(async {
                Ok(ChoiceAnswer {
                    kind: "choice".into(),
                    choice: "yes".into(),
                    probabilities: BTreeMap::from([
                        ("yes".into(), 0.9),
                        ("partial".into(), 0.1),
                        ("no".into(), 0.0),
                    ]),
                    confidence: 0.9,
                })
            })
        }

        fn explain<'a>(&'a self, _prompt: &'a str) -> BoxFuture<'a, Result<String, String>> {
            Box::pin(async { Ok("reason".into()) })
        }
    }

    #[tokio::test]
    async fn executes_evals_against_shared_otel_duckdb_and_emits_score_events() {
        let trace_store = Store::in_memory().unwrap();
        let eval_conn = trace_store.try_clone_connection().unwrap();
        let eval_store = EvalStore::from_shared_connection(eval_conn, 2).unwrap();

        let now_ms = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_millis() as i64;
        trace_store
            .insert_spans(vec![
                SpanRecord {
                    span_id: "root-span".into(),
                    trace_id: "trace-rust-eval".into(),
                    parent_span_id: None,
                    name: "agent.run".into(),
                    kind: 1,
                    start_time_ns: 1_000,
                    end_time_ns: 1_500_001_000,
                    duration_ns: 1_500_000_000,
                    status_code: 1,
                    status_message: String::new(),
                    service_name: "demo".into(),
                    resource_attrs: json!({}),
                    scope_name: String::new(),
                    scope_version: String::new(),
                    attributes: json!({
                        "overmind.span.type": "workflow",
                        "overmind.input": "Return JSON with status open",
                        "overmind.output": r#"{"status": "open"}"#,
                        "overmind.reference_trajectory": ["lookup_ticket"]
                    }),
                    events: json!([]),
                    links: json!([]),
                    usage: SpanUsage::default(),
                    received_at_ms: now_ms,
                },
                SpanRecord {
                    span_id: "tool-span".into(),
                    trace_id: "trace-rust-eval".into(),
                    parent_span_id: Some("root-span".into()),
                    name: "lookup_ticket".into(),
                    kind: 1,
                    start_time_ns: 2_000,
                    end_time_ns: 200_002_000,
                    duration_ns: 200_000_000,
                    status_code: 1,
                    status_message: String::new(),
                    service_name: "demo".into(),
                    resource_attrs: json!({}),
                    scope_name: String::new(),
                    scope_version: String::new(),
                    attributes: json!({
                        "overmind.span.type": "tool_call",
                        "overmind.arg.ticket_id": "42",
                        "overmind.output": r#"{"id": 42}"#
                    }),
                    events: json!([]),
                    links: json!([]),
                    usage: SpanUsage::default(),
                    received_at_ms: now_ms,
                },
            ])
            .unwrap();

        let reader = Arc::new(OtelTraceReader::new(trace_store.clone(), None));
        let matrix = Arc::new(StaticMatrixProvider::with_rows(vec![
            EvalMatrixRow::deterministic("proj-1", "output_is_valid_json"),
            EvalMatrixRow::deterministic("proj-1", "tool_selection"),
            EvalMatrixRow::llm("proj-1", "answers_request", "Returns the ticket status."),
        ]));
        let runner = EvalRunner::new(
            "proj-1",
            reader,
            eval_store.clone(),
            matrix,
            Arc::new(FakeDecisionBackend),
        );

        let report = runner.run_once().await.unwrap();
        assert_eq!(report.spans_finalized, 2);
        assert_eq!(report.trajectories_finalized, 1);

        let traj = eval_store
            .get_trajectory_eval("trace-rust-eval")
            .unwrap()
            .unwrap();
        assert_eq!(traj.passed, Some(true));
        assert!(traj.metrics.contains_key("outcome"));
        assert!(traj.metrics.contains_key("efficiency"));
        assert!(traj.metrics.contains_key("path_judge"));
        assert!(traj.metrics.contains_key("reference"));

        let events = trace_store
            .list_events(
                &otel::pb::ListEventsRequest {
                    trace_id: "trace-rust-eval".into(),
                    ..Default::default()
                },
                0,
                50,
            )
            .unwrap()
            .events;
        assert!(events.iter().any(|e| e.name == "overmind.score"));
    }

    #[tokio::test]
    async fn a_scored_span_is_read_again_only_after_it_changed() {
        let trace_store = Store::in_memory().unwrap();
        let eval_store =
            EvalStore::from_shared_connection(trace_store.try_clone_connection().unwrap(), 2)
                .unwrap();
        let span = |output: &str| SpanRecord {
            span_id: "s1".into(),
            trace_id: "t1".into(),
            parent_span_id: None,
            name: "llm".into(),
            kind: 1,
            start_time_ns: 1_000,
            end_time_ns: 2_000,
            duration_ns: 1_000,
            status_code: 1,
            status_message: String::new(),
            service_name: "demo".into(),
            resource_attrs: json!({}),
            scope_name: String::new(),
            scope_version: String::new(),
            attributes: json!({ "overmind.span.type": "llm", "overmind.output": output }),
            events: json!([]),
            links: json!([]),
            usage: SpanUsage::default(),
            received_at_ms: i64::MAX / 2,
        };
        let runner = EvalRunner::new(
            "proj-1",
            Arc::new(OtelTraceReader::new(trace_store.clone(), None)),
            eval_store,
            Arc::new(StaticMatrixProvider::with_rows(vec![
                EvalMatrixRow::deterministic("proj-1", "output_is_valid_json"),
            ])),
            Arc::new(FakeDecisionBackend),
        );
        let waiting = || trace_store.score_candidates(0, 10).unwrap().len();

        trace_store.insert_spans(vec![span("{}")]).unwrap();
        assert_eq!(waiting(), 1);
        assert_eq!(runner.run_once().await.unwrap().spans_finalized, 1);
        assert_eq!(waiting(), 0);

        // Sent again as it was: read once more, and not scored.
        trace_store.insert_spans(vec![span("{}")]).unwrap();
        assert_eq!(waiting(), 1);
        assert_eq!(runner.run_once().await.unwrap().spans_evaluated, 0);
        assert_eq!(waiting(), 0);

        trace_store.insert_spans(vec![span("{")]).unwrap();
        assert_eq!(runner.run_once().await.unwrap().spans_finalized, 1);
        assert_eq!(waiting(), 0);
    }
}
