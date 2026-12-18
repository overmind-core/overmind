from django.db.models import Q
from django.utils import timezone

from overbae.core.errors import InputValidationError
from overbae.models import ProjectMembership
from overbae.services.agents import activity, budgets, objectives, tasks


def dispatch_authority():
    return (
        Q(agentdecisionrequest__state="answered", agentdecisionrequest__answer__approved=True)
        | Q(result__authority="standing_policy")
        | Q(result__authority="task_grant")
    )


def admit_plan(task, action, operation, plan):
    tasks.require_active(task)
    result = {"plan": plan}
    if task.objective_record.grant.get("deliverable") == "proposal" or any(
        t.grant.get("deliverable") == "proposal" for t in tasks.ancestors(task)
    ):
        return {**result, "state": "proposed"}
    allowed_plans = task.grant.get("approved_plans", [])
    if allowed_plans and plan["fingerprint"] not in allowed_plans:
        return {**result, "state": "not_authorized", "reason": "outside_plan_grant"}
    action.result = {**result, "authority": "standing_policy" if allowed_plans else "task_grant"}
    try:
        if operation.execution == "async":
            # The registry imports decision admission.
            from overbae.services.platform_operations import lifecycle

            lifecycle.start(action)
        else:
            operation.start_action(action)
    except budgets.UnenforceableComputeLimitError:
        return {
            **result,
            "state": "not_authorized",
            "reason": "unenforceable_spend_limit",
            "detail": "No job started. The executor cannot guarantee this task's total cost ceiling. Report the blocked operation and pinned plan. Retrying under the same grant cannot authorize it.",
        }
    except budgets.MissingComputeGrantError:
        return {**result, "state": "not_authorized", "reason": "decision_spend_only"}
    return action.result


def missing_input(task, description):
    task.state = "failed"
    task.result = {
        "reason": "unmet_prerequisite",
        "summary": description,
        "missing_inputs": [description],
    }
    task.completed_at = timezone.now()
    task.save(update_fields=["state", "result", "completed_at"])
    activity.record(task, "finished", "missing-input", reason="unmet_prerequisite")
    objectives.episode_finished(task, outcome="unmet")
    if task.parent_id:
        tasks.wake(task.parent, f"child:{task.pk}")
    else:
        tasks.publish(task, task.result["summary"], f"missing-input:{task.pk}")
    return task.result


def authorize(task, user):
    if not ProjectMembership.objects.filter(
        project_id=task.project_id, user=user, user__is_active=True, project__is_active=True
    ).exists():
        raise InputValidationError("Project access is no longer available")
    if objectives.owner(task.objective_record).user_id != user.pk:
        raise InputValidationError("The current objective owner must control this task")
