from uuid import UUID

from django.db import transaction

from overbae.jobs import enqueue
from overbae.models import (
    EvalRun,
    ResearchAction,
    ResearchAssignment,
)
from overbae.services import slack


def request(assignment_id):
    """Drive the run once this transaction commits. A transaction can wake several runs."""
    # Task delivery imports the native executors, which produce these notifications.
    from overbae.tasks.research import advance, advance_flow

    run = ResearchAssignment.objects.filter(pk=assignment_id, state="running").first()
    if run is None:
        return
    if hasattr(run, "execution"):
        enqueue(advance_flow, run.pk)
        return
    for identifier in run.agents.filter(state__in=["ready", "waiting"]).values_list(
        "pk", flat=True
    ):
        enqueue(advance, identifier)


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
    if assignment.state in {"completed", "failed", "cancelled"}:
        slack.run_ended(assignment)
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
