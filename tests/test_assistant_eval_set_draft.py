"""The experiment's agent drafts an eval set and stops for a person: nothing is saved, the
draft is checked by the eval-set rules, and a turn no person started cannot draft."""

import pytest
from factories import make_capability, make_project, make_user
from fakes.llm import tool_call

from overbae.models import AssistantInput, EvalSet
from overbae.services.assistant import threads, turn
from overbae.services.experiments import records
from overbae.tasks.assistant import run_turn

pytestmark = [pytest.mark.django_db, pytest.mark.covers("assistant-results")]

POLITE = {
    "name": "Polite",
    "type": "llm",
    "source": "Is the reply polite?",
    "output": "yes_no",
    "options": [{"label": "Yes", "score": 1}, {"label": "No", "score": 0}],
}
SHORT = {
    "name": "Short",
    "type": "deterministic",
    "source": "def evaluate(span):\n    return 1.0",
    "output": "yes_no",
}


def draft(**arguments):
    return tool_call("draft_eval_set", {"summary": "Drafting criteria", **arguments})


@pytest.fixture
def thread(monkeypatch):
    monkeypatch.setattr(run_turn, "delay", lambda *a: None)
    user = make_user()
    project = make_project(member=user)
    return records.create(project, user, name="E").assistant_thread, user


def test_a_draft_waits_for_the_person_and_saves_nothing(fake_llm, thread):
    thread, user = thread
    capability = make_capability(thread.project)
    current = EvalSet.objects.create(
        project=thread.project, capability=capability, name="Replies", criteria=[POLITE]
    )
    wrong = {**POLITE, "options": [{"label": "Sure", "score": 1}, {"label": "No", "score": 0}]}
    fake_llm.stream_rounds(
        [
            ([draft(name="Replies v2", criteria=[wrong], eval_set=str(current.pk))], ""),
            ([draft(name="Replies", criteria=[POLITE], eval_set=str(current.pk))], ""),
            ([draft(name="Replies v2", criteria=[POLITE, SHORT], eval_set=str(current.pk))], ""),
            ([], "Never reached."),
        ]
    )
    threads.send(thread, user, request_key="m", text="Add a length check to the suite.")

    turn.run(thread.pk)

    refused, taken, shown = thread.events.filter(kind="tool_result")
    assert refused.payload["content"]["error"] == "Polite: Yes/no answers are Yes and No."
    assert "exists" in taken.payload["content"]["error"]
    card = shown.presentation["root"]
    assert card["type"] == "EvalSetDraft"
    assert card["criteria"] == [POLITE, {k: v for k, v in SHORT.items() if k != "output"}]
    assert card["capability"] == str(capability.pk)
    assert card["amends"] == {"id": str(current.pk), "name": "Replies", "criteria": [POLITE]}
    assert not thread.events.filter(kind="assistant", payload__text="Never reached.").exists()
    assert list(EvalSet.objects.values_list("name", flat=True)) == ["Replies"]


def test_a_turn_no_person_started_cannot_draft(fake_llm, thread):
    thread, user = thread
    fake_llm.stream_rounds([([draft(name="Checks", criteria=[POLITE])], ""), ([], "Noted.")])
    threads.send(
        thread, user, request_key="n", text="Run 3 ended.", origin=AssistantInput.Origin.RUN
    )

    turn.run(thread.pk)

    (result,) = thread.events.filter(kind="tool_result")
    assert not result.payload["ok"]
    assert "a person's message" in result.payload["content"]["error"]
    assert result.presentation is None
