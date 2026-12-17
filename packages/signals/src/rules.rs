use std::collections::{BTreeMap, HashSet};

use serde_json::{Value, json};
use trace_types::{
    SpanRecord, UsageTotals,
    semconv::{
        ERROR_TYPE, GEN_AI_INPUT_MESSAGES, GEN_AI_OPERATION_NAME, GEN_AI_OUTPUT_MESSAGES,
        GEN_AI_REQUEST_MODEL, GEN_AI_RESPONSE_FINISH_REASONS, GEN_AI_RESPONSE_MODEL,
        GEN_AI_TOOL_CALL_ARGUMENTS, GEN_AI_TOOL_CALL_RESULT, GEN_AI_TOOL_NAME,
        GEN_AI_USAGE_INPUT_TOKENS, GEN_AI_USAGE_OUTPUT_TOKENS, OVERMIND_EXPECTATIONS,
        OVERMIND_FEEDBACK_PREFIX, OVERMIND_INPUT, OVERMIND_OUTPUT, OVERMIND_SCORE_PREFIX,
        OVERMIND_SPAN_TYPE,
    },
};

use crate::model::{
    MAX_EVIDENCE_ITEMS, MAX_EXCERPT_CHARS, RecommendedAction, SignalCatalogItem, SignalDetails,
    SignalEvidence, SignalSeverity, clip_and_redact, find_secret_matches,
};

/// What every signal says about the spans it was found in.
#[derive(Debug, Default)]
pub struct GroupFacts {
    /// The conversation or the trace, as `trace_types::group_key` names it.
    pub key: String,
    pub spans: usize,
    pub trace_ids: Vec<String>,
    seen_traces: HashSet<String>,
    latest_start_ms: i64,
    latest_received_ms: i64,
}

impl GroupFacts {
    pub fn new(key: String) -> Self {
        Self {
            key,
            ..Self::default()
        }
    }

    pub fn see(&mut self, span: &SpanRecord) {
        self.spans += 1;
        if self.seen_traces.insert(span.trace_id.clone()) {
            self.trace_ids.push(span.trace_id.clone());
        }
        self.latest_start_ms = self.latest_start_ms.max(span.start_time_ns / 1_000_000);
        self.latest_received_ms = self.latest_received_ms.max(span.received_at_ms);
    }

    pub fn occurred_at_ms(&self) -> i64 {
        if self.latest_start_ms > 0 {
            self.latest_start_ms
        } else {
            self.latest_received_ms
        }
    }
}

pub struct RuleHit {
    pub message: String,
    pub details: SignalDetails,
}

/// Looks for one signal in one group. It sees the spans one at a time in order of start time and
/// keeps counts, IDs and a few excerpts, never a span, so a group can have any length.
pub trait Detector {
    fn see(&mut self, span: &SpanRecord);
    fn finish(self: Box<Self>, group: &GroupFacts) -> Option<RuleHit>;
}

pub struct SignalRule {
    pub item: SignalCatalogItem,
    pub start: fn(&Value) -> Box<dyn Detector>,
}

pub fn builtin_rules() -> Vec<SignalRule> {
    vec![
        builtin(
            "errors",
            "Span errors",
            "Fires when any span finishes with ERROR status or sets error.type.",
            "reliability",
            SignalSeverity::High,
            json!({}),
            "Inspect failing spans, exception messages, and upstream tool or model errors.",
            |_| Box::new(Errors::default()),
        ),
        builtin(
            "tool_errors",
            "Tool execution errors",
            "Fires when a tool span finishes with ERROR status or sets error.type.",
            "reliability",
            SignalSeverity::High,
            json!({}),
            "Validate tool schemas, handle downstream failures gracefully, and return structured error feedback to the model.",
            |_| Box::new(ToolErrors::default()),
        ),
        builtin(
            "rate_limit_or_timeout",
            "Rate limit or timeout",
            "Fires on provider rate limits (429), upstream overload (503/504), or timeout failures.",
            "reliability",
            SignalSeverity::High,
            json!({}),
            "Add exponential backoff with jitter, configure fallback models/providers, or raise upstream timeout budgets.",
            |_| Box::new(RateLimitOrTimeout::default()),
        ),
        builtin(
            "tool_loop",
            "Repeated tool calls",
            "Fires when the same tool is invoked at least max_repeats times in one run.",
            "reliability",
            SignalSeverity::High,
            json!({ "max_repeats": 3 }),
            "Add retry bounds, return actionable tool errors, or clarify tool instructions.",
            |params| Box::new(ToolLoop::new(params)),
        ),
        builtin(
            "slow_trace",
            "Slow execution",
            "Fires when group wall-clock duration exceeds threshold_ms.",
            "performance",
            SignalSeverity::Medium,
            json!({ "threshold_ms": 5000 }),
            "Profile the slowest LLM and tool spans; parallelize independent calls or lower latency models.",
            |params| Box::new(SlowTrace::new(params)),
        ),
        builtin(
            "excessive_llm_calls",
            "Excessive LLM calls",
            "Fires when a trace or conversation makes at least max_calls LLM invocations.",
            "performance",
            SignalSeverity::Medium,
            json!({ "max_calls": 8 }),
            "Cap agent reasoning turns, batch tool calls, or consolidate multi-step prompts into fewer LLM rounds.",
            |params| Box::new(ExcessiveLlmCalls::new(params)),
        ),
        builtin(
            "high_cost",
            "High cost",
            "Fires when total cost across a trace or conversation reaches threshold_usd.",
            "cost",
            SignalSeverity::Medium,
            json!({ "threshold_usd": 0.05 }),
            "Check prompt size, repeated LLM steps, or route routine calls to a smaller model.",
            |params| Box::new(HighCost::new(params)),
        ),
        builtin(
            "high_tokens",
            "High token usage",
            "Fires when total tokens across a trace or conversation reach threshold_tokens.",
            "cost",
            SignalSeverity::Medium,
            json!({ "threshold_tokens": 16000 }),
            "Trim retrieved context, summarize conversation history, or cap max output tokens.",
            |params| Box::new(HighTokens::new(params)),
        ),
        builtin(
            "context_bloat",
            "Context bloat",
            "Fires when a single LLM span has input_tokens at or above threshold_input_tokens.",
            "cost",
            SignalSeverity::Medium,
            json!({ "threshold_input_tokens": 12000 }),
            "Prune conversation history, limit retrieved document chunks, or compact tool outputs before passing them back to the model.",
            |params| Box::new(ContextBloat::new(params)),
        ),
        builtin(
            "empty_output",
            "Empty output",
            "Fires when a non-errored LLM or agent span has input recorded but no output.",
            "quality",
            SignalSeverity::Medium,
            json!({}),
            "Check model finish reasons, token limits, or output instrumentation on the affected span.",
            |_| Box::new(EmptyOutput::default()),
        ),
        builtin(
            "output_truncation",
            "Truncated output",
            "Fires when an LLM span hits its output token limit (finish reason length or max_tokens).",
            "quality",
            SignalSeverity::Medium,
            json!({}),
            "Raise max_tokens, ask for more concise responses, or handle continuation when finish_reason=length.",
            |_| Box::new(OutputTruncation::default()),
        ),
        builtin(
            "low_score",
            "Low evaluation score",
            "Fires when a score attribute or overmind.score event falls below min_score.",
            "quality",
            SignalSeverity::High,
            json!({ "min_score": 0.7 }),
            "Inspect low-scoring outputs and rubric feedback to refine prompts or retrieval.",
            |params| Box::new(LowScore::new(params)),
        ),
        builtin(
            "failed_expectations",
            "Failed expectations",
            "Fires when overmind.expectations contains any check with passed=false or status=failed.",
            "quality",
            SignalSeverity::High,
            json!({}),
            "Inspect failing expectation checks against the span output and adjust prompts, guardrails, or tool behavior.",
            |_| Box::new(FailedExpectations::default()),
        ),
        builtin(
            "negative_feedback",
            "Negative user feedback",
            "Fires when overmind.feedback.* attributes or overmind.feedback events record negative sentiment or score < 0.5.",
            "quality",
            SignalSeverity::High,
            json!({}),
            "Review user feedback comments and full trace context to identify root causes and add regression evals.",
            |_| Box::new(NegativeFeedback::default()),
        ),
        builtin(
            "secret_leak",
            "Potential secret leak",
            "Fires when API keys, GitHub tokens, AWS keys, or Bearer tokens appear in span output or messages.",
            "safety",
            SignalSeverity::High,
            json!({}),
            "Rotate exposed credentials immediately and scrub secrets before returning or logging model output.",
            |_| Box::new(SecretLeak::default()),
        ),
        builtin(
            "safety_or_refusal",
            "Safety block or refusal",
            "Fires when a provider blocks a request for safety/content_filter reasons or returns a safety finish reason.",
            "safety",
            SignalSeverity::High,
            json!({}),
            "Review blocked prompts and provider safety thresholds; add user-facing handling for safety refusals.",
            |_| Box::new(SafetyOrRefusal::default()),
        ),
    ]
}

pub fn catalog() -> Vec<SignalCatalogItem> {
    builtin_rules().into_iter().map(|rule| rule.item).collect()
}

pub fn catalog_item(signal_type: &str) -> Option<SignalCatalogItem> {
    catalog()
        .into_iter()
        .find(|item| item.signal_type == signal_type)
}

pub fn is_builtin(signal_type: &str) -> bool {
    catalog_item(signal_type).is_some()
}

pub(crate) fn attr<'a>(span: &'a SpanRecord, key: &str) -> Option<&'a Value> {
    span.attributes.as_object()?.get(key)
}

pub(crate) fn attr_str<'a>(span: &'a SpanRecord, key: &str) -> Option<&'a str> {
    attr(span, key)
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
}

pub(crate) fn value_as_non_empty_text(value: &Value) -> Option<String> {
    match value {
        Value::Null => None,
        Value::String(s) => {
            let trimmed = s.trim();
            if trimmed.is_empty() || trimmed == "[]" || trimmed == "{}" {
                None
            } else {
                Some(s.clone())
            }
        }
        Value::Array(items) if items.is_empty() => None,
        Value::Object(map) if map.is_empty() => None,
        other => Some(other.to_string()),
    }
}

pub(crate) fn value_as_f64(value: &Value) -> Option<f64> {
    let n = match value {
        Value::Number(num) => num.as_f64()?,
        Value::String(s) => s.trim().parse::<f64>().ok()?,
        _ => return None,
    };
    n.is_finite().then_some(n)
}

pub(crate) fn value_as_i64(value: &Value) -> Option<i64> {
    match value {
        Value::Number(num) => num
            .as_i64()
            .or_else(|| num.as_f64().filter(|f| f.is_finite()).map(|f| f.round() as i64)),
        Value::String(s) => s
            .trim()
            .parse::<i64>()
            .ok()
            .or_else(|| {
                s.trim()
                    .parse::<f64>()
                    .ok()
                    .filter(|f| f.is_finite())
                    .map(|f| f.round() as i64)
            }),
        _ => None,
    }
}

pub(crate) fn span_input_text(span: &SpanRecord) -> Option<String> {
    attr(span, OVERMIND_INPUT)
        .and_then(value_as_non_empty_text)
        .or_else(|| attr(span, GEN_AI_INPUT_MESSAGES).and_then(value_as_non_empty_text))
}

pub(crate) fn span_output_text(span: &SpanRecord) -> Option<String> {
    attr(span, OVERMIND_OUTPUT)
        .and_then(value_as_non_empty_text)
        .or_else(|| attr(span, GEN_AI_OUTPUT_MESSAGES).and_then(value_as_non_empty_text))
}

pub(crate) fn span_input_tokens(span: &SpanRecord) -> Option<i64> {
    attr(span, GEN_AI_USAGE_INPUT_TOKENS)
        .and_then(value_as_i64)
        .or_else(|| {
            span.usage
                .slice
                .as_ref()
                .and_then(|s| s.get(GEN_AI_USAGE_INPUT_TOKENS))
                .and_then(value_as_i64)
        })
}

pub(crate) fn span_output_tokens(span: &SpanRecord) -> Option<i64> {
    attr(span, GEN_AI_USAGE_OUTPUT_TOKENS)
        .and_then(value_as_i64)
        .or_else(|| {
            span.usage
                .slice
                .as_ref()
                .and_then(|s| s.get(GEN_AI_USAGE_OUTPUT_TOKENS))
                .and_then(value_as_i64)
        })
}

pub(crate) fn span_model(span: &SpanRecord) -> Option<&str> {
    span.usage
        .model
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .or_else(|| attr_str(span, GEN_AI_RESPONSE_MODEL))
        .or_else(|| attr_str(span, GEN_AI_REQUEST_MODEL))
}

fn span_status(code: i32) -> &'static str {
    match code {
        2 => "error",
        1 => "ok",
        _ => "unset",
    }
}

pub(crate) fn is_error_span(span: &SpanRecord) -> bool {
    span.status_code == 2 || attr(span, ERROR_TYPE).and_then(value_as_non_empty_text).is_some()
}

pub(crate) fn is_tool_span(span: &SpanRecord) -> bool {
    attr_str(span, OVERMIND_SPAN_TYPE) == Some("tool")
        || attr_str(span, GEN_AI_OPERATION_NAME)
            .is_some_and(|op| op.eq_ignore_ascii_case("execute_tool"))
        || attr_str(span, GEN_AI_TOOL_NAME).is_some()
}

pub(crate) fn tool_name_for_span(span: &SpanRecord) -> Option<String> {
    attr_str(span, GEN_AI_TOOL_NAME)
        .map(ToString::to_string)
        .or_else(|| is_tool_span(span).then(|| span.name.clone()))
}

pub(crate) fn is_llm_span(span: &SpanRecord) -> bool {
    if let Some(st) = attr_str(span, OVERMIND_SPAN_TYPE) {
        return st.eq_ignore_ascii_case("llm");
    }
    if let Some(op) = attr_str(span, GEN_AI_OPERATION_NAME) {
        return matches!(
            op.to_ascii_lowercase().as_str(),
            "chat"
                | "generate_content"
                | "embeddings"
                | "llm"
                | "generation"
                | "completion"
                | "text_completion"
        );
    }
    attr_str(span, GEN_AI_REQUEST_MODEL).is_some()
        || attr_str(span, GEN_AI_RESPONSE_MODEL).is_some()
        || span.usage.total_tokens.is_some()
}

pub(crate) fn round2(val: f64) -> f64 {
    (val * 100.0).round() / 100.0
}

/// The time from the first start to the last end.
#[derive(Debug, Default)]
pub(crate) struct WallClock {
    bounds: Option<(i64, i64)>,
    longest_ns: i64,
}

impl WallClock {
    pub fn see(&mut self, span: &SpanRecord) {
        let (start, end) = self
            .bounds
            .unwrap_or((span.start_time_ns, span.end_time_ns));
        self.bounds = Some((start.min(span.start_time_ns), end.max(span.end_time_ns)));
        self.longest_ns = self.longest_ns.max(span.duration_ns);
    }

    pub fn ms(&self) -> Option<f64> {
        let (start, end) = self.bounds?;
        Some(round2((end - start).max(self.longest_ns) as f64 / 1_000_000.0))
    }
}

/// A dollar amount that ranks spans.
#[derive(Debug, Clone, Copy, PartialEq)]
pub(crate) struct Cost(pub f64);

impl Eq for Cost {}

impl PartialOrd for Cost {
    fn partial_cmp(&self, other: &Self) -> Option<std::cmp::Ordering> {
        Some(self.cmp(other))
    }
}

impl Ord for Cost {
    fn cmp(&self, other: &Self) -> std::cmp::Ordering {
        self.0.total_cmp(&other.0)
    }
}

fn evidence_from_span(span: &SpanRecord, reason: Option<String>) -> SignalEvidence {
    let status_message = if span.status_message.trim().is_empty() {
        None
    } else {
        Some(clip_and_redact(&span.status_message, MAX_EXCERPT_CHARS))
    };
    SignalEvidence {
        span_id: span.span_id.clone(),
        trace_id: span.trace_id.clone(),
        name: span.name.clone(),
        span_type: attr_str(span, OVERMIND_SPAN_TYPE).map(ToString::to_string),
        status: span_status(span.status_code).to_string(),
        status_message,
        model: span_model(span).map(ToString::to_string),
        tool: attr_str(span, GEN_AI_TOOL_NAME).map(ToString::to_string),
        duration_ms: round2(span.duration_ns as f64 / 1_000_000.0),
        tokens: span.usage.total_tokens,
        cost: span.usage.cost,
        input: span_input_text(span).map(|s| clip_and_redact(&s, MAX_EXCERPT_CHARS)),
        output: span_output_text(span).map(|s| clip_and_redact(&s, MAX_EXCERPT_CHARS)),
        reason: reason.map(|r| clip_and_redact(&r, MAX_EXCERPT_CHARS)),
    }
}

fn unique(ids: impl IntoIterator<Item = String>) -> Vec<String> {
    let mut seen = HashSet::new();
    ids.into_iter()
        .filter(|id| seen.insert(id.clone()))
        .collect()
}

/// The spans behind a signal: the ID of each, and an excerpt of the first few. A higher rank
/// comes first, and spans of one rank stay in the order they were seen.
pub(crate) struct Flagged<R: Ord + Copy = ()> {
    ids: Vec<(R, String, String)>,
    evidence: Vec<(R, SignalEvidence)>,
}

impl<R: Ord + Copy> Default for Flagged<R> {
    fn default() -> Self {
        Self {
            ids: Vec::new(),
            evidence: Vec::new(),
        }
    }
}

impl Flagged<()> {
    fn push(&mut self, span: &SpanRecord, reason: String) {
        self.push_ranked((), span, Some(reason));
    }

    fn append(&mut self, other: Self) {
        self.ids.extend(other.ids);
        self.evidence.extend(other.evidence);
        self.evidence.truncate(MAX_EVIDENCE_ITEMS);
    }
}

impl<R: Ord + Copy> Flagged<R> {
    pub fn push_ranked(&mut self, rank: R, span: &SpanRecord, reason: Option<String>) {
        self.ids
            .push((rank, span.span_id.clone(), span.trace_id.clone()));
        let place = self.evidence.partition_point(|(held, _)| *held >= rank);
        if place < MAX_EVIDENCE_ITEMS {
            self.evidence
                .insert(place, (rank, evidence_from_span(span, reason)));
            self.evidence.truncate(MAX_EVIDENCE_ITEMS);
        }
    }

    pub fn len(&self) -> usize {
        self.ids.len()
    }

    pub fn is_empty(&self) -> bool {
        self.ids.is_empty()
    }

    /// The excerpt that comes first. Call it once a span was flagged.
    pub fn first(&self) -> &SignalEvidence {
        &self.evidence[0].1
    }

    fn top_rank(&self) -> Option<R> {
        self.evidence.first().map(|(rank, _)| *rank)
    }

    /// Words the reasons that depend on the whole group.
    pub fn explain(&mut self, reason: impl Fn(usize, &SignalEvidence) -> String) {
        for (index, (_, item)) in self.evidence.iter_mut().enumerate() {
            item.reason = Some(clip_and_redact(&reason(index, item), MAX_EXCERPT_CHARS));
        }
    }

    pub fn into_details(
        mut self,
        group: &GroupFacts,
        why: String,
        parameters: Value,
        measurements: Value,
        action: (&str, &str),
    ) -> SignalDetails {
        self.ids.sort_by_key(|(rank, ..)| std::cmp::Reverse(*rank));
        let evidence_truncated = self.ids.len() > MAX_EVIDENCE_ITEMS;
        let (span_ids, trace_ids): (Vec<_>, Vec<_>) = self
            .ids
            .into_iter()
            .map(|(_, span, trace)| (span, trace))
            .unzip();
        SignalDetails {
            spans: group.spans,
            group: group.key.clone(),
            trace_ids: unique(trace_ids),
            group_trace_ids: group.trace_ids.clone(),
            span_ids: unique(span_ids),
            why,
            parameters,
            measurements,
            evidence: self.evidence.into_iter().map(|(_, item)| item).collect(),
            evidence_truncated,
            recommended_actions: vec![RecommendedAction {
                kind: action.0.into(),
                label: action.1.into(),
            }],
        }
    }
}

fn reason_of(evidence: &SignalEvidence) -> &str {
    evidence.reason.as_deref().unwrap_or_default()
}

fn note(seen: &mut Vec<String>, item: &str) {
    if !seen.iter().any(|known| known == item) {
        seen.push(item.to_string());
    }
}

fn param_f64(params: &Value, key: &str, default: f64) -> f64 {
    params.get(key).and_then(Value::as_f64).unwrap_or(default)
}

fn param_i64(params: &Value, key: &str, default: i64) -> i64 {
    params
        .get(key)
        .and_then(|v| v.as_i64().or_else(|| v.as_f64().map(|f| f.round() as i64)))
        .unwrap_or(default)
}

#[allow(clippy::too_many_arguments)]
fn builtin(
    signal_type: &str,
    title: &str,
    description: &str,
    category: &str,
    severity: SignalSeverity,
    default_params: Value,
    remedy: &str,
    start: fn(&Value) -> Box<dyn Detector>,
) -> SignalRule {
    SignalRule {
        item: SignalCatalogItem {
            signal_type: signal_type.into(),
            title: title.into(),
            description: description.into(),
            category: category.into(),
            severity,
            default_enabled: true,
            default_params,
            remedy: remedy.into(),
            is_custom: false,
            spec: None,
        },
        start,
    }
}

fn extract_finish_reasons(span: &SpanRecord) -> Vec<String> {
    const KEYS: &[&str] = &[
        GEN_AI_RESPONSE_FINISH_REASONS,
        "gen_ai.response.finish_reason",
        "finish_reason",
        "finish_reasons",
    ];
    let mut out = Vec::new();
    for key in KEYS {
        let Some(val) = attr(span, key) else {
            continue;
        };
        collect_reason_strings(val, &mut out);
    }
    out
}

fn collect_reason_strings(val: &Value, out: &mut Vec<String>) {
    match val {
        Value::Array(items) => {
            for item in items {
                collect_reason_strings(item, out);
            }
        }
        Value::String(s) => {
            let trimmed = s.trim();
            if trimmed.is_empty() {
                return;
            }
            if trimmed.starts_with('[')
                && let Ok(parsed) = serde_json::from_str::<Value>(trimmed)
            {
                collect_reason_strings(&parsed, out);
                return;
            }
            for part in trimmed.split(',') {
                let cleaned = part.trim().trim_matches('"');
                if !cleaned.is_empty() && !out.iter().any(|existing| existing == cleaned) {
                    out.push(cleaned.to_string());
                }
            }
        }
        _ => {}
    }
}

fn error_texts_for_span(span: &SpanRecord) -> Vec<String> {
    let mut texts = Vec::new();
    let status_msg = span.status_message.trim();
    if !status_msg.is_empty() {
        texts.push(status_msg.to_string());
    }
    if let Some(err_type) = attr(span, ERROR_TYPE).and_then(value_as_non_empty_text) {
        texts.push(err_type);
    }
    if let Some(attrs) = span.attributes.as_object() {
        for (key, val) in attrs {
            if key == ERROR_TYPE {
                continue;
            }
            let lower = key.to_ascii_lowercase();
            if (lower.contains("error") || lower.contains("exception"))
                && let Some(text) = value_as_non_empty_text(val)
            {
                texts.push(text);
            }
        }
    }
    if let Some(events) = span.events.as_array() {
        for event in events {
            let is_exc = event
                .get("name")
                .and_then(Value::as_str)
                .is_some_and(|n| n.eq_ignore_ascii_case("exception") || n.contains("error"));
            if !is_exc {
                continue;
            }
            if let Some(e_attrs) = event.get("attributes").and_then(Value::as_object) {
                for key in ["exception.type", "exception.message", "error.type", "message"] {
                    if let Some(text) = e_attrs.get(key).and_then(value_as_non_empty_text) {
                        texts.push(text);
                    }
                }
            }
        }
    }
    texts
}

fn contains_http_status_code(text: &str, code: &str) -> bool {
    let bytes = text.as_bytes();
    let needle = code.as_bytes();
    if bytes.len() < needle.len() {
        return false;
    }
    let mut pos = 0;
    while let Some(idx) = text[pos..].find(code) {
        let start = pos + idx;
        let end = start + needle.len();
        let before_ok = start == 0 || !bytes[start - 1].is_ascii_digit();
        let after_ok = end == bytes.len() || !bytes[end].is_ascii_digit();
        if before_ok && after_ok {
            return true;
        }
        pos = start + 1;
    }
    false
}

fn is_feedback_metadata_key(key: &str) -> bool {
    let lower = key.to_ascii_lowercase();
    let leaf = lower.rsplit('.').next().unwrap_or(&lower);
    matches!(
        leaf,
        "id" | "user_id"
            | "userid"
            | "user"
            | "comment"
            | "reason"
            | "note"
            | "notes"
            | "source"
            | "timestamp"
            | "created_at"
            | "updated_at"
            | "label"
            | "category"
    ) || leaf.ends_with("_id")
}

/// What an errored span says went wrong.
fn failure_text(span: &SpanRecord) -> String {
    let error_type = attr(span, ERROR_TYPE).and_then(value_as_non_empty_text);
    match (error_type, span.status_message.trim()) {
        (Some(kind), "") => kind,
        (Some(kind), message) => format!("{kind}: {message}"),
        (None, "") => "status_code=ERROR".to_string(),
        (None, message) => message.to_string(),
    }
}

#[derive(Default)]
struct Errors {
    flagged: Flagged,
}

impl Detector for Errors {
    fn see(&mut self, span: &SpanRecord) {
        if is_error_span(span) {
            self.flagged.push(span, failure_text(span));
        }
    }

    fn finish(self: Box<Self>, group: &GroupFacts) -> Option<RuleHit> {
        if self.flagged.is_empty() {
            return None;
        }
        let count = self.flagged.len();
        let first = self.flagged.first();
        let message = if count == 1 {
            format!(
                "{} failed: {}",
                first.name,
                clip_and_redact(reason_of(first), 120)
            )
        } else {
            format!("{count} errored spans (first: {})", first.name)
        };
        let details = self.flagged.into_details(
            group,
            format!(
                "{count} of {} spans recorded an error status or error.type.",
                group.spans
            ),
            json!({}),
            json!({ "error_span_count": count, "total_span_count": group.spans }),
            ("inspect_trace", "Open trace and inspect failing span"),
        );
        Some(RuleHit { message, details })
    }
}

#[derive(Default)]
struct ToolErrors {
    flagged: Flagged,
    tools: Vec<String>,
}

impl Detector for ToolErrors {
    fn see(&mut self, span: &SpanRecord) {
        if !is_tool_span(span) || !is_error_span(span) {
            return;
        }
        let tool = tool_name_for_span(span).unwrap_or_else(|| span.name.clone());
        note(&mut self.tools, &tool);
        let reason = format!("tool `{tool}` failed: {}", failure_text(span));
        self.flagged.push(span, reason);
    }

    fn finish(self: Box<Self>, group: &GroupFacts) -> Option<RuleHit> {
        if self.flagged.is_empty() {
            return None;
        }
        let count = self.flagged.len();
        let first_tool = &self.tools[0];
        let message = if count == 1 {
            format!(
                "Tool `{first_tool}` failed: {}",
                clip_and_redact(reason_of(self.flagged.first()), 100)
            )
        } else {
            format!("{count} tool calls failed (including `{first_tool}`)")
        };
        let details = self.flagged.into_details(
            group,
            format!(
                "{count} tool span(s) failed across [{}].",
                self.tools.join(", ")
            ),
            json!({}),
            json!({ "tool_error_count": count, "failed_tools": self.tools }),
            (
                "check_tool",
                "Inspect failing tool arguments and error response",
            ),
        );
        Some(RuleHit { message, details })
    }
}

#[derive(Default)]
struct RateLimitOrTimeout {
    flagged: Flagged,
    triggers: Vec<String>,
}

impl Detector for RateLimitOrTimeout {
    fn see(&mut self, span: &SpanRecord) {
        const SUBSTRINGS: &[(&str, &str)] = &[
            ("rate_limit", "rate_limit"),
            ("rate limit", "rate limit"),
            ("ratelimit", "rate_limit"),
            ("too many requests", "too many requests"),
            ("overloaded", "overloaded"),
            ("gateway timeout", "gateway timeout"),
            ("timed out", "timed out"),
            ("timeout", "timeout"),
            ("service unavailable", "service unavailable"),
            ("deadline exceeded", "deadline exceeded"),
        ];
        const HTTP_CODES: &[&str] = &["429", "503", "504"];

        for key in ["http.response.status_code", "http.status_code"] {
            if let Some(code) = attr(span, key).and_then(value_as_i64)
                && matches!(code, 429 | 503 | 504)
            {
                note(&mut self.triggers, &format!("HTTP {code}"));
                self.flagged.push(span, format!("{key}={code}"));
                return;
            }
        }
        for text in error_texts_for_span(span) {
            let lower = text.to_ascii_lowercase();
            let matched_code = HTTP_CODES
                .iter()
                .copied()
                .find(|code| contains_http_status_code(&text, code));
            let matched_phrase = SUBSTRINGS
                .iter()
                .find_map(|(needle, label)| lower.contains(needle).then_some(*label));
            if let Some(trigger) = matched_code.or(matched_phrase) {
                note(&mut self.triggers, trigger);
                self.flagged.push(span, clip_and_redact(&text, 180));
                return;
            }
        }
    }

    fn finish(self: Box<Self>, group: &GroupFacts) -> Option<RuleHit> {
        if self.flagged.is_empty() {
            return None;
        }
        let count = self.flagged.len();
        let summary = self.triggers.join(", ");
        let message = if count == 1 {
            format!(
                "{} hit transient failure ({summary})",
                self.flagged.first().name
            )
        } else {
            format!("{count} spans hit rate limit or timeout ({summary})")
        };
        let details = self.flagged.into_details(
            group,
            format!(
                "{count} span(s) encountered rate-limit, overload, or timeout indicators [{summary}]."
            ),
            json!({}),
            json!({ "matched_span_count": count, "triggers": self.triggers }),
            ("add_retry", "Configure retry backoff or fallback provider"),
        );
        Some(RuleHit { message, details })
    }
}

struct ToolLoop {
    max_repeats: usize,
    by_tool: BTreeMap<String, Flagged>,
}

impl ToolLoop {
    fn new(params: &Value) -> Self {
        Self {
            max_repeats: param_i64(params, "max_repeats", 3).max(2) as usize,
            by_tool: BTreeMap::new(),
        }
    }
}

impl Detector for ToolLoop {
    fn see(&mut self, span: &SpanRecord) {
        if let Some(tool) = tool_name_for_span(span) {
            let calls = self.by_tool.entry(tool).or_default();
            calls.push_ranked((), span, None);
        }
    }

    fn finish(self: Box<Self>, group: &GroupFacts) -> Option<RuleHit> {
        let max_repeats = self.max_repeats;
        let mut looping: Vec<(String, Flagged)> = self
            .by_tool
            .into_iter()
            .filter(|(_, calls)| calls.len() >= max_repeats)
            .collect();
        looping.sort_by(|a, b| b.1.len().cmp(&a.1.len()).then_with(|| a.0.cmp(&b.0)));
        let (top_tool, top_count) = looping
            .first()
            .map(|(tool, calls)| (tool.clone(), calls.len()))?;

        let mut flagged = Flagged::default();
        let mut counts = serde_json::Map::new();
        for (tool, mut calls) in looping {
            let total = calls.len();
            calls.explain(|index, _| format!("tool `{tool}` call #{} of {total}", index + 1));
            flagged.append(calls);
            counts.insert(tool, json!(total));
        }
        let details = flagged.into_details(
            group,
            format!(
                "Tool `{top_tool}` repeated {top_count} times in {}, meeting or exceeding max_repeats={max_repeats}.",
                group.key
            ),
            json!({ "max_repeats": max_repeats }),
            json!({
                "top_tool": top_tool,
                "max_tool_calls": top_count,
                "tool_counts": counts,
            }),
            ("check_tool", "Inspect repeated tool arguments and results"),
        );
        Some(RuleHit {
            message: format!("Tool `{top_tool}` called {top_count} times (limit {max_repeats})"),
            details,
        })
    }
}

struct SlowTrace {
    threshold_ms: f64,
    clock: WallClock,
    slowest: Flagged<i64>,
}

impl SlowTrace {
    fn new(params: &Value) -> Self {
        Self {
            threshold_ms: param_f64(params, "threshold_ms", 5000.0),
            clock: WallClock::default(),
            slowest: Flagged::default(),
        }
    }
}

impl Detector for SlowTrace {
    fn see(&mut self, span: &SpanRecord) {
        self.clock.see(span);
        self.slowest.push_ranked(span.duration_ns, span, None);
    }

    fn finish(mut self: Box<Self>, group: &GroupFacts) -> Option<RuleHit> {
        let threshold_ms = self.threshold_ms;
        let duration_ms = self.clock.ms()?;
        if duration_ms < threshold_ms {
            return None;
        }
        self.slowest
            .explain(|_, span| format!("span took {} ms", span.duration_ms));
        let slowest_span_ms = self.slowest.first().duration_ms;
        let details = self.slowest.into_details(
            group,
            format!(
                "Group wall-clock duration reached {duration_ms:.1} ms across {} spans, exceeding {threshold_ms:.0} ms.",
                group.spans
            ),
            json!({ "threshold_ms": threshold_ms }),
            json!({
                "duration_ms": duration_ms,
                "threshold_ms": threshold_ms,
                "slowest_span_ms": slowest_span_ms,
            }),
            ("inspect_trace", "Inspect waterfall for latency bottleneck"),
        );
        Some(RuleHit {
            message: format!(
                "Wall-clock latency {duration_ms:.0} ms (threshold {threshold_ms:.0} ms)"
            ),
            details,
        })
    }
}

struct ExcessiveLlmCalls {
    max_calls: usize,
    calls: Flagged,
}

impl ExcessiveLlmCalls {
    fn new(params: &Value) -> Self {
        Self {
            max_calls: param_i64(params, "max_calls", 8).max(1) as usize,
            calls: Flagged::default(),
        }
    }
}

impl Detector for ExcessiveLlmCalls {
    fn see(&mut self, span: &SpanRecord) {
        if is_llm_span(span) {
            self.calls.push_ranked((), span, None);
        }
    }

    fn finish(mut self: Box<Self>, group: &GroupFacts) -> Option<RuleHit> {
        let (max_calls, count) = (self.max_calls, self.calls.len());
        if count < max_calls {
            return None;
        }
        self.calls.explain(|index, span| {
            let model = span.model.as_deref().unwrap_or("llm");
            format!("LLM call #{} of {count} ({model})", index + 1)
        });
        let details = self.calls.into_details(
            group,
            format!(
                "Trace/conversation invoked {count} LLM spans out of {} total spans, meeting or exceeding max_calls={max_calls}.",
                group.spans
            ),
            json!({ "max_calls": max_calls }),
            json!({
                "llm_call_count": count,
                "max_calls": max_calls,
                "total_span_count": group.spans,
            }),
            (
                "bound_turns",
                "Inspect turn loop and cap max reasoning steps",
            ),
        );
        Some(RuleHit {
            message: format!("{count} LLM calls in one run (limit {max_calls})"),
            details,
        })
    }
}

struct HighCost {
    threshold_usd: f64,
    totals: UsageTotals,
    costly: Flagged<Cost>,
}

impl HighCost {
    fn new(params: &Value) -> Self {
        Self {
            threshold_usd: param_f64(params, "threshold_usd", 0.05),
            totals: UsageTotals::default(),
            costly: Flagged::default(),
        }
    }
}

impl Detector for HighCost {
    fn see(&mut self, span: &SpanRecord) {
        self.totals.add(&span.usage);
        if let Some(cost) = span.usage.cost {
            let reason = format!("span cost ${cost:.4}");
            self.costly.push_ranked(Cost(cost), span, Some(reason));
        }
    }

    fn finish(self: Box<Self>, group: &GroupFacts) -> Option<RuleHit> {
        let threshold_usd = self.threshold_usd;
        let totals = self.totals.rounded();
        let total_cost = totals.total_cost?;
        if total_cost < threshold_usd {
            return None;
        }
        let count = self.costly.len();
        let details = self.costly.into_details(
            group,
            format!(
                "Summed span cost is ${total_cost:.4} across {count} cost-reporting spans, exceeding ${threshold_usd:.4}."
            ),
            json!({ "threshold_usd": threshold_usd }),
            json!({
                "total_cost_usd": total_cost,
                "threshold_usd": threshold_usd,
                "total_tokens": totals.total_tokens,
            }),
            ("optimize_prompt", "Review highest-cost LLM calls"),
        );
        Some(RuleHit {
            message: format!("Total cost ${total_cost:.4} (threshold ${threshold_usd:.4})"),
            details,
        })
    }
}

struct HighTokens {
    threshold_tokens: i64,
    totals: UsageTotals,
    heavy: Flagged<i64>,
}

impl HighTokens {
    fn new(params: &Value) -> Self {
        Self {
            threshold_tokens: param_i64(params, "threshold_tokens", 16_000),
            totals: UsageTotals::default(),
            heavy: Flagged::default(),
        }
    }
}

impl Detector for HighTokens {
    fn see(&mut self, span: &SpanRecord) {
        self.totals.add(&span.usage);
        if let Some(tokens) = span.usage.total_tokens {
            let reason = format!("{tokens} tokens");
            self.heavy.push_ranked(tokens, span, Some(reason));
        }
    }

    fn finish(self: Box<Self>, group: &GroupFacts) -> Option<RuleHit> {
        let threshold_tokens = self.threshold_tokens;
        let totals = self.totals.rounded();
        let total_tokens = totals.total_tokens?;
        if total_tokens < threshold_tokens {
            return None;
        }
        let count = self.heavy.len();
        let details = self.heavy.into_details(
            group,
            format!(
                "Total tokens reached {total_tokens} across {count} LLM spans, exceeding {threshold_tokens}."
            ),
            json!({ "threshold_tokens": threshold_tokens }),
            json!({
                "total_tokens": total_tokens,
                "threshold_tokens": threshold_tokens,
                "total_cost_usd": totals.total_cost,
            }),
            (
                "optimize_prompt",
                "Inspect token-heavy prompts and completions",
            ),
        );
        Some(RuleHit {
            message: format!("{total_tokens} tokens used (threshold {threshold_tokens})"),
            details,
        })
    }
}

struct ContextBloat {
    threshold: i64,
    bloated: Flagged<i64>,
}

impl ContextBloat {
    fn new(params: &Value) -> Self {
        Self {
            threshold: param_i64(params, "threshold_input_tokens", 12_000).max(1),
            bloated: Flagged::default(),
        }
    }
}

impl Detector for ContextBloat {
    fn see(&mut self, span: &SpanRecord) {
        if !matches!(attr_str(span, OVERMIND_SPAN_TYPE), None | Some("llm")) {
            return;
        }
        let threshold = self.threshold;
        if let Some(input) = span_input_tokens(span).filter(|input| *input >= threshold) {
            let reason = format!("{input} input tokens (limit {threshold})");
            self.bloated.push_ranked(input, span, Some(reason));
        }
    }

    fn finish(self: Box<Self>, group: &GroupFacts) -> Option<RuleHit> {
        let threshold = self.threshold;
        let max_input = self.bloated.top_rank()?;
        let count = self.bloated.len();
        let details = self.bloated.into_details(
            group,
            format!("{count} LLM span(s) exceeded {threshold} input tokens (peak {max_input})."),
            json!({ "threshold_input_tokens": threshold }),
            json!({
                "max_input_tokens": max_input,
                "threshold_input_tokens": threshold,
                "bloated_span_count": count,
            }),
            ("trim_context", "Trim prompt history and retrieved chunks"),
        );
        Some(RuleHit {
            message: format!(
                "Single LLM prompt reached {max_input} input tokens (threshold {threshold})"
            ),
            details,
        })
    }
}

#[derive(Default)]
struct EmptyOutput {
    flagged: Flagged,
}

impl Detector for EmptyOutput {
    fn see(&mut self, span: &SpanRecord) {
        if is_error_span(span) {
            return;
        }
        let is_llm_or_agent = matches!(
            attr_str(span, OVERMIND_SPAN_TYPE),
            Some("llm" | "agent")
        ) || attr_str(span, GEN_AI_REQUEST_MODEL).is_some()
            || attr_str(span, GEN_AI_RESPONSE_MODEL).is_some()
            || attr(span, GEN_AI_INPUT_MESSAGES).is_some();
        if is_llm_or_agent && span_input_text(span).is_some() && span_output_text(span).is_none() {
            self.flagged.push(
                span,
                "input present without gen_ai.output.messages or overmind.output".into(),
            );
        }
    }

    fn finish(self: Box<Self>, group: &GroupFacts) -> Option<RuleHit> {
        if self.flagged.is_empty() {
            return None;
        }
        let count = self.flagged.len();
        let message = if count == 1 {
            format!("{} completed with empty output", self.flagged.first().name)
        } else {
            format!("{count} spans completed with empty output")
        };
        let details = self.flagged.into_details(
            group,
            format!(
                "{count} non-errored LLM/agent span(s) recorded input but produced neither gen_ai.output.messages nor overmind.output."
            ),
            json!({}),
            json!({ "empty_output_spans": count }),
            (
                "inspect_trace",
                "Check finish_reasons and span output attributes",
            ),
        );
        Some(RuleHit { message, details })
    }
}

#[derive(Default)]
struct OutputTruncation {
    flagged: Flagged,
    reasons: Vec<String>,
}

impl Detector for OutputTruncation {
    fn see(&mut self, span: &SpanRecord) {
        let matched: Vec<String> = extract_finish_reasons(span)
            .into_iter()
            .filter(|reason| {
                let lower = reason.to_ascii_lowercase();
                lower == "length" || lower == "max_output_tokens" || lower.contains("max_tokens")
            })
            .collect();
        if matched.is_empty() {
            return;
        }
        for reason in &matched {
            note(&mut self.reasons, reason);
        }
        self.flagged
            .push(span, format!("finish_reasons=[{}]", matched.join(", ")));
    }

    fn finish(self: Box<Self>, group: &GroupFacts) -> Option<RuleHit> {
        if self.flagged.is_empty() {
            return None;
        }
        let count = self.flagged.len();
        let reasons = self.reasons.join(", ");
        let message = if count == 1 {
            format!("{} output truncated ({reasons})", self.flagged.first().name)
        } else {
            format!("{count} LLM responses truncated at token limit")
        };
        let details = self.flagged.into_details(
            group,
            format!("{count} span(s) stopped due to output token limits [{reasons}]."),
            json!({}),
            json!({ "truncated_span_count": count, "finish_reasons": self.reasons }),
            (
                "increase_max_tokens",
                "Increase max_tokens or tighten response format",
            ),
        );
        Some(RuleHit { message, details })
    }
}

struct LowScore {
    min_score: f64,
    lowest: Option<f64>,
    flagged: Flagged,
}

impl LowScore {
    fn new(params: &Value) -> Self {
        Self {
            min_score: param_f64(params, "min_score", 0.7),
            lowest: None,
            flagged: Flagged::default(),
        }
    }

    /// The scores below the limit among `attrs`.
    fn low<'a>(&mut self, attrs: &'a serde_json::Map<String, Value>) -> Vec<(&'a str, f64)> {
        let found: Vec<(&str, f64)> = attrs
            .iter()
            .filter(|(key, _)| *key == "score" || key.starts_with(OVERMIND_SCORE_PREFIX))
            .filter_map(|(key, value)| Some((key.as_str(), value_as_f64(value)?)))
            .filter(|(_, score)| *score < self.min_score)
            .collect();
        for (_, score) in &found {
            self.lowest = Some(self.lowest.map_or(*score, |lowest| lowest.min(*score)));
        }
        found
    }
}

impl Detector for LowScore {
    fn see(&mut self, span: &SpanRecord) {
        let mut hits: Vec<String> = Vec::new();
        if let Some(attrs) = span.attributes.as_object() {
            for (key, score) in self.low(attrs) {
                hits.push(format!("{key}={score:.2}"));
            }
        }
        for event in span.events.as_array().into_iter().flatten() {
            if event.get("name").and_then(Value::as_str) != Some("overmind.score") {
                continue;
            }
            let Some(attrs) = event.get("attributes").and_then(Value::as_object) else {
                continue;
            };
            let reason = attrs
                .get("reason")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty());
            for (key, score) in self.low(attrs) {
                hits.push(match reason {
                    Some(reason) => format!("overmind.score {key}={score:.2} ({reason})"),
                    None => format!("overmind.score {key}={score:.2}"),
                });
            }
        }
        if !hits.is_empty() {
            self.flagged.push(span, hits.join("; "));
        }
    }

    fn finish(self: Box<Self>, group: &GroupFacts) -> Option<RuleHit> {
        let (min_score, lowest) = (self.min_score, self.lowest?);
        let count = self.flagged.len();
        let details = self.flagged.into_details(
            group,
            format!(
                "Lowest recorded score was {lowest:.2} across {count} span(s), below min_score={min_score:.2}."
            ),
            json!({ "min_score": min_score }),
            json!({
                "lowest_score": lowest,
                "min_score": min_score,
                "low_score_span_count": count,
            }),
            ("review_eval", "Review score reason and span output"),
        );
        Some(RuleHit {
            message: format!("Score {lowest:.2} below threshold {min_score:.2}"),
            details,
        })
    }
}

/// The failed checks that a span declares.
fn failed_expectations(span: &SpanRecord) -> Vec<String> {
    let Some(raw) = attr(span, OVERMIND_EXPECTATIONS) else {
        return Vec::new();
    };
    let parsed_owned;
    let value = match raw {
        Value::String(s) => match serde_json::from_str::<Value>(s.trim()) {
            Ok(v) => {
                parsed_owned = v;
                &parsed_owned
            }
            Err(_) => return Vec::new(),
        },
        other => other,
    };

    let items: Vec<&Value> = match value {
        Value::Array(arr) => arr.iter().collect(),
        Value::Object(map) => {
            if let Some(arr) = map
                .get("items")
                .or_else(|| map.get("expectations"))
                .or_else(|| map.get("results"))
                .and_then(Value::as_array)
            {
                arr.iter().collect()
            } else {
                vec![value]
            }
        }
        _ => return Vec::new(),
    };

    let mut failed_labels = Vec::new();
    for item in items {
        let Some(obj) = item.as_object() else {
            continue;
        };
        let passed_false = match obj.get("passed") {
            Some(Value::Bool(false)) => true,
            Some(Value::String(s)) if s.trim().eq_ignore_ascii_case("false") => true,
            _ => false,
        };
        let status_failed = obj
            .get("status")
            .and_then(Value::as_str)
            .is_some_and(|s| {
                matches!(
                    s.trim().to_ascii_lowercase().as_str(),
                    "failed" | "fail" | "error"
                )
            });
        if passed_false || status_failed {
            let name = obj
                .get("name")
                .or_else(|| obj.get("expectation"))
                .or_else(|| obj.get("id"))
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .unwrap_or("expectation");
            let reason = obj
                .get("reason")
                .or_else(|| obj.get("message"))
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty());
            match reason {
                Some(r) => failed_labels.push(format!("{name} ({r})")),
                None => failed_labels.push(format!("{name}: failed")),
            }
        }
    }
    failed_labels
}

#[derive(Default)]
struct FailedExpectations {
    flagged: Flagged,
    total: usize,
}

impl Detector for FailedExpectations {
    fn see(&mut self, span: &SpanRecord) {
        let failed = failed_expectations(span);
        if !failed.is_empty() {
            self.total += failed.len();
            self.flagged.push(span, failed.join("; "));
        }
    }

    fn finish(self: Box<Self>, group: &GroupFacts) -> Option<RuleHit> {
        if self.flagged.is_empty() {
            return None;
        }
        let (total, spans) = (self.total, self.flagged.len());
        let message = if total == 1 {
            format!(
                "Expectation failed: {}",
                clip_and_redact(reason_of(self.flagged.first()), 110)
            )
        } else {
            format!("{total} expectations failed across {spans} span(s)")
        };
        let details = self.flagged.into_details(
            group,
            format!(
                "{total} expectation check(s) in overmind.expectations failed across {spans} span(s)."
            ),
            json!({}),
            json!({ "failed_expectation_count": total, "failed_span_count": spans }),
            (
                "review_expectations",
                "Review failed expectations and span output",
            ),
        );
        Some(RuleHit { message, details })
    }
}

fn is_negative_feedback_value(value: &Value) -> Option<String> {
    match value {
        Value::Bool(false) => Some("false".into()),
        Value::Number(num) => {
            let n = num.as_f64()?;
            (n.is_finite() && n < 0.5).then(|| format!("{n}"))
        }
        Value::String(s) => {
            let trimmed = s.trim();
            if trimmed.is_empty() {
                return None;
            }
            let lower = trimmed.to_ascii_lowercase();
            if matches!(
                lower.as_str(),
                "down"
                    | "thumbs_down"
                    | "thumbs-down"
                    | "thumb_down"
                    | "negative"
                    | "neg"
                    | "bad"
                    | "dislike"
                    | "false"
                    | "no"
            ) {
                return Some(trimmed.to_string());
            }
            if let Ok(n) = trimmed.parse::<f64>()
                && n.is_finite()
                && n < 0.5
            {
                return Some(trimmed.to_string());
            }
            None
        }
        _ => None,
    }
}

/// The negative feedback that a span carries in its attributes and events.
fn negative_feedback(span: &SpanRecord) -> Vec<String> {
    let mut span_hits = Vec::new();

    if let Some(attrs) = span.attributes.as_object() {
        let comment = attrs
            .get("overmind.feedback.comment")
            .or_else(|| attrs.get("overmind.feedback.reason"))
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty());

        for (key, val) in attrs {
            let is_fb = key == "overmind.feedback" || key.starts_with(OVERMIND_FEEDBACK_PREFIX);
            if !is_fb || is_feedback_metadata_key(key) {
                continue;
            }
            if let Some(obj) = val.as_object() {
                for (sub_k, sub_v) in obj {
                    if is_feedback_metadata_key(sub_k) {
                        continue;
                    }
                    if let Some(matched) = is_negative_feedback_value(sub_v) {
                        span_hits.push(format!("{key}.{sub_k}={matched}"));
                    }
                }
            } else if let Some(matched) = is_negative_feedback_value(val) {
                match comment {
                    Some(c) => span_hits.push(format!("{key}={matched} ({c})")),
                    None => span_hits.push(format!("{key}={matched}")),
                }
            }
        }
    }

    if let Some(events) = span.events.as_array() {
        for event in events {
            let is_fb_event = event
                .get("name")
                .and_then(Value::as_str)
                .is_some_and(|n| {
                    n == "overmind.feedback" || n.starts_with(OVERMIND_FEEDBACK_PREFIX)
                });
            if !is_fb_event {
                continue;
            }
            let Some(e_attrs) = event.get("attributes").and_then(Value::as_object) else {
                continue;
            };
            let note = e_attrs
                .get("reason")
                .or_else(|| e_attrs.get("comment"))
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty());
            for (key, val) in e_attrs {
                if is_feedback_metadata_key(key) {
                    continue;
                }
                if let Some(matched) = is_negative_feedback_value(val) {
                    match note {
                        Some(r) => span_hits
                            .push(format!("overmind.feedback {key}={matched} ({r})")),
                        None => span_hits.push(format!("overmind.feedback {key}={matched}")),
                    }
                }
            }
        }
    }
    span_hits
}

#[derive(Default)]
struct NegativeFeedback {
    flagged: Flagged,
    total: usize,
}

impl Detector for NegativeFeedback {
    fn see(&mut self, span: &SpanRecord) {
        let hits = negative_feedback(span);
        if !hits.is_empty() {
            self.total += hits.len();
            self.flagged.push(span, hits.join("; "));
        }
    }

    fn finish(self: Box<Self>, group: &GroupFacts) -> Option<RuleHit> {
        if self.flagged.is_empty() {
            return None;
        }
        let (total, spans) = (self.total, self.flagged.len());
        let message = if spans == 1 {
            let first = self.flagged.first();
            format!(
                "Negative feedback on {}: {}",
                first.name,
                clip_and_redact(reason_of(first), 100)
            )
        } else {
            format!("Negative feedback recorded on {spans} spans")
        };
        let details = self.flagged.into_details(
            group,
            format!("Recorded {total} negative feedback signal(s) across {spans} span(s)."),
            json!({}),
            json!({ "negative_feedback_count": total, "affected_span_count": spans }),
            (
                "review_feedback",
                "Inspect user feedback and conversation trace",
            ),
        );
        Some(RuleHit { message, details })
    }
}

#[derive(Default)]
struct SecretLeak {
    flagged: Flagged,
    kinds: Vec<String>,
}

impl Detector for SecretLeak {
    fn see(&mut self, span: &SpanRecord) {
        const FIELDS: &[&str] = &[
            GEN_AI_OUTPUT_MESSAGES,
            OVERMIND_OUTPUT,
            GEN_AI_INPUT_MESSAGES,
            OVERMIND_INPUT,
            GEN_AI_TOOL_CALL_RESULT,
            GEN_AI_TOOL_CALL_ARGUMENTS,
        ];

        let mut kinds = Vec::new();
        let mut fields = Vec::new();
        for field in FIELDS {
            let Some(text) = attr(span, field).and_then(value_as_non_empty_text) else {
                continue;
            };
            let found = find_secret_matches(&text);
            if found.is_empty() {
                continue;
            }
            fields.push(*field);
            for kind in found {
                note(&mut kinds, kind);
                note(&mut self.kinds, kind);
            }
        }
        if !kinds.is_empty() {
            let reason = format!("matched {} in {}", kinds.join(", "), fields.join(", "));
            self.flagged.push(span, reason);
        }
    }

    fn finish(self: Box<Self>, group: &GroupFacts) -> Option<RuleHit> {
        if self.flagged.is_empty() {
            return None;
        }
        let count = self.flagged.len();
        let kinds = self.kinds.join(", ");
        let details = self.flagged.into_details(
            group,
            format!(
                "Detected credential pattern(s) [{kinds}] in span messages/output; evidence excerpts have been redacted."
            ),
            json!({}),
            json!({ "matched_patterns": self.kinds, "matched_span_count": count }),
            (
                "rotate_secret",
                "Rotate exposed credential and add output redaction",
            ),
        );
        Some(RuleHit {
            message: format!("Secret pattern ({kinds}) detected in {count} span(s)"),
            details,
        })
    }
}

#[derive(Default)]
struct SafetyOrRefusal {
    flagged: Flagged,
    triggers: Vec<String>,
}

impl Detector for SafetyOrRefusal {
    fn see(&mut self, span: &SpanRecord) {
        const FINISH_KEYWORDS: &[&str] = &[
            "content_filter",
            "safety",
            "refusal",
            "prohibited_content",
            "recitation",
            "blocklist",
            "spii",
        ];
        const ERROR_KEYWORDS: &[&str] = &[
            "safety",
            "content_filter",
            "content filter",
            "blocked",
            "refusal",
            "moderation",
            "prohibited_content",
        ];

        let mut reasons = Vec::new();
        for reason in extract_finish_reasons(span) {
            let lower = reason.to_ascii_lowercase();
            if FINISH_KEYWORDS.iter().any(|kw| lower.contains(kw)) {
                note(&mut self.triggers, &reason);
                reasons.push(format!("finish_reason={reason}"));
            }
        }
        for text in error_texts_for_span(span) {
            let lower = text.to_ascii_lowercase();
            if let Some(keyword) = ERROR_KEYWORDS.iter().find(|kw| lower.contains(**kw)) {
                note(&mut self.triggers, keyword);
                reasons.push(clip_and_redact(&text, 180));
                break;
            }
        }
        if !reasons.is_empty() {
            self.flagged.push(span, reasons.join("; "));
        }
    }

    fn finish(self: Box<Self>, group: &GroupFacts) -> Option<RuleHit> {
        if self.flagged.is_empty() {
            return None;
        }
        let count = self.flagged.len();
        let summary = self.triggers.join(", ");
        let message = if count == 1 {
            format!(
                "{} blocked by safety filter ({summary})",
                self.flagged.first().name
            )
        } else {
            format!("{count} spans triggered safety block or refusal ({summary})")
        };
        let details = self.flagged.into_details(
            group,
            format!("{count} span(s) hit safety filter or refusal indicators [{summary}]."),
            json!({}),
            json!({ "matched_span_count": count, "triggers": self.triggers }),
            (
                "review_safety",
                "Inspect blocked prompt and provider safety policy",
            ),
        );
        Some(RuleHit { message, details })
    }
}
