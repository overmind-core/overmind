import uuid
from unittest.mock import patch

import pytest
from fakes.responses_api import ResponsesAPI
from test_research_experiments import setup_experiment, start
from test_workshop_conversation import lose_stream

from overbae.core.errors import InputValidationError
from overbae.models import Cell, Dataset, DatasetPreparation
from overbae.services import (
    execution_mandates,
    research,
    research_agent,
    research_experiments,
    research_tools,
    research_workshop,
)
from overbae.services.datasets import land, partition_plans
from overbae.services.research_contract import Workshop
from overbae.services.workshop_agent import agent, lifecycle, model_stream
from overbae.services.workshop_agent.contracts import StartTask

pytestmark = [pytest.mark.django_db, pytest.mark.covers("work-once")]


@pytest.fixture(autouse=True)
def wakes():
    with patch("overbae.tasks.research.dispatch_wakes.delay"):
        yield


def test_home_delegation_pins_source_and_retains_downstream_context():
    experiment, user, dataset = setup_experiment()
    assignment = start(experiment, user)
    lead = assignment.agents.get(parent__isnull=True)
    source = dataset.active_cell
    action = research.claim(
        lead,
        "prepare",
        "workshop",
        {
            "operation": "prepare",
            "source_cell": str(source.pk),
            "objective": "Prepare decision training examples",
            "downstream_context": "Preserve observed labels",
        },
    )
    research_agent.run_tools(lead)
    action.refresh_from_db()
    lead.refresh_from_db()
    # The delegation stays open, and its author yields, until the Workshop settles.
    assert action.state == "running" and lead.state == "waiting", action.result
    task = research_workshop.owned(assignment).get()
    assert task.actions.get(sequence=0).receipt["source_cell"] == str(source.pk)
    # Nothing ran yet: the worker starts a run for a task that has none.
    assert task.dispatched_at is None
    assert "Preserve observed labels" in task.objective
    assert assignment.specification["objective"] in task.objective
    assert research_workshop.pending(assignment)
    assert research_tools.work_evidence(assignment)["workshop"][0]["task"] == str(task.pk)
    land.land_rows(dataset, [{"input": "new source", "expected_output": "no"}])
    assert task.actions.get(sequence=0).receipt["source_cell"] == str(source.pk)
    retry = research_workshop.invoke(action, Workshop.model_validate(action.arguments))
    assert retry["task"] == str(task.pk)
    assert research_workshop.owned(assignment).count() == 1
    research_workshop.cancel(assignment)
    task.refresh_from_db()
    assert task.desired_state == "cancelled"


def delegate(lead, key, source):
    action = research.claim(
        lead,
        key,
        "workshop",
        {"operation": "prepare", "source_cell": str(source.pk), "objective": "Prepare data"},
    )
    return action, research_tools.invoke(action)


def test_a_new_delegation_replaces_one_whose_model_provider_stopped_answering(monkeypatch):
    monkeypatch.setenv("WORKSHOP_AGENT_MODEL", "test")
    experiment, user, dataset = setup_experiment()
    assignment = start(experiment, user)
    lead = assignment.agents.get(parent__isnull=True)
    first, _ = delegate(lead, "prepare", dataset.active_cell)
    stopped = research_workshop.owned(assignment).get()
    with (
        ResponsesAPI(*[lose_stream] * model_stream.ATTEMPTS) as api,
        model_stream.ModelStream(url=api.url, api_key="test", waits=(0,)) as model,
    ):
        assert agent.run(stopped.pk, model)["state"] == "blocked"
    settled = research_tools.invoke(first)
    assert settled["state"] == "blocked" and "prepare again" in settled["summary"]

    _, replacement = delegate(lead, "prepare again", dataset.active_cell)

    assert replacement["task"] not in {None, str(stopped.pk)}, replacement
    stopped.refresh_from_db()
    assert stopped.desired_state == "cancelled" and stopped.preparation.state == "cancelled"
    assert (
        DatasetPreparation.objects.get(dataset=dataset, state="preparing").request_key
        == f"native:{replacement['task']}"
    )


def test_delegation_answers_when_another_session_is_preparing_the_dataset():
    experiment, user, dataset = setup_experiment()
    assignment = start(experiment, user)
    lead = assignment.agents.get(parent__isnull=True)
    lifecycle.start(
        lifecycle.NativeGrant(assignment.project, user),
        StartTask(dataset=dataset.pk, objective="Remove duplicates", request_key="chat"),
    )

    _, answer = delegate(lead, "prepare", dataset.active_cell)

    assert answer["task"] is None and answer["state"] == "blocked"
    assert "another session" in answer["summary"]
    assert not research_workshop.owned(assignment).exists()


def test_workshop_delegation_refuses_a_sealed_source_and_a_foreign_task():
    experiment, user, dataset = setup_experiment()
    assignment = start(experiment, user)
    lead = assignment.agents.get(parent__isnull=True)
    arguments = {
        "operation": "prepare",
        "source_cell": str(dataset.active_cell.pk),
        "objective": "Prepare data",
    }
    action = research.claim(lead, "prepare", "workshop", arguments)
    prepared = research_workshop.invoke(action, Workshop.model_validate(action.arguments))
    assert research_workshop.owned(assignment).get().pk == uuid.UUID(prepared["task"])
    with pytest.raises(InputValidationError, match="owned"):
        research_workshop.invoke(action, Workshop(operation="inspect", task=uuid.uuid4()))
    # A version the run seals is a final holdout: no agent prepares from its rows.
    assignment.specification["sealed_cells"] = [str(dataset.active_cell.pk)]
    assignment.save(update_fields=["specification"])
    sealed = research.claim(lead, "prepare-sealed", "workshop", arguments)
    with pytest.raises(partition_plans.SealedHoldoutError):
        research_workshop.invoke(sealed, Workshop.model_validate(sealed.arguments))


@pytest.mark.parametrize("source_kind", ["raw_ancestor", "unattached_project_dataset"])
def test_preparation_uses_published_project_sources_beyond_the_attached_cell(source_kind):
    experiment, user, dataset = setup_experiment()
    raw = dataset.active_cell
    prepared = Cell.objects.create(
        dataset=dataset, position=1, title="Earlier preparation", state="ok", fingerprint="a" * 64
    )
    assignment = research_experiments.start(
        experiment,
        user,
        revision=experiment.version,
        request_key="prepared-attachment",
        budget={},
        execution_mandate=execution_mandates.admission(roots=[f"cell:{prepared.pk}"]),
    )
    if source_kind == "unattached_project_dataset":
        other = Dataset.objects.create(
            project=experiment.project, name="Unattached", intent="explore"
        )
        land.land_rows(other, [{"input": "other", "expected_output": "yes"}])
        other.refresh_from_db()
        raw = other.active_cell
    lead = assignment.agents.get(parent__isnull=True)
    _, result = delegate(lead, "selected-source", raw)
    task = research_workshop.owned(assignment).get(pk=result["task"])
    selected, _ = agent.pinned(task)
    assert selected.pk == raw.pk
    assert selected.pk != prepared.pk
    lifecycle.mutation(task)
