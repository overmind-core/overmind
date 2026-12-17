"""The model calls of one trace and what they used. A call counts once, however many spans
report it, and what no span reported stays ``None``."""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from overbae.services.span_pricing import COMPLETION_TOKEN_KEYS, PROMPT_TOKEN_KEYS
from overbae.services.spans import Span

# Precedence mirrors the Console's ``transformSpan`` and ``overmind_attrs.py``; ``gen_ai.*``
# and ``llm.usage.*`` are connector fallbacks.
_TOTAL_KEYS = (
    "genai.total_tokens",
    "genai.usage.total_tokens",
    "llm.usage.total_tokens",
    "gen_ai.usage.total_tokens",
)
_PROMPT_KEYS = ("genai.prompt_tokens", "genai.usage.prompt_tokens", "gen_ai.usage.input_tokens")
_COMPLETION_KEYS = (
    "genai.completion_tokens",
    "genai.usage.completion_tokens",
    "gen_ai.usage.output_tokens",
)
_COST_KEYS = ("cost", "response_cost", "gen_ai.usage.cost", "genai.cost", "overmind.cost")
_MODEL_KEYS = (
    "genai.model",
    "gen_ai.request.model",
    "gen_ai.response.model",
    "genai.response.model",
    "llm.model",
    "model",
)
_CACHE_WRITE_KEYS = (
    "genai.cache_write_tokens",
    "gen_ai.usage.cache_creation.input_tokens",
    "gen_ai.usage.cache_write.input_tokens",
)
_REASONING_KEYS = (
    "genai.reasoning_tokens",
    "gen_ai.usage.reasoning_tokens",
    "gen_ai.usage.output_tokens.reasoning",
    "llm.token_count.completion_details.reasoning",
)


@dataclass
class _Report:
    """One span's account of a call."""

    span: Span
    facts: dict[str, Any]

    @property
    def tokens(self) -> int | None:
        reported = _first_float(self.facts, *_TOTAL_KEYS)
        if reported is not None:
            return int(round(reported))
        total = (_first_float(self.facts, *_PROMPT_KEYS) or 0.0) + (
            _first_float(self.facts, *_COMPLETION_KEYS) or 0.0
        )
        return int(round(total)) if total > 0 else None

    @property
    def cost(self) -> float | None:
        return _first_float(self.facts, *_COST_KEYS)

    @property
    def model(self) -> str | None:
        for key in _MODEL_KEYS:
            value = self.facts.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None

    @property
    def response_id(self) -> str | None:
        value = self.facts.get("gen_ai.response.id")
        return value if isinstance(value, str) and value else None

    @property
    def rank(self) -> tuple:
        """The report that says most sorts first."""
        duration = (self.span.end_time_ns or 0) - (self.span.start_time_ns or 0)
        return (self.cost is None, self.model is None, duration)

    def overlaps(self, other: _Report) -> bool:
        return (self.span.start_time_ns or 0) < (other.span.end_time_ns or 0) and (
            other.span.start_time_ns or 0
        ) < (self.span.end_time_ns or 0)


def _first_float(facts: dict, *keys: str) -> float | None:
    """The first finite number among ``keys``; exporters send text such as "n/a" or "1e999"."""
    for key in keys:
        raw = facts.get(key)
        if raw in (None, ""):
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(value):
            return value
    return None


def _first_int(facts: dict, keys: Iterable[str]) -> int | None:
    value = _first_float(facts, *keys)
    return int(round(value)) if value is not None else None


def _calls(spans: Iterable[Span]) -> list[_Report]:
    """Double instrumentation (a framework instrumentor beside a provider one) reports the
    same call twice: as parent and child, or, because each instrumentor keeps its own context
    chain, as two spans anywhere in the tree. Two spans that both carry a provider response ID
    are one call exactly when the IDs match. Otherwise twins come from different scopes, with
    the same token total and overlapping windows; spans without a scope name never merge on
    that evidence. The report that carries cost and model stands for the call."""
    reports = [
        _Report(span, {**(span.attributes or {}), **span.usage})
        for span in sorted(spans, key=lambda span: span.start_time_ns or 0)
        if span.usage is not None
    ]
    # A child that carries only a response ID measures nothing, so its parent's report stays.
    measured_below = {
        report.span.parent_span_id
        for report in reports
        if report.span.parent_span_id and (report.tokens is not None or report.cost is not None)
    }
    leaves = [report for report in reports if report.span.span_id not in measured_below]
    position = {report.span.span_id: index for index, report in enumerate(leaves)}

    by_response: dict[str, _Report] = {}
    found: list[_Report] = []
    for report in leaves:
        response = report.response_id
        if response is None:
            found.append(report)
        elif response not in by_response:
            by_response[response] = report
        else:
            prior = by_response[response]
            best, other = sorted((prior, report), key=lambda item: item.rank)
            # One may report the tokens and the other the cost: keep both facts.
            by_response[response] = _Report(best.span, {**other.facts, **best.facts})
            position[best.span.span_id] = min(
                position[prior.span.span_id], position[report.span.span_id]
            )
    found.extend(by_response.values())

    calls: list[_Report] = []
    same_total: dict[int, list[_Report]] = {}
    for report in found:
        if report.tokens is not None and report.span.scope_name:
            same_total.setdefault(report.tokens, []).append(report)
        else:
            calls.append(report)
    for twins in same_total.values():
        kept: list[_Report] = []
        # A span without an ID stands for one call, so it absorbs at most one response ID.
        absorbed: set[str] = set()
        for report in sorted(twins, key=lambda item: item.rank):
            response = report.response_id
            twin = next(
                (
                    other
                    for other in kept
                    if other.span.scope_name != report.span.scope_name
                    and report.overlaps(other)
                    and not (response and (other.response_id or other.span.span_id in absorbed))
                ),
                None,
            )
            if twin is None:
                kept.append(report)
            elif response:
                absorbed.add(twin.span.span_id)
        calls.extend(kept)
    return sorted(calls, key=lambda report: position[report.span.span_id])


def trace_receipt(spans: Iterable[Span]) -> list[dict[str, Any]]:
    """One row per model call of the trace, in start order."""
    return [
        {
            "span_id": call.span.span_id,
            "name": call.span.name,
            "model": call.model,
            "total_tokens": call.tokens,
            "total_cost": call.cost,
            "input_tokens": _first_int(call.facts, PROMPT_TOKEN_KEYS),
            "output_tokens": _first_int(call.facts, COMPLETION_TOKEN_KEYS),
            # Never folded into ``total_tokens``.
            "cache_read_tokens": _first_int(call.facts, ("genai.cache_read_tokens",)),
            "cache_write_tokens": _first_int(call.facts, _CACHE_WRITE_KEYS),
            "reasoning_tokens": _first_int(call.facts, _REASONING_KEYS),
        }
        for call in _calls(spans)
    ]


def trace_totals(receipt: list[dict[str, Any]]) -> dict[str, Any]:
    """The receipt's sums, and the model of its first call that names one."""
    totals: dict[str, Any] = {}
    for key in ("total_tokens", "total_cost", "cache_read_tokens"):
        values = [call[key] for call in receipt if call[key] is not None]
        totals[key] = sum(values) if values else None
    totals["model"] = next((call["model"] for call in receipt if call["model"]), None)
    return totals
