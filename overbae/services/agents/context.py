from django.db.models import Q

from overbae.core.errors import InputValidationError, SourceReadError
from overbae.core.utils import fingerprint
from overbae.models import ContextInterpretation
from overbae.services import graph_memory
from overbae.services.agents import objectives, plans, procedures, receipts


def versions(task):
    task.objective_record.refresh_from_db()
    return {
        "task_version": task.version,
        "authority_revision": task.objective_record.authority_revision,
        "plan_revision": task.objective_record.plan_revision,
    }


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
        for value in task.grant.get("accepted_inputs", {}).values()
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
        visible = receipts.display(action, task)
        if visible.get("unavailable"):
            continue
        if action.operation == "read_project_records":
            candidates.extend(row["reference"] for row in visible.get("records", [])[:16])
        elif (visible.get("selection") or {}).get("reference"):
            candidates.append(visible["selection"]["reference"])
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
                if key not in {"accepted_inputs", "shared_reads"}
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
    plan = plans.context(task)["shared_plan"]
    if name == "assignment":
        return {
            "assignments": plan["assignments"],
            "sources": task.objective_record.source_bindings,
            "source_bindings": source_bindings(caller),
        }
    if name == "accepted_inputs":
        return {
            "bindings": task.grant.get("accepted_inputs", {}),
            "acceptances": plan["accepted_prerequisites"],
        }
    return plan["obligations"]
