import json
from collections import Counter
from datetime import timedelta
from typing import Literal
from uuid import UUID

from pydantic import Field

from overbae.core.errors import InputValidationError
from overbae.services import context_graph, otel_collector, trace_models
from overbae.services.agents import receipts, trace_payloads
from overbae.services.datasets.selection import MAX_TRACE_IDS
from overbae.services.platform_operations.contracts import (
    ActionID,
    Arguments,
    Caller,
    Operation,
    Result,
)
from overbae.services.transcripts import chatml


class Signals(Arguments):
    days: int = Field(default=7, ge=1, le=365)
    signal_type: str = Field(alias="signalType", default="", max_length=128)
    service_name: str = Field(alias="serviceName", default="", max_length=255)
    severity: str = Field(default="", max_length=40)
    event_id: str = Field(alias="eventId", default="", max_length=128)
    since_ms: int | None = Field(alias="sinceMs", default=None, ge=0)


class Trace(Arguments):
    trace_id: str = Field(min_length=1, max_length=128)
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=12, ge=1, le=40)


TOOL_FIELDS = {
    "tool_result": "gen_ai.tool.call.result",
    "tool_arguments": "gen_ai.tool.call.arguments",
}


class TraceDetails(Arguments):
    trace_id: str = Field(min_length=1, max_length=128)
    span_id: str = Field(default="", max_length=128)
    completion: UUID | None = Field(
        default=None, description="Exact native finish action for a request_outcomes read."
    )
    field: Literal[
        "summary",
        "request_outcomes",
        "tool_result",
        "tool_arguments",
        "model_input",
        "model_output",
    ] = "summary"
    offset: int = Field(default=0, ge=0)


def bind_source(caller, reference):
    kind, _, identifier = reference.partition(":")
    trace_id, separator, span_id = identifier.partition("/")
    if not trace_id or (kind == "observed_span") != bool(separator and span_id):
        raise InputValidationError("Use trace:<trace_id> or observed_span:<trace_id>/<span_id>")
    page = otel_collector.list_trace_page(
        caller.project.pk,
        filters={"trace_id": trace_id, "span_id": span_id},
        page_size=1,
        all_spans=True,
        workload_identity_only=True,
    )
    spans = [item.get("span", {}) for item in page.get("rows", [])]
    if not spans or any(
        span.get("traceId") != trace_id or span_id and span.get("spanId") != span_id
        for span in spans
    ):
        raise InputValidationError("Source binding is unavailable to this task")
    return {
        "reference": reference,
        "readback": {
            "operation": "inspect_trace_evidence",
            "parameters": {"trace_id": trace_id, **({"span_id": span_id} if span_id else {})},
        },
        "related": [f"trace:{trace_id}"] if span_id else [],
    }


def trace_details(caller, args):
    if args.completion and (args.field != "request_outcomes" or args.offset):
        raise InputValidationError(
            "Read an exact completion using field=request_outcomes and offset zero"
        )
    single_span = args.field not in {"summary", "request_outcomes"}
    if single_span and not args.span_id:
        raise InputValidationError("Select a span in this trace")
    spans = list(
        otel_collector.trace_evidence_spans(
            caller.project,
            args.trace_id,
            span_id=args.span_id if args.field != "request_outcomes" else "",
            workload_identity_only=args.field == "request_outcomes",
        )
    )
    if not spans:
        raise InputValidationError("Trace or span unavailable in this project")
    if single_span:
        span = next((s for s in spans if s.span_id == args.span_id), None)
        if span is None:
            raise InputValidationError("Select a span in this trace")
        attr = {
            **TOOL_FIELDS,
            "model_input": "gen_ai.input.messages",
            "model_output": "gen_ai.output.messages",
        }[args.field]
        value = span.attributes.get(attr)
        source = attr if value is not None else None
        if value is None and args.field in {"model_input", "model_output"}:
            pair = recorded_io(span.attributes)
            value = pair[0 if args.field == "model_input" else 1]
            source = "recorded_span_io" if value is not None else None
        if value is None and args.field in {"model_input", "model_output"}:
            direction = "input" if args.field == "model_input" else "output"
            for key in (f"overmind.{direction}", f"overmind.{direction}.data", f"{direction}s"):
                if key in span.attributes:
                    value = span.attributes[key]
                    source = key
                    break
        if value is None:
            return {
                "trace_id": args.trace_id,
                "span_id": span.span_id,
                "field": args.field,
                "available": False,
            }
        value = trace_payloads.scrub(value, preserve_json_text=True)
        if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
            value = json.loads(value)
        value = (
            value
            if isinstance(value, str)
            else json.dumps(value, ensure_ascii=False, sort_keys=True)
        )
        end = args.offset + 1600
        return {
            "trace_id": args.trace_id,
            "span_id": span.span_id,
            "field": args.field,
            "available": True,
            "source": source,
            "digest": context_graph.fingerprint(value),
            "excerpt": value[args.offset : end],
            "next_offset": end if end < len(value) else None,
        }
    boundaries = trace_models.assignment_boundaries(
        caller.project,
        ((args.trace_id, s.span_id, s.parent_span_id, s.attributes or {}) for s in spans),
    )
    outcomes = trace_models.request_outcomes(
        caller.project,
        boundaries,
        args.offset,
        contents=args.field == "request_outcomes",
        completion=args.completion,
    )
    if args.field == "request_outcomes":
        return {
            "trace_id": args.trace_id,
            **outcomes,
            **(
                {"selection": str(caller.action.pk)}
                if caller.action and outcomes["request_outcomes"]
                else {}
            ),
        }
    return {
        **trace_summary(args.trace_id, spans),
        **({"span_id": args.span_id} if args.span_id else {}),
        "assignment_boundaries": boundaries,
        **outcomes,
    }


def recorded_io(attrs):
    indexed_input, indexed_output = chatml.parse_indexed_genai_messages(attrs)
    input_value = chatml.pick(attrs, (*chatml.INPUT_KEYS, "gen_ai.input.messages"))
    output_value = chatml.pick(attrs, (*chatml.OUTPUT_KEYS, "gen_ai.output.messages"))
    return (
        input_value if input_value is not None else indexed_input,
        output_value if output_value is not None else indexed_output,
    )


def span_identity(span):
    attrs = span.attributes or {}
    return {
        "span_id": span.span_id,
        "name": span.name,
        "tool": attrs.get("gen_ai.tool.name")
        or attrs.get("tool.name")
        or attrs.get("research.action.tool"),
        "state": attrs.get("research.action.state"),
    }


def recorded_error(span):
    attrs = span.attributes or {}
    for key in ("gen_ai.tool.call.result", "outputs", "overmind.output", "overmind.output.data"):
        value = attrs.get(key)
        if isinstance(value, str) and len(value) <= 16_384:
            try:
                value = json.loads(value)
            except ValueError:
                continue
        if isinstance(value, dict) and isinstance(value.get("error"), str):
            return trace_payloads.scrub(value["error"])[:360]
    return (span.status_message or "")[:300]


def trace_summary(trace_id, spans):
    spans = sorted(spans, key=lambda s: (s.start_time_ns, s.span_id))
    ids = {s.span_id for s in spans}
    missing = Counter(
        s.parent_span_id for s in spans if s.parent_span_id and s.parent_span_id not in ids
    )
    roots = [s for s in spans if not s.parent_span_id]
    boundary = None
    if len(roots) == 1:
        root = roots[0]
        attrs = root.attributes or {}
        recorded_input, recorded_output = recorded_io(attrs)
        boundary = {
            "span_id": root.span_id,
            "name": root.name,
            "has_recorded_input": recorded_input is not None,
            "has_recorded_output": recorded_output is not None,
        }
    errors = [s for s in spans if s.status_code == 2]
    ordered_tools = [s for s in spans if s.span_type == "tool_call" or span_identity(s)["tool"]]
    following = {a.span_id: b for a, b in zip(ordered_tools, ordered_tools[1:], strict=False)}

    return {
        "trace_id": trace_id,
        "spans": len(spans),
        "error_spans": len(errors),
        "roots": [s.span_id for s in roots],
        "root_io": boundary,
        "missing_parent_count": len(missing),
        "missing_parents": dict(missing.most_common(20)),
        "models": dict(
            Counter(
                model
                for s in spans
                if (
                    model := next(
                        (v for v in reversed(trace_models.identities(s.attributes or {})) if v),
                        None,
                    )
                )
            )
        ),
        "operations": dict(Counter(s.name for s in spans).most_common(16)),
        "errors": [
            {
                **span_identity(s),
                "message": recorded_error(s),
                "available_fields": [
                    field for field, key in TOOL_FIELDS.items() if s.attributes.get(key) is not None
                ],
                "next_tool_started": (
                    {
                        **span_identity(following[s.span_id]),
                        "after_start_ms": (following[s.span_id].start_time_ns - s.start_time_ns)
                        / 1_000_000,
                    }
                    if s.span_id in following
                    else None
                ),
            }
            for s in errors
        ],
        "trajectory": next(
            (
                s.eval_attributes["trajectory"]
                for s in spans
                if (s.eval_attributes or {}).get("trajectory")
            ),
            None,
        ),
    }


def signals(caller, args):
    end = int(caller.as_of.timestamp() * 1000)
    since = (
        args.since_ms
        if args.since_ms is not None
        else int((caller.as_of - timedelta(days=args.days)).timestamp() * 1000)
    )
    filters = {
        k: v for k, v in args.model_dump(by_alias=True, exclude={"days", "since_ms"}).items() if v
    }
    counts, traces, seen, examples = Counter(), set(), set(), {}
    memberships = {}
    services = Counter()
    cursor = ""
    # Bound the scan independently of model calls and expose partial coverage explicitly.
    pages_scanned = 0
    for _ in range(100):
        pages_scanned += 1
        page = otel_collector.list_signal_events(
            caller.project.pk, sinceMs=since, pageToken=cursor, pageSize=100, **filters
        )
        for event in page.get("events", []):
            if int(event["occurredAtMs"]) > end or event["id"] in seen:
                continue
            seen.add(event["id"])
            kind = event["signalType"]
            counts[kind] += 1
            details = event.get("details") or {}
            members = details.get("traceIds") or [event.get("traceId")]
            traces.update(t for t in members if t)
            service = event.get("serviceName") or ""
            services[service] += 1
            if memberships is not None:
                for tid in members:
                    if tid:
                        memberships.setdefault(
                            (tid, service, kind), (event["id"], int(event["occurredAtMs"]))
                        )
                    if len(memberships) > MAX_TRACE_IDS:
                        memberships = None
                        break
            group = examples.setdefault(kind, [])
            if len(group) < 2:
                group.append(
                    {
                        k: event.get(k)
                        for k in ("id", "traceId", "signalType", "serviceName", "occurredAtMs")
                    }
                    | {"measurements": details.get("measurements", {})}
                )
        cursor = page.get("nextPageToken")
        if not cursor:
            break
    selection = {}
    if caller.action and traces and not cursor and len(traces) <= MAX_TRACE_IDS:
        manifest = {
            "trace_ids": sorted(traces),
            "since_ms": since,
            "until_ms": end,
            "filters": filters,
        }
        fingerprint = context_graph.fingerprint(manifest)
        caller.action.retained = {**manifest, "fingerprint": fingerprint}
        if memberships is not None:
            caller.action.retained["memberships"] = [
                [tid, service, kind, event_id, timestamp]
                for (tid, service, kind), (event_id, timestamp) in sorted(memberships.items())
            ]
        selection = {"selection": str(caller.action.pk), "fingerprint": fingerprint}
    return {
        **selection,
        "filters": filters,
        "by_service": dict(services),
        **(
            otel_collector.service_scope(caller.project.pk, args.service_name)
            if args.service_name and not seen
            else {}
        ),
        "since_ms": since,
        "until_ms": end,
        "events_seen": len(seen),
        "source_pages_scanned": pages_scanned,
        "distinct_traces": len(traces),
        "by_signal": dict(counts),
        "complete": not cursor,
        "events": [e for group in examples.values() for e in group],
    }


def trace(caller, args):
    page = otel_collector.list_trace_page(
        caller.project.pk,
        filters={"trace_id": args.trace_id},
        page_token=str(args.offset),
        page_size=args.limit,
        all_spans=True,
        ordering="start_time_ns",
    )
    spans = []
    for item in page.get("rows", []):
        s = item.get("span") or {}
        if s.get("traceId") != args.trace_id:
            raise InputValidationError("Collector returned a different trace")
        attrs = s.get("attributes") or {}
        requested, served = trace_models.identities(attrs)
        spans.append(
            {
                k: s.get(k)
                for k in (
                    "spanId",
                    "parentSpanId",
                    "name",
                    "startTimeNs",
                    "statusCode",
                    "statusMessage",
                )
            }
            | {
                "requested_model": requested,
                "served_model": served,
                "model": served or requested or (item.get("usage") or {}).get("model"),
                "tool": attrs.get("gen_ai.tool.name")
                or attrs.get("tool.name")
                or attrs.get("research.action.tool"),
                "capability": attrs.get("overmind.capability.id"),
            }
        )
    scores = otel_collector.list_trace_scores(caller.project.pk, args.trace_id)
    return {
        "trace_id": args.trace_id,
        "total": int(page.get("totalCount", 0)),
        "spans": spans,
        "next_offset": page.get("nextPageToken"),
        "score_count": len(scores),
        "scores": [{k: s.get(k) for k in ("sourceType", "sourceId", "score")} for s in scores[:10]],
    }


class TraceSearch(Arguments):
    service: str = Field(min_length=1, max_length=255)
    days: int = Field(default=7, ge=1, le=31)
    name: str = Field(default="", max_length=255, description="Span name contains this text")
    status_code: int | None = Field(
        default=None, ge=0, le=2, description="OTLP unset, OK, or error"
    )
    limit: int = Field(default=25, ge=1, le=100)
    page_token: str = Field(default="", max_length=2048)


class SelectedTraces(Result):
    spans: list[dict]
    selection: str | None
    next_page_token: str | None
    total_spans: int | None


def select_cases(caller, args):
    filters = {
        "service_name": args.service,
        "start_time_ns__gte": int(
            (caller.as_of - timedelta(days=args.days)).timestamp() * 1_000_000_000
        ),
        "start_time_ns__lte": int(caller.as_of.timestamp() * 1_000_000_000),
    }
    if args.name:
        filters["name"] = args.name
    if args.status_code is not None:
        filters["status_code"] = args.status_code
    page = otel_collector.list_trace_page(
        caller.project.pk,
        filters=filters,
        page_size=args.limit,
        page_token=args.page_token,
        all_spans=True,
        ordering="-start_time_ns",
    )
    spans = [
        {k: r["span"].get(k) for k in ("traceId", "spanId", "name", "statusCode")}
        for r in page.get("rows", [])
    ]
    ids = sorted({s["traceId"] for s in spans})
    if caller.action:
        caller.action.retained = {
            "trace_ids": ids,
            "filters": filters,
            "fingerprint": context_graph.fingerprint(ids),
        }
    return {
        "spans": spans,
        "total_spans": int(page["totalCount"]) if "totalCount" in page else None,
        "selection": str(caller.action.pk) if caller.action else None,
        "next_page_token": page.get("nextPageToken") or None,
    }


class CollectionPage(Arguments):
    selection: ActionID
    service_name: str = Field(
        alias="serviceName",
        default="",
        max_length=255,
        description="Optional service filter within the saved selection. Omit to keep its scope.",
    )
    signal_type: str = Field(
        alias="signalType",
        default="",
        max_length=128,
        description="Optional signal type within the saved selection. Omit to keep its scope.",
    )
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=10, ge=1, le=25)


def inspect_collection(caller, args):
    source = receipts.readable(caller, args.selection)
    allowed = caller.task.grant.get("operations") if caller.task else None
    if source.operation not in {"inspect_signals", "select_trace_cases"} or (
        allowed is not None and source.operation not in allowed
    ):
        raise InputValidationError("Select an authorized signal or source-span selection")

    ids = source.retained.get("trace_ids")
    if not ids:
        raise InputValidationError("Select a complete retained trace cohort")
    scope = dict(source.retained.get("filters") or {})
    since = source.retained.get("since_ms")
    until = source.retained.get("until_ms")
    if source.operation == "select_trace_cases":
        since = scope["start_time_ns__gte"] // 1_000_000
        until = scope["start_time_ns__lte"] // 1_000_000
        scope["serviceName"] = scope["service_name"]
    membership = source.retained.get("memberships")
    for field, value, counts in (
        ("serviceName", args.service_name, "by_service"),
        ("signalType", args.signal_type, "by_signal"),
    ):
        available = sorted(source.result.get(counts, {}))
        if value and value != "*":
            if available and value not in available:
                raise InputValidationError(f"{field} is outside this source selection")
            if membership is None and scope.get(field) != value:
                raise InputValidationError("Read a new selection using these exact filters.")
            scope[field] = value
        elif len(available) == 1:
            scope[field] = available[0]
    by_trace = {}
    if membership is not None:
        for tid, service, kind, event, at in membership:
            if (
                scope.get("serviceName", service) == service
                and scope.get("signalType", kind) == kind
            ):
                by_trace.setdefault(tid, []).append(
                    {
                        "event_id": event,
                        "occurred_at_ms": at,
                        "service": service,
                        "signal_type": kind,
                    }
                )
        ids = sorted(by_trace)
    end = args.offset + args.limit
    page = ids[args.offset : end]
    spans = otel_collector.fetch_traces(caller.project.pk, page)
    rows = []
    for tid in page:
        links = by_trace.get(tid, [])
        membership_fields = {}
        if len(links) == 1:
            membership_fields = links[0]
        elif links:
            membership_fields = {"membership_count": len(links), "memberships": links[:10]}
        if not spans.get(tid):
            rows.append({"trace_id": tid, **membership_fields, "available": False})
            continue
        summary = trace_summary(tid, spans[tid])
        rows.append(
            {
                "trace_id": tid,
                "error_spans": summary["error_spans"],
                "root_io": summary["root_io"],
                "missing_parent_count": summary["missing_parent_count"],
                **membership_fields,
                "examples": [
                    {
                        k: v
                        for k, v in error.items()
                        if k in {"span_id", "name", "tool", "message", "available_fields"}
                    }
                    for error in summary["errors"][:2]
                ],
            }
        )
    return {
        "selection": str(source.pk),
        "scope": scope,
        "since_ms": since,
        "until_ms": until,
        "source_fingerprint": source.retained["fingerprint"],
        "fingerprint": context_graph.fingerprint(
            {"source": source.retained["fingerprint"], "filters": scope, "trace_ids": ids}
        ),
        "offset": args.offset,
        "returned": len(page),
        "total": len(ids),
        "next_offset": end if end < len(ids) else None,
        "traces": rows,
    }


class TraceCollection(Result):
    total: int
    traces: list[dict]
    next_offset: int | None


class Cohort(Result):
    events_seen: int
    distinct_traces: int
    complete: bool
    events: list[dict]
    by_signal: dict[str, int]


class TracePage(Result):
    trace_id: str
    spans: list[dict]
    score_count: int


class TraceEvidence(Result):
    selection: str | None = None
    request_outcomes: list[dict] | None = None
    next_request_offset: int | None = None
    trace_id: str
    spans: int | None = None
    error_spans: int | None = None
    roots: list[str] | None = None
    root_io: dict | None = None
    missing_parents: dict[str, int] | None = None
    missing_parent_count: int | None = None
    models: dict[str, int] | None = None
    operations: dict[str, int] | None = None
    errors: list[dict] | None = None
    assignment_boundaries: list[dict] | None = None
    trajectory: object | None = None
    span_id: str | None = None
    field: str | None = None
    available: bool | None = None
    source: str | None = None
    digest: str | None = None
    excerpt: str | None = None
    next_offset: int | None = None


def workspace_evidence(caller, action):
    source = Caller(
        caller.project, action.run.task.event.created_at, action=action, task=caller.task
    )
    result = trace_details(
        source, TraceDetails.model_validate(action.arguments["validated_parameters"])
    )
    # Summary examples can grow independently of the exact error count and recorded prefix.
    if "errors" in action.result and "errors" in result:
        result["errors"] = result["errors"][: len(action.result["errors"])]
    return TraceEvidence.model_validate(result).model_dump(mode="json", exclude_unset=True)


def workspace_trace(caller, action):
    return trace(caller, Trace.model_validate(action.arguments["validated_parameters"]))


OPERATIONS = (
    Operation(
        "select_trace_cases",
        "Select ordinary source spans, including successful controls, by service, time window, name and OTLP status. Each page retains its trace IDs for scoped dataset capture.",
        TraceSearch,
        select_cases,
        SelectedTraces,
        remote_read=True,
        receipt_fields=("selection", "total_spans", "next_page_token"),
        receipt_collection="spans",
    ),
    Operation(
        "inspect_trace_collection",
        "Page the traces in a saved signal or source-span selection. Omit optional filters to keep the original scope or narrow by recorded service and signal type. Multiple memberships report their count and up to ten examples.",
        CollectionPage,
        inspect_collection,
        TraceCollection,
        receipt_fields=(
            "selection",
            "scope",
            "since_ms",
            "until_ms",
            "total",
            "returned",
            "offset",
            "fingerprint",
            "next_offset",
        ),
        evidence_fields=("scope", "total", "returned", "offset", "next_offset"),
        receipt_collection="traces",
        remote_read=True,
    ),
    Operation(
        "inspect_trace_evidence",
        "Read trace structure, model stages and linked native request completions. Each delivery is scoped to its own request and completion time, independently of the root span. Use field=request_outcomes for the opening instructions and delivered response. Pass its action receipt to capture_selection for one recorded case per request. Follow the returned offset for more. Select a span for recorded inputs or outputs.",
        TraceDetails,
        trace_details,
        TraceEvidence,
        source_kinds=("trace", "observed_span"),
        bind_source=bind_source,
        project_saved_read=trace_models.visible_request_outcomes,
        workspace_source=workspace_evidence,
        receipt_fields=tuple(
            name for name in TraceEvidence.model_fields if name != "request_outcomes"
        ),
        receipt_collection="request_outcomes",
        remote_read=True,
    ),
    Operation(
        "inspect_signals",
        "Aggregate a recent signal cohort by event time. Returns distinct trace count and example trace and event IDs. One call scans the window.",
        Signals,
        signals,
        Cohort,
        evidence_fields=(
            "filters",
            "by_signal",
            "by_service",
            "distinct_traces",
            "events_seen",
            "complete",
        ),
        receipt_fields=(
            "filters",
            "by_signal",
            "by_service",
            "distinct_traces",
            "events_seen",
            "scope_match",
            "recorded_services",
            "since_ms",
            "until_ms",
            "selection",
            "fingerprint",
            "complete",
        ),
        remote_read=True,
    ),
    Operation(
        "inspect_trace",
        "Inspect ordered spans, tool failures, observed models and available scores of one retained trace.",
        Trace,
        trace,
        TracePage,
        workspace_source=workspace_trace,
        receipt_fields=("trace_id", "total", "next_offset", "score_count", "scores"),
        receipt_collection="spans",
        remote_read=True,
    ),
)
