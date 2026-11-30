import json
from copy import deepcopy

import pytest
from test_research_training_disclosure import seal
from test_training_campaigns import campaign_setup, decision, proposal

from overbae.core.errors import InputValidationError
from overbae.models import Dataset
from overbae.services import (
    context_graph,
    native_training,
    research,
    research_tools,
    training_agent,
    training_campaign_agent,
    training_campaigns,
    training_execution,
    training_provider,
)
from overbae.services.datasets import land
from overbae.services.training_campaign_contract import CampaignDecision, TrainingInspection

pytestmark = [pytest.mark.django_db, pytest.mark.covers("privacy")]


def retained_neighbor(settings, tmp_path, fake_llm):
    campaign, values = campaign_setup(settings, tmp_path)
    hidden = "development 0"
    answer = CampaignDecision.model_validate(
        {
            "action": "trial",
            "proposal": proposal(
                name=hidden,
                rationale=hidden,
                hyperparameters={**proposal()["hyperparameters"], "seed": 713},
            ),
            "rationale": hidden,
            "evidence": [f"campaign:{campaign.pk}"],
        }
    )
    fake_llm.on(
        lambda request: request.schema_name == "CampaignDecision",
        answer.model_dump_json(exclude_unset=True),
    )
    authored = training_campaign_agent.run(campaign)
    assert authored.state == "completed"
    assert hidden in context_graph.canonical(fake_llm.requests[-1].messages)
    dataset = Dataset.objects.create(
        project=campaign.project, name="Independent development", intent="train"
    )
    land.land_rows(
        dataset, [decision("independent", index) for index in range(4)], user=campaign.created_by
    )
    dataset.refresh_from_db()
    return (
        campaign,
        {
            **values,
            "development_cell": str(dataset.active_cell.pk),
            "request_key": "later-campaign",
        },
        hidden,
    )


def test_parent_bound_planner_does_not_receive_an_ungranted_neighbor_source(
    settings, tmp_path, fake_llm
):
    original, values, hidden = retained_neighbor(settings, tmp_path, fake_llm)
    parent = research.create(
        original.project,
        user=original.created_by,
        request_key="primary-inputs-only",
        objective="Inspect the admitted training data",
        task={"deliverable": "Retained evidence"},
        context_roots=[f"cell:{values['train_cell']}", f"cell:{values['development_cell']}"],
        budget={},
    )
    secondary = original.specification["inputs"]["development"]["cell"]
    with pytest.raises(InputValidationError):
        research_tools.source_cell(parent, secondary)
    campaign = training_campaigns.create(
        original.project, user=original.created_by, research_assignment=parent, **values
    )
    snapshot = deepcopy(campaign.context.manifest)
    assert hidden in context_graph.canonical(snapshot)
    answer = CampaignDecision(
        action="inspect",
        proposal=None,
        inspection=TrainingInspection(kind="data", role="train", limit=1),
        rationale="Inspect the admitted training row",
        evidence=[f"campaign:{campaign.pk}"],
    )
    fake_llm.on(
        lambda request: request.schema_name in {"CampaignDecision", "ResearchCampaignDecision"},
        answer.model_dump_json(exclude_unset=True),
    )
    episode = training_campaign_agent.run(campaign)
    assert episode.state == "completed"
    delivered = context_graph.canonical(fake_llm.requests[-1].messages)
    assert hidden not in delivered
    assert "train 0" in delivered and "independent 0" in delivered
    campaign.context.refresh_from_db()
    assert campaign.context.manifest == snapshot


@pytest.mark.parametrize("boundary", ["stage", "claim", "recover_original"])
def test_retained_program_rechecks_secondary_sources_before_new_provider_intent(
    settings, tmp_path, fake_llm, fake_modal, sft, boundary
):
    original, values, hidden = retained_neighbor(settings, tmp_path, fake_llm)
    campaign = training_campaigns.create(original.project, user=original.created_by, **values)
    answer = CampaignDecision.model_validate(
        {
            "action": "trial",
            "rationale": hidden,
            "proposal": proposal(
                name="Authored candidate",
                rationale=hidden,
                procedure="authored",
                implementation=hidden,
                hyperparameters={**proposal()["hyperparameters"], "seed": 713},
            ),
            "evidence": [f"campaign:{campaign.pk}"],
        }
    )
    fake_llm.on(
        lambda request: request.schema_name == "CampaignDecision",
        answer.model_dump_json(exclude_unset=True),
    )
    episode = training_campaign_agent.run(campaign)
    assert episode.state == "completed"
    assert hidden in context_graph.canonical(fake_llm.requests[-1].messages)
    trial = campaign.trials.get()
    assert native_training.author(trial.job) is None
    author = trial.job.agent_runs.get(reason="setup")
    fake_llm.on(
        lambda request: request.schema_name == "ProgramProposal",
        json.dumps(
            {
                "rationale": hidden,
                "evidence": [f"training_run:{trial.job_id}"],
                "files": [{"path": "train.py", "source": f"print({hidden!r})\n"}],
                "entrypoint": "train.py",
                "controls": ["stop"],
                "checks": ["Retain the pinned inputs"],
                "parameters": {},
            }
        ),
    )
    assert training_agent.run(author).state == "completed"
    assert hidden in context_graph.canonical(fake_llm.requests[-1].messages)
    program = native_training.author(trial.job)
    retained = deepcopy(program.files)
    execution = training_execution.begin(
        trial.job,
        program=program,
        context=program.context,
        request_key="new-provider-intent",
        configuration=trial.job.hyperparameters,
        limits=trial.job.hyperparameters["execution_limits"],
    )
    arguments = {
        "run_id": str(trial.job_id),
        "engine_environment": {
            "UNSLOTH_IMAGE": "default",
            "BASE_MODEL_PATH": "/weights/.base_models/fixture",
        },
        "gpu_type": "H100",
        "gpu_count": 1,
    }
    staged = training_provider.stage(execution, **arguments) if boundary != "stage" else None
    if boundary == "recover_original":
        fake_modal.sandbox_create_error = TimeoutError("Acknowledgement was lost")
        with pytest.raises(TimeoutError):
            training_provider.launch(execution, staged)
        execution.refresh_from_db()
        intent = deepcopy(execution.submission)
        assert intent and not execution.provider_id
    seal(original, original.specification["inputs"]["development"]["cell"])
    training_campaigns.require_readable_inputs(campaign)
    if boundary == "stage":
        before = deepcopy(fake_modal.files)
        with pytest.raises(InputValidationError):
            training_provider.stage(execution, **arguments)
        assert fake_modal.files == before
    elif boundary == "claim":
        with pytest.raises(InputValidationError):
            training_provider.claim(execution, staged)
        execution.refresh_from_db()
        assert not execution.submission
    else:
        recovered = training_provider.reconcile(execution)
        assert recovered.provider_id == next(iter(fake_modal.sandboxes))
        assert recovered.submission["intent_at"] == intent["intent_at"]
        assert len(fake_modal.sandboxes) == 1
    program.refresh_from_db()
    assert program.files == retained
