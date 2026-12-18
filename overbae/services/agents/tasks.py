from datetime import timedelta
from uuid import UUID, uuid4

from django.db import transaction
from django.db.models import Max, Q
from django.utils import timezone

from overbae.core.errors import InputValidationError
from overbae.models import (
    AgentAction,
    AgentChat,
    AgentChatMessage,
    AgentEvent,
    AgentObjective,
    AgentRun,
    AgentTask,
    AgentWake,
    ManagedAgent,
    Project,
    ProjectMembership,
)
from overbae.services import context_graph
from overbae.services.agents import activity, findings, objectives

TERMINAL = frozenset({"succeeded", "failed", "cancelled"})
STOPPED = TERMINAL | {"blocked"}
LEAD_INSTRUCTIONS = (
    "You are Overmind. Handle straightforward work directly, including tools available through search_tools. "
    "Use your own tools for a single workflow, including dependent steps across multiple specialties. "
    "Batch independent lookups directly. Delegate substantial independent workstreams that benefit from "
    "isolated reasoning or would flood your context. Each child starts fresh. "
    "Pass exact source references and the requested outcome. Resolve dependency_needed by assigning "
    "the prerequisite to an eligible role or using your own tools, then resume the dependent work. "
    "If authority prevents recovery, report the unresolved work and its cause. "
    "Use train_model for training and benchmark_checkpoint for checkpoint comparisons. "
    "Never substitute workspace fitting or scoring for platform runs. "
    "For a proposal, return the pinned plan only. For a launch, report the verified job state. "
    "Completed training requires the retained checkpoint. Answer inspections without starting compute."
)


def authorize(owner):
    if not ProjectMembership.objects.filter(
        project_id=owner.project_id,
        user_id=owner.created_by_id,
        project__is_active=True,
        user__is_active=True,
    ).exists():
        raise InputValidationError("Project access is no longer available")


def next_step(task):
    current = AgentRun.objects.filter(task=task).aggregate(highest=Max("step"))["highest"]
    return (current or 0) + 1


def wake(task, key):
    AgentWake.objects.get_or_create(
        task=task, request_key=f"{task.pk}:{context_graph.fingerprint(key)}"
    )
    # Delivery imports the runtime, which invokes this service.
    from overbae.tasks.agents import dispatch

    transaction.on_commit(lambda: dispatch.delay(), robust=True)


def wake_for_request(record):
    key = record.request_key or ""
    if not key.startswith("agent-"):
        return
    try:
        identifier = UUID(key.partition(":")[2])
    except ValueError:
        return
    project_id = record.project_id
    reference = {"request_key": key, "id": str(record.pk)}

    def notify_owner():
        actions = AgentAction.objects.filter(
            Q(pk=identifier) | Q(native_owner_id=identifier),
            run__task__project_id=project_id,
            retained__native_permit__references__contains=[reference],
        )
        for action in actions.values_list("pk", flat=True):
            wake_for_receipt(project_id, action, key)

    # Settlement locks the project. Release the worker's native row locks first.
    transaction.on_commit(notify_owner, robust=True)


def wake_for_receipt(project_id, action, waiting):
    # The registry invokes this task service during native admission.
    from overbae.services.platform_operations import lifecycle

    if action and (
        lifecycle.pending()
        .filter(
            Q(retained__native_migration__disposition__isnull=True)
            | ~Q(retained__native_migration__disposition="unavailable"),
            pk=action,
            run__task__project_id=project_id,
            native_state__isnull=False,
        )
        .update(native_next_attempt_at=timezone.now())
    ):
        # Settlement must run even after the originating workflow has ended.
        from overbae.tasks.agents import dispatch

        transaction.on_commit(lambda: dispatch.delay(native_action=str(action)), robust=True)


@transaction.atomic
def create_chat(project, user, request_key):
    Project.objects.lock(project.pk)
    chat, _ = AgentChat.objects.get_or_create(
        project=project, request_key=request_key, defaults={"created_by": user}
    )
    if chat.created_by_id != user.pk:
        raise InputValidationError("This request key belongs to another chat")
    return chat


@transaction.atomic
def send(chat, *, text, request_key, task_id=None, deliverable=None):
    Project.objects.lock(chat.project_id)
    chat = AgentChat.objects.select_related("project").get(pk=chat.pk)
    authorize(chat)
    text = text.strip()
    if not text or len(text) > 15000:
        raise InputValidationError("Supply a message of at most 15000 characters")
    message = {"text": text, "task": str(task_id) if task_id else None}
    if deliverable is not None:
        message["deliverable"] = deliverable
    identity = context_graph.fingerprint(message)
    previous = chat.messages.filter(request_key=request_key).first()
    if previous:
        if previous.fingerprint != identity:
            raise InputValidationError("This request key belongs to a different message")
        return previous.task
    task = None
    if task_id:
        task = chat.tasks.select_for_update().filter(pk=task_id).first()
        if task is None or task.state in TERMINAL:
            raise InputValidationError("Select an active task in this chat")
    else:
        task = chat.tasks.filter(parent__isnull=True).exclude(state__in=STOPPED).first()
    if task is None:
        task = admit(
            chat.project,
            chat.created_by,
            source="chat",
            event_key=f"{chat.pk}:{request_key}",
            objective=text,
            payload={"text": text},
            chat=chat,
            deliverable=deliverable or "answer",
        )
    else:
        if deliverable is not None and deliverable != task.grant["deliverable"]:
            raise InputValidationError("A follow-up cannot change the active task's deliverable")
        if task.state == "blocked":
            raise InputValidationError("This task needs recovery before it can accept more work")
        task.invocations.filter(state="proposed").update(state="superseded")
        task.version += 1
        task.state = "queued"
        task.save(update_fields=["version", "state"])
    AgentChatMessage.objects.create(
        chat=chat,
        task=task,
        request_key=request_key,
        fingerprint=identity,
        role="user",
        text=text,
    )
    if chat.title == "New chat":
        chat.title = text[:100]
        chat.save(update_fields=["title"])
    wake(task, f"message:{request_key}")
    return task


def ancestors(task):
    visited = set()
    while task:
        if task.pk in visited:
            raise InputValidationError("Task ancestry is invalid")
        visited.add(task.pk)
        yield task
        task = AgentTask.objects.filter(pk=task.parent_id).first() if task.parent_id else None


def delegation_targets(task):
    from overbae.services.agents import plans  # Plan admission creates tasks.

    current = plans.snapshot(task)
    bots = ManagedAgent.objects.filter(project_id=task.project_id, enabled=True)
    if "delegate" not in task.grant.get("families", []):
        return bots.none()
    try:
        controlled = plans.controlled_keys(task, plan=current)
        own = plans.current_assignment(task, plan=current)
    except InputValidationError:
        return bots.none()
    if (
        not own
        and not AgentObjective.objects.filter(
            pk=task.objective_record_id, active_episode=task
        ).exists()
    ):
        return bots.none()
    if not remaining_children(task):
        bots = bots.filter(
            pk__in=[item.agent_id for item in current.assignments if item.key in controlled]
        )
    return bots


def remaining_children(task):
    from overbae.services.agents import plans  # Plan admission creates tasks.

    objective = task.objective_record
    current = plans.snapshot(task)
    available = objective.grant.get("max_children", 0) - len(current.assignments)
    if task.assignment_key:
        own = plans.current_assignment(task, plan=current)
        descendants = plans.branch_keys(current, {own.key}) - {own.key}
        available = min(available, own.scope.max_children - len(descendants))
    else:
        available = min(available, task.grant.get("max_children", 0) - len(current.assignments))
    return max(0, available)


def require_active(task):
    objectives.require_task(task)


def retained_handoffs():
    return Q(state="succeeded") | Q(
        state="failed",
        result__reason__in=["unmet_prerequisite", "handoff_limit", "no_new_evidence"],
    )


def admit_assignment(controller, reference, *, expected_plan, source_events=()):
    from overbae.services.agents import scheduling  # Scheduling calls task admission.
    from overbae.services.platform_operations.contracts import Caller

    with transaction.atomic():
        objective, current, definition, previous, _ = assignment_admission(
            controller, reference, expected_plan=expected_plan
        )
        if previous:
            return previous
        retained = []
        for event in source_events:
            saved = objective.events.filter(pk=event.pk, kind="acceptance_recorded").first()
            if saved is None:
                raise InputValidationError("The prerequisite evidence is unavailable")
            retained.append(saved)
        if retained and all(event.payload["result"]["status"] == "accepted" for event in retained):
            scheduling.bind_inputs(controller, definition, retained)
    caller = Caller(controller.project, controller.event.created_at, task=controller)
    source_outputs = scheduling.pinned_outputs(caller, definition)
    attempt = uuid4()
    observed = [
        findings.resolve_acceptance(
            caller,
            findings.AcceptanceRequest.model_validate(event.payload["request"]).model_copy(
                update={"cause": f"admission:{attempt}:{event.pk}"}
            ),
        )
        for event in retained
    ]
    return _admit_assignment(
        controller,
        reference,
        expected_plan=expected_plan,
        source_events=observed,
        source_outputs=source_outputs,
    )


def assignment_admission(controller, reference, *, expected_plan):
    from overbae.services.agents import budgets, plans  # Plan changes call admission.

    Project.objects.lock(controller.project_id)
    objective = objectives.require_task(controller)
    current = plans.snapshot(controller)
    definition = plans.assignment_at(controller, reference, plan=current)
    if definition not in current.assignments:
        raise InputValidationError("Only the current assignment revision can be admitted")
    if definition.key not in plans.controlled_keys(controller, plan=current):
        raise InputValidationError("This task cannot admit the assignment")
    if definition.state in {"cancelled", "superseded", "unmet"}:
        raise InputValidationError("This assignment no longer permits admission")
    previous = objective.tasks.filter(
        assignment_key=definition.key, assignment_revision=definition.revision
    ).first()
    if previous:
        if definition.task_id != previous.pk:
            raise InputValidationError("The assignment lost its retained task binding")
        return objective, current, definition, previous, None
    if current.revision != expected_plan:
        raise InputValidationError("The shared plan changed before assignment admission")
    plans.validate_assignment(controller, definition, current, objective)
    parent = controller
    if definition.parent_assignment:
        owner = next(
            item for item in current.assignments if item.key == definition.parent_assignment.key
        )
        if owner.task_id:
            parent = objective.tasks.get(pk=owner.task_id)
    if budgets.remaining(controller, admitting=definition.key) == 0:
        raise InputValidationError("The assignment has no remaining decision allowance")
    return objective, current, definition, None, parent


@transaction.atomic
def _admit_assignment(controller, reference, *, expected_plan, source_events, source_outputs):
    from overbae.services.agents import (
        plans,
        receipts,
        scheduling,
    )  # Scheduling calls task admission.

    objective, current, definition, previous, parent = assignment_admission(
        controller, reference, expected_plan=expected_plan
    )
    if previous:
        return previous
    if definition.prerequisites and not source_events:
        raise InputValidationError("The assignment requires accepted prerequisites")
    exact_events = []
    required = plans.prerequisites(current, definition)
    shared = set(definition.scope.receipt_bindings)
    selections = {}
    for identifier, pins in source_outputs.items():
        receipts.reachable(controller, identifier)
        shared.add(identifier)
        selections[identifier] = set(pins)
    for supplied in source_events:
        event = objective.events.get(pk=supplied.pk, payload=supplied.payload)
        if event.objective_record_id != objective.pk or event.kind != "acceptance_recorded":
            raise InputValidationError("The assignment input belongs to another objective")
        request = findings.AcceptanceRequest.model_validate(event.payload["request"])
        result = findings.AcceptanceResult.model_validate(event.payload["result"])
        if result.status != "accepted":
            raise InputValidationError(
                f"The assignment input has not been accepted. {result.reasons[0].detail}"
            )
        prerequisite = plans.Prerequisite(
            assignment=plans.AssignmentRef(
                key=request.assignment_key, revision=request.assignment_revision
            )
            if request.assignment_key
            else None,
            obligation=plans.AssignmentRef(
                key=request.obligation_key, revision=request.obligation_revision
            ),
        )
        if prerequisite not in required:
            raise InputValidationError("The evidence is not an assignment prerequisite")
        plans.acceptance_scope(controller, request)
        exact_events.append(prerequisite)
        shared.update(request.actions)
        references = [
            b.output_reference for b in definition.input_bindings if b.prerequisite == prerequisite
        ]
        if references:
            for identifier in request.actions:
                selections.setdefault(identifier, set()).update(references)
    bound_outputs = {}
    for identifier in shared:
        ceiling = receipts.bound_outputs(controller, identifier)
        allowed = (
            None if identifier in definition.scope.receipt_bindings else selections.get(identifier)
        )
        if ceiling is not None:
            if allowed is not None and not allowed.issubset(ceiling):
                raise InputValidationError(
                    "A delegated output is outside the controller's assignment"
                )
            if allowed is None:
                allowed = ceiling
        if allowed is not None:
            bound_outputs[str(identifier)] = sorted(allowed)
    if {item.model_dump_json() for item in exact_events} != {
        item.model_dump_json() for item in required
    }:
        raise InputValidationError("The assignment lacks an exact accepted prerequisite")
    bindings = scheduling.bind_inputs(controller, definition, source_events)
    grant = plans.scope_grant(definition.scope, objective.grant)
    origin = (
        plans.events(controller)
        .filter(
            payload__assignments__contains=[
                {"key": definition.key, "revision": definition.revision}
            ]
        )
        .order_by("pk")
        .values_list("payload__action", flat=True)
        .first()
    )
    if origin:
        grant["assignment_action"] = origin
    grant.update(
        deliverable=objective.grant["deliverable"]
        if objective.grant.get("deliverable") in {"proposal", "launch"}
        and any(
            item.output_kind == objective.grant["deliverable"]
            and plans.AssignmentRef(key=item.key, revision=item.revision)
            in definition.obligation_ids
            for item in current.obligations
        )
        else "answer",
        shared_reads=sorted(str(identifier) for identifier in shared),
        accepted_inputs=bindings or {},
        bound_outputs=bound_outputs,
        input_acceptances=[event.pk for event in source_events],
    )
    child = AgentTask.objects.create(
        project_id=objective.project_id,
        created_by_id=objectives.owner(objective).user_id,
        event_id=controller.event_id,
        chat_id=controller.chat_id,
        agent_id=definition.agent_id,
        parent=parent,
        root_id=objective.active_episode_id or controller.root_id or controller.pk,
        objective_record=objective,
        assignment_key=definition.key,
        assignment_revision=definition.revision,
        request_key=f"assignment:{objective.pk}:{definition.key}:{definition.revision}",
        fingerprint=context_graph.fingerprint(
            definition.model_dump(mode="json", exclude={"task_id", "state"})
        ),
        objective=definition.brief,
        instructions=ManagedAgent.objects.get(
            pk=definition.agent_id, project_id=objective.project_id
        ).goal,
        grant=grant,
        deadline=timezone.now() + timedelta(hours=2),
    )
    updated = current.model_copy(deep=True)
    updated.revision += 1
    updated.actor = controller.pk
    updated.action = None
    updated.reason = "Assignment admitted"
    selected = next(item for item in updated.assignments if item.key == definition.key)
    selected.task_id, selected.state = child.pk, "running"
    plans.retain_snapshot(controller, current, updated, cause=f"assignment:{child.pk}")
    activity.record(child, "admitted", "admitted", source="assignment")
    wake(child, "admitted")
    return child


def publish(task, text, key):
    if task.chat_id is None:
        return
    AgentChatMessage.objects.get_or_create(
        task=task,
        request_key=key,
        defaults={
            "chat_id": task.chat_id,
            "role": "assistant",
            "text": text,
            "fingerprint": context_graph.fingerprint(text),
        },
    )


@transaction.atomic
def cancel(chat, task_id):
    Project.objects.lock(chat.project_id)
    task = chat.tasks.filter(pk=task_id).first()
    if task is None:
        raise InputValidationError("Choose a task in this chat")
    authorize(chat)
    return stop_task(task, actor=chat.created_by)


@transaction.atomic
def stop_task(task, *, actor=None):
    from overbae.services.agents import plans  # Plan cancellation fences native effects.

    Project.objects.lock(task.project_id)
    task.refresh_from_db()
    selected = plans.cancel_task_branch(task, actor=actor)
    for current in AgentTask.objects.filter(pk__in=selected):
        current.decisions.filter(state="pending").update(state="cancelled")
        if current.state == "cancelled":
            objectives.episode_finished(current)
            wake(current, "cancelled")
    task.refresh_from_db()
    return task


def stop_at_limit(root, reason, summary):
    # Outcome verification resolves task-scoped receipts through this module.
    from overbae.services.agents import outcomes, plans

    partial = outcomes.retain_completed_work(
        root, {"completion": "partial", "open_obligations": plans.outstanding(root)}
    )
    objectives.episode_finished(root, outcome="unmet")
    end_episode(root, reason=reason, summary=summary)
    root.refresh_from_db()
    work = AgentAction.objects.filter(
        Q(run__task=root) | Q(run__task__root=root), state="succeeded"
    ).exclude(operation__in=["ask", "wait", "finish", "delegate"])
    root.state = "failed"
    root.result = {
        **root.result,
        **partial,
        "reason": reason,
        "summary": summary,
        "remaining_calls": 0,
        "partial_receipts": [
            str(pk) for pk in work.order_by("created_at").values_list("pk", flat=True)
        ],
        "completed_children": [
            str(pk)
            for pk in root.descendants.filter(state="succeeded").values_list("pk", flat=True)
        ],
    }
    root.save(update_fields=["state", "result"])
    activity.record(root, "finished", f"limit:{reason}", state=root.state, reason=reason)
    publish(root, summary, f"limit:{reason}")


def describe(chat):
    chat.refresh_from_db()
    return {
        "id": chat.pk,
        "project": chat.project_id,
        "title": chat.title,
        "created_at": chat.created_at,
        "messages": [
            dict(
                id=row.pk, task=row.task_id, role=row.role, text=row.text, created_at=row.created_at
            )
            for row in chat.messages.all()
        ],
        "tasks": [
            describe_task(row) for row in chat.tasks.select_related("agent").order_by("created_at")
        ],
    }


def operation_grant(operations):
    if operations is None:
        return None
    from overbae.services import platform_operations  # The registry dispatches task commands.

    if set(operations) - platform_operations.OPERATIONS.keys():
        raise InputValidationError("Choose registered platform operations")
    return sorted(set(operations))


@transaction.atomic
def admit(
    project,
    user,
    *,
    source,
    event_key,
    objective,
    payload,
    agent=None,
    chat=None,
    approved_plans=None,
    deliverable="answer",
    operations=None,
    limits=None,
    prior_protocol=None,
    objective_id=None,
    sources=(),
):
    Project.objects.lock(project.pk)
    if not objective.strip() or len(objective) > 15000:
        raise InputValidationError("Supply a task objective")
    if not ProjectMembership.objects.filter(
        project=project, user=user, project__is_active=True, user__is_active=True
    ).exists():
        raise InputValidationError("Project access is no longer available")
    if agent and (agent.project_id != project.pk or not agent.enabled):
        raise InputValidationError("Choose a bot in this project")
    if prior_protocol and deliverable != "product_verdict":
        raise InputValidationError("A prior protocol requires a historical product verdict request")
    operations = operation_grant(operations)
    identity = context_graph.fingerprint(
        {
            "payload": payload,
            "objective": objective,
            "agent": str(agent.pk) if agent else None,
            "actor": str(user.pk),
            **({"objective_id": str(objective_id)} if objective_id else {}),
            **({"sources": list(sources)} if sources else {}),
            **({"limits": limits} if limits else {}),
            **({"operations": operations} if operations is not None else {}),
            **({"deliverable": deliverable} if deliverable != "answer" else {}),
            **({"prior_protocol": prior_protocol} if prior_protocol else {}),
            **({"approved_plans": approved_plans} if approved_plans else {}),
        }
    )
    event, created = AgentEvent.objects.get_or_create(
        project=project,
        source=source,
        source_id=event_key,
        defaults={"created_by": user, "payload": payload, "fingerprint": identity},
    )
    if not created and event.fingerprint != identity:
        raise InputValidationError("This event identity has a different payload")
    if objective_id:
        target = AgentObjective.objects.filter(pk=objective_id, project=project).first()
        if target is None:
            raise InputValidationError("Choose an objective in this project")
        if (
            limits is not None
            or sources
            or operations is not None
            or approved_plans
            or prior_protocol
            or deliverable != "answer"
        ):
            raise InputValidationError("An objective input retains its existing execution grant")
        received = objectives.record_input(
            target,
            task=target.origin_task,
            key=f"event:{event.pk}",
            kind="input_received",
            payload={"event": str(event.pk), "source": source, "text": objective, "data": payload},
        )
        return objectives.admit_episode(target, input_event=received)
    task = objectives.admit_origin(
        project,
        user,
        event,
        goal=objective,
        agent=agent,
        chat=chat,
        instructions=agent.goal if agent else LEAD_INSTRUCTIONS,
        sources=sources,
        grant={
            "families": ["read", "delegate"],
            "deliverable": deliverable,
            **({"operations": operations} if operations is not None else {}),
            **({"prior_protocol": prior_protocol} if prior_protocol else {}),
            **(limits or {}),
            "max_children": 6,
            "approved_plans": approved_plans or [],
        },
    )
    activity.record(task, "admitted", "admitted", source=source)
    received = objectives.record_input(
        task.objective_record,
        task=task,
        key=f"event:{event.pk}",
        kind="input_received",
        payload={"event": str(event.pk), "source": source, "text": objective, "data": payload},
    )
    objectives.admit_episode(task.objective_record, input_event=received)
    return task


def describe_task(task):
    from overbae.services.agents import (
        outcomes,
        receipts,  # Receipt access checks task authority.
        tracing,
    )

    finding = (
        outcomes.retain_completed_work(task, task.result)
        if task.state == "blocked"
        else task.result
    )
    result = dict(receipts.current_finding(task, finding))
    limited = result.get("reason") in {"step_limit", "deadline"}
    if not task.parent_id and (limited or task.state == "failed"):
        from overbae.services.agents.runtime import (
            predecessor_result,
        )  # The runtime claims tasks through this service.

        children = task.children.exclude(state="cancelled").order_by("created_at")
        if not limited:
            children = children.filter(
                state="failed",
                result__reason__in=("unmet_prerequisite", "handoff_limit", "no_new_evidence"),
            )
        for child in children:
            handoff = predecessor_result(child, task, cited_only=not limited)
            if limited or handoff.get("produced") or handoff.get("sources"):
                result.setdefault("child_results", []).append(
                    {"id": str(child.pk), "state": child.state, "result": handoff}
                )
    if not task.parent_id and task.state not in TERMINAL:
        blockers = []
        for descendant in task.descendants.filter(state="blocked"):
            blockers.append(
                {
                    "task": str(descendant.pk),
                    "reason": descendant.result.get("reason"),
                    "recovery": "recover",
                    "partial_receipts": [
                        str(pk)
                        for pk in descendant.runs.filter(action__state="succeeded").values_list(
                            "action__pk", flat=True
                        )
                    ],
                }
            )
        if blockers:
            result["blockers"] = blockers
            result["completed_children"] = [
                str(pk)
                for pk in task.descendants.filter(state="succeeded").values_list("pk", flat=True)
            ]
    from overbae.services.agents import budgets  # Budget accounting imports task authority.

    if not task.parent_id:
        result["usage"] = budgets.report(task)
    else:
        result["usage"] = {
            "call_budget_consumed": budgets.assignment_calls(task, task.assignment_key),
            "decision_attempts": task.steps,
        }
    if task.assignment_key:
        result["assignment"] = {"key": task.assignment_key, "revision": task.assignment_revision}
    if task.state == "waiting":
        from overbae.services.platform_operations import lifecycle  # Lifecycle imports tasks.

        result["pending_operations"] = list(
            lifecycle.pending()
            .filter(run__task=task)
            .values_list("operation", flat=True)
            .distinct()
        )
    actions = [
        dict(
            id=a.pk,
            span_id=tracing.span_id("tool", a.pk),
            operation=a.operation,
            state=a.state,
            result=receipts.task_result(a, task),
            created_at=a.created_at,
        )
        for a in task.runs.filter(action__isnull=False)
        .select_related("action")
        .order_by("-step")[:50]
        for a in [a.action]
    ][::-1]
    limits = {
        key: task.grant[key]
        for key in ("max_steps", "max_spend_usd", "max_decision_spend_usd", "max_concurrent")
        if key in task.grant
    }
    if "decision_allowance" in task.grant:
        allowance = task.grant["decision_allowance"]
        limits["max_steps"] = min(allowance, limits.get("max_steps") or allowance)
    if cells := receipts.display_cells(task, actions):
        result["data_cells"] = cells
    return dict(
        id=task.pk,
        trace_id=(task.root_id or task.pk).hex,
        decision_state=(
            task.runs.order_by("-step").values_list("state", flat=True).first()
            if task.state == "running"
            else None
        ),
        project=task.project_id,
        parent=task.parent_id,
        agent=task.agent_id,
        name=task.agent.name if task.agent_id else "Overmind",
        objective=task.objective,
        state=task.state,
        limits=limits,
        result=result,
        created_at=task.created_at,
        decisions=[
            dict(
                id=d.pk,
                kind=d.kind,
                version=d.version,
                state=d.state,
                action=d.action_id,
                questions=d.questions,
                answer=d.answer,
            )
            for d in task.decisions.all()
        ],
        activity=[
            dict(
                id=e.pk,
                kind=e.kind,
                payload={k: v for k, v in e.payload.items() if k != "steps"}
                if e.kind == "plan_updated"
                else e.payload,
                created_at=e.created_at,
            )
            for e in task.activity.order_by("-id")[:100]
        ][::-1],
        actions=actions,
    )


def submit_request(
    project,
    user,
    *,
    text,
    request_key,
    deliverable="answer",
    operations=None,
    limits=None,
    prior_protocol=None,
    objective_id=None,
    sources=(),
):
    if not request_key or len(request_key) > 128:
        raise InputValidationError("Supply a task request key")
    return admit(
        project,
        user,
        source="request",
        deliverable=deliverable,
        operations=operations,
        limits=limits,
        prior_protocol=prior_protocol,
        objective_id=objective_id,
        sources=sources,
        event_key=request_key,
        objective=text,
        payload={"text": text},
    )


def submit(agent, user, *, text, request_key, limits=None):
    if not request_key or len(request_key) > 128:
        raise InputValidationError("Supply a task request key")
    return admit(
        agent.project,
        user,
        agent=agent,
        source="direct",
        limits=limits,
        event_key=f"{agent.pk}:{request_key}",
        objective=text,
        payload={"text": text},
    )


def recover(task, *, retry_model=False):
    # Recovery inspects provider acknowledgements outside project transactions.
    from overbae.services.agents import reconciliation

    objectives.owner(task.objective_record)
    reconciliation.inspect(task)
    return task


@transaction.atomic
def end_episode(task, *, reason, summary):
    from overbae.services.agents import context  # Context readback uses task authority.

    Project.objects.lock(task.project_id)
    task.refresh_from_db()
    if task.state in TERMINAL:
        return
    task.state = "failed"
    task.version += 1
    task.completed_at = timezone.now()
    task.result = {
        **task.result,
        "reason": reason,
        "completion": "partial",
        "summary": summary,
        "continuation": context.checkpoint(task),
    }
    task.save(update_fields=["state", "version", "completed_at", "result"])
    activity.record(task, "finished", f"episode-ended:{reason}", reason=reason)
    objectives.episode_finished(task)
    from overbae.services.agents import coordination  # Coordination uses task admission.

    coordination.assignment_interrupted(task, cause=f"episode-ended:{task.pk}")


def expire_episode(task):
    end_episode(task, reason="deadline", summary="The decision episode reached its deadline.")
