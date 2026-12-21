"""ConnectRPC client for reading project traces from the OTel collector."""

from __future__ import annotations

import json
import logging
import time
import warnings
from collections.abc import Iterable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
import jwt
from django.conf import settings
from django.db import connections
from django.utils.dateparse import parse_datetime

from overbae.api import overmind_attrs as oc_attrs
from overbae.models import Capability, Project, ProjectMembership
from overbae.services.span_pricing import stamp_span_cost
from overbae.services.spans import Span, span_from_record

logger = logging.getLogger(__name__)

_RPC_LIST_TRACES = "/api.v1.TraceService/ListTraces"
_RPC_GET_TRACE = "/api.v1.TraceService/GetTrace"
_TIMEOUT_SECONDS = 15.0
# A collector deployment and a slow judge both fit.
_SCORE_SECONDS = 900
_SCORE_RETRY_SECONDS = 2
_LIST_PAGE_SIZE = 500
_FETCH_WORKERS = 8
_EXACT_EXCLUDE_CAP = 50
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


def _client(
    project_id: Any, token_type: str = "access", timeout: float = _TIMEOUT_SECONDS
) -> httpx.Client:
    token = _token_for_project(project_id, token_type)
    return httpx.Client(
        base_url=_base_url(),
        headers=_headers(project_id, token),
        timeout=timeout,
        limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
    )


def _refusal_level(response: httpx.Response) -> int:
    """Our own token refused is the platform's fault, like a 5xx; the rest is the caller's."""
    ours = response.status_code >= 500 or response.status_code in (401, 403)
    return logging.ERROR if ours else logging.WARNING


def _rpc(
    client: httpx.Client,
    path: str,
    body: dict[str, Any],
    *,
    project_id: Any,
    allow_not_found: bool = False,
) -> dict[str, Any] | None:
    try:
        response = client.post(path, json=body)
    except httpx.HTTPError as exc:
        logger.warning(
            "Collector request %s failed for project %s: %s", path, project_id, type(exc).__name__
        )
        raise CollectorError("Trace collector is unreachable.") from exc
    if allow_not_found and response.status_code == 404:
        return None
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
        raise CollectorError(f"Trace collector returned HTTP {response.status_code}.")
    try:
        data = response.json()
    except ValueError as exc:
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


def has_traces(project_id: Any) -> bool:
    with _client(project_id) as client:
        data = _rpc(client, _RPC_LIST_TRACES, {"pageSize": 1}, project_id=project_id) or {}
    return int(data.get("totalCount") or 0) > 0


def existing_trace_ids(project_id: Any, trace_ids: Iterable[str]) -> set[str]:
    ids = list(dict.fromkeys(str(tid) for tid in trace_ids if tid))
    if not ids:
        return set()
    with _client(project_id) as client:

        def probe(tid: str) -> str | None:
            data = _rpc(
                client,
                _RPC_GET_TRACE,
                {"traceId": tid},
                project_id=project_id,
                allow_not_found=True,
            )
            return tid if data and data.get("spans") else None

        if len(ids) == 1:
            hit = probe(ids[0])
            return {hit} if hit else set()
        with ThreadPoolExecutor(max_workers=min(_FETCH_WORKERS, len(ids))) as pool:
            return {hit for hit in pool.map(probe, ids) if hit}


def fetch_traces(project_id: Any, trace_ids: Iterable[str]) -> dict[str, list[Span]]:
    ids = list(dict.fromkeys(str(tid) for tid in trace_ids if tid))
    if not ids:
        return {}
    capabilities = {
        str(cap.id): cap for cap in Capability.objects.filter(project_id=project_id).current()
    }
    with _client(project_id) as client:

        def load(tid: str) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
            data = _rpc(
                client,
                _RPC_GET_TRACE,
                {"traceId": tid},
                project_id=project_id,
                allow_not_found=True,
            )
            raw_spans = list((data or {}).get("spans") or [])
            scores = (
                _rpc(client, _RPC_LIST_SCORES, {"traceId": tid}, project_id=project_id)
                if raw_spans
                else {}
            ) or {}
            return tid, raw_spans, list(scores.get("scores") or [])

        if len(ids) == 1:
            raw_by_trace = [load(ids[0])]
        else:
            with ThreadPoolExecutor(max_workers=min(_FETCH_WORKERS, len(ids))) as pool:
                raw_by_trace = list(pool.map(load, ids))

    by_trace: dict[str, list[Span]] = {}
    for tid, raw_spans, scores in raw_by_trace:
        if not raw_spans:
            continue
        spans = [_span_from_collector(project_id, item, capabilities) for item in raw_spans]
        by_id = {span.span_id: span for span in spans}
        for score in scores:
            span = by_id.get(score.get("sourceId"))
            if (
                span is None
                and score.get("sourceType") == "trajectory"
                and score.get("sourceId") == tid
            ):
                span = next((item for item in spans if item.parent_span_id is None), None)
            if span is None:
                continue
            evaluation = {"metrics": json.loads(score.get("metricsJson") or "{}")}
            if score.get("score") is not None:
                evaluation["score"] = score["score"]
            attrs = span.eval_attributes or {}
            if score.get("sourceType") == "trajectory":
                if score.get("spanCount") is not None:
                    evaluation["span_count"] = score["spanCount"]
                attrs["trajectory"] = evaluation
            elif score.get("sourceType") == "span":
                attrs.update(evaluation)
            span.eval_attributes = attrs
        spans.sort(key=lambda s: s.start_time_ns or 0)
        by_trace[tid] = spans
    return by_trace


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


@dataclass(frozen=True)
class _TranslatedQuery:
    request: dict[str, Any]
    empty: bool = False
    capability_id: str | None = None
    unbound: bool | None = None
    signal_trace_ids: tuple[str, ...] | None = None
    kind: int | None = None

    @property
    def needs_row_filter(self) -> bool:
        return any(
            v is not None
            for v in (
                self.capability_id,
                self.unbound,
                self.kind,
            )
        )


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
) -> _TranslatedQuery:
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
            return _TranslatedQuery(request=req, empty=True)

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

    capability_id = (
        _parse_uuid(clean["capability"], "capability") if "capability" in clean else None
    )
    if capability_id:
        req["capabilityId"] = capability_id
        req["allSpans"] = True
    unbound = _parse_bool(clean["unbound"], "unbound") if "unbound" in clean else None
    if unbound:
        req["unboundOnly"] = True
    kind = _parse_int(clean["kind"], "kind") if "kind" in clean else None
    if kind is not None:
        req["spanKind"] = kind
    if "signal_type" in clean:
        req["signalType"] = str(clean["signal_type"])
    if "has_failure" in clean:
        req["hasFailure"] = _parse_bool(clean["has_failure"], "has_failure")

    if session := clean.get("session") or clean.get("conversation"):
        req["conversationId"] = str(session)

    signal_trace_ids: tuple[str, ...] | None = None
    if "signal_event" in clean:
        event_id = str(clean["signal_event"]).strip()
        if not event_id or len(event_id) > 128:
            raise ValueError("Invalid signal_event ID.")
        events = list_signal_events(project_id, eventId=event_id, pageSize=1).get("events") or []
        if not events:
            return _TranslatedQuery(request=req, empty=True)
        event = events[0]
        raw_ids = (event.get("details") or {}).get("traceIds") or (
            [event["traceId"]] if event.get("traceId") else []
        )
        signal_trace_ids = tuple(str(tid) for tid in raw_ids if tid)
        if not signal_trace_ids:
            return _TranslatedQuery(request=req, empty=True)
        req["traceIds"] = list(signal_trace_ids)

    return _TranslatedQuery(
        request=req,
        capability_id=capability_id,
        unbound=unbound,
        signal_trace_ids=signal_trace_ids,
        kind=kind,
    )


def _row_matches(row: Mapping[str, Any], query: _TranslatedQuery) -> bool:
    span = row.get("span") or {}
    attrs = span.get("attributes") or {}
    res_attrs = span.get("resourceAttributes") or {}
    cap = attrs.get(oc_attrs.CAPABILITY_ID) or res_attrs.get(oc_attrs.CAPABILITY_ID)
    if query.capability_id is not None and str(cap or "") != query.capability_id:
        return False
    if query.unbound is not None and bool(cap) == query.unbound:
        return False
    return query.kind is None or int(span.get("kind") or 0) == query.kind


def count_selection(
    project_id: Any,
    *,
    filters: Mapping[str, Any],
    search: str = "",
    ordering: str = "",
    exclude_trace_ids: Iterable[str] = (),
    limit: int | None = None,
) -> int:
    query = _translate_selection(project_id, filters, search, ordering)
    if query.empty:
        return 0
    excluded = {str(t) for t in exclude_trace_ids if t}

    if query.signal_trace_ids is not None:
        candidates = [tid for tid in query.signal_trace_ids if tid not in excluded]
        matched = len(existing_trace_ids(project_id, candidates))
        return min(matched, limit) if limit else matched

    if not query.needs_row_filter and len(excluded) <= _EXACT_EXCLUDE_CAP:
        with _client(project_id) as client:
            data = (
                _rpc(
                    client,
                    _RPC_LIST_TRACES,
                    {**query.request, "pageSize": 1},
                    project_id=project_id,
                )
                or {}
            )
            total = int(data.get("totalCount") or 0)
            if total == 0:
                return 0
            if excluded:
                excluded_hits = 0
                for tid in excluded:
                    probe = (
                        _rpc(
                            client,
                            _RPC_LIST_TRACES,
                            {**query.request, "traceId": tid, "pageSize": 1},
                            project_id=project_id,
                        )
                        or {}
                    )
                    if int(probe.get("totalCount") or 0) > 0:
                        excluded_hits += 1
                total = max(0, total - excluded_hits)
            return min(total, limit) if limit else total

    count = 0
    for _ in iter_selection_trace_ids(
        project_id,
        filters=filters,
        search=search,
        ordering=ordering,
        exclude_trace_ids=excluded,
        limit=limit,
    ):
        count += 1
    return count


def iter_selection_trace_ids(
    project_id: Any,
    *,
    filters: Mapping[str, Any],
    search: str = "",
    ordering: str = "",
    exclude_trace_ids: Iterable[str] = (),
    limit: int | None = None,
) -> Iterator[str]:
    query = _translate_selection(project_id, filters, search, ordering)
    if query.empty:
        return
    seen: set[str] = {str(t) for t in exclude_trace_ids if t}
    yielded = 0

    if query.signal_trace_ids is not None:
        found = existing_trace_ids(project_id, query.signal_trace_ids)
        for tid in query.signal_trace_ids:
            if tid in seen or tid not in found:
                continue
            seen.add(tid)
            yield tid
            yielded += 1
            if limit and yielded >= limit:
                return
        return

    with _client(project_id) as client:
        page_token = ""
        while True:
            body: dict[str, Any] = {
                **query.request,
                "pageSize": _LIST_PAGE_SIZE,
            }
            if page_token:
                body["pageToken"] = page_token
            data = _rpc(client, _RPC_LIST_TRACES, body, project_id=project_id) or {}
            rows = data.get("rows") or []
            for row in rows:
                if query.needs_row_filter and not _row_matches(row, query):
                    continue
                tid = str((row.get("span") or {}).get("traceId") or "")
                if not tid or tid in seen:
                    continue
                seen.add(tid)
                yield tid
                yielded += 1
                if limit and yielded >= limit:
                    return
            next_token = str(data.get("nextPageToken") or "")
            if not next_token or not rows:
                return
            page_token = next_token


_RPC_LIST_SCORES = "/api.v1.TraceService/ListTraceScores"
_RPC_HEALTH = "/api.v1.TraceService/GetCapabilityHealth"
_RPC_FAILURES = "/api.v1.TraceService/ListFailures"
_RPC_SESSIONS = "/api.v1.TraceService/ListSessions"
_RPC_CAPABILITY_ACTIVITY = "/api.v1.TraceService/ListCapabilityActivity"
_RPC_CAPABILITY_USAGE = "/api.v1.TraceService/GetCapabilityUsage"
_RPC_ROOT_OUTCOMES = "/api.v1.TraceService/ListRootOutcomes"
_RPC_CONNECTOR_GROUPS = "/api.v1.TraceService/ListConnectorSpanGroups"
_RPC_RELABEL_CONNECTOR = "/api.v1.TraceService/RelabelConnectorSpans"
_RPC_SCORE_OUTPUT = "/api.v1.EvalService/ScoreOutput"
_RPC_DELETE_CONNECTOR = "/api.v1.TraceService/DeleteConnectorSpans"
_RPC_IMPORT_HISTORY = "/api.v1.EvalService/ImportHistory"
_RPC_SIGNALS_CATALOG = "/api.v1.SignalService/ListSignalCatalog"
_RPC_SIGNALS_SET = "/api.v1.SignalService/SetSignalSubscription"
_RPC_SIGNALS_EVENTS = "/api.v1.SignalService/ListSignalEvents"
_RPC_SIGNALS_INSIGHTS = "/api.v1.SignalService/GetSignalInsights"
_RPC_SIGNALS_RUN = "/api.v1.SignalService/RunSignals"
_RPC_LIST_MODELS = "/api.v1.TraceService/ListModels"
_RPC_LIST_SERVICES = "/api.v1.TraceService/ListServices"
_RPC_REBUILD_GRAPH = "/api.v1.GraphService/RebuildGraph"


def _call(
    project_id: Any,
    path: str,
    body: dict[str, Any] | None = None,
    token_type: str = "access",
    timeout: float = _TIMEOUT_SECONDS,
) -> dict[str, Any]:
    if not enabled():
        raise CollectorError("Trace collector is not configured.")
    with _client(project_id, token_type, timeout) as client:
        return _rpc(client, path, body or {}, project_id=project_id) or {}


def list_trace_page(
    project_id: Any,
    *,
    filters: Mapping[str, Any],
    ordering: str = "",
    page_size: int = 50,
    page_token: str = "",
    all_spans: bool = False,
) -> dict[str, Any]:
    query = _translate_selection(project_id, filters, ordering=ordering)
    if query.empty:
        return {"rows": [], "totalCount": 0, "nextPageToken": ""}
    body = {**query.request, "pageSize": page_size, "allSpans": all_spans}
    if page_token:
        body["pageToken"] = page_token
    return _call(project_id, _RPC_LIST_TRACES, body)


def iter_spans(project_id: Any) -> Iterator[Span]:
    token = ""
    with _client(project_id) as client:
        while True:
            data = (
                _rpc(
                    client,
                    _RPC_LIST_TRACES,
                    {"allSpans": True, "pageSize": _LIST_PAGE_SIZE, "pageToken": token},
                    project_id=project_id,
                )
                or {}
            )
            for row in data.get("rows", []):
                yield _span_from_collector(project_id, row["span"], {})
            token = data.get("nextPageToken") or ""
            if not token:
                return


def list_models(project_id: Any) -> list[str]:
    data = _call(project_id, _RPC_LIST_MODELS)
    return [str(model) for model in data.get("models") or []]


def list_services(project_id: Any) -> list[str]:
    data = _call(project_id, _RPC_LIST_SERVICES)
    return [str(name) for name in data.get("serviceNames") or []]


def list_trace_scores(project_id: Any, trace_id: str, span_id: str = "") -> list[dict[str, Any]]:
    data = _call(
        project_id,
        _RPC_LIST_SCORES,
        {"traceId": trace_id, "spanId": span_id},
    )
    return list(data.get("scores") or [])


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


def relabel_connector_spans(
    project_id: Any, credential_id: str, groups: list[dict[str, Any]]
) -> int:
    # One update over every span of the project. The load balancer waits 60 seconds.
    data = _call(
        project_id,
        _RPC_RELABEL_CONNECTOR,
        {"credentialId": credential_id, "groups": groups},
        timeout=55,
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
            response = httpx.post(
                _base_url() + _RPC_SCORE_OUTPUT, headers=headers, json=request, timeout=60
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
    data = _call(project_id, _RPC_DELETE_CONNECTOR, {"credentialId": credential_id})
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


def signal_insights(project_id: Any, days: int = 7, service_name: str = "") -> dict[str, Any]:
    return _call(
        project_id,
        _RPC_SIGNALS_INSIGHTS,
        {"days": days, "serviceName": service_name},
    )


def run_signals(project_id: Any) -> dict[str, Any]:
    return _call(project_id, _RPC_SIGNALS_RUN, {})


def rebuild_graph(project_id: Any) -> dict[str, Any]:
    return _call(project_id, _RPC_REBUILD_GRAPH, {})


def import_history(
    project_id: Any,
    *,
    evaluations: list[dict[str, Any]] | None = None,
    signal_events: list[dict[str, Any]] | None = None,
) -> None:
    """Keep scores and signal events made elsewhere. A span scored before it arrives is final."""
    _call(
        project_id,
        _RPC_IMPORT_HISTORY,
        {"evaluations": evaluations or [], "signalEvents": signal_events or []},
        token_type="service",
    )


def ingest_otlp_json(project_id: Any, body: dict[str, Any]) -> None:
    """Push an OTLP/JSON export to the collector. The collector is the trace store."""
    if not enabled():
        raise CollectorError("Trace collector is not configured.")
    token = _token_for_project(project_id)
    headers = _headers(project_id, token)
    headers["Content-Type"] = "application/json"
    headers["X-Overmind-Ingest-Sync"] = "true"
    try:
        response = httpx.post(
            f"{_base_url()}/v1/traces",
            headers=headers,
            content=json.dumps(body),
            timeout=_TIMEOUT_SECONDS,
        )
    except httpx.HTTPError as exc:
        raise CollectorError("Trace collector is unreachable.") from exc
    if response.status_code >= 400:
        raise CollectorError(f"Trace collector returned HTTP {response.status_code}.")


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


def ingest_spans(project_id: Any, spans: Iterable[Mapping[str, Any]]) -> None:
    payload = list(spans)
    if payload:
        ingest_otlp_json(project_id, spans_to_otlp(payload))
