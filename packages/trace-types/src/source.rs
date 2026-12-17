use std::ops::ControlFlow;

use anyhow::Result;
use serde_json::{Map, Value};

use crate::{model::SpanRecord, semconv::GEN_AI_CONVERSATION_ID};

/// What a reader takes together: a trace, or a signal group (see [`group_key`]).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SpanKey {
    Trace,
    Group,
}

/// A trace or group, placed by its latest change. Changes only grow, so a reader that keeps the
/// last one it finished misses nothing. The default comes before every change.
#[derive(Debug, Clone, Default, PartialEq, Eq, PartialOrd, Ord)]
pub struct Change {
    pub seq: i64,
    pub key: String,
}

impl Change {
    /// After every key that changed at `seq`.
    pub fn end_of(seq: i64) -> Self {
        Self {
            seq,
            key: char::MAX.to_string(),
        }
    }
}

/// Where a stored span is and how much it weighs, so that readers can load few large spans or many
/// small ones.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SpanRef {
    pub span_id: String,
    /// The row that holds it, until the span is replaced.
    pub row: i64,
    pub bytes: i64,
}

/// A span that live scoring may have to score.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ScoreCandidate {
    pub span: SpanRef,
    pub trace_id: String,
    pub change_seq: i64,
    /// It has a final score from before its latest change.
    pub scored: bool,
    /// Of all the trace's spans.
    pub trace_bytes: i64,
}

pub trait SpanSource: Send + Sync {
    /// The latest change, or `None` while the store cannot tell what changed.
    fn latest_change(&self) -> Result<Option<i64>>;

    /// Keys that changed after `after`, up to and including `until`, in order of their latest
    /// change. Only spans received since `since_received_ms` count.
    fn changed(
        &self,
        key: SpanKey,
        after: &Change,
        until: &Change,
        since_received_ms: i64,
        limit: usize,
    ) -> Result<Vec<Change>>;

    /// The signal groups with the latest spans, newest first, until they hold `spans` spans.
    fn latest_groups(&self, since_received_ms: i64, spans: usize) -> Result<Vec<String>>;

    /// Hands over each span of `keys` in order of start time and span ID. The spans never sit in
    /// memory together.
    fn for_each_span(
        &self,
        key: SpanKey,
        keys: &[String],
        since_received_ms: i64,
        visit: &mut dyn FnMut(SpanRecord) -> ControlFlow<()>,
    ) -> Result<()>;
}

/// The conversation when the span names one, else the trace.
pub fn group_key(attributes: &Value, trace_id: &str) -> String {
    let conversation = attributes
        .get(GEN_AI_CONVERSATION_ID)
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|id| !id.is_empty());
    match conversation {
        Some(id) => format!("conversation:{id}"),
        None => format!("trace:{trace_id}"),
    }
}

const CAPABILITY_KEY: &str = "overmind.capability.id";
/// Older SDK builds send `overmind.conversation.id`.
const SESSION_KEYS: [&str; 3] = [
    GEN_AI_CONVERSATION_ID,
    "conversation.id",
    "overmind.conversation.id",
];
const RESOURCE_SESSION_KEYS: [&str; 2] = [GEN_AI_CONVERSATION_ID, "conversation.id"];
/// The longest attribute, as JSON, that a filter or a count may read.
const LABEL_BYTES: usize = 512;

fn first_text(attributes: &Value, keys: &[&str]) -> Option<String> {
    keys.iter()
        .filter_map(|key| match attributes.get(key)? {
            Value::Null => None,
            Value::String(text) => Some(text.clone()),
            other => Some(other.to_string()),
        })
        .find(|text| !text.is_empty())
}

/// The span's own capability, else the one its process named on the resource.
pub fn span_capability(attributes: &Value, resource: &Value) -> Option<String> {
    first_text(attributes, &[CAPABILITY_KEY]).or_else(|| first_text(resource, &[CAPABILITY_KEY]))
}

/// The conversation that sessions list the span under. Signals group by [`group_key`], which
/// takes the standard attribute only.
pub fn span_session(attributes: &Value, resource: &Value) -> Option<String> {
    first_text(attributes, &SESSION_KEYS).or_else(|| first_text(resource, &RESOURCE_SESSION_KEYS))
}

/// Whether a value is short enough for `span_labels`.
pub fn is_label(value: &Value) -> bool {
    match value {
        Value::String(text) => text.len() <= LABEL_BYTES,
        Value::Array(_) | Value::Object(_) => value.to_string().len() <= LABEL_BYTES,
        _ => true,
    }
}

/// The attributes without prompts, outputs and other long values.
pub fn span_labels(attributes: &Value) -> Value {
    let kept: Map<String, Value> = attributes
        .as_object()
        .into_iter()
        .flatten()
        .filter(|(_, value)| is_label(value))
        .map(|(key, value)| (key.clone(), value.clone()))
        .collect();
    Value::Object(kept)
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;

    #[test]
    fn group_key_prefers_conversation_id_over_trace_id() {
        let key = |attributes: Value| group_key(&attributes, "0af7");
        assert_eq!(
            key(json!({ "gen_ai.conversation.id": " conv-42 " })),
            "conversation:conv-42"
        );
        assert_eq!(key(json!({ "gen_ai.conversation.id": "   " })), "trace:0af7");
        assert_eq!(key(json!({ "conversation.id": "legacy" })), "trace:0af7");
    }

    #[test]
    fn labels_leave_out_long_values() {
        let labels = span_labels(&json!({
            "gen_ai.tool.name": "search",
            "gen_ai.usage.input_tokens": 12,
            "overmind.input": "x".repeat(LABEL_BYTES + 1),
            "gen_ai.input.messages": [{ "content": "x".repeat(LABEL_BYTES) }],
        }));
        assert_eq!(
            labels,
            json!({ "gen_ai.tool.name": "search", "gen_ai.usage.input_tokens": 12 })
        );
    }
}
