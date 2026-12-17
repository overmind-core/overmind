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


def remaining(task, *, admitting=None):
    plan, children, used = assignment_usage(task)
    definitions = {item.key: item for item in plan.assignments}
    states = dict(
        AgentTask.objects.filter(objective_record_id=task.objective_record_id).values_list(
            "pk", "state"
        )
    )

    def available(key):
        if key is None:
            return task.objective_record.grant.get("max_steps", 30) - calls(task)
        scope = definitions[key].scope
        return min(scope.decision_allowance, scope.limits.max_steps) - used(key)

    def reserved(key):
        item = definitions[key]
        if (
            item.task_id
            and item.state not in {"cancelled", "superseded", "delivered", "unmet"}
            and states.get(item.task_id) not in {"failed", "succeeded", "cancelled", "blocked"}
        ):
            return max(0, available(key))
        # Descendants can be admitted before their logical parent gets a task.
        nested = sum(reserved(child) for child in children.get(key, ()))
        return nested + 1 if nested else 0

    key = admitting if admitting is not None else task.assignment_key
    required = available(key) if admitting is not None else 1
    path = None
    returns = 0
    free = None
    while True:
        capacity = (
            available(key)
            - returns
            - sum(reserved(child) for child in children.get(key, ()) if child != path)
        )
        if admitting is not None and key != admitting and capacity < required:
            return 0
        free = capacity if free is None else min(free, capacity)
        if key is None:
            return max(0, free)
        parent = definitions[key].parent_assignment
        path, key = key, parent.key if parent else None
        returns += 1


def decision_branches(task):
    from overbae.services.agents import plans  # Plans validate decision allowances.

    if task.assignment_key is None:
        return
    snapshot = plans.snapshot(task)
    definitions = {item.key: item for item in snapshot.assignments}
    key = task.assignment_key
    while key is not None:
        owner = definitions[key]
        yield owner.scope.limits, plans.branch_keys(snapshot, {key})
        key = owner.parent_assignment.key if owner.parent_assignment else None


def has_capacity(task):
    root = task.root or task
    limit = min(
        root.grant.get("max_concurrent", 6), root.objective_record.grant.get("max_concurrent", 6)
    )
    if active_calls(root) >= limit:
        return False
    return all(
        active_calls(root, branch) < limits.max_concurrent
        for limits, branch in decision_branches(task)
        if limits.max_concurrent < limit
    )


def decision_runs(root, branch):
    runs = AgentRun.objects.filter(task__objective_record_id=root.objective_record_id)
    return runs if branch is None else runs.filter(task__assignment_key__in=branch)


def active_calls(root, branch=None):
    return decision_runs(root, branch).filter(state__in=["prepared", "calling"]).count()


def spending(root, branch=None):
    billed = Decimal(0)
    held = Decimal(0)
    measured = 0
    for usage, hold, state in (
        decision_runs(root, branch)
        .model_decisions()
        .values_list("usage__response_cost", "packet__spend_hold__amount_usd", "state")
    ):
        if usage is not None:
            billed += Decimal(str(usage))
            measured += 1
        elif hold and state != "rejected":
            held += Decimal(hold)
    return billed, held, measured


def decision_ceilings(root):
    return [
        Decimal(grant[key])
        for grant in (root.grant, root.objective_record.grant)
        for key in ("max_spend_usd", "max_decision_spend_usd")
        if grant.get(key) is not None
    ]


def decision_limits(task):
    ceilings = decision_ceilings(task.root or task)
    if ceilings:
        yield min(ceilings), None
    if task.grant.get("max_spend_usd") is None and task.grant.get("max_decision_spend_usd") is None:
        return
    for limits, branch in decision_branches(task):
        prices = [v for v in (limits.max_spend_usd, limits.max_decision_spend_usd) if v is not None]
        if prices and (not ceilings or min(prices) < min(ceilings)):
            yield min(prices), branch


def price_quote(task, model):
    ceilings = [limit for limit, _ in decision_limits(task)]
    if not ceilings or min(ceilings) <= 0:
        return None
    catalog, available = model_catalog.fetch_model_catalog()
    if available:
        return next((item for item in catalog if item["id"] == pricing_slug(model)), None)
    return None


def reserve(task, model, offer):
    root = task.root or task
    limits = list(decision_limits(task))
    if not limits:
        return None
    balances = []
    for ceiling, branch in limits:
        charged, held, _ = spending(root, branch)
        remaining = ceiling - charged - held
        if remaining <= 0 and not held:
            raise InputValidationError("Task spending allowance exhausted")
        balances.append((remaining, held, branch))
    if (
        not offer
        or not offer.get("context_length")
        or any(offer.get(key) is None for key in ("prompt_price", "completion_price"))
    ):
        raise InputValidationError("The provider has no enforceable price quote for this model")
    prompt, completion = (Decimal(str(offer[key])) for key in ("prompt_price", "completion_price"))
    # Use the advertised full context and maximum completion, including reasoning.
    amount = (
        offer["context_length"] * prompt + effective_max_tokens(model) * completion
    ) / 1_000_000
    waiting = False
    for remaining, held, branch in balances:
        if amount <= remaining:
            continue
        pending = (
            decision_runs(root, branch)
            .filter(
                state="calling",
                lease_until__gt=timezone.now(),
                call_finished_at__isnull=True,
            )
            .values_list("packet__spend_hold__amount_usd", flat=True)
        )
        if held and amount <= remaining + sum(Decimal(value) for value in pending if value):
            waiting = True
            continue
        raise InputValidationError(
            "The maximum model-call charge exceeds the remaining task allowance"
        )
    if waiting:
        raise PendingReservationError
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
    runs = AgentRun.objects.model_decisions().filter(
        task__objective_record_id=root.objective_record_id
    )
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
