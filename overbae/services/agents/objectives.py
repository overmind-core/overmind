from datetime import timedelta

from django.db import transaction
from django.db.models import BigIntegerField, Exists, OuterRef, Q
from django.db.models.functions import Cast
from django.utils import timezone
from pydantic import ValidationError

from overbae.core.errors import InputValidationError
from overbae.models import (
    AgentAction,
    AgentObjective,
    AgentRun,
    AgentSubscription,
    AgentTask,
    AgentTaskEvent,
    ManagedAgent,
    Project,
    ProjectMembership,
)
from overbae.services import context_graph
from overbae.services.agents import activity
from overbae.services.agents.contracts import ObjectiveGrant, SourceBindings, WaitConditions

TERMINAL = {"completed", "cancelled"}


def owner(objective):
    membership = (
        ProjectMembership.objects.select_related("user", "project")
        .filter(
            pk=objective.owner_membership_id,
            project_id=objective.project_id,
            project__is_active=True,
            user__is_active=True,
        )
        .first()
    )
    if membership is None:
        raise InputValidationError("The objective needs a current project member to take ownership")
    return membership


@transaction.atomic
def require_task(task):
    from overbae.services.agents import plans  # Plans use the objective admission service.

    Project.objects.lock(task.project_id)
    task.refresh_from_db()
    objective = AgentObjective.objects.filter(
        pk=task.objective_record_id, project_id=task.project_id
    ).first()
    if objective is None:
        raise InputValidationError("The task has no retained objective authority")
    owner(objective)
    if objective.state not in {"active", "waiting"}:
        raise InputValidationError("The objective is not active")
    if (
        task.state in {"succeeded", "failed", "cancelled", "blocked"}
        or task.deadline <= timezone.now()
    ):
        raise InputValidationError("This decision episode no longer has execution authority")
    if task.assignment_key is None and objective.active_episode_id != task.pk:
        raise InputValidationError("This task is not the objective's current planning owner")
    if (
        task.agent_id
        and not ManagedAgent.objects.filter(
            pk=task.agent_id, project_id=task.project_id, enabled=True
        ).exists()
    ):
        raise InputValidationError("The assigned agent is no longer enabled")
    allowed = objective.grant.get("operations")
    if allowed is not None and (
        task.grant.get("operations") is None or set(task.grant["operations"]) - set(allowed)
    ):
        raise InputValidationError("The assignment scope exceeds current objective authority")
    plans.require_assignment_scope(task, objective)
    return objective


@transaction.atomic
def admit_origin(
    project, user, event, *, goal, grant, agent=None, chat=None, instructions, sources=()
):
    Project.objects.lock(project.pk)
    membership = ProjectMembership.objects.filter(
        project=project, user=user, user__is_active=True, project__is_active=True
    ).first()
    if membership is None or event.project_id != project.pk or event.created_by_id != user.pk:
        raise InputValidationError("Objective ownership must match its initiating project member")
    request_key = f"event:{event.pk}"
    previous = AgentTask.objects.filter(project=project, request_key=request_key).first()
    if previous:
        if previous.objective_record_id is None:
            raise InputValidationError("The retained task has no objective identity")
        return previous
    if not goal.strip() or len(goal) > 15000:
        raise InputValidationError("Supply an objective of at most 15000 characters")
    if agent and agent.project_id != project.pk or chat and chat.project_id != project.pk:
        raise InputValidationError("Choose an agent and source in this project")
    try:
        grant = ObjectiveGrant.model_validate(grant).model_dump(mode="json", exclude_none=True)
        sources = SourceBindings(references=sources).references
    except ValidationError as error:
        raise InputValidationError("The objective execution grant is invalid") from error
    objective = AgentObjective.objects.create(
        project=project,
        created_by=user,
        owner_membership=membership,
        request_key=request_key,
        fingerprint=event.fingerprint,
        goal=goal,
        grant=grant,
        source_bindings=SourceBindings().model_dump(),
        wait_conditions=WaitConditions().model_dump(exclude_none=True),
    )
    task = AgentTask.objects.create(
        project=project,
        created_by=user,
        event=event,
        agent=agent,
        chat=chat,
        objective_record=objective,
        request_key=request_key,
        fingerprint=event.fingerprint,
        objective=goal,
        instructions=instructions,
        grant=grant,
        deadline=timezone.now() + timedelta(hours=2),
    )
    objective.origin_task = objective.active_episode = task
    objective.save(update_fields=["origin_task", "active_episode", "updated_at"])
    if sources:
        from overbae.services.agents import context  # Context readers validate admitted sources.
        from overbae.services.platform_operations.contracts import Caller

        objective.source_bindings = {
            "references": context.validated_sources(
                Caller(project, event.created_at, task=task), sources
            )
        }
        objective.save(update_fields=["source_bindings", "updated_at"])
    return task


def input_key(namespace, identity):
    return f"{namespace}:{context_graph.fingerprint(identity)}"


@transaction.atomic
def record_input(objective, *, task, key, kind, payload, recipient_key=None):
    Project.objects.lock(objective.project_id)
    if not key or len(key) > 128 or not kind or len(kind) > 32:
        raise InputValidationError("Supply a bounded objective input identity")
    if task.project_id != objective.project_id or task.objective_record_id != objective.pk:
        raise InputValidationError("An input must belong to its task's objective")
    identity = context_graph.fingerprint(
        {"kind": kind, "payload": payload, "recipient": recipient_key}
    )
    previous = objective.events.filter(objective_key=key).first()
    if previous:
        if previous.payload.get("fingerprint") != identity:
            raise InputValidationError("This objective input key has different content")
        return previous
    return AgentTaskEvent.objects.create(
        objective_record=objective,
        task=task,
        key=key,
        objective_key=key,
        recipient_key=recipient_key,
        kind=kind,
        payload={"input": payload, "fingerprint": identity},
    )


def addressed_inputs(task):
    query = AgentTaskEvent.objects.filter(
        objective_record_id=task.objective_record_id, recipient_key=task.assignment_key
    ).select_related("task")
    if task.assignment_key:
        query = query.filter(
            Q(payload__input__recipient__revision__isnull=True)
            | Q(payload__input__recipient__revision=task.assignment_revision)
        )
    return query


def pending_inputs(task):
    handled = (
        AgentTaskEvent.objects.filter(
            objective_record_id=task.objective_record_id,
            recipient_key=task.assignment_key,
            kind="input_handled",
        )
        .annotate(source=Cast("payload__input__event", BigIntegerField()))
        .filter(source=OuterRef("pk"))
    )
    return (
        addressed_inputs(task)
        .filter(
            ~Exists(handled),
            kind__in=[
                "input_received",
                "native_settled",
                "feedback_received",
                "objective_resumed",
                "objective_taken_over",
                "dependency_needed",
            ],
        )
        .order_by("id")
    )


def latest_direction(task):
    from overbae.services.agents import receipts  # Receipt access uses objective authority.

    events = addressed_inputs(task)
    if task.assignment_key:
        events = events.filter(kind="feedback_received", task_id=task.parent_id)
    else:
        events = events.filter(kind="input_received")
    latest = events.order_by("-pk").first()
    if not latest:
        return None
    data = receipts.feedback_projection(task, latest)
    message = data.get("summary") if task.assignment_key else data.get("text")
    if not message or data.get("unavailable") or message == task.objective:
        return None
    return {
        "event": latest.pk,
        "source": "parent" if task.assignment_key else "user",
        "text": message,
    }


def offered_inputs(task, *, limit=20):
    from overbae.services.agents import receipts  # Receipt access uses objective authority.

    page = list(pending_inputs(task)[: limit + 1])
    offered = page[:limit]
    return {
        "offered_ids": [item.pk for item in offered],
        "high_water": max((item.pk for item in offered), default=0),
        "has_more": len(page) > limit,
        "items": [
            {"id": item.pk, "kind": item.kind, "input": receipts.feedback_projection(task, item)}
            for item in offered
        ],
    }


def validate_acknowledgement(action, identifiers):
    task = action.run.task
    objective = require_task(task)
    if action.run.packet.get("version") != task.version:
        raise InputValidationError("The action no longer owns its input acknowledgement")
    offered = action.run.packet.get("context", {}).get("inputs", {})
    if len(set(identifiers)) != len(identifiers) or not set(identifiers).issubset(
        offered.get("delivered_ids", [])
    ):
        raise InputValidationError(
            "Acknowledge only distinct inputs offered and delivered to this decision. Read missing inputs with inspect_task_context, section inputs and input_id"
        )
    events = list(objective.events.filter(pk__in=identifiers, recipient_key=task.assignment_key))
    if len(events) != len(identifiers) or any(
        event.pk > offered.get("high_water", 0) for event in events
    ):
        raise InputValidationError("The offered input does not belong to this recipient")
    return objective, events


@transaction.atomic
def acknowledge_inputs(action, identifiers):
    Project.objects.lock(action.run.task.project_id)
    action.refresh_from_db()
    if action.state != "succeeded" or action.run.state not in {"answered", "accepted"}:
        raise InputValidationError("Only an applied action can acknowledge objective inputs")
    objective, events = validate_acknowledgement(action, identifiers)
    task = action.run.task
    for event in events:
        key = input_key("handled", {"event": event.pk, "recipient": task.assignment_key})
        if objective.events.filter(objective_key=key).exists():
            continue
        record_input(
            objective,
            task=task,
            key=key,
            kind="input_handled",
            recipient_key=task.assignment_key,
            payload={
                "event": event.pk,
                "action": str(action.pk),
                "assignment_revision": task.assignment_revision,
            },
        )


def revoke(objective, *, reason, source, **details):
    now = timezone.now()
    AgentRun.objects.filter(
        task__objective_record=objective,
        state__in=["prepared", "calling", "answered", "invalid_response"],
    ).filter(
        Q(action__isnull=True) | Q(action__state="prepared", action__native_state__isnull=True)
    ).update(state="superseded", recovery_after=now)
    AgentAction.objects.filter(
        run__task__objective_record=objective,
        state="prepared",
        native_state__isnull=True,
    ).update(
        state="failed", result={"state": "not_authorized", "error": "Objective authority revoked"}
    )
    activity.cancel_tasks(
        objective.tasks.all(),
        reason=reason,
        source=source,
        authority_revision=objective.authority_revision,
        **details,
    )
    AgentAction.objects.filter(
        run__task__objective_record=objective,
        native_owner__isnull=True,
        retained__native_permit__ownership="owner",
        native_state__in=["prepared", "submission_unknown", "running"],
    ).update(native_state="cancel_requested", native_next_attempt_at=now)


def pause_lost_owner(objective):
    try:
        owner(objective)
    except InputValidationError:
        if objective.state not in TERMINAL | {"paused"}:
            waiting_task = objective.active_episode_id or objective.wait_conditions.get("task")
            objective.state = "paused"
            objective.authority_revision += 1
            objective.active_episode = None
            objective.wait_conditions = {
                "reason": "owner_access_lost",
                **({"task": str(waiting_task)} if waiting_task else {}),
            }
            revoke(
                objective,
                reason="The objective owner lost project access",
                source="owner_access_lost",
            )
            objective.save(
                update_fields=[
                    "state",
                    "authority_revision",
                    "active_episode",
                    "wait_conditions",
                    "updated_at",
                ]
            )
        return True
    return False


def pause_unowned():
    identifiers = (
        AgentObjective.objects.filter(state__in=["active", "waiting"])
        .filter(
            Q(owner_membership__isnull=True)
            | Q(owner_membership__user__is_active=False)
            | Q(project__is_active=False)
        )
        .values_list("pk", "project_id")
    )
    for identifier, project_id in identifiers.iterator(chunk_size=100):
        with transaction.atomic():
            Project.objects.lock(project_id)
            pause_lost_owner(AgentObjective.objects.get(pk=identifier))


@transaction.atomic
def admit_episode(objective, *, input_event):
    # Task admission imports objective authority.
    from overbae.services.agents import activity, context, tasks

    Project.objects.lock(objective.project_id)
    objective.refresh_from_db()
    if input_event.objective_record_id != objective.pk:
        raise InputValidationError("Choose an input from this objective")
    routed = objective.events.filter(objective_key=input_key("route", input_event.pk)).first()
    if routed:
        return objective.tasks.get(pk=routed.payload["input"]["task"])
    if input_event.payload.get("input", {}).get("historical"):
        return None
    if pause_lost_owner(objective) or objective.state in TERMINAL | {"paused"}:
        return None
    current = objective.active_episode
    if current and (
        current.project_id != objective.project_id
        or current.objective_record_id != objective.pk
        or current.assignment_key is not None
    ):
        raise InputValidationError("The retained planning owner does not belong to this objective")
    if current and current.state == "blocked":
        return None
    if (
        current
        and current.state not in {"succeeded", "failed", "cancelled"}
        and current.deadline > timezone.now()
    ):
        record_input(
            objective,
            task=current,
            key=input_key("route", input_event.pk),
            kind="input_routed",
            payload={"event": input_event.pk, "task": str(current.pk)},
        )
        tasks.wake(current, f"input:{input_event.pk}")
        return current
    if current and current.state not in {"succeeded", "failed", "cancelled"}:
        current.state = "failed"
        current.version += 1
        current.completed_at = timezone.now()
        current.result = {
            **current.result,
            "reason": "deadline",
            "completion": "partial",
            "continuation": context.checkpoint(current),
        }
        current.save(update_fields=["state", "version", "completed_at", "result"])
        activity.record(current, "finished", "episode-expired", reason="deadline")
    origin = objective.origin_task
    membership = owner(objective)
    task = AgentTask.objects.create(
        project_id=objective.project_id,
        created_by_id=membership.user_id,
        event_id=origin.event_id,
        chat_id=origin.chat_id,
        agent_id=origin.agent_id,
        objective_record=objective,
        request_key=f"episode:{objective.pk}:{input_event.pk}",
        fingerprint=context_graph.fingerprint(
            {
                "objective": str(objective.pk),
                "input": input_event.pk,
                "authority": objective.authority_revision,
            }
        ),
        objective=objective.goal,
        instructions=origin.instructions,
        grant=objective.grant,
        deadline=timezone.now() + timedelta(hours=2),
    )
    objective.active_episode = task
    objective.state = "active"
    objective.wait_conditions = {}
    objective.save(update_fields=["active_episode", "state", "wait_conditions", "updated_at"])
    activity.record(task, "admitted", "admitted", source="objective", input_event=input_event.pk)
    record_input(
        objective,
        task=task,
        key=input_key("route", input_event.pk),
        kind="input_routed",
        payload={"event": input_event.pk, "task": str(task.pk)},
    )
    tasks.wake(task, "admitted")
    return task


@transaction.atomic
def episode_finished(task, *, outcome=None):
    Project.objects.lock(task.project_id)
    objective = AgentObjective.objects.get(pk=task.objective_record_id, project_id=task.project_id)
    if objective.active_episode_id != task.pk:
        return
    objective.active_episode = None
    fields = ["active_episode", "updated_at"]
    if objective.state not in TERMINAL | {"paused"}:
        if outcome is not None:
            if outcome not in {"achieved", "unmet"}:
                raise InputValidationError("Choose an achieved or unmet objective outcome")
            objective.state, objective.outcome, objective.completed_at = (
                "completed",
                outcome,
                timezone.now(),
            )
            fields += ["state", "outcome", "completed_at"]
        else:
            objective.state = "waiting"
            fields += ["state"]
    objective.save(update_fields=fields)


def describe(objective):
    return {
        "id": str(objective.pk),
        "project": str(objective.project_id),
        "goal": objective.goal,
        "state": objective.state,
        "outcome": objective.outcome,
        "authority_revision": objective.authority_revision,
        "plan_revision": objective.plan_revision,
        "origin_task": str(objective.origin_task_id) if objective.origin_task_id else None,
        "active_episode": str(objective.active_episode_id) if objective.active_episode_id else None,
        "created_at": objective.created_at.isoformat(),
        "completed_at": objective.completed_at.isoformat() if objective.completed_at else None,
    }


@transaction.atomic
def control(project, actor, objective_id, operation, expected_revision, request_key):
    Project.objects.lock(project.pk)
    membership = (
        ProjectMembership.objects.select_related("user")
        .filter(project=project, user=actor, project__is_active=True, user__is_active=True)
        .first()
    )
    objective = (
        AgentObjective.objects.select_related("origin_task", "active_episode")
        .filter(project=project, pk=objective_id)
        .first()
    )
    if membership is None or objective is None:
        raise InputValidationError("Choose an objective in your current project")
    if (
        not request_key
        or len(request_key) > 128
        or type(expected_revision) is not int
        or expected_revision < 1
        or operation not in {"cancel", "pause", "resume", "take_ownership"}
    ):
        raise InputValidationError("Supply an objective control operation and request key")
    payload = {
        "operation": operation,
        "actor": str(actor.pk),
        "expected_revision": expected_revision,
    }
    key = input_key("control", request_key)
    previous = objective.events.filter(objective_key=key).first()
    if previous:
        if previous.payload["input"] != payload:
            raise InputValidationError("This control request key has different arguments")
        return previous.payload["receipt"]
    if objective.authority_revision != expected_revision:
        raise InputValidationError("The objective authority revision changed")
    if objective.state in TERMINAL:
        raise InputValidationError("A terminal objective cannot be resumed or changed")
    if operation == "take_ownership":
        if objective.state != "paused":
            raise InputValidationError("Only a paused objective can change ownership")
        try:
            owner(objective)
        except InputValidationError:
            pass
        else:
            raise InputValidationError("The objective still has an active owner")
        bound = AgentSubscription.objects.filter(objective_record=objective)
        if bound.filter(
            owner_membership__user__is_active=True,
            owner_membership__project__is_active=True,
        ).exists():
            raise InputValidationError("A bound trigger still has an active owner")
        bound.update(owner_membership=membership)
        objective.owner_membership = membership
    elif owner(objective).user_id != actor.pk:
        raise InputValidationError("The current objective owner must control this objective")
    if operation in {"resume", "take_ownership"}:
        if objective.state != "paused":
            raise InputValidationError("Only a paused objective can resume")
        if (
            AgentRun.objects.filter(
                task__objective_record=objective,
                state__in=["prepared", "calling", "answered", "invalid_response"],
                action__isnull=True,
            )
            .filter(
                Q(call_metrics__recovery__resolved__isnull=True)
                | Q(call_metrics__recovery__resolved=False)
            )
            .exists()
        ):
            raise InputValidationError(
                "Reconcile the retained decision before resuming this objective"
            )
        revoke(
            objective,
            reason=f"Objective {operation}",
            source="objective_control",
            **payload,
            request_key=request_key,
        )
        objective.state = "waiting"
    else:
        if operation == "pause" and objective.state == "paused":
            raise InputValidationError("The objective is already paused")
        objective.state = "cancelled" if operation == "cancel" else "paused"
        objective.active_episode = None
        objective.completed_at = timezone.now() if operation == "cancel" else None
        revoke(
            objective,
            reason=f"Objective {operation}",
            source="objective_control",
            **payload,
            request_key=request_key,
        )
    objective.authority_revision += 1
    objective.save(
        update_fields=[
            "owner_membership",
            "state",
            "active_episode",
            "completed_at",
            "authority_revision",
            "updated_at",
        ]
    )
    event = record_input(
        objective,
        task=objective.origin_task,
        key=key,
        kind={
            "pause": "objective_paused",
            "cancel": "objective_cancelled",
            "resume": "objective_resumed",
            "take_ownership": "objective_taken_over",
        }[operation],
        payload=payload,
    )
    task = (
        admit_episode(objective, input_event=event)
        if operation in {"resume", "take_ownership"}
        else None
    )
    receipt = {
        "objective": describe(objective),
        "event": event.pk,
        "task": str(task.pk) if task else None,
    }
    event.payload = {**event.payload, "receipt": receipt}
    event.save(update_fields=["payload"])
    return receipt
