from decimal import Decimal

from django.db.models import Sum
from django.utils import timezone

from overbae.core.errors import InputValidationError
from overbae.core.llms import effective_max_tokens
from overbae.core.model_registry import pricing_slug
from overbae.models import (
    AgentAction,
    AgentRun,
    AgentTask,
    AgentWorkflowInvocation,
    ResearchAssignment,
)
from overbae.services import model_catalog, research


class PendingReservationError(Exception):
    """A live provider call can release enough money for this decision."""


def calls(root):
    members = AgentTask.objects.filter(objective_record_id=root.objective_record_id)
    used = members.aggregate(total=Sum("steps"))["total"] or 0
    for invocation in AgentWorkflowInvocation.objects.filter(
        task__in=members, execution__isnull=False
    ).select_related("execution"):
        execution = invocation.execution
        used += (
            research.model_calls(execution)
            if execution.state in research.TERMINAL
            else execution.specification["budget"]["max_model_calls"]
        )
    authored = AgentAction.objects.filter(
        run__task__in=members, operation="draft_workflow"
    ).values_list("result__authoring_run", flat=True)
    for execution in ResearchAssignment.objects.filter(pk__in=[i for i in authored if i]):
        used += (
            research.model_calls(execution)
            if execution.state in research.TERMINAL
            else execution.specification["budget"]["max_model_calls"]
        )
    return used


def assignment_usage(task):
    from overbae.services.agents import plans  # Plan authority uses task allowance admission.

    plan = plans.snapshot(task)
    children = {}
    for assignment in plan.assignments:
        parent = assignment.parent_assignment.key if assignment.parent_assignment else None
        children.setdefault(parent, []).append(assignment.key)
    counts = dict(
        AgentTask.objects.filter(objective_record_id=task.objective_record_id)
        .values("assignment_key")
        .annotate(total=Sum("steps"))
        .values_list("assignment_key", "total")
    )

    def used(key):
        return (counts.get(key) or 0) + sum(used(child) for child in children.get(key, ()))

    return plan, children, used


def reservation_needed(task, key, allowance):
    _, _, used = assignment_usage(task)
    return max(0, allowance - used(key))


def remaining(task):
    plan, children, used = assignment_usage(task)
    definitions = {item.key: item for item in plan.assignments}
    key = task.assignment_key
    ancestors_count = 0
    parent = key
    while parent is not None:
        ancestors_count += 1
        definition = definitions[parent]
        parent = definition.parent_assignment.key if definition.parent_assignment else None
    global_remaining = (
        task.objective_record.grant.get("max_steps", 30) - calls(task) - ancestors_count
    )
    states = dict(
        AgentTask.objects.filter(objective_record_id=task.objective_record_id).values_list(
            "pk", "state"
        )
    )
    reserved = sum(
        max(0, definitions[child].scope.decision_allowance - used(child))
        for child in children.get(key, ())
        if definitions[child].task_id
        and definitions[child].state not in {"cancelled", "superseded", "delivered", "unmet"}
        and states.get(definitions[child].task_id)
        not in {"failed", "succeeded", "cancelled", "blocked"}
    )
    if key is not None:
        return max(
            0,
            min(global_remaining, definitions[key].scope.decision_allowance - used(key) - reserved),
        )
    return max(0, global_remaining - reserved)


def active_calls(root):
    return AgentRun.objects.filter(
        task__objective_record_id=root.objective_record_id,
        state__in=["prepared", "calling"],
    ).count()


def spending(root):
    billed = Decimal(0)
    held = Decimal(0)
    measured = 0
    for usage, hold, state in AgentRun.objects.filter(
        task__objective_record_id=root.objective_record_id
    ).values_list("usage__response_cost", "packet__spend_hold__amount_usd", "state"):
        if usage is not None:
            billed += Decimal(str(usage))
            measured += 1
        elif hold and state != "rejected":
            held += Decimal(hold)
    return billed, held, measured


def reserve(task, model):
    root = task.root or task
    ceilings = [
        Decimal(grant[key])
        for grant in (root.grant, root.objective_record.grant)
        for key in ("max_spend_usd", "max_decision_spend_usd")
        if grant.get(key) is not None
    ]
    if not ceilings:
        return None
    charged, held, _ = spending(root)
    remaining = min(ceilings) - charged - held
    if remaining <= 0 and not held:
        raise InputValidationError("Task spending allowance exhausted")
    catalog, available = model_catalog.fetch_model_catalog()
    offer = next((item for item in catalog if item["id"] == pricing_slug(model)), None)
    if (
        not available
        or not offer
        or not offer.get("context_length")
        or any(offer.get(key) is None for key in ("prompt_price", "completion_price"))
    ):
        raise InputValidationError("The provider has no enforceable price quote for this model")
    prompt, completion = (Decimal(str(offer[key])) for key in ("prompt_price", "completion_price"))
    # Use the advertised full context and maximum completion, including reasoning.
    amount = (
        offer["context_length"] * prompt + effective_max_tokens(model) * completion
    ) / 1_000_000
    if amount > remaining:
        pending = AgentRun.objects.filter(
            task__objective_record_id=root.objective_record_id,
            state="calling",
            lease_until__gt=timezone.now(),
            call_finished_at__isnull=True,
        ).values_list("packet__spend_hold__amount_usd", flat=True)
        if held and amount <= remaining + sum(Decimal(value) for value in pending if value):
            raise PendingReservationError
        raise InputValidationError(
            "The maximum model-call charge exceeds the remaining task allowance"
        )
    return {
        "amount_usd": str(amount),
        "model": model,
        "max_price": {"prompt": str(prompt), "completion": str(completion), "request": 0},
    }


class UnenforceableComputeLimitError(InputValidationError):
    pass


class MissingComputeGrantError(InputValidationError):
    pass


def require_compute_allowance(task, action):
    if task.grant.get("max_spend_usd") is not None:
        raise UnenforceableComputeLimitError(
            "This executor cannot enforce a monetary ceiling for the proposed work"
        )
    if (
        task.grant.get("max_decision_spend_usd") is not None
        and action.operation not in (task.grant.get("operations") or [])
        and action.result["plan"]["fingerprint"] not in task.grant.get("approved_plans", [])
    ):
        raise MissingComputeGrantError("The task grant covers decision spending only")


def report(root):
    runs = AgentRun.objects.filter(task__objective_record_id=root.objective_record_id)
    charged, held, measured = spending(root)
    tokens = [n for n in runs.values_list("usage__prompt_tokens", flat=True) if n is not None]
    return {
        "decision_attempts": runs.count(),
        "tool_calls": AgentAction.objects.filter(
            run__task__objective_record_id=root.objective_record_id
        ).count(),
        "max_measured_prompt_tokens": max(tokens, default=None),
        "decisions_with_reported_cost": measured,
        "recorded_decision_usd": str(charged) if measured else None,
        "reserved_decision_usd": str(held),
        "call_budget_consumed": calls(root),
    }
