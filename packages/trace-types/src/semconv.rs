use std::collections::{BTreeMap, HashSet};

use serde_json::{Map, Value};

// Resource attributes
pub const SERVICE_NAME: &str = "service.name";
pub const SERVICE_VERSION: &str = "service.version";
pub const DEPLOYMENT_ENVIRONMENT: &str = "deployment.environment.name";

// Standard AI attributes (OTel GenAI semconv)
pub const GEN_AI_OPERATION_NAME: &str = "gen_ai.operation.name";
pub const GEN_AI_PROVIDER_NAME: &str = "gen_ai.provider.name";
pub const GEN_AI_REQUEST_MODEL: &str = "gen_ai.request.model";
pub const GEN_AI_RESPONSE_MODEL: &str = "gen_ai.response.model";

pub const GEN_AI_USAGE_INPUT_TOKENS: &str = "gen_ai.usage.input_tokens";
pub const GEN_AI_USAGE_OUTPUT_TOKENS: &str = "gen_ai.usage.output_tokens";
pub const GEN_AI_USAGE_TOTAL_TOKENS: &str = "gen_ai.usage.total_tokens";
pub const GEN_AI_USAGE_CACHE_READ_TOKENS: &str = "gen_ai.usage.cache_read.input_tokens";

pub const GEN_AI_REQUEST_TEMPERATURE: &str = "gen_ai.request.temperature";
pub const GEN_AI_REQUEST_MAX_TOKENS: &str = "gen_ai.request.max_tokens";
pub const GEN_AI_REQUEST_TOP_P: &str = "gen_ai.request.top_p";
pub const GEN_AI_RESPONSE_FINISH_REASONS: &str = "gen_ai.response.finish_reasons";
pub const GEN_AI_RESPONSE_ID: &str = "gen_ai.response.id";

pub const GEN_AI_INPUT_MESSAGES: &str = "gen_ai.input.messages";
pub const GEN_AI_OUTPUT_MESSAGES: &str = "gen_ai.output.messages";

pub const GEN_AI_TOOL_NAME: &str = "gen_ai.tool.name";
pub const GEN_AI_TOOL_CALL_ID: &str = "gen_ai.tool.call.id";
pub const GEN_AI_TOOL_CALL_ARGUMENTS: &str = "gen_ai.tool.call.arguments";
pub const GEN_AI_TOOL_CALL_RESULT: &str = "gen_ai.tool.call.result";

pub const GEN_AI_CONVERSATION_ID: &str = "gen_ai.conversation.id";
pub const ENDUSER_ID: &str = "enduser.id";
pub const ERROR_TYPE: &str = "error.type";

// Overmind attributes
pub const OVERMIND_INPUT: &str = "overmind.input";
pub const OVERMIND_OUTPUT: &str = "overmind.output";
pub const OVERMIND_SPAN_TYPE: &str = "overmind.span.type";
pub const OVERMIND_COST: &str = "overmind.cost";
pub const OVERMIND_EXPECTATIONS: &str = "overmind.expectations";

pub const OVERMIND_SCORE_PREFIX: &str = "overmind.score.";
pub const OVERMIND_FEEDBACK_PREFIX: &str = "overmind.feedback.";

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum ValueKind {
    Any,
    Int,
    Float,
}

struct Rule {
    canonical: &'static str,
    aliases: &'static [&'static str],
    kind: ValueKind,
}

/// Ordered canonical attribute rules covering OTel GenAI, Overmind, Langfuse,
/// LangChain / OpenInference, OpenLLMetry / Traceloop, PostHog (`$ai_*`), and
/// Vercel AI SDK (`ai.*`). First non-empty alias wins.
const RULES: &[Rule] = &[
    // Resource
    Rule {
        canonical: SERVICE_NAME,
        aliases: &[SERVICE_NAME],
        kind: ValueKind::Any,
    },
    Rule {
        canonical: SERVICE_VERSION,
        aliases: &[SERVICE_VERSION],
        kind: ValueKind::Any,
    },
    Rule {
        canonical: DEPLOYMENT_ENVIRONMENT,
        aliases: &[
            DEPLOYMENT_ENVIRONMENT,
            "deployment.environment",
            "langfuse.environment",
        ],
        kind: ValueKind::Any,
    },
    // Operation, provider, model
    Rule {
        canonical: GEN_AI_OPERATION_NAME,
        aliases: &[
            GEN_AI_OPERATION_NAME,
            "openinference.span.kind",
            "langfuse.observation.type",
            "traceloop.span.kind",
            "langchain.span.kind",
            "span.type",
            "ai.operationId",
        ],
        kind: ValueKind::Any,
    },
    Rule {
        canonical: GEN_AI_PROVIDER_NAME,
        aliases: &[
            GEN_AI_PROVIDER_NAME,
            "gen_ai.system",
            "genai.provider",
            "llm.provider",
            "llm.system",
            "langfuse.observation.model.provider",
            "$ai_provider",
            "ai.model.provider",
        ],
        kind: ValueKind::Any,
    },
    Rule {
        canonical: GEN_AI_REQUEST_MODEL,
        aliases: &[
            GEN_AI_REQUEST_MODEL,
            "genai.model",
            "llm.model_name",
            "llm.model",
            "langfuse.observation.model.name",
            "$ai_model",
            "ai.model.id",
            "model",
        ],
        kind: ValueKind::Any,
    },
    Rule {
        canonical: GEN_AI_RESPONSE_MODEL,
        aliases: &[
            GEN_AI_RESPONSE_MODEL,
            "genai.response.model",
            "ai.response.model",
        ],
        kind: ValueKind::Any,
    },
    // Usage & tokens
    Rule {
        canonical: GEN_AI_USAGE_INPUT_TOKENS,
        aliases: &[
            GEN_AI_USAGE_INPUT_TOKENS,
            "genai.prompt_tokens",
            "genai.usage.prompt_tokens",
            "gen_ai.usage.prompt_tokens",
            "llm.token_count.prompt",
            "llm.usage.prompt_tokens",
            "langfuse.observation.usage_details.input",
            "langfuse.usage.input",
            "$ai_input_tokens",
            "ai.usage.inputTokens",
            "ai.usage.promptTokens",
        ],
        kind: ValueKind::Int,
    },
    Rule {
        canonical: GEN_AI_USAGE_OUTPUT_TOKENS,
        aliases: &[
            GEN_AI_USAGE_OUTPUT_TOKENS,
            "genai.completion_tokens",
            "genai.usage.completion_tokens",
            "gen_ai.usage.completion_tokens",
            "llm.token_count.completion",
            "llm.usage.completion_tokens",
            "langfuse.observation.usage_details.output",
            "langfuse.usage.output",
            "$ai_output_tokens",
            "ai.usage.outputTokens",
            "ai.usage.completionTokens",
        ],
        kind: ValueKind::Int,
    },
    Rule {
        canonical: GEN_AI_USAGE_TOTAL_TOKENS,
        aliases: &[
            GEN_AI_USAGE_TOTAL_TOKENS,
            "genai.total_tokens",
            "genai.usage.total_tokens",
            "llm.usage.total_tokens",
            "llm.token_count.total",
            "langfuse.observation.usage_details.total",
            "langfuse.usage.total",
            "$ai_total_tokens",
            "ai.usage.totalTokens",
        ],
        kind: ValueKind::Int,
    },
    Rule {
        canonical: GEN_AI_USAGE_CACHE_READ_TOKENS,
        aliases: &[
            GEN_AI_USAGE_CACHE_READ_TOKENS,
            "gen_ai.usage.input_tokens.cached",
            "genai.cache_read_tokens",
            "llm.token_count.prompt_details.cache_read",
            "langfuse.observation.usage_details.cache_read_input_tokens",
            "$ai_cache_read_input_tokens",
            "ai.usage.cachedInputTokens",
        ],
        kind: ValueKind::Int,
    },
    // Request & response parameters
    Rule {
        canonical: GEN_AI_REQUEST_TEMPERATURE,
        aliases: &[
            GEN_AI_REQUEST_TEMPERATURE,
            "genai.request.temperature",
            "llm.invocation_parameters.temperature",
            "ai.settings.temperature",
            "$ai_temperature",
        ],
        kind: ValueKind::Float,
    },
    Rule {
        canonical: GEN_AI_REQUEST_MAX_TOKENS,
        aliases: &[
            GEN_AI_REQUEST_MAX_TOKENS,
            "genai.request.max_tokens",
            "llm.invocation_parameters.max_tokens",
            "ai.settings.maxTokens",
            "$ai_max_tokens",
        ],
        kind: ValueKind::Int,
    },
    Rule {
        canonical: GEN_AI_REQUEST_TOP_P,
        aliases: &[
            GEN_AI_REQUEST_TOP_P,
            "genai.request.top_p",
            "llm.invocation_parameters.top_p",
            "ai.settings.topP",
        ],
        kind: ValueKind::Float,
    },
    Rule {
        canonical: GEN_AI_RESPONSE_FINISH_REASONS,
        aliases: &[
            GEN_AI_RESPONSE_FINISH_REASONS,
            "genai.response.finish_reason",
            "ai.response.finishReason",
            "$ai_finish_reason",
        ],
        kind: ValueKind::Any,
    },
    Rule {
        canonical: GEN_AI_RESPONSE_ID,
        aliases: &[GEN_AI_RESPONSE_ID, "ai.response.id"],
        kind: ValueKind::Any,
    },
    // Messages & prompts
    Rule {
        canonical: GEN_AI_INPUT_MESSAGES,
        aliases: &[
            GEN_AI_INPUT_MESSAGES,
            "gen_ai.prompt",
            "genai.prompt",
            "llm.prompt",
            "llm.input_messages",
            "$ai_input",
            "ai.prompt.messages",
            "ai.prompt",
        ],
        kind: ValueKind::Any,
    },
    Rule {
        canonical: GEN_AI_OUTPUT_MESSAGES,
        aliases: &[
            GEN_AI_OUTPUT_MESSAGES,
            "gen_ai.completion",
            "llm.output_messages",
            "$ai_output_choices",
            "$ai_output",
            "ai.response.text",
            "ai.response.object",
        ],
        kind: ValueKind::Any,
    },
    // Tool calls
    Rule {
        canonical: GEN_AI_TOOL_NAME,
        aliases: &[
            GEN_AI_TOOL_NAME,
            "tool.name",
            "ai.toolCall.name",
            "langchain.tool.name",
        ],
        kind: ValueKind::Any,
    },
    Rule {
        canonical: GEN_AI_TOOL_CALL_ID,
        aliases: &[GEN_AI_TOOL_CALL_ID, "tool_call.id", "ai.toolCall.id"],
        kind: ValueKind::Any,
    },
    Rule {
        canonical: GEN_AI_TOOL_CALL_ARGUMENTS,
        aliases: &[
            GEN_AI_TOOL_CALL_ARGUMENTS,
            "tool.parameters",
            "ai.toolCall.args",
            "tool_call.function.arguments",
        ],
        kind: ValueKind::Any,
    },
    Rule {
        canonical: GEN_AI_TOOL_CALL_RESULT,
        aliases: &[GEN_AI_TOOL_CALL_RESULT, "tool.result", "ai.toolCall.result"],
        kind: ValueKind::Any,
    },
    // Conversation, user & errors
    Rule {
        canonical: GEN_AI_CONVERSATION_ID,
        aliases: &[
            GEN_AI_CONVERSATION_ID,
            "conversation.id",
            "session.id",
            "langfuse.session.id",
            "$ai_session_id",
            "traceloop.association.properties.session_id",
            "thread_id",
        ],
        kind: ValueKind::Any,
    },
    Rule {
        canonical: ENDUSER_ID,
        aliases: &[
            ENDUSER_ID,
            "user.id",
            "langfuse.user.id",
            "$ai_user_id",
            "traceloop.association.properties.user_id",
        ],
        kind: ValueKind::Any,
    },
    Rule {
        canonical: ERROR_TYPE,
        aliases: &[
            ERROR_TYPE,
            "overmind.error.type",
            "genai.error",
            "tool.error",
            "exception.type",
            "$ai_error",
        ],
        kind: ValueKind::Any,
    },
    // Overmind attributes
    Rule {
        canonical: OVERMIND_INPUT,
        aliases: &[
            OVERMIND_INPUT,
            "overmind.inputs",
            "gen_ai.input",
            "genai.input",
            "span.input",
            "llm.input",
            "input.value",
            "input",
            "inputs",
            "langfuse.observation.input",
            "langfuse.trace.input",
            "traceloop.entity.input",
            "traceloop.input",
            "langchain.input",
        ],
        kind: ValueKind::Any,
    },
    Rule {
        canonical: OVERMIND_OUTPUT,
        aliases: &[
            OVERMIND_OUTPUT,
            "overmind.outputs",
            "gen_ai.output",
            "genai.output",
            "span.output",
            "llm.output",
            "output.value",
            "output",
            "outputs",
            "langfuse.observation.output",
            "langfuse.trace.output",
            "traceloop.entity.output",
            "traceloop.output",
            "langchain.output",
        ],
        kind: ValueKind::Any,
    },
    Rule {
        canonical: OVERMIND_SPAN_TYPE,
        aliases: &[OVERMIND_SPAN_TYPE],
        kind: ValueKind::Any,
    },
    Rule {
        canonical: OVERMIND_COST,
        aliases: &[
            OVERMIND_COST,
            "gen_ai.usage.total_cost",
            "gen_ai.usage.cost",
            "genai.cost",
            "llm.cost.total",
            "langfuse.observation.cost_details.total",
            "langfuse.cost.total",
            "$ai_total_cost_usd",
            "response_cost",
            "cost",
        ],
        kind: ValueKind::Float,
    },
    Rule {
        canonical: OVERMIND_EXPECTATIONS,
        aliases: &[OVERMIND_EXPECTATIONS],
        kind: ValueKind::Any,
    },
];

const INDEXED_INPUT_PREFIXES: &[&str] = &["gen_ai.prompt.", "llm.input_messages."];
const INDEXED_OUTPUT_PREFIXES: &[&str] = &["gen_ai.completion.", "llm.output_messages."];

/// Normalize raw OTel span/resource/log attributes into canonical `gen_ai.*`
/// and `overmind.*` keys while preserving unrecognized attributes verbatim.
pub fn normalize_attributes(raw: &Map<String, Value>) -> Map<String, Value> {
    if raw.is_empty() {
        return Map::new();
    }

    let mut resolved = Map::new();
    let mut consumed: HashSet<&str> = HashSet::new();

    for rule in RULES {
        if let Some(value) = resolve_first(raw, rule.aliases, rule.kind) {
            resolved.insert(rule.canonical.to_string(), value);
        }
        for alias in rule.aliases {
            if raw.contains_key(*alias) {
                consumed.insert(alias);
            }
        }
    }

    // Assemble indexed message attributes (OpenLLMetry `gen_ai.prompt.0.role` /
    // OpenInference `llm.input_messages.0.message.role`).
    for (canonical, prefixes) in [
        (GEN_AI_INPUT_MESSAGES, INDEXED_INPUT_PREFIXES),
        (GEN_AI_OUTPUT_MESSAGES, INDEXED_OUTPUT_PREFIXES),
    ] {
        let (assembled, keys) = assemble_indexed_messages(raw, prefixes);
        if !resolved.contains_key(canonical)
            && let Some(messages) = assembled
        {
            resolved.insert(canonical.to_string(), Value::String(messages));
        }
        consumed.extend(keys);
    }

    // Lowest-priority `<provider>.input` / `<provider>.output` fallback.
    for (canonical, suffix) in [(OVERMIND_INPUT, ".input"), (OVERMIND_OUTPUT, ".output")] {
        let mut fallback: Option<&Value> = None;
        for (key, value) in raw {
            if consumed.contains(key.as_str())
                || !key.ends_with(suffix)
                || is_score_key(key)
                || is_feedback_key(key)
            {
                continue;
            }
            consumed.insert(key.as_str());
            if fallback.is_none() && is_present(value) {
                fallback = Some(value);
            }
        }
        if !resolved.contains_key(canonical)
            && let Some(value) = fallback
        {
            resolved.insert(canonical.to_string(), value.clone());
        }
    }

    // Derive total_tokens only when unreported and input or output tokens exist.
    if !resolved.contains_key(GEN_AI_USAGE_TOTAL_TOKENS) {
        let input = resolved
            .get(GEN_AI_USAGE_INPUT_TOKENS)
            .and_then(Value::as_i64);
        let output = resolved
            .get(GEN_AI_USAGE_OUTPUT_TOKENS)
            .and_then(Value::as_i64);
        if input.is_some() || output.is_some() {
            resolved.insert(
                GEN_AI_USAGE_TOTAL_TOKENS.to_string(),
                Value::from(input.unwrap_or(0) + output.unwrap_or(0)),
            );
        }
    }

    // Infer `overmind.span.type` from `gen_ai.operation.name` if not explicitly set.
    if !resolved.contains_key(OVERMIND_SPAN_TYPE)
        && let Some(op) = resolved.get(GEN_AI_OPERATION_NAME).and_then(Value::as_str)
        && let Some(span_type) = map_operation_to_span_type(op)
    {
        resolved.insert(
            OVERMIND_SPAN_TYPE.to_string(),
            Value::String(span_type.to_string()),
        );
    }

    // Preserve unrecognized attributes, scores, and feedback verbatim.
    for (key, value) in raw {
        if !consumed.contains(key.as_str()) && is_present(value) {
            resolved.insert(key.clone(), value.clone());
        }
    }

    resolved
}

pub fn is_score_key(key: &str) -> bool {
    let name = key.to_ascii_lowercase();
    name.starts_with(OVERMIND_SCORE_PREFIX)
        || name.starts_with("eval.")
        || name.contains(".eval.")
        || name.contains("evaluation")
        || name == "score"
        || name.ends_with(".score")
        || name.contains("eval_score")
}

pub fn is_feedback_key(key: &str) -> bool {
    let name = key.to_ascii_lowercase();
    name.starts_with(OVERMIND_FEEDBACK_PREFIX)
        || name.contains("feedback")
        || name.contains("annotation")
        || name.contains("thumbs")
}

fn map_operation_to_span_type(operation: &str) -> Option<&'static str> {
    match operation.trim().to_ascii_lowercase().as_str() {
        "chat" | "generate_content" | "embeddings" | "llm" | "generation" | "completion"
        | "text_completion" | "decisions" => Some("llm"),
        "execute_tool" | "tool" | "tool_call" => Some("tool"),
        "invoke_agent" | "agent" | "entry_point" => Some("agent"),
        "retriever" | "retrieval" => Some("retrieval"),
        "chain" | "workflow" | "graph" | "task" => Some("workflow"),
        _ => None,
    }
}

const MOST_COUNTED: f64 = 1e12;

fn resolve_first(raw: &Map<String, Value>, aliases: &[&str], kind: ValueKind) -> Option<Value> {
    for key in aliases {
        let Some(value) = raw.get(*key) else {
            continue;
        };
        if !is_present(value) {
            continue;
        }
        match kind {
            ValueKind::Any => return Some(value.clone()),
            ValueKind::Int => {
                // A count that no call can have, like -1 sent as an unsigned number, says nothing.
                if let Some(n) = parse_f64(value).filter(|n| n.abs() <= MOST_COUNTED) {
                    return Some(Value::from(n.round() as i64));
                }
            }
            ValueKind::Float => {
                if let Some(n) = parse_f64(value) {
                    return Some(Value::from(n));
                }
            }
        }
    }
    None
}

fn assemble_indexed_messages<'a>(
    raw: &'a Map<String, Value>,
    prefixes: &[&str],
) -> (Option<String>, Vec<&'a str>) {
    let mut items: BTreeMap<usize, Map<String, Value>> = BTreeMap::new();
    let mut keys: Vec<&'a str> = Vec::new();

    for (key, value) in raw {
        for prefix in prefixes {
            let Some(rest) = key.strip_prefix(prefix) else {
                continue;
            };
            let Some((idx_str, field_raw)) = rest.split_once('.') else {
                continue;
            };
            let Ok(idx) = idx_str.parse::<usize>() else {
                continue;
            };
            keys.push(key.as_str());
            if !is_present(value) {
                continue;
            }
            // Strip optional `message.` wrapper from OpenInference keys.
            let field = field_raw.strip_prefix("message.").unwrap_or(field_raw);
            items
                .entry(idx)
                .or_default()
                .insert(field.to_string(), value.clone());
            break;
        }
    }

    if items.is_empty() {
        return (None, keys);
    }
    let messages: Vec<Value> = items.into_values().map(Value::Object).collect();
    (serde_json::to_string(&messages).ok(), keys)
}

fn is_present(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::String(s) => !s.is_empty(),
        _ => true,
    }
}

fn parse_f64(value: &Value) -> Option<f64> {
    let parsed = match value {
        Value::Number(n) => n.as_f64()?,
        Value::String(s) => s.trim().parse::<f64>().ok()?,
        _ => return None,
    };
    parsed.is_finite().then_some(parsed)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn norm(value: Value) -> Map<String, Value> {
        normalize_attributes(value.as_object().unwrap())
    }

    #[test]
    fn normalizes_overmind_and_provider_fallbacks() {
        let out = norm(json!({
            "traceloop.input": "fallback",
            "overmind.input": "winner",
            "openai.output": "provider-out",
            "custom.tag": "keep"
        }));
        assert_eq!(out.get(OVERMIND_INPUT), Some(&json!("winner")));
        assert_eq!(out.get(OVERMIND_OUTPUT), Some(&json!("provider-out")));
        assert_eq!(out.get("custom.tag"), Some(&json!("keep")));
        assert!(!out.contains_key("traceloop.input"));
        assert!(!out.contains_key("openai.output"));
    }

    #[test]
    fn normalizes_langfuse_langchain_posthog_and_vercel_ai() {
        let langfuse = norm(json!({
            "langfuse.observation.model.name": "openai/gpt-5-mini",
            "langfuse.observation.usage_details.input": 12,
            "langfuse.observation.usage_details.output": 8,
            "langfuse.observation.cost_details.total": 0.004,
            "langfuse.observation.type": "generation",
            "langfuse.session.id": "sess-1"
        }));
        assert_eq!(
            langfuse.get(GEN_AI_REQUEST_MODEL),
            Some(&json!("openai/gpt-5-mini"))
        );
        assert_eq!(langfuse.get(GEN_AI_USAGE_TOTAL_TOKENS), Some(&json!(20)));
        assert_eq!(langfuse.get(OVERMIND_COST), Some(&json!(0.004)));
        assert_eq!(langfuse.get(OVERMIND_SPAN_TYPE), Some(&json!("llm")));
        assert_eq!(langfuse.get(GEN_AI_CONVERSATION_ID), Some(&json!("sess-1")));

        let posthog = norm(json!({
            "$ai_provider": "openrouter",
            "$ai_model": "openai/gpt-5-mini",
            "$ai_input_tokens": "10",
            "$ai_output_tokens": "5",
            "$ai_total_cost_usd": "0.001",
            "$ai_session_id": "ph-sess"
        }));
        assert_eq!(
            posthog.get(GEN_AI_PROVIDER_NAME),
            Some(&json!("openrouter"))
        );
        assert_eq!(posthog.get(GEN_AI_USAGE_TOTAL_TOKENS), Some(&json!(15)));
        assert_eq!(posthog.get(OVERMIND_COST), Some(&json!(0.001)));
        assert_eq!(posthog.get(GEN_AI_CONVERSATION_ID), Some(&json!("ph-sess")));

        let openinference = norm(json!({
            "openinference.span.kind": "RETRIEVER",
            "input.value": "query",
            "output.value": "docs",
            "llm.input_messages.0.message.role": "user",
            "llm.input_messages.0.message.content": "hi"
        }));
        assert_eq!(
            openinference.get(OVERMIND_SPAN_TYPE),
            Some(&json!("retrieval"))
        );
        assert_eq!(openinference.get(OVERMIND_INPUT), Some(&json!("query")));
        assert_eq!(openinference.get(OVERMIND_OUTPUT), Some(&json!("docs")));
        assert_eq!(
            openinference.get(GEN_AI_INPUT_MESSAGES),
            Some(&json!("[{\"role\":\"user\",\"content\":\"hi\"}]"))
        );
    }

    #[test]
    fn omits_unknown_and_non_finite_numbers_without_zero_filling() {
        let out = norm(json!({
            "gen_ai.request.temperature": "nan",
            "http.method": "GET"
        }));
        assert!(!out.contains_key(GEN_AI_REQUEST_TEMPERATURE));
        assert!(!out.contains_key(GEN_AI_USAGE_TOTAL_TOKENS));
        assert_eq!(out.get("http.method"), Some(&json!("GET")));
    }
}
