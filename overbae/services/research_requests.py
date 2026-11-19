from django.db import transaction
from django.utils import timezone

from overbae.core.errors import InputValidationError
from overbae.models import ResearchAssignment


def current(agent):
    if agent.parent_id or not agent.assignment.experiment_revision_id:
        return None
    return for_assignment(agent.assignment)


def for_assignment(assignment):
    boundary = (
        assignment.events.filter(kind__in=["resumed", "request_received"]).order_by("-pk").first()
    )
    if boundary is None:
        return None
    scope = assignment.events.filter(kind="request_scoped", payload__request=boundary.pk).first()
    return {
        "id": boundary.pk,
        "text": boundary.payload["instructions"],
        "started_at": boundary.created_at,
        "mode": scope.payload["mode"] if scope else "pending",
    }


def permits(agent, tool, arguments):
    if agent.parent_id:
        request = for_assignment(agent.assignment)
        if request and request["mode"] in {"pending", "edit"}:
            return False
    request = current(agent)
    if request is None or request["mode"] == "continue":
        return tool != "request_scope"
    if request["mode"] == "pending":
        return tool == "request_scope"
    if tool == "platform":
        return arguments.get("name") == "get_model_catalog"
    if tool == "experiment":
        return arguments.get("operation") in {"inspect", "patch"}
    return tool in {"history", "inspect_action", "ask_user", "finish"}


@transaction.atomic
def select(action, request):
    # Lock the same owner as resume and finish so a scope cannot straddle requests.
    ResearchAssignment.objects.select_for_update().get(pk=action.agent.assignment_id)
    boundary = current(action.agent)
    if boundary is None or boundary["mode"] != "pending":
        raise InputValidationError("This request already has a scope")
    from overbae.services import research  # Research exposes the shared tool contract.

    research.event(
        action.agent.assignment,
        "request_scoped",
        {"request": boundary["id"], "mode": request.mode, "action": str(action.pk)},
    )
    if request.mode == "continue":
        research.ensure_evaluator(action.agent.assignment)
    return {"request": boundary["id"], "mode": request.mode}


def projection(agent):
    request = current(agent)
    if request is None or request["mode"] == "continue":
        return None
    from overbae.services import research_experiments  # Experiment edits dispatch native tools.

    revision = research_experiments.current_revision(agent.assignment)
    return {
        "request": {key: value for key, value in request.items() if key != "started_at"},
        "experiment": {
            "revision": revision.number,
            "document": research_experiments.inline_models(revision.document),
        },
        "receipts": [
            {
                "id": str(a.pk),
                "tool": a.tool,
                "state": a.state,
                "arguments": a.arguments,
                "result": a.result,
            }
            for a in agent.actions.filter(created_at__gte=request["started_at"])
            .exclude(tool="model")
            .order_by("created_at")
        ],
    }


@transaction.atomic
def finish(action, request):
    from overbae.services import (  # Native completion shares the research lease.
        research,
        research_experiments,
        research_team,
    )

    agent = action.agent
    assignment = ResearchAssignment.objects.select_for_update().get(pk=agent.assignment_id)
    scope = current(agent)
    queued = assignment.user_messages.filter(state="pending").exists()
    receipts = list(
        agent.actions.filter(
            created_at__gte=scope["started_at"],
            tool="experiment",
            arguments__operation="patch",
            state="completed",
        ).order_by("created_at")
    )
    revision = research_experiments.current_revision(assignment)
    if request.outcome == "completed" and (
        not receipts or receipts[-1].result.get("fingerprint") != revision.fingerprint
    ):
        raise InputValidationError("Completion requires a verified saved edit for this request")
    result = {
        **request.model_dump(mode="json"),
        "delivery": "definition",
        "request": scope["id"],
        "revision": revision.number,
        "fingerprint": revision.fingerprint,
        "verified_changes": [receipt.result for receipt in receipts],
    }
    agent = research_team.transition(
        agent,
        fence=agent.lease,
        state="ready" if queued else request.outcome,
        result=result,
        completed_at=None if queued else timezone.now(),
    )
    assignment.state, assignment.result, assignment.completed_at = (
        "running" if queued else request.outcome,
        result,
        None if queued else timezone.now(),
    )
    assignment.save(update_fields=["state", "result", "completed_at"])
    research.event(
        assignment,
        "request_completed",
        {"request": scope["id"], "revision": revision.number, "outcome": request.outcome},
    )
    return agent.result
