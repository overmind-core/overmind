from django.conf import settings
from django.core import signing
from django.core.exceptions import ValidationError
from django.db.models import Max, Q

from modal_shared.decisions import DECISION_OBJECTIVES, TEXT_OBJECTIVE
from overbae.core.errors import InputValidationError
from overbae.models import ContextEdge, ContextNode
from overbae.services import context_graph, training_monitoring
from overbae.services.datasets.context import CONSUMERS
from overbae.services.experiment_compiler import authoring_contract
from overbae.services.experiment_interfaces import BINDINGS


def identity(node):
    return context_graph.node_metadata(node)


def content_page(value, request, *, fingerprint=None):
    fingerprint = fingerprint or context_graph.fingerprint(value)
    if request.fingerprint and request.fingerprint != fingerprint:
        raise InputValidationError(
            "This record changed; restart the read with its current fingerprint"
        )
    if request.path:
        if not request.path.startswith("/"):
            raise InputValidationError("Use a JSON Pointer beginning with /")
        try:
            for part in request.path[1:].split("/"):
                key = part.replace("~1", "/").replace("~0", "~")
                value = value[int(key)] if isinstance(value, list) else value[key]
        except (KeyError, IndexError, TypeError, ValueError):
            raise InputValidationError("This field is unavailable in the visible record") from None
    content = context_graph.canonical(value)
    end = request.offset + request.length
    return {
        "fingerprint": fingerprint,
        "format": "json",
        "path": request.path,
        "fields": list(value) if isinstance(value, dict) else None,
        "content": content[request.offset : end],
        "offset": request.offset,
        "next_offset": end if end < len(content) else None,
        "total_chars": len(content),
        "continuation": {
            **request.model_dump(mode="json", exclude_defaults=True, exclude={"cursor"}),
            "operation": request.operation,
            "offset": end,
            "fingerprint": fingerprint,
        }
        if end < len(content)
        else None,
    }


def cursor_key(project, request):
    return context_graph.fingerprint(
        {
            "project": str(project.pk),
            **request.model_dump(
                include={"operation", "kind", "query", "reference", "direction", "relationship"}
            ),
        }
    )


def decode_cursor(project, request):
    if request.cursor is None:
        return None
    try:
        cursor = signing.loads(request.cursor, salt="context-query")
        if cursor["query"] != cursor_key(project, request):
            raise ValueError
        return cursor["position"]
    except (signing.BadSignature, KeyError, TypeError, ValueError):
        raise InputValidationError(
            "The context cursor does not belong to this project and query"
        ) from None


def encode_cursor(project, request, position):
    return signing.dumps(
        {"query": cursor_key(project, request), "position": position}, salt="context-query"
    )


def contracts(request, *, additional=None):
    if request.kind in BINDINGS:
        value = BINDINGS[request.kind]
    elif request.kind in CONSUMERS:
        value = CONSUMERS[request.kind]
    elif request.kind:
        value = next((item for item in authoring_contract() if item["kind"] == request.kind), None)
        if value is None:
            raise InputValidationError(
                "Unknown component, binding format or data consumer; list contracts first"
            )
        if request.kind == "train":
            value = {
                **value,
                "monitoring": {
                    objective: training_monitoring.capabilities(
                        settings.FINETUNING_BACKEND, objective
                    )
                    for objective in sorted({*DECISION_OBJECTIVES, TEXT_OBJECTIVE})
                },
            }
    else:
        value = {
            "components": [
                {"kind": item["kind"], "description": item["description"]}
                for item in authoring_contract()
            ],
            "binding_formats": list(BINDINGS),
            "data_consumers": list(CONSUMERS),
            **(additional or {}),
        }
    fingerprint = context_graph.fingerprint(value)
    if (
        request.kind
        and "operations" in value
        and not request.path
        and len(context_graph.canonical(value)) > request.length
    ):

        def read(path):
            return {
                "operation": "contracts",
                "kind": request.kind,
                "path": path,
                "fingerprint": fingerprint,
            }

        value = {
            **value,
            "operations": [
                {
                    **operation,
                    "arguments_schema": {"read": read(f"/operations/{index}/arguments_schema")},
                }
                for index, operation in enumerate(value["operations"])
            ],
            "config_schema": {"read": read("/config_schema")},
            **({"monitoring": {"read": read("/monitoring")}} if "monitoring" in value else {}),
        }
    return content_page(value, request, fingerprint=fingerprint)


def refresh_neighborhood(project, request):
    kind, separator, object_id = request.reference.partition(":")
    source = context_graph.BY_KIND.get(kind)
    if not separator or source is None:
        raise InputValidationError("Use a typed context reference")
    model, relations, query = context_graph.source_rows(source, project)
    try:
        root = query.filter(pk=object_id).first()
    except (ValueError, ValidationError):
        root = None
    if root is None:
        raise InputValidationError("A context reference is unavailable in this project")
    selected = {kind: {object_id}}
    old_links = ContextEdge.objects.filter(
        project=project, target__kind=kind, target__object_id=object_id
    )
    if request.direction != "outgoing":
        if request.kind:
            old_links = old_links.filter(source__kind=request.kind)
        for previous_kind, previous_id in old_links.values_list(
            "source__kind", "source__object_id"
        ):
            selected.setdefault(previous_kind, set()).add(previous_id)
    if request.direction != "incoming":
        for field in relations:
            target = context_graph.BY_MODEL[field.related_model._meta.model_name].kind
            if root.get(field.attname) and (not request.kind or target == request.kind):
                selected.setdefault(target, set()).add(str(root[field.attname]))
    if request.direction != "outgoing":
        for candidate in context_graph.SOURCES:
            if request.kind and candidate.kind != request.kind:
                continue
            candidate_model, fields, rows = context_graph.source_rows(candidate, project)
            related = [field for field in fields if field.related_model == model]
            if related:
                condition = Q()
                for field in related:
                    condition |= Q(**{field.attname: object_id})
                selected.setdefault(candidate.kind, set()).update(
                    map(
                        str,
                        rows.filter(condition).values_list(
                            candidate_model._meta.pk.name, flat=True
                        ),
                    )
                )
    # Runtime bindings live in JSON, not foreign keys.
    if kind == "node_execution":
        for binding in context_graph.binding_references([root.get("inputs"), root.get("outputs")]):
            target, target_id = binding["reference"].split(":", 1)
            selected.setdefault(target, set()).add(target_id)
    elif request.direction != "outgoing" and request.kind in {None, "node_execution"}:
        _, _, executions = context_graph.source_rows(
            context_graph.BY_KIND["node_execution"], project
        )
        for identifier, inputs, outputs in executions.values_list(
            "pk", "inputs", "outputs"
        ).iterator():
            if any(
                binding["reference"] == request.reference
                for binding in context_graph.binding_references([inputs, outputs])
            ):
                selected.setdefault("node_execution", set()).add(str(identifier))
    context_graph.refresh(project, kinds=list(selected), object_ids=selected)


def execute(project, request, *, denied=(), sealed=()):
    if request.operation == "contracts":
        return contracts(request)
    if request.kind and request.kind not in context_graph.BY_KIND:
        raise InputValidationError("Unknown context kind; inspect the catalogue")
    position = decode_cursor(project, request)
    if not request.cursor:
        if request.operation == "read":
            kind = request.reference.partition(":")[0]
            if kind not in context_graph.BY_KIND:
                raise InputValidationError("Unknown context kind")
            try:
                context_graph.refresh(
                    project, kinds=[kind], object_ids={kind: [request.reference.partition(":")[2]]}
                )
            except (ValueError, ValidationError):
                raise InputValidationError(
                    "A context reference is unavailable in this project"
                ) from None
        elif request.operation == "traverse":
            refresh_neighborhood(project, request)
        elif request.operation == "search" and request.kind:
            context_graph.refresh(project, kinds=[request.kind])
        else:
            context_graph.refresh_operational(project)
    graph = context_graph.describe(project)
    if request.operation == "catalog":
        return {
            "graph": graph,
            "kinds": [
                {
                    "kind": source.kind,
                    "count": graph["coverage"].get(source.kind, 0),
                    "fields": source.fields.split(),
                }
                for source in context_graph.SOURCES
            ],
        }
    if request.operation == "read":
        ids = context_graph.resolve(project, [request.reference])
        node = ContextNode.objects.get(project=project, pk__in=ids)
        payload = context_graph.node_payload(node, "training")
        if node.kind == "cell" and node.object_id in denied:
            payload["facts"] = {"access": "sealed" if node.object_id in sealed else "metadata_only"}
        return {
            "node": identity(node),
            **content_page(payload["facts"], request, fingerprint=node.fingerprint),
        }
    if request.operation == "search":
        nodes = (
            ContextNode.objects.filter(project=project).defer("facts").order_by("kind", "object_id")
        )
        if request.kind:
            nodes = nodes.filter(kind=request.kind)
        if request.query:
            nodes = nodes.filter(Q(label__icontains=request.query) | Q(object_id=request.query))
        if position:
            nodes = nodes.filter(
                Q(kind__gt=position[0]) | Q(kind=position[0], object_id__gt=position[1])
            )
        page = list(nodes[: request.limit + 1])
        more = len(page) > request.limit
        page = page[: request.limit]
        return {
            "graph": graph,
            "nodes": [identity(node) for node in page],
            "next_cursor": encode_cursor(project, request, [page[-1].kind, page[-1].object_id])
            if more
            else None,
        }
    if request.operation != "traverse":
        raise InputValidationError("Unsupported context graph operation")
    roots = context_graph.resolve(project, [request.reference])
    links = ContextEdge.objects.filter(
        project=project, source__project=project, target__project=project
    )
    incoming = Q(target_id__in=roots)
    outgoing = Q(source_id__in=roots)
    if request.kind:
        incoming &= Q(source__kind=request.kind)
        outgoing &= Q(target__kind=request.kind)
    links = links.filter(
        incoming
        if request.direction == "incoming"
        else outgoing
        if request.direction == "outgoing"
        else incoming | outgoing
    )
    if request.relationship:
        links = links.filter(relationship=request.relationship)
    upper = position[1] if position else links.aggregate(last=Max("pk"))["last"]
    if position:
        links = links.filter(pk__gt=position[0])
    page = (
        list(
            links.filter(pk__lte=upper)
            .select_related("source", "target")
            .defer("source__facts", "target__facts")
            .order_by("pk")[: request.limit + 1]
        )
        if upper
        else []
    )
    more = len(page) > request.limit
    page = page[: request.limit]
    nodes = {
        context_graph.reference(node): identity(node)
        for link in page
        for node in (link.source, link.target)
    }
    return {
        "graph": graph,
        "nodes": list(nodes.values()),
        "edges": [
            {
                "id": link.pk,
                "source": context_graph.reference(link.source),
                "target": context_graph.reference(link.target),
                "relationship": link.relationship,
                "evidence": link.evidence,
            }
            for link in page
        ],
        "next_cursor": encode_cursor(project, request, [page[-1].pk, upper]) if more else None,
    }
