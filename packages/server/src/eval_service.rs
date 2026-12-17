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
use evals::{
    DecisionError, EvalMatrixRow, EvalRowType, JudgeOption, OpenRouterJevClient, Output,
    SpanEvalState, SpendQueue, output::RETRY_DELAY, score_output,
};
use tokio::sync::watch;

use crate::{
    MAX_BODY_BYTES,
    pb::{
        Criterion, CriterionScore, EvalService, ProviderCharge, ScoreOutputRequest,
        ScoreOutputResponse,
    },
};

/// Shorter than the 60 seconds after which a load balancer drops a silent request.
const ANSWER_WITHIN: Duration = Duration::from_secs(45);
/// How long a result waits for a caller that lost its connection.
const KEEP_RESULT: Duration = Duration::from_secs(15 * 60);

/// The project a service token was authorized for.
#[derive(Debug, Clone)]
pub struct ScoringProject(pub String);

type Scoring = watch::Receiver<Option<ScoreOutputResponse>>;

/// Scoring runs apart from the request that asked for it, so a dropped connection loses neither
/// the score nor what its judges cost.
#[derive(Clone)]
pub struct EvalServer {
    judges: Arc<OpenRouterJevClient>,
    scorings: Arc<Mutex<HashMap<(String, Vec<u8>), (Instant, Scoring)>>>,
}

impl EvalServer {
    pub fn router(judges: Arc<OpenRouterJevClient>) -> Router {
        let limits = Limits::default()
            .with_max_request_body_size(MAX_BODY_BYTES)
            .with_max_message_size(MAX_BODY_BYTES);
        let service = connectrpc::Router::new()
            .add_service(Arc::new(Self {
                judges,
                scorings: Arc::default(),
            }))
            .into_axum_service()
            .with_limits(limits);
        Router::new()
            .fallback_service(service)
            .layer(DefaultBodyLimit::max(MAX_BODY_BYTES))
    }

    fn join(&self, project_id: String, request: ScoreOutputRequest) -> Scoring {
        let key = (project_id.clone(), request.encode_to_vec());
        let mut scorings = self.scorings.lock().unwrap_or_else(|p| p.into_inner());
        scorings.retain(|_, (started, scoring)| {
            started.elapsed() < KEEP_RESULT || scoring.borrow().is_none()
        });
        if let Some((_, running)) = scorings.get(&key) {
            return running.clone();
        }
        let (finished, scoring) = watch::channel(None);
        scorings.insert(key.clone(), (Instant::now(), scoring.clone()));
        let server = self.clone();
        tokio::spawn(async move {
            let response = server.score(&project_id, request).await;
            if !response.error.is_empty() {
                // A failed scoring starts again when it is asked for again.
                server
                    .scorings
                    .lock()
                    .unwrap_or_else(|p| p.into_inner())
                    .remove(&key);
            }
            let _ = finished.send(Some(response));
        });
        scoring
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
        let Some(ScoringProject(project_id)) = ctx.extensions().get().cloned() else {
            return Err(ConnectError::new(
                ErrorCode::PermissionDenied,
                "service token required",
            ));
        };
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
        let mut scoring = self.join(project_id, request);
        let finished = tokio::time::timeout(ANSWER_WITHIN, scoring.wait_for(Option::is_some)).await;
        match finished {
            Ok(Ok(result)) => Response::ok(result.clone().unwrap_or_default()),
            Ok(Err(_)) => Err(ConnectError::new(ErrorCode::Internal, "scoring stopped")),
            Err(_) => Err(ConnectError::new(
                ErrorCode::Unavailable,
                "scoring is still running",
            )),
        }
    }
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
