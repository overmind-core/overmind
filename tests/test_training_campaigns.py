import json
from datetime import timedelta
from pathlib import Path

import modal
import pytest
from django.utils import timezone
from pydantic import ValidationError
from rest_framework.test import APIClient

from modal_shared.training_release import identity
from overbae.core.errors import InputValidationError
from overbae.models import (
    ContextNode,
    Dataset,
    NativeEvaluationPlan,
    Project,
    ProjectMembership,
    Span,
    TrainingCampaign,
    TrainingCampaignDecision,
    TrainingExecution,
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
    training_preparation,
)
from overbae.services.datasets import land
from overbae.services.training_campaign_contract import (
    CampaignDecision,
    RecipeGeneration,
    TrainingInspection,
    TrialProposal,
)
from overbae.tasks.training_campaigns import advance

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


def campaign_setup(settings, tmp_path, *, with_final=False):
    settings.MEDIA_ROOT = tmp_path
    user = User.objects.create_user(email="campaign@example.test")
    project = Project.objects.create(name="Campaign")
    ProjectMembership.objects.create(user=user, project=project)
    cells = []
    for role in ("train", "development", "final") if with_final else ("train", "development"):
        dataset = Dataset.objects.create(
            project=project, name=role, intent="eval" if role == "final" else "train"
        )
        land.land_rows(
            dataset,
            [
                {
                    "input": {
                        "decision": {
                            "state": f"{role} {i}",
                            "question": "Choose",
                            "kind": "choice",
                            "options": ["yes", "no"],
                        }
                    },
                    "expected_output": {"probabilities": [1, 0]},
                    "decision": {
                        "state": f"{role} {i}",
                        "question": "Choose",
                        "kind": "choice",
                        "options": ["yes", "no"],
                        "target_probabilities": [1, 0],
                        "target_semantics": "categorical_gold",
                        "target_provenance": {"source": "fixture"},
                    },
                }
                for i in range(4)
            ],
            user=user,
        )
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
    campaign, _ = campaign_setup(settings, tmp_path, with_final=True)
    work = research.create(
        campaign.project,
        user=campaign.created_by,
        request_key="research-campaign",
        objective="Train and qualify a decision model",
        task={"deliverable": "A qualified decision model"},
        budget={},
    )
    lead = work.agents.get(parent__isnull=True)
    campaign.research_assignment = work
    campaign.save(update_fields=["research_assignment"])
    allocation = research.claim(lead, "campaign", "campaign_allocation", {}, 10)
    research.complete(allocation, {"campaign": str(campaign.pk)})
    if started:
        training_campaign_agent.claim(campaign)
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
    campaign, _ = campaign_setup(settings, tmp_path)
    work = research.create(
        campaign.project,
        user=campaign.created_by,
        request_key="preparation-repair",
        objective="Recover failed preparation",
        task={"deliverable": "A verified training run"},
        budget={},
    )
    campaign.research_assignment = work
    campaign.save(update_fields=["research_assignment"])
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
        waiting = research_agent.training_evidence(campaign)
        prep.refresh_from_db()
        prep.state = "running"
        prep.save(update_fields=["state"])
        assert research_agent.training_evidence(campaign) == waiting
        prep.state = "ready"
        prep.save(update_fields=["state"])
        assert research_agent.training_evidence(campaign) != waiting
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
        budget={},
    )
    campaign.research_assignment = assignment
    campaign.save(update_fields=["research_assignment"])
    siblings = []
    for key in ("control", "unrelated"):
        sibling = training_campaigns.create(
            campaign.project,
            user=campaign.created_by,
            **{**values, "request_key": key},
        )
        if key == "control":
            sibling.research_assignment = assignment
        sibling.result = {"final_quality": "sealed-score-must-not-be-shared"}
        sibling.save(update_fields=["research_assignment", "result"])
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
    with pytest.raises(InputValidationError, match="no longer admitting"):
        training_campaigns.propose(campaign, proposal=proposal(), request_key="after-selection")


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
