"""Triggers send an instruction to the experiment's agent on a schedule, or when a
capability's failing traces reach a threshold within a window."""

from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from overbae.core.errors import InputValidationError
from overbae.innermind import health
from overbae.models import AssistantInput, Capability, ExperimentTrigger
from overbae.services import billing_ledger
from overbae.services.experiments import describe, operator, records

Kind = ExperimentTrigger.Kind
MAX_HOURS = 720
MAX_SENDS = 100
# How often a failing-traces trigger counts again while under its threshold.
RECHECK = timedelta(minutes=10)


def create(
    experiment,
    user,
    *,
    kind,
    instruction,
    hours,
    max_sends,
    capability=None,
    threshold=None,
    max_spend_credits=None,
) -> ExperimentTrigger:
    if kind not in Kind.values:
        raise InputValidationError("A trigger runs on a schedule or on failing traces.")
    instruction = instruction.strip()
    if not instruction or len(instruction) > 8000:
        raise InputValidationError("Write an instruction of at most 8,000 characters.")
    if not 1 <= hours <= MAX_HOURS or not 1 <= max_sends <= MAX_SENDS:
        raise InputValidationError(f"Hours are 1 to {MAX_HOURS}; sends are 1 to {MAX_SENDS}.")
    found = None
    if kind == Kind.FAILING_TRACES:
        found = Capability.objects.filter(project=experiment.project, pk=capability).first()
        if found is None or not threshold or threshold < 1:
            raise InputValidationError("Choose a capability and a failing-trace threshold.")
    now = timezone.now()
    trigger = ExperimentTrigger.objects.create(
        experiment=experiment,
        kind=kind,
        instruction=instruction,
        hours=hours,
        capability=found,
        threshold=threshold if found else None,
        max_sends=max_sends,
        max_spend_credits=max_spend_credits,
        next_at=now + timedelta(hours=hours) if kind == Kind.SCHEDULE else now,
        created_by=user,
    )
    records.log(experiment, "trigger_added", {"trigger": str(trigger.pk), "kind": kind})
    return trigger


def remove(trigger: ExperimentTrigger) -> None:
    ExperimentTrigger.objects.filter(pk=trigger.pk).update(deleted_at=timezone.now())
    records.log(trigger.experiment, "trigger_removed", {"trigger": str(trigger.pk)})


def fire_due() -> int:
    """Send every trigger that is due, still has sends left and is under its spend cap."""
    now, sent = timezone.now(), 0
    due = ExperimentTrigger.objects.filter(
        deleted_at=None,
        experiment__deleted_at=None,
        next_at__lte=now,
        sends__lt=F("max_sends"),
    ).select_related("experiment__project", "capability", "created_by")
    for trigger in due:
        window = timedelta(hours=trigger.hours)
        # Claims change only the trigger as it was read: not one another worker advanced,
        # nor one removed since.
        observed = ExperimentTrigger.objects.filter(
            pk=trigger.pk,
            next_at=trigger.next_at,
            sends=trigger.sends,
            deleted_at=None,
            experiment__deleted_at=None,
        )
        cap = trigger.max_spend_credits
        spent = describe.spend(trigger.experiment, trigger.created_at) if cap else None
        capped = cap is not None and Decimal(str(spent["spent_credits"])) >= cap
        if capped or not billing_ledger.can_spend(trigger.experiment.project_id):
            # Past its spend cap, or with no credits left, a trigger sends nothing: a send
            # starts paid agent turns. It sends again after a top-up.
            observed.update(next_at=now + window)
            continue
        if trigger.kind == Kind.FAILING_TRACES:
            failing = len(
                health.failures(
                    trigger.experiment.project, trigger.capability, now - window, trigger.threshold
                )
            )
            if failing < trigger.threshold:
                observed.update(next_at=now + RECHECK)
                continue
            text = (
                f"{failing} failing traces for {trigger.capability.name} in the last "
                f"{trigger.hours} hours.\n\n{trigger.instruction}"
            )
        else:
            text = trigger.instruction
        # The send counts only with its queued notice: a failure rolls the claim back, and
        # the next pass sends the same notice again.
        with transaction.atomic():
            if not observed.update(sends=F("sends") + 1, last_sent_at=now, next_at=now + window):
                continue
            queued = operator.notify(
                trigger.experiment,
                trigger.created_by,
                origin=AssistantInput.Origin.TRIGGER,
                text=text,
                request_key=f"trigger:{trigger.pk}:{trigger.sends + 1}",
            )
            if queued is None:
                # Its creator left the project: it can never send again.
                ExperimentTrigger.objects.filter(pk=trigger.pk).update(
                    sends=trigger.sends, last_sent_at=trigger.last_sent_at, deleted_at=now
                )
                records.log(
                    trigger.experiment,
                    "trigger_removed",
                    {"trigger": str(trigger.pk), "reason": "Its creator left the project."},
                )
                continue
            records.log(trigger.experiment, "trigger_fired", {"trigger": str(trigger.pk)})
        sent += 1
    return sent
