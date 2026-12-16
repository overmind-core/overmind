import re
from uuid import UUID

from django.db import transaction

from overbae.core.errors import InputValidationError
from overbae.models import AgentTask, AgentTaskEvent, ManagedAgent, Project
from overbae.services.agents import findings, receipts


def bound_value(value, pointer):
    if pointer in (None, ""):
        return value
    if not isinstance(pointer, str) or not re.fullmatch(r"(?:/(?:[^~/]|~[01])*)+", pointer):
        raise InputValidationError("Choose an RFC 6901 pointer into the accepted output")
    for component in pointer[1:].split("/"):
        key = component.replace("~1", "/").replace("~0", "~")
        if isinstance(value, dict) and key in value:
            value = value[key]
        elif isinstance(value, list) and re.fullmatch(r"0|[1-9][0-9]*", key):
            index = int(key)
            if index >= len(value):
                raise InputValidationError("The accepted output lacks the requested input")
            value = value[index]
        else:
            raise InputValidationError("The accepted output lacks the requested input")
    return value


def bind_inputs(controller, assignment, events):
    from overbae.services import platform_operations  # Operations expose receipt readers.
    from overbae.services.agents import plans
    from overbae.services.platform_operations.contracts import Caller

    receiver = AgentTask(
        project_id=controller.project_id,
        agent=ManagedAgent.objects.get(pk=assignment.agent_id, project_id=controller.project_id),
        grant=plans.scope_grant(assignment.scope, controller.objective_record.grant),
    )
    caller = Caller(controller.project, controller.event.created_at, task=receiver)
    accepted = {}
    for event in events:
        request = findings.AcceptanceRequest.model_validate(event.payload["request"])
        result = findings.AcceptanceResult.model_validate(event.payload["result"])
        target = (
            request.assignment_key,
            request.assignment_revision,
            request.obligation_key,
            request.obligation_revision,
        )
        if result.status != "accepted" or target in accepted:
            raise InputValidationError("Input evidence must identify one accepted prerequisite")
        accepted[target] = (request, result)
    bindings = {}
    for binding in assignment.input_bindings:
        prerequisite = binding.prerequisite
        target = (
            prerequisite.assignment.key if prerequisite.assignment else None,
            prerequisite.assignment.revision if prerequisite.assignment else None,
            prerequisite.obligation.key,
            prerequisite.obligation.revision,
        )
        if target not in accepted:
            raise InputValidationError("The declared input has no accepted prerequisite")
        request, result = accepted[target]
        reference = binding.output_reference
        if reference not in result.outputs:
            raise InputValidationError("The declared input is not an accepted output")
        fingerprint = next(
            item.fingerprint for item in result.source_stamps if item.reference == reference
        )
        if reference.startswith("action:") and request.validator == "receipt.read.v1":
            identifier = UUID(reference.removeprefix("action:"))
            if identifier not in request.actions:
                raise InputValidationError(
                    "The accepted input does not identify its producing receipt"
                )
            source = receipts.reachable(controller, identifier)
            operation = platform_operations.OPERATIONS.get(source.operation)
            if operation is None or not operation.allowed(caller):
                raise InputValidationError("The receiving assignment cannot read this input")
            if findings.read_stamp(source) != fingerprint:
                raise InputValidationError(
                    "The retained input differs from its accepted observation"
                )
            value = source.result
        else:
            findings.require_read_scope(caller)
            from overbae.services.platform_operations import records  # Registry uses task bindings.

            if request.validator == "artifact.retained.v1" and records.visible_outputs(
                caller, {"artifact": [reference]}
            ) != {"artifact": [reference]}:
                raise InputValidationError("The receiving assignment cannot inspect this artifact")
            value = {"reference": reference, "fingerprint": fingerprint}
        bindings[binding.name] = {
            "reference": reference,
            "fingerprint": fingerprint,
            "value": bound_value(value, binding.pointer),
        }
    return bindings


def nominated_evidence(task, prerequisite):
    return (
        AgentTaskEvent.objects.filter(
            objective_record_id=task.objective_record_id,
            kind="acceptance_recorded",
            payload__request__assignment_key=prerequisite.assignment.key
            if prerequisite.assignment
            else None,
            payload__request__assignment_revision=prerequisite.assignment.revision
            if prerequisite.assignment
            else None,
            payload__request__obligation_key=prerequisite.obligation.key,
            payload__request__obligation_revision=prerequisite.obligation.revision,
        )
        .order_by("-id")
        .first()
    )


def advance(controller, *, cause, keys=None):
    from overbae.services.agents import (
        objectives,
        plans,
        tasks,
    )  # Task admission resolves bindings.

    with transaction.atomic():
        objectives.require_task(controller)
        current = plans.snapshot(controller)
        controlled = plans.controlled_keys(controller, plan=current)
        candidates = [
            plans.AssignmentRef(key=item.key, revision=item.revision)
            for item in current.assignments
            if item.key in controlled
            and not item.task_id
            and item.state in {"planned", "ready", "waiting"}
        ]
    admitted, waiting = [], []
    for reference in candidates:
        current = plans.snapshot(controller)
        definition = plans.assignment_at(controller, reference, plan=current)
        if definition not in current.assignments or definition.state in {"cancelled", "superseded"}:
            continue
        evidence = []
        problem = None
        for prerequisite in plans.prerequisites(current, definition):
            event = nominated_evidence(controller, prerequisite)
            if event is None:
                problem = "The prerequisite has no nominated evidence"
                break
            evidence.append(event)
        if problem is None:
            if keys is not None and reference.key not in keys:
                continue
            try:
                child = tasks.admit_assignment(
                    controller, reference, expected_plan=current.revision, source_events=evidence
                )
            except InputValidationError as error:
                problem = str(error.detail)[:512]
            else:
                admitted.append(str(child.pk))
                continue
        waiting.append({"assignment": reference.model_dump(), "reason": problem})
        with transaction.atomic():
            Project.objects.lock(controller.project_id)
            objective = objectives.require_task(controller)
            present = plans.snapshot(controller)
            selected = next(
                (item for item in present.assignments if item.key == reference.key), None
            )
            if (
                selected is None
                or selected.revision != reference.revision
                or selected.task_id
                or selected.state in {"superseded", "cancelled"}
            ):
                continue
            objectives.record_input(
                objective,
                task=controller,
                key=objectives.input_key(
                    "dependency",
                    {
                        "assignment": reference.model_dump(),
                        "reason": problem,
                        "recipient": controller.assignment_key,
                    },
                ),
                kind="dependency_needed",
                payload={
                    "assignment": reference.model_dump(),
                    "reason": problem,
                    "bindings": [
                        {"name": binding.name, "reference": binding.output_reference}
                        for binding in definition.input_bindings
                    ],
                },
                recipient_key=controller.assignment_key,
            )
            if selected.state != "waiting":
                updated = present.model_copy(deep=True)
                updated.revision += 1
                updated.actor = controller.pk
                updated.action = None
                updated.reason = "Waiting for accepted inputs"
                next(
                    item for item in updated.assignments if item.key == selected.key
                ).state = "waiting"
                plans.retain_snapshot(
                    controller,
                    present,
                    updated,
                    cause={
                        "schedule": cause,
                        "assignment": reference.model_dump(),
                        "revision": present.revision,
                    },
                )
    return {"admitted": admitted, "waiting": waiting}
