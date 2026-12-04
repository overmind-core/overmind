from uuid import UUID

from django.db import transaction
from django.db.models import F

from overbae.models import (
    EvalRun,
    ResearchAction,
    ResearchAgent,
    ResearchAssignment,
    ResearchWake,
    TrainingCampaign,
)


def request(assignment_id):
    # Recorded after commit: a business transaction that held another assignment's wake row
    # deadlocked against that assignment's own writers. A crash before the callback is
    # recovered by periodic reconciliation, which re-drives every runnable agent and flow.
    transaction.on_commit(lambda: record(assignment_id), robust=True)


@transaction.atomic
def record(assignment_id):
    # Task delivery imports the native executors, which produce these notifications.
    from overbae.tasks.research import dispatch_wakes

    if not ResearchAssignment.objects.filter(pk=assignment_id, state="running").exists():
        return
    ResearchWake.objects.get_or_create(assignment_id=assignment_id)
    ResearchWake.objects.filter(assignment_id=assignment_id).update(generation=F("generation") + 1)
    transaction.on_commit(lambda: dispatch_wakes.delay(), robust=True)


def deliver(assignments=None):
    from overbae.tasks.research import advance, advance_flow

    pending = ResearchWake.objects.all()
    if assignments is not None:
        pending = pending.filter(assignment_id__in=assignments)
    for _ in range(100):
        with transaction.atomic():
            wake = (
                pending.select_for_update(skip_locked=True)
                .filter(generation__gt=F("delivered_generation"))
                .order_by("pk")
                .first()
            )
            if wake is None:
                return
            assignment = ResearchAssignment.objects.get(pk=wake.assignment_id)
            if assignment.state == "running":
                if hasattr(assignment, "execution"):
                    advance_flow.delay(str(assignment.pk))
                else:
                    for identifier in ResearchAgent.objects.filter(
                        assignment=assignment, state__in=["ready", "waiting"]
                    ).values_list("pk", flat=True):
                        advance.delay(str(identifier))
            # A failed broker acknowledgement leaves this generation pending. A
            # duplicate delivery uses the executor lease and existing effect IDs.
            wake.delivered_generation = wake.generation
            wake.save(update_fields=["delivered_generation"])


def native_request(request_key):
    if not str(request_key).startswith("research:"):
        return
    try:
        identifier = UUID(str(request_key).removeprefix("research:"))
    except ValueError:
        return
    action = ResearchAction.objects.select_related("agent").filter(pk=identifier).first()
    if action:
        request(action.agent.assignment_id)


def evaluation(plan):
    identifiers = set(
        TrainingCampaign.objects.filter(evaluation=plan).values_list(
            "research_assignment_id", flat=True
        )
    )
    identifiers.add(plan.config.get("research", {}).get("assignment"))
    for identifier in identifiers - {None}:
        request(identifier)


def benchmark_eval_run(run_id):
    owner = (
        EvalRun.objects.filter(pk=run_id, status__in=EvalRun.TERMINAL)
        .values_list("params__benchmark_assignment", flat=True)
        .first()
    )
    if owner:
        request(owner)


def notify(assignment):
    request(assignment.pk)
    if assignment.state in {"completed", "unmet", "blocked", "cancelled", "exhausted"}:
        from overbae.services import research_triggers  # Trigger admission writes wake records.

        experiment = assignment.execution_mandate.get("experiment")
        if experiment:
            transaction.on_commit(lambda: research_triggers.wake_pending(experiment), robust=True)
    task = assignment.specification.get("task", {})
    for identifier in {task.get("flow_run"), task.get("controller_assignment")} - {None}:
        if ResearchAssignment.objects.filter(
            pk=identifier, project_id=assignment.project_id
        ).exists():
            request(identifier)


def training(job_id):
    for owner in TrainingCampaign.objects.filter(trials__job_id=job_id).select_related(
        "research_assignment"
    ):
        campaign(owner.pk)
        if owner.research_assignment_id:
            notify(owner.research_assignment)


def campaign(identifier):
    from overbae.tasks.training_campaigns import advance  # Domain writes deliver after commit.

    transaction.on_commit(lambda: advance.delay(str(identifier)), robust=True)
