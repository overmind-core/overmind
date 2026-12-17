"""One recorded operation of a trace, as the backend reads it from the collector. The collector
stores it; nothing here is saved."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

from django.db import models

from overbae.api import overmind_attrs as oc_attrs
from overbae.models import Capability
from overbae.services.span_pricing import stamp_span_cost

# Every attribute key the usage, cost and model readers accept.
USAGE_ATTR_KEYS = (
    "genai.total_tokens",
    "genai.usage.total_tokens",
    "llm.usage.total_tokens",
    "gen_ai.usage.total_tokens",
    "genai.prompt_tokens",
    "genai.usage.prompt_tokens",
    "gen_ai.usage.input_tokens",
    "genai.completion_tokens",
    "genai.usage.completion_tokens",
    "gen_ai.usage.output_tokens",
    "genai.cache_read_tokens",
    "cost",
    "response_cost",
    "gen_ai.usage.cost",
    "genai.cost",
    "overmind.cost",
    "genai.model",
    "gen_ai.request.model",
    "gen_ai.response.model",
    "genai.response.model",
    "llm.model",
    "model",
    # Two instrumentors reporting one call carry the same provider response ID.
    "gen_ai.response.id",
)
# Retrievals ground a response in external state just like tool invocations.
TOOL_OPERATION_TYPES = frozenset({"tool_call", "tool", "retrieval"})


class SpanType(models.TextChoices):
    LLM_CALL = "llm_call"
    TOOL_CALL = "tool_call"
    RETRIEVAL = "retrieval"
    WORKFLOW = "workflow"


def usage_slice(attributes: dict | None) -> dict | None:
    """The usage, cost and model attributes of a span."""
    if not attributes:
        return None
    out = {key: attributes[key] for key in USAGE_ATTR_KEYS if attributes.get(key) is not None}
    return out or None


def is_tool_operation(span_type) -> bool:
    return str(span_type or "") in TOOL_OPERATION_TYPES


@dataclass(eq=False)
class Span:
    span_id: str
    trace_id: str = ""
    project_id: UUID | str | None = None
    parent_span_id: str | None = None
    span_type: str = SpanType.LLM_CALL
    operation: str = ""
    name: str = ""
    # OTel SpanKind: 0=UNSPECIFIED 1=INTERNAL 2=SERVER 3=CLIENT 4=PRODUCER 5=CONSUMER
    kind: int = 0
    start_time_ns: int = 0
    end_time_ns: int = 0
    duration_ns: int = 0
    # OTel StatusCode: 0=UNSET 1=OK 2=ERROR
    status_code: int = 0
    status_message: str = ""
    service_name: str = ""
    resource_attrs: dict[str, Any] = field(default_factory=dict)
    scope_name: str = ""
    scope_version: str = ""
    attributes: dict[str, Any] = field(default_factory=dict)
    usage: dict[str, Any] | None = None
    events: list[dict[str, Any]] = field(default_factory=list)
    links: list[dict[str, Any]] = field(default_factory=list)
    # Set only for a current capability of the project.
    capability: Capability | None = None
    # The final evaluation: {metrics, score, trajectory?}.
    eval_attributes: dict[str, Any] = field(default_factory=dict)
    received_at: datetime | None = None

    def __post_init__(self):
        if self.usage is None:
            self.usage = usage_slice(self.attributes)

    @property
    def is_root(self) -> bool:
        return self.parent_span_id in (None, "")

    @property
    def capability_id(self) -> UUID | None:
        return self.capability.pk if self.capability else None


# canonical key → alias priority order. Applied via setdefault so native keys
# win; lets OTel GenAI semconv and OpenInference spans land with usable evidence.
_GENAI_COALESCE: dict[str, tuple[str, ...]] = {
    oc_attrs.LLM_MODEL: ("gen_ai.request.model", "gen_ai.model", "llm.model_name"),
    oc_attrs.LLM_RESPONSE_MODEL: ("gen_ai.response.model",),
    oc_attrs.LLM_PROVIDER: ("gen_ai.provider.name", "gen_ai.system", "llm.provider", "llm.system"),
    oc_attrs.LLM_USAGE_PROMPT_TOKENS: (
        "gen_ai.usage.input_tokens",
        "gen_ai.usage.prompt_tokens",
        "llm.token_count.prompt",
    ),
    oc_attrs.LLM_USAGE_COMPLETION_TOKENS: (
        "gen_ai.usage.output_tokens",
        "gen_ai.usage.completion_tokens",
        "llm.token_count.completion",
    ),
    oc_attrs.LLM_USAGE_TOTAL_TOKENS: ("gen_ai.usage.total_tokens", "llm.token_count.total"),
    oc_attrs.LLM_CACHE_READ_TOKENS: (
        "gen_ai.usage.cache_read.input_tokens",
        "gen_ai.usage.cache_read_input_tokens",
        "gen_ai.usage.cache_read_tokens",
        "llm.token_count.prompt_details.cache_read",
    ),
    # The reported-cost keys the trace readers accept, so the rollup counts them too.
    oc_attrs.LLM_COST: (
        "gen_ai.usage.cost",
        "llm.usage.total_cost",
        "overmind.cost",
        "cost",
        "response_cost",
    ),
    oc_attrs.TOOL_NAME: ("gen_ai.tool.name",),
    oc_attrs.INPUT_DATA: ("overmind.input", "input.value"),
    oc_attrs.OUTPUT_DATA: ("overmind.output", "output.value"),
}


def coalesce_genai_attrs(attrs: dict[str, Any]) -> dict[str, Any]:
    for canonical, aliases in _GENAI_COALESCE.items():
        for alias in aliases:
            value = attrs.get(alias)
            if value is not None and value != "":
                attrs.setdefault(canonical, value)
                break
    return attrs


# Last-resort hints for classify_span_type, when neither an explicit tag nor a
# GenAI ``execute_tool`` marker is present.
_TOOL_NAME_HINTS = ("tool", "function_call", "function.call", "execute_tool")
# Third-party instrumentors (openinference: langchain, llama-index, ...) stamp
# their own kind taxonomy.
_OPENINFERENCE_SPAN_TYPES = {
    "llm": SpanType.LLM_CALL,
    "embedding": SpanType.LLM_CALL,
    "tool": SpanType.TOOL_CALL,
    "retriever": SpanType.RETRIEVAL,
    "reranker": SpanType.RETRIEVAL,
    "chain": SpanType.WORKFLOW,
    "agent": SpanType.WORKFLOW,
    "guardrail": SpanType.WORKFLOW,
    "evaluator": SpanType.WORKFLOW,
}


def classify_span_type(span_name: str, attrs: dict[str, Any]) -> str:
    """The type an eval matrix row names, as the collector's ``classify_span_type`` decides it.
    Everything unmatched is an ``llm_call``, so that type is not evidence of one."""
    explicit = attrs.get(oc_attrs.SPAN_TYPE) or attrs.get("overmind.span_type") or attrs.get("type")
    if isinstance(explicit, str) and explicit:
        return {"llm": SpanType.LLM_CALL, "tool": SpanType.TOOL_CALL}.get(explicit, explicit)
    oi_kind = str(attrs.get("openinference.span.kind") or "").strip().lower()
    if oi_kind in _OPENINFERENCE_SPAN_TYPES:
        return _OPENINFERENCE_SPAN_TYPES[oi_kind]
    op = str(attrs.get("gen_ai.operation.name") or "").strip().lower()
    if op == "execute_tool" or attrs.get(oc_attrs.TOOL_NAME):
        return SpanType.TOOL_CALL
    name = (span_name or "").lower()
    if any(hint in name for hint in _TOOL_NAME_HINTS):
        return SpanType.TOOL_CALL
    return SpanType.LLM_CALL


def span_from_record(project_id, record: dict[str, Any]) -> Span:
    """A ``Span`` from a collector ``SpanRecord``."""
    attrs = coalesce_genai_attrs(dict(record.get("attributes") or {}))
    start = int(record["start_time_ns"])
    end = int(record["end_time_ns"])
    stamp_span_cost(attrs, start_time_ns=start)
    name = str(record.get("name") or "")
    duration = record.get("duration_ns")
    operation = (
        attrs.get("gen_ai.operation.name")
        or attrs.get("operation")
        or attrs.get(oc_attrs.TOOL_NAME)
        or name
    )
    return Span(
        span_id=str(record["span_id"]),
        trace_id=str(record["trace_id"]),
        parent_span_id=record.get("parent_span_id") or None,
        project_id=project_id,
        span_type=classify_span_type(name, attrs),
        operation=str(operation),
        name=name,
        kind=int(record.get("kind") or 0),
        start_time_ns=start,
        end_time_ns=end,
        duration_ns=max(end - start, 0) if duration is None else int(duration),
        status_code=int(record.get("status_code") or 0),
        status_message=str(record.get("status_message") or ""),
        service_name=str(record.get("service_name") or ""),
        resource_attrs=dict(record.get("resource_attrs") or {}),
        # Legacy Traceloop scopes are renamed into the product namespace.
        scope_name=str(record.get("scope_name") or "").replace("@traceloop/", "@overmind/"),
        scope_version=str(record.get("scope_version") or ""),
        attributes=attrs,
        events=list(record.get("events") or []),
        links=list(record.get("links") or []),
    )
