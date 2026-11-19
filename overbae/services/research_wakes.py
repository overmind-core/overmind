from uuid import UUID

from django.db import transaction
from django.db.models import F

from overbae.models import (
    ResearchAction,
    ResearchAgent,
    ResearchAssignment,
    ResearchWake,
    TrainingCampaign,
)


@transaction.atomic
def request(assignment_id):
    # Task delivery imports the native executors, which produce these notifications.
    from overbae.tasks.research import dispatch_wakes

    if not ResearchAssignment.objects.filter(pk=assignment_id, state="running").exists():
        return
    ResearchWake.objects.get_or_create(assignment_id=assignment_id)
    ResearchWake.objects.filter(assignment_id=assignment_id).update(generation=F("generation") + 1)
    transaction.on_commit(lambda: dispatch_wakes.delay(), robust=True)


def deliver():
    from overbae.tasks.research import advance, advance_flow

    for _ in range(100):
        with transaction.atomic():
            wake = (
                ResearchWake.objects.select_for_update(skip_locked=True)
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


def notify(assignment):
    request(assignment.pk)
    task = assignment.specification.get("task", {})
    for identifier in {task.get("flow_run"), task.get("controller_assignment")} - {None}:
        if ResearchAssignment.objects.filter(
            pk=identifier, project_id=assignment.project_id
        ).exists():
            request(identifier)


def training(job_id):
    for identifier in (
        TrainingCampaign.objects.filter(trials__job_id=job_id)
        .exclude(research_assignment_id=None)
        .values_list("research_assignment_id", flat=True)
    ):
        request(identifier)
