"""ConnectRPC client for reading project traces from the OTel collector."""

from __future__ import annotations

import base64
import json
import logging
import time
import warnings
from collections.abc import Iterable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC
from typing import Any
from uuid import UUID

import httpx
import jwt
from django.conf import settings
from django.utils.dateparse import parse_datetime

from overbae.api import overmind_attrs as oc_attrs
from overbae.api.otlp import span_from_record
from overbae.models import Capability, Conversation, Project, ProjectMembership, Span
from overbae.services.span_pricing import stamp_span_cost

logger = logging.getLogger(__name__)

_RPC_LIST_TRACES = "/api.v1.TraceService/ListTraces"
_RPC_GET_TRACE = "/api.v1.TraceService/GetTrace"
_RPC_PUBLISH_IMPORT = "/api.v1.TraceService/PublishTraceImport"
_TIMEOUT_SECONDS = 15.0
_LIST_PAGE_SIZE = 500
_FETCH_WORKERS = 8
_EXACT_EXCLUDE_CAP = 50
_CONVERSATION_KEYS = (
    oc_attrs.CONVERSATION_ID,
    oc_attrs.CONVERSATION_ID_LEGACY,
    "gen_ai.conversation.id",
)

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
    """The collector could not be reached or rejected the request."""

    def __init__(self, message, *, retryable=False):
        super().__init__(message)
        self.retryable = retryable


def enabled() -> bool:
    return bool(getattr(settings, "OTEL_URL", ""))


def _base_url() -> str:
    return str(getattr(settings, "OTEL_URL", "")).strip().rstrip("/")


def _token_for_project(project_id: Any) -> str | None:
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
        "token_type": "access",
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


def _client(project_id: Any) -> httpx.Client:
    token = _token_for_project(project_id)
    return httpx.Client(
        base_url=_base_url(),
        headers=_headers(project_id, token),
        timeout=_TIMEOUT_SECONDS,
        limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
    )


def _rpc(
    client: httpx.Client,
    path: str,
    body: dict[str, Any],
    *,
    project_id: Any,
    allow_not_found: bool = False,
) -> dict[str, Any] | None:
    recoverable = path in _RETRYABLE_READS or (
        path == _RPC_PUBLISH_IMPORT and bool(body.get("requestKey"))
    )
    attempts = 2 if recoverable else 1
    for attempt in range(attempts):
        try:
            response = client.post(path, json=body)
        except httpx.HTTPError as exc:
            if isinstance(exc, httpx.TransportError) and attempt + 1 < attempts:
                continue
            logger.error(
                "Collector transport failure %s for %s in project %s",
                type(exc).__name__,
                path,
                project_id,
            )
            raise CollectorError(
                "Trace collector is unreachable.",
                retryable=isinstance(exc, httpx.TransportError) and recoverable,
            ) from exc
        transient = response.status_code in {408, 429, 500, 502, 503, 504}
        if not transient or attempt + 1 == attempts or response.status_code == 429:
            break
    if allow_not_found and response.status_code == 404:
        return None
    if response.status_code >= 400:
        logger.error(
            "Collector request %s returned %s for project %s",
            path,
            response.status_code,
            project_id,
        )
        raise CollectorError(
            f"Trace collector returned HTTP {response.status_code}.",
            retryable=transient and recoverable,
        )
    try:
        data = response.json()
    except ValueError as exc:
        logger.error("Collector request %s returned non-JSON for project %s", path, project_id)
        raise CollectorError(
            "Trace collector returned an invalid response.", retryable=recoverable
        ) from exc
    return data if isinstance(data, dict) else {}


def publish_trace_import(project_id, *, request_key, fingerprint, otlp_json=None, cancel=False):
    body = {"requestKey": request_key, "fingerprint": fingerprint, "cancel": cancel}
    if otlp_json is not None:
        body["otlpJson"] = base64.b64encode(otlp_json).decode()
    with _client(project_id) as client:
        result = _rpc(client, _RPC_PUBLISH_IMPORT, body, project_id=project_id) or {}
    try:
        counts = [result.get(key, "0") for key in ("createdSpans", "observedSpans")]
        if any(type(value) not in {str, int} or not str(value).isdigit() for value in counts):
            raise ValueError("Invalid receipt counts")
        created, observed = map(int, counts)
        traces = result.get("traceIds", [])
        if (
            result.get("requestKey", "") != request_key
            or result.get("fingerprint") != fingerprint
            or result.get("state") not in {"published", "cancelled"}
            or not isinstance(traces, list)
            or bool(traces) != bool(observed)
            or len(traces) > observed
            or created > observed
            or observed > 2**63 - 1
            or len(set(traces)) != len(traces)
            or any(
                not isinstance(tid, str)
                or len(tid) != 32
                or any(char not in "0123456789abcdef" for char in tid)
                or int(tid, 16) == 0
                for tid in traces
            )
            or (result["state"] == "cancelled" and (created or observed or traces))
        ):
            raise ValueError("Invalid publication receipt")
    except (ValueError, TypeError) as error:
        raise CollectorError(
            "Trace collector returned an invalid publication receipt.", retryable=bool(request_key)
        ) from error
    return {
        "state": result["state"],
        "created_spans": created,
        "observed_spans": observed,
        "trace_ids": traces,
    }


def _span_from_collector(
    project: Project,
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
    span = span_from_record(project, record)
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
    project = Project(id=project_id)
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
        spans = [_span_from_collector(project, item, capabilities) for item in raw_spans]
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
    conversation_external_id: str | None = None
    signal_trace_ids: tuple[str, ...] | None = None
    kind: int | None = None

    @property
    def needs_row_filter(self) -> bool:
        return any(
            v is not None
            for v in (
                self.capability_id,
                self.unbound,
                self.conversation_external_id,
                self.kind,
            )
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

    if "span_id" in clean:
        req["spanId"] = str(clean["span_id"]).strip()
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

    conversation_external_id = None
    session_key = clean.get("session") or clean.get("conversation")
    if session_key:
        session_uuid = _parse_uuid(session_key, "session")
        ext = (
            Conversation.objects.filter(pk=session_uuid, project_id=project_id)
            .values_list("external_id", flat=True)
            .first()
        )
        if not ext:
            return _TranslatedQuery(request=req, empty=True)
        conversation_external_id = ext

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
        conversation_external_id=conversation_external_id,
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
    if query.kind is not None and int(span.get("kind") or 0) != query.kind:
        return False
    if query.conversation_external_id is not None:
        conv = next(
            (
                attrs.get(k) or res_attrs.get(k)
                for k in _CONVERSATION_KEYS
                if attrs.get(k) or res_attrs.get(k)
            ),
            None,
        )
        if str(conv or "") != query.conversation_external_id:
            return False
    return True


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
_RPC_STATS = "/api.v1.TraceService/GetProjectTraceStats"
_RPC_SESSION = "/api.v1.TraceService/GetSession"
_RPC_DELETE_CONNECTOR = "/api.v1.TraceService/DeleteConnectorSpans"
_RPC_RELABEL = "/api.v1.TraceService/RelabelCapabilitySpans"
_RPC_IMPORT_DEMO = "/api.v1.TraceService/ImportDemoState"
_RPC_SIGNALS_CATALOG = "/api.v1.SignalService/ListSignalCatalog"
_RPC_SIGNALS_SET = "/api.v1.SignalService/SetSignalSubscription"
_RPC_SIGNALS_EVENTS = "/api.v1.SignalService/ListSignalEvents"
_RPC_SIGNALS_INSIGHTS = "/api.v1.SignalService/GetSignalInsights"
_RPC_SIGNALS_RUN = "/api.v1.SignalService/RunSignals"
_RPC_LIST_MODELS = "/api.v1.TraceService/ListModels"
_RPC_LIST_SERVICES = "/api.v1.TraceService/ListServices"
_RPC_REBUILD_GRAPH = "/api.v1.GraphService/RebuildGraph"


_RETRYABLE_READS = frozenset(
    {
        _RPC_LIST_TRACES,
        _RPC_GET_TRACE,
        _RPC_LIST_SCORES,
        _RPC_HEALTH,
        _RPC_FAILURES,
        _RPC_STATS,
        _RPC_SESSION,
        _RPC_SIGNALS_CATALOG,
        _RPC_SIGNALS_EVENTS,
        _RPC_SIGNALS_INSIGHTS,
        _RPC_LIST_MODELS,
        _RPC_LIST_SERVICES,
    }
)


def _call(project_id: Any, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    if not enabled():
        raise CollectorError("Trace collector is not configured.")
    with _client(project_id) as client:
        return _rpc(client, path, body or {}, project_id=project_id) or {}


def list_trace_page(
    project_id: Any,
    *,
    filters: Mapping[str, Any],
    ordering: str = "",
    page_size: int = 50,
    page_token: str = "",
    all_spans: bool = False,
    workload_identity_only: bool = False,
) -> dict[str, Any]:
    query = _translate_selection(project_id, filters, ordering=ordering)
    if query.empty:
        return {"rows": [], "totalCount": 0, "nextPageToken": ""}
    body = {**query.request, "pageSize": page_size, "allSpans": all_spans}
    if workload_identity_only:
        body["workloadIdentityOnly"] = True
    if page_token:
        body["pageToken"] = page_token
    return _call(project_id, _RPC_LIST_TRACES, body)


def trace_evidence_spans(project, trace_id, *, span_id="", workload_identity_only=False):
    cursor = ""
    while True:
        page = list_trace_page(
            project.pk,
            filters={"trace_id": trace_id, "span_id": span_id},
            all_spans=True,
            ordering="start_time_ns",
            page_token=cursor,
            page_size=32,
            workload_identity_only=workload_identity_only,
        )
        for row in page.get("rows", []):
            yield _span_from_collector(project, row["span"], {})
        cursor = page.get("nextPageToken")
        if not cursor:
            return


def iter_spans(project_id: Any) -> Iterator[Span]:
    project = Project(id=project_id)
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
                yield _span_from_collector(project, row["span"], {})
            token = data.get("nextPageToken") or ""
            if not token:
                return


def list_models(project_id: Any) -> list[str]:
    data = _call(project_id, _RPC_LIST_MODELS)
    return [str(model) for model in data.get("models") or []]


def list_services(project_id: Any) -> list[str]:
    data = _call(project_id, _RPC_LIST_SERVICES)
    return [str(name) for name in data.get("serviceNames") or []]


def service_scope(project_id, requested):
    services = list_services(project_id)
    if requested in services:
        return {"scope_match": "recorded"}
    return {
        "scope_match": "unrecognized",
        "requested_service": requested,
        "recorded_services": services,
        "next_action": "Resolve the requested workload against recorded service names before concluding absence.",
    }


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


def project_trace_stats(project_id: Any) -> dict[str, Any]:
    return _call(project_id, _RPC_STATS)


def get_session(project_id: Any, conversation_id: str) -> dict[str, Any] | None:
    if not enabled():
        return None
    with _client(project_id) as client:
        return _rpc(
            client,
            _RPC_SESSION,
            {"conversationId": conversation_id},
            project_id=project_id,
            allow_not_found=True,
        )


def delete_connector_spans(project_id: Any, credential_id: str) -> int:
    data = _call(project_id, _RPC_DELETE_CONNECTOR, {"credentialId": credential_id})
    return int(data.get("deleted") or 0)


def relabel_capability_spans(project_id: Any, credential_id: str, capability_id: str) -> int:
    data = _call(
        project_id,
        _RPC_RELABEL,
        {"credentialId": credential_id, "capabilityId": capability_id},
    )
    return int(data.get("updated") or 0)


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


def import_demo_state(
    project_id: Any,
    scores: list[dict[str, Any]],
    signal_events: list[dict[str, Any]],
) -> dict[str, Any]:
    return _call(
        project_id,
        _RPC_IMPORT_DEMO,
        {"scores": scores, "signalEvents": signal_events},
    )


def json_config(config: dict[str, Any]) -> str:
    import json

    return json.dumps(config)


def ingest_otlp_json(project_id: Any, body: dict[str, Any]) -> None:
    """Push an OTLP/JSON export to the collector. The collector is the trace store."""
    import json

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
