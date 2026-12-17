//! Scores one generated or recorded output of an evaluation run.

use std::{collections::HashMap, time::Duration};

use serde_json::{Map, Value};
use trace_types::{SpanRecord, SpanUsage};

use crate::{
    jev::{DecisionBackend, DecisionError},
    model::{EvalMatrixRow, MAX_ATTEMPTS, SpanEvalState},
    processor::{SpanEvalOptions, evaluate_span},
};

pub const RETRY_DELAY: Duration = Duration::from_secs(5);
/// The name a check's script reads from `span.name`.
const SPAN_NAME: &str = "dataset_row";

pub struct Output<'a> {
    pub project_id: &'a str,
    pub row_id: &'a str,
    /// Used when the output declares no intent of its own.
    pub intent: &'a str,
    pub input: &'a str,
    pub output: &'a str,
    pub expected: &'a str,
}

impl Output<'_> {
    /// The output as the one span of its own trace, so every check reads it like a live answer.
    fn span(&self) -> SpanRecord {
        let attributes: Map<String, Value> = [
            ("input", self.input),
            ("output", self.output),
            ("expected", self.expected),
        ]
        .into_iter()
        .filter(|(_, text)| !text.is_empty())
        .map(|(key, text)| (key.to_string(), Value::from(text)))
        .collect();
        SpanRecord {
            span_id: self.row_id.to_string(),
            trace_id: self.row_id.to_string(),
            parent_span_id: None,
            name: SPAN_NAME.to_string(),
            kind: 1,
            start_time_ns: 0,
            end_time_ns: 0,
            duration_ns: 0,
            status_code: 0,
            status_message: String::new(),
            service_name: String::new(),
            resource_attrs: Value::Object(Map::new()),
            scope_name: String::new(),
            scope_version: String::new(),
            attributes: Value::Object(attributes),
            events: Value::Array(Vec::new()),
            links: Value::Array(Vec::new()),
            usage: SpanUsage::default(),
            received_at_ms: 0,
        }
    }
}

/// Every criterion applies. A judge that stays unreachable for `MAX_ATTEMPTS` is the error; the
/// criteria already scored are not judged again between attempts.
pub async fn score_output(
    backend: &dyn DecisionBackend,
    output: Output<'_>,
    criteria: &[EvalMatrixRow],
    retry_delay: Duration,
) -> Result<SpanEvalState, DecisionError> {
    let span = output.span();
    let trace = HashMap::from([(span.span_id.clone(), span.clone())]);
    let mut state = None;
    let mut attempt = 1;
    loop {
        let options = SpanEvalOptions {
            project_id: output.project_id,
            fallback_intent: output.intent,
            judge: true,
            last_attempt: false,
        };
        match evaluate_span(backend, &span, criteria, &trace, state, options).await {
            Ok(done) => return Ok(done),
            Err((_, error)) if attempt == MAX_ATTEMPTS => return Err(error),
            Err((partial, _)) => state = Some(partial),
        }
        tokio::time::sleep(retry_delay * 2u32.pow(attempt - 1)).await;
        attempt += 1;
    }
}

#[cfg(test)]
mod tests {
    use std::{
        collections::BTreeMap,
        sync::atomic::{AtomicU32, Ordering},
    };

    use super::*;
    use crate::jev::{BoxFuture, ChoiceAnswer, ChoiceQuestion};

    struct FlakyJudge {
        failures: u32,
        calls: AtomicU32,
    }

    impl DecisionBackend for FlakyJudge {
        fn decide<'a>(
            &'a self,
            _project_id: &'a str,
            _workload: &'a str,
            _contract: &'a str,
            state: &'a Value,
            question: &'a ChoiceQuestion,
        ) -> BoxFuture<'a, Result<ChoiceAnswer, DecisionError>> {
            let call = self.calls.fetch_add(1, Ordering::SeqCst);
            Box::pin(async move {
                if call < self.failures {
                    return Err(DecisionError::retryable("provider_timeout"));
                }
                assert_eq!(state["intent"], "Question?");
                assert_eq!(state["reference"], "42");
                let best = question.criteria[0].0.clone();
                Ok(ChoiceAnswer {
                    kind: "choice".into(),
                    probabilities: question
                        .criteria
                        .iter()
                        .map(|(label, _)| (label.clone(), f64::from(u8::from(*label == best))))
                        .collect::<BTreeMap<_, _>>(),
                    choice: best,
                    confidence: 1.0,
                })
            })
        }

        fn explain<'a>(&'a self, _prompt: &'a str) -> BoxFuture<'a, Result<String, String>> {
            Box::pin(async { Ok("because".into()) })
        }
    }

    async fn score(failures: u32) -> (Result<SpanEvalState, DecisionError>, u32) {
        let judge = FlakyJudge {
            failures,
            calls: AtomicU32::new(0),
        };
        let mut scaled = EvalMatrixRow::llm("p1", "depth", "Explains the answer.");
        scaled.judge_options = Some(vec![
            crate::JudgeOption {
                label: "shallow".into(),
                score: 0.2,
            },
            crate::JudgeOption {
                label: "deep".into(),
                score: 1.0,
            },
        ]);
        let mut named = EvalMatrixRow::deterministic("p1", "expected matches");
        named.source =
            "def evaluate(span):\n    return span.output == span.expected, span.name".into();
        let output = Output {
            project_id: "p1",
            row_id: "0000000000000007",
            intent: "fallback",
            input: "Question?",
            output: "42",
            expected: "42",
        };
        let result = score_output(&judge, output, &[scaled, named], Duration::ZERO).await;
        (result, judge.calls.load(Ordering::SeqCst))
    }

    #[tokio::test]
    async fn scores_every_criterion_and_survives_a_short_outage() {
        let (state, calls) = score(2).await;
        let state = state.unwrap();
        assert_eq!(calls, 3);
        assert_eq!(state.metrics["depth"].score, Some(0.2));
        assert_eq!(state.metrics["depth"].reason, "because");
        assert_eq!(state.metrics["expected matches"].score, Some(1.0));
        assert_eq!(state.metrics["expected matches"].reason, "dataset_row");
        assert!((state.score.unwrap() - 0.6).abs() < 1e-9);

        let (failed, calls) = score(u32::MAX).await;
        assert_eq!(
            (failed.unwrap_err().reason.as_str(), calls),
            ("provider_timeout", 3)
        );
    }
}
