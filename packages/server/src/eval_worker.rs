use std::{
    collections::{HashSet, VecDeque},
    time::{Duration, SystemTime, UNIX_EPOCH},
};

use otel::{IngestQueue, SpanEventRecord, SpanRecord, Store};
use serde::Deserialize;
use serde_json::{Value, json};

const OPENROUTER_URL: &str = "https://openrouter.ai/api/v1/chat/completions";
const DEFAULT_EVAL_MODEL: &str = "openai/gpt-5-mini";
const DEFAULT_EVAL_INTERVAL_SECS: u64 = 60;
const DEFAULT_EVAL_MAX_PER_TICK: usize = 2;
const INITIAL_DELAY_SECS: u64 = 10;
const REQUEST_TIMEOUT_SECS: u64 = 20;
const MAX_TRACKED_TRACES: usize = 10_000;
const MAX_TEXT_CHARS: usize = 1_000;
const MAX_REASON_CHARS: usize = 240;

pub struct EvalWorkerConfig {
    api_key: String,
    pub model: String,
    pub interval: Duration,
    pub max_per_tick: usize,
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

        let api_key = std::env::var("OPENROUTER_API_KEY")
            .ok()
            .filter(|v| !v.trim().is_empty())
            .or_else(|| {
                std::env::var("OVERMIND_OPENROUTER_API_KEY")
                    .ok()
                    .filter(|v| !v.trim().is_empty())
            })?;

        let model = std::env::var("EVALS_MODEL")
            .ok()
            .map(|v| v.trim().to_string())
            .filter(|v| !v.is_empty())
            .unwrap_or_else(|| DEFAULT_EVAL_MODEL.to_string());

        let interval_secs = std::env::var("EVALS_INTERVAL_SECS")
            .ok()
            .and_then(|v| v.trim().parse::<u64>().ok())
            .unwrap_or(DEFAULT_EVAL_INTERVAL_SECS)
            .max(5);

        let max_per_tick = std::env::var("EVALS_MAX_PER_TICK")
            .ok()
            .and_then(|v| v.trim().parse::<usize>().ok())
            .unwrap_or(DEFAULT_EVAL_MAX_PER_TICK)
            .clamp(1, 20);

        Some(Self {
            api_key,
            model,
            interval: Duration::from_secs(interval_secs),
            max_per_tick,
        })
    }
}

pub fn build_http_client() -> anyhow::Result<reqwest::Client> {
    reqwest::Client::builder()
        .timeout(Duration::from_secs(REQUEST_TIMEOUT_SECS))
        .build()
        .map_err(Into::into)
}

/// Runs a single bounded OpenRouter evaluation tick for one project store.
/// Never blocks ingest; records seen trace IDs before outbound requests so
/// transient provider errors cannot cause retry storms.
pub async fn tick_once(
    client: &reqwest::Client,
    store: &Store,
    ingest_queue: Option<&IngestQueue>,
    config: &EvalWorkerConfig,
    seen: &mut BoundedTraceSet,
) {
    run_tick(client, store, ingest_queue, config, seen).await;
}

/// Spawns a strictly async, non-blocking background OpenRouter evaluation task.
/// Never blocks `/v1/traces` ingest; exits cleanly if disabled or API key is unset.
pub fn spawn_eval_worker(
    store: Store,
    ingest_queue: Option<IngestQueue>,
) -> Option<tokio::task::JoinHandle<()>> {
    let Some(config) = EvalWorkerConfig::from_env() else {
        tracing::info!("async openrouter eval worker disabled (no API key or EVALS_ENABLED=0)");
        return None;
    };

    let client = match build_http_client() {
        Ok(c) => c,
        Err(error) => {
            tracing::error!(?error, "failed to build http client for eval worker");
            return None;
        }
    };

    tracing::info!(
        model = %config.model,
        interval_secs = config.interval.as_secs(),
        max_per_tick = config.max_per_tick,
        "starting async openrouter eval worker"
    );

    Some(tokio::spawn(async move {
        let mut seen = BoundedTraceSet::new(MAX_TRACKED_TRACES);
        tokio::time::sleep(Duration::from_secs(INITIAL_DELAY_SECS)).await;

        let mut ticker = tokio::time::interval(config.interval);
        ticker.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);

        loop {
            ticker.tick().await;
            tick_once(&client, &store, ingest_queue.as_ref(), &config, &mut seen).await;
        }
    }))
}

async fn run_tick(
    client: &reqwest::Client,
    store: &Store,
    ingest_queue: Option<&IngestQueue>,
    config: &EvalWorkerConfig,
    seen: &mut BoundedTraceSet,
) {
    let fetch_limit = config
        .max_per_tick
        .saturating_mul(4)
        .max(config.max_per_tick);
    let query_store = store.clone();
    let candidates =
        match tokio::task::spawn_blocking(move || query_store.recent_eval_candidates(fetch_limit))
            .await
        {
            Ok(Ok(spans)) => spans,
            Ok(Err(error)) => {
                tracing::warn!(?error, "eval worker candidate query failed");
                return;
            }
            Err(error) => {
                tracing::warn!(?error, "eval worker candidate query panicked");
                return;
            }
        };

    let mut evaluated = 0usize;
    for span in candidates {
        if evaluated >= config.max_per_tick {
            break;
        }
        if seen.contains(&span.trace_id) {
            continue;
        }
        let Some((input, output)) = extract_input_output(&span) else {
            continue;
        };

        // Mark before the outbound call so transient errors cannot cause retry loops or overspend.
        seen.insert(span.trace_id.clone());
        evaluated += 1;

        match evaluate_span(client, config, &input, &output).await {
            Ok(verdict) => {
                let ts_ms = now_ms();
                let event = SpanEventRecord {
                    trace_id: span.trace_id.clone(),
                    span_id: span.span_id.clone(),
                    span_name: span.name.clone(),
                    service_name: span.service_name.clone(),
                    name: "overmind.score".to_string(),
                    time_ns: ts_ms * 1_000_000,
                    attributes: json!({
                        "score.name": "auto_quality",
                        "score.value": verdict.score,
                        "score.reason": verdict.reason,
                        "score.model": config.model,
                    }),
                    received_at_ms: ts_ms,
                };

                if let Some(queue) = ingest_queue {
                    if let Err(err) = queue.try_enqueue_events(vec![event]) {
                        tracing::warn!(
                            trace_id = %span.trace_id,
                            error = %err,
                            "eval worker dropped score event (ingest queue full)"
                        );
                    } else {
                        tracing::info!(
                            trace_id = %span.trace_id,
                            score = verdict.score,
                            model = %config.model,
                            "enqueued async auto_quality score"
                        );
                    }
                } else {
                    let write_store = store.clone();
                    match tokio::task::spawn_blocking(move || {
                        write_store.insert_span_events(vec![event])
                    })
                    .await
                    {
                        Ok(Ok(_)) => {
                            tracing::info!(
                                trace_id = %span.trace_id,
                                score = verdict.score,
                                model = %config.model,
                                "stored async auto_quality score"
                            );
                        }
                        Ok(Err(error)) => {
                            tracing::warn!(?error, trace_id = %span.trace_id, "storing eval score failed");
                        }
                        Err(error) => {
                            tracing::warn!(?error, trace_id = %span.trace_id, "storing eval score panicked");
                        }
                    }
                }
            }
            Err(error) => {
                tracing::warn!(
                    trace_id = %span.trace_id,
                    error = %error,
                    "openrouter eval request failed"
                );
            }
        }
    }
}

#[derive(Debug, Deserialize)]
struct OpenRouterResponse {
    choices: Vec<OpenRouterChoice>,
}

#[derive(Debug, Deserialize)]
struct OpenRouterChoice {
    message: OpenRouterMessage,
}

#[derive(Debug, Deserialize)]
struct OpenRouterMessage {
    content: Option<String>,
}

#[derive(Debug, Deserialize)]
struct EvalVerdict {
    score: f64,
    reason: String,
}

async fn evaluate_span(
    client: &reqwest::Client,
    config: &EvalWorkerConfig,
    input: &str,
    output: &str,
) -> Result<EvalVerdict, String> {
    let payload = json!({
        "model": config.model,
        "response_format": { "type": "json_object" },
        "reasoning": { "effort": "low" },
        "max_tokens": 1024,
        "messages": [
            {
                "role": "system",
                "content": "You are a strict trace quality evaluator. Return ONLY valid JSON: {\"score\": <number from 0.0 to 1.0>, \"reason\": \"<concise 1-sentence reason>\"}."
            },
            {
                "role": "user",
                "content": format!("Input:\n{input}\n\nOutput:\n{output}")
            }
        ]
    });

    let response = client
        .post(OPENROUTER_URL)
        .bearer_auth(&config.api_key)
        .header("HTTP-Referer", "https://overmind.dev")
        .header("X-Title", "Overmind OTel Eval Worker")
        .json(&payload)
        .send()
        .await
        .map_err(|e| format!("http error: {e}"))?;

    let status = response.status();
    if !status.is_success() {
        let body = response.text().await.unwrap_or_default();
        return Err(format!(
            "openrouter status {status}: {}",
            truncate(&body, 200)
        ));
    }

    let parsed: OpenRouterResponse = response
        .json()
        .await
        .map_err(|e| format!("invalid openrouter json: {e}"))?;

    let content = parsed
        .choices
        .into_iter()
        .next()
        .and_then(|c| c.message.content)
        .filter(|s| !s.trim().is_empty())
        .ok_or_else(|| "missing completion content".to_string())?;

    parse_verdict(&content)
}

fn parse_verdict(raw: &str) -> Result<EvalVerdict, String> {
    let trimmed = raw.trim();
    let stripped = trimmed
        .strip_prefix("```json")
        .or_else(|| trimmed.strip_prefix("```"))
        .and_then(|s| s.strip_suffix("```"))
        .map(str::trim)
        .unwrap_or(trimmed);

    let mut verdict: EvalVerdict =
        serde_json::from_str(stripped).map_err(|e| format!("invalid verdict json: {e}"))?;
    if !verdict.score.is_finite() {
        return Err("non-finite score".to_string());
    }
    verdict.score = verdict.score.clamp(0.0, 1.0);
    verdict.reason = truncate(verdict.reason.trim(), MAX_REASON_CHARS);
    Ok(verdict)
}

fn extract_input_output(span: &SpanRecord) -> Option<(String, String)> {
    let attrs = span.attributes.as_object()?;
    let input = attrs
        .get("overmind.input")
        .or_else(|| attrs.get("gen_ai.input.messages"))
        .and_then(value_to_text)?;
    let output = attrs
        .get("overmind.output")
        .or_else(|| attrs.get("gen_ai.output.messages"))
        .and_then(value_to_text)?;
    Some((
        truncate(&input, MAX_TEXT_CHARS),
        truncate(&output, MAX_TEXT_CHARS),
    ))
}

fn value_to_text(value: &Value) -> Option<String> {
    match value {
        Value::Null => None,
        Value::String(s) => {
            let trimmed = s.trim();
            (!trimmed.is_empty()).then(|| trimmed.to_string())
        }
        other => {
            let text = other.to_string();
            (!text.is_empty() && text != "[]" && text != "{}").then_some(text)
        }
    }
}

fn truncate(s: &str, max_chars: usize) -> String {
    let mut chars = s.chars();
    let truncated: String = chars.by_ref().take(max_chars).collect();
    if chars.next().is_some() {
        format!("{truncated}...")
    } else {
        truncated
    }
}

pub struct BoundedTraceSet {
    cap: usize,
    set: HashSet<String>,
    order: VecDeque<String>,
}

impl Default for BoundedTraceSet {
    fn default() -> Self {
        Self::new(MAX_TRACKED_TRACES)
    }
}

impl BoundedTraceSet {
    pub fn new(cap: usize) -> Self {
        Self {
            cap: cap.max(1),
            set: HashSet::new(),
            order: VecDeque::new(),
        }
    }

    fn contains(&self, trace_id: &str) -> bool {
        self.set.contains(trace_id)
    }

    fn insert(&mut self, trace_id: String) {
        if self.set.contains(&trace_id) {
            return;
        }
        if self.order.len() >= self.cap
            && let Some(oldest) = self.order.pop_front()
        {
            self.set.remove(&oldest);
        }
        self.set.insert(trace_id.clone());
        self.order.push_back(trace_id);
    }
}

fn now_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or_default()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_plain_and_fenced_verdict_json() {
        let v1 = parse_verdict(r#"{"score": 0.87, "reason": "Clear answer."}"#).unwrap();
        assert!((v1.score - 0.87).abs() < 1e-9);
        assert_eq!(v1.reason, "Clear answer.");

        let v2 = parse_verdict("```json\n{\"score\": 1.5, \"reason\": \"Clamped.\"}\n```").unwrap();
        assert_eq!(v2.score, 1.0);
        assert_eq!(v2.reason, "Clamped.");
    }

    #[test]
    fn bounded_trace_set_evicts_oldest() {
        let mut s = BoundedTraceSet::new(2);
        s.insert("t1".into());
        s.insert("t2".into());
        assert!(s.contains("t1"));
        assert!(s.contains("t2"));
        s.insert("t3".into());
        assert!(!s.contains("t1"));
        assert!(s.contains("t2"));
        assert!(s.contains("t3"));
    }
}
