from uuid import UUID

from django.db.models import Q
from pydantic import ValidationError

from overbae.core.errors import InputValidationError
from overbae.models import AgentAction
from overbae.services.agents import findings, tasks


def accessible(task, identifier, *, operation=None):
    tasks.require_active(task)
    return reachable(task, identifier, operation=operation)


def readable(caller, identifier):
    if caller.task:
        tasks.require_active(caller.task)
        failed = AgentAction.objects.filter(
            pk=identifier, run__task=caller.task, run__task__project=caller.project, state="failed"
        ).first()
        return failed or reachable(caller.task, identifier)
    action = AgentAction.objects.filter(
        Q(state="succeeded") | Q(native_state__isnull=False),
        pk=identifier,
        run__task__project=caller.project,
    ).first()
    if action is None:
        raise InputValidationError("Receipt unavailable in this project")
    return action


def reachable_actions(task):
    from overbae.services.agents import plans  # Plan admission uses receipt visibility.

    objective_scope = Q(run__task__objective_record_id=task.objective_record_id)
    if task.assignment_key is None:
        permitted = objective_scope
    else:
        current = plans.snapshot(task)
        assignment = plans.current_assignment(task, plan=current)
        children = plans.related_tasks(task)
        relayed = set()
        for references in children.filter(tasks.retained_handoffs()).values_list(
            "result__evidence", flat=True
        ):
            for reference in references or ():
                if isinstance(reference, str) and reference.startswith("action:"):
                    try:
                        relayed.add(UUID(reference[7:]))
                    except ValueError:
                        continue
        permitted = objective_scope & (
            Q(run__task__assignment_key=task.assignment_key)
            | Q(run__task__in=children)
            | Q(pk__in=assignment.scope.receipt_bindings)
            | Q(pk__in=task.grant.get("shared_reads", ()))
            | (Q(pk__in=relayed) & Q(run__task__in=plans.related_tasks(task, descendants=True)))
        )
    return AgentAction.objects.filter(
        permitted,
        run__task__project_id=task.project_id,
        state="succeeded",
    )


def reachable(task, identifier, *, operation=None):
    action = reachable_actions(task).filter(pk=identifier)
    if operation:
        action = action.filter(operation=operation)
    action = action.first()
    if action is None:
        raise InputValidationError("This receipt is unavailable to the task")
    return action


def confirms_observation(current, observed):
    """A projection may gain named metadata while every previously observed fact still holds."""
    if isinstance(observed, dict):
        return isinstance(current, dict) and all(
            key in current and confirms_observation(current[key], value)
            for key, value in observed.items()
        )
    return type(current) is type(observed) and current == observed


def evidence_source(task, action, *, allow_outputs=False):
    from overbae.services.platform_operations import (
        OPERATIONS,
    )  # Registry includes receipt readers.
    from overbae.services.platform_operations.contracts import Caller

    caller = Caller(task.project, task.event.created_at, task=task)
    seen = set()
    while True:
        operation = OPERATIONS.get(action.operation)
        if operation and operation.effect != "read" and allow_outputs:
            from overbae.services.platform_operations import records  # Registry includes receipts.

            if records.checked_action_outputs(caller, operation, action):
                return action
        if (
            not operation
            or not operation.source_evidence
            or operation.audience == "catalogue"
            or operation.effect != "read"
            or not operation.allowed(caller)
        ):
            raise InputValidationError(
                "Cite an authorized originating operation with retained evidence"
            )
        if action.operation != "inspect_receipt":
            if operation.project_saved_read and not confirms_observation(
                operation.reopen(caller, action.result), action.result
            ):
                raise InputValidationError(
                    "The source has changed or is unavailable. Read the current source before citing it"
                )
            return action
        if allow_outputs and action.retained.get("output_inspection"):
            from overbae.services.platform_operations import (
                resources,
            )  # Receipt inspection imports evidence resolution.

            resources.receipt_details(caller, resources.Receipt(action=str(action.pk)), action)
            return action
        if action.pk in seen or not action.result.get("id"):
            raise InputValidationError("The originating source read is unavailable")
        seen.add(action.pk)
        action = reachable(task, action.result["id"])


def authorized_read(task, identifier):
    return evidence_source(task, accessible(task, identifier))


def shareable_result(producer, consumer):
    from overbae.services.platform_operations import (
        OPERATIONS,
    )  # Registry includes receipts.

    ids = {
        UUID(ref[7:]) for ref in producer.result.get("evidence", ()) if ref.startswith("action:")
    }
    sources = AgentAction.objects.filter(
        Q(run__task__objective_record_id=producer.objective_record_id),
        Q(pk__in=ids)
        | Q(
            run__task=producer,
            operation__in=[
                n
                for n, op in OPERATIONS.items()
                if op.effect == "read" and op.audience != "catalogue" and op.source_evidence
            ],
        ),
        run__task__project_id=consumer.project_id,
        state="succeeded",
    )
    found = set()
    for source in sources:
        try:
            reachable(consumer, source.pk)
        except InputValidationError:
            return False
        found.add(source.pk)
        op = OPERATIONS.get(source.operation)
        if not op:
            return False
        if (
            source.operation == "inspect_receipt"
            and source.result.get("operation") in {"describe_operation", "search_tools"}
            and source.pk not in ids
        ):
            continue
        try:
            evidence_source(consumer, source, allow_outputs=True)
        except InputValidationError:
            return False
    return ids.issubset(found)


def feedback_projection(task, event, *, visited=frozenset()):
    payload = event.payload["input"]
    if event.kind == "dependency_needed" and payload.get("reason"):
        # The scheduler wrote this sentence. Dropping it leaves the lead with "unavailable"
        # and a catalogue of reads, which is how a blocked assignment spends the model budget.
        return {key: payload[key] for key in ("assignment", "reason", "bindings") if key in payload}
    if event.kind not in {"feedback_received", "dependency_needed"}:
        return payload
    references = [*payload.get("evidence", []), *payload.get("actions", [])]
    try:
        if event.pk in visited or len(visited) >= 32:
            raise InputValidationError("Feedback provenance contains a cycle")
        if event.kind == "dependency_needed" and payload.get("event"):
            original = (
                task.objective_record.events.select_related("task")
                .filter(pk=payload["event"])
                .first()
            )
            if original is None or feedback_projection(
                task, original, visited=visited | {event.pk}
            ).get("unavailable"):
                raise InputValidationError("The originating feedback is unavailable")
        for reference in references:
            identifier = UUID(str(reference).removeprefix("action:"))
            evidence_source(task, reachable(task, identifier), allow_outputs=True)
        if shareable_result(event.task, task):
            return payload
    except (InputValidationError, ValueError):
        pass
    return {
        key: payload[key]
        for key in ("objective", "assignment", "producer_task", "outcome", "recipient", "event")
        if key in payload
    } | {"unavailable": True}


def shared_reads(task, identifiers, *, predecessors=()):
    from overbae.services.platform_operations import (
        OPERATIONS,  # Registry includes receipts.
        records,
    )
    from overbae.services.platform_operations.contracts import Caller

    predecessor_ids = {p.pk for p in predecessors}
    result = []
    for identifier in dict.fromkeys(identifiers):
        action = accessible(task, identifier)
        source = evidence_source(task, action, allow_outputs=True)
        operation = OPERATIONS[source.operation]
        if operation.effect != "read":
            outputs = operation.outputs(source.result) if operation.outputs else {}
            if any(outputs.values()) and source.run.task_id in predecessor_ids:
                continue
            caller = Caller(task.project, task.event.created_at, task=task)
            if not OPERATIONS["read_project_records"].allowed(
                caller
            ) or not records.visible_outputs(caller, outputs):
                raise InputValidationError("Only published, accessible outputs can be delegated")
        result.append(str(source.pk))
    return result


def shared_sources(caller, available):
    from overbae.services.platform_operations import resources  # Registry includes receipts.

    shared = AgentAction.objects.filter(
        pk__in=caller.task.grant.get("shared_reads", ()),
        run__task__project=caller.project,
        state="succeeded",
    ).order_by("created_at")
    result = []
    for action in shared:
        entry = {"action": str(action.pk), "operation": action.operation}
        if action.operation in available:
            result.append(entry)
        elif "inspect_receipt" in available:
            try:
                projection = resources.receipt_details(
                    caller, resources.Receipt(action=str(action.pk)), action
                )
            except InputValidationError:
                continue
            if "outputs" in projection:
                result.append(
                    {
                        **entry,
                        **{k: projection[k] for k in ("outputs", "partitions") if k in projection},
                    }
                )
    return result


def current_finding(task, result):
    if not task.grant.get("result_kind") or not result.get("source_action"):
        return result
    finding = findings.read(task, task, result["source_action"])
    return {
        **result,
        "finding": finding,
        **({} if finding else {"summary": "Finding unavailable."}),
    }


def display(action, task):
    from overbae.services.platform_operations import (
        OPERATIONS,
        resources,
    )  # Registry includes receipts.
    from overbae.services.platform_operations.contracts import Caller

    caller = Caller(task.project, task.event.created_at, task=task)
    operation = OPERATIONS.get(action.operation)
    if action.state == "succeeded" and operation and not operation.allowed(caller):
        return {"unavailable": True}
    if action.state == "succeeded" and operation and operation.project_saved_read:
        return operation.reopen(caller, action.result)
    if action.operation == "inspect_receipt" and action.state == "succeeded":
        try:
            if action.retained.get("output_inspection"):
                return resources.receipt_details(
                    caller, resources.Receipt(action=action.pk), action
                )
            args = resources.Receipt.model_validate(
                action.arguments.get("validated_parameters", action.arguments.get("parameters", {}))
            )
            origin = reachable(task, args.action)
            return resources.receipt_details(caller, args, origin)
        except (InputValidationError, ValidationError):
            return {"unavailable": True}
    if action.operation == "describe_operation" and action.state == "succeeded":
        from overbae.services.platform_operations import describe  # Registry includes receipts.

        try:
            return describe(
                action.arguments.get("text", ""),
                Caller(task.project, task.event.created_at, task=task),
            )
        except InputValidationError:
            return {"unavailable": True}
    if action.state == "succeeded" and action.operation == "search_tools":
        from overbae.services.platform_operations import (
            catalogue,
        )

        query = catalogue.CatalogQuery.model_validate(
            action.arguments.get("validated_parameters", action.arguments.get("parameters", {}))
        )
        try:
            return catalogue.search(caller, query)
        except InputValidationError:
            return {"unavailable": True}
    contract = findings.BY_OPERATION.get(action.operation)
    if action.state == "succeeded" and contract and contract.restricts_summary(action):
        return {contract.receipt_field: contract.inspect(action, task)}
    if action.operation == "finish":
        return current_finding(task, action.result)
    native = native_execution(action)
    return {**action.result, **({"native_execution": native} if native else {})}


def native_execution(action):
    if action.native_state is None:
        return None
    observation = action.retained.get("native_observation", {})
    migration = action.retained.get("native_migration", {})
    return {
        "state": action.native_state,
        "canonical_action": str(action.native_owner_id or action.pk),
        "references": action.retained.get("native_permit", {}).get("references", []),
        "deadline": action.native_deadline.isoformat() if action.native_deadline else None,
        "next_attempt_at": action.native_next_attempt_at.isoformat()
        if action.native_next_attempt_at
        else None,
        **{
            key: observation[key]
            for key in (
                "submission_acknowledged",
                "cancellation_acknowledged",
                "attachment",
                "last_error",
                "failures",
            )
            if key in observation
        },
        **(
            {
                "authority_unavailable": True,
                "reasons": migration.get("reasons", []),
                "changed_fields": migration.get("changed_fields", []),
            }
            if migration.get("disposition") == "unavailable"
            else {}
        ),
    }
