from django.db import transaction

from overbae.core.errors import InputValidationError
from overbae.models import EvalSet, ResearchAssignment
from overbae.services import (
    agent_mcp,
    context_graph,
    eval_set_drafts,
    research,
    research_team,
)


def request_boundary(assignment):
    opened = (
        assignment.events.filter(kind="resumed")
        .exclude(payload__has_key="automatic")
        .order_by("-pk")
        .first()
    )
    return opened.pk if opened else 0


def pending(assignment):
    answered = assignment.events.filter(kind="question_answered").values_list(
        "payload__question", flat=True
    )
    return (
        assignment.events.filter(kind="user_question", pk__gt=request_boundary(assignment))
        .exclude(payload__question__in=answered)
        .order_by("-pk")
        .first()
    )


def granted_access(assignment):
    """The access the user approved for the current request; its latest decision governs."""
    requests = assignment.events.filter(
        kind="user_question", payload__has_key="internet_access"
    ).values_list("payload__question", flat=True)
    decision = (
        assignment.events.filter(
            kind="question_answered",
            payload__question__in=list(requests),
            pk__gt=request_boundary(assignment),
        )
        .order_by("-pk")
        .first()
    )
    if decision is None or not decision.payload["approved"]:
        return None
    asked = assignment.events.get(
        kind="user_question", payload__question=decision.payload["question"]
    )
    return {"question": asked.payload["question"], **asked.payload["internet_access"]}


def pause(action, content):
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
    payload = {"question": str(action.pk), **content}
    research.event(assignment, "user_question", payload, action.agent)
    research_team.transition(
        action.agent,
        fence=action.agent.lease,
        state="waiting",
        wake={"question": str(action.pk), "after": assignment.deadline.isoformat()},
    )
    return {**payload, "state": "awaiting_answer"}


@transaction.atomic
def ask(action, request):
    return pause(
        action, {"questions": [item.model_dump(mode="json") for item in request.questions]}
    )


@transaction.atomic
def request_access(action, request):
    for name in request.credentials:
        if not agent_mcp.connected(action.agent.assignment.project, name):
            raise InputValidationError(
                f"{agent_mcp.PRESETS[name]['label']} is not connected to this project. "
                "Request access without it, or ask the user to connect it in Integrations."
            )
    return pause(action, {"questions": [], "internet_access": request.model_dump(mode="json")})


@transaction.atomic
def eval_set(action, request):
    assignment = action.agent.assignment
    project = assignment.project
    if request.operation == "inspect":
        return eval_set_drafts.describe(eval_set_drafts.find(project, request.eval_set))
    if request.operation == "list":
        page = list(
            EvalSet.objects.filter(project=project)
            .select_related("capability")
            .order_by("-created_at", "-pk")[request.offset : request.offset + request.limit + 1]
        )
        return {
            "eval_sets": [eval_set_drafts.describe(item) for item in page[: request.limit]],
            "next_offset": request.offset + request.limit if len(page) > request.limit else None,
        }
    if assignment.events.filter(kind="user_question", payload__question=str(action.pk)).exists():
        return pause(action, {})
    if assignment.trigger_fires.exists():
        raise InputValidationError(
            "A run started by a trigger has nobody to review a draft. Use a saved eval set."
        )
    proposal = eval_set_drafts.draft(
        project,
        assignment.created_by,
        eval_set=request.eval_set,
        name=request.name.strip(),
        description=request.description,
        criteria=[item.model_dump(mode="json", exclude_defaults=True) for item in request.criteria],
    )
    return pause(
        action,
        {"questions": [], "eval_set_draft": {**proposal, "rationale": request.rationale}},
    )


def reviewed(assignment, proposal, criteria, approved, text):
    """Save an approved draft and say what the user decided. A rejected draft was never saved."""
    if approved is not True:
        return {"approved": False}, (
            f"The user rejected the draft of the eval set '{proposal['name']}'. Nothing was "
            f"saved. They replied: {text}"
        )
    kept = proposal["criteria"] if criteria is None else criteria
    if not kept:
        raise InputValidationError("Keep at least one criterion, or reject the draft")
    saved = eval_set_drafts.describe(
        eval_set_drafts.apply(assignment.project, assignment.created_by, proposal, kept)
    )
    drafted = {item["name"]: item for item in proposal["criteria"]}
    names = {item["name"] for item in saved["criteria"]}
    dropped = sorted(set(drafted) - names)
    edited = sorted(
        item["name"]
        for item in saved["criteria"]
        if item["name"] not in drafted or drafted[item["name"]] != item
    )
    message = (
        f"The user approved the eval set '{saved['name']}' ({saved['id']}). It is saved with "
        f"{len(saved['criteria'])} criteria: {', '.join(sorted(names))}."
    )
    if dropped:
        message += f" The user dropped: {', '.join(dropped)}."
    if edited:
        message += f" The user edited: {', '.join(edited)}. Inspect the set for their wording."
    return {
        "approved": True,
        "saved": {"eval_set": saved["id"], "criteria": saved["criteria"]},
    }, message


@transaction.atomic
def answer(assignment, *, question, text, request_key, approved=None, criteria=None):
    assignment = ResearchAssignment.objects.select_for_update().get(pk=assignment.pk)
    identity = context_graph.fingerprint(
        {"question": str(question), "text": text}
        | ({} if approved is None else {"approved": approved})
        | ({} if criteria is None else {"criteria": criteria})
    )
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
    decision = {}
    if "internet_access" in entry.payload:
        # Only the explicit approval opens the network; any other reply leaves it closed.
        decision = {"approved": approved is True}
        text = (
            "Access approved. The workspace restarts with network access on its next call: "
            "files are kept and Python state is fresh."
            if approved is True
            else f"The user did not approve this access request and replied: {text}"
        )
    elif "eval_set_draft" in entry.payload:
        decision, text = reviewed(
            assignment, entry.payload["eval_set_draft"], criteria, approved, text
        )
    elif approved is not None:
        raise InputValidationError("This question is not an access request")
    if criteria is not None and "eval_set_draft" not in entry.payload:
        raise InputValidationError("This question is not an eval set review")
    research.event(
        assignment,
        "question_answered",
        {
            "question": str(question),
            "text": text,
            "request_key": request_key,
            "fingerprint": identity,
            **decision,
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
