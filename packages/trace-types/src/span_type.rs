use serde_json::{Map, Value};

const TOOL_NAME_HINTS: &[&str] = &["tool", "function_call", "function.call", "execute_tool"];

/// The type an eval matrix row names: `llm_call`, `tool_call`, `retrieval`, `workflow`, or a tag
/// of the sender's own. Everything unmatched is an `llm_call`.
pub fn classify_span_type(name: &str, attributes: &Map<String, Value>) -> String {
    let text = |key: &str| {
        attributes
            .get(key)
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|value| !value.is_empty())
    };
    if let Some(explicit) = ["overmind.span.type", "overmind.span_type", "type"]
        .iter()
        .find_map(|key| text(key))
    {
        // The wire uses the shorter names.
        return match explicit {
            "llm" => "llm_call",
            "tool" => "tool_call",
            other => other,
        }
        .to_string();
    }
    if let Some(kind) = text("openinference.span.kind") {
        match kind.to_ascii_lowercase().as_str() {
            "llm" | "embedding" => return "llm_call".to_string(),
            "tool" => return "tool_call".to_string(),
            "retriever" | "reranker" => return "retrieval".to_string(),
            "chain" | "agent" | "guardrail" | "evaluator" => return "workflow".to_string(),
            _ => {}
        }
    }
    let runs_a_tool = text("gen_ai.operation.name")
        .is_some_and(|operation| operation.eq_ignore_ascii_case("execute_tool"))
        || ["tool.name", "gen_ai.tool.name"]
            .iter()
            .any(|key| text(key).is_some());
    let name = name.to_ascii_lowercase();
    if runs_a_tool || TOOL_NAME_HINTS.iter().any(|hint| name.contains(hint)) {
        return "tool_call".to_string();
    }
    "llm_call".to_string()
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;

    #[test]
    fn wire_names_and_instrumentor_kinds_become_matrix_types() {
        for (name, attributes, expected) in [
            ("chat", json!({ "overmind.span.type": "llm" }), "llm_call"),
            ("chat", json!({ "overmind.span.type": "tool" }), "tool_call"),
            (
                "run",
                json!({ "overmind.span.type": "entry_point" }),
                "entry_point",
            ),
            (
                "run",
                json!({ "openinference.span.kind": "CHAIN" }),
                "workflow",
            ),
            (
                "run",
                json!({ "gen_ai.operation.name": "execute_tool" }),
                "tool_call",
            ),
            ("run", json!({ "gen_ai.tool.name": "search" }), "tool_call"),
            ("run", json!({ "overmind.span_type": "tool_call" }), "tool_call"),
            ("run", json!({ "type": "tool_call" }), "tool_call"),
            ("run", json!({ "openinference.span.kind": "RETRIEVER" }), "retrieval"),
            ("run", json!({ "openinference.span.kind": "TOOL" }), "tool_call"),
            ("a_tool", json!({ "openinference.span.kind": "LLM" }), "llm_call"),
            (
                "run",
                json!({ "overmind.span.type": "retrieval", "openinference.span.kind": "LLM" }),
                "retrieval",
            ),
            ("call_tool", json!({}), "tool_call"),
            ("anything", json!({}), "llm_call"),
        ] {
            let attributes = attributes.as_object().unwrap();
            assert_eq!(
                classify_span_type(name, attributes),
                expected,
                "{name} {attributes:?}"
            );
        }
    }
}
