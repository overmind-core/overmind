from django.db import transaction

from overbae.core.errors import InputValidationError
from overbae.models import ResearchAssignment
from overbae.services import context_graph, research, research_team


def pending(assignment):
    boundary = (
        assignment.events.filter(kind="resumed")
        .exclude(payload__has_key="automatic")
        .order_by("-pk")
        .first()
    )
    answered = assignment.events.filter(kind="question_answered").values_list(
        "payload__question", flat=True
    )
    return (
        assignment.events.filter(kind="user_question", pk__gt=boundary.pk if boundary else 0)
        .exclude(payload__question__in=answered)
        .order_by("-pk")
        .first()
    )


@transaction.atomic
def ask(action, request):
    assignment = ResearchAssignment.objects.select_for_update().get(pk=action.agent.assignment_id)
    if action.agent.parent_id:
        raise InputValidationError("Only the lead can ask the user a question")
    previous = assignment.events.filter(
        kind="user_question", payload__question=str(action.pk)
    ).first()
    if previous:
        answered = assignment.events.filter(
            kind="question_answered", payload__question=str(action.pk)
        ).first()
        return {**previous.payload, "state": "answered" if answered else "awaiting_answer"}
    if pending(assignment):
        raise InputValidationError("Wait for the answer to the pending question")
    payload = {
        "question": str(action.pk),
        "questions": [item.model_dump(mode="json") for item in request.questions],
    }
    research.event(assignment, "user_question", payload, action.agent)
    research_team.transition(
        action.agent,
        fence=action.agent.lease,
        state="waiting",
        wake={"question": str(action.pk), "after": assignment.deadline.isoformat()},
    )
    return {**payload, "state": "awaiting_answer"}


@transaction.atomic
def answer(assignment, *, question, text, request_key):
    assignment = ResearchAssignment.objects.select_for_update().get(pk=assignment.pk)
    identity = context_graph.fingerprint({"question": str(question), "text": text})
    prior = assignment.events.filter(
        kind="question_answered", payload__request_key=request_key
    ).first()
    if prior:
        if prior.payload["fingerprint"] != identity:
            raise InputValidationError("This answer request key has different arguments")
        return
    entry = pending(assignment)
    if assignment.state != "running" or entry is None or entry.payload["question"] != str(question):
        raise InputValidationError("This question is no longer waiting for an answer")
    owner = assignment.agents.get(parent__isnull=True)
    research.event(
        assignment,
        "question_answered",
        {
            "question": str(question),
            "text": text,
            "request_key": request_key,
            "fingerprint": identity,
        },
        owner,
    )
    research.event(
        assignment,
        "agent_message",
        {
            "sender": "user",
            "recipient": str(owner.pk),
            "message": text,
            "artifacts": [],
            "question": str(question),
        },
        owner,
    )
