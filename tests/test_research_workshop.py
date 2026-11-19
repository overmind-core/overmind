import uuid

import pytest
from test_research_experiments import setup_experiment, start

from overbae.core.errors import InputValidationError
from overbae.models import WorkshopWorkspace
from overbae.services import research, research_agent, research_tools, research_workshop
from overbae.services.datasets import land
from overbae.services.research_contract import Workshop

pytestmark = [pytest.mark.django_db, pytest.mark.covers("work-once")]


def test_home_delegation_pins_source_and_retains_downstream_context():
    experiment, user, dataset = setup_experiment()
    assignment = start(experiment, user)
    lead = assignment.agents.get(parent__isnull=True)
    WorkshopWorkspace.objects.create(project=assignment.project, sandbox_id=str(uuid.uuid4()))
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
    research_agent.run_tool(lead, action)
    action.refresh_from_db()
    assert action.state == "completed", action.result
    task = research_workshop.owned(assignment).get()
    assert task.actions.get(sequence=0).receipt["source_cell"] == str(source.pk)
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


def test_workshop_delegation_rejects_sealed_source_and_foreign_task():
    experiment, user, dataset = setup_experiment()
    assignment = start(experiment, user)
    lead = assignment.agents.get(parent__isnull=True)
    assignment.specification["sealed_cells"] = [str(dataset.active_cell.pk)]
    assignment.save(update_fields=["specification"])
    action = research.claim(
        lead,
        "prepare",
        "workshop",
        {
            "operation": "prepare",
            "source_cell": str(dataset.active_cell.pk),
            "objective": "Prepare data",
        },
    )
    with pytest.raises(InputValidationError, match="Sealed"):
        research_workshop.invoke(action, Workshop.model_validate(action.arguments))
    assert not research_workshop.owned(assignment).exists()
    with pytest.raises(InputValidationError, match="owned"):
        research_workshop.invoke(action, Workshop(operation="inspect", task=uuid.uuid4()))
