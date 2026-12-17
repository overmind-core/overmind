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
    for action in context.get("actions", []):
        if (
            action.get("compacted")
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
        results.append(json.dumps(content, default=str))
        history.append({key: action[key] for key in ("id", "operation", "state") if key in action})
    messages.append(
        {"role": "user", "content": json.dumps({**context, "actions": history}, default=str)}
    )
    # A previous projection may have hidden IDs that a later provider turn reused.
    uniquify_tool_call_ids([call for calls, _ in reversed(rounds.values()) for call in calls])
    for calls, results in rounds.values():
        messages.append(assistant_message(calls))
        messages.extend(
            make_tool_result_message(call.name, content, call.id)
            for call, content in zip(calls, results, strict=True)
        )
    return messages
