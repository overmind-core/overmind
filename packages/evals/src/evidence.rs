//! What a span asked, answered and was expected to do.

use std::{
    collections::{BTreeMap, HashMap, HashSet},
    io::Write,
};

use serde::Serialize;
use serde_json::{Map, Value, json, ser::Formatter};
use sha2::{Digest, Sha256};
use trace_types::SpanRecord;

use crate::model::MAX_EXPECTATIONS;

pub const ARG_PREFIX: &str = "overmind.arg.";
pub const OTEL_ERROR: i32 = 2;

const MAX_UNWRAP_DEPTH: usize = 8;
const MAX_PAYLOAD_BYTES: usize = 16 * 1024;
const ENVELOPE_SCHEMA_VERSION: i64 = 1;

const EVAL_SCHEMA_VERSION_KEY: &str = "overmind.eval.schema_version";
const EVAL_PAYLOAD_KEY: &str = "overmind.eval.payload";
const EVAL_EVENT_EXPECTATION: &str = "overmind.eval.expectation";
const EVAL_EVENT_INTENT: &str = "overmind.eval.intent";

const INPUT_KEYS: &[&str] = &[
    "overmind.input",
    "input",
    "overmind.input.data",
    "overmind.input_data",
    "traceloop.entity.input",
    "inputs",
    "gen_ai.prompt",
    "gen_ai.tool.call.arguments",
    "user_prompt",
    "tool_input",
    "input.value",
];

const OUTPUT_KEYS: &[&str] = &[
    "overmind.output",
    "output",
    "overmind.output.data",
    "overmind.output_data",
    "traceloop.entity.output",
    "outputs",
    "gen_ai.completion",
    "gen_ai.tool.call.result",
    "anthropic.tool_result.content",
    "response.model_output",
    "output.value",
];

const EXPECTED_KEYS: &[&str] = &["overmind.expected", "expected_output", "expected"];
const INTENT_KEYS: &[&str] = &["overmind.intent", "intent"];
const TOOL_NAME_KEYS: &[&str] = &["tool.name", "gen_ai.tool.name", "overmind.tool.name"];
const MODEL_KEYS: &[&str] = &[
    "genai.model",
    "gen_ai.request.model",
    "gen_ai.response.model",
    "llm.model",
    "genai.response.model",
    "llm.model_name",
];
const TOTAL_TOKEN_KEYS: &[&str] = &[
    "genai.usage.total_tokens",
    "genai.total_tokens",
    "llm.usage.total_tokens",
    "gen_ai.usage.total_tokens",
];
const COST_KEYS: &[&str] = &[
    "genai.cost",
    "cost",
    "response_cost",
    "gen_ai.usage.cost",
    "overmind.cost",
];

const GENAI_SEMCONV_INPUT_KEY: &str = "gen_ai.input.messages";
const GENAI_SEMCONV_OUTPUT_KEY: &str = "gen_ai.output.messages";

fn attrs_map(span: &SpanRecord) -> Option<&Map<String, Value>> {
    span.attributes.as_object()
}

pub fn is_root(span: &SpanRecord) -> bool {
    span.parent_span_id
        .as_deref()
        .map(str::trim)
        .is_none_or(str::is_empty)
}

/// The span's own capability, else the one its process named on the resource.
pub fn capability_id(span: &SpanRecord) -> Option<String> {
    [&span.attributes, &span.resource_attrs]
        .into_iter()
        .filter_map(|attributes| attributes.get("overmind.capability.id")?.as_str())
        .map(str::trim)
        .find(|id| !id.is_empty())
        .map(ToString::to_string)
}

pub fn classify_span_type(span: &SpanRecord) -> String {
    match attrs_map(span) {
        Some(attributes) => trace_types::classify_span_type(&span.name, attributes),
        None => trace_types::classify_span_type(&span.name, &Map::new()),
    }
}

pub fn is_tool_type(span_type: &str) -> bool {
    matches!(span_type, "tool_call" | "tool" | "retrieval")
}

pub fn is_tool(span: &SpanRecord) -> bool {
    is_tool_type(&classify_span_type(span))
}

pub fn is_llm(span: &SpanRecord) -> bool {
    classify_span_type(span) == "llm_call"
}

pub fn status(span: &SpanRecord) -> &'static str {
    if span.status_code == OTEL_ERROR {
        "error"
    } else {
        "ok"
    }
}

pub fn tool_name(span: &SpanRecord) -> String {
    if let Some(attrs) = attrs_map(span) {
        let found = first_text(attrs, TOOL_NAME_KEYS);
        if !found.is_empty() {
            return found;
        }
    }
    span.name.clone()
}

pub fn model_name(span: &SpanRecord) -> String {
    if let Some(model) = span.usage.model.as_deref()
        && !model.trim().is_empty()
    {
        return model.trim().to_string();
    }
    attrs_map(span)
        .map(|a| first_text(a, MODEL_KEYS))
        .unwrap_or_default()
}

pub fn tokens(span: &SpanRecord) -> Option<f64> {
    if let Some(t) = span.usage.total_tokens {
        return Some(t as f64);
    }
    number_from_attrs(attrs_map(span), TOTAL_TOKEN_KEYS)
}

pub fn cost(span: &SpanRecord) -> Option<f64> {
    if let Some(c) = span.usage.cost {
        return Some(c);
    }
    number_from_attrs(attrs_map(span), COST_KEYS)
}

/// The usage attributes a script reads, under the names the shipped checks use.
pub fn usage_attributes(span: &SpanRecord) -> Value {
    let mut usage = match &span.usage.slice {
        Some(Value::Object(slice)) => slice.clone(),
        _ => Map::new(),
    };
    let measured = [
        ("genai.cost", cost(span).map(Value::from)),
        ("genai.total_tokens", tokens(span).map(Value::from)),
        ("genai.model", span.usage.model.clone().map(Value::from)),
    ];
    for (key, value) in measured {
        if let Some(value) = value {
            usage.entry(key).or_insert(value);
        }
    }
    Value::Object(usage)
}

pub fn seconds(span: &SpanRecord) -> f64 {
    if span.duration_ns > 0 {
        span.duration_ns as f64 / 1e9
    } else {
        0.0
    }
}

/// SHA-256 fingerprint (first 32 hex chars) of the evidence a score was computed from.
pub fn fingerprint(span: &SpanRecord) -> String {
    // A changed fingerprint sends a scored span to the judge again, so the tag stays as sent.
    let tag = attrs_map(span).and_then(|attributes| {
        ["overmind.span.type", "overmind.span_type", "type"]
            .into_iter()
            .filter_map(|key| attributes.get(key)?.as_str())
            .find(|tag| !tag.is_empty())
    });
    let span_type = tag.map_or_else(|| classify_span_type(span), ToString::to_string);
    let canonical_attrs = canonicalize_json(&span.attributes);
    let payload = json!([
        span.name,
        span_type,
        span.parent_span_id,
        span.status_code,
        canonical_attrs,
    ]);
    let bytes = serde_json::to_vec(&payload).unwrap_or_default();
    let digest = Sha256::digest(&bytes);
    let hex = hex_lower(&digest);
    hex[..32].to_string()
}

pub(crate) fn hex_lower(bytes: &[u8]) -> String {
    const LUT: &[u8; 16] = b"0123456789abcdef";
    let mut out = String::with_capacity(bytes.len() * 2);
    for &b in bytes {
        out.push(LUT[(b >> 4) as usize] as char);
        out.push(LUT[(b & 0x0f) as usize] as char);
    }
    out
}

pub fn canonicalize_json(value: &Value) -> Value {
    match value {
        Value::Object(map) => {
            let mut sorted: Vec<(&String, &Value)> = map.iter().collect();
            sorted.sort_by(|a, b| a.0.cmp(b.0));
            let mut out = Map::new();
            for (k, v) in sorted {
                out.insert(k.clone(), canonicalize_json(v));
            }
            Value::Object(out)
        }
        Value::Array(items) => Value::Array(items.iter().map(canonicalize_json).collect()),
        other => other.clone(),
    }
}

/// JSON text as Python writes it, with the sender's key order. Users compare it with text of
/// their own.
fn dumps(value: &impl Serialize) -> String {
    struct Spaced;
    impl Formatter for Spaced {
        fn begin_array_value<W: ?Sized + Write>(
            &mut self,
            writer: &mut W,
            first: bool,
        ) -> std::io::Result<()> {
            writer.write_all(if first { b"" } else { b", " })
        }
        fn begin_object_key<W: ?Sized + Write>(
            &mut self,
            writer: &mut W,
            first: bool,
        ) -> std::io::Result<()> {
            writer.write_all(if first { b"" } else { b", " })
        }
        fn begin_object_value<W: ?Sized + Write>(&mut self, writer: &mut W) -> std::io::Result<()> {
            writer.write_all(b": ")
        }
    }
    let mut text = Vec::new();
    let mut serializer = serde_json::Serializer::with_formatter(&mut text, Spaced);
    let _ = value.serialize(&mut serializer);
    String::from_utf8(text).unwrap_or_default()
}

pub fn as_text(value: &Value) -> String {
    match value {
        Value::Null => String::new(),
        Value::String(s) => s.trim().to_string(),
        Value::Array(arr) if arr.is_empty() => String::new(),
        Value::Object(map) if map.is_empty() => String::new(),
        other => dumps(other),
    }
}

fn first_text(attrs: &Map<String, Value>, keys: &[&str]) -> String {
    for key in keys {
        if let Some(val) = attrs.get(*key) {
            match val {
                Value::String(s) => {
                    let trimmed = s.trim();
                    if !trimmed.is_empty() {
                        return trimmed.to_string();
                    }
                }
                Value::Number(n) => {
                    let s = n.to_string();
                    if !s.is_empty() {
                        return s;
                    }
                }
                _ => {}
            }
        }
    }
    String::new()
}

fn number_from_attrs(attrs: Option<&Map<String, Value>>, keys: &[&str]) -> Option<f64> {
    let attrs = attrs?;
    for key in keys {
        if let Some(val) = attrs.get(*key)
            && let Some(n) = to_number(val)
        {
            return Some(n);
        }
    }
    None
}

pub fn to_number(value: &Value) -> Option<f64> {
    match value {
        Value::Number(n) => n.as_f64().filter(|f| f.is_finite()),
        Value::String(s) => {
            let t = s.trim();
            if t.is_empty() {
                None
            } else {
                t.parse::<f64>().ok().filter(|f| f.is_finite())
            }
        }
        _ => None,
    }
}

fn pick<'a>(attrs: &'a Map<String, Value>, keys: &[&str]) -> Option<&'a Value> {
    for key in keys {
        if let Some(val) = attrs.get(*key) {
            let empty = val.is_null() || val.as_str() == Some("");
            if !empty {
                return Some(val);
            }
        }
    }
    None
}

fn maybe_parse_json(value: &Value) -> Option<Value> {
    let Value::String(s) = value else {
        return None;
    };
    let trimmed = s.trim();
    if trimmed.is_empty() {
        return None;
    }
    let first = trimmed.as_bytes()[0];
    if first != b'{' && first != b'[' && first != b'"' {
        return None;
    }
    serde_json::from_str::<Value>(trimmed).ok()
}

/// Peels Cursor/MCP envelopes until a payload or the original value remains.
pub fn unwrap_payload(value: &Value) -> Value {
    unwrap_payload_inner(value, 0)
}

fn unwrap_payload_inner(value: &Value, depth: usize) -> Value {
    if depth >= MAX_UNWRAP_DEPTH {
        return value.clone();
    }
    if let Some(parsed) = maybe_parse_json(value)
        && !parsed.is_null()
    {
        return unwrap_payload_inner(&parsed, depth + 1);
    }
    let Value::Object(map) = value else {
        return value.clone();
    };
    if let Some(inner) = map.get("value")
        && (map.contains_key("status") || map.contains_key("isError"))
    {
        return unwrap_payload_inner(inner, depth + 1);
    }
    if let Some(content) = map.get("content") {
        if let Some(items) = content.as_array()
            && !items.is_empty()
        {
            let blocks: Vec<Option<String>> = items.iter().map(block_text).collect();
            let texts: Vec<&String> = blocks
                .iter()
                .filter_map(|b| b.as_ref().filter(|s| !s.is_empty()))
                .collect();
            if texts.len() == 1 {
                return unwrap_payload_inner(&Value::String(texts[0].clone()), depth + 1);
            }
            if !texts.is_empty() {
                return Value::Array(
                    texts
                        .into_iter()
                        .map(|t| unwrap_payload_inner(&Value::String(t.clone()), depth + 1))
                        .collect(),
                );
            }
            if blocks.iter().any(|b| b.as_deref() == Some("")) {
                return Value::String(String::new());
            }
        }
        if let Some(s) = content.as_str()
            && !s.is_empty()
        {
            return unwrap_payload_inner(&Value::String(s.to_string()), depth + 1);
        }
    }
    if let Some(text) = map.get("text") {
        if let Some(inner_map) = text.as_object()
            && let Some(inner_text) = inner_map.get("text")
        {
            return unwrap_payload_inner(inner_text, depth + 1);
        }
        if let Some(s) = text.as_str()
            && !s.is_empty()
            && map.keys().all(|k| k == "text" || k == "type")
        {
            return unwrap_payload_inner(&Value::String(s.to_string()), depth + 1);
        }
    }
    value.clone()
}

fn block_text(block: &Value) -> Option<String> {
    if let Some(s) = block.as_str() {
        return Some(s.to_string());
    }
    let map = block.as_object()?;
    if let Some(text) = map.get("text") {
        if let Some(s) = text.as_str() {
            return Some(s.to_string());
        }
        if let Some(inner) = text.as_object().and_then(|m| m.get("text"))
            && let Some(s) = inner.as_str()
        {
            return Some(s.to_string());
        }
    }
    if let Some(s) = map.get("content").and_then(Value::as_str) {
        return Some(s.to_string());
    }
    None
}

#[derive(Debug, Clone)]
struct ChatMessage {
    role: String,
    content: String,
    tool_calls: Vec<Value>,
}

fn parse_genai_messages(
    attrs: &Map<String, Value>,
) -> (Option<Vec<ChatMessage>>, Option<Vec<ChatMessage>>) {
    let semconv_in = attrs
        .get(GENAI_SEMCONV_INPUT_KEY)
        .and_then(parse_semconv_payload);
    let semconv_out = attrs
        .get(GENAI_SEMCONV_OUTPUT_KEY)
        .and_then(parse_semconv_payload);
    if semconv_in.is_some() || semconv_out.is_some() {
        return (semconv_in, semconv_out);
    }
    (
        parse_indexed_messages(attrs, "gen_ai.prompt."),
        parse_indexed_messages(attrs, "gen_ai.completion."),
    )
}

fn parse_semconv_payload(value: &Value) -> Option<Vec<ChatMessage>> {
    let owned;
    let parsed = match maybe_parse_json(value) {
        Some(v) => {
            owned = v;
            &owned
        }
        None => value,
    };
    let arr = parsed.as_array()?;
    if arr.is_empty() {
        return None;
    }
    let mut out = Vec::new();
    for item in arr {
        let Some(obj) = item.as_object() else {
            continue;
        };
        let Some(parts) = obj.get("parts").and_then(Value::as_array) else {
            // The collector joins indexed attributes into messages that keep the rest of each key.
            let indexed = obj
                .iter()
                .map(|(key, value)| (format!("0.{key}"), value.clone()))
                .collect();
            out.extend(parse_indexed_messages(&indexed, "").unwrap_or_default());
            continue;
        };
        let role = obj
            .get("role")
            .and_then(Value::as_str)
            .unwrap_or("user")
            .to_string();
        let mut content_chunks = Vec::new();
        let mut tool_calls = Vec::new();
        for (i, part) in parts.iter().enumerate() {
            let Some(p) = part.as_object() else {
                continue;
            };
            let ptype = p.get("type").and_then(Value::as_str).unwrap_or("");
            match ptype {
                "text" | "refusal" | "reasoning" => {
                    if let Some(c) = p.get("content").and_then(Value::as_str) {
                        content_chunks.push(c.to_string());
                    }
                }
                "tool_call" => {
                    let id = p
                        .get("id")
                        .and_then(Value::as_str)
                        .filter(|s| !s.is_empty())
                        .map(ToString::to_string)
                        .unwrap_or_else(|| format!("call_{i}"));
                    let name = p
                        .get("name")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .to_string();
                    let raw_args = p.get("arguments").cloned().unwrap_or_else(|| json!({}));
                    let args = maybe_parse_json(&raw_args).unwrap_or(raw_args);
                    tool_calls.push(json!({ "id": id, "name": name, "arguments": args }));
                }
                "tool_call_response" => {
                    if let Some(resp) = p.get("response")
                        && !resp.is_null()
                        && role != "assistant"
                    {
                        let s = resp
                            .as_str()
                            .map(ToString::to_string)
                            .unwrap_or_else(|| dumps(resp));
                        content_chunks.push(s);
                    }
                }
                _ => {}
            }
        }
        out.push(ChatMessage {
            role,
            content: content_chunks.join("\n"),
            tool_calls,
        });
    }
    if out.is_empty() { None } else { Some(out) }
}

fn parse_indexed_messages(attrs: &Map<String, Value>, prefix: &str) -> Option<Vec<ChatMessage>> {
    let mut by_index: BTreeMap<usize, (Option<String>, Option<String>)> = BTreeMap::new();
    let mut calls: BTreeMap<usize, BTreeMap<usize, Map<String, Value>>> = BTreeMap::new();

    for (key, value) in attrs {
        let Some(rest) = key.strip_prefix(prefix) else {
            continue;
        };
        let parts: Vec<&str> = rest.split('.').collect();
        let Some(index) = parts.first().and_then(|s| s.parse::<usize>().ok()) else {
            continue;
        };
        let field = parts.get(1).copied().unwrap_or("");
        if field == "role" {
            by_index.entry(index).or_default().0 = Some(as_text(value));
        } else if field == "content" {
            by_index.entry(index).or_default().1 = Some(stringify_content(value));
        } else if field == "tool_calls"
            && parts.len() >= 4
            && let Ok(tc_idx) = parts[2].parse::<usize>()
        {
            let entry = calls.entry(index).or_default().entry(tc_idx).or_default();
            // `name`, or OpenInference's `tool_call.function.name`.
            let leaf = parts[parts.len() - 1];
            if leaf == "id" || leaf == "name" || leaf == "arguments" {
                entry.insert(leaf.to_string(), value.clone());
            }
        }
    }

    if by_index.is_empty() && calls.is_empty() {
        return None;
    }

    let default_role = if prefix.starts_with("gen_ai.completion") {
        "assistant"
    } else {
        "user"
    };
    let mut indices: Vec<usize> = by_index
        .keys()
        .chain(calls.keys())
        .copied()
        .collect::<HashSet<_>>()
        .into_iter()
        .collect();
    indices.sort_unstable();

    let mut out = Vec::with_capacity(indices.len());
    for idx in indices {
        let (role, content) = by_index.remove(&idx).unwrap_or((None, None));
        let tool_calls = calls
            .remove(&idx)
            .map(|tc_map| {
                tc_map
                    .into_iter()
                    .enumerate()
                    .map(|(i, (_, raw))| {
                        let id = raw
                            .get("id")
                            .and_then(Value::as_str)
                            .filter(|s| !s.is_empty())
                            .map(ToString::to_string)
                            .unwrap_or_else(|| format!("call_{i}"));
                        let name = raw
                            .get("name")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .to_string();
                        let raw_args = raw.get("arguments").cloned().unwrap_or_else(|| json!({}));
                        let args = maybe_parse_json(&raw_args).unwrap_or(raw_args);
                        json!({ "id": id, "name": name, "arguments": args })
                    })
                    .collect()
            })
            .unwrap_or_default();
        out.push(ChatMessage {
            role: role
                .filter(|r| !r.is_empty())
                .unwrap_or_else(|| default_role.to_string()),
            content: content.unwrap_or_default(),
            tool_calls,
        });
    }
    Some(out)
}

fn stringify_content(value: &Value) -> String {
    match value {
        Value::Null => String::new(),
        Value::String(s) => s.clone(),
        Value::Array(items) => {
            let mut parts = Vec::new();
            for block in items {
                if let Some(s) = block.as_str() {
                    parts.push(s.to_string());
                } else if let Some(obj) = block.as_object() {
                    if let Some(s) = obj.get("text").and_then(Value::as_str) {
                        parts.push(s.to_string());
                    } else if obj.get("type").and_then(Value::as_str) == Some("text")
                        && let Some(s) = obj.get("content").and_then(Value::as_str)
                    {
                        parts.push(s.to_string());
                    }
                }
            }
            if !parts.is_empty() {
                parts.join("\n")
            } else {
                dumps(value)
            }
        }
        other => dumps(other),
    }
}

fn messages_text(messages: &[ChatMessage]) -> String {
    let mut chunks = Vec::new();
    for m in messages {
        chunks.push(format!("{}: {}", m.role, m.content));
        for tc in &m.tool_calls {
            let name = tc.get("name").and_then(Value::as_str).unwrap_or("");
            let args = tc.get("arguments").unwrap_or(&Value::Null);
            let args_str = dumps(args);
            chunks.push(format!("  tool_call {name}({args_str})"));
        }
    }
    chunks.join("\n")
}

fn messages_to_json(messages: &[ChatMessage]) -> String {
    let arr: Vec<Value> = messages
        .iter()
        .map(|m| {
            let mut obj = Map::new();
            obj.insert("role".into(), Value::String(m.role.clone()));
            obj.insert("content".into(), Value::String(m.content.clone()));
            if !m.tool_calls.is_empty() {
                obj.insert("tool_calls".into(), Value::Array(m.tool_calls.clone()));
            }
            Value::Object(obj)
        })
        .collect();
    dumps(&arr)
}

pub fn read_input(span: &SpanRecord) -> String {
    let Some(attrs) = attrs_map(span) else {
        return String::new();
    };
    if let Some(value) = pick(attrs, INPUT_KEYS) {
        return as_text(&unwrap_payload(value));
    }
    let mut args = BTreeMap::new();
    for (k, v) in attrs {
        if let Some(arg_name) = k.strip_prefix(ARG_PREFIX) {
            args.insert(arg_name.to_string(), v.clone());
        }
    }
    if args.len() == 1
        && let Some(Value::String(s)) = args.values().next()
    {
        return s.trim().to_string();
    }
    if !args.is_empty() {
        return dumps(&args);
    }
    let (prompt, _) = parse_genai_messages(attrs);
    prompt.map(|m| messages_text(&m)).unwrap_or_default()
}

pub fn read_output(span: &SpanRecord) -> String {
    let Some(attrs) = attrs_map(span) else {
        return String::new();
    };
    if let Some(value) = pick(attrs, OUTPUT_KEYS) {
        return as_text(&unwrap_payload(value));
    }
    let (_, completion) = parse_genai_messages(attrs);
    let Some(msgs) = completion else {
        return String::new();
    };
    if msgs.is_empty() {
        return String::new();
    }
    if msgs.len() == 1 && msgs[0].tool_calls.is_empty() {
        return msgs[0].content.trim().to_string();
    }
    messages_to_json(&msgs)
}

/// The last message a model call received, the one the calls before it did not have. Empty when no
/// user or tool sent it, and `None` when the input is not a conversation.
pub fn newest_message(span: &SpanRecord) -> Option<String> {
    let (messages, _) = parse_genai_messages(attrs_map(span)?);
    let last = messages?.pop()?;
    if matches!(last.role.as_str(), "assistant" | "system") {
        return Some(String::new());
    }
    Some(last.content.trim().to_string())
}

pub fn read_expected(span: &SpanRecord) -> String {
    attrs_map(span)
        .and_then(|a| pick(a, EXPECTED_KEYS))
        .map(as_text)
        .unwrap_or_default()
}

/// Parses `overmind.eval.expectation` (`kind == "constraint"`) and `overmind.eval.intent`
/// from `span.events`, matching `overbae/services/transcripts/envelope.py`.
#[derive(Debug, Default)]
struct SpanEnvelope {
    constraints: Vec<String>,
    intent: Option<String>,
}

fn extract_span_envelope(span: &SpanRecord) -> SpanEnvelope {
    let mut out = SpanEnvelope::default();
    let Some(events_arr) = span.events.as_array() else {
        return out;
    };

    let mut ordered: Vec<(i64, &Map<String, Value>)> = Vec::new();
    for ev in events_arr {
        let Some(obj) = ev.as_object() else {
            continue;
        };
        let name = obj.get("name").and_then(Value::as_str).unwrap_or("");
        if name != EVAL_EVENT_EXPECTATION && name != EVAL_EVENT_INTENT {
            continue;
        }
        let ts = obj
            .get("time_unix_nano")
            .or_else(|| obj.get("time_ns"))
            .and_then(|v| {
                v.as_i64()
                    .or_else(|| v.as_str().and_then(|s| s.parse().ok()))
            })
            .unwrap_or(0);
        ordered.push((ts, obj));
    }
    ordered.sort_by_key(|(ts, _)| *ts);

    let mut seen_ids: HashSet<String> = HashSet::new();
    let mut expectation_count = 0usize;

    for (_, ev) in ordered {
        let name = ev.get("name").and_then(Value::as_str).unwrap_or("");
        let Some(attrs) = ev.get("attributes").and_then(Value::as_object) else {
            continue;
        };
        let version = attrs.get(EVAL_SCHEMA_VERSION_KEY).and_then(|v| {
            v.as_i64()
                .or_else(|| v.as_str().and_then(|s| s.parse::<i64>().ok()))
        });
        if version != Some(ENVELOPE_SCHEMA_VERSION) {
            continue;
        }
        let Some(raw_payload) = attrs.get(EVAL_PAYLOAD_KEY).and_then(Value::as_str) else {
            continue;
        };
        if raw_payload.len() > MAX_PAYLOAD_BYTES {
            continue;
        }
        let Ok(Value::Object(payload)) = serde_json::from_str::<Value>(raw_payload) else {
            continue;
        };

        if name == EVAL_EVENT_EXPECTATION {
            let Some(exp_id) = payload
                .get("id")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
            else {
                continue;
            };
            let kind = payload.get("kind").and_then(Value::as_str).unwrap_or("");
            if !matches!(
                kind,
                "contains" | "regex" | "schema" | "constraint" | "checkpoints"
            ) {
                continue;
            }
            let scope = payload
                .get("scope")
                .and_then(Value::as_str)
                .unwrap_or("trace");
            if !matches!(scope, "span" | "trace" | "conversation") {
                continue;
            }
            let Some(spec) = payload.get("spec") else {
                continue;
            };
            let spec_empty = match spec {
                Value::String(s) => s.is_empty(),
                Value::Array(a) => a.is_empty(),
                Value::Object(o) => o.is_empty(),
                _ => true,
            };
            if spec_empty {
                continue;
            }
            if !seen_ids.insert(exp_id.to_string()) {
                continue;
            }
            if expectation_count >= MAX_EXPECTATIONS {
                continue;
            }
            expectation_count += 1;
            if kind == "constraint"
                && let Some(spec_str) = spec.as_str()
            {
                let trimmed = spec_str.trim();
                if !trimmed.is_empty() {
                    out.constraints.push(trimmed.to_string());
                }
            }
        } else if name == EVAL_EVENT_INTENT
            && let Some(text) = payload
                .get("text")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
        {
            out.intent = Some(text.to_string());
        }
    }
    out
}

pub fn declared_constraints(span: &SpanRecord) -> Vec<String> {
    extract_span_envelope(span).constraints
}

pub fn declared_intent(span: &SpanRecord) -> String {
    if let Some(attrs) = attrs_map(span) {
        let text = first_text(attrs, INTENT_KEYS);
        if !text.is_empty() {
            return text;
        }
    }
    extract_span_envelope(span).intent.unwrap_or_default()
}

pub fn read_expectations(span: &SpanRecord) -> Vec<String> {
    let Some(attrs) = attrs_map(span) else {
        return Vec::new();
    };
    let raw = attrs
        .get("overmind.expectations")
        .or_else(|| attrs.get("expectations"));

    if let Some(val) = raw {
        let owned;
        let parsed = if let Some(s) = val.as_str() {
            if s.trim_start().starts_with('[') {
                if let Ok(v) = serde_json::from_str::<Value>(s) {
                    owned = v;
                    &owned
                } else {
                    val
                }
            } else {
                val
            }
        } else {
            val
        };
        match parsed {
            Value::String(s) => {
                let trimmed = s.trim();
                if !trimmed.is_empty() {
                    return vec![trimmed.to_string()];
                }
            }
            Value::Array(items) => {
                let texts: Vec<String> = items
                    .iter()
                    .filter_map(Value::as_str)
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
                    .map(ToString::to_string)
                    .take(MAX_EXPECTATIONS)
                    .collect();
                return texts;
            }
            _ => {}
        }
    }

    let expect = first_text(attrs, &["overmind.expect", "expect"]);
    if !expect.is_empty() {
        vec![expect]
    } else {
        Vec::new()
    }
}

pub fn read_reference(span: &SpanRecord) -> Vec<String> {
    let Some(attrs) = attrs_map(span) else {
        return Vec::new();
    };
    let Some(raw) = attrs
        .get("overmind.reference_trajectory")
        .or_else(|| attrs.get("reference_trajectory"))
    else {
        return Vec::new();
    };

    let owned;
    let value = if let Some(s) = raw.as_str() {
        match serde_json::from_str::<Value>(s) {
            Ok(v) => {
                owned = v;
                &owned
            }
            Err(_) => return Vec::new(),
        }
    } else {
        raw
    };

    let Some(items) = value.as_array() else {
        return Vec::new();
    };
    items
        .iter()
        .filter_map(|item| match item {
            Value::String(s) if !s.is_empty() => Some(s.clone()),
            Value::Object(obj) => obj
                .get("name")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
                .map(ToString::to_string),
            Value::Null => None,
            other => {
                let s = other.to_string();
                (!s.is_empty()).then_some(s)
            }
        })
        .collect()
}

/// Nearest declared intent up the arrived ancestry, else the root's input if it has
/// arrived, else `fallback` (the capability description).
pub fn read_intent(
    span: &SpanRecord,
    trace: &HashMap<&str, &SpanRecord>,
    fallback: &str,
) -> String {
    let mut node = span;
    let mut visited = HashSet::new();
    while visited.insert(node.span_id.clone()) {
        let intent = declared_intent(node);
        if !intent.is_empty() {
            return intent;
        }
        if is_root(node) {
            let input = read_input(node);
            return if !input.is_empty() {
                input
            } else {
                fallback.to_string()
            };
        }
        let Some(parent_id) = node.parent_span_id.as_deref() else {
            return fallback.to_string();
        };
        let Some(parent) = trace.get(parent_id) else {
            return fallback.to_string();
        };
        node = parent;
    }
    fallback.to_string()
}

#[cfg(test)]
mod tests {
    use super::*;
    use trace_types::SpanUsage;

    fn make_span(id: &str, parent: Option<&str>, name: &str, attrs: Value) -> SpanRecord {
        SpanRecord {
            span_id: id.into(),
            trace_id: "trace-1".into(),
            parent_span_id: parent.map(ToString::to_string),
            name: name.into(),
            kind: 1,
            start_time_ns: 1_000,
            end_time_ns: 2_000_000_000,
            duration_ns: 1_999_999_000,
            status_code: 1,
            status_message: String::new(),
            service_name: "svc".into(),
            resource_attrs: json!({}),
            scope_name: String::new(),
            scope_version: String::new(),
            attributes: attrs,
            events: json!([]),
            links: json!([]),
            usage: SpanUsage::default(),
            received_at_ms: 1_000,
        }
    }

    #[test]
    fn reads_semconv_and_unwraps_mcp_envelopes() {
        let span = make_span(
            "s1",
            None,
            "agent",
            json!({
                "overmind.input": r#"{"content": [{"type": "text", "text": "hello world"}]}"#,
                "gen_ai.output.messages": json!([
                    {"role": "assistant", "parts": [{"type": "text", "content": "  final answer  "}]}
                ]).to_string(),
            }),
        );
        assert_eq!(read_input(&span), "hello world");
        assert_eq!(read_output(&span), "final answer");
    }

    #[test]
    fn reads_indexed_genai_and_arg_inputs() {
        let span = make_span(
            "s1",
            None,
            "tool.search",
            json!({
                "overmind.arg.query": "rust evals",
                "gen_ai.completion.0.role": "assistant",
                "gen_ai.completion.0.content": "done",
            }),
        );
        assert_eq!(read_input(&span), "rust evals");
        assert_eq!(read_output(&span), "done");
        assert_eq!(classify_span_type(&span), "tool_call");
    }

    #[test]
    fn reads_the_messages_the_collector_joins_from_indexed_attributes() {
        let openllmetry = json!({
            "gen_ai.prompt.0.role": "system",
            "gen_ai.prompt.0.content": "Be brief.",
            "gen_ai.prompt.1.role": "user",
            "gen_ai.prompt.1.content": "Refund order 42",
            "gen_ai.completion.0.role": "assistant",
            "gen_ai.completion.0.tool_calls.0.name": "refund",
            "gen_ai.completion.0.tool_calls.0.arguments": r#"{"id": 42}"#,
        });
        let openinference = json!({
            "llm.input_messages.0.message.role": "system",
            "llm.input_messages.0.message.content": "Be brief.",
            "llm.input_messages.1.message.role": "user",
            "llm.input_messages.1.message.content": "Refund order 42",
            "llm.output_messages.0.message.role": "assistant",
            "llm.output_messages.0.message.tool_calls.0.tool_call.function.name": "refund",
            "llm.output_messages.0.message.tool_calls.0.tool_call.function.arguments": r#"{"id": 42}"#,
        });
        for sent in [openllmetry, openinference] {
            let stored = trace_types::semconv::normalize_attributes(sent.as_object().unwrap());
            let span = make_span("s1", None, "chat", Value::Object(stored));
            assert_eq!(
                read_input(&span),
                "system: Be brief.\nuser: Refund order 42"
            );
            assert_eq!(newest_message(&span).as_deref(), Some("Refund order 42"));
            let output: Value = serde_json::from_str(&read_output(&span)).unwrap();
            let call = &output[0]["tool_calls"][0];
            assert_eq!(call["name"], "refund");
            assert_eq!(call["arguments"], json!({ "id": 42 }));
        }
    }

    #[test]
    fn intent_walks_ancestry_to_root() {
        let root = make_span(
            "r",
            None,
            "root",
            json!({ "overmind.input": "book a flight to Lisbon" }),
        );
        let child = make_span("c", Some("r"), "llm", json!({}));
        let trace = HashMap::from([("r", &root), ("c", &child)]);
        assert_eq!(
            read_intent(&child, &trace, "fallback"),
            "book a flight to Lisbon"
        );
    }

    #[test]
    fn extracts_constraint_events_and_reference() {
        let mut span = make_span(
            "s1",
            None,
            "root",
            json!({
                "overmind.reference_trajectory": r#"["search", {"name": "book"}]"#,
                "overmind.expectations": r#"["be polite", "be concise"]"#,
            }),
        );
        span.events = json!([
            {
                "name": "overmind.eval.expectation",
                "time_unix_nano": 100,
                "attributes": {
                    "overmind.eval.schema_version": 1,
                    "overmind.eval.payload": r#"{"id": "e1", "kind": "constraint", "spec": "include price", "scope": "span"}"#
                }
            },
            {
                "name": "overmind.eval.intent",
                "time_unix_nano": 101,
                "attributes": {
                    "overmind.eval.schema_version": 1,
                    "overmind.eval.payload": r#"{"text": "quote the cheapest flight"}"#
                }
            }
        ]);
        assert_eq!(read_reference(&span), vec!["search", "book"]);
        assert_eq!(read_expectations(&span), vec!["be polite", "be concise"]);
        assert_eq!(declared_constraints(&span), vec!["include price"]);
        assert_eq!(declared_intent(&span), "quote the cheapest flight");
    }
}
