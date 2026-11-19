import json

from django.db import transaction

from overbae.core.errors import InputValidationError
from overbae.models import Cell, ResearchAction, ResearchAssignment, WorkshopTask
from overbae.services.datasets import use
from overbae.services.workshop_agent import lifecycle
from overbae.services.workshop_agent.contracts import StartTask


def owned(assignment):
    keys = [
        f"research:{pk}"
        for pk in ResearchAction.objects.filter(
            agent__assignment=assignment, tool="workshop", arguments__operation="prepare"
        ).values_list("pk", flat=True)
    ]
    return WorkshopTask.objects.filter(project=assignment.project, request_key__in=keys)


def describe(task):
    publications = [
        result
        for result in task.actions.filter(name="publish_workshop", state="completed").values_list(
            "result", flat=True
        )
        if result.get("verified_against_replay") is True
    ]
    return {
        "task": str(task.pk),
        "dataset": str(task.dataset_id),
        "state": task.state,
        "desired_state": task.desired_state,
        "reason": task.result.get("reason"),
        "activity": task.result.get("activity"),
        "publications": publications,
    }


def observations(assignment):
    return [describe(task) for task in owned(assignment).prefetch_related("actions")]


def pending(assignment):
    return (
        owned(assignment)
        .exclude(state__in=["completed", "failed", "cancelled", "blocked"])
        .exists()
    )


def published_cells(assignment):
    identifiers = {
        identifier
        for task in observations(assignment)
        if task["state"] == "completed"
        for publication in task["publications"]
        for identifier in publication.get("outputs", [])
    }
    return set(
        Cell.objects.filter(pk__in=identifiers, dataset__project=assignment.project).values_list(
            "pk", flat=True
        )
    )


def cancel(assignment):
    for task in owned(assignment).exclude(state__in=lifecycle.TERMINAL):
        lifecycle.control(assignment.project, task.pk, "cancel")


@transaction.atomic
def invoke(action, request):
    # Source admission owns the research holdout boundary; delegation cannot bypass it.
    from overbae.services import research_tools

    assignment = ResearchAssignment.objects.select_for_update().get(pk=action.agent.assignment_id)
    if assignment.state != "running":
        raise InputValidationError("This assignment no longer has execution authority")
    if request.operation == "inspect":
        task = owned(assignment).filter(pk=request.task).first()
        if task is None:
            raise InputValidationError("Select a Workshop task owned by this assignment")
        return describe(task)
    if action.agent.parent_id or assignment.result.get("selection_locked"):
        raise InputValidationError("Only the active research lead may delegate data preparation")
    existing = owned(assignment).filter(request_key=f"research:{action.pk}").first()
    if existing:
        if existing.actions.get(sequence=0).receipt.get("source_cell") != str(request.source_cell):
            raise InputValidationError("The retained Workshop source differs from this request")
        return describe(existing)
    source = research_tools.source_cell(assignment, request.source_cell)
    use.freeze(source)
    context = {
        "objective": assignment.specification.get("objective"),
        "request": assignment.specification.get("task", {}),
        "constraints": assignment.specification.get("constraints", {}),
        "acceptance": assignment.specification.get("acceptance", {}),
        "source_cell": str(source.pk),
        "source_fingerprint": source.fingerprint,
        "downstream_context": request.downstream_context,
    }
    objective = request.objective + "\n\nDownstream request context:\n" + json.dumps(context)
    payload = StartTask(
        dataset=source.dataset_id,
        objective=objective,
        request_key=f"research:{action.pk}",
    )
    task = lifecycle.start(
        lifecycle.NativeGrant(assignment.project, assignment.created_by), payload
    )
    bootstrap, created = lifecycle.claim(task.pk, 0, "prepare_workshop_environment", {})
    if created:
        bootstrap.receipt = {"source_cell": str(source.pk)}
        bootstrap.save(update_fields=["receipt"])
    elif bootstrap.receipt.get("source_cell") != str(source.pk):
        raise InputValidationError("The retained Workshop source differs from this request")
    return describe(task)
