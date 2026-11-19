import json

import tiktoken
from django.db.models import Q

from agent_runtime.observations import compact
from overbae.core.errors import InputValidationError
from overbae.models import ResearchAction
from overbae.services import context_graph


def brief(agent):
    assignment = agent.assignment
    instructions = [
        {
            "event": event.pk,
            "text": event.payload.get("instructions") or event.payload.get("message"),
        }
        for event in assignment.events.filter(
            Q(kind="resumed") | Q(kind="agent_message", payload__sender="user")
        ).order_by("pk")
    ]
    return {
        "objective": assignment.specification["objective"],
        "task": assignment.specification["task"],
        "acceptance": assignment.specification["acceptance"],
        "constraints": assignment.specification["constraints"],
        "your_task": agent.task,
        "user_instructions": instructions,
        "working_notes": {"text": agent.notes, "authority": "agent_report"},
    }


def history(agent, request):
    actions = ResearchAction.objects.filter(agent__assignment=agent.assignment).exclude(
        tool__in={"history", "inspect_action"}
    )
    actions = actions.filter(tool=request.tool) if request.tool else actions.exclude(tool="model")
    if request.state:
        actions = actions.filter(state=request.state)
    if request.query:
        actions = actions.filter(
            Q(arguments__icontains=request.query) | Q(result__icontains=request.query)
        )
    page = list(
        actions.order_by("created_at", "pk")[request.offset : request.offset + request.limit + 1]
    )
    return {
        "actions": [
            {
                "receipt": str(action.pk),
                "agent": str(action.agent_id),
                "tool": action.tool,
                "state": action.state,
                "arguments": compact(action.arguments, text_limit=1000, items=8)
                if action.tool != "model"
                else {"model": action.arguments.get("model")},
                "result": compact(action.result, text_limit=2000, items=8),
            }
            for action in page[: request.limit]
        ],
        "next_offset": request.offset + request.limit if len(page) > request.limit else None,
        "detail_tool": "inspect_action",
    }


def journal(agent):
    actions = agent.actions.exclude(tool__in={"model", "history", "inspect_action", "wait"})
    failures = actions.filter(state__in={"failed", "unknown", "denied"}).order_by("-created_at")
    return {
        "retained_actions": actions.count(),
        "recent_failures": [
            {
                "receipt": str(action.pk),
                "tool": action.tool,
                "operation": action.arguments.get("operation") or action.arguments.get("name"),
                "state": action.state,
                "error": compact(action.result, text_limit=800, items=5),
            }
            for action in failures[:8]
        ],
        "recall": "Use history to search retained actions by query, tool or state; inspect_action reads exact full receipts. Failed attempts remain evidence even after later success. Working notes are agent reports, not verified facts.",
    }


def token_count(history, tools):
    # Exact Responses items replace the normalized assistant fields on the wire.
    projected = [
        {"_responses_output": message["_responses_output"]}
        if message.get("_responses_output")
        else message
        for message in history
    ]
    return len(
        tiktoken.get_encoding("o200k_base").encode(context_graph.canonical([projected, tools]))
    )


def fit(history, tools, *, limit=120000, target=24000):
    # Fixed tool schemas must not displace the recent execution receipts on every turn.
    target = min(target + token_count([], tools), limit)
    if token_count(history, tools) <= target:
        return history
    # Retain the objective and current brief verbatim; prune only complete tool-call turns.
    turns = [index for index, message in enumerate(history) if message.get("role") == "assistant"]
    candidate = history
    for count, boundary in enumerate(turns[1:], 1):
        candidate = (
            history[:2]
            + [
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "archived_turns": count,
                            "history_tool": "history",
                            "instruction": "Earlier turns remain in retained action receipts. Consult the current working brief and search history for previous decisions, implementations or failures before repeating work.",
                        }
                    ),
                }
            ]
            + history[boundary:]
        )
        if token_count(candidate, tools) <= target:
            return candidate
    if token_count(candidate, tools) <= limit:
        return candidate
    raise InputValidationError(
        "The objective, current evidence and latest complete turn exceed the context budget; no conversation or notes were reset"
    )
