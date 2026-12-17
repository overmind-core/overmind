use std::{
    collections::HashMap,
    sync::{Arc, Mutex},
    time::{Duration, Instant},
};

use axum::{Router, extract::DefaultBodyLimit};
use buffa::Message;
use connectrpc::{
    ConnectError, ErrorCode, Limits, RequestContext, Response, ServiceRequest, ServiceResult,
};
use controlplane::{PgSignalEventRow, normalize_uuid};
use evals::{
    DecisionError, EvalMatrixRow, EvalRowType, JudgeOption, OpenRouterJevClient, Output, PastEval,
    SpanEvalState, SpendQueue, output::RETRY_DELAY, score_output,
};
use sha2::{Digest, Sha256};
use tokio::sync::watch;

use crate::{
    MAX_BODY_BYTES, ProjectStorePool,
    backfill::{blocking, import_signal_events},
    pb::{
        Criterion, CriterionScore, EvalService, ImportHistoryRequest, ImportHistoryResponse,
        ProviderCharge, ScoreOutputRequest, ScoreOutputResponse,
    },
    service::from_struct,
};

/// Shorter than the 60 seconds after which a load balancer drops a silent request.
const ANSWER_WITHIN: Duration = Duration::from_secs(45);
/// How long a result waits for a caller that lost its connection.
const KEEP_RESULT: Duration = Duration::from_secs(15 * 60);

/// The project a service token was authorized for.
#[derive(Debug, Clone)]
pub struct ScoringProject(pub String);

/// The project, and the SHA-256 of the request.
type ScoringKey = (String, [u8; 32]);
type Scoring = watch::Receiver<Option<(Instant, ScoreOutputResponse)>>;

/// Scoring runs apart from the request that asked for it, so a dropped connection loses neither
/// the score nor what its judges cost.
#[derive(Clone)]
pub struct EvalServer {
    judges: Arc<OpenRouterJevClient>,
    pool: Arc<ProjectStorePool>,
    scorings: Arc<Mutex<HashMap<ScoringKey, Scoring>>>,
}

impl EvalServer {
    pub fn router(judges: Arc<OpenRouterJevClient>, pool: Arc<ProjectStorePool>) -> Router {
        let limits = Limits::default()
            .with_max_request_body_size(MAX_BODY_BYTES)
            .with_max_message_size(MAX_BODY_BYTES);
        let service = connectrpc::Router::new()
            .add_service(Arc::new(Self {
                judges,
                pool,
                scorings: Arc::default(),
            }))
            .into_axum_service()
            .with_limits(limits);
        Router::new()
            .fallback_service(service)
            .layer(DefaultBodyLimit::max(MAX_BODY_BYTES))
    }

    fn join(&self, key: ScoringKey, request: ScoreOutputRequest) -> Scoring {
        let mut scorings = self.scorings.lock().unwrap_or_else(|p| p.into_inner());
        if let Some(known) = scorings.get(&key) {
            return known.clone();
        }
        scorings.retain(|_, scoring| {
            let result = scoring.borrow();
            result
                .as_ref()
                .is_none_or(|(finished, _)| finished.elapsed() < KEEP_RESULT)
        });
        let (finished, scoring) = watch::channel(None);
        let project_id = key.0.clone();
        scorings.insert(key, scoring.clone());
        let server = self.clone();
        tokio::spawn(async move {
            let response = server.score(&project_id, request).await;
            let _ = finished.send(Some((Instant::now(), response)));
        });
        scoring
    }

    /// A failed scoring starts again when it is asked for again, once a caller has its charges.
    fn forget(&self, key: &ScoringKey, failed: &Scoring) {
        let mut scorings = self.scorings.lock().unwrap_or_else(|p| p.into_inner());
        if scorings
            .get(key)
            .is_some_and(|kept| kept.same_channel(failed))
        {
            scorings.remove(key);
        }
    }

    async fn score(&self, project_id: &str, request: ScoreOutputRequest) -> ScoreOutputResponse {
        let judges = self
            .judges
            .with_judges(&request.decision_model, request.explanation_models.clone());
        let criteria: Vec<EvalMatrixRow> = request
            .criteria
            .iter()
            .filter_map(|criterion| matrix_row(project_id, criterion))
            .collect();
        let output = Output {
            project_id,
            row_id: &request.row_id,
            intent: &request.intent,
            input: &request.input,
            output: &request.output,
            expected: &request.expected,
        };
        let result = score_output(&judges, output, &criteria, RETRY_DELAY).await;
        response(result, &judges.spend_queue())
    }
}

#[allow(refining_impl_trait)]
impl EvalService for EvalServer {
    async fn score_output(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, ScoreOutputRequest>,
    ) -> ServiceResult<ScoreOutputResponse> {
        let project_id = authorized_project(&ctx)?;
        let request = request.to_owned_message();
        if let Some(unknown) = request
            .criteria
            .iter()
            .find(|criterion| EvalRowType::parse(&criterion.r#type).is_none())
        {
            return Err(ConnectError::new(
                ErrorCode::InvalidArgument,
                format!("unknown criterion type: {}", unknown.r#type),
            ));
        }
        let key = (project_id, Sha256::digest(request.encode_to_vec()).into());
        let mut scoring = self.join(key.clone(), request);
        let finished = tokio::time::timeout(ANSWER_WITHIN, scoring.wait_for(Option::is_some))
            .await
            .map(|result| result.map(|result| result.clone().map(|(_, response)| response)));
        match finished {
            Ok(Ok(Some(response))) => {
                if !response.error.is_empty() {
                    self.forget(&key, &scoring);
                }
                Response::ok(response)
            }
            Ok(_) => {
                self.forget(&key, &scoring);
                Err(ConnectError::new(ErrorCode::Internal, "scoring stopped"))
            }
            Err(_) => Err(ConnectError::new(
                ErrorCode::Unavailable,
                "scoring is still running",
            )),
        }
    }

    async fn import_history(
        &self,
        ctx: RequestContext,
        request: ServiceRequest<'_, ImportHistoryRequest>,
    ) -> ServiceResult<ImportHistoryResponse> {
        let project_id = authorized_project(&ctx)?;
        let request = request.to_owned_message();
        let past: Vec<PastEval> = request
            .evaluations
            .into_iter()
            .map(|past| PastEval {
                span_id: past.span_id,
                trace_id: past.trace_id,
                evaluation: from_struct(past.evaluation.into_option().unwrap_or_default()),
                at_ms: past.scored_at_ms,
            })
            .collect();
        let mut events = Vec::with_capacity(request.signal_events.len());
        for event in request.signal_events {
            events.push(PgSignalEventRow {
                id: normalize_uuid(&event.id)
                    .map_err(|e| ConnectError::new(ErrorCode::InvalidArgument, e.to_string()))?,
                signal_type: event.signal_type,
                trace_id: event.trace_id,
                message: event.message,
                details: from_struct(event.details.into_option().unwrap_or_default()),
                dedupe_key: event.dedupe_key,
                occurred_at_ms: event.occurred_at_ms,
                seen_at_ms: event.seen_at_ms,
                conversation_id: Some(event.conversation_id).filter(|id| !id.is_empty()),
            });
        }
        let failed =
            |error: anyhow::Error| ConnectError::new(ErrorCode::Internal, error.to_string());
        let project = self
            .pool
            .get_or_open_async(&project_id)
            .await
            .map_err(failed)?;
        let imported = blocking(move || {
            let evaluations = project.eval_store.import_past(&past)?;
            let signal_events = import_signal_events(&project, events)?;
            Ok(ImportHistoryResponse {
                evaluations: evaluations as i64,
                signal_events: signal_events as i64,
                ..Default::default()
            })
        })
        .await
        .map_err(failed)?;
        Response::ok(imported)
    }
}

fn authorized_project(ctx: &RequestContext) -> Result<String, ConnectError> {
    let project: Option<&ScoringProject> = ctx.extensions().get();
    project
        .map(|project| project.0.clone())
        .ok_or_else(|| ConnectError::new(ErrorCode::PermissionDenied, "service token required"))
}

/// Every criterion sent applies to the output, whatever the span its row names.
fn matrix_row(project_id: &str, criterion: &Criterion) -> Option<EvalMatrixRow> {
    let options: Vec<JudgeOption> = criterion
        .options
        .iter()
        .map(|option| JudgeOption {
            label: option.label.clone(),
            score: option.score,
        })
        .collect();
    Some(EvalMatrixRow {
        id: None,
        project_id: project_id.to_string(),
        capability_id: None,
        name: criterion.name.clone(),
        row_type: EvalRowType::parse(&criterion.r#type)?,
        source: criterion.source.clone(),
        span_type: String::new(),
        span_name: String::new(),
        enabled: true,
        judge_options: (!options.is_empty()).then_some(options),
    })
}

fn response(
    result: Result<SpanEvalState, DecisionError>,
    spend: &SpendQueue,
) -> ScoreOutputResponse {
    let charges = std::mem::take(&mut *spend.lock().unwrap_or_else(|p| p.into_inner()))
        .into_iter()
        .map(|charge| ProviderCharge {
            generation_id: charge.provider_ref,
            model: charge.model,
            usd: charge.usd,
            prompt_tokens: charge.prompt_tokens,
            completion_tokens: charge.completion_tokens,
            ..Default::default()
        })
        .collect();
    match result {
        Ok(state) => ScoreOutputResponse {
            score: state.score,
            intent: state.intent,
            criteria: state
                .metrics
                .into_iter()
                .map(|(name, metric)| CriterionScore {
                    name,
                    r#type: metric.row_type,
                    expectation: metric.expectation,
                    score: metric.score,
                    verdict: metric.verdict,
                    reason: metric.reason,
                    error: metric.error,
                    ..Default::default()
                })
                .collect(),
            charges,
            ..Default::default()
        },
        Err(error) => ScoreOutputResponse {
            error: error.reason,
            charges,
            ..Default::default()
        },
    }
}
