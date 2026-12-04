import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from threading import Event

import modal
import pytest
from conftest import frozen_dataset
from django.db import close_old_connections, connections
from django.utils import timezone
from pydantic import ValidationError
from rest_framework.test import APIClient

from modal_shared.training_monitoring import freeze_plan, row_identity
from modal_shared.training_release import identity
from overbae.core.errors import InputValidationError
from overbae.models import (
    Cell,
    ContextNode,
    Dataset,
    FinetuningJob,
    NativeEvaluationPlan,
    Project,
    ProjectMembership,
    Span,
    TrainingCampaign,
    TrainingCampaignDecision,
    TrainingExecution,
    TrainingTrial,
    User,
)
from overbae.services import (
    context_graph,
    native_evaluation,
    native_training,
    research,
    research_agent,
    research_tools,
    training_agent,
    training_campaign_agent,
    training_campaigns,
    training_monitoring,
    training_preparation,
)
from overbae.services.datasets import land, partition_plans
from overbae.services.training_campaign_contract import (
    CampaignDecision,
    RecipeGeneration,
    TrainingInspection,
    TrainingRecipe,
    TrialProposal,
)
from overbae.tasks import training_campaigns as campaign_tasks
from overbae.tasks.training_campaigns import advance

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


def decision(role, index):
    """A row a decision trainer and a decision evaluator can both read."""
    request = {
        "state": f"{role} {index}",
        "question": "Choose",
        "kind": "choice",
        "options": ["yes", "no"],
    }
    return {
        "input": {"decision": request},
        "expected_output": {"probabilities": [1, 0]},
        "decision": {
            **request,
            "target_probabilities": [1, 0],
            "target_semantics": "categorical_gold",
            "target_provenance": {"source": "fixture"},
        },
    }


def campaign_setup(settings, tmp_path, *, with_final=False):
    settings.MEDIA_ROOT = tmp_path
    user = User.objects.create_user(email="campaign@example.test")
    payer = User.objects.create_user(email="campaign-owner@example.test")
    project = Project.objects.create(name="Campaign", owner=payer)
    ProjectMembership.objects.create(user=payer, project=project)
    ProjectMembership.objects.create(user=user, project=project)
    cells = []
    for role in ("train", "development", "final") if with_final else ("train", "development"):
        dataset = Dataset.objects.create(
            project=project, name=role, intent="eval" if role == "final" else "train"
        )
        land.land_rows(dataset, [decision(role, i) for i in range(4)], user=user)
        dataset.refresh_from_db()
        cells.append(dataset.active_cell)
    values = {
        "request_key": "test",
        "task": "Classify decisions",
        "train_cell": str(cells[0].pk),
        "development_cell": str(cells[1].pk),
        "allowed_models": ["Cloudflare/clef-flash"],
        "fixed_recipe": {"hyperparameters": {"seed": 713}},
        "defaults": {"seed": 713, "batch_size": 8, "max_steps": 20},
        "budget": {
            "max_cost_usd": 10,
            "max_seconds": 3600,
            "max_trials": 3,
            "max_decisions": 5,
            "evaluation_reserve_usd": 1,
        },
        "metric": "eval_loss",
        "direction": "minimize",
    }
    if with_final:
        values["final_cell"] = str(cells[2].pk)
    return training_campaigns.create(project, user=user, **values), values


def test_a_campaign_does_not_train_on_rows_held_out_for_its_final_evaluation(settings, tmp_path):
    campaign, values = campaign_setup(settings, tmp_path, with_final=True)
    mixed = Dataset.objects.create(project=campaign.project, name="mixed", intent="train")
    land.land_rows(
        mixed,
        [*(decision("train", i) for i in range(4)), decision("final", 0)],
        user=campaign.created_by,
    )
    mixed.refresh_from_db()
    request = {**values, "request_key": "mixed", "train_cell": str(mixed.active_cell.pk)}
    with pytest.raises(ValueError, match="1 of 5 rows of mixed are also in final"):
        training_campaigns.create(campaign.project, user=campaign.created_by, **request)


def test_campaign_refresh_does_not_reindex_raw_observability(settings, tmp_path):
    first, request = campaign_setup(settings, tmp_path, with_final=True)
    Span.objects.create(
        project=first.project,
        span_id="0123456789abcdef",
        trace_id="a" * 32,
        attributes={"input": "Unrelated production trace"},
    )
    campaign = training_campaigns.create(
        first.project,
        user=first.created_by,
        **{**request, "request_key": "next-campaign"},
    )
    assert not ContextNode.objects.filter(project=first.project, kind="span").exists()
    nodes = {node["reference"]: node for node in campaign.context.manifest["nodes"]}
    assert f"cell:{request['train_cell']}" in nodes
    assert f"cell:{request['development_cell']}" in nodes
    final = ContextNode.objects.get(
        project=first.project, object_id=request["final_cell"], kind="cell"
    )
    assert final.exposure == "final_data"
    assert campaign.context_id != first.context_id


def proposal(**changes):
    return {
        "name": "Candidate",
        "base_model": "Cloudflare/clef-flash",
        "hyperparameters": {"batch_size": 16, "max_steps": 40, "learning_rate": 0.0002},
        "rationale": "Compare a larger batch",
        "parent_trial": None,
        "allocation_usd": 3,
        "max_seconds": 600,
        **changes,
    }


@pytest.mark.parametrize("started", [False, True])
@pytest.mark.parametrize("native", [False, True])
def test_stopping_unstarted_research_campaign_releases_only_unused_allocation(
    settings, tmp_path, started, native
):
    campaign, values = campaign_setup(settings, tmp_path, with_final=True)
    work = research.create(
        campaign.project,
        user=campaign.created_by,
        request_key="research-campaign",
        objective="Train and qualify a decision model",
        task={"deliverable": "A qualified decision model"},
        context_roots=[f"cell:{values[key]}" for key in ("train_cell", "development_cell")],
        sealed_cells=[values["final_cell"]],
        budget={},
    )
    lead = work.agents.get(parent__isnull=True)
    campaign = training_campaigns.create(
        campaign.project,
        user=campaign.created_by,
        research_assignment=work,
        **{**values, "request_key": "owned-allocation"},
    )
    allocation = research.claim(lead, "campaign", "campaign_allocation", {}, 10)
    research.complete(allocation, {"campaign": str(campaign.pk)})
    if started:
        assert training_campaign_agent.claim(campaign) is not None
    action = research.claim(
        lead, "stop", "training", {"operation": "stop", "campaign": str(campaign.pk)}
    )
    if native:
        training_campaigns.stop(campaign)
    else:
        packet = research_tools.invoke(action)
        assert packet["campaign"]["final_evaluation_bound"] is True
    allocation.refresh_from_db()
    assert allocation.cost_usd == (None if started else 0)
    assert allocation.reservation_usd == 10


@pytest.mark.parametrize("fault", ["retryable", "invalid_data", "acknowledged"])
def test_research_retries_only_confirmed_safe_preparation_failures(settings, tmp_path, fault):
    campaign, values = campaign_setup(settings, tmp_path)
    work = research.create(
        campaign.project,
        user=campaign.created_by,
        request_key="preparation-repair",
        objective="Recover failed preparation",
        task={"deliverable": "A verified training run"},
        context_roots=[f"cell:{values[key]}" for key in ("train_cell", "development_cell")],
        budget={},
    )
    campaign = training_campaigns.create(
        campaign.project,
        user=campaign.created_by,
        research_assignment=work,
        **{**values, "request_key": "owned-preparation"},
    )
    trial = training_campaigns.propose(campaign, proposal=proposal(), request_key="failed-trial")
    prep = training_preparation.for_job(trial.job)
    prep.state = "failed"
    prep.error = "Pinned provider release was unavailable"
    prep.report = {"retryable": fault != "invalid_data"}
    prep.save()
    trial.job.status = "failed"
    trial.job.error_message = prep.error
    trial.job.remote_job_id = "acknowledged-call" if fault == "acknowledged" else ""
    trial.job.save(update_fields=["status", "error_message", "remote_job_id"])
    lead = work.agents.get(parent__isnull=True)
    action = research.claim(
        lead,
        "repair",
        "training",
        {
            "operation": "retry_preparation",
            "campaign": str(campaign.pk),
            "arguments": {"trial": str(trial.pk)},
        },
    )
    if fault == "retryable":
        result = research_tools.invoke(action)
        assert result["state"] == "queued"
        assert result["previous"]["error"] == prep.error
        waiting = research_agent.training_wake_evidence(research_agent.training_evidence(campaign))
        prep.refresh_from_db()
        prep.state = "running"
        prep.save(update_fields=["state"])
        assert (
            research_agent.training_wake_evidence(research_agent.training_evidence(campaign))
            == waiting
        )
        prep.state = "ready"
        prep.save(update_fields=["state"])
        assert (
            research_agent.training_wake_evidence(research_agent.training_evidence(campaign))
            != waiting
        )
    else:
        with pytest.raises(InputValidationError):
            research_tools.invoke(action)
    trial.job.refresh_from_db()
    assert trial.job.status == "failed"
    assert trial.job.error_message == "Pinned provider release was unavailable"
    assert campaign.trials.count() == 1


def test_model_provider_outage_preserves_active_campaign_evaluation_until_deadline(
    settings, tmp_path
):
    campaign, _ = campaign_setup(settings, tmp_path, with_final=True)
    work = research.create(
        campaign.project,
        user=campaign.created_by,
        request_key="provider-outage",
        objective="Qualify the selected decision model",
        task={"deliverable": "Qualified model"},
        budget={},
    )
    campaign.research_assignment = work
    campaign.evaluation = NativeEvaluationPlan.objects.create(
        project=campaign.project, final_cell=campaign.final_cell, state="queued"
    )
    campaign.state = "evaluating"
    campaign.save()
    work.state = "blocked"
    work.result = {"reason": "model_provider_unavailable"}
    work.save(update_fields=["state", "result"])
    research_agent.reconcile(work)
    campaign.refresh_from_db()
    campaign.evaluation.refresh_from_db()
    assert campaign.state == "evaluating"
    assert campaign.evaluation.state == "queued"
    work.deadline = timezone.now()
    work.save(update_fields=["deadline"])
    research_agent.reconcile(work)
    campaign.refresh_from_db()
    assert campaign.state == "stopping"


def test_planning_changes_defaults_before_preparation_and_retains_constraints(settings, tmp_path):
    campaign, values = campaign_setup(settings, tmp_path)
    trial = training_campaigns.propose(campaign, proposal=proposal(), request_key="candidate")
    assert trial.job.preparation_id is None
    assert trial.job.hyperparameters["batch_size"] == 16
    assert trial.job.hyperparameters["seed"] == 713
    assert trial.job.hyperparameters["max_steps"] == 40
    assert (
        training_campaigns.propose(campaign, proposal=proposal(), request_key="candidate").pk
        == trial.pk
    )
    with pytest.raises(InputValidationError, match="different training trial"):
        training_campaigns.propose(
            campaign, proposal=proposal(name="Changed"), request_key="candidate"
        )
    campaign.specification["budget"]["max_concurrent_trials"] = 1
    campaign.save(update_fields=["specification"])
    with pytest.raises(InputValidationError, match="concurrency"):
        training_campaigns.propose(campaign, proposal=proposal(), request_key="other")
    trial.job.status = "failed"
    trial.job.save(update_fields=["status"])
    with pytest.raises(InputValidationError, match="Explicit constraint"):
        training_campaigns.propose(
            campaign, proposal=proposal(hyperparameters={"seed": 999}), request_key="bad"
        )
    assert training_campaigns.allowance(campaign)["available_usd"] == 6


def test_failed_trials_and_unknown_planner_usage_keep_their_budget(settings, tmp_path):
    campaign, values = campaign_setup(settings, tmp_path)
    trial = training_campaigns.propose(
        campaign, proposal=proposal(allocation_usd=7), request_key="first"
    )
    trial.job.status = "failed"
    trial.job.save(update_fields=["status"])
    TrainingCampaignDecision.objects.create(
        campaign=campaign,
        revision=1,
        state="failed",
        input={},
        model="fixture",
        reservation_usd=1,
        lease_expires_at=timezone.now(),
    )
    assert training_campaigns.allowance(campaign)["available_usd"] == 1
    with pytest.raises(InputValidationError, match="execution limits"):
        training_campaigns.propose(
            campaign, proposal=proposal(allocation_usd=2), request_key="second"
        )
    assert campaign.trials.count() == 1


def test_platform_comparator_reuses_same_runtime_without_authoring_call(settings, tmp_path):
    campaign, values = campaign_setup(settings, tmp_path)
    trial = training_campaigns.propose(campaign, proposal=proposal(), request_key="static")
    program = native_training.author(trial.job)
    assert "from training_runtime.engine import train" in program.files["train.py"]
    assert not trial.job.agent_runs.exists()
    assert program.context_id == campaign.context_id
    execution = TrainingExecution.objects.create(
        job=trial.job,
        program=program,
        context=campaign.context,
        generation=1,
        request_key="failed-platform",
        request_fingerprint="c" * 64,
        state="failed",
        qualification={},
        limits={},
        configuration={},
    )
    assert native_training.repair_execution(execution) == (None, False)
    assert not trial.job.agent_runs.exists()


def test_campaign_retry_identity_and_tenant_inputs_are_enforced(settings, tmp_path):
    campaign, values = campaign_setup(settings, tmp_path)
    assert (
        training_campaigns.create(campaign.project, user=campaign.created_by, **values).pk
        == campaign.pk
    )
    with pytest.raises(InputValidationError, match="different training campaign"):
        training_campaigns.create(
            campaign.project, user=campaign.created_by, **{**values, "task": "Changed"}
        )
    other = Project.objects.create(name="Other", slug="other")
    with pytest.raises(InputValidationError, match="this project"):
        training_campaigns.create(other, user=campaign.created_by, **values)


def test_planner_selection_cannot_publish_a_failed_or_unmeasured_trial(settings, tmp_path):
    campaign, values = campaign_setup(settings, tmp_path)
    trial = training_campaigns.propose(campaign, proposal=proposal(), request_key="first")
    trial.job.status = "failed"
    trial.job.save(update_fields=["status"])
    with pytest.raises(InputValidationError, match="successful trial"):
        training_campaigns.select(campaign, trial_id=trial.pk)
    trial.job.status = "succeeded"
    trial.job.save(update_fields=["status"])
    with pytest.raises(InputValidationError, match="development evidence"):
        training_campaigns.select(campaign, trial_id=trial.pk)


def test_planner_rejects_invented_evidence_before_creating_work(settings, tmp_path):
    campaign, values = campaign_setup(settings, tmp_path)
    episode = TrainingCampaignDecision.objects.create(
        campaign=campaign,
        revision=1,
        input={"evidence_references": [f"campaign:{campaign.pk}"]},
        model="fixture",
        reservation_usd=1,
        lease_expires_at=campaign.deadline,
    )
    decision = CampaignDecision(
        action="trial",
        proposal=proposal(),
        rationale="Test",
        evidence=["invented"],
    )
    with pytest.raises(InputValidationError, match="retained evidence") as rejected:
        training_campaign_agent.accept(episode, decision, {})
    assert f"campaign:{campaign.pk}" in str(rejected.value)
    assert not campaign.trials.exists()


@pytest.mark.parametrize("boundary", ["unassigned", "other_assignment", "other_project"])
def test_controlled_comparison_cites_only_same_assignment_development(settings, tmp_path, boundary):
    campaign, values = campaign_setup(settings, tmp_path)
    assignment = research.create(
        campaign.project,
        user=campaign.created_by,
        request_key="controlled-comparison",
        objective="Compare recovery against a healthy control",
        task={"deliverable": "Measured recovery"},
        context_roots=[f"cell:{values[key]}" for key in ("train_cell", "development_cell")],
        budget={},
    )
    campaign = training_campaigns.create(
        campaign.project,
        user=campaign.created_by,
        research_assignment=assignment,
        **{**values, "request_key": "owned-comparison"},
    )
    siblings = []
    for key in ("control", "unrelated"):
        sibling = training_campaigns.create(
            campaign.project,
            user=campaign.created_by,
            research_assignment=assignment if key == "control" else None,
            **{**values, "request_key": key},
        )
        sibling.result = {"final_quality": "sealed-score-must-not-be-shared"}
        sibling.save(update_fields=["result"])
        trial = training_campaigns.propose(sibling, proposal=proposal(), request_key=key)
        check = trial.job.validation_runs.create(
            key="1:10",
            attempt=1,
            step=10,
            stream="development",
            state="completed",
            metrics={"eval_loss": 0.2},
            coverage={"expected": 4, "scored": 4},
            receipt_fingerprint="b" * 64,
        )
        siblings.append((sibling, trial, check))
    control, control_trial, control_check = siblings[0]
    unrelated, _, unrelated_check = siblings[1]
    if boundary == "other_assignment":
        unrelated.research_assignment = research.create(
            campaign.project,
            user=campaign.created_by,
            request_key="another-experiment",
            objective="A different research assignment",
            task={"deliverable": "A separate model"},
            budget={},
        )
        unrelated.save(update_fields=["research_assignment"])
    elif boundary == "other_project":
        unrelated.project = Project.objects.create(name="Other", slug="other")
        unrelated.research_assignment = assignment
        unrelated.save(update_fields=["project", "research_assignment"])
    packet = research_tools.campaign_packet(campaign)
    episode = TrainingCampaignDecision.objects.create(
        campaign=campaign,
        revision=1,
        input=packet,
        model="fixture",
        reservation_usd=0,
        lease_expires_at=campaign.deadline,
    )
    decision = CampaignDecision(
        action="inspect",
        proposal=None,
        inspection=TrainingInspection(kind="data"),
        rationale="Inspect the fault input against the retained healthy control",
        evidence=[f"campaign:{control.pk}", f"development:{control_check.pk}"],
    )
    for reference in (f"campaign:{unrelated.pk}", f"development:{unrelated_check.pk}"):
        with pytest.raises(InputValidationError, match="retained evidence"):
            training_campaign_agent.accept(
                episode, decision.model_copy(update={"evidence": [reference]}), {}
            )
    accepted = training_campaign_agent.accept(episode, decision, {})
    assert accepted.result["evidence"] == decision.evidence
    assert accepted.result["inspection"]["result"]["cell"] == values["train_cell"]
    comparison = packet["comparisons"][0]
    assert comparison["trials"][0]["id"] == str(control_trial.pk)
    assert comparison["trials"][0]["development"][0]["metrics"]["eval_loss"] == 0.2
    assert "sealed-score-must-not-be-shared" not in json.dumps(packet["comparisons"])
    assert len(packet["comparisons"]) == 1


def test_planner_runs_before_preparation_with_editable_recipe_and_retained_decision(
    settings, tmp_path, fake_llm
):
    campaign, values = campaign_setup(settings, tmp_path)
    decision = CampaignDecision(
        action="trial",
        proposal=TrialProposal(**proposal()),
        rationale="Larger batch pilot",
        evidence=[f"campaign:{campaign.pk}"],
    )
    fake_llm.on(
        lambda request: request.schema_name == "CampaignDecision",
        lambda request: decision.model_dump_json(exclude_unset=True),
    )
    result = training_campaign_agent.run(campaign)
    assert result.state == "completed"
    trial = campaign.trials.get()
    assert trial.job.hyperparameters["batch_size"] == 16
    assert trial.job.preparation_id is None
    assert result.input["training_data"]["target_mass"] == {"yes": 4, "no": 0}
    next_episode = training_campaign_agent.claim(campaign)
    assert next_episode is not None
    assert next_episode.input["campaign"]["trials"][0]["status"] == "queued"
    assert len(fake_llm.requests) == 1
    assert fake_llm.requests[0].body["max_tokens"] == 6000


def test_branch_requires_verified_compatible_parent_and_does_not_claim_recovery(settings, tmp_path):
    campaign, values = campaign_setup(settings, tmp_path)
    parent = training_campaigns.propose(campaign, proposal=proposal(), request_key="parent")
    parent.job.status = "succeeded"
    parent.job.result = {"artifact_identity": "a" * 64}
    parent.job.save(update_fields=["status", "result"])
    branch = proposal(parent_trial=str(parent.pk), initialization="parent_encoder")
    child = training_campaigns.propose(campaign, proposal=branch, request_key="branch")
    assert child.job_id != parent.job_id
    assert child.proposal["initialization"] == "parent_encoder"
    assert not child.job.executions.exists()
    child.job.status = "failed"
    child.job.save(update_fields=["status"])
    with pytest.raises(InputValidationError, match="adapter architecture"):
        training_campaigns.propose(
            campaign,
            proposal={
                **branch,
                "hyperparameters": {
                    "training_type": {"type": "Lora", "lora_r": 32, "lora_alpha": 64}
                },
            },
            request_key="incompatible",
        )


@pytest.mark.parametrize("selected_step", [0, 20])
def test_selection_matches_the_published_checkpoint_and_freezes_candidate(
    settings, tmp_path, fake_llm, selected_step
):
    campaign, _ = campaign_setup(settings, tmp_path)
    trial = training_campaigns.propose(campaign, proposal=proposal(), request_key="first")
    trial.job.status = "succeeded"
    trial.job.result = {"checkpoint_selection": f"1:{selected_step}"}
    trial.job.save(update_fields=["status", "result"])
    checkpoint = trial.job.retained_checkpoints.create(
        key=f"1:{selected_step}",
        attempt=1,
        step=selected_step,
        state="available",
        identity="a" * 64,
        verification={"reload_verified": True},
    )
    check = trial.job.validation_runs.create(
        key="1:10",
        attempt=1,
        step=10,
        stream="development",
        state="completed",
        metrics={"eval_loss": 0.2},
        coverage={"expected": 4, "scored": 4},
        receipt_fingerprint="b" * 64,
    )
    with pytest.raises(InputValidationError, match="no finite measurement"):
        training_campaigns.select(campaign, trial_id=trial.pk)
    check.step = checkpoint.step
    check.save(update_fields=["step"])

    def finish(request):
        packet = json.loads(request.messages[-1]["content"])
        proof = packet["campaign"]["trials"][0]["selection"]
        assert proof["eligible"]
        assert proof["checkpoint"]["identity"] == checkpoint.identity
        assert proof["checkpoint"]["verification"]["reload_verified"]
        assert proof["development"]["receipt"] == check.receipt_fingerprint
        assert proof["value"] == 0.2
        return CampaignDecision(
            action="finish",
            proposal=None,
            rationale="No more experiments justified",
            evidence=[f"trial:{trial.pk}"],
        ).model_dump_json()

    fake_llm.on(lambda request: request.schema_name == "CampaignDecision", finish)
    episode = training_campaign_agent.run(campaign)
    campaign.refresh_from_db()
    assert campaign.selected_trial_id == trial.pk
    assert campaign.state == "selected"
    assert episode.result["selected_trial"] == str(trial.pk)
    for state in ("selected", "evaluating", "completed"):
        campaign.state = state
        campaign.save(update_fields=["state"])
        replay = training_campaigns.select(campaign, trial_id=str(trial.pk))
        assert replay.state == state
        assert replay.selected_trial_id == trial.pk
        with pytest.raises(InputValidationError, match="Selection requires"):
            training_campaigns.select(campaign, trial_id=str(campaign.pk))
    with pytest.raises(InputValidationError):
        training_campaigns.propose(campaign, proposal=proposal(), request_key="after-selection")
    assert not campaign.trials.filter(request_key="after-selection").exists()


@pytest.mark.parametrize(
    "overrides", [{"context_length": 2048}, {"head_width": 65}, {"head_learning_rate": -1}]
)
def test_unsupported_recipe_is_rejected_before_preparation(settings, tmp_path, overrides):
    campaign, _ = campaign_setup(settings, tmp_path)
    with pytest.raises(InputValidationError):
        training_campaigns.propose(
            campaign,
            proposal=proposal(hyperparameters=overrides),
            request_key="bad",
        )
    assert not campaign.trials.exists()


def test_campaign_stop_cancels_qualification_without_starting_more_work(
    settings, tmp_path, fake_modal
):

    campaign, _ = campaign_setup(settings, tmp_path)
    fake_modal.deploy("evaluation-fixture", "predict", lambda: {}, held=True)
    call = modal.Function.from_name("evaluation-fixture", "predict").spawn()
    plan = NativeEvaluationPlan.objects.create(
        project=campaign.project,
        final_cell_id=campaign.specification["development_cell"],
        state="running",
        calls={"final_candidate": {"state": "running", "id": call.object_id}},
    )
    campaign.evaluation = plan
    campaign.state = "evaluating"
    campaign.save()
    training_campaigns.stop(campaign)
    advance(str(campaign.pk))
    campaign.refresh_from_db()
    plan.refresh_from_db()
    assert campaign.state == "stopped"
    assert plan.state == "cancelled"
    assert fake_modal.cancelled == [(call.object_id, {"terminate_containers": True})]
    assert native_evaluation.ready_stages(plan) == []
    with pytest.raises(InputValidationError, match="cancelled"):
        native_evaluation.resume(plan)


@pytest.mark.covers("recovery")
@pytest.mark.parametrize(("deadline", "settled"), [(-60, True), (600, False)])
def test_a_stopping_campaign_settles_once_a_lost_collectors_call_is_past_its_deadline(
    settings, tmp_path, fake_modal, deadline, settled
):
    campaign, _ = campaign_setup(settings, tmp_path)
    # The call was cancelled, and the worker that observed it never returned its lease.
    plan = NativeEvaluationPlan.objects.create(
        project=campaign.project,
        final_cell_id=campaign.specification["development_cell"],
        state="paused",
        calls={
            "final_base": {
                "state": "cancelled",
                "id": "fc-lost",
                "lease": "held-by-a-lost-worker",
                "provider_deadline_at": (timezone.now() + timedelta(seconds=deadline)).isoformat(),
            }
        },
    )
    campaign.evaluation = plan
    campaign.state = "stopping"
    campaign.save()
    advance(str(campaign.pk))
    campaign.refresh_from_db()
    plan.refresh_from_db()
    assert (plan.state == "cancelled") is settled
    assert (campaign.state == "stopped") is settled


@pytest.mark.parametrize(
    "completion,expected",
    [("complete", "completed"), ("completed_with_issues", "failed"), (None, "failed")],
)
def test_final_qualification_requires_complete_evaluator_evidence(
    settings, tmp_path, completion, expected
):

    campaign, _ = campaign_setup(settings, tmp_path)
    campaign.evaluation = NativeEvaluationPlan.objects.create(
        project=campaign.project,
        final_cell_id=campaign.specification["development_cell"],
        state="completed",
        results={"completion": {"status": completion}},
    )
    campaign.state = "evaluating"
    campaign.save()
    advance(str(campaign.pk))
    campaign.refresh_from_db()
    assert campaign.state == expected
    assert campaign.result["qualification"]["status"] == completion


def test_campaign_rest_request_retries_and_project_scope(settings, tmp_path):

    campaign, values = campaign_setup(settings, tmp_path)
    client = APIClient()
    client.force_authenticate(user=campaign.created_by)
    response = client.post(
        "/api/training-campaigns/", {**values, "project": str(campaign.project_id)}, format="json"
    )
    assert response.status_code == 201
    assert response.data["id"] == str(campaign.pk)
    assert client.get(f"/api/training-campaigns/{campaign.pk}/").status_code == 200
    outsider = User.objects.create_user(email="outsider-campaign@example.test")
    client.force_authenticate(user=outsider)
    assert client.get(f"/api/training-campaigns/{campaign.pk}/").status_code == 404
    assert client.post(f"/api/training-campaigns/{campaign.pk}/stop/").status_code == 404


def test_research_inspection_exposes_qualification_stage_failure_without_final_rows(
    settings, tmp_path
):
    campaign, _ = campaign_setup(settings, tmp_path, with_final=True)
    campaign.evaluation = NativeEvaluationPlan.objects.create(
        project=campaign.project,
        final_cell=campaign.final_cell,
        state="failed",
        error="An evaluation stage stopped",
        calls={
            "final_prepare": {
                "state": "failed",
                "error": "Pinned evaluation runtime is not deployed",
                "receipt": {"rows": [{"input": "sealed example"}]},
            }
        },
    )
    campaign.save(update_fields=["evaluation"])
    qualification = research_tools.campaign_packet(campaign)["final_qualification"]
    assert qualification["stage_failures"] == [
        {
            "stage": "final_prepare",
            "state": "failed",
            "error": "Pinned evaluation runtime is not deployed",
        }
    ]
    assert "sealed example" not in json.dumps(qualification)


@pytest.mark.parametrize("remaining_seconds", [3600, 240])
def test_qualification_starts_once_after_selection_without_leaking_final_inputs(
    settings, tmp_path, remaining_seconds
):
    campaign, values = campaign_setup(settings, tmp_path, with_final=True)
    assert "final_cell" not in campaign.specification
    assert training_campaigns.describe(campaign)["final_evaluation_bound"] is True
    episode = training_campaign_agent.claim(campaign)
    assert values["final_cell"] not in json.dumps(episode.input)
    episode.state = "failed"
    episode.save(update_fields=["state"])
    trial = training_campaigns.propose(campaign, proposal=proposal(), request_key="first")
    trial.job.status = "succeeded"
    trial.job.result = {
        "checkpoint_selection": "1:20",
        "artifact_identity": "a" * 64,
        "model": "modal/fixture-run/final",
    }
    trial.job.save(update_fields=["status", "result"])
    trial.job.retained_checkpoints.create(
        key="1:20",
        attempt=1,
        step=20,
        state="available",
        identity="a" * 64,
        verification={"reload_verified": True},
    )
    trial.job.validation_runs.create(
        key="1:20",
        attempt=1,
        step=20,
        stream="development",
        state="completed",
        metrics={"eval_loss": 0.2},
        coverage={"expected": 4, "scored": 4},
        receipt_fingerprint="b" * 64,
    )
    training_campaigns.select(campaign, trial_id=trial.pk)
    campaign.deadline = timezone.now() + timedelta(seconds=remaining_seconds)
    campaign.save(update_fields=["deadline"])
    qualified = training_campaigns.qualify(campaign)
    assert qualified.state == "evaluating"
    assert qualified.evaluation.final_cell_id == campaign.final_cell_id
    leases = qualified.evaluation.config["resource_leases"]
    preparation = leases["prepare"]
    prediction = leases["predict"]
    assert preparation["compute_usd_per_second"] < prediction["compute_usd_per_second"]
    exposure = sum(
        count * lease["seconds"] * lease["compute_usd_per_second"]
        for count, lease in ((1, preparation), (2, prediction))
    )
    assert exposure <= campaign.specification["budget"]["evaluation_reserve_usd"] * 0.8
    assert prediction["seconds"] > 60
    assert training_campaigns.qualify(campaign).evaluation_id == qualified.evaluation_id


def test_planner_can_spend_its_quote_without_using_pending_call_or_final_time(
    settings, tmp_path, fake_llm
):
    campaign, _ = campaign_setup(settings, tmp_path, with_final=True)

    def decide(request):
        packet = json.loads(request.messages[-1]["content"])
        quote = packet["proposal_allowance"]
        return CampaignDecision(
            action="trial",
            rationale="Use the admitted quote",
            proposal=TrialProposal(
                **proposal(
                    allocation_usd=quote["max_allocation_usd"], max_seconds=quote["max_seconds"]
                )
            ),
            evidence=[f"campaign:{campaign.pk}"],
        ).model_dump_json(exclude_unset=True)

    fake_llm.on(lambda request: request.schema_name == "CampaignDecision", decide)
    episode = training_campaign_agent.run(campaign)
    assert episode.state == "completed"
    trial = campaign.trials.get()
    available = training_campaigns.allowance(campaign)
    assert (
        available["available_usd"] + 1e-8
        >= episode.input["proposal_allowance"]["selection_decision_reserve_usd"]
    )
    assert trial.proposal["max_seconds"] < available["remaining_trial_seconds"]
    assert available["remaining_trial_seconds"] < available["remaining_seconds"]


def test_trial_duration_ceiling_shrinks_without_changing_recipe_or_retry_identity(
    settings, tmp_path
):
    campaign, _ = campaign_setup(settings, tmp_path, with_final=True)
    campaign.deadline = timezone.now() + timedelta(seconds=900)
    campaign.save(update_fields=["deadline"])
    requested = proposal(max_seconds=600)
    trial = training_campaigns.propose(campaign, proposal=requested, request_key="delayed")
    hp = trial.job.hyperparameters
    assert 60 <= hp["runtime_limit_seconds"] <= 300
    assert hp["execution_limits"]["max_seconds"] == hp["runtime_limit_seconds"]
    assert hp["max_steps"] == requested["hyperparameters"]["max_steps"]
    assert trial.proposal["max_seconds"] == 600
    assert (
        training_campaigns.propose(campaign, proposal=requested, request_key="delayed").pk
        == trial.pk
    )
    campaign.deadline = timezone.now() + timedelta(seconds=650)
    campaign.save(update_fields=["deadline"])
    with pytest.raises(InputValidationError, match="execution limits"):
        training_campaigns.propose(campaign, proposal=requested, request_key="too-late")


def test_planning_limit_keeps_best_qualified_model_instead_of_losing_it(settings, tmp_path):
    campaign, _ = campaign_setup(settings, tmp_path)
    trial = training_campaigns.propose(campaign, proposal=proposal(), request_key="candidate")
    trial.job.status = "succeeded"
    trial.job.result = {"checkpoint_selection": "1:20"}
    trial.job.save(update_fields=["status", "result"])
    trial.job.retained_checkpoints.create(
        key="1:20",
        attempt=1,
        step=20,
        state="available",
        identity="a" * 64,
        verification={"reload_verified": True},
    )
    trial.job.validation_runs.create(
        key="1:20",
        attempt=1,
        step=20,
        stream="development",
        state="completed",
        metrics={"eval_loss": 0.2},
        coverage={"expected": 4, "scored": 4},
        receipt_fingerprint="b" * 64,
    )
    campaign.specification["budget"]["max_decisions"] = 1
    campaign.save(update_fields=["specification"])
    TrainingCampaignDecision.objects.create(
        campaign=campaign,
        revision=1,
        state="failed",
        input={},
        model="fixture",
        reservation_usd=1,
        lease_expires_at=timezone.now(),
    )
    assert training_campaign_agent.claim(campaign) is None
    campaign.refresh_from_db()
    assert campaign.state == "selected"
    assert campaign.selected_trial_id == trial.pk


@pytest.mark.parametrize(
    "setting", [{"max_epochs": 3}, {"optimizer": {"name": "adamw"}}, {"learning_rate": "0.001"}]
)
def test_campaign_rejects_settings_that_would_not_execute(settings, tmp_path, setting):
    campaign, _ = campaign_setup(settings, tmp_path)
    with pytest.raises(InputValidationError):
        training_campaigns.propose(
            campaign, proposal=proposal(hyperparameters=setting), request_key="invalid-setting"
        )
    assert not campaign.trials.exists()


def test_campaign_recipe_preserves_epochs_and_omits_unrequested_head_changes(settings, tmp_path):
    campaign, _ = campaign_setup(settings, tmp_path)
    trial = training_campaigns.propose(
        campaign, proposal=proposal(hyperparameters={"n_epochs": 3}), request_key="epochs"
    )
    assert trial.job.hyperparameters["n_epochs"] == 3
    assert "head_width" not in trial.job.hyperparameters
    assert trial.job.hyperparameters["max_steps"] == 20
    assert training_campaigns.describe(campaign)["trials"][0]["accepted_recipe"]["n_epochs"] == 3
    native_training.author(trial.job)
    assert not trial.job.agent_runs.exists()


def test_invalid_campaign_defaults_are_rejected_before_freezing_inputs(settings, tmp_path):
    campaign, values = campaign_setup(settings, tmp_path)
    values["request_key"] = "bad-defaults"
    values["defaults"] = {"max_epochs": 3}
    with pytest.raises(InputValidationError):
        training_campaigns.create(campaign.project, user=campaign.created_by, **values)
    assert type(campaign).objects.filter(project=campaign.project).count() == 1


@pytest.mark.parametrize("metric", ["development_loss", "decision_cross_entropy"])
def test_campaign_rejects_objective_and_policy_names_as_loss_metrics(settings, tmp_path, metric):
    campaign, values = campaign_setup(settings, tmp_path)
    values.update(request_key="invalid-metric", metric=metric)
    with pytest.raises(InputValidationError, match="/eval_loss"):
        training_campaigns.create(campaign.project, user=campaign.created_by, **values)
    assert not TrainingCampaign.objects.filter(
        project=campaign.project, request_key="invalid-metric"
    ).exists()


def test_partial_monitoring_recipe_preserves_campaign_selection_policy(settings, tmp_path):
    campaign, _ = campaign_setup(settings, tmp_path)
    campaign.specification["defaults"]["monitoring"] = {
        "mode": "steps",
        "interval_steps": 10,
        "selection": "development_loss",
        "loss_sample": 4,
    }
    campaign.save(update_fields=["specification"])
    trial = training_campaigns.propose(
        campaign,
        proposal=proposal(hyperparameters={"monitoring": {"interval_steps": 5}}),
        request_key="cadence",
    )
    policy = trial.job.hyperparameters["monitoring"]
    assert policy["interval_steps"] == 5
    assert policy["selection"] == "development_loss"
    assert policy["loss_sample"] == 4


def test_authored_campaign_retains_script_and_qualifying_failure_for_repair(
    settings, tmp_path, fake_llm
):
    campaign, _ = campaign_setup(settings, tmp_path)
    trial = training_campaigns.propose(
        campaign,
        proposal=proposal(
            procedure="authored",
            implementation="Inspect trainable gradients and implement a task-specific optimizer",
        ),
        request_key="authored",
    )
    assert native_training.author(trial.job) is None
    episode = trial.job.agent_runs.get(reason="setup")
    source = "raise RuntimeError('diagnostic fixture; never execute on the API host')\n"
    fake_llm.on(
        lambda request: request.schema_name == "ProgramProposal",
        json.dumps(
            {
                "rationale": "Diagnose gradient flow before training",
                "evidence": [f"training_run:{trial.job_id}"],
                "files": [{"path": "train.py", "source": source}],
                "entrypoint": "train.py",
                "controls": ["stop"],
                "checks": ["Nonzero finite gradients"],
                "parameters": {},
            }
        ),
    )
    assert training_agent.run(episode).state == "completed"
    program = native_training.author(trial.job)
    assert program.files == {"train.py": source}
    assert native_training.author(trial.job).pk == program.pk
    execution = TrainingExecution.objects.create(
        job=trial.job,
        program=program,
        context=program.context,
        generation=1,
        request_key="qualification",
        request_fingerprint="d" * 64,
        state="failed",
        qualification={"error": "invalid optimizer parameter group"},
        limits=trial.job.hyperparameters["execution_limits"],
        configuration=trial.job.hyperparameters,
    )
    assert native_training.repair_execution(execution) == (None, True)
    assert native_training.repair_execution(execution) == (None, True)
    repair = trial.job.agent_runs.get(reason="repair")
    assert repair.input["evidence"]["original_program"]["files"] == program.files
    assert repair.input["evidence"]["qualification_failure"] == execution.qualification
    evidence = training_campaign_agent.execution_evidence(campaign)
    assert evidence[0]["files"] == program.files
    assert evidence[0]["qualification"] == execution.qualification
    assert evidence[0]["timing"]["observed_steps"] is None
    assert evidence[0]["timing"]["compute_lease_seconds"] is None
    assert campaign.trials.count() == 1
    assert trial.job.executions.count() == 1

    execution.submission = {"allowance": {"seconds": 393}}
    execution.save(update_fields=["submission"])
    execution.controls.create(
        request_key="finish-before-resource-expiry",
        fingerprint="b" * 64,
        operation="finish",
        expected_revision=0,
        origin="guard",
        reason="Reserve the remaining lease for publication",
        state="applied",
    )
    evidence = training_campaign_agent.execution_evidence(campaign)[0]
    assert evidence["timing"]["compute_lease_seconds"] == 393
    assert evidence["controls"][0]["origin"] == "guard"
    assert evidence["controls"][0]["reason"] == "Reserve the remaining lease for publication"


def test_authored_campaign_requires_hypothesis_before_admitting_work(settings, tmp_path):
    campaign, _ = campaign_setup(settings, tmp_path)
    with pytest.raises(InputValidationError, match="implementation hypothesis"):
        training_campaigns.propose(
            campaign, proposal=proposal(procedure="authored"), request_key="missing"
        )
    assert not campaign.trials.exists()


def test_engineer_can_inspect_more_data_before_launch_without_exposing_final_data(
    settings, tmp_path
):
    campaign, _ = campaign_setup(settings, tmp_path, with_final=True)
    episode = training_campaign_agent.claim(campaign)
    result = training_campaign_agent.accept(
        episode,
        CampaignDecision(
            action="inspect",
            proposal=None,
            inspection=TrainingInspection(kind="data", role="development", offset=1, limit=2),
            rationale="Inspect supervision before choosing the recipe",
            evidence=[f"campaign:{campaign.pk}"],
        ),
        {"response_cost": 0.01},
    )
    observation = result.result["inspection"]["result"]
    assert observation["cell"] == campaign.specification["inputs"]["development"]["cell"]
    assert len(observation["rows"]) == 2
    assert observation["next_offset"] == 3
    assert observation["rows"][0]["extra"]["decision"]["target_probabilities"] == [1, 0]
    assert result.result["inspection"]["request"]["role"] == "development"
    assert not campaign.trials.exists()
    next_episode = training_campaign_agent.claim(campaign)
    assert "inspection:1" in next_episode.input["evidence_references"]
    assert str(campaign.final_cell_id) not in json.dumps(observation)


def test_inspection_cannot_read_another_campaign_or_arbitrary_host_file(settings, tmp_path):
    campaign, _ = campaign_setup(settings, tmp_path)
    with pytest.raises(ValidationError):
        TrainingInspection(kind="data", role="final")
    with pytest.raises(InputValidationError, match="retained trial"):
        training_campaign_agent.inspect_evidence(
            campaign, TrainingInspection(kind="program", trial=campaign.pk, path="/etc/passwd")
        )


def test_engineer_can_inspect_the_pinned_runtime_before_authoring(settings, tmp_path):
    campaign, _ = campaign_setup(settings, tmp_path)
    root = Path(__file__).resolve().parents[1]
    campaign.runtime = {**identity(root), "environment": "test"}
    campaign.save(update_fields=["runtime"])
    episode = training_campaign_agent.claim(campaign)
    source_path = "overbae/services/sft_assets/decision_readout.py"
    result = training_campaign_agent.accept(
        episode,
        CampaignDecision(
            action="inspect",
            proposal=None,
            inspection=TrainingInspection(kind="runtime", path=source_path, offset=20, limit=200),
            rationale="Read the actual batching contract before changing the loss",
            evidence=[f"campaign:{campaign.pk}"],
        ),
        {"response_cost": 0.01},
    )
    observation = result.result["inspection"]["result"]
    assert observation["source"] == (root / source_path).read_text()[20:220]
    assert observation["next_offset"] == 220
    assert observation["release"] == campaign.runtime["release"]
    assert not campaign.trials.exists()
    next_episode = training_campaign_agent.claim(campaign)
    assert "inspection:1" in next_episode.input["evidence_references"]


def test_runtime_inspection_rejects_host_files_and_different_releases(settings, tmp_path):
    campaign, _ = campaign_setup(settings, tmp_path)
    campaign.runtime = identity(Path(__file__).resolve().parents[1])
    with pytest.raises(InputValidationError, match="catalogue"):
        training_campaign_agent.inspect_evidence(
            campaign, TrainingInspection(kind="runtime", path="/etc/passwd")
        )
    campaign.runtime = {**campaign.runtime, "release": "unavailable-release"}
    with pytest.raises(InputValidationError, match="pinned runtime source"):
        training_campaign_agent.inspect_evidence(campaign, TrainingInspection(kind="runtime"))


def test_runtime_search_locates_an_entrypoint_without_reading_unrelated_pages(settings, tmp_path):
    campaign, _ = campaign_setup(settings, tmp_path)
    root = Path(__file__).resolve().parents[1]
    campaign.runtime = identity(root)
    source_path = "overbae/services/sft_assets/decision_engine.py"
    result = training_campaign_agent.inspect_evidence(
        campaign,
        TrainingInspection(kind="runtime", path=source_path, query="def retain_checkpoint"),
    )
    assert len(result["matches"]) == 1
    match = result["matches"][0]
    page = training_campaign_agent.inspect_evidence(
        campaign,
        TrainingInspection(kind="runtime", path=match["path"], offset=match["offset"], limit=500),
    )
    assert page["source"].startswith("def retain_checkpoint(")
    assert page["offset"] > 8000
    with pytest.raises(InputValidationError, match="catalogue"):
        training_campaign_agent.inspect_evidence(
            campaign, TrainingInspection(kind="runtime", path="/etc/passwd", query="root")
        )
    with pytest.raises(InputValidationError, match="only available"):
        training_campaign_agent.inspect_evidence(
            campaign, TrainingInspection(kind="data", query="final")
        )


@pytest.mark.covers("privacy")
def test_campaign_final_cell_statistics_are_sealed_in_shared_training_context(settings, tmp_path):
    campaign, _ = campaign_setup(settings, tmp_path, with_final=True)
    final = campaign.final_cell
    final.stats = {"sealed_final_class_counts": [99, 1]}
    final.save(update_fields=["stats"])
    context_graph.refresh(campaign.project)
    graph = context_graph.inspect(campaign.project, kind="cell", purpose="training")
    assert "sealed_final_class_counts" not in context_graph.canonical(graph)


def test_campaign_creation_seals_final_statistics_before_refreshing_context(settings, tmp_path):
    original, values = campaign_setup(settings, tmp_path, with_final=True)
    project, user, final = original.project, original.created_by, original.final_cell
    original.delete()
    final.stats = {"private_final_distribution": [99, 1]}
    final.save(update_fields=["stats"])
    campaign = training_campaigns.create(project, user=user, **values)
    packet = training_campaign_agent.claim(campaign).input
    assert "private_final_distribution" not in json.dumps(packet)
    graph = context_graph.inspect(project, kind="cell", purpose="training")
    assert "private_final_distribution" not in context_graph.canonical(graph)


def test_generation_recipe_uses_closed_provider_schema_and_decodes_user_json_schema():
    schema = CampaignDecision.model_json_schema()

    def check(value):
        if isinstance(value, dict):
            if value.get("type") == "object":
                assert value.get("additionalProperties") is False
            for child in value.values():
                check(child)
        elif isinstance(value, list):
            for child in value:
                check(child)

    check(schema)
    recipe = RecipeGeneration(
        kind="json_schema",
        schema='{"type":"object","properties":{"answer":{"type":"integer"}},"required":["answer"]}',
    )
    assert recipe.model_dump(by_alias=True)["schema"]["properties"]["answer"] == {"type": "integer"}

    assert RecipeGeneration.model_validate(recipe.model_dump(by_alias=True)) == recipe


@pytest.mark.parametrize(
    ("stated", "resolved"),
    [
        ({"lora_r": 8}, {"lora_r": 8, "lora_alpha": 16}),
        ({"lora_r": 64, "lora_alpha": 128}, {"lora_r": 64, "lora_alpha": 128}),
        ({"lora_dropout": 0.1}, {"lora_r": 16, "lora_alpha": 32}),
    ],
)
def test_a_stated_rank_brings_its_alpha_and_a_stated_alpha_is_kept(stated, resolved):
    defaults = {"training_type": {"type": "Lora", "lora_r": 16, "lora_alpha": 32}}
    recipe = TrainingRecipe.resolve(defaults, {"training_type": stated})
    assert {key: recipe["training_type"][key] for key in resolved} == resolved


def test_a_stated_alpha_that_is_not_twice_its_rank_is_still_refused():
    with pytest.raises(ValueError, match="twice rank"):
        TrainingRecipe.resolve({}, {"training_type": {"lora_r": 8, "lora_alpha": 32}})


@pytest.mark.django_db(transaction=True)
@pytest.mark.covers("recovery")
def test_expired_campaign_dispatch_does_not_spend_a_decision_or_steal_its_replacement(
    settings, tmp_path, fake_llm, monkeypatch
):
    campaign, _ = campaign_setup(settings, tmp_path)
    published, advanced = [], []
    monkeypatch.setattr(
        campaign_tasks.decide,
        "apply_async",
        lambda args, **options: published.append((args, options)),
    )
    monkeypatch.setattr(campaign_tasks.advance, "delay", lambda *args: advanced.append(args))
    entered, release = Event(), Event()
    received = []
    decision = CampaignDecision(
        action="inspect",
        proposal=None,
        inspection=TrainingInspection(kind="data", role="development", offset=0, limit=2),
        rationale="Inspect two retained development examples",
        evidence=[f"campaign:{campaign.pk}"],
    )

    def held_reply(request):
        received.append(request)
        entered.set()
        assert release.wait(20), "The test did not release the model response"
        return decision.model_dump_json(exclude_unset=True)

    fake_llm.on(lambda request: request.schema_name == "CampaignDecision", held_reply)

    def planner_requests():
        return [
            request for request in fake_llm.requests if request.schema_name == "CampaignDecision"
        ]

    campaign_tasks.schedule_decision(campaign.pk)
    campaign_tasks.schedule_decision(campaign.pk)
    assert len(published) == 1
    (identifier, expired_token), options = published[0]
    assert identifier == str(campaign.pk)
    assert options["expires"] == 300
    assert not campaign.decisions.exists()
    assert not planner_requests()

    campaign.refresh_from_db()
    TrainingCampaign.objects.filter(pk=campaign.pk).update(
        planner_dispatch={
            **campaign.planner_dispatch,
            "expires_at": (timezone.now() - timedelta(seconds=1)).isoformat(),
        }
    )
    campaign_tasks.decide(identifier, expired_token)
    assert not campaign.decisions.exists()
    assert not planner_requests()

    campaign_tasks.schedule_decision(campaign.pk)
    campaign_tasks.schedule_decision(campaign.pk)
    assert len(published) == 2
    (replacement_identifier, replacement_token), _ = published[1]
    assert replacement_identifier == identifier
    assert replacement_token != expired_token
    campaign_tasks.decide(identifier, expired_token)
    campaign.refresh_from_db()
    assert campaign.planner_dispatch["token"] == replacement_token
    assert not campaign.decisions.exists()

    def deliver_replacement():
        close_old_connections()
        try:
            campaign_tasks.decide(identifier, replacement_token)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(deliver_replacement)
        try:
            assert entered.wait(20)
            current = campaign.decisions.get()
            assert current.state == "running"
            assert current.revision == 1
            campaign_tasks.decide(identifier, expired_token)
            campaign_tasks.decide(identifier, replacement_token)
            campaign_tasks.schedule_decision(campaign.pk)
            assert len(published) == 2
            assert campaign.decisions.count() == 1
            assert len(received) == 1
        finally:
            release.set()
        pending.result(timeout=20)

    current.refresh_from_db()
    assert current.state == "completed"
    assert current.result["action"] == "inspect"
    assert len(current.result["inspection"]["result"]["rows"]) == 2
    assert TrainingCampaignDecision.objects.filter(campaign=campaign).count() == 1
    assert len(planner_requests()) == 1
    assert advanced == [(identifier,)]
    assert not campaign.trials.exists()


@pytest.mark.parametrize("prior_state", ["failed", "cancelled"])
def test_shared_preparation_retry_belongs_to_its_current_consumers(settings, tmp_path, prior_state):
    first, values = campaign_setup(settings, tmp_path)
    second = training_campaigns.create(
        first.project, user=first.created_by, **{**values, "request_key": "second"}
    )
    cell = Cell.objects.get(pk=values["train_cell"])
    prep = training_preparation.request_preparation(cell, "Cloudflare/clef-flash", 4096)
    jobs = []
    for campaign in (first, second):
        job = FinetuningJob.objects.create(
            project=first.project,
            dataset=cell.dataset,
            cell=cell,
            triggered_by=first.created_by,
            base_model="Cloudflare/clef-flash",
            status="cancelled",
            preparation=prep,
        )
        TrainingTrial.objects.create(
            campaign=campaign,
            job=job,
            request_key="trial",
            fingerprint="a" * 64,
            proposal={},
            reservation_usd=0,
        )
        jobs.append(job)
    jobs[0].status = prior_state
    jobs[0].save(update_fields=["status"])
    first.state = "stopped"
    first.save(update_fields=["state"])
    prep.state, prep.report = "failed", {"retryable": True}
    prep.submission = {
        "attempt": "first",
        "intent_at": timezone.now().isoformat(),
        "consumers": [str(jobs[0].pk)],
    }
    prep.save()
    assert training_campaigns.unsettled(first)
    assert not training_campaigns.unsettled(second)
    with pytest.raises(ValueError, match="Settle"):
        training_campaigns.require_settled(first)
    prep.submission["exit_confirmed_at"] = timezone.now().isoformat()
    prep.save(update_fields=["submission"])
    training_preparation.retry_preparation(prep)
    jobs[1].status = "queued"
    jobs[1].save(update_fields=["status"])
    assert not training_campaigns.unsettled(first)
    assert training_campaigns.unsettled(second)
    prep.state = "running"
    prep.submission.update(
        attempt="second", intent_at=timezone.now().isoformat(), consumers=[str(jobs[1].pk)]
    )
    prep.save(update_fields=["state", "submission"])
    jobs[1].status = "cancelled"
    jobs[1].save(update_fields=["status"])
    assert not training_campaigns.unsettled(first)
    assert training_campaigns.unsettled(second)


@pytest.mark.covers("measured-facts")
@pytest.mark.parametrize(
    ("difference", "manual"),
    [
        ("loss_sample", False),
        ("generation_sample", False),
        ("generation_protocol", False),
        ("missing_identity", False),
        ("training_recipe", False),
        ("generation_model", False),
        ("loss_model", False),
        ("missing_manifest", False),
        ("generation_protocol", True),
    ],
)
def test_automatic_election_requires_the_metric_sample_and_evaluator(
    settings, tmp_path, difference, manual
):
    original, values = campaign_setup(settings, tmp_path)
    cells = []
    for role in ("train", "development"):
        dataset = frozen_dataset(
            original.project,
            [
                {
                    "messages": [
                        {"role": "user", "content": f"{role} {index}"},
                        {"role": "assistant", "content": f"reply {index}"},
                    ]
                }
                for index in range(4)
            ],
            contract="train",
            name=f"{role}-generation",
        )
        cells.append(dataset.active_cell)
    generation = difference not in {"loss_sample", "loss_model"}
    models = ["Qwen/Qwen3-0.6B", "meta-llama/Llama-3.2-1B-Instruct"]
    campaign = training_campaigns.create(
        original.project,
        user=original.created_by,
        **{
            **values,
            "request_key": "comparable-election",
            "train_cell": str(cells[0].pk),
            "development_cell": str(cells[1].pk),
            "allowed_models": models,
            "metric": "generation/pass_rate" if generation else "eval_loss",
            "direction": "maximize" if generation else "minimize",
        },
    )
    trials, probes = [], []
    for index in range(2):
        policy = {
            "loss_sample": 2 if index and difference == "loss_sample" else 4,
            "target_seconds": 120 if index else 60,
            "generation": {
                "kind": "exact_match",
                "sample": 2 if index and difference == "generation_sample" else 4,
                "normalization": "none"
                if index and difference == "generation_protocol"
                else "strip",
            }
            if generation
            else None,
        }
        trial = training_campaigns.propose(
            campaign,
            proposal=proposal(
                base_model=models[index]
                if difference in {"generation_model", "loss_model"}
                else models[0],
                hyperparameters={
                    "learning_rate": 0.0002 if index else 0.0001,
                    "monitoring": policy,
                },
            ),
            request_key=f"candidate-{index}",
        )
        saved_policy = trial.job.hyperparameters["monitoring"]
        token_offset = 100 * index if difference in {"generation_model", "loss_model"} else 0
        plan = freeze_plan(
            saved_policy,
            [],
            [
                row_identity(
                    {
                        "key": str(row),
                        "input_ids": [row + token_offset],
                        "labels": [row + token_offset],
                    }
                )
                for row in range(4)
            ],
        )
        if not (index and difference == "missing_manifest"):
            training_monitoring.save_plan(trial.job, plan)
        frozen = plan["probes"]
        probes.append(frozen)
        trial.job.status = "succeeded"
        trial.job.result = {"checkpoint_selection": "1:20"}
        trial.job.save(update_fields=["status", "result"])
        trial.job.retained_checkpoints.create(
            key="1:20",
            attempt=1,
            step=20,
            state="available",
            identity=str(index) * 64,
            verification={"reload_verified": True},
        )
        expected = frozen["development"]["actual_rows"]
        generated = frozen.get("generation", {}).get("actual_rows")
        trial.job.validation_runs.create(
            key="1:20",
            attempt=1,
            step=20,
            stream="development",
            state="completed",
            metrics={"eval_loss": 0.2 if index else 0.4}
            | (
                {
                    "generation": {
                        "coverage": 1,
                        "expected": generated,
                        "scored": generated,
                        "pass_rate": 0.9 if index else 0.7,
                    }
                }
                if generation
                else {}
            ),
            coverage={"expected": expected, "scored": expected},
            receipt_fingerprint=str(index + 1) * 64,
            sample_fingerprint=frozen["development"]["fingerprint"],
            policy_fingerprint=context_graph.fingerprint(saved_policy),
            facts={"measurement": "teacher_forced"}
            | (
                {
                    "generation_sample_fingerprint": ""
                    if index and difference == "missing_identity"
                    else frozen["generation"]["fingerprint"]
                }
                if generation
                else {}
            ),
        )
        trials.append(trial)
    if difference in {"generation_model", "loss_model"}:
        assert probes[0]["development"]["indices"] == probes[1]["development"]["indices"]
        assert probes[0]["development"]["fingerprint"] != probes[1]["development"]["fingerprint"]
    elif generation:
        assert probes[0]["development"]["fingerprint"] == probes[1]["development"]["fingerprint"]
    if difference == "generation_protocol":
        assert probes[0]["generation"]["fingerprint"] == probes[1]["generation"]["fingerprint"]
    if manual:
        settled = training_campaigns.select(campaign, trial_id=trials[1].pk)
        assert settled.selected_trial_id == trials[1].pk
        assert settled.result.get("selection") != "best_verified_development_checkpoint"
        return
    settled = training_campaigns.finish(campaign)
    if difference in {"training_recipe", "generation_model"}:
        assert settled.state == "selected"
        assert settled.selected_trial_id == trials[1].pk
        assert settled.result["selection"] == "best_verified_development_checkpoint"
    else:
        assert settled.state == "exhausted"
        assert settled.selected_trial_id is None
        assert settled.result["limitation"] == "incomparable_development_measurements"
        retained = settled.result["selection_comparisons"]
        assert {item["trial"] for item in retained} == {str(trial.pk) for trial in trials}
        if difference == "missing_identity":
            assert "sample" in retained[1]["missing"]
        if difference == "missing_manifest":
            assert "sample_membership" in retained[1]["missing"]


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("role", ["train", "development"])
def test_new_partition_preserves_campaign_reads_and_previously_admitted_work(
    settings, tmp_path, fake_llm, role
):
    campaign, values = campaign_setup(settings, tmp_path)
    inspection = TrainingInspection(kind="data", role=role, offset=0, limit=2)
    reply = CampaignDecision(
        action="inspect",
        proposal=None,
        inspection=inspection,
        rationale="Inspect the retained source examples",
        evidence=[f"campaign:{campaign.pk}"],
    )
    fake_llm.on(
        lambda request: request.schema_name == "CampaignDecision",
        reply.model_dump_json(exclude_unset=True),
    )
    first = training_campaign_agent.run(campaign)
    assert first.state == "completed"
    hidden = f"{role} 0"
    assert hidden in context_graph.canonical(first.result["inspection"]["result"])
    first_result = deepcopy(first.result)
    trial = training_campaigns.propose(
        campaign, proposal=proposal(), request_key="admitted-before-source-sealing"
    )
    queued = training_campaign_agent.claim(campaign)
    assert queued is not None
    assert hidden in context_graph.canonical(
        queued.input["training_data" if role == "train" else "development_data"]
    )
    assert hidden in context_graph.canonical(queued.input["previous_decisions"])
    retained = deepcopy(queued.input)
    snapshot = deepcopy(campaign.context.manifest)
    source = Cell.objects.select_related("dataset").get(pk=values[f"{role}_cell"])
    plan = partition_plans.request_plan(
        campaign.project,
        name="Reserve later final rows",
        request_key="seal-original-campaign-input",
        source_cell=source,
        recipe={"seed": 7, "fractions": {"train": 0.5, "final": 0.5}},
    )
    partition_plans.build(plan.pk)
    plan.refresh_from_db()
    assert plan.state == "completed", plan.error
    calls = len(fake_llm.requests)
    assert training_campaign_agent.run(campaign, episode=queued).state == "completed"
    assert len(fake_llm.requests) == calls + 1
    queued.refresh_from_db()
    assert {key: queued.input[key] for key in retained} == retained
    assert queued.input["disclosure_sources"]["packet"]
    first.refresh_from_db()
    campaign.context.refresh_from_db()
    assert first.result == first_result and campaign.context.manifest == snapshot
    assert hidden in context_graph.canonical(
        training_campaign_agent.inspect_evidence(campaign, inspection)
    )
    assert hidden in context_graph.canonical(training_campaign_agent.data_evidence(campaign, role))
    trial.job.refresh_from_db()
    assert trial.job.status != "cancelled"
    assert campaign.trials.count() == 1


def test_a_development_version_that_does_not_fit_training_is_refused_as_input(settings, tmp_path):
    campaign, values = campaign_setup(settings, tmp_path)
    unfit = Dataset.objects.create(project=campaign.project, name="notes", intent="train")
    land.land_rows(unfit, [{"note": "no messages or decision here"}], user=campaign.created_by)
    unfit.refresh_from_db()
    changed = {**values, "request_key": "unfit", "development_cell": str(unfit.active_cell.pk)}

    with pytest.raises(InputValidationError):
        training_campaigns.create(campaign.project, user=campaign.created_by, **changed)
