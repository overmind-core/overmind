import modal
import pytest
from test_training_campaigns import campaign_setup
from test_training_live_campaign import hypothesis

from modal_shared.stacks import train_function_name
from overbae.core.errors import InputValidationError
from overbae.services import training_campaign_agent, training_campaigns, training_diagnostics
from overbae.services.training_campaign_contract import CampaignDecision, TrainingDiagnostic

pytestmark = [pytest.mark.django_db, pytest.mark.covers("work-once")]


def diagnostic(settings, tmp_path, fake_modal):
    campaign, _ = campaign_setup(settings, tmp_path, with_final=True)
    episode = training_campaign_agent.claim(campaign)
    decision = CampaignDecision(
        action="diagnose",
        hypothesis=hypothesis(),
        proposal=None,
        rationale="Measure class frequencies before fitting",
        evidence=[f"campaign:{campaign.pk}"],
        diagnostic=TrainingDiagnostic(
            source="import json\njson.dump({'counts': {'yes': 4}}, open('/output/result.json', 'w'))\n",
            hypothesis="Check whether minority examples exist",
        ),
    )
    fake_modal.deploy(campaign.runtime["app"], train_function_name("default"), lambda: None)
    return campaign, training_campaign_agent.accept(episode, decision, {"response_cost": 0.01})


def test_diagnostic_runs_once_without_final_data_and_retains_untrusted_results(
    settings, tmp_path, fake_modal
):
    campaign, episode = diagnostic(settings, tmp_path, fake_modal)
    before = training_campaigns.allowance(campaign)["available_usd"]
    assert before == pytest.approx(8.9820875)
    live_episode = training_campaign_agent.claim(campaign)
    assert live_episode is not None
    training_campaign_agent.accept(
        live_episode,
        CampaignDecision(
            action="wait",
            proposal=None,
            rationale="Await measured counts",
            evidence=[f"campaign:{campaign.pk}"],
        ),
        {"response_cost": 0},
    )
    episode = training_diagnostics.advance(episode)
    sandbox = next(iter(fake_modal.sandboxes.values()))
    assert sandbox.options["block_network"] and not sandbox.options["secrets"]
    assert sandbox.options["volumes"]["/evidence"].read_only
    assert set(sandbox.options["volumes"]) == {"/evidence", "/output"}
    saved = episode.result["diagnostic"]["submission"]
    assert set(saved["inputs"]) == {"train", "development"}
    assert all("final" not in path for path in fake_modal.files)
    training_diagnostics.advance(episode)
    assert len(fake_modal.sandboxes) == 1
    volume = saved["volume"]
    fake_modal.files[f"{volume}:output/stdout.txt"] = b"measured counts"
    fake_modal.files[f"{volume}:output/result.json"] = b'{"counts":{"yes":4}}'
    sandbox.exit_code = 0
    episode = training_diagnostics.advance(episode)
    assert episode.state == "completed"
    assert episode.result["diagnostic"]["outcome"]["observations"] == {"counts": {"yes": 4}}
    assert training_campaigns.allowance(campaign)["available_usd"] == before
    following = training_campaign_agent.claim(campaign)
    assert f"diagnostic:{episode.revision}" in following.input["evidence_references"]
    assert not campaign.trials.exists()


def test_diagnostic_lost_acknowledgement_reconciles_and_cancel_closes_provider(
    settings, tmp_path, fake_modal
):
    campaign, episode = diagnostic(settings, tmp_path, fake_modal)
    fake_modal.sandbox_create_error = TimeoutError("lost acknowledgement")
    episode = training_diagnostics.advance(episode)
    assert episode.state == "executing"
    assert "provider_id" not in episode.result["diagnostic"]["submission"]
    fake_modal.sandbox_create_error = None
    episode = training_diagnostics.advance(episode)
    assert len(fake_modal.sandboxes) == 1
    assert episode.result["diagnostic"]["submission"]["provider_id"]
    training_campaigns.stop(campaign)
    training_diagnostics.advance(episode)
    assert next(iter(fake_modal.sandboxes.values())).poll() is not None


@pytest.mark.parametrize("contents", [None, b"[]", b'{"large":"' + b"a" * 64000 + b'"}'])
def test_diagnostic_cannot_claim_success_from_exit_zero_without_bounded_object(
    settings, tmp_path, fake_modal, contents
):
    _, episode = diagnostic(settings, tmp_path, fake_modal)
    episode = training_diagnostics.advance(episode)
    saved = episode.result["diagnostic"]["submission"]
    volume = saved["volume"]
    fake_modal.files[f"{volume}:output/stdout.txt"] = b""
    if contents is not None:
        fake_modal.files[f"{volume}:output/result.json"] = contents
    modal.Sandbox.from_id(saved["provider_id"]).exit_code = 0
    episode = training_diagnostics.advance(episode)
    assert episode.result["diagnostic"]["outcome"]["state"] == "failed"


@pytest.mark.covers("ledger")
def test_diagnostic_does_not_reset_or_overrun_campaign_budget(settings, tmp_path):
    original, values = campaign_setup(settings, tmp_path)
    values["request_key"] = "tight"
    values["budget"].update(max_cost_usd=0.105, evaluation_reserve_usd=0.1)
    campaign = training_campaigns.create(original.project, user=original.created_by, **values)
    with pytest.raises(InputValidationError, match="complete compute lease"):
        training_diagnostics.reserve(
            campaign,
            TrainingDiagnostic(
                source="pass",
                hypothesis="Check counts",
                max_seconds=180,
            ),
        )
    assert not campaign.decisions.exists()
