"""What the platform already observed about a capability, gathered for the wizard payload."""

from __future__ import annotations

import datetime as dt
from typing import Any

from django.utils import timezone

from overbae.services import otel_collector
from overbae.services.tool_names import canonical_tool_name

_TRACE_WINDOW_DAYS = 30
_TOOL_CAP = 15


def _tools(usage: dict[str, Any]) -> list[dict[str, Any]]:
    """Call and error volume per tool, under one name for each spelling."""
    counts: dict[str, dict[str, Any]] = {}
    for tool in usage.get("tools", []):
        entry = counts.setdefault(
            canonical_tool_name(tool["name"]), {"name": tool["name"], "calls": 0, "error_calls": 0}
        )
        entry["calls"] += int(tool.get("calls") or 0)
        entry["error_calls"] += int(tool.get("errors") or 0)
    ranked = sorted(counts.values(), key=lambda row: row["calls"], reverse=True)
    return ranked[:_TOOL_CAP]


def _traces(usage: dict[str, Any]) -> dict[str, Any]:
    runs, errors = int(usage.get("runs") or 0), int(usage.get("errorRuns") or 0)
    traces = {
        "window_days": _TRACE_WINDOW_DAYS,
        "n": runs,
        "errors": errors,
        "error_rate": round(errors / runs, 3) if runs else None,
    }
    if runs:
        traces["avg_duration_ms"] = round(usage["avgDurationMs"], 1)
        traces["p95_duration_ms"] = round(usage["p95DurationMs"], 1)
    return traces


def collect_capability_context(capability) -> dict[str, Any]:
    """The capability-card flow, usage over all its traces, and recent runs and tool volume."""
    # Lazy: this pulls in Django app machinery that cycles at module load, because
    # settings-time consumers such as finetuning_runner import this package.
    from overbae.services.codebase.flow import build_capability_flow  # noqa: PLC0415

    flow = build_capability_flow(capability)
    since = timezone.now() - dt.timedelta(days=_TRACE_WINDOW_DAYS)
    try:
        total = otel_collector.capability_usage(capability.project_id, capability.pk)
        recent = otel_collector.capability_usage(
            capability.project_id, capability.pk, int(since.timestamp() * 1e9)
        )
    except otel_collector.CollectorError:
        # What the traces show stays unknown; the rest of the context does not need them.
        usage = traces = tools = None
    else:
        usage = {
            "llm_calls": int(total.get("llmCalls") or 0),
            "tool_calls": int(total.get("toolCalls") or 0),
            "prompt_tokens": int(total.get("inputTokens") or 0),
            "completion_tokens": int(total.get("outputTokens") or 0),
            "models_used": {row["name"]: int(row["calls"]) for row in total.get("models", [])},
        }
        traces = _traces(recent)
        tools = _tools(recent)
    return {
        "capability_id": str(capability.id),
        "name": capability.name,
        "task": flow.get("task") or "",
        "domain": flow.get("domain") or "",
        "modality": flow.get("modality") or "",
        "current_model": flow.get("model") or "",
        "declared_tools": [
            t.get("name") for t in (flow.get("tool_spec") or []) if isinstance(t, dict)
        ],
        "failure_modes": flow.get("failure_modes") or [],
        "success_criteria": flow.get("success_criteria") or [],
        "usage": usage,
        "traces": traces,
        "graph_tools": tools,
    }


__all__ = ["collect_capability_context"]
