use std::{
    iter,
    pin::pin,
    sync::Arc,
    time::{Duration, Instant},
};

use axum::{Router, extract::DefaultBodyLimit};
use buffa::Message;
use connectrpc::{
    ConnectError, ErrorCode, Limits, RequestContext, Response, ServiceRequest, ServiceResult,
};
use controlplane::{Asked, Claim, WorkKind, WorkQueue, signals::without_nul};
use evals::{
    DecisionError, EvalMatrixRow, EvalRowType, JudgeOption, OpenRouterJevClient, Output,
    SpanEvalState, SpendQueue, output::RETRY_DELAY, score_output,
};
use otel::{
    pb::{
        Criterion, CriterionScore, EvalService, ProviderCharge, ScoreOutputRequest,
        ScoreOutputResponse,
    },
    service::project,
};
use sha2::{Digest, Sha256};
use sqlx::PgPool;

use crate::{MAX_BODY_BYTES, scorer::insist};

/// Shorter than the 60 seconds after which a load balancer drops a silent request.
const ANSWER_WITHIN: Duration = Duration::from_secs(45);
/// How long a result waits for a caller that lost its connection.
const KEEP_RESULT: Duration = Duration::from_secs(15 * 60);
/// Another collector scores an output this long after the one that was at it died.
const HOLD: Duration = Duration::from_secs(60);
/// How often a request looks for the result of another one.
const LOOK: Duration = Duration::from_millis(250);

/// Scoring runs apart from the request that asked for it, so a dropped connection loses neither
/// the score nor what its judges cost. Any collector finds the result in the queue of work.
#[derive(Clone)]
pub struct EvalServer {
    judges: Arc<OpenRouterJevClient>,
    outputs: WorkQueue,
}

impl EvalServer {
    pub fn router(judges: Arc<OpenRouterJevClient>, pool: PgPool) -> Router {
        let limits = Limits::default()
            .with_max_request_body_size(MAX_BODY_BYTES)
            .with_max_message_size(MAX_BODY_BYTES);
        let outputs = WorkQueue::new(pool, WorkKind::Output);
        let service = connectrpc::Router::new()
            .add_service(Arc::new(Self { judges, outputs }))
            .into_axum_service()
            .with_limits(limits);
        Router::new()
            .fallback_service(service)
            .layer(DefaultBodyLimit::max(MAX_BODY_BYTES))
    }

    /// Scores an output and leaves the result to whoever asks for it.
    async fn run(self, claim: Claim, request: ScoreOutputRequest) {
        let project_id = claim.project.to_string();
        let mut scoring = pin!(self.score(&project_id, request));
        let response = loop {
            tokio::select! {
                response = &mut scoring => break response,
                () = tokio::time::sleep(HOLD / 3) => {
                    if let Err(error) = self.outputs.keep(iter::once(&claim), HOLD).await {
                        tracing::warn!(?error, "the scoring of an output could not be held");
                    }
                }
            }
        };
        let result = without_nul(serde_json::json!(response));
        let left = insist(|| async {
            let kept = self.outputs.later(&claim, KEEP_RESULT, 0, &result).await?;
            anyhow::ensure!(kept, "another request took the work over");
            Ok(())
        });
        if let Err(error) = left.await {
            tracing::error!(project_id, ?error, "the charges of a scored output were lost");
        }
    }

    async fn score(&self, project_id: &str, request: ScoreOutputRequest) -> ScoreOutputResponse {
        let judges = self
            .judges
            .with_judges(&request.decision_model, request.explanation_models.clone());
        let criteria: Vec<_> = request.criteria.iter().filter_map(matrix_row).collect();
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
        let project_id = project(&ctx)?;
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
        let hash = Sha256::digest(request.encode_to_vec());
        let key: String = hash.iter().map(|byte| format!("{byte:02x}")).collect();
        let began = Instant::now();
        let scored = loop {
            let left = ANSWER_WITHIN.saturating_sub(began.elapsed());
            if left.is_zero() {
                return Err(unavailable("scoring is still running"));
            }
            let asked = self.outputs.ask(project_id, &key, HOLD).await;
            match asked.map_err(|error| unavailable(&error.to_string()))? {
                Asked::Mine(claim) => {
                    let run = tokio::spawn(self.clone().run(claim, request.clone()));
                    let _ = tokio::time::timeout(left, run).await;
                }
                Asked::Running => tokio::time::sleep(LOOK).await,
                Asked::Done(scored) => break scored,
            }
        };
        let response: ScoreOutputResponse = serde_json::from_value(scored.state.clone())
            .map_err(|error| ConnectError::new(ErrorCode::Internal, error.to_string()))?;
        if !response.error.is_empty() {
            // It starts again when it is asked for again, because this caller has its charges.
            if let Err(error) = self.outputs.done(iter::once(&scored)).await {
                tracing::warn!(?error, "a failed scoring stays for some minutes");
            }
        }
        Response::ok(response)
    }
}

fn unavailable(reason: &str) -> ConnectError {
    ConnectError::new(ErrorCode::Unavailable, reason)
}

/// Every criterion sent applies to the output, whatever the span its row names.
fn matrix_row(criterion: &Criterion) -> Option<EvalMatrixRow> {
    let options: Vec<JudgeOption> = criterion
        .options
        .iter()
        .map(|option| JudgeOption {
            label: option.label.clone(),
            score: option.score,
        })
        .collect();
    Some(EvalMatrixRow {
        capability_id: None,
        name: criterion.name.clone(),
        row_type: EvalRowType::parse(&criterion.r#type)?,
        source: criterion.source.clone(),
        span_type: String::new(),
        span_name: String::new(),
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
