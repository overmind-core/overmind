import re
from urllib.parse import parse_qs
from uuid import UUID

from django.db.models import Q

from overbae.core.errors import InputValidationError, SourceReadError
from overbae.core.utils import fingerprint
from overbae.models import AgentAction, ContextInterpretation
from overbae.services import graph_memory
from overbae.services.agents import objectives, plans, procedures, receipts

# These are user-supplied locators, never evidence or grants. Tool reads still check visibility.
LINK_PATHS = {
    "/datasets": "dataset",
    "/capabilities": "capability",
    "/evaluations/runs": "evaluation_run",
    "/inference": "deployment",
}
LINK_QUERIES = {
    "/bots": ("bot", "bot"),
    "/evaluations": ("evalSet", "evaluation_set"),
    "/integrations": ("connector", "connector"),
    "/training": ("groupId", "training_group"),
}


def conversation(caller, accepted, *, read_records):
    task = caller.task
    parent_messages = []
    if task.parent_id:
        messages = task.parent.messages.all()
        if any(item.get("unavailable") for item in accepted["acceptances"]):
            messages = messages.filter(role="user")
        parent_messages = list(messages.order_by("-pk").values("role", "text")[:32])[::-1]
    user_messages = list(task.messages.order_by("-pk").values("role", "text")[:32])[::-1]
    mentions = user_mentions(caller, parent_messages + user_messages, read_records=read_records)
    return parent_messages, user_messages, mentions


def user_mentions(caller, messages, *, read_records):
    task = caller.task
    texts = [m["text"] for m in messages if m["role"] == "user"]
    if task.event.source in {"chat", "direct", "request"}:
        texts.append(task.objective_record.goal)
    references = {}
    groups = set()
    for text in texts:
        for path, query in re.findall(r"\]\((/[\w/-]+)\?([^\s()]+)\)", text):
            params = parse_qs(query)
            if params.get("projectId") != [str(task.project_id)]:
                continue
            prefix, _, identifier = path.rpartition("/")
            if prefix in LINK_PATHS:
                kind = LINK_PATHS[prefix]
            elif path in LINK_QUERIES:
                key, kind = LINK_QUERIES[path]
                if path == "/integrations" and key not in params:
                    provider = params.get("provider", [""])[0]
                    if provider in {"slack", "huggingface"}:
                        references[f"integration:{provider}"] = None
                    continue
                identifier = params.get(key, [""])[0]
            else:
                continue
            try:
                identifier = UUID(identifier)
                if kind == "training_group" and read_records:
                    groups.add(identifier)
                    continue
                references[f"{kind}:{identifier}"] = None
                if kind == "dataset" and "cell" in params:
                    references[f"cell:{UUID(params['cell'][0])}"] = None
            except ValueError:
                continue
    if groups:
        from overbae.services.platform_operations import records  # Record readers import context.

        jobs = records.visible(caller, "training_run").filter(
            Q(group_id__in=groups) | Q(group_id__isnull=True, pk__in=groups)
        )
        for job in jobs.order_by("pk").values_list("pk", flat=True):
            references[f"training_run:{job}"] = None
    return list(references)


def dataset_versions(caller, references):
    from overbae.services.platform_operations import records  # The registry imports agent context.

    accepted = plans.accepted_inputs(caller.task)["acceptances"]
    references = [
        *references,
        *(ref for item in accepted for ref in item.get("observation", item).get("outputs", [])),
    ]
    datasets = {UUID(ref[8:]) for ref in references if ref.startswith("dataset:")}
    pins = {UUID(ref[5:]) for ref in references if ref.startswith("cell:")}
    if not datasets and not pins:
        return []
    cells = records.visible(caller, "cell")
    if pins:
        datasets.update(cells.filter(pk__in=pins).values_list("dataset_id", flat=True))
    return records.dataset_versions(caller, datasets, cells)


def versions(task):
    task.objective_record.refresh_from_db()
    return {
        "task_version": task.version,
        "authority_revision": task.objective_record.authority_revision,
        "plan_revision": task.objective_record.plan_revision,
    }


def is_current(task, packet):
    handle = packet["context"]["continuation"]
    return all(handle[key] == value for key, value in versions(task).items())


def checkpoint(task):
    latest = (
        task.runs.order_by("-step")
        .values("pk", "packet__context__continuation", "packet__context__loaded_procedures")
        .first()
    )
    return {
        "task": str(task.pk),
        **versions(task),
        "last_decision": str(latest["pk"]) if latest else None,
        "observed_context": latest["packet__context__continuation"] if latest else None,
        "loaded_procedures": latest["packet__context__loaded_procedures"] if latest else [],
    }


def loaded_procedures(caller):
    current = {p.id: p.metadata()["fingerprint"] for p in procedures.visible(caller)}
    reads = receipts.reachable_actions(caller.task).filter(operation="read_procedure")
    return [
        {"id": identifier, "fingerprint": version}
        for identifier, version in reads.order_by()
        .values_list("result__id", "result__fingerprint")
        .distinct()
        if current.get(identifier) == version
    ]


def validated_sources(caller, references):
    from overbae.services.platform_operations import resources  # Registry includes context readers.

    return list(
        dict.fromkeys(resources.bind_source(caller, ref)["reference"] for ref in references)
    )


def declared_sources(caller):
    task = caller.task
    assignment = plans.current_assignment(task)
    candidates = list(task.objective_record.source_bindings.get("references", []))
    if assignment:
        candidates.extend(assignment.scope.sources)
    candidates.extend(
        value["reference"]
        for value in plans.accepted_inputs(task)["bindings"].values()
        if isinstance(value, dict) and value.get("reference")
    )
    return list(dict.fromkeys(candidates))


def observed_binding(caller, reference, cache):
    from overbae.services.platform_operations import resources

    if reference not in cache:
        try:
            cache[reference] = resources.bind_source(caller, reference)
        except (InputValidationError, SourceReadError) as error:
            cache[reference] = {
                "reference": reference,
                "unavailable": True,
                "reason": str(error),
                "retryable": error.retryable if isinstance(error, SourceReadError) else False,
            }
    return cache[reference]


def source_bindings(caller, *, cache=None):
    cache = {} if cache is None else cache
    return [
        {
            key: value
            for key, value in observed_binding(caller, reference, cache).items()
            if key != "related"
        }
        for reference in declared_sources(caller)
    ]


def entity_sources(caller, *, cache):
    from overbae.services.platform_operations import (
        OPERATIONS,
    )  # Context is itself a native reader.

    task = caller.task
    candidates = declared_sources(caller)
    reads = (
        receipts.reachable_actions(task)
        .filter(
            operation__in=(
                "read_project_records",
                "inspect_graph_memory",
                "traverse_platform_graph",
            )
        )
        .order_by("-created_at", "-pk")[:16]
    )
    for action in reads:
        if not OPERATIONS[action.operation].allowed(caller):
            continue
        # Revalidate each reference below, without rerunning a historical search.
        if action.operation == "read_project_records":
            candidates.extend(row["reference"] for row in action.result.get("records", [])[:16])
        elif (action.result.get("selection") or {}).get("reference"):
            candidates.append(action.result["selection"]["reference"])
    visible = []
    for reference in list(dict.fromkeys(candidates))[:32]:
        binding = observed_binding(caller, reference, cache)
        if binding.get("unavailable"):
            continue
        visible.append(binding["reference"])
        if len(visible) == 16:
            break
    return visible


def related_sources(caller, *, cache=None):
    cache = {} if cache is None else cache
    seeds = entity_sources(caller, cache=cache)
    candidates = []
    for reference in seeds:
        binding = observed_binding(caller, reference, cache)
        if binding.get("unavailable"):
            continue
        candidates.extend(binding["related"])
    result = list(seeds)
    for reference in list(dict.fromkeys(candidates))[:32]:
        if reference in result:
            continue
        binding = observed_binding(caller, reference, cache)
        if binding.get("unavailable"):
            continue
        result.append(binding["reference"])
        if len(result) >= 24:
            break
    return result


def artifacts(caller, *, references=None):
    from overbae.services.platform_operations import records

    references = related_sources(caller) if references is None else references
    visible = records.visible_outputs(caller, {"artifact": references})
    return [
        {
            "reference": reference,
            "readback": {
                "operation": "read_project_records",
                "parameters": {"reference": reference},
            },
        }
        for reference in visible.get("artifact", [])[:6]
    ]


def recall(caller, *, sources=None):
    from overbae.services.platform_operations import OPERATIONS, graph  # Registry includes memory.

    if not OPERATIONS["inspect_graph_memory"].allowed(caller):
        return []
    sources = related_sources(caller) if sources is None else sources
    if not sources:
        return []
    rows = list(
        ContextInterpretation.objects.filter(project=caller.project)
        .filter(Q(subject__in=sources) | Q(evidence__has_any_keys=sources))
        .select_related("replacement")
        .order_by("-created_at", "-pk")[:32]
    )
    entries = graph_memory.interpretation_entries(
        caller.project,
        rows,
        visible=lambda ref: graph.citation_visible(caller, ref),
        publication_visible=lambda row: graph.publication_visible(caller, row),
    )
    return [
        {
            **entry,
            "kind": "interpretation",
            "readback": {
                "operation": "inspect_graph_memory",
                "parameters": {"reference": entry["subject"]},
            },
        }
        for entry in entries
        if entry["status"] == "current" and entry["current_evidence"]
    ][:6]


def pending(caller):
    from overbae.services.platform_operations import lifecycle, orchestration

    return lifecycle.pending().filter(run__task__in=orchestration.task_scope(caller))


def protected(caller):
    task = caller.task
    plan = plans.snapshot(task)
    own = plans.current_assignment(task, plan=plan)
    required = [
        {"key": item.key, "revision": item.revision}
        for item in plan.obligations
        if item.required and (own is None or item.key in {ref.key for ref in own.obligation_ids})
    ]
    return {
        "objective_id": str(task.objective_record_id),
        "task_id": str(task.pk),
        **versions(task),
        "assignment": {"key": task.assignment_key, "revision": task.assignment_revision},
        "required_obligations": {"count": len(required), "fingerprint": fingerprint(required)},
        "pending_native": {"count": pending(caller).count()},
        "readback": {"operation": "inspect_task_context", "parameters": versions(task)},
    }


def delivery_state(task, continuation):
    state = (
        task.runs.filter(state="accepted", packet__has_key="delivery")
        .order_by("-step")
        .values_list("packet__delivery", flat=True)
        .first()
    )
    scope = fingerprint(
        [continuation["readback"]["parameters"], task.grant, task.assignment_revision]
    )
    if state and state["scope"] == scope:
        return state
    return {"scope": scope, "results": {}, "ranges": {}}


def track_delivery(packet, offered, state):
    from overbae.services.platform_operations.catalogue import (
        encoded_at,
    )  # Catalogue includes task context.

    anchors = state["results"]
    if index := packet.get("result_index"):
        anchors.setdefault(index["round_id"], {"count": index["count"], "completed": []})
    ranges = state["ranges"]
    for row in packet.get("actions", []):
        if row.get("operation") != "inspect_task_context" or row.get("state") != "succeeded":
            continue
        page = row.get("result") or {}
        selection = page.get("selection") or {}
        if (
            selection.get("value_path")
            or not isinstance(page.get("content"), str)
            or "total_chars" not in page
        ):
            continue
        if selection.get("section") not in {"results", "inputs"}:
            continue
        stamp = page["fingerprint"]
        end = page["offset"] + len(page["content"])
        spans = ranges.setdefault(stamp, [])
        spans.append([page["offset"], end])
        merged = []
        for start, stop in sorted(spans):
            if merged and start <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], stop)
            else:
                merged.append([start, stop])
        ranges[stamp] = merged
        if merged == [[0, page["total_chars"]]] and (
            anchor := anchors.get(selection.get("round_id"))
        ):
            start = selection["item_offset"]
            stop = page["next_item_offset"] or page["total_items"]
            anchor["completed"] = sorted(set(anchor["completed"]) | set(range(start, stop)))
            if len(anchor["completed"]) == anchor["count"]:
                del anchors[selection["round_id"]]
    if ranges:

        def complete(value):
            encoded = encoded_at(value, "")
            return ranges.get(fingerprint(encoded)) == [[0, len(encoded)]]

        if complete(offered):
            packet["inputs"]["delivered_ids"] = offered["offered_ids"]
        else:
            shown = packet["inputs"]["delivered_ids"]
            for item in offered["items"]:
                if item["id"] not in shown and complete(item):
                    shown.append(item["id"])


def result_page(caller, round_id, offset, limit):
    from overbae.services.agents import decision_contracts  # Contracts include context readers.

    task = caller.task
    records = AgentAction.objects.filter(
        run__task=task, state__in=["succeeded", "failed"], retained__has_key="round"
    ).order_by("run__step")
    if round_id is None:
        # Indexing the inspection itself changes the next page without new evidence.
        indexed = records.exclude(operation="inspect_task_context")
        anchors = list(dict.fromkeys(indexed.values_list("retained__round", flat=True)))
        total = len(anchors)
        items = [{"round_id": key} for key in anchors[offset : offset + limit]]
    else:
        origin = task.runs.filter(pk=round_id, state="accepted").first()
        if origin is None:
            raise InputValidationError("This result round is unavailable to the current task")
        response = decision_contracts.retained_decision(origin)
        rows = records.filter(retained__round=str(round_id)).select_related("run")
        total = rows.count()
        if not total or offset >= total:
            raise InputValidationError("The selected result range is unavailable")
        items = []
        for row in rows[offset : offset + limit]:
            index = row.run.call_metrics.get("call_index", 0)
            if (
                index >= len(response["calls"])
                or row.retained.get("tool_call_id") != response["tool_call_ids"][index]
                or row.operation != response["calls"][index]["operation"]
            ):
                raise InputValidationError("The retained tool round changed")
            if row.state == "failed":
                result = receipts.diagnostics(row)
            elif row.operation == "inspect_task_context":
                result = {
                    "readback": {"operation": row.operation, "parameters": row.result["selection"]}
                }
            else:
                result = receipts.display(row, task)
            items.append(
                {
                    "id": str(row.pk),
                    "tool_call_id": row.retained["tool_call_id"],
                    "operation": row.operation,
                    "state": row.state,
                    "result": result,
                }
            )
    end = offset + len(items)
    return items, {
        "round_id": round_id,
        "total_items": total,
        "item_offset": offset,
        "next_item_offset": end if end < total else None,
    }


def section(caller, name, *, item_offset=0, item_limit=50):
    from overbae.services.platform_operations import OPERATIONS

    task = caller.task
    if name == "goal":
        return {
            "objective": task.objective_record.goal,
            "assignment": task.objective,
            "instructions": task.instructions,
        }
    if name == "authority":
        return {
            "operations": sorted(op.name for op in OPERATIONS.values() if op.allowed(caller)),
            "limits": {
                key: value
                for key, value in task.grant.items()
                if key not in {"accepted_inputs", "shared_reads", "bound_outputs"}
            },
        }
    if name == "inputs":
        return objectives.offered_inputs(task)
    if name == "pending_native":
        query = pending(caller).select_related("run").order_by("created_at", "pk")
        page = list(query[item_offset : item_offset + item_limit + 1])
        return {
            "items": [
                {
                    "action": str(action.pk),
                    "operation": action.operation,
                    "task": str(action.run.task_id),
                    **receipts.native_execution(action),
                }
                for action in page[:item_limit]
            ],
            "next_item_offset": item_offset + item_limit if len(page) > item_limit else None,
        }
    if name == "procedures":
        return loaded_procedures(caller)
    if name == "accepted_inputs":
        return plans.accepted_inputs(task)
    plan = plans.context(task, include_evidence=False)["shared_plan"]
    if name == "assignment":
        return {
            "assignments": plan["assignments"],
            "sources": task.objective_record.source_bindings,
            "source_bindings": source_bindings(caller),
        }
    return plan["obligations"]
