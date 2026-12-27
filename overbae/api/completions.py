"""OpenAI-compatible chat completions and models endpoints.

Errors keep OpenAI's ``{"error": {...}}`` shape, never DRF's ``detail``, so
third-party SDKs keep working — that is why this module gates credits itself
instead of calling ``credit_gate``. When ``OPENROUTER_PROXY_ENABLED`` is set,
non-finetuned model ids route to OpenRouter; deployed fine-tunes route to Modal vLLM.
"""

from __future__ import annotations

import json
import logging
import math
import time
import uuid
from itertools import chain
from typing import Any

import requests as _requests
from django.conf import settings
from django.db.models import F
from django.http import StreamingHttpResponse
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from modal_shared.context_budget import is_context_limit_error, reserve_output
from overbae.api.scoping import (
    PROJECT_REQUIRED,
    charged_project,
    project_ids_for,
    request_cause_id,
)
from overbae.api.streaming import (
    JSON_IDLE_PING,
    SSE_IDLE_PING,
    AsyncStream,
    iter_keeping_idle_alive,
)
from overbae.core.model_registry import inference_models, is_inference_model
from overbae.models import (
    APIToken,
    BillingService,
    Capability,
    DeployedModel,
)
from overbae.services import billing_ledger, model_meter
from overbae.services.deployed_chat import is_cold_start, record_inference_call
from overbae.services.deployment import unavailable
from overbae.services.inference_client import (
    CONTEXT_BUDGET_MESSAGE,
    ContextBudgetError,
    InferenceClient,
    InferenceClientError,
    get_inference_client,
)

logger = logging.getLogger(__name__)


def _unavailable_response(deployed: DeployedModel, alias: str = "") -> Response:
    # Name both ids: the alias alone hides which deployment is stuck.
    message = f"{alias} → {unavailable(deployed)}" if alias else unavailable(deployed)
    archived = deployed.status == DeployedModel.Status.ARCHIVED
    return Response(
        {
            "error": {
                "message": message,
                "type": "invalid_request_error" if archived else "server_error",
                "code": "model_archived" if archived else "model_not_ready",
            }
        },
        # Clients retry a 503 by themselves; an archived model answers only after a redeploy.
        status=status.HTTP_410_GONE if archived else status.HTTP_503_SERVICE_UNAVAILABLE,
    )


def _credits_required_response() -> Response:
    return Response(
        {
            "error": {
                "message": "Insufficient credits.",
                "type": "insufficient_credits",
            }
        },
        status=status.HTTP_402_PAYMENT_REQUIRED,
    )


def _project_required_response() -> Response:
    return Response(
        {"error": {"message": PROJECT_REQUIRED, "type": "invalid_request_error"}},
        status=status.HTTP_400_BAD_REQUEST,
    )


def _settle_frontier(found, model_id: str, captured: dict | None) -> None:
    usage = (captured or {}).get("usage") or {}
    model_meter.settle(
        (captured or {}).get("id"),
        usage.get("cost"),
        model=(captured or {}).get("model") or model_id,
        prompt_tokens=usage.get("prompt_tokens"),
        completion_tokens=usage.get("completion_tokens"),
        found=found,
    )


def _remember_output(captured: dict[str, Any], obj: dict) -> None:
    choices = obj.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return
    choice = choices[0]
    reason = choice.get("finish_reason")
    if isinstance(reason, str) and reason:
        captured["finish_reason"] = reason
    message = choice.get("message")
    if isinstance(message, dict):
        captured["output_message"] = message
        return
    delta = choice.get("delta")
    if not isinstance(delta, dict):
        return
    acc = captured.setdefault("output_message", {"role": "assistant", "content": ""})
    if isinstance(delta.get("role"), str):
        acc["role"] = delta["role"]
    if isinstance(delta.get("content"), str):
        acc["content"] = f"{acc.get('content') or ''}{delta['content']}"
    for fragment in delta.get("tool_calls") or []:
        if not isinstance(fragment, dict):
            continue
        calls = acc.setdefault("tool_calls", [])
        index = fragment.get("index", len(calls))
        if not isinstance(index, int) or not 0 <= index <= 32:
            continue
        while len(calls) <= index:
            calls.append({"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
        slot = calls[index]
        if fragment.get("id"):
            slot["id"] = fragment["id"]
        function = fragment.get("function") or {}
        if function.get("name"):
            slot["function"]["name"] += function["name"]
        if function.get("arguments"):
            slot["function"]["arguments"] += function["arguments"]


def _served_call_kwargs(request, data: dict, captured: dict, *, streaming: bool) -> dict:
    tools = data.get("tools")
    return {
        "messages": data.get("messages") if isinstance(data.get("messages"), list) else None,
        "output_message": captured.get("output_message"),
        "tools": tools if isinstance(tools, list) else None,
        "traceparent": request.headers.get("traceparent"),
        "streaming": streaming,
        "finish_reason": captured.get("finish_reason") or "",
    }


def _process_stream_chunk(raw: str, captured: dict[str, Any], include_usage: bool) -> str | None:
    """Capture the final usage + per-request ``metrics`` from a streamed SSE line.

    ``--enable-force-include-usage`` puts ``usage`` on *every* vLLM chunk, so
    usage alone does not mark a chunk as terminal. Returns the line to forward,
    or None to drop it.
    """
    stripped = raw.strip()
    if not stripped.startswith("data:"):
        return raw
    payload = stripped[len("data:") :].strip()
    if payload == "[DONE]":
        return raw
    try:
        obj = json.loads(payload)
    except (json.JSONDecodeError, TypeError):
        return raw
    if not isinstance(obj, dict):
        return raw

    metrics = obj.get("metrics")
    if metrics:
        captured["metrics"] = metrics
    # The generation id that the provider bills the stream under.
    if obj.get("id") and "id" not in captured:
        captured["id"], captured["model"] = obj["id"], obj.get("model")
    _remember_output(captured, obj)

    usage = obj.get("usage")
    if usage:
        # Last writer wins: the counts are cumulative, so the final chunk holds
        # the totals billing needs.
        captured["usage"] = usage
        if not include_usage:
            # Content chunks carry forced usage too, so strip those rather than
            # drop them; only a usage-only terminal chunk is safe to drop.
            if not obj.get("choices"):
                return None
            obj.pop("usage", None)
            obj.pop("metrics", None)
            return f"data: {json.dumps(obj)}\n\n"

    # Strip our injected metrics so the client only sees standard OpenAI fields.
    if metrics is not None:
        obj.pop("metrics", None)
        return f"data: {json.dumps(obj)}\n\n"
    return raw


OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
_OPENROUTER_TIMEOUT = 120


def _openrouter_headers() -> dict:
    return {
        "Authorization": f"Bearer {settings.OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
        "HTTP-Referer": "https://overmindlab.ai",
    }


def _frontier_non_stream(
    model_id: str, payload: dict
) -> tuple[dict | None, str | None, int | None]:
    try:
        resp = _requests.post(
            OPENROUTER_URL,
            headers=_openrouter_headers(),
            json=payload,
            timeout=_OPENROUTER_TIMEOUT,
        )
    except _requests.exceptions.RequestException as exc:
        return None, f"OpenRouter request failed: {exc}", None
    if not resp.ok:
        # The body stays server-side: it can carry request ids and URLs.
        logger.warning(
            "OpenRouter %s for model %s: %s", resp.status_code, model_id, resp.text[:400]
        )
        return (
            None,
            f"The model provider returned an error (HTTP {resp.status_code}).",
            resp.status_code,
        )
    try:
        return resp.json(), None, None
    except ValueError:
        logger.warning("OpenRouter non-JSON 200 for model %s: %r", model_id, resp.text[:200])
        return None, "The model provider returned an invalid response. Try again.", None


def _frontier_stream(payload: dict):
    try:
        resp = _requests.post(
            OPENROUTER_URL,
            headers=_openrouter_headers(),
            json=payload,
            timeout=_OPENROUTER_TIMEOUT,
            stream=True,
        )
        if not resp.ok:
            yield f'data: {{"error": {{"message": "OpenRouter returned {resp.status_code}", "type": "server_error"}}}}\n\n'
            yield "data: [DONE]\n\n"
            return
        for line in resp.iter_lines():
            if line:
                decoded = line.decode("utf-8") if isinstance(line, bytes) else line
                yield decoded + "\n\n"
    except _requests.exceptions.RequestException as exc:
        logger.warning("OpenRouter streaming error: %s", exc)
        yield 'data: {"error": {"message": "OpenRouter request failed.", "type": "server_error"}}\n\n'
        # Terminate so SSE clients waiting for the sentinel don't hang.
        yield "data: [DONE]\n\n"


# Modal GPU cold-starts can take up to 5 minutes without a memory snapshot.
INFERENCE_TIMEOUT_S = 600

_inference_client: InferenceClient | None = None


def _get_client() -> InferenceClient:
    global _inference_client
    if _inference_client is None:
        _inference_client = InferenceClient(timeout=INFERENCE_TIMEOUT_S)
    return _inference_client


def _apply_family_infer_defaults(
    extra: dict,
    *,
    model_id: str,
    base_model_id: str = "",
    max_tokens: int | None = None,
) -> int | None:
    """Fill reasoning defaults from FamilySpec when the client omitted them.

    gpt-oss Harmony rejects ``reasoning_effort=none``; we use low effort and
    ``include_reasoning=false`` so CoT stays out of the response and short
    max_tokens budgets still reach the final channel.

    Returns the possibly-raised ``max_tokens`` — some families spend a chunk
    of the budget on a preamble that can't be switched fully off (see
    ``FamilySpec.min_max_tokens``), and below that floor content and
    reasoning both come back null.
    """
    from modal_shared.modelfam import resolve  # noqa: PLC0415 — keep completions light

    spec = resolve(base_model_id or model_id)
    if spec.suppress_reasoning_output and "include_reasoning" not in extra:
        extra["include_reasoning"] = False
    if spec.default_reasoning_effort and "reasoning_effort" not in extra:
        extra["reasoning_effort"] = spec.default_reasoning_effort
    if spec.default_chat_template_kwargs:
        ctk = dict(extra.get("chat_template_kwargs") or {})
        for key, value in spec.default_chat_template_kwargs:
            ctk.setdefault(key, value)
        extra["chat_template_kwargs"] = ctk
    if spec.min_max_tokens and max_tokens is not None and max_tokens < spec.min_max_tokens:
        max_tokens = spec.min_max_tokens
    return max_tokens


CAPABILITY_ALIAS_PREFIX = "overmind/"


def _resolve_alias(request: Request, model_id: str) -> tuple[DeployedModel | None, Response | None]:
    """Resolve ``overmind/<capability-uuid>`` to the capability's active deployment.

    ``(deployment, None)`` on a hit, ``(None, None)`` when ``model_id`` is not an
    alias at all, ``(None, error_response)`` when it names nothing routable.
    """
    if not model_id.startswith(CAPABILITY_ALIAS_PREFIX):
        return None, None

    try:
        capability_id = uuid.UUID(model_id[len(CAPABILITY_ALIAS_PREFIX) :])
    except ValueError:
        return None, Response(
            {
                "error": {
                    "message": (
                        f"Invalid capability alias '{model_id}'. The alias is "
                        "overmind/<capability-uuid> — copy it from the capability's Models tab."
                    ),
                    "type": "invalid_request_error",
                }
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    # Absent, leftover, deleted, and other-tenant aliases all read the same 404
    # so the alias never confirms existence across a project boundary.
    capability = Capability.objects.filter(
        id=capability_id, project_id__in=project_ids_for(request.user, request.auth)
    ).first()
    if capability is not None and capability.status == Capability.Status.CURRENT:
        capability = Capability.objects.select_related("active_model").get(pk=capability.pk)
    else:
        return None, Response(
            {
                "error": {
                    "message": f"Unknown capability alias '{model_id}'.",
                    "type": "invalid_request_error",
                }
            },
            status=status.HTTP_404_NOT_FOUND,
        )

    deployed = capability.active_model
    # ``active_model`` is an unconstrained FK, so a mis-linked capability can name
    # another project's deployment. Answering "no active model" is the only reply
    # that neither routes it nor confirms it exists.
    if deployed is None or deployed.project_id != capability.project_id:
        return None, Response(
            {
                "error": {
                    "message": (
                        f"Capability '{capability.slug}' has no active model. "
                        "Pick one on the capability's Models tab."
                    ),
                    "type": "invalid_request_error",
                }
            },
            status=status.HTTP_404_NOT_FOUND,
        )

    if deployed.inference_contract == "decision":
        return None, Response(
            {
                "error": {
                    "message": "This model returns decision probabilities. Call POST /api/v1/systemone.",
                    "type": "invalid_request_error",
                }
            },
            status=status.HTTP_400_BAD_REQUEST,
        )
    if deployed.status != DeployedModel.Status.READY:
        return None, _unavailable_response(deployed, alias=model_id)

    return deployed, None


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def chat_completions(request: Request) -> Response | StreamingHttpResponse:
    started_at = timezone.now()
    data = request.data
    if not isinstance(data, dict):
        return Response(
            {
                "error": {
                    "message": "Request body must be a JSON object.",
                    "type": "invalid_request_error",
                }
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    model_id = data.get("model", "")
    requested_model = model_id
    messages = data.get("messages", [])
    stream = bool(data.get("stream", False))
    try:
        temperature = float(data.get("temperature", 1.0) or 0.0)
        if not math.isfinite(temperature):
            raise ValueError("temperature")
        max_tokens = reserve_output(data)["max_tokens"]
    except (TypeError, ValueError):
        return Response(
            {
                "error": {
                    "message": "Temperature must be numeric and the output token budget a positive integer. Prompt truncation is not supported.",
                    "type": "invalid_request_error",
                }
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    if not model_id:
        return Response(
            {"error": {"message": "model is required.", "type": "invalid_request_error"}},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if not messages or not isinstance(messages, list):
        return Response(
            {"error": {"message": "messages is required.", "type": "invalid_request_error"}},
            status=status.HTTP_400_BAD_REQUEST,
        )

    extra: dict = {}
    for key in ("top_p", "frequency_penalty", "presence_penalty"):
        val = data.get(key)
        if val is not None:
            try:
                extra[key] = float(val)
            except (TypeError, ValueError):
                return Response(
                    {
                        "error": {
                            "message": f"{key} must be a number.",
                            "type": "invalid_request_error",
                        }
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
    # Must be forwarded: without the schema, vLLM serves a tool-calling finetune
    # a request indistinguishable from plain chat and it never emits a call.
    for key in ("tools", "tool_choice"):
        val = data.get(key)
        if val is not None:
            extra[key] = val

    # Also must be forwarded: without json_object mode, reasoning models can
    # answer inside `message.reasoning` and return `message.content: null`.
    response_format = data.get("response_format")
    if response_format is not None:
        extra["response_format"] = response_format

    # Reasoning controls — gpt-oss Harmony ignores chat_template_kwargs and
    # needs these as top-level fields. Client values win; family defaults fill
    # gaps for deployed models (see _apply_family_infer_defaults).
    for key in ("include_reasoning", "reasoning_effort", "chat_template_kwargs"):
        if key in data:
            extra[key] = data[key]

    if str(model_id).startswith("dedicated/"):
        return _dedicated_chat(request, model_id, data, started_at)

    deployed, alias_error = _resolve_alias(request, model_id)
    if alias_error is not None:
        return alias_error
    if deployed is not None:
        # vLLM knows only the concrete served name, never the caller's alias.
        model_id = deployed.model_id

    if deployed is None and settings.OPENROUTER_PROXY_ENABLED and is_inference_model(model_id):
        if not getattr(settings, "OPENROUTER_API_KEY", None):
            return Response(
                {
                    "error": {
                        "message": "Frontier model inference is not configured.",
                        "type": "server_error",
                    }
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        project = charged_project(request)
        if project is None:
            return _project_required_response()
        if not billing_ledger.can_spend(project):
            return _credits_required_response()
        found = billing_ledger.cause(
            project, BillingService.INFERENCE, *request_cause_id(request), actor=request.user
        )
        payload: dict = {
            "model": model_id,
            "messages": messages,
            "stream": stream,
            "temperature": temperature,
            "usage": {"include": True},
            **extra,
        }
        if max_tokens:
            payload["max_tokens"] = max_tokens

        if stream:
            # Always request usage so billing has it; hide it from the client
            # unless they asked.
            include_usage = bool((data.get("stream_options") or {}).get("include_usage"))
            payload["stream_options"] = {"include_usage": True}

            def event_stream():
                captured: dict[str, Any] = {"usage": None}
                try:
                    for chunk in _frontier_stream(payload):
                        forwarded = _process_stream_chunk(chunk, captured, include_usage)
                        if forwarded is not None:
                            yield forwarded
                finally:
                    _settle_frontier(found, model_id, captured)

            return StreamingHttpResponse(
                AsyncStream(event_stream()),
                content_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        result, err, upstream_status = _frontier_non_stream(model_id, payload)
        if err:
            # A refused key or empty account stops every customer; any other failure is theirs
            # to retry.
            logger.log(
                logging.ERROR if upstream_status in (401, 402, 403) else logging.WARNING,
                "OpenRouter error for model %s: %s",
                model_id,
                err,
            )
            # 429 passes through so SDK retry logic works; every other upstream
            # failure is this gateway's problem → 502.
            if upstream_status == 429:
                return Response(
                    {
                        "error": {
                            "message": "The model provider is rate-limiting requests. Try again shortly.",
                            "type": "rate_limit_error",
                        }
                    },
                    status=status.HTTP_429_TOO_MANY_REQUESTS,
                )
            return Response(
                {"error": {"message": err, "type": "server_error"}},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        if isinstance(result, dict):
            _settle_frontier(found, model_id, result)
        return Response(result, status=status.HTTP_200_OK)

    if deployed is None:
        try:
            deployed = DeployedModel.objects.get(
                model_id=model_id,
                project_id__in=project_ids_for(request.user, request.auth),
            )
        except DeployedModel.DoesNotExist:
            return Response(
                {
                    "error": {
                        "message": f"Model '{model_id}' not found.",
                        "type": "invalid_request_error",
                    }
                },
                status=status.HTTP_404_NOT_FOUND,
            )
    # The model's project owner pays for its serving time.
    if not billing_ledger.can_spend(deployed.project_id):
        return _credits_required_response()

    if deployed.status != DeployedModel.Status.READY:
        return _unavailable_response(deployed)

    max_tokens = _apply_family_infer_defaults(
        extra,
        model_id=model_id,
        base_model_id=deployed.base_model_id or "",
        max_tokens=max_tokens,
    )

    client = _get_client()

    request_id = uuid.uuid4()
    call_context = {
        "request_id": request_id,
        "source": "application" if isinstance(request.auth, APIToken) else "internal",
        "requested_model": requested_model,
        "started_at": started_at,
    }

    if stream:
        include_usage = bool((data.get("stream_options") or {}).get("include_usage"))
        cold = is_cold_start(deployed)
        t_start = time.monotonic()

        def event_stream():
            captured: dict[str, Any] = {"usage": None, "metrics": None}
            outcome, error_code = "failed", "incomplete_stream"
            upstream_ended = False
            try:
                chunks = iter_keeping_idle_alive(
                    client.stream_chat_completions(
                        model_id=model_id,
                        messages=messages,
                        temperature=temperature,
                        max_tokens=max_tokens,
                        deployed=deployed,
                        # vLLM timing rides the final usage chunk, so usage must be
                        # forced on too. Both are stripped before the client sees them.
                        include_metrics=True,
                        stream_options={"include_usage": True},
                        **extra,
                    ),
                    ping=SSE_IDLE_PING,
                )
                for chunk in chunks:
                    if chunk.strip() == "data: [DONE]":
                        outcome, error_code = "succeeded", ""
                    elif chunk.startswith("data:"):
                        payload = json.loads(chunk.removeprefix("data:").strip())
                        if payload.get("error"):
                            raise InferenceClientError("Upstream stream failed")
                    forwarded = _process_stream_chunk(chunk, captured, include_usage)
                    if forwarded is not None:
                        yield forwarded
                upstream_ended = True
                if outcome != "succeeded":
                    raise InferenceClientError("Incomplete upstream stream")
            except Exception as exc:
                # Broad on purpose: a chunk-parse bug would otherwise kill the
                # generator mid-stream with no error frame.
                logger.log(
                    logging.WARNING if isinstance(exc, ContextBudgetError) else logging.ERROR,
                    "Inference request %s failed for model %s",
                    request_id,
                    model_id,
                    exc_info=True,
                )
                outcome = "failed"
                error_code = (
                    "context_length_exceeded"
                    if isinstance(exc, ContextBudgetError)
                    else "incomplete_stream"
                    if upstream_ended
                    else "server_error"
                )
                message = (
                    CONTEXT_BUDGET_MESSAGE
                    if isinstance(exc, ContextBudgetError)
                    else "Inference backend error."
                )
                yield (
                    "data: "
                    + json.dumps(
                        {
                            "error": {
                                "message": message,
                                "request_id": str(request_id),
                                "type": error_code,
                            }
                        }
                    )
                    + "\n\n"
                )
                yield "data: [DONE]\n\n"
            finally:
                latency_ms = round((time.monotonic() - t_start) * 1000, 1)
                record_inference_call(
                    deployed,
                    captured["usage"],
                    latency_ms,
                    cold,
                    metrics=captured.get("metrics"),
                    outcome=outcome,
                    error_code=error_code,
                    **call_context,
                    **_served_call_kwargs(request, data, captured, streaming=True),
                )

        return StreamingHttpResponse(
            AsyncStream(event_stream()),
            content_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "X-Request-ID": str(request_id),
            },
        )

    cold = is_cold_start(deployed)
    t_start = time.monotonic()

    held: dict[str, Any] = {"outcome": "failed", "error_code": "incomplete_response"}

    def body():
        try:
            result = client.chat_completions(
                model_id=model_id,
                messages=messages,
                stream=False,
                temperature=temperature,
                max_tokens=max_tokens,
                deployed=deployed,
                include_metrics=True,
                **extra,
            )
            held.update(
                result=result,
                usage=result.get("usage"),
                metrics=result.pop("metrics", None),
                outcome="succeeded",
                error_code="",
            )
        except Exception as exc:
            context_error = isinstance(exc, ContextBudgetError)
            logger.log(
                logging.WARNING if context_error else logging.ERROR,
                "Inference request %s failed for model %s",
                request_id,
                model_id,
                exc_info=True,
            )
            held.update(
                error_code="context_length_exceeded" if context_error else "server_error",
                status=400 if context_error else 502,
            )
            held["result"] = {
                "error": {
                    "message": CONTEXT_BUDGET_MESSAGE
                    if context_error
                    else "Inference backend error.",
                    "type": held["error_code"],
                    "request_id": str(request_id),
                }
            }
        yield json.dumps(held["result"])

    def record():
        captured: dict[str, Any] = {}
        if isinstance(held.get("result"), dict):
            _remember_output(captured, held["result"])
        record_inference_call(
            deployed,
            held.get("usage"),
            round((time.monotonic() - t_start) * 1000, 1),
            cold,
            metrics=held.get("metrics"),
            outcome=held["outcome"],
            error_code=held["error_code"],
            **call_context,
            **_served_call_kwargs(request, data, captured, streaming=False),
        )

    chunks = iter_keeping_idle_alive(body(), ping=JSON_IDLE_PING, initial_ping=False)
    first = next(chunks)
    headers = {
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
        "X-Request-ID": str(request_id),
    }
    if first != JSON_IDLE_PING:
        chunks.close()
        record()
        return Response(held["result"], status=held.get("status", 200), headers=headers)

    def json_stream():
        try:
            for chunk in chain((first,), chunks):
                if held.get("status"):
                    # Headers are committed after a keepalive. Abort the incomplete JSON
                    # response so OpenAI clients raise a transport error instead of success.
                    raise InferenceClientError(f"Inference request {request_id} failed")
                yield chunk
        finally:
            chunks.close()
            record()

    return StreamingHttpResponse(
        AsyncStream(json_stream()), content_type="application/json", headers=headers
    )


_VALID_STATUSES = frozenset(s.value for s in DeployedModel.Status)


def _dedicated_chat(request, model_id: str, data: dict, started_at):
    from overbae.core.errors import InputValidationError
    from overbae.services.dedicated import lookup, serve_chat
    from overbae.services.deployed_chat import record_inference_call

    row = lookup(model_id, project_ids_for(request.user, request.auth))
    if row is None:
        return Response(
            {
                "error": {
                    "message": f"Model '{model_id}' not found.",
                    "type": "invalid_request_error",
                }
            },
            status=status.HTTP_404_NOT_FOUND,
        )
    if not billing_ledger.can_spend(row.project_id):
        return _credits_required_response()
    if data.get("stream"):
        return _dedicated_chat_stream(request, row, data, started_at)
    try:
        upstream, raw, content_type = serve_chat(row, json.dumps(data).encode())
    except InputValidationError as exc:
        code = (
            status.HTTP_400_BAD_REQUEST
            if "systemone" in exc.detail
            else status.HTTP_503_SERVICE_UNAVAILABLE
        )
        return Response(
            {"error": {"message": exc.detail, "type": "invalid_request_error"}},
            status=code,
        )
    except Exception:
        logger.exception("Dedicated chat failed for %s", model_id)
        return Response(
            {"error": {"message": "Dedicated inference failed.", "type": "server_error"}},
            status=status.HTTP_502_BAD_GATEWAY,
        )
    usage = None
    parsed = None
    if raw and "json" in content_type:
        try:
            parsed = json.loads(raw)
            usage = parsed.get("usage") if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            parsed = None
    captured: dict[str, Any] = {}
    if isinstance(parsed, dict):
        _remember_output(captured, parsed)
    record_inference_call(
        row.deployed_model,
        usage,
        (timezone.now() - started_at).total_seconds() * 1000,
        outcome="succeeded" if upstream < 400 else "failed",
        error_code="" if upstream < 400 else "inference_rejected",
        source="application" if isinstance(request.auth, APIToken) else "internal",
        requested_model=model_id,
        started_at=started_at,
        **_served_call_kwargs(request, data, captured, streaming=False),
    )
    if "text/event-stream" in content_type:
        return StreamingHttpResponse(
            iter([_present_dedicated_body(raw, row.public_model_id)]),
            content_type=content_type,
        )
    if parsed is None:
        return Response(
            {"error": {"message": "Dedicated inference failed.", "type": "server_error"}},
            status=status.HTTP_502_BAD_GATEWAY,
        )
    if isinstance(parsed, dict):
        parsed.pop("system_fingerprint", None)
        if "model" in parsed:
            parsed["model"] = row.public_model_id
    return Response(parsed, status=upstream)


def _dedicated_sse_lines(chunks):
    pending = ""
    for chunk in chunks:
        pending += chunk.decode(errors="replace") if isinstance(chunk, bytes) else chunk
        while "\n" in pending:
            line, pending = pending.split("\n", 1)
            if line.endswith("\r"):
                line = line[:-1]
            if line:
                yield line + "\n\n"
    if pending.strip():
        yield pending + "\n\n"


def _with_public_model(line: str, public_id: str) -> str:
    stripped = line.strip()
    if not stripped.startswith("data:") or stripped[5:].strip() == "[DONE]":
        return line
    try:
        payload = json.loads(stripped[5:].strip())
    except json.JSONDecodeError:
        return line
    if not isinstance(payload, dict):
        return line
    payload.pop("system_fingerprint", None)
    if "model" in payload:
        payload["model"] = public_id
    return f"data: {json.dumps(payload)}\n\n"


def _dedicated_stream_error(message: str, error_type: str) -> str:
    return "data: " + json.dumps({"error": {"message": message, "type": error_type}}) + "\n\n"


def _dedicated_chat_stream(request, row, data: dict, started_at):
    from overbae.core.errors import InputValidationError
    from overbae.services.dedicated import serve_chat_stream
    from overbae.services.dedicated_runtime import ChatStreamError

    include_usage = bool((data.get("stream_options") or {}).get("include_usage"))
    public_id = row.public_model_id
    try:
        upstream = serve_chat_stream(row, json.dumps(data).encode())
    except InputValidationError as exc:
        code = (
            status.HTTP_400_BAD_REQUEST
            if "systemone" in exc.detail
            else status.HTTP_503_SERVICE_UNAVAILABLE
        )
        return Response(
            {"error": {"message": exc.detail, "type": "invalid_request_error"}},
            status=code,
        )

    def events():
        captured: dict[str, Any] = {"usage": None, "metrics": None}
        outcome, error_code = "failed", "incomplete_stream"
        try:
            lines = iter_keeping_idle_alive(
                _dedicated_sse_lines(upstream),
                ping=SSE_IDLE_PING,
            )
            for line in lines:
                if line.strip() == "data: [DONE]":
                    outcome, error_code = "succeeded", ""
                forwarded = _process_stream_chunk(line, captured, include_usage)
                if forwarded is not None:
                    yield _with_public_model(forwarded, public_id)
            if outcome != "succeeded":
                raise RuntimeError("incomplete dedicated stream")
        except InputValidationError as exc:
            outcome, error_code = "failed", "inference_rejected"
            yield _dedicated_stream_error(exc.detail, "invalid_request_error")
            yield "data: [DONE]\n\n"
        except ChatStreamError as exc:
            context_error = is_context_limit_error(exc.status, exc.body)
            outcome = "failed"
            error_code = "context_length_exceeded" if context_error else "inference_rejected"
            yield _dedicated_stream_error(
                CONTEXT_BUDGET_MESSAGE if context_error else "Dedicated inference failed.",
                error_code,
            )
            yield "data: [DONE]\n\n"
        except Exception:
            logger.exception("Dedicated chat stream failed for %s", public_id)
            outcome, error_code = "failed", "server_error"
            yield _dedicated_stream_error("Dedicated inference failed.", "server_error")
            yield "data: [DONE]\n\n"
        finally:
            record_inference_call(
                row.deployed_model,
                captured["usage"],
                (timezone.now() - started_at).total_seconds() * 1000,
                metrics=captured.get("metrics"),
                outcome=outcome,
                error_code=error_code,
                source="application" if isinstance(request.auth, APIToken) else "internal",
                requested_model=public_id,
                started_at=started_at,
                **_served_call_kwargs(request, data, captured, streaming=True),
            )

    return StreamingHttpResponse(
        AsyncStream(events()),
        content_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _present_dedicated_body(raw: bytes, public_id: str) -> bytes:
    text = raw.decode()
    lines = []
    for line in text.splitlines(keepends=True):
        if not line.startswith("data:") or "{" not in line:
            lines.append(line)
            continue
        blob = line[line.index("{") :].strip()
        try:
            payload = json.loads(blob)
        except json.JSONDecodeError:
            lines.append(line)
            continue
        if isinstance(payload, dict):
            payload.pop("system_fingerprint", None)
            if "model" in payload:
                payload["model"] = public_id
        ending = "\n" if line.endswith("\n") else ""
        lines.append(f"data: {json.dumps(payload)}{ending}")
    return "".join(lines).encode()


def _dedicated_model_dict(row) -> dict:
    deployed = row.deployed_model
    return {
        "id": row.public_model_id,
        "object": "model",
        "created": int(row.online_at.timestamp()) if row.online_at else int(time.time()),
        "owned_by": "dedicated",
        "finetuned": True,
        "status": row.status,
        "base_model": deployed.base_model_id,
        "inference_contract": deployed.inference_contract,
    }


def _deployed_model_to_dict(m: DeployedModel) -> dict:
    return {
        "id": m.model_id,
        "object": "model",
        "created": int(m.deployed_at.timestamp()) if m.deployed_at else int(time.time()),
        "owned_by": "overmind",
        "finetuned": True,
        "status": m.status,
        "base_model": m.base_model_id,
        "inference_contract": m.inference_contract,
    }


def _capability_alias_to_dict(capability: Capability) -> dict:
    """``name`` is deliberately non-resolvable — only ``id`` ever routes — but
    without it every row in the list is an indistinguishable UUID."""
    return {
        **_deployed_model_to_dict(capability.active_model),
        "id": f"{CAPABILITY_ALIAS_PREFIX}{capability.id}",
        "name": capability.name or capability.slug,
    }


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def models_list(request: Request) -> Response:
    status_param = request.query_params.get("status", "ready")
    scope = project_ids_for(request.user, request.auth)

    qs = DeployedModel.objects.filter(project_id__in=scope).order_by("-deployed_at")

    if status_param == "all":
        pass
    elif status_param in _VALID_STATUSES:
        qs = qs.filter(status=status_param)
    else:
        return Response(
            {
                "error": {
                    "message": (
                        f"Invalid status '{status_param}'. "
                        f"Valid values: {sorted(_VALID_STATUSES) + ['all']}"
                    ),
                    "type": "invalid_request_error",
                }
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    finetuned = [_deployed_model_to_dict(m) for m in qs]
    if status_param in ("ready", "all"):
        from overbae.models import DedicatedDeployment

        dedicated_rows = DedicatedDeployment.objects.select_related("deployed_model").filter(
            project_id__in=scope
        )
        if status_param == "ready":
            dedicated_rows = dedicated_rows.filter(status=DedicatedDeployment.Status.ONLINE)
        finetuned.extend(_dedicated_model_dict(row) for row in dedicated_rows)

    # An alias only ever resolves to a READY deployment.
    if status_param in ("ready", "all"):
        capabilities = (
            Capability.objects.select_related("active_model")
            .current()
            .filter(
                project_id__in=scope,
                active_model__status=DeployedModel.Status.READY,
                # A mis-linked FK to another project's deployment never routes, so
                # its metadata must not ride out on an alias row either.
                active_model__project_id=F("project_id"),
            )
        )
        finetuned += [_capability_alias_to_dict(a) for a in capabilities]

    non_finetuned = (
        [
            {
                "id": m.slug,
                "object": "model",
                "created": 0,
                "owned_by": m.vendor,
                "finetuned": False,
            }
            for m in inference_models()
        ]
        if settings.OPENROUTER_PROXY_ENABLED and getattr(settings, "OPENROUTER_API_KEY", None)
        else []
    )

    return Response({"object": "list", "data": finetuned + non_finetuned})


@api_view(["GET", "DELETE"])
@permission_classes([IsAuthenticated])
def model_detail(request: Request, model_id: str) -> Response:
    if is_inference_model(model_id):
        if request.method == "DELETE":
            return Response(
                {
                    "error": {
                        "message": (
                            f"'{model_id}' is not a fine-tuned model and cannot be deleted. "
                            "Only models deployed through Overmind fine-tuning can be deleted."
                        ),
                        "type": "invalid_request_error",
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(
            {
                "error": {
                    "message": f"'{model_id}' is not a fine-tuned model. Use GET /api/v1/models to list all available models.",
                    "type": "invalid_request_error",
                }
            },
            status=status.HTTP_404_NOT_FOUND,
        )

    if model_id.startswith(CAPABILITY_ALIAS_PREFIX):
        if request.method == "DELETE":
            return Response(
                {
                    "error": {
                        "message": (
                            f"'{model_id}' is a capability alias and cannot be deleted. "
                            "Delete the concrete deployment by its own model id."
                        ),
                        "type": "invalid_request_error",
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        aliased, alias_error = _resolve_alias(request, model_id)
        if alias_error is not None:
            return alias_error
        return Response(_deployed_model_to_dict(aliased))

    if str(model_id).startswith("dedicated/"):
        from overbae.services.dedicated import lookup

        row = lookup(model_id, project_ids_for(request.user, request.auth))
        if row is None:
            return Response(
                {
                    "error": {
                        "message": f"Model '{model_id}' not found.",
                        "type": "invalid_request_error",
                    }
                },
                status=status.HTTP_404_NOT_FOUND,
            )
        if request.method == "DELETE":
            return Response(
                {
                    "error": {
                        "message": (
                            f"'{model_id}' is a dedicated deployment. Stop it from the model page."
                        ),
                        "type": "invalid_request_error",
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(_dedicated_model_dict(row))

    try:
        deployed = DeployedModel.objects.get(
            model_id=model_id,
            project_id__in=project_ids_for(request.user, request.auth),
        )
    except DeployedModel.DoesNotExist:
        return Response(
            {
                "error": {
                    "message": f"Model '{model_id}' not found.",
                    "type": "invalid_request_error",
                }
            },
            status=status.HTTP_404_NOT_FOUND,
        )

    if request.method == "GET":
        return Response(_deployed_model_to_dict(deployed))

    if deployed.status in (DeployedModel.Status.DELETING, DeployedModel.Status.DELETED):
        return Response(
            {
                "error": {
                    "message": f"Model '{model_id}' is already being deleted (status: {deployed.status}).",
                    "type": "invalid_request_error",
                }
            },
            status=status.HTTP_409_CONFLICT,
        )

    DeployedModel.objects.filter(pk=deployed.pk).update(status=DeployedModel.Status.DELETING)
    try:
        get_inference_client().delete_model(model_id)
    except (InferenceClientError, _requests.exceptions.RequestException) as exc:
        logger.warning("Failed to delete model %s from inference backend: %s", model_id, exc)
        DeployedModel.objects.filter(pk=deployed.pk).update(status=DeployedModel.Status.FAILED)
        return Response(
            {
                "error": {
                    "message": f"Failed to remove model from inference backend: {exc}",
                    "type": "server_error",
                }
            },
            status=status.HTTP_502_BAD_GATEWAY,
        )

    DeployedModel.objects.filter(pk=deployed.pk).update(status=DeployedModel.Status.DELETED)
    try:
        # DELETED is a soft status (the row stays), so the graph needs an explicit
        # reprojection to stop reading the deployment as live.

        deployed.refresh_from_db()
    except Exception:  # noqa: BLE001 — graph projection must never break decommission
        logger.warning("context graph deployed-model decommission projection failed", exc_info=True)
    return Response({"id": model_id, "object": "model", "deleted": True})
