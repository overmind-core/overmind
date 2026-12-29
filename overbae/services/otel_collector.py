"""ConnectRPC client for reading project traces from the OTel collector."""

from __future__ import annotations

import json
import logging
import os
import time
import warnings
from collections.abc import Iterable, Iterator, Mapping
from contextlib import suppress
from datetime import UTC, datetime
from functools import cache
from itertools import batched
from typing import Any
from uuid import UUID

import httpx
import jwt
import orjson
from django.conf import settings
from django.db import connections
from django.db.models import Min
from django.utils.dateparse import parse_datetime

from overbae.api import overmind_attrs as oc_attrs
from overbae.models import Capability, Project, ProjectMembership, TelemetryInbox
from overbae.services.span_pricing import stamp_span_cost
from overbae.services.spans import Span, span_from_record

logger = logging.getLogger(__name__)

_RPC_LIST_TRACES = "/api.v1.TraceService/ListTraces"
_RPC_READ_SPANS = "/api.v1.TraceService/ReadSpans"
_RPC_LIST_TRACE_IDS = "/api.v1.TraceService/ListTraceIds"
_TIMEOUT_SECONDS = 15.0
# A collector deployment and a slow judge both fit.
_SCORE_SECONDS = 900
_SCORE_RETRY_SECONDS = 2
# An answer holds up to 16 MB of text, and the load balancer waits 60 seconds.
_READ_SECONDS = 55
# The most rows or IDs in one request.
_PAGE_SIZE = 500
# The collector refuses an export over 32 MB.
_EXPORT_BYTES = 24 * 1024 * 1024
# Trace IDs in one answer.
_ID_PAGE = 100_000
# The collector waits up to 30 seconds for an export to be stored, and is asked this often.
_STORED_TRIES = 6
_ORDER_FIELDS = {
    "duration_ns": "ORDER_FIELD_DURATION",
    "model": "ORDER_FIELD_MODEL",
    "name": "ORDER_FIELD_NAME",
    "service_name": "ORDER_FIELD_SERVICE_NAME",
    "start_time_ns": "ORDER_FIELD_START_TIME",
    "status_code": "ORDER_FIELD_STATUS_CODE",
    "total_cost": "ORDER_FIELD_TOTAL_COST",
    "total_tokens": "ORDER_FIELD_TOTAL_TOKENS",
}


class CollectorError(RuntimeError):
    """The collector could not be reached or rejected the read."""


def enabled() -> bool:
    return bool(getattr(settings, "OTEL_URL", ""))


def _base_url() -> str:
    return str(getattr(settings, "OTEL_URL", "")).strip().rstrip("/")


def _token_for_project(project_id: Any, token_type: str = "access") -> str | None:
    user_id = (
        ProjectMembership.objects.filter(project_id=project_id, user__is_active=True)
        .order_by("created_at")
        .values_list("user_id", flat=True)
        .first()
    )
    if user_id is None:
        user_id = (
            Project.objects.filter(pk=project_id, owner__is_active=True)
            .values_list("owner_id", flat=True)
            .first()
        )
    if user_id is None:
        return None
    payload = {
        "user_id": int(user_id),
        "token_type": token_type,
        "exp": int(time.time()) + 120,
    }
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return jwt.encode(payload, settings.SECRET_KEY, algorithm="HS256")


def _headers(project_id: Any, token: str | None) -> dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "X-Project-Id": str(project_id),
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


@cache
def _http() -> httpx.Client:
    """One connection pool for each process."""
    return httpx.Client(limits=httpx.Limits(max_connections=None, max_keepalive_connections=32))


os.register_at_fork(after_in_child=_http.cache_clear)


def _json_bytes(value: Any) -> bytes:
    try:
        return orjson.dumps(value)
    except orjson.JSONEncodeError:
        # A prompt can hold half of a surrogate pair, which orjson refuses.
        return json.dumps(value).encode()


def _refusal_level(response: httpx.Response) -> int:
    """Our own token refused is the platform's fault, like a 5xx; the rest is the caller's. With a
    503 the collector asks to be tried again."""
    ours = response.status_code >= 500 or response.status_code in (401, 403)
    return logging.ERROR if ours and response.status_code != 503 else logging.WARNING


def _refusal(response: httpx.Response) -> str:
    if response.status_code == 503:
        with suppress(orjson.JSONDecodeError, KeyError, TypeError):
            return str(orjson.loads(response.content)["message"])
    return f"Trace collector returned HTTP {response.status_code}."


def _call(
    project_id: Any,
    path: str,
    body: dict[str, Any] | None = None,
    timeout: float = _TIMEOUT_SECONDS,
    after: str = "",
) -> dict[str, Any]:
    """The answer of one RPC. With the receipt of an export in ``after``, the collector answers
    once it has stored that export."""
    if not enabled():
        raise CollectorError("Trace collector is not configured.")
    headers = _headers(project_id, _token_for_project(project_id))
    if after:
        headers["X-Overmind-After"] = after
    try:
        response = _http().post(
            _base_url() + path, headers=headers, content=_json_bytes(body or {}), timeout=timeout
        )
    except httpx.HTTPError as exc:
        logger.warning(
            "Collector request %s failed for project %s: %s", path, project_id, type(exc).__name__
        )
        raise CollectorError("Trace collector is unreachable.") from exc
    if response.status_code >= 400:
        logger.log(
            _refusal_level(response),
            "Collector request %s returned %s for project %s: %s",
            path,
            response.status_code,
            project_id,
            response.text[:200],
            extra={"project_id": project_id},
        )
        raise CollectorError(_refusal(response))
    try:
        data = orjson.loads(response.content)
    except orjson.JSONDecodeError as exc:
        logger.warning("Collector request %s returned non-JSON for project %s", path, project_id)
        raise CollectorError("Trace collector returned an invalid response.") from exc
    return data if isinstance(data, dict) else {}


def _span_from_collector(
    project_id: Any,
    raw: Mapping[str, Any],
    capabilities: Mapping[str, Capability],
) -> Span:
    record: dict[str, Any] = {
        "span_id": str(raw.get("spanId") or ""),
        "trace_id": str(raw.get("traceId") or ""),
        "parent_span_id": raw.get("parentSpanId") or None,
        "name": str(raw.get("name") or ""),
        "kind": int(raw.get("kind") or 0),
        "start_time_ns": int(raw.get("startTimeNs") or 0),
        "end_time_ns": int(raw.get("endTimeNs") or 0),
        "status_code": int(raw.get("statusCode") or 0),
        "status_message": str(raw.get("statusMessage") or ""),
        "service_name": str(raw.get("serviceName") or ""),
        "resource_attrs": dict(raw.get("resourceAttributes") or {}),
        "scope_name": str(raw.get("scopeName") or ""),
        "scope_version": str(raw.get("scopeVersion") or ""),
        "attributes": dict(raw.get("attributes") or {}),
        "events": list(raw.get("events") or []),
        "links": list(raw.get("links") or []),
        "span_type": str(raw.get("spanType") or ""),
    }
    if raw.get("durationNs") is not None:
        record["duration_ns"] = int(raw["durationNs"])
    span = span_from_record(project_id, record)
    if raw.get("receivedAt"):
        span.received_at = parse_datetime(raw["receivedAt"])
    cap_id = span.attributes.get(oc_attrs.CAPABILITY_ID) or span.resource_attrs.get(
        oc_attrs.CAPABILITY_ID
    )
    if cap_id and str(cap_id) in capabilities:
        span.capability = capabilities[str(cap_id)]
    return span


def existing_trace_ids(project_id: Any, trace_ids: Iterable[str]) -> set[str]:
    ids = list(dict.fromkeys(str(tid) for tid in trace_ids if tid))
    found: set[str] = set()
    for chunk in batched(ids, _PAGE_SIZE, strict=False):
        data = _call(
            project_id, _RPC_LIST_TRACES, {"traceIds": list(chunk), "pageSize": _PAGE_SIZE}
        )
        found.update(row["span"]["traceId"] for row in data.get("rows") or [])
    return found


def _read_answers(
    project_id: Any, kind: str, ids: Iterable[str]
) -> Iterator[tuple[list[str], dict[str, Any]]]:
    """Each ``ReadSpans`` answer with the IDs it covers. ``kind`` is traceIds or spanIds."""
    wanted = dict.fromkeys(str(value) for value in ids if value)
    for chunk in batched(wanted, _PAGE_SIZE, strict=False):
        waiting = list(chunk)
        while waiting:
            answer = _call(project_id, _RPC_READ_SPANS, {kind: waiting}, timeout=_READ_SECONDS)
            covered = int(answer.get("idsRead") or 0)
            if covered < 1:
                raise CollectorError("Trace collector returned an invalid response.")
            yield waiting[:covered], answer
            waiting = waiting[covered:]


def _attach_score(span: Span, score: Mapping[str, Any]) -> None:
    source = score.get("sourceType")
    evaluation = {"metrics": json.loads(score.get("metricsJson") or "{}")}
    if score.get("score") is not None:
        evaluation["score"] = score["score"]
    if score.get("reason"):
        evaluation["reason"] = score["reason"]
    attrs = span.eval_attributes or {}
    if source == "trajectory":
        if score.get("spanCount") is not None:
            evaluation["span_count"] = score["spanCount"]
        attrs["trajectory"] = evaluation
    elif source == "span":
        attrs.update(evaluation)
    span.eval_attributes = attrs


def iter_traces(project_id: Any, trace_ids: Iterable[str]) -> Iterator[tuple[str, list[Span]]]:
    """Each trace that exists, in the order asked for, with its spans in start order and their
    scores. Only one answer of the collector is in memory at a time."""
    capabilities = None
    for covered, answer in _read_answers(project_id, "traceIds", trace_ids):
        if capabilities is None:
            capabilities = {
                str(cap.id): cap
                for cap in Capability.objects.filter(project_id=project_id).current()
            }
        by_trace: dict[str, list[Span]] = {}
        scored: dict[tuple[str, str], Span] = {}
        for raw in answer.pop("spans", None) or []:
            span = _span_from_collector(project_id, raw, capabilities)
            by_trace.setdefault(span.trace_id, []).append(span)
            scored[(span.trace_id, span.span_id)] = span
        # The score of a trace is on its root. Without one, the first span whose parent is missing
        # stands for it.
        for trace_id, spans in by_trace.items():
            sent = {span.span_id for span in spans}
            tops = [span for span in spans if span.parent_span_id not in sent]
            if tops:
                scored[(trace_id, trace_id)] = min(
                    tops, key=lambda span: (span.parent_span_id is not None, span.start_time_ns)
                )
        for score in answer.pop("scores", None) or []:
            if span := scored.get((score.get("traceId"), score.get("sourceId"))):
                _attach_score(span, score)
        for trace_id in covered:
            if spans := by_trace.pop(trace_id, None):
                yield trace_id, sorted(spans, key=lambda span: span.start_time_ns)


def fetch_traces(project_id: Any, trace_ids: Iterable[str]) -> dict[str, list[Span]]:
    return dict(iter_traces(project_id, trace_ids))


def _parse_bool(value: Any, name: str) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("true", "1", "yes"):
        return True
    if text in ("false", "0", "no"):
        return False
    raise ValueError(f"Invalid boolean for {name}: {value!r}.")


def _parse_int(value: Any, name: str) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid integer for {name}: {value!r}.") from exc


def _parse_float(value: Any, name: str) -> float:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid number for {name}: {value!r}.") from exc


def _parse_uuid(value: Any, name: str) -> str:
    try:
        return str(UUID(str(value).strip()))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid UUID for {name}: {value!r}.") from exc


def _parse_iso_ns(value: Any, name: str) -> int:
    parsed = parse_datetime(str(value).strip())
    if parsed is None:
        raise ValueError(f"Invalid datetime for {name}: {value!r}.")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return int(parsed.timestamp() * 1_000_000_000)


# What ``_translate_selection`` reads.
SELECTION_FILTERS = (
    "project",
    "capability",
    "conversation",
    "trace_id",
    "kind",
    "span_type",
    "status_code",
    "service_name",
    "name",
    "operation",
    "signal_event",
    "service_name__in",
    "duration_ns__gte",
    "duration_ns__lte",
    "min_duration_ms",
    "max_duration_ms",
    "start_time_ns__gte",
    "start_time_ns__lte",
    "received_at__gte",
    "received_at__lte",
    "last_received_ms__gte",
    "last_received_ms__lt",
    "has_error",
    "total_tokens__gte",
    "total_tokens__lte",
    "total_cost__gte",
    "total_cost__lte",
    "session",
    "model",
    "has_model",
    "unbound",
)


def _translate_selection(
    project_id: Any,
    filters: Mapping[str, Any],
    search: str = "",
    ordering: str = "",
) -> dict[str, Any] | None:
    """The ``ListTraces`` request, or None when nothing can match."""
    clean = {str(k): v for k, v in (filters or {}).items() if v not in (None, "")}
    order = (ordering or "-start_time_ns").strip()
    ascending = not order.startswith("-")
    order_field = order.lstrip("-")
    req: dict[str, Any] = {
        "allSpans": False,
        "ascending": ascending,
        "orderBy": _ORDER_FIELDS.get(order_field, "ORDER_FIELD_START_TIME"),
    }

    if "project" in clean:
        wanted_project = _parse_uuid(clean["project"], "project")
        if wanted_project != str(project_id):
            return None

    if "trace_id" in clean:
        req["traceId"] = str(clean["trace_id"]).strip()
    name_contains = str(clean.get("name") or search or clean.get("operation") or "").strip()
    if name_contains:
        req["nameContains"] = name_contains
    if "service_name__in" in clean:
        services = [s.strip() for s in str(clean["service_name__in"]).split(",") if s.strip()]
        if services:
            req["serviceNames"] = services
    elif "service_name" in clean:
        req["serviceNames"] = [str(clean["service_name"]).strip()]

    if "status_code" in clean:
        req["statusCode"] = _parse_int(clean["status_code"], "status_code")
    if "has_error" in clean:
        req["hasError"] = _parse_bool(clean["has_error"], "has_error")

    duration_gte = None
    if "duration_ns__gte" in clean:
        duration_gte = _parse_int(clean["duration_ns__gte"], "duration_ns__gte")
    elif "min_duration_ms" in clean:
        duration_gte = int(_parse_float(clean["min_duration_ms"], "min_duration_ms") * 1_000_000)
    if duration_gte is not None:
        req["durationNsGte"] = str(duration_gte)

    duration_lte = None
    if "duration_ns__lte" in clean:
        duration_lte = _parse_int(clean["duration_ns__lte"], "duration_ns__lte")
    elif "max_duration_ms" in clean:
        duration_lte = int(_parse_float(clean["max_duration_ms"], "max_duration_ms") * 1_000_000)
    if duration_lte is not None:
        req["durationNsLte"] = str(duration_lte)

    start_gte = None
    if "start_time_ns__gte" in clean:
        start_gte = _parse_int(clean["start_time_ns__gte"], "start_time_ns__gte")
    if "received_at__gte" in clean:
        req["receivedAtMsGte"] = str(
            _parse_iso_ns(clean["received_at__gte"], "received_at__gte") // 1_000_000
        )
    if start_gte is not None:
        req["startTimeNsGte"] = str(start_gte)

    start_lte = None
    if "start_time_ns__lte" in clean:
        start_lte = _parse_int(clean["start_time_ns__lte"], "start_time_ns__lte")
    if "received_at__lte" in clean:
        req["receivedAtMsLte"] = str(
            _parse_iso_ns(clean["received_at__lte"], "received_at__lte") // 1_000_000
        )
    if start_lte is not None:
        req["startTimeNsLte"] = str(start_lte)
    # When the latest span of a trace arrived.
    if "last_received_ms__gte" in clean:
        value = _parse_int(clean["last_received_ms__gte"], "last_received_ms__gte")
        req["lastReceivedMsGte"] = str(value)
    if "last_received_ms__lt" in clean:
        value = _parse_int(clean["last_received_ms__lt"], "last_received_ms__lt")
        req["lastReceivedMsLt"] = str(value)

    if "model" in clean:
        req["model"] = str(clean["model"]).strip()
    if "has_model" in clean:
        req["hasModel"] = _parse_bool(clean["has_model"], "has_model")
    elif clean.get("span_type") == "llm_call":
        req["hasModel"] = True
    if "span_type" in clean and clean.get("span_type") != "llm_call":
        req["spanType"] = str(clean["span_type"])

    if "total_tokens__gte" in clean:
        req["totalTokensGte"] = str(_parse_int(clean["total_tokens__gte"], "total_tokens__gte"))
    if "total_tokens__lte" in clean:
        req["totalTokensLte"] = str(_parse_int(clean["total_tokens__lte"], "total_tokens__lte"))
    if "total_cost__gte" in clean:
        req["totalCostGte"] = _parse_float(clean["total_cost__gte"], "total_cost__gte")
    if "total_cost__lte" in clean:
        req["totalCostLte"] = _parse_float(clean["total_cost__lte"], "total_cost__lte")

    if "capability" in clean:
        req["capabilityId"] = _parse_uuid(clean["capability"], "capability")
        req["allSpans"] = True
    if "unbound" in clean:
        req["unboundOnly"] = _parse_bool(clean["unbound"], "unbound")
    if "kind" in clean:
        req["spanKind"] = _parse_int(clean["kind"], "kind")
    if "signal_type" in clean:
        req["signalType"] = str(clean["signal_type"])
    if "has_failure" in clean:
        req["hasFailure"] = _parse_bool(clean["has_failure"], "has_failure")

    if session := clean.get("session") or clean.get("conversation"):
        req["conversationId"] = str(session)

    if "signal_event" in clean:
        event_id = str(clean["signal_event"]).strip()
        if not event_id or len(event_id) > 128:
            raise ValueError("Invalid signal_event ID.")
        events = list_signal_events(project_id, eventId=event_id, pageSize=1).get("events") or []
        if not events:
            return None
        event = events[0]
        raw_ids = (event.get("details") or {}).get("traceIds") or (
            [event["traceId"]] if event.get("traceId") else []
        )
        req["traceIds"] = [str(tid) for tid in raw_ids if tid]
        if not req["traceIds"]:
            return None

    return req


def _selection_request(
    project_id: Any,
    filters: Mapping[str, Any],
    search: str,
    ordering: str,
    exclude_trace_ids: Iterable[str],
) -> dict[str, Any] | None:
    request = _translate_selection(project_id, filters, search, ordering)
    excluded = list(dict.fromkeys(str(tid) for tid in exclude_trace_ids if tid))
    if request is not None and excluded:
        request["excludeTraceIds"] = excluded
    return request


def count_selection(
    project_id: Any,
    *,
    filters: Mapping[str, Any],
    search: str = "",
    ordering: str = "",
    exclude_trace_ids: Iterable[str] = (),
    limit: int | None = None,
) -> int:
    request = _selection_request(project_id, filters, search, ordering, exclude_trace_ids)
    if request is None:
        return 0
    data = _call(project_id, _RPC_LIST_TRACES, {**request, "pageSize": 1})
    total = int(data.get("traceCount") or 0)
    return min(total, limit) if limit else total


def iter_selection_trace_ids(
    project_id: Any,
    *,
    filters: Mapping[str, Any],
    search: str = "",
    ordering: str = "",
    exclude_trace_ids: Iterable[str] = (),
    limit: int | None = None,
) -> Iterator[str]:
    request = _selection_request(project_id, filters, search, ordering, exclude_trace_ids)
    left, token = limit, ""
    while request is not None:
        body = {**request, "pageSize": min(left or _ID_PAGE, _ID_PAGE), "pageToken": token}
        data = _call(project_id, _RPC_LIST_TRACE_IDS, body, timeout=_READ_SECONDS)
        ids = data.get("traceIds") or []
        yield from ids
        token = data.get("nextPageToken") or ""
        left = left and left - len(ids)
        if not token or left == 0:
            return


_RPC_LIST_SCORES = "/api.v1.TraceService/ListTraceScores"
_RPC_HEALTH = "/api.v1.TraceService/GetCapabilityHealth"
_RPC_FAILURES = "/api.v1.TraceService/ListFailures"
_RPC_SESSIONS = "/api.v1.TraceService/ListSessions"
_RPC_CAPABILITY_ACTIVITY = "/api.v1.TraceService/ListCapabilityActivity"
_RPC_CAPABILITY_USAGE = "/api.v1.TraceService/GetCapabilityUsage"
_RPC_ROOT_OUTCOMES = "/api.v1.TraceService/ListRootOutcomes"
_RPC_CONNECTOR_GROUPS = "/api.v1.TraceService/ListConnectorSpanGroups"
_RPC_COUNT_CONNECTOR = "/api.v1.TraceService/CountConnectorSpans"
_RPC_RELABEL_CONNECTOR = "/api.v1.TraceService/RelabelConnectorSpans"
_RPC_SCORE_OUTPUT = "/api.v1.EvalService/ScoreOutput"
_RPC_DELETE_CONNECTOR = "/api.v1.TraceService/DeleteConnectorSpans"
_RPC_SIGNALS_CATALOG = "/api.v1.SignalService/ListSignalCatalog"
_RPC_SIGNALS_SET = "/api.v1.SignalService/SetSignalSubscription"
_RPC_SIGNALS_EVENTS = "/api.v1.SignalService/ListSignalEvents"
_RPC_SIGNALS_INSIGHTS = "/api.v1.SignalService/GetSignalInsights"
_RPC_SIGNALS_RUN = "/api.v1.SignalService/RunSignals"
_RPC_LIST_MODELS = "/api.v1.TraceService/ListModels"
_RPC_LIST_SERVICES = "/api.v1.TraceService/ListServices"


def list_trace_page(
    project_id: Any,
    *,
    filters: Mapping[str, Any],
    ordering: str = "",
    page_size: int = 50,
    page_token: str = "",
    all_spans: bool = False,
) -> dict[str, Any]:
    request = _translate_selection(project_id, filters, ordering=ordering)
    if request is None:
        return {"rows": [], "totalCount": 0, "nextPageToken": ""}
    body = {**request, "pageSize": page_size, "allSpans": all_spans}
    if page_token:
        body["pageToken"] = page_token
    return _call(project_id, _RPC_LIST_TRACES, body)


def read_spans(project_id: Any, span_ids: Iterable[str]) -> Iterator[dict[str, Any]]:
    """The collector's whole spans, in the order asked for. One that is gone is left out."""
    for _, answer in _read_answers(project_id, "spanIds", span_ids):
        yield from answer.get("spans") or []


def list_trace_scores(project_id: Any, trace_ids: Iterable[str]) -> list[dict[str, Any]]:
    """The scores of these traces, oldest first."""
    ids = list(dict.fromkeys(trace_ids))
    # The collector refuses a request without IDs.
    if not ids:
        return []
    return list(_call(project_id, _RPC_LIST_SCORES, {"traceIds": ids}).get("scores") or [])


def capability_health(project_id: Any, capability_id: str = "", days: int = 7) -> dict[str, Any]:
    return _call(
        project_id,
        _RPC_HEALTH,
        {"capabilityId": capability_id, "days": days},
    )


def list_failures(
    project_id: Any, capability_id: str = "", since_days: int = 7, limit: int = 50
) -> list[dict[str, Any]]:
    data = _call(
        project_id,
        _RPC_FAILURES,
        {"capabilityId": capability_id, "sinceDays": since_days, "limit": limit},
    )
    return list(data.get("failures") or [])


def list_sessions(
    project_id: Any, conversation_id: str = "", page_size: int = 50
) -> list[dict[str, Any]]:
    data = _call(
        project_id, _RPC_SESSIONS, {"conversationId": conversation_id, "pageSize": page_size}
    )
    return list(data.get("sessions") or [])


def capability_activity(project_id: Any) -> dict[str, dict[str, Any]]:
    """``traceCount`` and ``spanTypes`` per capability ID that a span names."""
    data = _call(project_id, _RPC_CAPABILITY_ACTIVITY)
    return {row["capabilityId"]: row for row in data.get("capabilities", [])}


def capability_usage(project_id: Any, capability_id: Any, since_ns: int = 0) -> dict[str, Any]:
    return _call(
        project_id,
        _RPC_CAPABILITY_USAGE,
        {"capabilityId": str(capability_id), "startTimeNsGte": str(since_ns)},
    )


def list_root_outcomes(
    project_id: Any, capability_id: Any, *, since: datetime, until: datetime, after: str, limit: int
) -> list[dict[str, Any]]:
    """Root spans a capability received from ``since`` up to ``until``, in span ID order."""
    data = _call(
        project_id,
        _RPC_ROOT_OUTCOMES,
        {
            "capabilityId": str(capability_id),
            "receivedAtMsGte": str(int(since.timestamp() * 1000)),
            "receivedAtMsLt": str(int(until.timestamp() * 1000)),
            "afterSpanId": after,
            "limit": limit,
        },
    )
    return list(data.get("outcomes") or [])


def connector_span_groups(project_id: Any, credential_id: str) -> list[dict[str, Any]]:
    data = _call(project_id, _RPC_CONNECTOR_GROUPS, {"credentialId": credential_id})
    return list(data.get("groups") or [])


def count_connector_spans(
    project_id: Any,
    credential_id: str,
    *,
    start_ns: int | None = None,
    end_ns: int | None = None,
    with_trace_ids: bool = False,
) -> dict[str, Any]:
    """How many ``spans`` a connector imported that start in the window, and how many ``traces``
    of its source they come from (and which, in ``traceIds``)."""
    body = {"credentialId": credential_id, "withTraceIds": with_trace_ids}
    if start_ns is not None:
        body["startTimeNsGte"] = str(start_ns)
    if end_ns is not None:
        body["startTimeNsLt"] = str(end_ns)
    return _call(project_id, _RPC_COUNT_CONNECTOR, body)


def relabel_connector_spans(
    project_id: Any, credential_id: str, groups: list[dict[str, Any]]
) -> int:
    # One update over every span of the project. The load balancer waits 60 seconds.
    data = _call(
        project_id,
        _RPC_RELABEL_CONNECTOR,
        {"credentialId": credential_id, "groups": groups},
        timeout=_READ_SECONDS,
    )
    return int(data.get("updated") or 0)


def score_output(project_id: Any, request: dict[str, Any]) -> dict[str, Any]:
    """One output's score. The collector goes on scoring when a connection drops, and gives an
    identical request the same result, so asking again costs nothing. It waits on a thread of
    its own, whose database connections it closes: the proxy drops one that is idle this long."""
    if not enabled():
        raise CollectorError("Trace collector is not configured.")
    deadline = time.monotonic() + _SCORE_SECONDS
    while True:
        headers = _headers(project_id, _token_for_project(project_id, "service"))
        connections.close_all()
        try:
            response = _http().post(
                _base_url() + _RPC_SCORE_OUTPUT,
                headers=headers,
                content=_json_bytes(request),
                timeout=60,
            )
        except httpx.HTTPError:
            reason = "Trace collector is unreachable."
        else:
            if response.status_code == 200:
                return response.json()
            reason = f"Trace collector returned HTTP {response.status_code}."
            # 404 is the collector of the release before this one, while a deploy replaces it.
            if response.status_code < 500 and response.status_code != 404:
                logger.log(
                    _refusal_level(response),
                    "Collector refused to score for project %s: HTTP %s",
                    project_id,
                    response.status_code,
                )
                raise CollectorError(reason)
        if time.monotonic() >= deadline:
            logger.error("Collector did not score for project %s in time: %s", project_id, reason)
            raise CollectorError(reason)
        time.sleep(_SCORE_RETRY_SECONDS)


def delete_connector_spans(project_id: Any, credential_id: str) -> int:
    body = {"credentialId": credential_id}
    data = _call(project_id, _RPC_DELETE_CONNECTOR, body, timeout=_READ_SECONDS)
    return int(data.get("deleted") or 0)


def list_signal_catalog(project_id: Any, service_name: str = "") -> dict[str, Any]:
    return _call(project_id, _RPC_SIGNALS_CATALOG, {"serviceName": service_name})


def set_signal_subscription(
    project_id: Any,
    *,
    signal_type: str,
    enabled_flag: bool,
    service_name: str = "",
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return _call(
        project_id,
        _RPC_SIGNALS_SET,
        {
            "serviceName": service_name,
            "signalType": signal_type,
            "enabled": enabled_flag,
            "config": config or {},
        },
    )


def list_signal_events(project_id: Any, **body: Any) -> dict[str, Any]:
    return _call(project_id, _RPC_SIGNALS_EVENTS, body)


def _otlp_value(value: Any) -> dict[str, Any]:
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    if isinstance(value, dict):
        return {"kvlistValue": {"values": _otlp_attributes(value)}}
    if isinstance(value, list):
        return {"arrayValue": {"values": [_otlp_value(item) for item in value]}}
    return {"stringValue": "" if value is None else str(value)}


def _otlp_attributes(attributes: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    return [
        {"key": str(key), "value": _otlp_value(value)} for key, value in (attributes or {}).items()
    ]


def spans_to_otlp(spans: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Turn product span dicts into one OTLP/JSON export."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for span in spans:
        service = str(span.get("service_name") or "overmind")
        attributes = {**(span.get("usage") or {}), **(span.get("attributes") or {})}
        stamp_span_cost(attributes, start_time_ns=int(span.get("start_time_ns") or 0))
        if span.get("span_type"):
            attributes.setdefault("overmind.span.type", span["span_type"])
        capability = span.get("capability")
        capability_id = getattr(capability, "id", None) or span.get("capability_id")
        if capability_id:
            attributes.setdefault("overmind.capability.id", str(capability_id))
        otlp_span = {
            "traceId": str(span.get("trace_id") or ""),
            "spanId": str(span.get("span_id") or ""),
            "name": str(span.get("name") or ""),
            "kind": int(span.get("kind") or 1),
            "startTimeUnixNano": str(span.get("start_time_ns") or 0),
            "endTimeUnixNano": str(span.get("end_time_ns") or 0),
            "attributes": _otlp_attributes(attributes),
            "status": {"code": int(span.get("status_code") or 0)},
        }
        if span.get("parent_span_id"):
            otlp_span["parentSpanId"] = str(span["parent_span_id"])
        if span.get("status_message"):
            otlp_span["status"]["message"] = str(span["status_message"])
        otlp_span["events"] = [
            {
                "name": event.get("name", ""),
                "timeUnixNano": str(event.get("time_unix_nano") or 0),
                "attributes": _otlp_attributes(event.get("attributes")),
            }
            for event in span.get("events") or []
        ]
        otlp_span["links"] = [
            {
                "traceId": link.get("trace_id", ""),
                "spanId": link.get("span_id", ""),
                "attributes": _otlp_attributes(link.get("attributes")),
            }
            for link in span.get("links") or []
        ]
        resource = {**(span.get("resource_attrs") or {}), "service.name": service}
        scope = {"name": span.get("scope_name") or "", "version": span.get("scope_version") or ""}
        grouped.setdefault(json.dumps([resource, scope], sort_keys=True), []).append(otlp_span)
    return {
        "resourceSpans": [
            {
                "resource": {"attributes": _otlp_attributes(json.loads(group)[0])},
                "scopeSpans": [{"scope": json.loads(group)[1], "spans": items}],
            }
            for group, items in grouped.items()
        ]
    }


def ingest_spans(project_id: Any, spans: Iterable[Mapping[str, Any]]) -> str:
    """Hand spans to the collector as one or more OTLP exports. It keeps them from the moment it
    answers, and stores them a moment later: ``wait_until_stored`` takes the returned receipt."""
    payload = list(spans)
    if not payload:
        return ""
    if not enabled():
        raise CollectorError("Trace collector is not configured.")
    body = _json_bytes(spans_to_otlp(payload))
    if len(body) > _EXPORT_BYTES and len(payload) > 1:
        half = len(payload) // 2
        ingest_spans(project_id, payload[:half])
        return ingest_spans(project_id, payload[half:])
    try:
        response = _http().post(
            f"{_base_url()}/v1/traces",
            headers=_headers(project_id, _token_for_project(project_id)),
            content=body,
            timeout=_READ_SECONDS,
        )
    except httpx.HTTPError as exc:
        raise CollectorError("Trace collector is unreachable.") from exc
    if response.status_code >= 400:
        raise CollectorError(_refusal(response))
    return response.headers.get("x-overmind-receipt", "")


def wait_until_stored(project_id: Any, receipt: str) -> None:
    """Return once every read sees the export with this receipt, and all before it."""
    for attempt in range(_STORED_TRIES if receipt else 0):
        try:
            _call(project_id, _RPC_LIST_SERVICES, timeout=_READ_SECONDS, after=receipt)
            return
        except CollectorError:
            if attempt == _STORED_TRIES - 1:
                raise
            time.sleep(1)


def stored_until(project_id: Any) -> int:
    """The Unix time in ms before which every span that arrived can be read."""
    waiting = TelemetryInbox.objects.filter(
        project_id=project_id, kind=TelemetryInbox.Kind.TRACES, error=""
    )
    oldest = waiting.aggregate(oldest=Min("received_at_ms"))["oldest"]
    return int(time.time() * 1000) if oldest is None else oldest
