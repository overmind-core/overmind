import json
from unittest.mock import patch

import pytest
from test_training_campaigns import campaign_setup

from overbae.core.errors import InputValidationError
from overbae.models import TrainingProgram
from overbae.services import experiment_training, research

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


@pytest.mark.parametrize("mismatched_runtime", [False, True])
def test_connected_program_is_retained_once_and_bound_to_the_exact_campaign(
    settings, tmp_path, mismatched_runtime
):
    campaign, _ = campaign_setup(settings, tmp_path)
    assignment = research.initialize(
        campaign.project,
        user=campaign.created_by,
        request_key="program-flow",
        objective="Execute the authored training recipe",
        task={"deliverable": "Trained model"},
        budget={},
    )
    campaign.research_assignment = assignment
    campaign.save(update_fields=["research_assignment"])
    action = research.claim(assignment.agents.get(parent__isnull=True), "campaign", "training", {})
    action.result = {"id": str(campaign.pk)}
    action.experiment_inputs = {
        "model": {"model": "Cloudflare/clef-flash"},
        "program": {
            "files": {"train.py": "from training_runtime import train\ntrain()\n"},
            "manifest": {
                "entrypoint": "train.py",
                "runtime": {"release": "wrong"} if mismatched_runtime else campaign.runtime,
                "objective": "decision",
                "controls": ["stop", "checkpoint", "evaluate"],
                "parameters": {},
            },
        },
    }
    action.save(update_fields=["result", "experiment_inputs"])
    node = {
        "config": {
            "trial": {
                "name": "Retained implementation",
                "rationale": "Use the exact authored implementation",
                "implementation": "Preserve the native runtime and reproducible recipe",
                "procedure": "authored",
                "hyperparameters": {},
                "allocation_usd": 2,
                "max_seconds": 300,
            }
        }
    }
    if mismatched_runtime:
        with pytest.raises(InputValidationError, match="different training runtime"):
            experiment_training.advance(action, node)
        assert not campaign.trials.exists()
        assert not TrainingProgram.objects.exists()
        return
    with patch("overbae.tasks.training_campaigns.advance.delay"):
        first = experiment_training.advance(action, node)
        second = experiment_training.advance(action, node)
    assert first["outputs"] == second["outputs"] == {}
    trial = campaign.trials.get()
    program = TrainingProgram.objects.get()
    assert program.context_id == campaign.context_id
    assert program.files == action.experiment_inputs["program"]["files"]
    assert trial.proposal["program"] == str(program.pk)
    assert trial.proposal["procedure"] == "authored"


def test_agent_training_contracts_do_not_request_money_allocations():
    from overbae.services import experiment_compiler
    from overbae.services.training_campaign_contract import ResearchCampaignDecision

    contracts = experiment_compiler.authoring_contract()
    train = next(item for item in contracts if item["kind"] == "train")
    advertised = json.dumps([train, ResearchCampaignDecision.model_json_schema()])
    assert "max_cost_usd" not in advertised
    assert "allocation_usd" not in advertised
    assert "evaluation_reserve_usd" not in advertised
    assert "max_seconds" in advertised
