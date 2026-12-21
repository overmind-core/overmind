"""Shared cold-start detection and inference usage recording."""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime
from typing import Any

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from overbae.api.overmind_attrs import (
    CAPABILITY_ID,
    INPUT_DATA,
    LLM_COMPLETION_TOKENS,
    LLM_ELAPSED_SECONDS,
    LLM_MODEL,
    LLM_PROMPT_TOKENS,
    LLM_PROVIDER,
    LLM_RESPONSE_FINISH_REASON,
    LLM_STREAMING,
    LLM_TOTAL_TOKENS,
    LLM_TTFT_SECONDS,
    LLM_USAGE_COMPLETION_TOKENS,
    LLM_USAGE_PROMPT_TOKENS,
    LLM_USAGE_TOTAL_TOKENS,
    OUTPUT_DATA,
)
from overbae.models import Capability, DeployedModel, InferenceCall

logger = logging.getLogger(__name__)

# A Modal container stays warm for its scaledown window (2 min) after the last
# request, so traffic inside this window means the GPU was almost certainly up.
_WARM_WINDOW_S = 120


def has_recent_inference(deployed: DeployedModel, seconds: int) -> bool:
    cutoff = timezone.now() - timezone.timedelta(seconds=seconds)
    return (
        bool(deployed.deployed_at and deployed.deployed_at >= cutoff)
        or deployed.inference_calls.filter(created_at__gte=cutoff, outcome="succeeded").exists()
        or deployed.activations.filter(stage="complete", completed_at__gte=cutoff).exists()
    )


def is_cold_start(deployed: DeployedModel) -> bool:
    """True when the model had no traffic inside the warm window. Never raises — a
    failed check conservatively counts the call as warm.

    Side effect: on a cold hit, stamps ``warming_started_at`` so the live-status
    endpoint can surface "Warming up" while the container boots.
    """
    try:
        cold = not has_recent_inference(deployed, _WARM_WINDOW_S)
        if cold:
            DeployedModel.objects.filter(pk=deployed.pk).update(warming_started_at=timezone.now())
        return cold
    except Exception:
        logger.warning("Cold-start check failed for %s", deployed.model_id, exc_info=True)
        return False


def _f(value: Any) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


_TRANSCRIPT_LIMIT = 100_000


def _bounded_json(value: Any) -> str | None:
    if value is None:
        return None
    try:
        raw = json.dumps(value, default=str)
    except (TypeError, ValueError):
        return None
    if len(raw) > _TRANSCRIPT_LIMIT:
        return None
    return raw


def _trace_parent(header: str | None) -> tuple[str, str] | None:
    parts = (header or "").strip().split("-")
    if len(parts) < 4 or parts[0] != "00":
        return None
    trace_id, parent_id = parts[1].lower(), parts[2].lower()
    if len(trace_id) != 32 or len(parent_id) != 16:
        return None
    if set(trace_id) == {"0"} or set(parent_id) == {"0"}:
        return None
    try:
        int(trace_id, 16)
        int(parent_id, 16)
    except ValueError:
        return None
    return trace_id, parent_id


def _capability_probe(deployed: DeployedModel, requested_model: str) -> str:
    if requested_model.startswith("overmind/"):
        return requested_model.removeprefix("overmind/")
    if not deployed.finetuning_job_id:
        return ""
    from overbae.models import FinetuningJob

    capability_id = (
        FinetuningJob.objects.filter(pk=deployed.finetuning_job_id)
        .values_list("capability_id", flat=True)
        .first()
    )
    return str(capability_id) if capability_id else ""


def _usable_output(message: dict | None) -> dict | None:
    if not isinstance(message, dict):
        return None
    content = message.get("content")
    if isinstance(content, str) and content.strip():
        return message
    if message.get("tool_calls"):
        return message
    return None


def _record_served_span(
    call: InferenceCall,
    deployed: DeployedModel,
    *,
    requested_model: str,
    messages: list | None,
    output_message: dict | None,
    tools: list | None,
    traceparent: str | None,
    streaming: bool,
    finish_reason: str,
    started_at: datetime | None,
) -> None:
    """One gateway completion becomes one llm span in the collector, which scores it.

    No ``genai.cost``: container billing already charged this call, and a catalog
    price would show a second, different number. A body over the transcript cap
    is left off; the tokens stay.
    """
    # Cyclic: the collector client imports the API's span projection.
    from overbae.services.otel_collector import enabled, ingest_spans

    if not enabled():
        return

    parent = _trace_parent(traceparent)
    trace_id = parent[0] if parent else call.id.hex
    start = started_at or call.created_at
    if timezone.is_naive(start):
        start = timezone.make_aware(start)
    start_ns = int(start.timestamp() * 1_000_000_000)
    elapsed_ms = call.end_to_end_ms if call.end_to_end_ms is not None else call.latency_ms
    duration_ns = int((elapsed_ms or 0) * 1_000_000)
    prompt = call.prompt_tokens
    completion = call.completion_tokens
    attributes: dict[str, Any] = {
        LLM_MODEL: deployed.model_id,
        "gen_ai.request.model": requested_model or deployed.model_id,
        "gen_ai.response.model": deployed.model_id,
        LLM_PROVIDER: "overmind",
        LLM_PROMPT_TOKENS: prompt,
        LLM_COMPLETION_TOKENS: completion,
        LLM_TOTAL_TOKENS: prompt + completion,
        LLM_USAGE_PROMPT_TOKENS: prompt,
        LLM_USAGE_COMPLETION_TOKENS: completion,
        LLM_USAGE_TOTAL_TOKENS: prompt + completion,
        LLM_STREAMING: streaming,
    }
    if call.ttft_ms is not None:
        attributes[LLM_TTFT_SECONDS] = call.ttft_ms / 1000
    if elapsed_ms is not None:
        attributes[LLM_ELAPSED_SECONDS] = elapsed_ms / 1000
    if finish_reason:
        attributes[LLM_RESPONSE_FINISH_REASON] = finish_reason
    if call.outcome != "succeeded" and call.error_code:
        attributes["genai.error"] = call.error_code
    probe = _capability_probe(deployed, requested_model)
    if probe:
        attributes[CAPABILITY_ID] = probe
    request_body = _bounded_json(messages) if isinstance(messages, list) and messages else None
    output = _usable_output(output_message)
    response_body = _bounded_json([output]) if output else None
    if request_body:
        attributes[INPUT_DATA] = request_body
    if response_body:
        attributes[OUTPUT_DATA] = response_body
    if isinstance(tools, list) and tools:
        rendered = _bounded_json(tools)
        if rendered:
            attributes["available_tools"] = rendered
    span = {
        "span_id": call.id.hex[:16],
        "trace_id": trace_id,
        "parent_span_id": parent[1] if parent else None,
        "span_type": "llm_call",
        "name": "chat.completion",
        "kind": 2,
        "start_time_ns": start_ns,
        "end_time_ns": start_ns + duration_ns,
        "status_code": 1 if call.outcome == "succeeded" else 2,
        "status_message": call.error_code,
        "service_name": "overmind.inference",
        "scope_name": "overmind.gateway",
        "attributes": attributes,
    }
    transaction.on_commit(lambda: ingest_spans(deployed.project_id, [span]), robust=True)


def record_inference_call(
    deployed: DeployedModel,
    usage: dict | None,
    latency_ms: float | None,
    is_cold: bool = False,
    metrics: dict | None = None,
    *,
    request_id: uuid.UUID | None = None,
    outcome: str = "succeeded",
    error_code: str = "",
    source: str = "internal",
    requested_model: str = "",
    started_at: datetime | None = None,
    messages: list | None = None,
    output_message: dict | None = None,
    tools: list | None = None,
    traceparent: str | None = None,
    streaming: bool = False,
    finish_reason: str = "",
) -> None:
    """Persist one InferenceCall. Never raises. Its GPU time is charged by the container
    meter (services/container_meter.py), which divides a container among its requests.

    ``metrics`` is vLLM's per-request timing block and wins when present: warm
    ``latency_ms`` becomes ``time_to_first_token_ms + generation_time_ms``, which
    excludes queue wait, network and container boot. COLD calls keep the gateway
    wall-clock so the boot overhead still feeds ``cold_start_ms``; wall-clock is
    the fallback when vLLM sends no metrics
    (``n > 1``/multi-prompt, or an older worker).
    """
    usage = usage or {}
    metrics = metrics or {}
    if not usage and latency_ms is None and not metrics:
        return
    completion_tokens = int(usage.get("completion_tokens") or 0)

    tps = _f(metrics.get("tokens_per_second"))
    if tps is None and latency_ms and completion_tokens:
        tps = round(completion_tokens / (latency_ms / 1000.0), 2)

    ttft = _f(metrics.get("time_to_first_token_ms"))
    gen = _f(metrics.get("generation_time_ms"))
    if not is_cold and ttft is not None and gen is not None:
        stored_latency_ms = round(ttft + gen, 1)
    else:
        stored_latency_ms = latency_ms

    try:
        call = InferenceCall.objects.create(
            deployed_model=deployed,
            project_id=deployed.project_id,
            prompt_tokens=int(usage.get("prompt_tokens") or 0),
            completion_tokens=completion_tokens,
            tokens_per_second=tps,
            latency_ms=stored_latency_ms,
            ttft_ms=ttft,
            is_cold=is_cold,
            id=request_id or uuid.uuid4(),
            end_to_end_ms=latency_ms,
            outcome=outcome,
            error_code=error_code,
            source=source,
            requested_model=requested_model,
        )
        DeployedModel.objects.filter(pk=deployed.pk).update(warming_started_at=None)
        if (
            source == "application"
            and outcome == "succeeded"
            and requested_model.startswith("overmind/")
        ):
            capability_id = uuid.UUID(requested_model.removeprefix("overmind/"))
            active = Capability.objects.filter(
                pk=capability_id,
                project_id=deployed.project_id,
                active_model=deployed,
            ).filter(
                Q(active_model_activated_at__isnull=True)
                | Q(active_model_activated_at__lte=started_at or call.created_at)
            )
            active.filter(first_application_request_at__isnull=True).update(
                first_application_request_at=call.created_at
            )
            active.update(last_application_request_at=call.created_at)
    except Exception:
        logger.warning("Failed to record InferenceCall for %s", deployed.model_id, exc_info=True)
        return
    if not isinstance(messages, list) or not messages:
        return
    try:
        _record_served_span(
            call,
            deployed,
            requested_model=requested_model,
            messages=messages,
            output_message=output_message,
            tools=tools,
            traceparent=traceparent,
            streaming=streaming,
            finish_reason=finish_reason,
            started_at=started_at,
        )
    except Exception:
        logger.warning("Failed to record inference span for %s", deployed.model_id, exc_info=True)
