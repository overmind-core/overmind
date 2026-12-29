//! What a span belongs to: a group, a capability and a conversation.

use serde_json::Value;

use crate::semconv::GEN_AI_CONVERSATION_ID;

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
}
