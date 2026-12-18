import json

from agent_runtime.hermes.tool_round import (
    ToolCall,
    assistant_message,
    make_tool_result_message,
    uniquify_tool_call_ids,
)


def messages(packet):
    context = packet["context"]
    messages = [
        {
            "role": "system",
            "content": packet.get("system_prompt")
            or packet.get("decision_contract", {}).get("instructions", ""),
        }
    ]
    # Only replay complete pairs from the caller's current, authorized projection.
    history = []
    rounds = {}
    seen = {}
    for action in context.get("actions", []):
        if (
            action.get("compacted")
            or str(action.get("tool_call_id", "")).startswith("answer_")
            or not action.get("round")
            or not action.get("tool_call_id")
            or not action.get("operation")
            or "result" not in action
            or not isinstance(action.get("parameters"), dict)
            or action["parameters"].get("compacted")
            or action["parameters"].get("invalid_call")
        ):
            history.append(action)
            continue
        calls, results = rounds.setdefault(action["round"], ([], []))
        name = action["operation"]
        calls.append(
            ToolCall(action["tool_call_id"], name, json.dumps(action["parameters"], default=str))
        )
        content = {
            key: value
            for key, value in action.items()
            if key not in {"parameters", "tool_call_id", "round"}
        }
        if action.get("state") == "succeeded" and action.get("id"):
            key = json.dumps(
                [name, action["parameters"], action["result"]], default=str, sort_keys=True
            )
            if action.get("read_progress") and key in seen:
                content["result"] = {"same_as": seen[key]}
            else:
                seen[key] = action["id"]
        results.append(json.dumps(content, default=str))
    # The receipt store keeps the full catalogue. The model already has the selected schemas.
    selected = packet.get("decision_contract", {}).get("operations", {})
    view = {**context, "actions": history}
    if "operations" in context:
        view["operations"] = [
            {key: item[key] for key in ("name", "effect", "required") if key in item}
            for item in context["operations"]
            if item.get("name") not in selected
        ]
    # Keep the authorized conversation prefix stable. Only the trailing snapshot changes each turn.
    opening = {
        key: view.pop(key)
        for key in (
            "actor",
            "objective",
            "root_objective",
            "requested_outcome",
            "as_of",
            "event",
            "instructions",
            "user_mentions",
            "limits",
            "handoff",
            "source_bindings",
        )
        if key in view
    }
    messages.append(
        {"role": "user", "content": json.dumps(opening, default=str, separators=(",", ":"))}
    )
    # A previous projection may have hidden IDs that a later provider turn reused.
    uniquify_tool_call_ids([call for calls, _ in reversed(rounds.values()) for call in calls])
    for calls, results in rounds.values():
        messages.append(assistant_message(calls))
        messages.extend(
            make_tool_result_message(call.name, content, call.id)
            for call, content in zip(calls, results, strict=True)
        )
    if view:
        messages.append(
            {"role": "user", "content": json.dumps(view, default=str, separators=(",", ":"))}
        )
    return messages
