import logging
from datetime import timedelta
from uuid import uuid4

import httpx
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from overbae.core.errors import InputValidationError
from overbae.models import AgentAction, AgentRun, BillingTelemetry, Project
from overbae.services import model_meter
from overbae.services.agents import activity, budgets, decision_contracts, tasks

logger = logging.getLogger(__name__)


def provider_receipt(run):
    identifiers = set(
        BillingTelemetry.objects.filter(
            project_id=run.task.project_id,
            service="research",
            cause_kind="agent_run",
            cause_id=str(run.pk),
            idempotency_key__startswith="openrouter:",
        )
        .exclude(provider_ref="")
        .values_list("provider_ref", flat=True)
    )
    if identifier := run.usage.get("provider_request_id"):
        identifiers.add(identifier)
    if len(identifiers) != 1:
        return {
            "disposition": "ambiguous_provider_acknowledgements"
            if identifiers
            else "missing_provider_request_id"
        }
    identifier = identifiers.pop()
    try:
        data = model_meter.generation_metadata(identifier)
    except (httpx.HTTPError, ValueError, KeyError):
        return {"disposition": "provider_unavailable", "provider_request_id": identifier}
    receipt = {
        "disposition": "provider_acknowledged"
        if data and data.get("id") == identifier
        else "provider_unconfirmed",
        "provider_request_id": identifier,
    }
    if receipt["disposition"] == "provider_acknowledged":
        receipt.update(
            {
                key: data[key]
                for key in ("model", "provider_name", "total_cost")
                if data.get(key) is not None
            }
        )
    return receipt


@transaction.atomic
def claim(identifier):
    run = AgentRun.objects.select_related("task").get(pk=identifier)
    Project.objects.lock(run.task.project_id)
    run.refresh_from_db()
    now = timezone.now()
    if run.recovery_lease_until and run.recovery_lease_until > now:
        return None
    if run.state in {"prepared", "calling"} and run.lease_until > now:
        return None
    run.recovery_token = uuid4()
    run.recovery_lease_until = now + timedelta(seconds=60)
    run.save(update_fields=["recovery_token", "recovery_lease_until"])
    return run


def classification(run, action):
    if action and (action.state != "prepared" or action.native_state is not None):
        return "action_already_applied"
    if run.state == "superseded" or run.task.version != run.packet.get("version"):
        return "fenced_response"
    if run.response:
        # Runtime imports reconciliation to recover interrupted decisions.
        from overbae.services.agents.runtime import retained_decision

        try:
            retained_decision(run)
        except (decision_contracts.InvalidDecisionError, InputValidationError):
            return "definite_rejection"
        return "retained_response"
    if run.state == "prepared" and run.call_started_at is None:
        return "known_not_submitted"
    if run.state in {"denied", "invalid_response", "rejected"}:
        return "definite_rejection"
    return "unknown_response"


@transaction.atomic
def commit(claimed, receipt):
    # Runtime admission and receipt application call this recovery service.
    from overbae.services.agents import runtime

    Project.objects.lock(claimed.task.project_id)
    run = AgentRun.objects.select_for_update().select_related("task").get(pk=claimed.pk)
    if run.recovery_token != claimed.recovery_token or run.epoch != claimed.epoch:
        return None
    if run.state in {"prepared", "calling"} and run.lease_until > timezone.now():
        run.recovery_token = run.recovery_lease_until = None
        run.recovery_after = run.lease_until
        run.save(update_fields=["recovery_token", "recovery_lease_until", "recovery_after"])
        return None
    task = run.task
    action = AgentAction.objects.filter(run=run).first()
    kind = classification(run, action)
    recovery = {"classification": kind, "observed_at": timezone.now().isoformat(), "resolved": True}
    run.recovery_token = run.recovery_lease_until = run.recovery_after = None
    run.call_metrics = {
        **run.call_metrics,
        **({"reconciliation": receipt} if receipt else {}),
        "recovery": recovery,
    }
    if receipt:
        activity.record(
            task,
            "provider_reconciliation",
            f"reconcile:{run.pk}:{receipt['disposition']}",
            run=str(run.pk),
            **receipt,
        )
    run.save(
        update_fields=["call_metrics", "recovery_token", "recovery_lease_until", "recovery_after"]
    )
    if kind == "action_already_applied":
        if run.state != "accepted":
            run.state = "accepted"
            run.save(update_fields=["state"])
        return None
    if kind == "fenced_response":
        run.state = "superseded"
        run.save(update_fields=["state"])
        return None
    if kind == "definite_rejection":
        return None
    previous_state = task.state
    if task.state == "blocked":
        task.state = "queued"
        task.save(update_fields=["state"])
    try:
        tasks.require_active(task)
        if task.version != run.packet.get("version"):
            raise InputValidationError("The decision assignment changed")
    except InputValidationError:
        if task.state != previous_state:
            task.state = previous_state
            task.save(update_fields=["state"])
        run.state = "superseded"
        run.save(update_fields=["state"])
        return None
    if kind == "retained_response":
        run.state = "answered"
        run.recovery_after = timezone.now()
        run.save(update_fields=["state", "recovery_after"])
        tasks.wake(task, f"recovered-answer:{run.pk}")
        return run.pk
    if kind == "known_not_submitted":
        run.epoch = uuid4()
        run.lease_until = timezone.now()
        run.recovery_after = timezone.now() + timedelta(minutes=5)
        run.save(update_fields=["epoch", "lease_until", "recovery_after"])
        tasks.wake(task, f"reclaimed:{run.epoch}")
        return None
    lineage = run
    if anchor := run.call_metrics.get("decision_lineage"):
        lineage = AgentRun.objects.get(pk=anchor, task=task)
    seen = set()
    while lineage.replacement_of_id:
        if lineage.pk in seen or lineage.replacement_of.task_id != task.pk:
            raise InputValidationError("The retained recovery lineage is invalid")
        seen.add(lineage.pk)
        lineage = lineage.replacement_of
    existing = (
        AgentRun.objects.filter(task=task, replacement_of__isnull=False)
        .filter(Q(replacement_of=lineage) | Q(call_metrics__decision_lineage=str(lineage.pk)))
        .first()
    )
    run.state = "superseded"
    run.epoch = uuid4()
    run.save(update_fields=["state", "epoch"])
    if existing or not budgets.remaining(task):
        task.state = "blocked"
        task.result = {
            **task.result,
            "reason": "decision_recovery_exhausted",
            "summary": "The decision response remains unknown after bounded recovery.",
            "run": str(run.pk),
        }
        task.save(update_fields=["state", "result"])
        activity.record(
            task, "blocked", f"recovery-exhausted:{run.pk}", reason="decision_recovery_exhausted"
        )
        return None
    task.steps += 1
    task.state = "queued"
    task.result = {**task.result, "recovery": {"run": str(run.pk), "classification": kind}}
    task.save(update_fields=["steps", "state", "result"])
    lease = timezone.now() + timedelta(minutes=5)
    replacement = AgentRun.objects.create(
        task=task,
        step=tasks.next_step(task),
        replacement_of=run,
        call_metrics={"decision_lineage": str(lineage.pk)},
        lease_until=timezone.now(),
        recovery_after=lease,
        packet=runtime.decision_packet(task),
    )
    run.call_metrics["recovery"]["replacement"] = str(replacement.pk)
    run.save(update_fields=["call_metrics"])
    activity.record(
        task,
        "decision_recovery",
        f"replacement:{run.pk}",
        run=str(run.pk),
        replacement=str(replacement.pk),
        classification=kind,
    )
    tasks.wake(task, f"replacement:{replacement.pk}")
    return None


def reconcile(identifier):
    claimed = claim(identifier)
    if claimed is None:
        return
    try:
        receipt = (
            provider_receipt(claimed)
            if claimed.state == "calling" and not claimed.response
            else None
        )
        recovered = commit(claimed, receipt)
        if recovered:
            # Runtime imports this module for recovery scheduling.
            from overbae.services.agents import runtime

            runtime.apply(AgentRun.objects.get(pk=recovered))
    except Exception:
        logger.exception("Decision recovery failed for run %s", identifier)
        AgentRun.objects.filter(pk=identifier, recovery_token=claimed.recovery_token).update(
            recovery_token=None,
            recovery_lease_until=None,
            recovery_after=timezone.now() + timedelta(seconds=10),
        )


def inspect(task):
    if run := task.runs.order_by("-step").first():
        reconcile(run.pk)
    task.refresh_from_db()


def reconcile_due():
    now = timezone.now()
    pending = AgentRun.objects.filter(recovery_after__lte=now).filter(
        Q(recovery_lease_until__isnull=True) | Q(recovery_lease_until__lte=now)
    )
    for identifier in pending.order_by("recovery_after").values_list("pk", flat=True)[:100]:
        try:
            reconcile(identifier)
        except Exception:
            logger.exception("Decision recovery receipt failed for run %s", identifier)
