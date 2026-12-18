from contextlib import suppress
from typing import Literal
from uuid import UUID, uuid4

from django.db import transaction
from django.db.models import Q
from pydantic import Field, ValidationError

from agent_runtime.hermes.todo import TodoStore
from overbae.core.errors import InputValidationError, InvalidFieldError
from overbae.models import AgentAction, AgentTask, Project
from overbae.services import context_graph
from overbae.services.agents import findings, objectives, plans, scheduling, tasks
from overbae.services.platform_operations import lifecycle
from overbae.services.platform_operations.contracts import Caller


class Nomination(findings.EvidenceContract):
    obligation: plans.AssignmentRef
    actions: list[UUID] = Field(min_length=1)
    references: list[findings.Reference] = Field(
        default_factory=list,
        description="Exact output references selected from these actions, not input sources. Select each required file explicitly when an action publishes several files.",
    )
    review: findings.ReviewDeclaration | None = None


class Feedback(findings.EvidenceContract):
    recipient: plans.AssignmentRef | None
    outcome: Literal["delivered", "dependency_needed", "premise_invalidated", "execution_failed"]
    obligations: list[plans.AssignmentRef] = Field(default_factory=list)
    actions: list[UUID] = Field(
        default_factory=list,
        description="Share exact action IDs for diagnostics. The recipient can reopen cited reads within its own permissions. Use files to attach retained artifacts. These IDs do not certify an outcome.",
    )
    files: list[findings.Reference] = Field(
        default_factory=list,
        description="Attach exact agent_artifact:UUID files to an active assignment you control. Mentioning a file in text does not transfer access. Use a plan prerequisite for required outputs.",
    )
    limitations: list[str] = Field(default_factory=list)
    required_input: str | None = Field(default=None, max_length=1024)
    retryable: bool | None = None
    acknowledgement: Literal["not_submitted", "unknown", "acknowledged"] | None = None


def joins_children(task):
    return task is not None and (task.chat_id is None or bool(task.assignment_key))


def delivery_instructions(task):
    if joins_children(task):
        return "The runtime joins child results automatically before your next decision."
    return "Continue independent work, then end this turn with a short status. Child results arrive automatically."


def checklist(task):
    store = TodoStore()
    latest = (
        AgentAction.objects.filter(run__task=task, operation="todo_list", state="succeeded")
        .order_by("-run__step")
        .values_list("result", flat=True)
        .first()
    )
    if latest:
        store.restore(latest["todos"], revision=latest["revision"])
    return store


def update_checklist(task, decision):
    store = checklist(task)
    if decision.todos is not None:
        store.write(
            [item.model_dump(exclude_unset=True) for item in decision.todos], decision.merge
        )
    return store.snapshot()


def delegate(action, requests):
    from overbae.services import platform_operations  # Registry imports the coordinator.

    task = action.run.task
    current = plans.snapshot(task)
    parent = plans.current_assignment(task, plan=current)
    assignments = []
    obligations = []
    allowed = task.grant.get("operations")
    ceiling = list(platform_operations.OPERATIONS) if allowed is None else allowed
    boundary = task.objective_record.grant.get("deliverable")
    for index, request in enumerate(requests):
        key = f"child_{action.pk.hex[:16]}_{index}"
        operation = platform_operations.OPERATIONS.get(request.operation)
        if request.operation and (not operation or request.operation not in ceiling):
            raise InputValidationError("Choose an authorized operation for delegation")
        outcome = request.outcome
        if operation and operation.start_action and boundary in {"proposal", "launch"}:
            outcome = boundary
        if operation and not outcome:
            for kind in ("artifact", "execution", "read"):
                if findings.DEFAULT_VALIDATORS[kind] in operation.acceptance_validators:
                    outcome = kind
                    break
        if outcome and (not operation or outcome == "review"):
            raise InputValidationError("Use revise_plan for review or provide the output operation")
        try:
            if outcome:
                obligations.append(
                    plans.Obligation.model_validate(
                        {
                            "key": key,
                            "description": request.goal[:512],
                            "operation": request.operation,
                            "output_kind": outcome,
                            "validity": "revalidate",
                        }
                    )
                )
            assignments.append(
                plans.AssignmentDefinition(
                    key=key,
                    agent_id=request.agent_id,
                    brief="\n".join(part for part in [request.goal, request.context] if part),
                    parent_assignment=plans.AssignmentRef(key=parent.key, revision=parent.revision)
                    if parent
                    else None,
                    scope=plans.AssignmentScope(
                        operations=ceiling, sources=request.sources, max_children=0
                    ),
                    obligation_ids=[plans.AssignmentRef(key=key, revision=1)] if outcome else [],
                )
            )
        except ValidationError as error:
            raise InputValidationError("Invalid delegated scope or output contract") from error
    updated = plans.update_assignments(
        task,
        expected_revision=current.revision,
        assignments=assignments,
        obligations=obligations,
        reason="Delegate independent work",
        cause=f"action:{action.pk}",
        action=action,
    )
    return {
        "revision": updated.revision,
        "assignments": [item.key for item in assignments],
        "status": "dispatched",
        "delivery": delivery_instructions(task),
    }


def required_obligations(task, plan):
    assignment = plans.current_assignment(task, plan=plan)
    selected = {
        item.key
        for item in plan.obligations
        if item.required
        and (
            assignment is None
            or plans.AssignmentRef(key=item.key, revision=item.revision)
            in assignment.obligation_ids
        )
    }
    if assignment is None:
        selected.update(
            item.required_review.key
            for item in plan.obligations
            if item.key in selected and item.required_review
        )
    return [item for item in plan.obligations if item.key in selected]


def target(plan, obligation):
    reference = plans.AssignmentRef(key=obligation.key, revision=obligation.revision)
    owner = plans.obligation_owner(plan, reference)
    return plans.Prerequisite(
        assignment=plans.AssignmentRef(key=owner.key, revision=owner.revision) if owner else None,
        obligation=reference,
    )


def closeout_fence(task):
    objective = objectives.require_task(task)
    return context_graph.fingerprint(
        {
            "task": str(task.pk),
            "version": task.version,
            "grant": task.grant,
            "objective": str(objective.pk),
            "authority": objective.authority_revision,
            "owner": str(objective.owner_membership_id),
            "objective_grant": objective.grant,
            "sources": objective.source_bindings,
            "plan": plans.snapshot(task).model_dump(mode="json"),
        }
    )


def delivered_attempts(task, operation):
    return AgentAction.objects.filter(
        Q(result__state__isnull=True) | ~Q(result__state="not_authorized"),
        run__task=task,
        operation=operation,
        state="succeeded",
    )


def blocked_attempt(task, obligation):
    if not task.assignment_key or not obligation.operation:
        return None
    latest = (
        AgentAction.objects.filter(run__task=task, operation=obligation.operation)
        .order_by("-run__step")
        .first()
    )
    if not latest or (latest.state != "failed" and latest.result.get("state") != "not_authorized"):
        return None
    if delivered_attempts(task, obligation.operation).exists():
        return None
    return latest


def matching_nomination(task, plan, obligation):
    if not obligation.operation or obligation.output_kind in {"review", "product_verdict"}:
        return None
    ref = target(plan, obligation)
    owner = ref.assignment
    if (task.assignment_key, task.assignment_revision) != (
        owner.key if owner else None,
        owner.revision if owner else None,
    ):
        return None
    candidates = delivered_attempts(task, obligation.operation).filter(
        arguments__validated_parameters__contains=obligation.argument_constraints,
    )
    actions = list(candidates.values_list("pk", flat=True)[:2])
    if len(actions) != 1:
        return None
    return Nomination(obligation=ref.obligation, actions=actions, references=obligation.references)


def validate_outputs(action, nominations, *, closeout=False, infer=False):
    task = action.run.task
    objective = objectives.require_task(task)
    plan = plans.snapshot(task)
    fence = closeout_fence(task)
    caller = Caller(task.project, task.event.created_at, task=task, action=action)
    events = {}
    blocked = {}
    attempt = uuid4()
    if closeout and infer:
        supplied = {item.obligation.key for item in nominations}
        nominations = list(nominations)
        for required in required_obligations(task, plan):
            if required.key in supplied or scheduling.nominated_evidence(
                task, target(plan, required)
            ):
                continue
            if match := matching_nomination(task, plan, required):
                nominations.append(match)
    for nomination in nominations:
        obligation = next(
            (
                item
                for item in plan.obligations
                if (item.key, item.revision)
                == (nomination.obligation.key, nomination.obligation.revision)
            ),
            None,
        )
        if obligation is None or obligation.key in events:
            raise InputValidationError("Nominate each current obligation once")
        if (
            closeout
            and (failed := blocked_attempt(task, obligation))
            and failed.pk in nomination.actions
        ):
            continue
        prerequisite = target(plan, obligation)
        review = nomination.review
        if obligation.output_kind == "review" and review is None:
            if not action.arguments.get("review_coverage"):
                raise InputValidationError(
                    "Review completion requires coverage of the accepted outputs"
                )
            review = findings.ReviewDeclaration(
                reviewer_task=task.pk,
                declaration_action=action.pk,
                coverage=action.arguments.get("review_coverage", []),
            )
        request = findings.AcceptanceRequest(
            objective=objective.pk,
            assignment_key=prerequisite.assignment.key if prerequisite.assignment else None,
            assignment_revision=prerequisite.assignment.revision
            if prerequisite.assignment
            else None,
            obligation_key=obligation.key,
            obligation_revision=obligation.revision,
            validator=obligation.validator,
            validator_parameters=obligation.validator_parameters,
            validity=obligation.validity,
            actions=nomination.actions,
            references=nomination.references,
            review=review,
            cause=f"action:{action.pk}:{attempt}",
        )
        events[obligation.key] = findings.resolve_acceptance(caller, request)
    if closeout:
        for obligation in required_obligations(task, plan):
            if obligation.key in events:
                continue
            previous = scheduling.nominated_evidence(task, target(plan, obligation))
            if previous is None:
                if failed := blocked_attempt(task, obligation):
                    blocked[str(failed.pk)] = obligation.description
                    continue
                raise InputValidationError(f"Obligation {obligation.key} has no nominated evidence")
            request = findings.AcceptanceRequest.model_validate(previous.payload["request"])
            events[obligation.key] = findings.resolve_acceptance(
                caller, request.model_copy(update={"cause": f"closeout:{action.pk}:{attempt}"})
            )
        if closeout_fence(task) != fence:
            raise InputValidationError("The plan or authority changed during closeout")
    return {
        "fence": fence,
        **({"blocked": blocked} if blocked else {}),
        "acceptances": [{"event": event.pk, **event.payload} for event in events.values()],
    }


def verify_closeout(task, validation, *, optional=False):
    if validation is None or validation["fence"] != closeout_fence(task):
        raise InputValidationError("Revalidate outputs against the current plan and authority")
    required = {item.key for item in required_obligations(task, plans.snapshot(task))}
    accepted = {
        item["request"]["obligation_key"]
        for item in validation["acceptances"]
        if item["result"]["status"] == "accepted"
    }
    if optional:
        return bool(required) and required <= accepted
    if required - accepted:
        raise InputValidationError(
            "Completion needs accepted obligations: " + ", ".join(sorted(required - accepted))
        )


def validation_observation(validation):
    return {
        "fence": validation["fence"],
        "acceptances": [
            {
                "obligation": item["request"]["obligation_key"],
                "revision": item["request"]["obligation_revision"],
                "result": {
                    key: item["result"][key]
                    for key in findings.CheckedEvidence.model_fields
                    if key in item["result"]
                },
            }
            for item in validation["acceptances"]
        ],
    }


@transaction.atomic
def route_input(task, event):
    Project.objects.lock(task.project_id)
    objective = task.objective_record
    objective.refresh_from_db()
    if objective.events.filter(
        kind="input_handled",
        recipient_key=event.recipient_key,
        payload__input__event=event.pk,
    ).exists():
        return
    if objective.state not in {"active", "waiting"}:
        return
    if event.recipient_key is None:
        objectives.admit_episode(objective, input_event=event)
        return
    recipient = next(
        (item for item in plans.snapshot(task).assignments if item.key == event.recipient_key), None
    )
    current = (
        AgentTask.objects.filter(pk=recipient.task_id, objective_record=objective).first()
        if recipient and recipient.task_id
        else None
    )
    if current is not None:
        try:
            objectives.require_task(current)
        except InputValidationError:
            pass
        else:
            tasks.wake(current, f"feedback:{event.pk}")
            return
    notice = objectives.record_input(
        objective,
        task=task,
        key=objectives.input_key("feedback_unhandled", event.pk),
        kind="dependency_needed",
        payload={
            "event": event.pk,
            "recipient": event.recipient_key,
            "producer_task": str(task.pk),
            "summary": event.payload["input"]["summary"],
            "required_input": "Continue or reassign the unavailable recipient's work.",
        },
    )
    objectives.admit_episode(objective, input_event=notice)


@transaction.atomic
def assignment_interrupted(task, *, cause):
    if task.assignment_key is None:
        return
    Project.objects.lock(task.project_id)
    key = objectives.input_key("assignment_interrupted", {"task": str(task.pk), "cause": cause})
    event = task.objective_record.events.filter(objective_key=key).first()
    if event is not None:
        route_input(task, event)
        return
    previous = plans.snapshot(task)
    original = None
    with suppress(InputValidationError):
        original = plans.assignment_at(
            task,
            plans.AssignmentRef(key=task.assignment_key, revision=task.assignment_revision),
            plan=previous,
        )
    if original and (original.task_id != task.pk or original.agent_id != task.agent_id):
        original = None
    pending = list(lifecycle.pending().filter(run__task=task).order_by("pk"))
    current = next(
        (item for item in previous.assignments if original and item.key == original.key), None
    )
    if (
        current
        and current.task_id == task.pk
        and current.revision == original.revision
        and current.state not in {"cancelled", "superseded", "delivered"}
    ):
        updated = previous.model_copy(deep=True)
        updated.revision += 1
        updated.actor = task.pk
        updated.action = None
        updated.reason = "Assignment decision episode cannot continue"
        next(item for item in updated.assignments if item.key == original.key).state = (
            "waiting" if pending else "unmet"
        )
        plans.retain_snapshot(task, previous, updated, cause={"interruption": key})
    event = objectives.record_input(
        task.objective_record,
        task=task,
        key=key,
        kind="feedback_received",
        recipient_key=original.parent_assignment.key
        if original and original.parent_assignment
        else None,
        payload={
            "assignment": {"key": task.assignment_key, "revision": task.assignment_revision},
            "assignment_verified": original is not None,
            "producer_task": str(task.pk),
            "outcome": "dependency_needed",
            "reason": task.result.get("reason"),
            "summary": task.result.get("summary", "The assignment cannot make another decision."),
            "required_input": "Resolve the decision failure or continue the assignment.",
            "evidence": task.result.get("evidence", []),
            "acceptances": task.result.get("acceptances", []),
            "pending_native": [
                {"action": str(action.pk), "state": action.native_state} for action in pending
            ],
            "pending_inputs": objectives.offered_inputs(task)["offered_ids"],
        },
    )
    route_input(task, event)


def assignment_finished(task, state, result, cause):
    objective = objectives.require_task(task)
    previous = plans.snapshot(task)
    assignment = plans.current_assignment(task, plan=previous)
    updated = previous.model_copy(deep=True)
    updated.revision += 1
    updated.actor = task.pk
    updated.action = None
    updated.reason = "Assignment returned its result"
    next(item for item in updated.assignments if item.key == assignment.key).state = (
        "delivered" if state == "succeeded" else "unmet"
    )
    plans.retain_snapshot(task, previous, updated, cause={"completion": cause})
    recipient = assignment.parent_assignment
    event = objectives.record_input(
        objective,
        task=task,
        key=objectives.input_key("assignment_result", cause),
        kind="feedback_received",
        recipient_key=recipient.key if recipient else None,
        payload={
            "objective": str(objective.pk),
            "assignment": {"key": assignment.key, "revision": assignment.revision},
            "producer_task": str(task.pk),
            "outcome": "delivered" if state == "succeeded" else "dependency_needed",
            "obligations": [item.model_dump() for item in assignment.obligation_ids],
            "acceptances": result.get("acceptances", []),
            "evidence": result.get("evidence", []),
            "limitations": result.get("limitations", []),
            "summary": result["summary"],
            "unresolved": result.get("unresolved", result.get("missing_inputs", [])),
        },
    )
    route_input(task, event)


@transaction.atomic
def send_feedback(action, feedback, summary):
    from overbae.services.agents import receipts  # Receipt readers import task admission.

    task = action.run.task
    objective = objectives.require_task(task)
    plan = plans.snapshot(task)
    own = plans.current_assignment(task, plan=plan)
    recipient = None
    if feedback.recipient is not None:
        recipient = plans.assignment_at(task, feedback.recipient, plan=plan)
        if recipient not in plan.assignments or recipient.state in {"cancelled", "superseded"}:
            raise InputValidationError("Feedback requires a current recipient")
        allowed = plans.controlled_keys(task, plan=plan)
        if own and own.parent_assignment:
            allowed.add(own.parent_assignment.key)
        if recipient.key not in allowed:
            raise InputValidationError(
                "Send feedback to the lead, your parent or a controlled assignment"
            )
    if not summary.strip():
        raise InvalidFieldError("Describe the handoff outcome", field="text", code="missing")
    if feedback.outcome == "dependency_needed" and not feedback.required_input:
        raise InvalidFieldError(
            "Name the required input", field="feedback.required_input", code="missing"
        )
    if feedback.outcome == "execution_failed" and (
        feedback.retryable is None or feedback.acknowledgement is None
    ):
        raise InvalidFieldError(
            "Report retryability and acknowledgement state",
            field="feedback.retryable"
            if feedback.retryable is None
            else "feedback.acknowledgement",
            code="missing",
        )
    owned = (
        list(own.obligation_ids)
        if own
        else [
            plans.AssignmentRef(key=item.key, revision=item.revision)
            for item in plan.obligations
            if plans.obligation_owner(
                plan, plans.AssignmentRef(key=item.key, revision=item.revision)
            )
            is None
        ]
    )
    if recipient is not None:
        owned.extend(recipient.obligation_ids)
    if any(item not in owned for item in feedback.obligations):
        raise InputValidationError(
            "Feedback must identify your or your recipient's current obligations"
        )
    for identifier in feedback.actions:
        receipts.diagnostic_action(task, identifier)
    attachments = []
    if feedback.files:
        if (
            not recipient
            or recipient.key not in plans.controlled_keys(task, plan=plan)
            or not recipient.task_id
        ):
            raise InputValidationError("Attach files to an active assignment you control")
        receiving_task = AgentTask.objects.get(pk=recipient.task_id, objective_record=objective)
        objectives.require_task(receiving_task)
        attachments = scheduling.file_bindings(
            Caller(task.project, task.event.created_at, task=task), recipient, feedback.files
        )
    event = objectives.record_input(
        objective,
        task=task,
        key=objectives.input_key("feedback", {"action": str(action.pk)}),
        kind="feedback_received",
        recipient_key=recipient.key if recipient else None,
        payload={
            **feedback.model_dump(mode="json", exclude={"files"}),
            **(
                {"attachments": attachments, "receiver_task": str(recipient.task_id)}
                if attachments
                else {}
            ),
            "objective": str(objective.pk),
            "assignment": {"key": own.key, "revision": own.revision} if own else None,
            "producer_task": str(task.pk),
            "summary": summary,
        },
    )
    route_input(task, event)
    return {"event": event.pk, "outcome": feedback.outcome}
