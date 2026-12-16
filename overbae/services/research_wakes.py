from uuid import UUID

from django.db import transaction
from django.db.models import F

from overbae.models import (
    EvalRun,
    PredictionEvaluation,
    ResearchAction,
    ResearchAgent,
    ResearchAssignment,
    ResearchWake,
)


def request(assignment_id):
    # Recorded after commit: a business transaction that held another assignment's wake row
    # deadlocked against that assignment's own writers. A crash before the callback is
    # recovered by periodic reconciliation, which re-drives every runnable agent.
    transaction.on_commit(lambda: record(assignment_id), robust=True)


@transaction.atomic
def record(assignment_id):
    # Task delivery imports the native executors, which produce these notifications.
    from overbae.tasks.research import dispatch_wakes

    if (
        not ResearchAssignment.objects.independent()
        .filter(pk=assignment_id, state="running")
        .exists()
    ):
        return
    ResearchWake.objects.get_or_create(assignment_id=assignment_id)
    ResearchWake.objects.filter(assignment_id=assignment_id).update(generation=F("generation") + 1)
    transaction.on_commit(lambda: dispatch_wakes.delay(), robust=True)


def deliver(assignments=None):
    from overbae.tasks.research import advance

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
            for identifier in ResearchAgent.objects.filter(
                assignment_id=wake.assignment_id,
                assignment__in=ResearchAssignment.objects.independent().filter(state="running"),
                state__in=["ready", "waiting"],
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
    identifier = plan.config.get("research", {}).get("assignment")
    if identifier:
        request(identifier)


def evaluation_finished(run):
    owner = (
        PredictionEvaluation.objects.filter(run=run, assignment__project_id=run.project_id)
        .values_list("assignment_id", flat=True)
        .first()
    )
    if owner:
        request(owner)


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
    task = assignment.specification.get("task", {})
    for identifier in {task.get("flow_run"), task.get("controller_assignment")} - {None}:
        if ResearchAssignment.objects.filter(
            pk=identifier, project_id=assignment.project_id
        ).exists():
            request(identifier)
