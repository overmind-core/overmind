from overbae.core.errors import InputValidationError
from overbae.models import AgentWorkflow, ResearchAssignment
from overbae.services import (
    experiment_dispatch,
    research,
)

TOOLS = frozenset({"wait", "finish", "ask_user", "inspect_action"})


def owns(assignment):
    return bool(assignment.specification.get("task", {}).get("managed_agent"))


def tasks(agent):
    return ResearchAssignment.objects.filter(
        project_id=agent.project_id, specification__task__managed_agent=str(agent.pk)
    ).order_by("-created_at")


def authorizes(assignment, action, revision):
    task = assignment.specification.get("task", {})
    return (
        bool(task.get("managed_agent"))
        and action.arguments.get("operation") == "run"
        and any(
            row["id"] == action.arguments.get("workflow") and row["revision"] == str(revision.pk)
            for row in task.get("workflows", [])
        )
        and AgentWorkflow.objects.filter(
            pk=action.arguments.get("workflow"),
            agent_id=task["managed_agent"],
            agent__project_id=assignment.project_id,
            experiment_id=revision.experiment_id,
            experiment__deleted_at__isnull=True,
        ).exists()
    )


def require_delivery(assignment, outcome):
    runs = experiment_dispatch.owned(assignment)
    if runs.exclude(state__in=research.TERMINAL).exists():
        raise InputValidationError("A workflow is still running; wait for its result")
    if outcome == "completed" and runs.exclude(state="completed").exists():
        raise InputValidationError(
            "A workflow did not complete; report the task as blocked or unmet"
        )


def describe(run):
    executions = {
        str(item.pk): item.execution.revision.experiment
        for item in experiment_dispatch.owned(run).select_related("execution__revision__experiment")
    }
    return {
        "id": run.pk,
        "text": run.specification["task"]["request"],
        "state": run.state,
        "summary": run.result.get("summary", ""),
        "created_at": run.created_at,
        "runs": [
            row
            | {"name": executions[row["run"]].name, "experiment": str(executions[row["run"]].pk)}
            for row in experiment_dispatch.observations(run, include_reports=True)
        ],
    }
