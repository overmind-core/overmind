from dataclasses import replace
from unittest.mock import patch
from uuid import uuid4

import pytest
from factories import archive_assignment
from mcp_fixtures import call_tool, mcp_context
from test_research_request_edits import invoke
from test_research_team import assignment

from overbae.core.errors import InputValidationError
from overbae.models import APIToken
from overbae.services import experiment_conversation, research, research_agent, research_questions

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


def question_run():
    run, _ = assignment()
    user = run.created_by
    experiment = archive_assignment(run).revision.experiment
    lead = run.agents.get(parent__isnull=True)
    action, _ = invoke(
        lead,
        "ask_user",
        {
            "questions": [
                {
                    "id": "target",
                    "question": "Which column is the target?",
                    "options": ["outcome", "label"],
                }
            ]
        },
    )
    lead.refresh_from_db()
    return experiment, user, run, lead, action


def test_question_waits_for_answer_and_retries_do_not_duplicate_delivery():
    experiment, user, run, lead, action = question_run()
    assert not research_agent.prepare(lead)
    research.event(run, "unrelated_observation", {"state": "completed"})
    assert not research_agent.prepare(lead)
    question = next(
        row for row in experiment_conversation.conversation(experiment) if row.get("questions")
    )
    assert question["status"] == "question_pending"
    for _ in range(2):
        experiment_conversation.send(
            experiment, user, text="Use outcome", question=action.pk, request_key="answer"
        )
    assert run.events.filter(kind="question_answered").count() == 1
    assert run.events.filter(kind="agent_message", payload__question=str(action.pk)).count() == 1
    assert run.user_messages.filter(text="Use outcome", state="delivered").count() == 1
    assert research_agent.prepare(lead)
    assert lead.state == "ready"
    assert (
        next(
            row for row in experiment_conversation.conversation(experiment) if row.get("questions")
        )["status"]
        == "question_answered"
    )


def test_question_answer_rejects_wrong_id_and_changed_retry():
    experiment, user, run, lead, action = question_run()
    with pytest.raises(InputValidationError, match="no longer"):
        experiment_conversation.send(
            experiment, user, text="label", question=uuid4(), request_key="wrong"
        )
    assert research_questions.pending(run)
    experiment_conversation.send(
        experiment, user, text="label", question=action.pk, request_key="valid"
    )
    with pytest.raises(InputValidationError, match="different"):
        experiment_conversation.send(
            experiment, user, text="outcome", question=action.pk, request_key="valid"
        )


def test_cancelled_question_cannot_resume_a_run_and_retains_interruption():
    experiment, user, run, lead, action = question_run()
    run.state = "cancelled"
    run.save(update_fields=["state"])
    with pytest.raises(InputValidationError, match="no longer"):
        experiment_conversation.send(
            experiment, user, text="label", question=action.pk, request_key="late"
        )
    run.refresh_from_db()
    assert run.state == "cancelled"
    rows = experiment_conversation.conversation(experiment)
    assert next(row for row in rows if row.get("questions"))["status"] == "question_cancelled"
    assert next(row for row in rows if row["id"].endswith(":outcome"))["status"] == "cancelled"


def test_question_answers_share_the_mcp_service_and_project_boundary():
    experiment, user, run, lead, action = question_run()
    values = {
        "assignment": str(run.pk),
        "question": str(action.pk),
        "text": "Use outcome",
        "request_key": "mcp-answer",
    }
    other = mcp_context(permission=["read", "write"])
    refused = call_tool("answer_research_question", values, other)
    assert refused.isError
    token = APIToken(
        user=user,
        project=experiment.project,
        scope={
            "scope": "project",
            "resourceIds": [str(experiment.project_id)],
            "permission": ["read", "write"],
        },
    )
    context = replace(other, user=user, project=experiment.project, token=token)
    with patch("overbae.tasks.research.advance.delay"):
        call_tool("answer_research_question", values, context)
        call_tool("answer_research_question", values, context)
    assert run.events.filter(kind="question_answered").count() == 1
    assert research_questions.pending(run) is None
