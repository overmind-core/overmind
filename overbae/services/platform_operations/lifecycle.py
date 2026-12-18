import logging
from datetime import timedelta
from uuid import uuid4

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from pydantic import ValidationError

from overbae.core.errors import InputValidationError
from overbae.models import AgentAction, AgentObjective, Project, ProjectMembership
from overbae.services import context_graph
from overbae.services.agents import activity, objectives
from overbae.services.agents.contracts import NativeObservation, NativePermit

logger = logging.getLogger(__name__)
TERMINAL = frozenset({"succeeded", "failed", "cancelled"})


def operation_for(action):
    # Registry modules use the common native lifecycle for worker authority.
    from overbae.services.platform_operations import OPERATIONS

    operation = OPERATIONS.get(action.operation)
    if operation is None:
        raise InputValidationError("The selected operation is no longer available")
    return operation


def source_fingerprint(action):
    return context_graph.fingerprint(
        {
            "plan": action.result["plan"],
            "staged_source": action.result.get("source_fingerprint"),
        }
    )


def unavailable_history(action):
    return action.retained.get("native_migration", {}).get("disposition") == "unavailable"


def reference(kind, record, configuration, *, request_key=None):
    return {
        "kind": kind,
        "id": str(record.pk),
        "request_key": request_key,
        "fingerprint": context_graph.fingerprint(configuration),
    }


def bind(action, *, observer=False):
    operation = operation_for(action)
    task = action.run.task
    objective = task.objective_record
    permit = NativePermit(
        objective=objective.pk,
        assignment_key=task.assignment_key,
        assignment_revision=task.assignment_revision,
        authority_revision=objective.authority_revision,
        initiating_membership=objectives.owner(objective).pk,
        operation=action.operation,
        required_operations=sorted(required_operations(action)),
        ownership="observer" if observer or action.native_owner_id else "owner",
        source_fingerprint=source_fingerprint(action),
        references=operation.native_identity(action),
    ).model_dump(mode="json")
    previous = action.retained.get("native_permit")
    if previous and previous != permit:
        raise InputValidationError("The admitted native identity cannot be replaced")
    if action.native_owner_id:
        owner_action = AgentAction.objects.get(pk=action.native_owner_id)
        owner_permit = NativePermit.model_validate(owner_action.retained["native_permit"])
        if (
            owner_action.native_owner_id is not None
            or owner_permit.ownership != "owner"
            or owner_action.run.task.project_id != task.project_id
            or permit["references"]
            != [item.model_dump(mode="json") for item in owner_permit.references]
        ):
            raise InputValidationError("The observation differs from its canonical native owner")
    action.retained = {
        **action.retained,
        "native_permit": permit,
        "native_observation": {"attachment": "active"},
    }
    action.save(update_fields=["retained", "native_owner"])


def required_operations(action):
    operation = operation_for(action)
    return {action.operation, *operation.dependencies(action)}


def require_grants(task, objective, required):
    for grant in (objective.grant, task.grant):
        if grant.get("operations") is not None and (
            missing := required.difference(grant["operations"])
        ):
            raise InputValidationError(
                "Missing native operation permissions: " + ", ".join(sorted(missing))
            )


@transaction.atomic
def capture_dispatch(action):
    from overbae.services.agents import (  # Admission calls native lifecycle.
        decision_contracts,
        plans,
        tasks,
    )
    from overbae.services.platform_operations.contracts import Caller

    task = action.run.task
    Project.objects.lock(task.project_id)
    task.refresh_from_db()
    tasks.require_active(task)
    objective = objectives.require_task(task)
    if task.version != action.run.packet["version"]:
        raise InputValidationError("The assignment changed before dispatch")
    starts_work = (
        action.operation not in decision_contracts.COORDINATION_FIELDS
        or action.operation in {"delegate_task", "revise_plan", "continue_assignment"}
    )
    if starts_work and action.run.packet.get("assignment_contract") != plans.execution_fingerprint(
        task
    ):
        raise InputValidationError("The assignment contract changed before dispatch")
    contract = action.run.packet.get("decision_contract")
    decision_contracts.require_contract(contract)
    if action.operation not in decision_contracts.COORDINATION_FIELDS:
        operation = operation_for(action)
        if context_graph.fingerprint(
            contract["operations"].get(action.operation)
        ) != context_graph.fingerprint(operation.contract()):
            raise InputValidationError("The selected operation contract changed before dispatch")
        if not operation.allowed(
            Caller(task.project, task.event.created_at, action=action, task=task)
        ):
            raise InputValidationError("This operation is outside the caller's authority")
    if not action.dispatch_snapshot:
        action.dispatch_snapshot = {
            "objective": str(objective.pk),
            "authority_revision": objective.authority_revision,
            "initiating_membership": str(objectives.owner(objective).pk),
            "assignment_key": task.assignment_key,
            "assignment_revision": task.assignment_revision,
            "task_version": task.version,
            "plan_revision": objective.plan_revision,
            "source_bindings": objective.source_bindings,
            "decision_contract_fingerprint": contract["fingerprint"],
        }
        action.save(update_fields=["dispatch_snapshot"])
    elif action.dispatch_snapshot["authority_revision"] != objective.authority_revision:
        raise InputValidationError("The objective authority changed before dispatch")


@transaction.atomic
def start(action):
    task = action.run.task
    Project.objects.lock(task.project_id)
    proposed = action.result
    action.refresh_from_db()
    if unavailable_history(action):
        raise InputValidationError(
            "Historical native authority is unavailable; inspect its retained evidence"
        )
    if action.native_state is not None:
        return action.result
    action.result = proposed
    capture_dispatch(action)
    require_grants(task, task.objective_record, required_operations(action))
    now = timezone.now()
    action.native_state = "prepared"
    action.native_deadline = now + timedelta(
        seconds=task.grant.get("operation_timeout_seconds", 7200)
    )
    action.native_claim_token = uuid4()
    action.save(
        update_fields=[
            "dispatch_snapshot",
            "native_state",
            "native_deadline",
            "native_claim_token",
            "result",
        ]
    )
    operation_for(action).start_action(action)
    if not action.retained.get("native_permit"):
        bind(action)
    action.native_state = "running"
    action.native_next_attempt_at = now
    action.save(update_fields=["native_state", "native_next_attempt_at"])
    return action.result


@transaction.atomic
def require_authority(action, reference):
    Project.objects.lock(action.run.task.project_id)
    action = AgentAction.objects.select_related(
        "run__task__agent", "run__task__objective_record"
    ).get(pk=action.pk)
    if unavailable_history(action):
        raise InputValidationError("Historical native authority is unavailable")
    try:
        permit = NativePermit.model_validate(action.retained.get("native_permit"))
    except ValidationError as error:
        raise InputValidationError("The native effect lacks valid retained authority") from error
    task = action.run.task
    objective = AgentObjective.objects.get(pk=permit.objective, project_id=task.project_id)
    from overbae.services.agents import plans  # Plan admission invokes native cancellation.

    plans.require_native_scope(task, permit)
    if (
        permit.ownership != "owner"
        or permit.objective != task.objective_record_id
        or action.native_owner_id is not None
        or action.retained.get("native_observation", {}).get("attachment") == "detached"
        or action.operation != permit.operation
        or task.assignment_key != permit.assignment_key
        or task.assignment_revision != permit.assignment_revision
        or action.native_state not in {"prepared", "running", "submission_unknown"}
        or action.native_deadline is None
        or action.native_deadline <= timezone.now()
        or (
            objective.state not in {"active", "waiting"}
            and not (
                objective.state == "completed"
                and objective.outcome == "achieved"
                and objective.grant.get("deliverable") == "launch"
                and task.grant.get("deliverable") == "launch"
                and task.state == "succeeded"
                and f"action:{action.pk}" in task.result.get("evidence", [])
            )
        )
        or objective.authority_revision != permit.authority_revision
        or objective.owner_membership_id != permit.initiating_membership
        or not ProjectMembership.objects.filter(
            pk=permit.initiating_membership,
            project_id=task.project_id,
            user__is_active=True,
            project__is_active=True,
        ).exists()
        or source_fingerprint(action) != permit.source_fingerprint
        or reference
        not in [item.model_dump(mode="json", exclude={"fingerprint"}) for item in permit.references]
        or operation_for(action).native_identity(action)
        != [item.model_dump(mode="json") for item in permit.references]
    ):
        raise InputValidationError("The native effect no longer has execution authority")
    if task.agent_id and not task.agent.enabled:
        raise InputValidationError("The owning specialist is disabled")
    operation = operation_for(action)
    required = required_operations(action)
    if sorted(required) != permit.required_operations:
        raise InputValidationError("The native operation's source authority changed")
    require_grants(task, objective, required)
    # Operation contracts import native admission through decisions.
    from overbae.services.platform_operations.contracts import Caller

    if not operation.allowed(Caller(task.project, task.event.created_at, action=action, task=task)):
        raise InputValidationError("The native operation is outside the current role policy")
    return permit


def pending():
    return (
        AgentAction.objects.filter(native_state__isnull=False)
        .exclude(native_state__in=TERMINAL)
        .filter(
            Q(retained__native_observation__attachment__isnull=True)
            | ~Q(retained__native_observation__attachment="detached")
        )
    )


def wake_deadline(task):
    deadline = task.deadline
    native = (
        pending()
        .filter(run__task=task, native_next_attempt_at__isnull=False)
        .only("operation", "native_state", "native_next_attempt_at", "native_lease_until")
    )
    for action in native:
        if action.native_state == "running" and operation_for(action).completion_event:
            continue
        due = action.native_next_attempt_at
        if action.native_lease_until:
            due = max(due, action.native_lease_until)
        deadline = min(deadline, due)
    return deadline


def waiting(task):
    return pending().filter(run__task=task).exists()


def waiting_objective(objective_id):
    return pending().filter(run__task__objective_record_id=objective_id).exists()


@transaction.atomic
def cancel(task):
    Project.objects.lock(task.project_id)
    for action in AgentAction.objects.filter(run__task=task, native_state__isnull=False).exclude(
        native_state__in=TERMINAL
    ):
        if unavailable_history(action):
            continue
        if (
            action.native_owner_id
            or action.retained.get("native_permit", {}).get("ownership") == "observer"
        ):
            action.retained = {
                **action.retained,
                "native_observation": {
                    **action.retained.get("native_observation", {}),
                    "attachment": "detached",
                },
            }
            action.native_next_attempt_at = None
            action.save(update_fields=["retained", "native_next_attempt_at"])
        else:
            action.native_state = "cancel_requested"
            action.native_next_attempt_at = timezone.now()
            action.save(update_fields=["native_state", "native_next_attempt_at"])


@transaction.atomic
def claim(identifier):
    action = AgentAction.objects.select_related("run__task").get(pk=identifier)
    Project.objects.lock(action.run.task.project_id)
    action.refresh_from_db()
    now = timezone.now()
    if (
        action.native_state in TERMINAL
        or unavailable_history(action)
        or action.native_state is None
        or action.retained.get("native_observation", {}).get("attachment") == "detached"
    ):
        return None
    if action.native_lease_until and action.native_lease_until > now:
        return None
    permit = NativePermit.model_validate(action.retained["native_permit"])
    if permit.ownership == "owner" and action.native_state != "cancel_requested":
        try:
            require_authority(
                action, permit.references[0].model_dump(mode="json", exclude={"fingerprint"})
            )
        except InputValidationError as error:
            action.native_state = "cancel_requested"
            action.result = {
                **action.result,
                "reason": "authority_unavailable",
                "error": str(error.detail),
            }
            action.save(update_fields=["result"])
    action.native_claim_token = uuid4()
    action.native_lease_until = now + timedelta(seconds=60)
    action.save(update_fields=["native_state", "native_claim_token", "native_lease_until"])
    return action


@transaction.atomic
def apply_observation(action, observed):
    Project.objects.lock(action.run.task.project_id)
    current = AgentAction.objects.select_related("run__task__objective_record").get(pk=action.pk)
    if (
        current.native_claim_token != action.native_claim_token
        or current.native_claim_token is None
        or current.native_state in TERMINAL
        or current.retained.get("native_observation", {}).get("attachment") == "detached"
    ):
        return
    prior = current.retained.get("native_observation", {})
    state = observed.state
    acknowledged = observed.cancellation_acknowledged
    if state == "cancelled" and acknowledged is not True:
        state = "cancel_requested"
    if current.native_state == "cancel_requested" and state in {"running", "submission_unknown"}:
        state = "cancel_requested"
    operation = operation_for(current)
    if state == "succeeded" and operation.publish_action:
        observed = operation.publish_action(current, observed)
        state = observed.state
    current.result = {**current.result, **observed.result}
    permit = NativePermit.model_validate(current.retained["native_permit"])
    references = operation_for(current).native_identity(current)
    if (
        references != [item.model_dump(mode="json") for item in permit.references]
        or source_fingerprint(current) != permit.source_fingerprint
    ):
        raise InputValidationError("Native readback changed its admitted identity")
    current.retained = {
        **current.retained,
        "native_observation": {
            **prior,
            "observed_at": timezone.now().isoformat(),
            "cancellation_acknowledged": acknowledged,
            "cancellation_support": operation_for(current).cancellation,
            "submission_acknowledged": observed.submission_acknowledged
            if observed.submission_acknowledged is not None
            else prior.get("submission_acknowledged"),
            "provider_reference": observed.provider_reference or prior.get("provider_reference"),
            "failures": 0,
        },
    }
    current.native_state = state
    current.native_lease_until = None
    current.native_claim_token = None
    # A missed completion callback is eligible for recovery after the observation lease.
    callback = state == "running" and operation_for(current).completion_event
    current.native_next_attempt_at = (
        None if state in TERMINAL else timezone.now() + timedelta(seconds=60 if callback else 10)
    )
    fields = [
        "result",
        "retained",
        "native_state",
        "native_claim_token",
        "native_lease_until",
        "native_next_attempt_at",
    ]
    if state in TERMINAL:
        current.state = "succeeded" if state == "succeeded" else "failed"
        current.finished_at = timezone.now()
        fields += ["state", "finished_at"]
    current.save(update_fields=fields)
    task = current.run.task
    activity.schedule_trace_export(task)
    activity.changed(task)
    if state in TERMINAL:
        # The native effect belongs to its assignment until that owner stops. Late results
        # go to the continuing objective, even when the original episode has expired.
        from overbae.services.agents import (  # The coordinator imports lifecycle.
            coordination,
            tasks,
        )

        owner = (
            task.assignment_key
            if task.state not in tasks.STOPPED and task.deadline > timezone.now()
            else None
        )
        event = objectives.record_input(
            task.objective_record,
            task=task,
            key=f"native:{current.pk}:settled",
            kind="native_settled",
            recipient_key=owner,
            payload={"action": str(current.pk), "state": state},
        )
        coordination.route_input(task, event)


def reconcile(identifier):
    action = None
    try:
        action = claim(identifier)
        if action is None:
            return (
                pending()
                .filter(pk=identifier, native_lease_until__gt=timezone.now())
                .values_list("native_lease_until", flat=True)
                .first()
            )
        operation = operation_for(action)
        permit = NativePermit.model_validate(action.retained["native_permit"])
        observed = NativeObservation.model_validate(operation.settle_action(action))
        if (
            action.native_state == "cancel_requested"
            and observed.state not in TERMINAL
            and operation.cancel_action
            and permit.ownership == "owner"
            and action.native_owner_id is None
        ):
            observed = operation.cancel_action(action)
        apply_observation(action, NativeObservation.model_validate(observed))
    except Exception:
        logger.exception("Native action reconciliation failed for action %s", identifier)
        failed = AgentAction.objects.select_related("run__task").filter(pk=identifier).first()
        if failed is None:
            return
        with transaction.atomic():
            Project.objects.lock(failed.run.task.project_id)
            current = AgentAction.objects.get(pk=identifier)
            if action and current.native_claim_token != action.native_claim_token:
                return
            if (
                action is None
                and current.native_lease_until
                and current.native_lease_until > timezone.now()
            ):
                return
            previous = current.retained.get("native_observation", {})
            failures = previous.get("failures", 0) + 1
            current.retained = {
                **current.retained,
                "native_observation": {
                    **previous,
                    "failures": failures,
                    "last_error": "native_reconciliation_failed",
                },
            }
            current.native_lease_until = None
            current.native_claim_token = None
            current.native_next_attempt_at = timezone.now() + timedelta(
                seconds=min(300, 10 * 2 ** min(failures - 1, 5))
            )
            current.save(
                update_fields=[
                    "retained",
                    "native_claim_token",
                    "native_lease_until",
                    "native_next_attempt_at",
                ]
            )


def reconcile_due():
    now = timezone.now()
    pending = (
        AgentAction.objects.filter(native_next_attempt_at__lte=now)
        .filter(Q(native_lease_until__isnull=True) | Q(native_lease_until__lte=now))
        .exclude(native_state__in=TERMINAL)
    )
    for identifier in pending.order_by("native_next_attempt_at").values_list("pk", flat=True)[:100]:
        try:
            reconcile(identifier)
        except Exception:
            logger.exception("Native reconciliation receipt failed for action %s", identifier)
