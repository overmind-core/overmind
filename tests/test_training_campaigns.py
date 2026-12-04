import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from mcp_fixtures import call_tool, mcp_context, training_setup

from overbae.models import FinetuningJob, TrainingCampaign
from overbae.services import training_campaigns, training_monitoring

pytestmark = [pytest.mark.django_db, pytest.mark.covers("training-campaigns")]


def finish(job, loss):
    FinetuningJob.objects.filter(pk=job.pk).update(status=FinetuningJob.Status.SUCCEEDED)
    with patch("overbae.tasks.training_agent.review_check.delay"):
        training_monitoring.ingest(
            job,
            {
                "checks": [
                    {
                        "key": "1:development:10",
                        "attempt": 1,
                        "stream": "development",
                        "step": 10,
                        "state": "completed",
                        "policy_fingerprint": "a" * 64,
                        "sample_fingerprint": "b" * 64,
                        "metrics": {"eval_loss": loss},
                        "coverage": {"expected": 8, "scored": 8},
                    }
                ]
            },
        )


def test_a_campaign_plans_each_run_after_the_last_and_keeps_the_best(settings, fake_llm):
    settings.STRIPE_SECRET_KEY = ""
    context = mcp_context(["read", "write"])
    _, train, _, _ = training_setup(context)
    run = {
        "dataset": str(train.id),
        "cell": str(train.active_cell.id),
        "base_model": "Qwen/Qwen3.5-9B",
        "eval_model_before": False,
        "eval_model_after": False,
    }
    dispatch = Mock(return_value=SimpleNamespace(id="dispatch"))
    with patch("overbae.tasks.finetuning.run_finetuning.apply_async", dispatch):
        started = call_tool(
            "start_training_campaign", {"run": run, "trials": 2, "request_key": "c"}, context
        )
        again = call_tool(
            "start_training_campaign", {"run": run, "trials": 2, "request_key": "c"}, context
        )
        changed = call_tool(
            "start_training_campaign", {"run": run, "trials": 3, "request_key": "c"}, context
        )
    assert not started.isError, started.structuredContent
    assert again.structuredContent["campaign"]["id"] == started.structuredContent["campaign"]["id"]
    assert changed.isError
    campaign = TrainingCampaign.objects.get()
    first = campaign.trials.get().job
    assert dispatch.call_count == 1

    # The newest run still trains: nothing is planned.
    training_campaigns.advance(campaign.pk)
    assert campaign.trials.count() == 1

    finish(first, 1.2)
    fake_llm.on(
        "next run of a training campaign",
        json.dumps(
            {
                "action": "train",
                "learning_rate": 1e-4,
                "epochs": 2,
                "reason": "Development loss 1.20 at 2e-4; a lower rate may reach lower.",
            }
        ),
    )
    with patch("overbae.tasks.finetuning.run_finetuning.apply_async", dispatch):
        training_campaigns.advance(campaign.pk)
    second = campaign.trials.get(index=2)
    # The second run keeps the first run's recipe and changes only the planned values.
    recipe = {
        k: v
        for k, v in first.hyperparameters.items()
        if k not in {"monitoring", "learning_rate", "n_epochs", "epochs", "execution_limits"}
    }
    assert {k: second.job.hyperparameters.get(k) for k in recipe} == recipe
    assert (
        second.job.hyperparameters["learning_rate"],
        second.job.hyperparameters["n_epochs"],
    ) == (1e-4, 2)
    assert second.reason.startswith("Development loss 1.20")
    planned = json.loads(fake_llm.requests[-1].body["messages"][-1]["content"])
    assert planned["runs"][0]["best_development_loss"] == 1.2

    finish(second.job, 0.9)
    training_campaigns.advance(campaign.pk)
    campaign.refresh_from_db()
    assert (campaign.state, campaign.selected_id) == ("completed", second.job_id)
    assert len(fake_llm.requests) == 1

    read = call_tool("get_job", {"kind": "training_campaign", "id": str(campaign.pk)}, context)
    assert read.structuredContent["status"] == "succeeded"
    assert read.structuredContent["details"]["selected_job"] == str(second.job_id)
