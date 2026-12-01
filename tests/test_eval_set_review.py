import pytest
from test_research_experiments import setup_experiment, start
from test_research_request_edits import invoke

from overbae.core.errors import InputValidationError
from overbae.models import EvalSet
from overbae.services import experiment_conversation

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]

POLITE = {
    "name": "polite",
    "type": "llm",
    "source": "Is the reply polite?",
    "output": "yes_no",
    "options": [{"label": "Yes", "score": 1.0}, {"label": "No", "score": 0.0}],
}
SHORT = {
    "name": "short",
    "type": "deterministic",
    "source": "def evaluate(span):\n    return len(span.output) < 500\n",
}
DRAFT = {
    "operation": "draft",
    "name": "Support replies",
    "criteria": [POLITE, SHORT],
    "rationale": "The request asks for polite, short replies",
}


def running_lead():
    experiment, user, _ = setup_experiment()
    run = start(experiment, user)
    return experiment, user, run.agents.get(parent__isnull=True)


def review(experiment):
    return next(
        message["eval_set_draft"] | {"status": message["status"]}
        for message in reversed(experiment_conversation.conversation(experiment))
        if "eval_set_draft" in message
    )


def test_a_draft_saves_nothing_until_approved_and_keeps_only_the_users_criteria():
    experiment, user, lead = running_lead()
    request, drafted = invoke(lead, "eval_set", DRAFT)
    assert drafted["state"] == "awaiting_answer"
    assert not EvalSet.objects.filter(project=experiment.project).exists()
    assert review(experiment)["status"] == "question_pending"

    reworded = POLITE | {"source": "Is the reply polite and free of blame?"}
    experiment_conversation.send(
        experiment,
        user,
        question=request.pk,
        text="Approved",
        approved=True,
        criteria=[reworded],
        request_key="decide",
    )
    saved = EvalSet.objects.get(project=experiment.project)
    assert [item["source"] for item in saved.criteria] == [reworded["source"]]
    shown = review(experiment)
    assert shown["status"] == "question_answered" and shown["eval_set"] == str(saved.pk)
    told = lead.assignment.events.filter(kind="agent_message").latest("pk").payload["message"]
    assert str(saved.pk) in told and "dropped: short" in told and "edited: polite" in told


def test_a_rejected_draft_leaves_nothing_behind():
    experiment, user, lead = running_lead()
    request, _ = invoke(lead, "eval_set", DRAFT)
    experiment_conversation.send(
        experiment,
        user,
        question=request.pk,
        text="Too vague",
        approved=False,
        request_key="decide",
    )
    assert not EvalSet.objects.filter(project=experiment.project).exists()
    told = lead.assignment.events.filter(kind="agent_message").latest("pk").payload["message"]
    assert "rejected" in told and "Too vague" in told


def test_an_amendment_is_reviewed_against_the_saved_set_and_a_rejection_drops_it():
    experiment, user, lead = running_lead()
    saved = EvalSet.objects.create(project=experiment.project, name="Replies", criteria=[POLITE])
    amendment = DRAFT | {"eval_set": str(saved.pk), "name": "Replies"}
    request, _ = invoke(lead, "eval_set", amendment)
    shown = review(experiment)
    assert [item["name"] for item in shown["current"]["criteria"]] == ["polite"]
    assert [item["name"] for item in shown["criteria"]] == ["polite", "short"]
    experiment_conversation.send(
        experiment, user, question=request.pk, text="No", approved=False, request_key="decide"
    )
    saved.refresh_from_db()
    assert [item["name"] for item in saved.criteria] == ["polite"]


def test_an_approved_amendment_replaces_the_sets_criteria():
    experiment, user, lead = running_lead()
    saved = EvalSet.objects.create(project=experiment.project, name="Replies", criteria=[POLITE])
    request, _ = invoke(lead, "eval_set", DRAFT | {"eval_set": str(saved.pk), "name": "Replies"})
    experiment_conversation.send(
        experiment, user, question=request.pk, text="Approved", approved=True, request_key="decide"
    )
    saved.refresh_from_db()
    assert [item["name"] for item in saved.criteria] == ["polite", "short"]
    assert EvalSet.objects.filter(project=experiment.project).count() == 1


def test_an_invalid_draft_is_refused_before_it_reaches_the_user():
    _, _, lead = running_lead()
    with pytest.raises(InputValidationError, match="failed validation"):
        invoke(lead, "eval_set", DRAFT | {"criteria": [POLITE | {"options": []}]})
    assert not lead.assignment.events.filter(kind="user_question").exists()
