from uuid import UUID

from overbae.core.errors import InputValidationError
from overbae.models import Capability, EvalRunRow
from overbae.services import context_graph, context_query, otel_collector, trace_models

KINDS = {"trace", "observed_span", "observed_model", "service", "signal_event"}


def traverse(project, request):
    ref = request.reference
    kind, _, identifier = ref.partition(":")
    inventory = kind == "project" and identifier == str(project.pk)
    if not identifier or (kind == "project" and not inventory):
        raise InputValidationError("Use a reference in the selected project")
    position = context_query.decode_cursor(project, request)
    if kind == "evaluation_case" or request.kind == "evaluation_case":
        first_source = "cases"
    elif kind == "signal_event" or request.kind == "signal_event":
        first_source = "signals"
    else:
        first_source = "spans"
    source, token = position or (first_source, "")
    edges = []

    def edge(origin, target, relation):
        incoming = target == ref and request.direction != "outgoing"
        outgoing = origin == ref and request.direction != "incoming"
        neighbor = origin if incoming else target
        if (
            (incoming or outgoing)
            and (not request.kind or neighbor.partition(":")[0] == request.kind)
            and (not request.relationship or relation == request.relationship)
        ):
            edges.append(
                {
                    "source": origin,
                    "target": target,
                    "relationship": relation,
                    "evidence": "collector",
                }
            )

    if source == "cases":
        cases = (
            EvalRunRow.objects.filter(run__project=project)
            .exclude(source_trace_id="")
            .exclude(run__cell_id__in=context_graph.sealed(project))
        )
        if kind == "evaluation_case":
            if not identifier.isdecimal():
                raise InputValidationError("Use a native evaluation case ID")
            cases = cases.filter(pk=identifier)
        else:
            cases = cases.filter(source_trace_id=identifier)
        if token:
            cases = cases.filter(pk__gt=token)
        members = list(
            cases.order_by("pk").values_list("pk", "source_trace_id")[: request.limit + 1]
        )
        for pk, trace_id in members[: request.limit]:
            edge(f"evaluation_case:{pk}", f"trace:{trace_id}", "derived_from")
        for item in edges:
            item["evidence"] = "recorded_case"
        page = {
            "nextPageToken": str(members[request.limit - 1][0])
            if len(members) > request.limit
            else ""
        }
    elif source == "signals":
        filters = {"pageSize": request.limit, "pageToken": token}
        if kind == "signal_event":
            filters["eventId"] = identifier
        elif kind == "trace":
            filters["traceId"] = identifier
        elif kind == "service":
            filters["serviceName"] = identifier
        elif not inventory:
            raise InputValidationError("Select a trace, service or signal for signal relationships")
        page = otel_collector.list_signal_events(project.pk, **filters)
        for event in page.get("events", []):
            signal = f"signal_event:{event['id']}"
            edge(f"project:{project.pk}", signal, "contains")
            if event.get("traceId"):
                edge(signal, f"trace:{event['traceId']}", "concerns")
            if event.get("serviceName"):
                edge(signal, f"service:{event['serviceName']}", "observed_in")
    else:
        filters = {}
        if kind == "observed_span":
            trace_id, separator, span_id = identifier.partition("/")
            if not separator or not trace_id or not span_id:
                raise InputValidationError("Use observed_span:<trace_id>/<span_id>")
            filters["trace_id"] = trace_id
            if request.direction == "outgoing":
                filters["span_id"] = span_id
        elif kind == "capability":
            filters["capability"] = identifier
        elif kind in {"trace", "service"}:
            filters["trace_id" if kind == "trace" else "service_name"] = identifier
        # The collector's model index coalesces served and requested IDs. Scan bounded identity
        # pages for a model root so a requested alias survives when the served release differs.
        page = otel_collector.list_trace_page(
            project.pk,
            filters=filters,
            page_size=request.limit,
            page_token=token,
            all_spans=not inventory,
            workload_identity_only=not inventory,
            ordering="start_time_ns",
        )
        rows = [item["span"] for item in page.get("rows", [])]
        # Only a registered capability in this project can be a relational endpoint.
        capability_tags = [
            (s.get("attributes") or {}).get("overmind.capability.id")
            or (s.get("resourceAttributes") or {}).get("overmind.capability.id")
            for s in rows
        ]
        candidates = []
        for tag in capability_tags:
            try:
                candidates.append(UUID(str(tag)))
            except ValueError:
                continue
        known = (
            set(
                map(
                    str,
                    Capability.objects.filter(project=project, pk__in=candidates)
                    .exclude(status="deleted")
                    .values_list("pk", flat=True),
                )
            )
            if candidates
            else set()
        )
        for span, capability in zip(rows, capability_tags, strict=True):
            trace = f"trace:{span['traceId']}"
            observed = f"observed_span:{span['traceId']}/{span['spanId']}"
            if (
                inventory
                or kind == "trace"
                and not token
                and not any(e["relationship"] == "contains" and e["target"] == trace for e in edges)
            ):
                edge(f"project:{project.pk}", trace, "contains")
            edge(trace, observed, "contains")
            if span.get("parentSpanId"):
                edge(observed, f"observed_span:{span['traceId']}/{span['parentSpanId']}", "parent")
            if span.get("serviceName"):
                edge(observed, f"service:{span['serviceName']}", "observed_in")
            if isinstance(capability, str) and capability in known:
                edge(observed, f"capability:{capability}", "implements")
            requested, served = trace_models.identities(span.get("attributes") or {})
            for model, predicate in [(requested, "requested_model"), (served, "served_model")]:
                if model:
                    edge(observed, f"observed_model:{model}", predicate)
    next_token = page.get("nextPageToken")
    next_position = (source, next_token) if next_token else None
    if (
        not next_position
        and source == "spans"
        and kind in {"trace", "service"}
        and not request.kind
    ):
        next_position = ("signals", "")
    if not next_position and source == "signals" and kind == "trace" and not request.kind:
        next_position = ("cases", "")
    return {
        "edges": edges,
        "next_cursor": context_query.encode_cursor(project, request, next_position)
        if next_position
        else None,
        "coverage": "recorded evaluation case provenance"
        if source == "cases"
        else "current retained collector page",
    }
