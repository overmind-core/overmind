import io
import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
from queue import Queue
from random import Random
from threading import Barrier, Event, Lock, Thread
from types import SimpleNamespace
from unittest.mock import patch

import modal
import pytest
from conftest import frozen_dataset
from django.db import close_old_connections, connection, transaction
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient
from test_training_campaigns import campaign_setup, decision, proposal
from test_training_execution import event
from test_training_monitoring_receipts import receipt as monitoring_receipt
from test_training_supervisor import validation

from modal_shared.stacks import train_function_name
from modal_shared.training_monitoring_runtime import Monitor
from overbae.core.errors import InputValidationError
from overbae.models import (
    BillingTelemetry,
    Cell,
    ProjectMembership,
    ResearchAssignment,
    TrainingCampaign,
    TrainingCampaignDecision,
    TrainingExecution,
    User,
)
from overbae.services import (
    billing_ledger,
    deployment,
    execution_mandates,
    experiment_checkpoints,
    experiment_dispatch,
    experiment_engine,
    model_meter,
    native_training,
    research,
    research_agent,
    research_effects,
    research_evidence,
    research_experiments,
    research_tools,
    training_campaign_agent,
    training_campaigns,
    training_cancellation,
    training_diagnostics,
    training_execution,
    training_monitoring,
    training_preparation,
    training_provider,
    training_submission,
    training_supervisor,
)
from overbae.services.context_graph import fingerprint
from overbae.services.datasets import land
from overbae.services.research_contract import Campaign
from overbae.services.training_campaign_contract import (
    CampaignDecision,
    TrainingDiagnostic,
    TrainingInspection,
)
from overbae.tasks import training_campaigns as campaign_tasks
from overbae.tasks.finetuning import observe_finetuning_job
from overbae.tasks.training_campaigns import advance as advance_campaign
from training_runtime import Session
from training_runtime.bridge import Bridge

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


def active_campaign(settings, tmp_path, *, setup=None, research_assignment=None):
    campaign, values = setup or campaign_setup(settings, tmp_path)
    if research_assignment is not None:
        campaign = training_campaigns.create(
            campaign.project,
            user=campaign.created_by,
            research_assignment=research_assignment,
            **{**values, "request_key": "owned-running-trial"},
        )
    trial = training_campaigns.propose(
        campaign,
        proposal=proposal(
            hyperparameters={
                "max_steps": 200,
                "monitoring": {
                    "mode": "steps",
                    "interval_steps": 10,
                    "selection": "development_loss",
                },
            }
        ),
        request_key="initial",
    )
    program = native_training.author(trial.job)
    trial.job.status = "running"
    trial.job.save(update_fields=["status"])
    execution = TrainingExecution.objects.create(
        job=trial.job,
        program=program,
        context=program.context,
        generation=1,
        request_key="running",
        request_fingerprint="f" * 64,
        state="running",
        qualification={"state": "passed"},
        limits=trial.job.hyperparameters["execution_limits"],
        configuration=trial.job.hyperparameters,
        started_at=timezone.now(),
    )
    training_execution.observe(execution, generation=1, events=[validation(1, 0.4)])
    return campaign, execution


@pytest.mark.parametrize("source", ["own_trial", "control_campaign"])
def test_owner_observes_running_trial_and_waits_until_new_evidence(settings, tmp_path, source):
    setup = campaign_setup(settings, tmp_path)
    campaign, values = setup
    assignment = None
    control_trial = None
    if source == "control_campaign":
        assignment = research.create(
            campaign.project,
            user=campaign.created_by,
            request_key="comparison-wakeup",
            objective="Observe the healthy control during recovery",
            task={"deliverable": "Measured comparison"},
            context_roots=[f"cell:{values[key]}" for key in ("train_cell", "development_cell")],
            budget={},
        )
        control = training_campaigns.create(
            campaign.project,
            user=campaign.created_by,
            research_assignment=assignment,
            **{
                **{key: value for key, value in campaign.specification.items() if key != "inputs"},
                "request_key": "healthy-control",
            },
        )
        control_trial = training_campaigns.propose(
            control, proposal=proposal(), request_key="healthy"
        )
    campaign, execution = active_campaign(
        settings, tmp_path, setup=setup, research_assignment=assignment
    )
    episode = training_campaign_agent.claim(campaign)
    assert episode is not None
    assert episode.input["executions"][0]["state"] == "running"
    training_campaign_agent.accept(
        episode,
        CampaignDecision.model_validate(
            {
                "action": "wait",
                "proposal": None,
                "rationale": "Continue while the development objective improves",
                "evidence": [f"campaign:{campaign.pk}"],
            }
        ),
        {"response_cost": 0.01},
    )
    assert training_campaign_agent.claim(campaign) is None
    if control_trial:
        control_trial.job.validation_runs.create(
            key="1:10",
            attempt=1,
            step=10,
            stream="development",
            state="completed",
            metrics={"eval_loss": 0.2},
            coverage={"expected": 4, "scored": 4},
            receipt_fingerprint="b" * 64,
        )
    else:
        training_execution.observe(execution, generation=1, events=[validation(2, 0.3)])
    next_episode = training_campaign_agent.claim(campaign)
    assert next_episode is not None
    assert next_episode.pk != episode.pk
    assert not execution.controls.exists()


def test_campaign_has_one_policy_owner_while_runtime_guards_remain_active(settings, tmp_path):
    _, execution = active_campaign(settings, tmp_path)
    assert training_supervisor.inspect(execution) is None
    assert not execution.job.agent_runs.filter(reason="review").exists()


def test_cancelling_a_trial_requests_termination_without_ending_the_campaign(settings, tmp_path):
    campaign, execution = active_campaign(settings, tmp_path)
    episode = training_campaign_agent.claim(campaign)
    decision = CampaignDecision.model_validate(
        {
            "action": "control",
            "proposal": None,
            "control": {
                "execution": str(execution.pk),
                "expected_revision": execution.revision,
                "operation": "cancel",
            },
            "rationale": "Terminate this trial without requesting recovery",
            "evidence": [f"campaign:{campaign.pk}"],
        }
    )
    training_campaign_agent.accept(episode, decision, {"response_cost": 0.01})
    execution.refresh_from_db()
    campaign.refresh_from_db()
    assert execution.state == "stopping"
    assert campaign.state == "running"
    control = execution.controls.get()
    assert control.operation == "stop"
    assert not control.verification.get("recovery_checkpoint")


def test_owner_can_cite_the_training_measurement_in_its_context(settings, tmp_path):
    campaign, execution = active_campaign(settings, tmp_path)
    training_execution.observe(
        execution,
        generation=1,
        events=[event(2, "metrics", {"loss": 0.35, "grad_norm": 0.7}, step=12)],
    )
    episode = training_campaign_agent.claim(campaign)
    result = training_campaign_agent.accept(
        episode,
        CampaignDecision(
            action="wait",
            proposal=None,
            rationale="Finite optimizer measurements support continuing until fresh validation",
            evidence=[f"observation:{execution.pk}:2"],
        ),
        {"response_cost": 0.01},
    )
    assert result.state == "completed"
    assert not execution.controls.exists()


def test_acknowledged_early_finish_does_not_advertise_optimizer_controls(settings, tmp_path):
    campaign, execution = active_campaign(settings, tmp_path)
    control = training_execution.request_control(
        execution,
        request_key="retain-incumbent",
        expected_revision=0,
        operation="finish",
        arguments={},
        origin="user",
        reason="Retain the verified incumbent after sustained regression",
    )
    training_execution.observe(
        execution,
        generation=1,
        events=[
            event(
                2,
                "command",
                {
                    "id": str(control.pk),
                    "revision": 1,
                    "fingerprint": control.fingerprint,
                    "generation": 1,
                    "configuration": execution.configuration,
                    "at_optimizer_boundary": True,
                    "state": "applied",
                },
                step=12,
            )
        ],
    )
    episode = training_campaign_agent.claim(campaign)
    assert episode.input["executions"][0]["available_controls"] == []
    with pytest.raises(InputValidationError):
        training_execution.request_control(
            execution,
            request_key="late-rate-change",
            expected_revision=1,
            operation="set_learning_rate",
            arguments={"value": 0.00005},
            origin="agent",
            reason="A parameter change cannot affect completed optimizer work",
        )
    assert execution.controls.count() == 1


def test_independent_trial_can_run_alongside_active_trial_with_shared_allowance(settings, tmp_path):
    campaign, _ = active_campaign(settings, tmp_path)
    second = training_campaigns.propose(
        campaign, proposal=proposal(allocation_usd=2), request_key="comparison"
    )
    assert second.job.status == "queued"
    assert training_campaigns.allowance(campaign)["trial_commitment_usd"] == 5


def hypothesis():
    return {
        "question": "Is the observed regression caused by an unstable update size?",
        "mechanism": "Overshooting could increase held-out error",
        "alternatives": ["Sampling noise", "Label distribution mismatch"],
        "prediction": "Lower update size reduces held-out loss over three checks",
        "comparison": "Compare to the pre-change trend and best observed checkpoint",
        "falsification": "Comparable held-out loss remains worse",
        "recovery": "Retain the incumbent and investigate class errors before a new attempt",
    }


def control_decision(campaign, execution, **changes):
    latest = execution.observations.filter(kind="validation").order_by("-sequence").first()
    return CampaignDecision.model_validate(
        {
            "action": "control",
            "proposal": None,
            "hypothesis": hypothesis(),
            "rationale": "Test whether smaller updates arrest a measured held-out regression",
            "evidence": [f"observation:{execution.pk}:{latest.sequence}"],
            "control": {
                "execution": str(execution.pk),
                "expected_revision": execution.revision,
                "operation": "set_learning_rate",
                "value": 0.00005,
                "metric": "eval_loss",
            },
            **changes,
        }
    )


@pytest.mark.parametrize("generation_last", [False, True])
def test_generation_intervention_ignores_interleaved_loss_checks(
    settings, tmp_path, generation_last
):
    campaign, execution = active_campaign(settings, tmp_path)
    generation = event(
        2 if not generation_last else 3,
        "validation",
        {
            "sample_fingerprint": "b" * 64,
            "configuration_revision": 0,
            "metrics": {"generation/accuracy": 0.4},
            "coverage": {"expected": 10, "evaluated": 10, "complete": True},
        },
        step=20,
    )
    loss = validation(3 if not generation_last else 2, 0.3)
    training_execution.observe(
        execution,
        generation=1,
        events=sorted([generation, loss], key=lambda item: item["sequence"]),
    )
    episode = training_campaign_agent.claim(campaign)
    result = control_decision(campaign, execution).model_dump(mode="json")
    result["control"]["metric"] = "generation/accuracy"
    result["evidence"] = [f"observation:{execution.pk}:{generation['sequence']}"]
    training_execution.observe(execution, generation=1, events=[validation(4, 0.2)])
    accepted = training_campaign_agent.accept(episode, CampaignDecision.model_validate(result), {})
    control = execution.controls.get(pk=accepted.result["control_id"])
    assert control.verification["metric"] == "generation/accuracy"
    assert control.verification["before"] == 0.4


def test_live_intervention_retains_hypothesis_receipt_and_incumbent_comparison(settings, tmp_path):
    campaign, execution = active_campaign(settings, tmp_path)
    training_execution.observe(execution, generation=1, events=[validation(2, 0.7)])
    episode = training_campaign_agent.claim(campaign)
    accepted = training_campaign_agent.accept(
        episode, control_decision(campaign, execution), {"response_cost": 0.01}
    )
    control = execution.controls.get()
    investigation = campaign.investigations.get()
    assert control.verification["investigation"] == str(investigation.pk)
    assert control.verification["incumbent"]["value"] == 0.4
    assert accepted.result["control_id"] == str(control.pk)
    receipt = event(
        3,
        "command",
        {
            "id": str(control.pk),
            "revision": 1,
            "fingerprint": control.fingerprint,
            "generation": 1,
            "configuration": {**execution.configuration, "learning_rate": 0.00005},
            "at_optimizer_boundary": True,
            "state": "applied",
        },
        step=21,
    )
    training_execution.observe(
        execution,
        generation=1,
        events=[
            receipt,
            validation(4, 0.6, revision=1),
            validation(5, 0.55, revision=1),
            validation(6, 0.5, revision=1),
        ],
    )
    training_supervisor.verify_controls(execution)
    control.refresh_from_db()
    assert control.verification["outcome"] == "improved"
    assert control.verification["incumbent_comparison"]["outcome"] == "worse"
    assert control.verification["causal_benefit"] == "unmeasured"
    summary = training_campaigns.describe(campaign)["engineering_outcome"]
    observed = summary["interventions"][0]
    assert observed["job"] == str(execution.job_id)
    assert observed["applied"] is True
    assert observed["before"] == control.verification["before"]
    assert observed["after"] == control.verification["after"]
    assert observed["outcome"] == "improved"
    assert observed["incumbent_comparison"]["outcome"] == "worse"
    assert observed["causal_benefit"] == "unmeasured"
    assert summary["final_qualification"] is None
    episode = training_campaign_agent.claim(campaign)
    training_campaign_agent.accept(
        episode,
        CampaignDecision(
            action="conclude",
            proposal=None,
            rationale="The run recovered locally but remains below its incumbent",
            evidence=[f"control:{control.pk}"],
            conclusion={
                "investigation": str(investigation.pk),
                "outcome": "contradicted",
                "findings": "Loss improved from 0.7 to 0.55, still worse than 0.4",
                "next_action": "Preserve the incumbent and inspect class-level errors",
            },
        ),
        {"response_cost": 0.01},
    )
    investigation.refresh_from_db()
    assert investigation.state == "resolved"
    assert investigation.result["outcome"] == "contradicted"


@pytest.mark.parametrize("loss", [0.8, 0.6])
@pytest.mark.parametrize("metric", ["eval_loss", "/eval_loss"])
def test_monitor_can_correct_while_comparable_checks_arrive(settings, tmp_path, loss, metric):
    campaign, execution = active_campaign(settings, tmp_path)
    training_execution.observe(execution, generation=1, events=[validation(2, 0.7)])
    episode = training_campaign_agent.claim(campaign)
    planned = control_decision(campaign, execution)
    planned.control.metric = metric
    training_execution.observe(execution, generation=1, events=[validation(3, loss)])
    training_campaign_agent.accept(episode, planned, {"response_cost": 0.01})
    control = execution.controls.get()
    assert control.verification["before"] == loss
    assert control.verification["after_sequence"] == 3
    assert control.verification["reviewed_sequence"] == 2
    receipt = event(
        4,
        "command",
        {
            "id": str(control.pk),
            "revision": 1,
            "fingerprint": control.fingerprint,
            "generation": 1,
            "configuration": {**execution.configuration, "learning_rate": 0.00005},
            "at_optimizer_boundary": True,
            "state": "applied",
        },
        step=31,
    )
    training_execution.observe(
        execution,
        generation=1,
        events=[
            receipt,
            validation(5, 0.5, revision=1),
            validation(6, 0.45, revision=1),
            validation(7, 0.42, revision=1),
        ],
    )
    training_supervisor.verify_controls(execution)
    control.refresh_from_db()
    assert control.verification["outcome"] == "improved"
    assert control.verification["incumbent_comparison"]["outcome"] == "worse"


@pytest.mark.parametrize("change", ["sample", "coverage", "metric", "recovered", "window"])
def test_monitor_rejects_changed_evidence_or_insufficient_verification_time(
    settings, tmp_path, change
):
    campaign, execution = active_campaign(settings, tmp_path)
    training_execution.observe(execution, generation=1, events=[validation(2, 0.7)])
    episode = training_campaign_agent.claim(campaign)
    planned = control_decision(campaign, execution)
    arriving = validation(3, 0.8)
    if change == "sample":
        arriving["payload"]["sample_fingerprint"] = "b" * 64
    elif change == "coverage":
        arriving["payload"]["coverage"] = {"expected": 10, "evaluated": 9, "complete": False}
    elif change == "metric":
        arriving["payload"]["metrics"] = {"other": 0.8}
    elif change == "recovered":
        arriving["payload"]["metrics"]["eval_loss"] = 0.4
    events = [arriving]
    if change == "window":
        events.append(event(4, "metrics", {"train_loss": 0.6}, step=195))
    training_execution.observe(execution, generation=1, events=events)
    with pytest.raises(InputValidationError):
        training_campaign_agent.accept(episode, planned, {"response_cost": 0.01})
    assert not execution.controls.exists()


@pytest.mark.parametrize(
    "case", ["no_hypothesis", "no_measurement", "fresh_observation", "stale_revision", "stopped"]
)
def test_live_control_rejects_unfounded_or_stale_intervention(settings, tmp_path, case):
    campaign, execution = active_campaign(settings, tmp_path)
    episode = training_campaign_agent.claim(campaign)
    decision = control_decision(campaign, execution)
    if case == "no_hypothesis":
        decision.hypothesis = None
    elif case == "no_measurement":
        decision.control.metric = "unobserved_accuracy"
    elif case == "fresh_observation":
        training_execution.observe(execution, generation=1, events=[validation(2, 0.2)])
    elif case == "stale_revision":
        execution.revision = 1
        execution.save(update_fields=["revision"])
    else:
        campaign.state = "stopping"
        campaign.save(update_fields=["state"])
    with pytest.raises(InputValidationError):
        training_campaign_agent.accept(episode, decision, {"response_cost": 0.01})
    assert not execution.controls.exists()
    assert not campaign.investigations.exists()


def test_live_planning_limit_preserves_active_work_and_does_not_launch_more_calls(
    settings, tmp_path
):
    campaign, execution = active_campaign(settings, tmp_path)
    episode = training_campaign_agent.claim(campaign)
    training_campaign_agent.accept(
        episode,
        CampaignDecision(
            action="wait",
            proposal=None,
            rationale="Allow the healthy run to continue",
            evidence=[f"campaign:{campaign.pk}"],
        ),
        {"response_cost": 0.01},
    )
    campaign.specification["budget"]["max_decisions"] = 1
    campaign.save(update_fields=["specification"])
    training_execution.observe(execution, generation=1, events=[validation(2, 0.2)])
    assert training_campaign_agent.claim(campaign) is None
    campaign.refresh_from_db()
    assert campaign.state == "running"
    assert not execution.controls.exists()


def test_an_intervention_cannot_be_closed_before_its_verification_checks(settings, tmp_path):
    campaign, execution = active_campaign(settings, tmp_path)
    episode = training_campaign_agent.claim(campaign)
    training_campaign_agent.accept(
        episode, control_decision(campaign, execution), {"response_cost": 0.01}
    )
    investigation = campaign.investigations.get()
    training_execution.observe(execution, generation=1, events=[validation(2, 0.5)])
    episode = training_campaign_agent.claim(campaign)
    with pytest.raises(InputValidationError, match="awaiting comparable"):
        training_campaign_agent.accept(
            episode,
            CampaignDecision(
                action="conclude",
                proposal=None,
                rationale="Check the result",
                evidence=[f"control:{execution.controls.get().pk}"],
                conclusion={
                    "investigation": str(investigation.pk),
                    "outcome": "supported",
                    "findings": "Expected benefit",
                    "next_action": "Continue",
                },
            ),
            {"response_cost": 0.01},
        )
    investigation.refresh_from_db()
    assert investigation.state == "open"


def test_wait_wakes_for_control_verification_even_without_a_new_optimizer_step(settings, tmp_path):
    campaign, execution = active_campaign(settings, tmp_path)
    episode = training_campaign_agent.claim(campaign)
    training_campaign_agent.accept(
        episode, control_decision(campaign, execution), {"response_cost": 0.01}
    )
    control = execution.controls.get()
    assert training_campaign_agent.claim(campaign) is None
    control.state = "rejected"
    control.verification = {**control.verification, "state": "measured", "outcome": "inconclusive"}
    control.save(update_fields=["state", "verification"])
    assert training_campaign_agent.claim(campaign) is not None


@pytest.mark.parametrize("outcome", ["supported", "inconclusive"])
def test_incomplete_measurements_cannot_be_promoted_to_a_supported_intervention(
    settings, tmp_path, outcome
):
    campaign, execution = active_campaign(settings, tmp_path)
    training_campaign_agent.accept(
        training_campaign_agent.claim(campaign),
        control_decision(campaign, execution),
        {"response_cost": 0.01},
    )
    control = execution.controls.get()
    investigation = campaign.investigations.get()
    training_execution.observe(
        execution,
        generation=1,
        events=[
            event(
                2,
                "command",
                {
                    "id": str(control.pk),
                    "revision": 1,
                    "fingerprint": control.fingerprint,
                    "generation": 1,
                    "configuration": {**execution.configuration, "learning_rate": 0.00005},
                    "at_optimizer_boundary": True,
                    "state": "applied",
                },
                step=11,
            ),
            validation(3, 0.3, revision=1),
            validation(4, 0.2, revision=1),
        ],
    )
    finish = training_execution.request_control(
        execution,
        request_key="finish-within-allowance",
        expected_revision=1,
        operation="finish",
        arguments={},
        origin="guard",
        reason="Preserve the model within the remaining allowance",
    )
    execution.refresh_from_db()
    training_execution.observe(
        execution,
        generation=1,
        events=[
            event(
                5,
                "command",
                {
                    "id": str(finish.pk),
                    "revision": 2,
                    "fingerprint": finish.fingerprint,
                    "generation": 1,
                    "configuration": execution.configuration,
                    "at_optimizer_boundary": True,
                    "state": "applied",
                },
                step=41,
            )
        ],
    )
    training_supervisor.verify_controls(execution)
    episode = training_campaign_agent.claim(campaign)
    decision = CampaignDecision(
        action="conclude",
        proposal=None,
        rationale="Assess the available post-intervention measurements",
        evidence=[f"control:{control.pk}"],
        conclusion={
            "investigation": str(investigation.pk),
            "outcome": outcome,
            "findings": "Two fresh checks improved before the resource guard ended fitting",
            "next_action": "Retain the model with the verification limitation",
        },
    )
    if outcome == "supported":
        with pytest.raises(InputValidationError, match="inconclusive"):
            training_campaign_agent.accept(episode, decision, {"response_cost": 0.01})
    else:
        training_campaign_agent.accept(episode, decision, {"response_cost": 0.01})
    investigation.refresh_from_db()
    assert investigation.state == ("open" if outcome == "supported" else "resolved")


def accept_wait(episode):
    training_campaign_agent.accept(
        episode,
        CampaignDecision(
            action="wait",
            proposal=None,
            rationale="Await fresh evidence",
            evidence=[f"campaign:{episode.campaign_id}"],
        ),
        {"response_cost": 0.01},
    )


def checkpoint(execution, sequence, step):
    return event(
        sequence,
        "checkpoint",
        {
            "path": f"workspace/recovery/checkpoint-{step}",
            "retention": "immutable",
            "program": execution.program.fingerprint,
            "data": execution.job.cell.fingerprint,
            "configuration": execution.configuration,
            "revision": execution.revision,
            "step": step,
            "total_steps": 200,
            "manifest": {
                "files": {
                    name: {"bytes": 12345, "sha256": "a" * 64}
                    for name in [
                        "optimizer.pt",
                        "scheduler.pt",
                        "trainer_state.json",
                        "rng_state.pth",
                    ]
                }
            },
        },
        step=step,
    )


@pytest.mark.parametrize(
    "cancel,acknowledged,exhausted",
    [(False, True, False), (True, True, False), (False, False, False), (False, True, True)],
)
def test_campaign_rollback_waits_for_exit_requalifies_and_verifies_resumed_training(
    settings, tmp_path, fake_modal, cancel, acknowledged, exhausted
):
    campaign, execution = active_campaign(settings, tmp_path)
    release = execution.program.manifest["runtime"]
    fake_modal.deploy(release["app"], train_function_name("default"), lambda: None)
    execution.state = "qualified"
    execution.save(update_fields=["state"])
    package = training_provider.stage(
        execution,
        run_id="campaign-recovery",
        engine_environment={
            "UNSLOTH_IMAGE": "default",
            "BASE_MODEL_PATH": "/weights/.base_models/fixture",
            "LEARNING_RATE": "0.0002",
        },
        gpu_type="H100",
        gpu_count=1,
    )
    provider = training_provider.launch(execution, package)
    execution = training_execution.observe(
        execution,
        generation=1,
        events=[
            event(2, "state", {"state": "running"}),
            checkpoint(execution, 3, 10),
            validation(4, 1.2),
        ],
    )
    retained = execution.job.retained_checkpoints.get(step=10)
    if exhausted:
        execution.submission["intent_at"] = (
            timezone.now() - timedelta(seconds=execution.limits["max_seconds"] + 60)
        ).isoformat()
        execution.save(update_fields=["submission"])
    episode = training_campaign_agent.claim(campaign)
    decision = control_decision(campaign, execution)
    decision.control.operation = "rollback"
    decision.control.value = None
    decision.control.checkpoint = retained.pk
    decision.evidence.append(f"checkpoint:{retained.pk}")
    if exhausted:
        with pytest.raises(InputValidationError, match="insufficient remaining recovery allowance"):
            training_campaign_agent.accept(episode, decision, {"response_cost": 0.01})
        assert not execution.controls.exists()
        execution.refresh_from_db()
        assert execution.state == "running"
        return
    training_campaign_agent.accept(episode, decision, {"response_cost": 0.01})
    execution.refresh_from_db()
    control = execution.controls.get()
    assert native_training.recover_execution(execution) == (None, False)
    execution = training_execution.observe(
        execution,
        generation=1,
        events=[
            event(
                5,
                "command",
                {
                    "id": str(control.pk),
                    "revision": 1,
                    "fingerprint": control.fingerprint,
                    "generation": 1,
                    "configuration": execution.configuration,
                    "at_optimizer_boundary": True,
                    "state": "applied",
                },
                step=41,
            )
        ]
        if acknowledged
        else [event(5, "metrics", {"loss": 1.2}, step=41)],
    )
    if cancel:
        native_training.cancel(f"training:{execution.pk}")
    execution = training_execution.observe(
        execution, generation=1, events=[event(6, "state", {"state": "stopped"}, step=42)]
    )
    assert native_training.recover_execution(execution) == (None, False)
    fake_modal.files[package["volume"] + ":events.json"] = b"[]"
    fake_modal.sandboxes[provider].exit_code = 0
    execution = training_provider.poll(execution)
    successor, waiting = native_training.recover_execution(execution)
    assert not waiting
    if cancel or not acknowledged:
        assert successor is None
        assert len(fake_modal.sandboxes) == 1
        control.refresh_from_db()
        assert control.verification["outcome"] == "inconclusive"
        return
    assert successor.recovery_checkpoint_id == retained.pk
    assert successor.configuration == retained.manifest["receipt"]["configuration"]
    assert successor.qualification["state"] == "pending"
    assert native_training.recover_execution(execution)[0].pk == successor.pk
    assert len(fake_modal.sandboxes) == 2
    assert not execution.job.agent_runs.exists()
    episode = training_campaign_agent.claim(campaign)
    training_campaign_agent.accept(
        episode,
        CampaignDecision(
            action="wait",
            proposal=None,
            rationale="Await qualification of the restored checkpoint before measuring recovery",
            evidence=[f"checkpoint:{retained.pk}"],
        ),
        {"response_cost": 0.01},
    )
    assert training_campaign_agent.claim(campaign) is None
    proof = {
        "state": "passed",
        "identity": successor.qualification["identity"],
        "evidence": {
            "optimizer": {
                "checkpoint": retained.manifest["receipt"]["manifest"],
                "optimizer_verified": True,
                "scheduler_verified": True,
                "restored_step": 10,
                "optimizer_steps": 11,
            }
        },
    }
    successor = training_execution.observe(
        successor,
        generation=2,
        events=[event(1, "qualification", proof), event(2, "state", {"state": "running"}, step=11)],
    )
    initial_restoration_check = validation(3, 0.4)
    initial_restoration_check["step"] = 11
    successor = training_execution.observe(
        successor,
        generation=2,
        events=[initial_restoration_check, validation(4, 0.35), validation(5, 0.3)],
    )
    training_supervisor.verify_controls(successor)
    control.refresh_from_db()
    assert control.verification["state"] == "pending"
    with pytest.raises(InputValidationError, match="Measure the previous intervention"):
        training_execution.request_control(
            successor,
            request_key="stacked-change",
            expected_revision=0,
            operation="set_learning_rate",
            arguments={"value": 0.00005},
            origin="agent",
            reason="Another change before recovery is measured",
        )
    successor = training_execution.observe(
        successor,
        generation=2,
        events=[validation(6, 0.25)],
    )
    training_supervisor.verify_controls(successor)
    control.refresh_from_db()
    assert control.verification["outcome"] == "improved"
    assert control.verification["incumbent_comparison"]["outcome"] == "better"
    assert control.verification["measured_execution"] == str(successor.pk)
    assert control.verification["causal_benefit"] == "unmeasured"
    episode = training_campaign_agent.claim(campaign)
    assert any(
        c["id"] == str(control.pk) and c["verification"]["state"] == "measured"
        for c in episode.input["executions"][0]["controls"]
    )


def test_checkpoint_retention_does_not_spend_a_review_but_new_validation_does(settings, tmp_path):
    campaign, execution = active_campaign(settings, tmp_path)
    accept_wait(training_campaign_agent.claim(campaign))
    training_execution.observe(execution, generation=1, events=[checkpoint(execution, 2, 10)])
    assert training_campaign_agent.claim(campaign) is None
    training_execution.observe(execution, generation=1, events=[validation(3, 0.3)])
    episode = training_campaign_agent.claim(campaign)
    assert episode is not None
    assert "optimizer.pt" not in training_campaign_agent.decision_prompt(episode.input)
    retained = training_campaign_agent.inspect_evidence(
        campaign,
        TrainingInspection(kind="events", trial=campaign.trials.get().pk, offset=0, limit=10),
    )
    assert any(
        item["payload"].get("manifest") == checkpoint(execution, 2, 10)["payload"]["manifest"]
        for item in retained["events"]
    )


@pytest.mark.parametrize("case", ["uncited", "rolling", "stale", "new_measurement"])
def test_campaign_rollback_requires_retained_checkpoint_and_current_evidence(
    settings, tmp_path, case
):
    campaign, execution = active_campaign(settings, tmp_path)
    receipt = checkpoint(execution, 2, 10)
    if case == "rolling":
        receipt["payload"]["retention"] = "rolling"
    execution = training_execution.observe(
        execution, generation=1, events=[receipt, validation(3, 1.2)]
    )
    retained = execution.job.retained_checkpoints.get(step=10)
    episode = training_campaign_agent.claim(campaign)
    decision = control_decision(campaign, execution)
    decision.control.operation = "rollback"
    decision.control.value = None
    decision.control.checkpoint = retained.pk
    if case != "uncited":
        decision.evidence.append(f"checkpoint:{retained.pk}")
    if case == "stale":
        execution.revision = 1
        execution.save(update_fields=["revision"])
    if case == "new_measurement":
        training_execution.observe(execution, generation=1, events=[validation(4, 0.3)])
    with pytest.raises(InputValidationError):
        training_campaign_agent.accept(episode, decision, {"response_cost": 0.01})
    assert not execution.controls.exists()
    assert not campaign.investigations.exists()


def test_publication_does_not_repeat_reviews_but_terminal_job_wakes_selection(settings, tmp_path):
    campaign, execution = active_campaign(settings, tmp_path)
    training_execution.observe(
        execution, generation=1, events=[event(2, "metrics", {"loss": 0.2}, step=200)]
    )
    accept_wait(training_campaign_agent.claim(campaign))
    training_execution.observe(
        execution, generation=1, events=[validation(3, 0.3), checkpoint(execution, 4, 200)]
    )
    assert training_campaign_agent.claim(campaign) is None
    artifact = checkpoint(execution, 4, 200)["payload"]["manifest"]
    training_execution.observe(
        execution,
        generation=1,
        events=[
            event(
                5,
                "state",
                {"state": "succeeded", "artifact": artifact, "identity": fingerprint(artifact)},
                step=200,
            )
        ],
    )
    assert training_campaign_agent.claim(campaign) is None
    execution.job.status = "succeeded"
    execution.job.save(update_fields=["status"])
    assert training_campaign_agent.claim(campaign) is not None


def test_decision_prompt_keeps_static_context_cacheable_without_losing_live_evidence(
    settings, tmp_path
):
    campaign, execution = active_campaign(settings, tmp_path)
    first = training_campaign_agent.claim(campaign)
    accept_wait(first)
    training_execution.observe(execution, generation=1, events=[validation(2, 0.2)])
    second = training_campaign_agent.claim(campaign)
    before, after = [
        training_campaign_agent.decision_prompt(episode.input) for episode in (first, second)
    ]
    assert before.split(',"campaign":')[0] == after.split(',"campaign":')[0]
    assert json.loads(after) == second.input
    assert json.loads(before) != json.loads(after)


def test_live_context_preserves_class_failures_without_replaying_every_confusion_matrix(
    settings, tmp_path
):
    campaign, execution = active_campaign(settings, tmp_path)
    labels = [f"intent-{index}" for index in range(77)]
    matrix = [[0] * 77 for _ in labels]
    matrix[0][0], matrix[1][0] = 2, 2
    family = {
        "options": labels,
        "support": [2, 2] + [0] * 75,
        "confusion_matrix": matrix,
        "scored": 4,
    }
    for step in range(10, 110, 10):
        execution.job.validation_runs.create(
            key=f"1:{step}",
            attempt=1,
            step=step,
            stream="development",
            state="completed",
            metrics={"eval_loss": 0.4, "categorical_families": {"intents": family}},
            coverage={"expected": 4, "scored": 4},
            sample_fingerprint="a" * 64,
            receipt_fingerprint="b" * 64,
        )
    episode = training_campaign_agent.claim(campaign)
    trial = episode.input["campaign"]["trials"][0]
    assert trial["development"][-1]["metrics"]["eval_loss"] == 0.4
    assert trial["latest_class_errors"]["intents"]["largest_confusions"] == [
        {"expected": "intent-1", "predicted": "intent-0", "count": 2}
    ]
    observed = training_campaign_agent.inspect_evidence(
        campaign, TrainingInspection(kind="development", trial=trial["id"], offset=9, limit=1)
    )
    assert observed["checks"][0]["metrics"]["categorical_families"]["intents"] == family
    assert observed["next_offset"] is None


def test_heartbeat_does_not_wake_scientific_planning(settings, tmp_path):
    campaign, execution = active_campaign(settings, tmp_path)
    episode = training_campaign_agent.claim(campaign)
    training_campaign_agent.accept(
        episode,
        CampaignDecision(
            action="wait",
            proposal=None,
            rationale="Wait for the next measured development result",
            evidence=[f"campaign:{campaign.pk}"],
        ),
        {"response_cost": 0.01},
    )
    training_execution.observe(execution, generation=1, events=[event(2, "heartbeat", {})])
    assert training_campaign_agent.claim(campaign) is None


def test_compact_data_context_preserves_label_semantics_and_access_to_full_rows(settings, tmp_path):
    campaign, _ = campaign_setup(settings, tmp_path)
    evidence = training_campaign_agent.data_evidence(campaign)
    preview = json.loads(evidence["examples"][0]["decision_json"])
    full = training_campaign_agent.inspect_evidence(
        campaign, TrainingInspection(kind="data", role="train", offset=0, limit=1)
    )["rows"][0]["extra"]["decision"]
    assert evidence["common_options"] == full["options"]
    reconstructed = [
        preview["nonzero_target_probabilities"].get(label, 0)
        for label in evidence["common_options"]
    ]
    assert reconstructed == full["target_probabilities"]
    assert preview["state"] == full["state"]
    assert preview["target_semantics"] == full["target_semantics"]
    campaign.refresh_from_db()
    assert training_campaign_agent.data_evidence(campaign) == evidence


def test_busy_preparation_waits_for_evidence_without_consuming_a_model_decision(settings, tmp_path):
    campaign, _ = campaign_setup(settings, tmp_path)
    campaign.specification["budget"]["max_concurrent_trials"] = 1
    campaign.save(update_fields=["specification"])
    first = training_campaign_agent.claim(campaign)
    training_campaign_agent.accept(
        first,
        CampaignDecision(
            action="trial",
            proposal=proposal(),
            rationale="Start the initial training experiment",
            evidence=[f"campaign:{campaign.pk}"],
        ),
        {"response_cost": 0.01},
    )
    assert training_campaign_agent.claim(campaign) is None
    trial = campaign.trials.get()
    trial.job.status = "failed"
    trial.job.error_message = "Preparation failed"
    trial.job.save(update_fields=["status", "error_message"])
    assert training_campaign_agent.claim(campaign) is not None


def test_chat_context_keeps_one_full_example_and_pages_other_records(settings, tmp_path):
    campaign, values = campaign_setup(settings, tmp_path)
    cells = []
    for role in ("train", "development"):
        dataset = frozen_dataset(
            campaign.project,
            [
                {
                    "messages": [
                        {"role": "user", "content": f"{role} {i} " + "context " * 250},
                        {"role": "assistant", "content": f"response {i}"},
                    ],
                    "input": {"messages": [{"role": "user", "content": f"{role} {i}"}]},
                    "expected_output": {"role": "assistant", "content": f"response {i}"},
                }
                for i in range(8)
            ],
            contract="train",
        )
        cells.append(dataset.active_cell)
    values.update(
        request_key="chat-context",
        train_cell=str(cells[0].pk),
        development_cell=str(cells[1].pk),
        allowed_models=["Qwen/Qwen3-0.6B"],
    )
    chat = training_campaigns.create(campaign.project, user=campaign.created_by, **values)
    evidence = training_campaign_agent.data_evidence(chat)
    full = training_campaign_agent.inspect_evidence(
        chat, TrainingInspection(kind="data", role="train", offset=0, limit=2)
    )["rows"]
    assert evidence["raw_example"] == full[0]
    assert full[1]["expected_output"]["content"] == "response 1"
    assert len(json.dumps(evidence)) < len(json.dumps(full[0])) * 2


def planner_request(request):
    return request.schema_name in {"CampaignDecision", "ResearchCampaignDecision"}


def wait_decision(campaign):
    return CampaignDecision(
        action="wait",
        proposal=None,
        rationale="Await the next complete measurement",
        evidence=[f"campaign:{campaign.pk}"],
    )


def llm_response(decision, cost):
    return {"content": decision.model_dump_json(), "usage": {"cost": cost}}


def revoke_creator(campaign):
    administrator = User.objects.create_user(email=f"admin-{campaign.pk}@example.test")
    ProjectMembership.objects.create(project=campaign.project, user=administrator)
    membership = ProjectMembership.objects.get(
        project=campaign.project,
        user=campaign.created_by,
    )
    client = APIClient()
    client.force_authenticate(administrator)
    response = client.delete(
        reverse(
            "project-membership-detail",
            kwargs={"project_id": campaign.project_id, "id": membership.pk},
        )
    )
    assert response.status_code == 204, response.data


def worker_result(function):
    result = Queue()

    def run():
        close_old_connections()
        try:
            result.put((True, function()))
        except BaseException as error:
            result.put((False, error))
        finally:
            close_old_connections()

    thread = Thread(target=run, daemon=True)
    thread.start()
    return thread, result


def join_result(thread, result):
    thread.join(timeout=15)
    assert not thread.is_alive(), "Planner worker did not leave the bounded provider barrier"
    return result.get_nowait()


def run_during_provider_response(campaign, episode, fake_llm, intervention):
    entered, released, reply = Event(), Event(), {}

    def response(request):
        entered.set()
        assert released.wait(15), "Provider response barrier was not released"
        return reply["value"]

    fake_llm.on(planner_request, response)
    thread, result = worker_result(lambda: training_campaign_agent.run(campaign, episode=episode))
    try:
        assert entered.wait(15), "Planner did not reach its provider boundary"
        reply["value"] = intervention(None)
    finally:
        released.set()
        succeeded, value = join_result(thread, result)
    if not succeeded:
        raise value
    return value


def running_provider(job, sft, initial):
    program = native_training.author(job)
    job.status = "running"
    job.save(update_fields=["status"])
    execution = training_execution.begin(
        job,
        program=program,
        context=program.context,
        request_key="retained-running-provider",
        limits=job.hyperparameters["execution_limits"],
        configuration=job.hyperparameters,
    )
    staged = training_provider.stage(
        execution,
        run_id=str(job.pk),
        engine_environment={
            "UNSLOTH_IMAGE": "default",
            "BASE_MODEL_PATH": "/weights/.base_models/fixture",
        },
        gpu_type="H100",
        gpu_count=1,
    )
    provider_id = training_provider.launch(execution, staged)
    execution.refresh_from_db()
    sandbox = sft.cloud.sandboxes[provider_id]
    sft.emit(
        sandbox,
        "qualification",
        {
            "identity": execution.qualification["identity"],
            "state": "passed",
            "evidence": {"fixture": "network provider"},
        },
    )
    sft.emit(sandbox, "state", {"state": "running"})
    sft.emit(sandbox, initial["kind"], initial["payload"], initial["step"])
    execution = training_provider.poll(execution)
    assert execution.state == "running"
    assert execution.submission["state"] == "acknowledged"
    return execution


def runtime_for(execution, directory):
    directory.mkdir()
    (directory / "execution.json").write_text(
        json.dumps(
            {
                "identity": execution.program.fingerprint,
                "generation": execution.generation,
                "configuration": execution.configuration,
                "revision": execution.revision,
                "limits": execution.limits,
            }
        )
    )
    session = Session(directory)
    # Retained provider events seed the runtime cursor and are never reingested.
    for existing in execution.observations.order_by("sequence"):
        session.journal.emit(existing.kind, existing.payload, step=existing.step)
    return session


def drain_runtime(execution, session):
    execution.refresh_from_db()
    events = session.journal.events(execution.observed_sequence, limit=500)
    if events:
        execution = training_execution.observe(
            execution,
            generation=execution.generation,
            events=events,
        )
    return execution, events


def apply_runtime_commands(execution, session, effects, step):
    commands = training_execution.pending_controls(execution)
    Bridge(session.directory).receive(commands)
    session.boundary(
        step,
        apply_parameter=lambda *args: effects.append(args),
        checkpoint=None,
        evaluate=lambda: None,
    )
    return commands


def runtime_measure(session, step, loss):
    session.validation(
        step,
        sample_fingerprint="a" * 64,
        metrics={"eval_loss": loss},
        coverage={"expected": 10, "evaluated": 10, "complete": True},
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.covers("work-once")
def test_expired_planner_cannot_overwrite_successor_but_retains_late_usage(
    settings,
    tmp_path,
    fake_llm,
    time_machine,
):
    time_machine.move_to(timezone.now(), tick=False)
    campaign, execution = active_campaign(settings, tmp_path)
    first = training_campaign_agent.claim(campaign)
    stale_control = control_decision(campaign, execution)
    entered, release, counter_lock = Event(), Event(), Lock()
    calls = 0

    def answer(request):
        nonlocal calls
        with counter_lock:
            calls += 1
            number = calls
        if number == 1:
            entered.set()
            assert release.wait(15), "Test did not release expired planner response"
            return llm_response(stale_control, 0.03)
        assert number == 2, "Unexpected additional scientific model call"
        return llm_response(wait_decision(campaign), 0.02)

    fake_llm.on(planner_request, answer)
    thread, result = worker_result(lambda: training_campaign_agent.run(campaign, episode=first))
    try:
        assert entered.wait(15), "Planner A never reached the provider barrier"
        time_machine.shift(301)
        second = training_campaign_agent.claim(campaign)
        assert second is not None and second.pk != first.pk
        accepted = training_campaign_agent.run(campaign, episode=second)
        retained_result, retained_usage = deepcopy(accepted.result), deepcopy(accepted.usage)
        assert accepted.state == "completed"
    finally:
        release.set()
        succeeded, value = join_result(thread, result)
    assert not succeeded and isinstance(value, InputValidationError)
    first.refresh_from_db()
    second.refresh_from_db()
    assert first.state == "failed" and first.usage["response_cost"] == pytest.approx(0.03)
    assert second.state == "completed"
    assert second.result == retained_result and second.usage == retained_usage
    assert not execution.controls.exists() and not campaign.investigations.exists()
    assert campaign.trials.count() == 1
    for episode in (first, second):
        key = f"openrouter:{episode.usage['provider_request_id']}"
        before = list(BillingTelemetry.objects.filter(idempotency_key=key).values("id", "amount"))
        assert len(before) == 1 and before[0]["amount"] < Decimal("0")
        model_meter.charge_generation(
            billing_ledger.cause(
                campaign.project_id,
                "finetuning-job",
                "training_campaign",
                campaign.pk,
                actor=campaign.created_by_id,
            ),
            episode.usage["provider_request_id"],
            Decimal(str(episode.usage["response_cost"])),
            episode.usage.get("model", ""),
            {},
        )
        assert (
            list(BillingTelemetry.objects.filter(idempotency_key=key).values("id", "amount"))
            == before
        )
    assert calls == 2


@pytest.mark.covers("authentication")
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("revocation", ["membership", "cancel"])
def test_inflight_response_cannot_mutate_after_authority_revocation(
    settings,
    tmp_path,
    fake_llm,
    revocation,
):
    campaign, execution = active_campaign(settings, tmp_path)
    episode = training_campaign_agent.claim(campaign)
    decision = control_decision(campaign, execution)
    after_revocation = {}

    def answer(request):
        if revocation == "membership":
            revoke_creator(campaign)
        else:
            training_campaigns.stop(campaign)
        after_revocation["controls"] = list(execution.controls.values_list("pk", flat=True))
        after_revocation["trials"] = list(campaign.trials.values_list("pk", flat=True))
        return llm_response(decision, 0.02)

    with pytest.raises(InputValidationError):
        run_during_provider_response(campaign, episode, fake_llm, answer)
    episode.refresh_from_db()
    assert episode.usage["response_cost"] == pytest.approx(0.02)
    assert list(execution.controls.values_list("pk", flat=True)) == after_revocation["controls"]
    assert list(campaign.trials.values_list("pk", flat=True)) == after_revocation["trials"]
    assert not campaign.investigations.exists()
    assert training_campaign_agent.claim(campaign) is None


@pytest.mark.covers("recovery")
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("meaningful", [False, True])
def test_wait_does_not_spend_decisions_on_noise_or_swallow_new_measurements(
    settings,
    tmp_path,
    fake_llm,
    meaningful,
):
    campaign, execution = active_campaign(settings, tmp_path)
    episode = training_campaign_agent.claim(campaign)
    calls = 0

    def answer(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            noise = []
            for sequence in range(2, 502):
                kind = ("heartbeat", "metrics", "usage", "checkpoint")[sequence % 4]
                if kind == "checkpoint":
                    noise.append(checkpoint(execution, sequence, 10))
                else:
                    payload = (
                        {"loss": 0.35, "grad_norm": 0.7}
                        if kind == "metrics"
                        else {"cost_usd": 0.001}
                        if kind == "usage"
                        else {}
                    )
                    noise.append(event(sequence, kind, payload, step=12))
            training_execution.observe(execution, generation=1, events=noise)
            assert training_campaign_agent.claim(campaign) is None
            if meaningful:
                measurements = [validation(502, 0.3), validation(503, 0.2)]
                for measurement, step in zip(measurements, (20, 30), strict=True):
                    measurement["step"] = step
                training_execution.observe(execution, generation=1, events=measurements)
                assert training_campaign_agent.claim(campaign) is None
        return llm_response(wait_decision(campaign), 0.01)

    run_during_provider_response(campaign, episode, fake_llm, answer)
    followup = training_campaign_agent.claim(campaign)
    if meaningful:
        assert followup is not None
        references = followup.input["evidence_references"]
        assert f"observation:{execution.pk}:502" in references
        assert f"observation:{execution.pk}:503" in references
        run_during_provider_response(campaign, followup, fake_llm, answer)
        assert training_campaign_agent.claim(campaign) is None
        assert calls == 2 and campaign.decisions.count() == 2
    else:
        assert followup is None
        assert calls == 1 and campaign.decisions.count() == 1
    assert execution.job.retained_checkpoints.count() == 1
    assert not execution.controls.exists()


@pytest.mark.covers("lineage")
@pytest.mark.django_db(transaction=True)
def test_manual_control_race_rejects_stale_planner_and_replayed_delivery_applies_once(
    settings,
    tmp_path,
    fake_llm,
):
    campaign, execution = active_campaign(settings, tmp_path)
    session = runtime_for(execution, tmp_path / "runtime")
    effects = []
    stale = training_campaign_agent.claim(campaign)
    stale_answer = control_decision(campaign, execution)

    def answer(request):
        training_execution.request_control(
            execution,
            request_key="manual-before-response",
            expected_revision=0,
            operation="set_learning_rate",
            arguments={"value": 0.00008},
            origin="user",
            reason="Authorized manual update before delayed response",
        )
        apply_runtime_commands(execution, session, effects, 12)
        drain_runtime(execution, session)
        return llm_response(stale_answer, 0.01)

    with pytest.raises(InputValidationError):
        run_during_provider_response(campaign, stale, fake_llm, answer)
    stale.refresh_from_db()
    assert stale.state == "failed" and stale.result.get("rejected_proposal")
    assert execution.controls.count() == 1 and not campaign.investigations.exists()
    runtime_measure(session, 20, 0.7)
    execution, _ = drain_runtime(execution, session)
    fresh = training_campaign_agent.claim(campaign)
    assert fresh.input["executions"][0]["configuration_revision"] == 1
    accepted = training_campaign_agent.accept(
        fresh,
        control_decision(campaign, execution),
        {"response_cost": 0.01},
    )
    agent_control = execution.controls.get(pk=accepted.result["control_id"])
    commands = apply_runtime_commands(execution, session, effects, 21)
    agent_control.refresh_from_db()
    assert agent_control.state == "requested"
    assert effects == [("set_learning_rate", 0.00008), ("set_learning_rate", 0.00005)]
    Bridge(session.directory).receive(commands)
    reopened = Session(session.directory)
    reopened.boundary(
        22, apply_parameter=lambda *args: effects.append(args), checkpoint=None, evaluate=None
    )
    execution, receipts = drain_runtime(execution, reopened)
    training_execution.observe(execution, generation=1, events=receipts)
    execution.refresh_from_db()
    agent_control.refresh_from_db()
    assert effects == [("set_learning_rate", 0.00008), ("set_learning_rate", 0.00005)]
    assert reopened.revision == execution.revision == 2
    assert execution.controls.count() == 2 and agent_control.state == "applied"
    assert agent_control.verification["state"] == "pending"
    assert agent_control.receipt["step"] == 21
    for step, loss in ((30, 0.6), (40, 0.55), (50, 0.5)):
        runtime_measure(reopened, step, loss)
    execution, _ = drain_runtime(execution, reopened)
    training_supervisor.verify_controls(execution)
    agent_control.refresh_from_db()
    assert agent_control.verification["state"] == "measured"
    assert agent_control.verification["incumbent_comparison"]["outcome"] == "worse"
    assert agent_control.verification["causal_benefit"] == "unmeasured"


def generated_active_campaign(settings, tmp_path, seed, sft):
    original, values = campaign_setup(settings, tmp_path)
    values = deepcopy(values)
    values["request_key"] = f"generated-{seed}"
    values["budget"]["max_decisions"] = 64
    values["budget"]["max_seconds"] = 86400
    campaign = training_campaigns.create(original.project, user=original.created_by, **values)
    trial = training_campaigns.propose(
        campaign,
        proposal=proposal(
            hyperparameters={
                "max_steps": 200,
                "monitoring": {
                    "mode": "steps",
                    "interval_steps": 10,
                    "selection": "development_loss",
                },
            }
        ),
        request_key="initial",
    )
    execution = running_provider(trial.job, sft, validation(1, 0.4))
    return campaign, execution


@pytest.mark.covers("work-once")
@pytest.mark.parametrize("seed", range(50))
def test_generated_campaign_histories_keep_one_writer_and_one_effect(
    settings,
    tmp_path,
    fake_modal,
    sft,
    time_machine,
    seed,
):
    time_machine.move_to(timezone.now(), tick=False)
    rng = Random(seed)
    campaign, execution = generated_active_campaign(settings, tmp_path, seed, sft)
    session = runtime_for(execution, tmp_path / "runtime")
    effects, deliveries, trace = [], [], []
    delayed = []
    input_pins = deepcopy(campaign.specification["inputs"])
    initial_trials = list(campaign.trials.values_list("pk", flat=True))
    revoked = stopped = False
    episode = None
    step = 10

    def invariant():
        campaign.refresh_from_db()
        execution.refresh_from_db()
        assert (
            campaign.decisions.filter(state="running", lease_expires_at__gt=timezone.now()).count()
            <= 1
        )
        assert campaign.specification["inputs"] == input_pins
        assert list(campaign.trials.values_list("pk", flat=True)) == initial_trials
        assert execution.job.executions.count() == 1
        assert execution.revision <= session.revision
        applied = execution.controls.filter(operation="set_learning_rate", state="applied").count()
        assert (
            applied
            <= len(effects)
            <= execution.controls.filter(operation="set_learning_rate").count()
        )
        assert (
            len({item.request_key for item in execution.controls.all()})
            == execution.controls.count()
        )
        if stopped or revoked:
            before = campaign.decisions.count()
            assert training_campaign_agent.claim(campaign) is None
            assert campaign.decisions.count() == before
        if campaign.state in {"selected", "completed", "stopped", "exhausted"}:
            assert not training_campaigns.unsettled(campaign)

    prefix = [
        "measure",
        "claim",
        "control",
        "deliver_lost",
        "replay_delivery",
        "acknowledge",
        "verify",
    ]
    for index in range(30):
        choices = [
            "measure",
            "noise",
            "duplicate",
            "claim",
            "return_wait",
            "expire",
            "acknowledge",
            "replay_delivery",
            "verify",
            "reconcile",
        ]
        if index >= 20:
            choices += ["stop", "revoke"]
        operation = prefix[index] if index < len(prefix) else rng.choice(choices)
        trace.append({"index": index, "operation": operation})
        try:
            if operation == "measure":
                step = min(step + 2, 170)
                runtime_measure(session, step, rng.uniform(0.45, 0.9))
                execution, _ = drain_runtime(execution, session)
            elif operation == "noise":
                session.metrics(step, loss=rng.uniform(0.1, 0.3), grad_norm=0.5)
                execution, _ = drain_runtime(execution, session)
            elif operation == "duplicate":
                execution.refresh_from_db()
                retained = session.journal.events(1, limit=500)
                retained = [
                    item for item in retained if item["sequence"] <= execution.observed_sequence
                ]
                before = execution.observations.count()
                if retained:
                    training_execution.observe(execution, generation=1, events=retained)
                assert execution.observations.count() == before
            elif operation == "claim":
                candidate = training_campaign_agent.claim(campaign)
                if candidate:
                    if episode is not None:
                        delayed.append(episode)
                    episode = candidate
                if index == 1:
                    assert episode is not None
            elif operation == "control":
                assert episode is not None
                execution.refresh_from_db()
                accepted = training_campaign_agent.accept(
                    episode,
                    control_decision(campaign, execution),
                    {"response_cost": 0.01},
                )
                assert accepted.result["control_id"]
                delayed.append(episode)
                episode = None
            elif operation == "deliver_lost":
                deliveries = apply_runtime_commands(execution, session, effects, step + 1)
                assert len(effects) == 1
                assert execution.controls.get(operation="set_learning_rate").state == "requested"
            elif operation == "replay_delivery":
                if deliveries:
                    before = list(effects)
                    Bridge(session.directory).receive(deliveries)
                    session = Session(session.directory)
                    session.boundary(
                        step + 1,
                        apply_parameter=lambda *args: effects.append(args),
                        checkpoint=None,
                        evaluate=None,
                    )
                    assert effects == before
            elif operation == "acknowledge":
                execution, _ = drain_runtime(execution, session)
            elif operation == "verify":
                if index == 6:
                    for loss in (0.6, 0.55, 0.5):
                        step += 10
                        runtime_measure(session, step, loss)
                    execution, _ = drain_runtime(execution, session)
                training_supervisor.verify_controls(execution)
                if index == 6:
                    assert (
                        execution.controls.get(operation="set_learning_rate").verification["state"]
                        == "measured"
                    )
            elif operation == "return_wait":
                selected = (
                    rng.choice(delayed + ([episode] if episode is not None else []))
                    if delayed or episode
                    else None
                )
                if selected is not None:
                    selected.refresh_from_db()
                    live = (
                        selected.state == "running"
                        and selected.lease_expires_at > timezone.now()
                        and not revoked
                        and not stopped
                    )
                    before_controls = list(execution.controls.values_list("pk", flat=True))
                    if live:
                        accept_wait(selected)
                    else:
                        with pytest.raises(InputValidationError):
                            training_campaign_agent.accept(selected, wait_decision(campaign), {})
                    assert list(execution.controls.values_list("pk", flat=True)) == before_controls
                    if episode is not None and selected.pk == episode.pk:
                        delayed.append(episode)
                        episode = None
            elif operation == "expire":
                time_machine.shift(301)
            elif operation == "stop":
                training_campaigns.stop(campaign)
                stopped = True
            elif operation == "revoke" and not revoked:
                revoke_creator(campaign)
                revoked = True
            elif operation == "reconcile":
                training_supervisor.verify_controls(execution)
                # Claim is the scientific reconciliation boundary, with no model call.
                candidate = training_campaign_agent.claim(campaign)
                if candidate:
                    if episode is not None:
                        delayed.append(episode)
                    episode = candidate
            invariant()
        except BaseException:
            print(json.dumps({"seed": seed, "failing_prefix": trace}, sort_keys=True))
            raise

    # Drain finite admitted effects through real control and settlement entry points.
    training_campaigns.stop(campaign)
    stopped = True
    apply_runtime_commands(execution, session, effects, step + 1)
    session.finish()
    assert session.journal.fact("result") == {"state": "stopped"}
    session.journal.emit("state", session.journal.fact("result"))
    execution, _ = drain_runtime(execution, session)
    assert execution.state == "stopped"
    execution = training_provider.poll(execution)
    assert execution.submission["exit_confirmed_at"]
    training_cancellation.cancel(execution.job)
    assert execution.job.status == "cancelled"
    training_supervisor.verify_controls(execution)
    advance_campaign(str(campaign.pk))
    advance_campaign(str(campaign.pk))
    campaign.refresh_from_db()
    assert campaign.state == "stopped"
    assert campaign.selected_trial_id is None and campaign.evaluation_id is None
    assert len(fake_modal.sandboxes) == 1
    assert fake_modal.sandboxes[execution.provider_id].poll() is not None
    invariant()


@pytest.mark.covers("spend-stops")
def test_cancel_retains_unknown_diagnostic_until_original_provider_identity_settles(
    settings,
    tmp_path,
    fake_modal,
):
    campaign, _ = campaign_setup(settings, tmp_path)
    fake_modal.deploy(campaign.runtime["app"], train_function_name("default"), lambda: None)
    episode = training_campaign_agent.claim(campaign)
    diagnostic = training_campaign_agent.accept(
        episode,
        CampaignDecision(
            action="diagnose",
            proposal=None,
            hypothesis=hypothesis(),
            rationale="Measure the suspected data issue before further training",
            evidence=[f"campaign:{campaign.pk}"],
            diagnostic=TrainingDiagnostic(
                source="import json\njson.dump({'count': 4}, open('/output/result.json', 'w'))\n",
                hypothesis="Determine whether the observed class is represented",
            ),
        ),
        {"response_cost": 0.01},
    )
    fake_modal.sandbox_create_error = TimeoutError("accepted but response lost")
    training_diagnostics.advance(diagnostic)
    fake_modal.sandbox_create_error = None
    diagnostic.refresh_from_db()
    submission = deepcopy(diagnostic.result["diagnostic"]["submission"])
    assert "provider_id" not in submission
    sandbox_id, sandbox = next(iter(fake_modal.sandboxes.items()))
    del fake_modal.sandboxes[sandbox_id]
    try:
        training_diagnostics.advance(diagnostic)
        diagnostic.refresh_from_db()
        assert diagnostic.result["diagnostic"]["recovery"]["state"] == "provider_intent_unresolved"
        finishing = training_campaign_agent.claim(campaign)
        with pytest.raises(InputValidationError):
            training_campaign_agent.accept(
                finishing,
                CampaignDecision(
                    action="finish",
                    proposal=None,
                    rationale="Attempt final disposition",
                    evidence=[f"campaign:{campaign.pk}"],
                ),
                {},
            )
        training_campaigns.stop(campaign)
        advance_campaign(str(campaign.pk))
        advance_campaign(str(campaign.pk))
        campaign.refresh_from_db()
        diagnostic.refresh_from_db()
        assert campaign.state == "stopping" and diagnostic.state == "executing"
        assert diagnostic.result["diagnostic"]["submission"] == submission
        assert campaign.evaluation_id is None and not campaign.trials.exists()
        assert sum(item[0] == "sandbox" for item in fake_modal.log) == 1
    finally:
        fake_modal.sandboxes[sandbox_id] = sandbox
    advance_campaign(str(campaign.pk))
    advance_campaign(str(campaign.pk))
    campaign.refresh_from_db()
    diagnostic.refresh_from_db()
    assert campaign.state == "stopped" and diagnostic.state == "completed"
    assert diagnostic.result["diagnostic"]["submission"]["provider_id"] == sandbox_id
    assert diagnostic.result["diagnostic"]["submission"]["exit_confirmed_at"]
    assert sandbox.poll() is not None
    assert sum(item[0] == "sandbox" for item in fake_modal.log) == 1
    assert campaign.evaluation_id is None and not campaign.trials.exists()


def compound_monitor(execution, directory):
    rows = [
        {"key": str(i), "input_ids": [1, i], "labels": [-100, i]}
        for i in range(execution.job.validation_cell.rows)
    ]
    return Monitor(
        directory,
        execution.configuration["monitoring"],
        rows,
        rows,
        total_steps=200,
        attempt=execution.generation,
        measurement="native_probabilities",
    )


def compound_measure(monitor, execution, session, *, step, accuracy, training_loss):
    def evaluate(indices, split):
        return {
            "eval_loss": 1 - accuracy if split == "development" else training_loss,
            "accuracy": accuracy,
        }

    def checkpoint(step, metrics):
        manifest = {
            "files": {"model.safetensors": {"sha256": fingerprint([step, metrics]), "bytes": 64}},
            "program": execution.program.fingerprint,
            "data": execution.job.cell.fingerprint,
            "step": step,
        }
        return {
            "state": "available",
            "identity": fingerprint(manifest),
            "manifest": manifest,
            "metrics": dict(metrics),
            "verification": {"reload_verified": True, "resume_supported": False},
        }

    check = monitor.check(step, evaluate=evaluate, save_checkpoint=checkpoint)
    assert check["state"] == "completed"
    sample = check["sample_fingerprint"]
    count = check["coverage"]["scored"]
    session.journal.emit("metrics", {"loss": training_loss}, step=step)
    session.validation(
        step,
        sample_fingerprint=sample,
        metrics={"accuracy": accuracy, "eval_loss": 1 - accuracy},
        coverage={"expected": count, "evaluated": count, "complete": True},
    )
    drain_runtime(execution, session)
    training_monitoring.ingest(execution.job, monitor.summary())
    return check


def compound_complete(execution, session, monitor):
    selected = next(item for item in monitor.summary()["checkpoints"] if item["selected"])
    session.finish(artifact=selected["manifest"])
    session.journal.emit("state", session.journal.fact("result"))
    drain_runtime(execution, session)
    # The provider's publication receipt is independent of the campaign selection.
    execution.job.status = "succeeded"
    execution.job.completed_at = timezone.now()
    execution.job.result = {"checkpoint_selection": monitor.summary()["selected_checkpoint"]}
    execution.job.save(update_fields=["status", "completed_at", "result"])
    return execution.job.retained_checkpoints.get(key=selected["key"])


def compound_saved_train(settings, tmp_path, fake_llm, *, sft=None):
    source, values = campaign_setup(settings, tmp_path)
    for role in ("train", "development"):
        cell = Cell.objects.select_related("dataset").get(pk=values[f"{role}_cell"])
        dataset = cell.dataset
        land.land_rows(dataset, [decision(role, i) for i in range(100)], user=source.created_by)
        dataset.refresh_from_db()
        values[f"{role}_cell"] = str(dataset.active_cell.pk)
    with experiment_checkpoints.store() as store:
        store.setup()
    experiment = research_experiments.create(
        source.project,
        source.created_by,
        name="Retain the verified incumbent",
        objective="Measure the configured trial and report whether its remedy beats the incumbent",
        cells=[values["train_cell"], values["development_cell"]],
        request_key="compound-incumbent",
    )
    document = deepcopy(experiment.revisions.get(number=1).document)
    document["nodes"].append(
        {
            "id": "train",
            "kind": "train",
            "title": "Configured trial",
            "position": {"x": 500, "y": 0},
            "config": {
                "model": {"model": "Cloudflare/clef-flash"},
                "trial": {
                    "name": "Configured candidate",
                    "hyperparameters": {
                        "max_steps": 200,
                        "monitoring": {
                            "mode": "steps",
                            "interval_steps": 10,
                            "selection": "development_loss",
                        },
                    },
                    "rationale": "Measure a single configured recipe",
                    "allocation_usd": 3,
                    "max_seconds": 600,
                },
            },
            "operation": {
                "tool": "training",
                "arguments": {
                    "operation": "create",
                    "arguments": {
                        "task": "Classify decisions",
                        "metric": "accuracy",
                        "direction": "maximize",
                        "budget": {
                            "max_cost_usd": 10,
                            "max_seconds": 3600,
                            "max_trials": 1,
                            "max_concurrent_trials": 1,
                            "max_decisions": 12,
                            "evaluation_reserve_usd": 1,
                        },
                    },
                },
            },
        }
    )
    document["edges"] = [
        {"source": "data_0", "output": "data", "target": "train", "input": "data"},
        {"source": "data_1", "output": "data", "target": "train", "input": "development"},
    ]
    document["outputs"] = {"model": {"node": "train", "port": "model"}}
    research_experiments.revise(
        experiment, expected_version=1, document=document, request_key="configured-trial"
    )
    parent = research_experiments.start(
        experiment, source.created_by, revision=2, request_key="lead", budget={}
    )
    lead = parent.agents.get(parent__isnull=True)
    action = research.claim(
        lead, "run-configured-trial", "experiment", {"operation": "run", "revision": 2}
    )
    research.complete(action, research_tools.invoke(action), cost=0)
    child = experiment_dispatch.owned(parent).get()
    experiment_engine.advance(child.pk)
    assert child.campaigns.exists(), list(
        child.execution.nodes.values("node", "state", "error", "action__result")
    )
    campaign = child.campaigns.get()
    trial = campaign.trials.select_related("job").get()
    assert campaign.specification["supervision"]["scope"] == "trial"
    if sft is not None:
        execution = running_provider(trial.job, sft, event(1, "heartbeat", {}))
        return parent, child, campaign, execution
    program = native_training.author(trial.job)
    trial.job.status = "running"
    trial.job.save(update_fields=["status"])
    execution = TrainingExecution.objects.create(
        job=trial.job,
        program=program,
        context=program.context,
        generation=1,
        request_key="retained-running-provider",
        request_fingerprint="f" * 64,
        state="running",
        qualification={"state": "passed"},
        limits=trial.job.hyperparameters["execution_limits"],
        configuration=trial.job.hyperparameters,
        started_at=timezone.now(),
    )
    # runtime_for seeds sequence one from a retained provider event.
    training_execution.observe(execution, generation=1, events=[event(1, "heartbeat", {})])
    return parent, child, campaign, execution


@pytest.mark.django_db(transaction=True)
@pytest.mark.covers("work-once")
@pytest.mark.parametrize("stop_before_verification", [False, True])
def test_saved_trial_retains_initial_incumbent_and_reports_failed_remedy(
    settings, tmp_path, fake_llm, sft, stop_before_verification
):
    parent, child, campaign, execution = compound_saved_train(
        settings, tmp_path, fake_llm, sft=sft if stop_before_verification else None
    )
    session = runtime_for(execution, tmp_path / "runtime")
    monitor = compound_monitor(execution, tmp_path / "monitor")
    effects = []
    for step, accuracy, loss in ((0, 0.74, 1.0), (10, 0.72, 0.8), (20, 0.68, 0.6)):
        compound_measure(
            monitor, execution, session, step=step, accuracy=accuracy, training_loss=loss
        )
    original = execution.job.retained_checkpoints.get(key="1:0")
    inspection = training_campaign_agent.claim(campaign)
    training_campaign_agent.accept(
        inspection,
        CampaignDecision(
            action="inspect",
            proposal=None,
            rationale="Inspect the frozen development rows behind the regression",
            evidence=[f"campaign:{campaign.pk}"],
            inspection=TrainingInspection(kind="data", role="development", limit=4),
        ),
        {"response_cost": 0.01},
    )
    inspection.refresh_from_db()
    assert inspection.result["inspection"]["request"]["role"] == "development"
    regression = list(
        execution.observations.filter(kind="validation", step__in=[10, 20]).order_by("sequence")
    )

    def remedy():
        execution.refresh_from_db()
        decision = control_decision(
            campaign,
            execution,
            hypothesis={
                "question": "Why did fixed-probe accuracy regress while training loss improved?",
                "mechanism": "The update rate is overshooting the development optimum",
                "alternatives": ["Training data composition differs from development"],
                "prediction": "A lower rate will exceed the incumbent accuracy in three checks",
                "comparison": "The same development manifest and verified initial checkpoint",
                "falsification": "Post-change accuracy remains below the incumbent's 0.74",
                "recovery": "Retain the initial checkpoint and inspect data composition",
            },
            control={
                "execution": str(execution.pk),
                "expected_revision": execution.revision,
                "operation": "set_learning_rate",
                "value": 0.00005,
                "metric": "accuracy",
            },
        )
        decision.evidence = list(
            dict.fromkeys(
                [*decision.evidence, f"inspection:{inspection.revision}"]
                + [f"observation:{execution.pk}:{item.sequence}" for item in regression]
            )
        )
        return decision

    stale = training_campaign_agent.claim(campaign)
    stale_answer = remedy()

    def manual_change_while_model_is_held(_):
        training_execution.request_control(
            execution,
            request_key="manual-during-planner",
            expected_revision=0,
            operation="set_learning_rate",
            arguments={"value": 0.00008},
            origin="user",
            reason="Authorized manual rate change",
        )
        apply_runtime_commands(execution, session, effects, 21)
        drain_runtime(execution, session)
        return llm_response(stale_answer, 0.01)

    with pytest.raises(InputValidationError):
        run_during_provider_response(campaign, stale, fake_llm, manual_change_while_model_is_held)
    stale.refresh_from_db()
    assert stale.state == "failed" and stale.result["rejected_proposal"]
    assert not campaign.investigations.exists()
    compound_measure(monitor, execution, session, step=30, accuracy=0.68, training_loss=0.5)
    fresh = training_campaign_agent.claim(campaign)
    accepted = training_campaign_agent.accept(fresh, remedy(), {"response_cost": 0.01})
    control = execution.controls.get(pk=accepted.result["control_id"])
    commands = apply_runtime_commands(execution, session, effects, 31)
    control.refresh_from_db()
    assert control.state == "requested"  # Provider applied it; the server has not received its ack.
    Bridge(session.directory).receive(commands)
    recovered = Session(session.directory)
    recovered.boundary(
        32, apply_parameter=lambda *args: effects.append(args), checkpoint=None, evaluate=None
    )
    execution, receipts = drain_runtime(execution, recovered)
    training_execution.observe(execution, generation=1, events=receipts)
    control.refresh_from_db()
    assert effects == [("set_learning_rate", 0.00008), ("set_learning_rate", 0.00005)]
    assert execution.revision == recovered.revision == 2
    assert execution.controls.filter(origin="agent", state="applied").count() == 1
    assert control.verification["incumbent"]["value"] == 0.74
    assert control.verification["state"] == "pending"

    if stop_before_verification:
        training_campaigns.stop(campaign)
        apply_runtime_commands(execution, recovered, effects, 33)
        recovered.finish()
        recovered.journal.emit("state", recovered.journal.fact("result"))
        execution, _ = drain_runtime(execution, recovered)
        assert recovered.journal.fact("result") == {"state": "stopped"}
        execution = training_provider.poll(execution)
        assert execution.submission["exit_confirmed_at"]
        training_cancellation.cancel(execution.job)
        training_supervisor.verify_controls(execution)
        advance_campaign(str(campaign.pk))
        advance_campaign(str(campaign.pk))
        control.refresh_from_db()
        campaign.refresh_from_db()
        assert control.verification["outcome"] == "inconclusive"
        assert campaign.state == "stopped" and campaign.selected_trial_id is None
        assert training_campaign_agent.claim(campaign) is None
    else:
        for step, accuracy, loss in ((40, 0.70, 0.4), (50, 0.71, 0.3), (60, 0.71, 0.2)):
            compound_measure(
                monitor, execution, recovered, step=step, accuracy=accuracy, training_loss=loss
            )
        training_supervisor.verify_controls(execution)
        control.refresh_from_db()
        assert control.verification["outcome"] == "improved"
        assert control.verification["incumbent_comparison"]["outcome"] == "worse"
        assert control.verification["causal_benefit"] == "unmeasured"
        assert control.verification["after"] < 0.74
        investigation = campaign.investigations.get()
        conclusion = training_campaign_agent.claim(campaign)
        training_campaign_agent.accept(
            conclusion,
            CampaignDecision.model_validate(
                {
                    "action": "conclude",
                    "proposal": None,
                    "rationale": "The remedy did not beat the verified initial checkpoint",
                    "evidence": [f"control:{control.pk}"],
                    "conclusion": {
                        "investigation": str(investigation.pk),
                        "outcome": "contradicted",
                        "findings": "Recovery to 0.71 remains below incumbent accuracy 0.74.",
                        "next_action": "Retain the incumbent and investigate data composition.",
                    },
                }
            ),
            {"response_cost": 0.01},
        )
        selected = compound_complete(execution, recovered, monitor)
        assert monitor.summary()["selected_checkpoint"] == "1:0"
        assert selected.identity == original.identity
        finish = training_campaign_agent.claim(campaign)
        training_campaign_agent.accept(
            finish,
            CampaignDecision(
                action="finish",
                proposal=None,
                rationale="Retain the best verified checkpoint",
                evidence=[f"trial:{execution.job.trial.pk}"],
            ),
            {"response_cost": 0.01},
        )
        campaign.refresh_from_db()
        assert campaign.state == "selected"
        selected = training_campaigns.selection_evidence(campaign.selected_trial, "accuracy")
        assert selected["checkpoint"]["identity"] == original.identity
        assert selected["value"] == 0.74

    experiment_engine.advance(child.pk)
    experiment_dispatch.reconcile(parent)
    child.refresh_from_db()
    assert child.state == ("unmet" if stop_before_verification else "completed")
    assert child.execution.nodes.get(node="train").state == (
        "cancelled" if stop_before_verification else "completed"
    )
    lead = parent.agents.get(parent__isnull=True)
    inspect = research.claim(
        lead,
        "inspect-negative-finding",
        "training",
        {"operation": "inspect", "campaign": str(campaign.pk)},
    )
    outer = research_tools.invoke(inspect)
    research.complete(inspect, outer, cost=0)
    outcome = outer["campaign"]["engineering_outcome"]
    assert len(outcome["interventions"]) == 1
    assert outcome["interventions"][0]["control"] == str(control.pk)
    if stop_before_verification:
        assert outcome["interventions"][0]["outcome"] == "inconclusive"
        assert outcome["selected"] is None
    else:
        assert outcome["selected"]["checkpoint"]["identity"] == original.identity
        assert outcome["interventions"][0]["incumbent_comparison"]["outcome"] == "worse"
        assert outcome["interventions"][0]["causal_benefit"] == "unmeasured"
        finding = outer["campaign"]["investigations"][0]
        assert finding["state"] == "resolved" and finding["result"]["outcome"] == "contradicted"
        answer = research.claim(
            lead,
            "report-retained-incumbent",
            "finish",
            {
                "delivery": "outputs",
                "outcome": "completed",
                "summary": (
                    "Retained the verified initial checkpoint: development accuracy 0.74 on "
                    "the fixed 100-row probe. The remedy recovered to 0.71, below the "
                    "incumbent; causal benefit is unmeasured. A data-composition investigation "
                    "is proposed for a separately admitted follow-up."
                ),
            },
        )
        reply = research_tools.invoke(answer)
        research.complete(answer, reply, cost=0)
        parent.refresh_from_db()
        assert parent.state == "completed", reply
        manifest = research.accessible_artifact(parent, reply["verified_record"]["id"])
        facts = json.loads(research.artifact_bytes(manifest, limit=manifest.size))
        record = next(item for item in facts["campaigns"] if item["id"] == str(campaign.pk))
        proof = record["selected"]["selection_evidence"]
        assert proof["checkpoint"]["identity"] == original.identity
        assert proof["value"] == 0.74
        after = [
            check["metrics"]["accuracy"]
            for check in record["trials"][0]["training_trajectory"]
            if check["step"] >= 40
        ]
        assert after == [0.70, 0.71, 0.71]
        assert max(after) < proof["value"]
        assert reply["delivered_flow"] == str(child.pk)
    assert campaign.trials.count() == 1
    assert experiment_dispatch.owned(parent).count() == 1
    assert campaign.evaluation_id is None
    original.refresh_from_db()
    assert original.state == "available" and original.verification["reload_verified"]


@pytest.mark.django_db(transaction=True)
@pytest.mark.covers("work-once")
def test_completed_trial_finish_racing_cancel_retains_unknown_diagnostic_until_original_exit(
    settings, tmp_path, fake_llm, fake_modal
):
    campaign, execution = active_campaign(settings, tmp_path)
    session = runtime_for(execution, tmp_path / "runtime")
    monitor = compound_monitor(execution, tmp_path / "monitor")
    compound_measure(monitor, execution, session, step=10, accuracy=0.74, training_loss=0.5)
    fake_modal.deploy(campaign.runtime["app"], train_function_name("default"), lambda: None)
    episode = training_campaign_agent.claim(campaign)
    diagnostic = training_campaign_agent.accept(
        episode,
        CampaignDecision(
            action="diagnose",
            proposal=None,
            hypothesis=hypothesis(),
            rationale="Measure a suspected class-coverage issue while the configured trial runs",
            evidence=[f"campaign:{campaign.pk}"],
            diagnostic=TrainingDiagnostic(
                source="import json\njson.dump({'count': 4}, open('/output/result.json', 'w'))\n",
                hypothesis="The frozen training set underrepresents one class",
            ),
        ),
        {"response_cost": 0.01},
    )
    fake_modal.sandbox_create_error = TimeoutError("accepted but acknowledgement was lost")
    try:
        training_diagnostics.advance(diagnostic)
    finally:
        fake_modal.sandbox_create_error = None
    diagnostic.refresh_from_db()
    submission = deepcopy(diagnostic.result["diagnostic"]["submission"])
    assert "provider_id" not in submission
    sandbox_id, sandbox = next(iter(fake_modal.sandboxes.items()))
    del fake_modal.sandboxes[sandbox_id]
    selected = None
    try:
        training_diagnostics.advance(diagnostic)
        diagnostic.refresh_from_db()
        assert diagnostic.result["diagnostic"]["recovery"]["state"] == "provider_intent_unresolved"
        selected = compound_complete(execution, session, monitor)
        trial = campaign.trials.get()
        proof = training_campaigns.selection_evidence(trial, campaign.specification["metric"])
        assert proof["eligible"] and proof["checkpoint"]["identity"] == selected.identity
        finish = training_campaign_agent.claim(campaign)
        assert finish is not None
        answer = CampaignDecision(
            action="finish",
            proposal=None,
            rationale="Finish from the now completed trial and retained checkpoint",
            evidence=[f"trial:{trial.pk}"],
        )

        def cancel_while_finish_response_is_held(_):
            training_campaigns.stop(campaign)
            for _ in range(3):
                advance_campaign(str(campaign.pk))
                campaign.refresh_from_db()
                diagnostic.refresh_from_db()
                assert campaign.state == "stopping"
                assert diagnostic.state == "executing"
                assert diagnostic.result["diagnostic"]["submission"] == submission
                assert campaign.selected_trial_id is None and campaign.evaluation_id is None
                assert campaign.trials.count() == 1
            return llm_response(answer, 0.03)

        with pytest.raises(InputValidationError):
            run_during_provider_response(
                campaign, finish, fake_llm, cancel_while_finish_response_is_held
            )
        finish.refresh_from_db()
        assert finish.state == "cancelled"
        assert finish.usage["response_cost"] == pytest.approx(0.03)
        ledger_key = f"openrouter:{finish.usage['provider_request_id']}"
        retained_charge = list(
            BillingTelemetry.objects.filter(idempotency_key=ledger_key).values("id", "amount")
        )
        assert len(retained_charge) == 1
        model_meter.charge_generation(
            billing_ledger.cause(
                campaign.project_id,
                "finetuning-job",
                "training_campaign",
                campaign.pk,
                actor=campaign.created_by_id,
            ),
            finish.usage["provider_request_id"],
            Decimal(str(finish.usage["response_cost"])),
            finish.usage.get("model", ""),
            {},
        )
        assert (
            list(BillingTelemetry.objects.filter(idempotency_key=ledger_key).values("id", "amount"))
            == retained_charge
        )
        assert training_campaign_agent.claim(campaign) is None
        assert sum(item[0] == "sandbox" for item in fake_modal.log) == 1
    finally:
        fake_modal.sandboxes[sandbox_id] = sandbox

    for _ in range(3):
        advance_campaign(str(campaign.pk))
    campaign.refresh_from_db()
    diagnostic.refresh_from_db()
    execution.job.refresh_from_db()
    selected.refresh_from_db()
    assert campaign.state == "stopped"
    assert diagnostic.state == "completed"
    retained = diagnostic.result["diagnostic"]["submission"]
    assert all(retained[key] == value for key, value in submission.items())
    assert retained["provider_id"] == sandbox_id and retained["exit_confirmed_at"]
    assert sandbox.poll() is not None
    assert sum(item[0] == "sandbox" for item in fake_modal.log) == 1
    assert execution.job.status == "succeeded"
    assert selected.state == "available" and selected.verification["reload_verified"]
    assert execution.job.result["checkpoint_selection"] == selected.key
    assert campaign.trials.count() == 1
    assert campaign.selected_trial_id is None and campaign.evaluation_id is None
    assert training_campaign_agent.claim(campaign) is None


def campaign_race_connection(function, *args):
    close_old_connections()
    try:
        return function(*args)
    finally:
        connection.close()


@pytest.mark.django_db(transaction=True)
@pytest.mark.covers("work-once")
def test_simultaneous_claims_keep_one_campaign_writer_without_blocking_another(settings, tmp_path):
    campaign, _ = active_campaign(settings, tmp_path)
    values = {
        key: deepcopy(value)
        for key, value in campaign.specification.items()
        if key not in {"inputs", "supervision"}
    }
    values["request_key"] = "independently-runnable"
    other = training_campaigns.create(campaign.project, user=campaign.created_by, **values)
    start = Barrier(3)
    waiting = [Event(), Event()]

    def claim(identifier, waiter=None):
        candidate = TrainingCampaign.objects.get(pk=identifier)

        def observed(execute, sql, params, many, context):
            if (
                waiter is not None
                and "FOR UPDATE" in sql.upper()
                and TrainingCampaign._meta.db_table in sql
            ):
                waiting[waiter].set()
            return execute(sql, params, many, context)

        start.wait(timeout=15)
        with connection.execute_wrapper(observed):
            episode = training_campaign_agent.claim(candidate)
        return episode.pk if episode else None

    with ThreadPoolExecutor(max_workers=3) as pool:
        with transaction.atomic():
            TrainingCampaign.objects.select_for_update().get(pk=campaign.pk)
            contenders = [
                pool.submit(campaign_race_connection, claim, campaign.pk, index)
                for index in range(2)
            ]
            independent = pool.submit(campaign_race_connection, claim, other.pk)
            assert all(signal.wait(timeout=15) for signal in waiting)
            independent_id = independent.result(timeout=15)
            assert independent_id is not None
            assert all(not contender.done() for contender in contenders)
        claimed = [contender.result(timeout=20) for contender in contenders]

    winners = [identifier for identifier in claimed if identifier is not None]
    assert len(winners) == 1
    assert campaign.decisions.count() == 1
    assert campaign.decisions.get().pk == winners[0]
    assert other.decisions.count() == 1
    assert other.decisions.get().pk == independent_id
    for item in (campaign, other):
        assert (
            item.decisions.filter(state="running", lease_expires_at__gt=timezone.now()).count() == 1
        )
        assert not item.investigations.exists()
    assert campaign.trials.count() == 1 and not other.trials.exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.covers("tenancy")
def test_saved_trial_planner_wins_against_owning_and_unrelated_research_mutations(
    settings, tmp_path, fake_llm
):
    parent, child, campaign, execution = compound_saved_train(settings, tmp_path, fake_llm)
    session = runtime_for(execution, tmp_path / "owner-race-runtime")
    monitor = compound_monitor(execution, tmp_path / "owner-race-monitor")
    compound_measure(monitor, execution, session, step=0, accuracy=0.74, training_loss=1.0)
    compound_measure(monitor, execution, session, step=10, accuracy=0.68, training_loss=0.6)
    decision = control_decision(campaign, execution)
    outsider = research.create(
        campaign.project,
        user=campaign.created_by,
        request_key="unrelated-scientific-owner",
        objective="Inspect an unrelated investigation",
        task={"deliverable": "Retained observation"},
        budget={},
    )
    actions = [
        research.claim(
            owner.agents.get(parent__isnull=True),
            "attempt-campaign-decision",
            "training",
            {
                "operation": "experiment",
                "campaign": str(campaign.pk),
                "arguments": decision.model_dump(mode="json"),
            },
        )
        for owner in (child, outsider)
    ]
    start = Barrier(3)

    def planner():
        start.wait(timeout=15)
        episode = training_campaign_agent.claim(campaign)
        assert episode is not None
        accepted = training_campaign_agent.accept(episode, decision, {"response_cost": 0.01})
        return accepted.pk, accepted.result["control_id"]

    def prohibited(action):
        start.wait(timeout=15)
        # The native training domain service must protect itself even when invoked
        # below the catalogue's friendly "run this stage in the flow" response.
        with pytest.raises(InputValidationError):
            research_tools.training(action, Campaign.model_validate(action.arguments))

    with ThreadPoolExecutor(max_workers=3) as pool:
        admitted = pool.submit(campaign_race_connection, planner)
        rejected = [pool.submit(campaign_race_connection, prohibited, action) for action in actions]
        episode_id, control_id = admitted.result(timeout=20)
        for future in rejected:
            future.result(timeout=20)

    campaign.refresh_from_db()
    assert campaign.decision_owner == "planner" and campaign.decision_agent_id is None
    assert campaign.decisions.count() == 1 and campaign.decisions.get().pk == episode_id
    assert execution.controls.count() == 1
    control = execution.controls.get()
    assert str(control.pk) == control_id and control.origin == "agent"
    assert control.state == "requested" and execution.revision == 0
    assert campaign.investigations.count() == 1 and campaign.trials.count() == 1
    assert not campaign.decisions.filter(state="executing").exists()
    assert campaign.selected_trial_id is None and campaign.evaluation_id is None
    own_read = research.claim(
        parent.agents.get(parent__isnull=True),
        "inspect-owned-campaign",
        "training",
        {"operation": "inspect", "campaign": str(campaign.pk)},
    )
    assert research_tools.invoke(own_read)["campaign"]["id"] == str(campaign.pk)
    foreign_read = research.claim(
        outsider.agents.get(parent__isnull=True),
        "inspect-unrelated-campaign",
        "training",
        {"operation": "inspect", "campaign": str(campaign.pk)},
    )
    assert research_tools.invoke(foreign_read)["campaign"]["id"] == str(campaign.pk)
    assert execution.controls.count() == campaign.decisions.count() == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.covers("lineage")
def test_completed_trial_cannot_publish_while_control_verification_is_pending(
    settings, tmp_path, fake_llm
):
    _, child, campaign, execution = compound_saved_train(settings, tmp_path, fake_llm)
    session = runtime_for(execution, tmp_path / "publication-race-runtime")
    monitor = compound_monitor(execution, tmp_path / "publication-race-monitor")
    compound_measure(monitor, execution, session, step=0, accuracy=0.74, training_loss=1.0)
    compound_measure(monitor, execution, session, step=10, accuracy=0.68, training_loss=0.6)
    episode = training_campaign_agent.claim(campaign)
    accepted = training_campaign_agent.accept(
        episode, control_decision(campaign, execution), {"response_cost": 0.01}
    )
    control = execution.controls.get(pk=accepted.result["control_id"])
    effects = []
    apply_runtime_commands(execution, session, effects, 11)
    execution, _ = drain_runtime(execution, session)
    control.refresh_from_db()
    assert control.state == "applied" and control.verification["state"] == "pending"
    original = compound_complete(execution, session, monitor)
    execution.refresh_from_db()
    assert execution.state == "succeeded"
    finishing = training_campaign_agent.claim(campaign)
    assert finishing is not None
    finish = CampaignDecision(
        action="finish",
        proposal=None,
        rationale="Publish the exact retained checkpoint of the completed trial",
        evidence=[f"trial:{execution.job.trial.pk}"],
    )
    start = Barrier(2)

    def finish_before_verification():
        start.wait(timeout=15)
        with pytest.raises(InputValidationError):
            training_campaign_agent.accept(finishing, finish, {})

    def executor_before_verification():
        start.wait(timeout=15)
        experiment_engine.advance(child.pk)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(campaign_race_connection, function)
            for function in (finish_before_verification, executor_before_verification)
        ]
        for future in futures:
            future.result(timeout=20)

    campaign.refresh_from_db()
    child.refresh_from_db()
    control.refresh_from_db()
    receipt = child.execution.nodes.get(node="train")
    assert control.verification["state"] == "pending"
    assert campaign.state == "running" and campaign.selected_trial_id is None
    assert child.state == "running" and not child.result.get("outputs")
    assert receipt.state != "completed" and receipt.outputs == {}
    assert research_evidence.published_model(campaign.project, execution.job_id) is None
    assert deployment.ensure_training_deployment(str(execution.job_id)) is None

    training_supervisor.verify_controls(execution)
    control.refresh_from_db()
    assert control.verification["state"] == "measured"
    assert control.verification["outcome"] == "inconclusive"
    accepted = training_campaign_agent.accept(finishing, finish, {"response_cost": 0.01})
    assert accepted.state == "completed"
    experiment_engine.advance(child.pk)
    child.refresh_from_db()
    receipt.refresh_from_db()
    assert child.state == "completed" and receipt.state == "completed"
    output = deepcopy(receipt.outputs)
    terminal_result = deepcopy(child.result)
    assert output["model"]["checkpoint"]["identity"] == original.identity
    assert child.result["outputs"]["model"]["checkpoint"]["identity"] == original.identity
    assert output["model"]["checkpoint"]["step"] == 0
    for _ in range(3):
        experiment_engine.advance(child.pk)
    receipt.refresh_from_db()
    child.refresh_from_db()
    campaign.refresh_from_db()
    assert receipt.outputs == output and child.result == terminal_result
    assert child.execution.nodes.filter(node="train").count() == 1
    assert campaign.trials.count() == 1 and campaign.selected_trial_id == execution.job.trial.pk
    binding = research_evidence.published_model(campaign.project, execution.job_id)
    assert binding["checkpoint"]["identity"] == original.identity
    assert execution.controls.count() == 1 and len(effects) == 1
    assert campaign.decisions.count() == 2


def admission_owned_campaign(
    settings,
    tmp_path,
    *,
    parent_seconds=3600,
    decisions=8,
    explicit=None,
    running=True,
    setup=None,
    parent=None,
    research_owner=False,
    sft=None,
):
    source, values = setup or campaign_setup(settings, tmp_path)
    if parent is None:
        mandate = execution_mandates.admission(
            roots=[f"cell:{values[key]}" for key in ("train_cell", "development_cell")],
            explicit=explicit,
        )
        parent = research.initialize(
            source.project,
            user=source.created_by,
            request_key="admitted-campaign-parent",
            objective="Supervise the existing decision-training experiment",
            task={"deliverable": "Measured candidate"},
            execution_mandate=mandate,
            budget={"max_seconds": parent_seconds},
        )
    values = deepcopy(values)
    values["request_key"] = "owned-campaign"
    values["budget"]["max_decisions"] = decisions
    campaign = training_campaigns.create(
        source.project,
        user=source.created_by,
        research_assignment=parent,
        decision_agent=parent.agents.get(parent__isnull=True) if research_owner else None,
        supervision={"scope": "search", "authority": "act"},
        **values,
    )
    trial = training_campaigns.propose(
        campaign,
        request_key="admitted-first-trial",
        proposal=proposal(
            hyperparameters={
                "max_steps": 200,
                "learning_rate": 0.0002,
                "monitoring": {
                    "mode": "steps",
                    "interval_steps": 10,
                    "selection": "development_loss",
                },
            }
        ),
    )
    if sft is not None:
        assert running
        execution = running_provider(trial.job, sft, validation(1, 0.4))
        return parent, campaign, execution
    program = native_training.author(trial.job)
    trial.job.status = "running"
    trial.job.save(update_fields=["status"])
    execution = TrainingExecution.objects.create(
        job=trial.job,
        program=program,
        context=program.context,
        generation=1,
        request_key="retained-running-provider",
        request_fingerprint="f" * 64,
        state="running" if running else "qualified",
        qualification={"state": "passed"},
        limits=trial.job.hyperparameters["execution_limits"],
        configuration=trial.job.hyperparameters,
        started_at=timezone.now() if running else None,
    )
    training_execution.observe(execution, generation=1, events=[validation(1, 0.4)])
    return parent, campaign, execution


def admission_diagnostic(campaign):
    return CampaignDecision(
        action="diagnose",
        proposal=None,
        hypothesis=hypothesis(),
        rationale="Inspect the frozen data while the admitted trial continues",
        evidence=[f"campaign:{campaign.pk}"],
        diagnostic=TrainingDiagnostic(
            source="import json\njson.dump({'count': 4}, open('/output/result.json', 'w'))\n",
            hypothesis="The frozen data may underrepresent one class",
        ),
    )


def admission_diagnostic_exit(episode, fake_modal):
    episode.refresh_from_db()
    submission = episode.result["diagnostic"]["submission"]
    sandbox = fake_modal.sandboxes[submission["provider_id"]]
    fake_modal.files[f"{submission['volume']}:output/stdout.txt"] = b"Measured four rows"
    fake_modal.files[f"{submission['volume']}:output/result.json"] = b'{"count":4}'
    sandbox.exit_code = 0
    return sandbox


@pytest.mark.django_db(transaction=True)
@pytest.mark.covers("work-once")
def test_rest_saved_train_replay_admits_only_its_seed_and_rejects_planner_trials(
    settings, tmp_path, fake_llm
):
    _, original, previous_campaign, _ = compound_saved_train(settings, tmp_path, fake_llm)
    experiment = original.execution.revision.experiment
    revision = original.execution.revision
    before = set(revision.runs.values_list("pk", flat=True))
    client = APIClient()
    client.force_authenticate(previous_campaign.created_by)
    url = f"/api/research-experiments/{experiment.pk}/run/"
    request = {"revision": revision.number, "request_key": "rest-seed-replay", "budget": {}}
    with (
        patch("overbae.tasks.research.advance_flow.delay"),
        patch("overbae.tasks.training_campaigns.advance.delay"),
    ):
        response = client.post(url, request, format="json")
        assert response.status_code == 200, response.data
        run = revision.runs.exclude(pk__in=before).get()
        sources = list(run.execution.nodes.exclude(node="train").values_list("pk", flat=True))
        experiment_engine.execute({"execution": str(run.execution.pk), "ready": sources})
        receipt = run.execution.nodes.get(node="train")
        # submit creates the campaign; the next executor inspection admits the seed.
        experiment_engine.execute({"execution": str(run.execution.pk), "ready": [str(receipt.pk)]})
        campaign = run.campaigns.get()
        assert not campaign.trials.exists()
        assert training_campaign_agent.claim(campaign) is None
        assert not campaign.decisions.exists()
        with pytest.raises(InputValidationError, match="saved training stage"):
            training_campaigns.propose(
                campaign, proposal=proposal(), request_key="planner-before-seed"
            )
        assert not campaign.trials.exists()

        for _ in range(3):
            experiment_engine.advance(run.pk)
        trial = campaign.trials.get()
        assert run.campaigns.count() == 1
        assert trial.job.trial.pk == trial.pk
        assert training_campaigns.supervision(campaign)["scope"] == "trial"
        episode = training_campaign_agent.claim(campaign)
        assert episode is not None and "trial" not in episode.input["available_actions"]
        attempted = CampaignDecision.model_validate(
            {
                "action": "trial",
                "proposal": proposal(),
                "hypothesis": hypothesis(),
                "rationale": "Attempt an additional recipe beyond the configured stage",
                "evidence": [f"campaign:{campaign.pk}"],
            }
        )
        # Constructed retained responses must hit the same domain ownership guard.
        stored = CampaignDecision.model_construct(**attempted.__dict__)
        for candidate in (attempted, stored):
            with pytest.raises(InputValidationError, match="configured trial"):
                training_campaign_agent.accept(episode, candidate, {})
            assert campaign.trials.count() == 1 and not campaign.investigations.exists()
            assert not trial.job.executions.exists()
        training_campaign_agent.accept(episode, wait_decision(campaign), {})
        repeated = client.post(url, request, format="json")
        assert repeated.status_code == 200, repeated.data
        for _ in range(3):
            experiment_engine.advance(run.pk)
        assert list(revision.runs.exclude(pk__in=before).values_list("pk", flat=True)) == [run.pk]
        assert list(campaign.trials.values_list("pk", flat=True)) == [trial.pk]
        assert run.campaigns.count() == 1

    # The same recipe is admissible as a second trial of a search campaign.
    standalone = training_campaigns.create(
        campaign.project,
        user=campaign.created_by,
        **{
            **{
                key: value
                for key, value in campaign.specification.items()
                if key not in {"inputs", "supervision"}
            },
            "request_key": "fresh-search",
            "budget": {
                **campaign.specification["budget"],
                "max_trials": 3,
                "max_concurrent_trials": 2,
            },
        },
    )
    first = training_campaigns.propose(standalone, proposal=proposal(), request_key="search-first")
    second = training_campaigns.propose(
        standalone, proposal=proposal(), request_key="search-second"
    )
    assert first.pk != second.pk and standalone.trials.count() == 2


@pytest.mark.django_db(transaction=True)
@pytest.mark.covers("authentication")
@pytest.mark.parametrize("action", ["trial", "control", "diagnose"])
def test_parent_deadline_expiring_during_model_call_fences_every_campaign_effect(
    settings, tmp_path, fake_llm, sft, time_machine, action
):
    time_machine.move_to(timezone.now(), tick=False)
    parent, campaign, execution = admission_owned_campaign(
        settings, tmp_path, parent_seconds=60, sft=sft
    )
    session = runtime_for(execution, tmp_path / "expired-parent-runtime")
    episode = training_campaign_agent.claim(campaign)
    assert episode is not None
    answer = (
        control_decision(campaign, execution)
        if action == "control"
        else admission_diagnostic(campaign)
        if action == "diagnose"
        else CampaignDecision.model_validate(
            {
                "action": "trial",
                "proposal": proposal(),
                "hypothesis": hypothesis(),
                "rationale": "Compare a second recipe within the admitted search bounds",
                "evidence": [f"campaign:{campaign.pk}"],
            }
        )
    )

    def expire_parent(_):
        time_machine.shift(61)
        assert parent.deadline <= timezone.now()
        assert episode.lease_expires_at > timezone.now()
        assert campaign.deadline > timezone.now()
        return llm_response(answer, 0.02)

    with pytest.raises(InputValidationError):
        run_during_provider_response(campaign, episode, fake_llm, expire_parent)
    episode.refresh_from_db()
    assert episode.state == "failed" and episode.usage["response_cost"] == pytest.approx(0.02)
    assert campaign.trials.count() == 1
    assert not execution.controls.exists()
    assert not campaign.investigations.exists()
    assert not campaign.decisions.filter(state="executing").exists()
    assert training_campaign_agent.claim(campaign) is None
    advance_campaign(str(campaign.pk))
    campaign.refresh_from_db()
    assert campaign.state == "stopping"
    assert execution.controls.get().operation == "stop"
    apply_runtime_commands(execution, session, [], 11)
    session.finish()
    assert session.journal.fact("result") == {"state": "stopped"}
    session.journal.emit("state", session.journal.fact("result"))
    execution, _ = drain_runtime(execution, session)
    execution = training_provider.poll(execution)
    assert execution.submission["exit_confirmed_at"]
    training_cancellation.cancel(execution.job)
    advance_campaign(str(campaign.pk))
    campaign.refresh_from_db()
    assert campaign.state == "stopped" and campaign.evaluation_id is None
    assert campaign.trials.count() == 1


@pytest.mark.covers("recovery")
@pytest.mark.parametrize("trial_succeeds", [False, True])
def test_decision_exhaustion_reconciles_active_trial_and_diagnostic_without_model(
    settings, tmp_path, fake_llm, fake_modal, trial_succeeds
):
    _, campaign, execution = admission_owned_campaign(settings, tmp_path, decisions=1)
    session = runtime_for(execution, tmp_path / "exhausted-decisions-runtime")
    monitor = compound_monitor(execution, tmp_path / "exhausted-decisions-monitor")
    compound_measure(monitor, execution, session, step=20, accuracy=0.75, training_loss=0.5)
    fake_modal.deploy(campaign.runtime["app"], train_function_name("default"), lambda: None)
    episode = training_campaign_agent.claim(campaign)
    diagnostic = training_campaign_agent.accept(episode, admission_diagnostic(campaign), {})
    training_diagnostics.advance(diagnostic)
    diagnostic.refresh_from_db()
    assert diagnostic.state == "executing"
    assert execution.job.status == "running"
    fake_llm.fail(planner_request, status=503, message="Scientific model unavailable")
    calls = len([request for request in fake_llm.requests if planner_request(request)])
    with (
        patch("overbae.tasks.training_campaigns.decide.apply_async"),
        patch("overbae.tasks.training_campaigns.advance.delay"),
    ):
        for _ in range(3):
            advance_campaign(str(campaign.pk))
            campaign.refresh_from_db()
            if token := campaign.planner_dispatch.get("token"):
                campaign_tasks.decide(str(campaign.pk), token)
            assert training_campaign_agent.claim(campaign) is None
            assert campaign.state == "running" and campaign.selected_trial_id is None
            assert campaign.decisions.count() == 1

        selected = None
        if trial_succeeds:
            selected = compound_complete(execution, session, monitor)
        else:
            session.finish(error="Provider failed before publishing a verified candidate")
            session.journal.emit("state", session.journal.fact("result"))
            drain_runtime(execution, session)
            execution.job.status = "failed"
            execution.job.completed_at = timezone.now()
            execution.job.error_message = "Provider failed before publication"
            execution.job.save(update_fields=["status", "completed_at", "error_message"])
        advance_campaign(str(campaign.pk))
        campaign.refresh_from_db()
        diagnostic.refresh_from_db()
        assert campaign.state == "running" and diagnostic.state == "executing"
        assert campaign.selected_trial_id is None
        sandbox = admission_diagnostic_exit(diagnostic, fake_modal)
        for _ in range(3):
            advance_campaign(str(campaign.pk))

    campaign.refresh_from_db()
    diagnostic.refresh_from_db()
    assert diagnostic.state == "completed"
    assert diagnostic.result["diagnostic"]["submission"]["exit_confirmed_at"]
    assert sandbox.poll() == 0
    assert campaign.state == ("selected" if trial_succeeds else "exhausted")
    assert campaign.result["limitation"] == "decision_allowance_exhausted"
    if trial_succeeds:
        proof = training_campaigns.selection_evidence(campaign.selected_trial, "eval_loss")
        assert proof["checkpoint"]["identity"] == selected.identity
        assert proof["value"] == 0.25
    else:
        assert campaign.selected_trial_id is None
    assert campaign.trials.count() == 1 and campaign.decisions.count() == 1
    assert campaign.evaluation_id is None
    assert not training_campaigns.unsettled(campaign)
    assert sum(item[0] == "sandbox" for item in fake_modal.log) == 1
    assert len([request for request in fake_llm.requests if planner_request(request)]) == calls


@pytest.mark.covers("state-machines")
def test_fixed_live_learning_rate_rejects_mutation_but_keeps_diagnosis_and_finish(
    settings, tmp_path, fake_modal
):
    _, campaign, execution = admission_owned_campaign(
        settings,
        tmp_path,
        explicit={"fixed_recipe": {"hyperparameters": {"learning_rate": 0.0002}}},
    )
    session = runtime_for(execution, tmp_path / "fixed-rate-runtime")
    monitor = compound_monitor(execution, tmp_path / "fixed-rate-monitor")
    compound_measure(monitor, execution, session, step=20, accuracy=0.5, training_loss=0.3)
    original = deepcopy(execution.configuration)
    episode = training_campaign_agent.claim(campaign)
    with pytest.raises(InputValidationError, match="explicit recipe constraint"):
        training_campaign_agent.accept(episode, control_decision(campaign, execution), {})
    execution.refresh_from_db()
    assert execution.configuration == original and execution.revision == 0
    assert not execution.controls.exists() and not campaign.investigations.exists()
    training_campaign_agent.accept(episode, wait_decision(campaign), {})
    compound_measure(monitor, execution, session, step=30, accuracy=0.5, training_loss=0.2)
    next_episode = training_campaign_agent.claim(campaign)
    diagnostic = training_campaign_agent.accept(next_episode, admission_diagnostic(campaign), {})
    fake_modal.deploy(campaign.runtime["app"], train_function_name("default"), lambda: None)
    training_diagnostics.advance(diagnostic)
    admission_diagnostic_exit(diagnostic, fake_modal)
    training_diagnostics.advance(diagnostic)
    selected = compound_complete(execution, session, monitor)
    finishing = training_campaign_agent.claim(campaign)
    assert finishing is not None
    training_campaign_agent.accept(
        finishing,
        CampaignDecision(
            action="finish",
            proposal=None,
            rationale="Retain the verified checkpoint without changing the fixed rate",
            evidence=[f"trial:{execution.job.trial.pk}"],
        ),
        {},
    )
    campaign.refresh_from_db()
    assert campaign.state == "selected"
    proof = training_campaigns.selection_evidence(campaign.selected_trial, "eval_loss")
    assert proof["checkpoint"]["identity"] == selected.identity
    execution.refresh_from_db()
    assert execution.configuration["learning_rate"] == 0.0002 and execution.revision == 0
    assert not execution.controls.exists() and campaign.trials.count() == 1
    assert sum(item[0] == "sandbox" for item in fake_modal.log) == 1


@pytest.mark.covers("state-machines")
def test_observe_supervisor_settles_an_actual_completed_trial_without_another_model_or_provider(
    settings, tmp_path, fake_llm, fake_modal
):
    campaign, execution = active_campaign(settings, tmp_path)
    observer = research.initialize(
        campaign.project,
        user=campaign.created_by,
        request_key="observe-retained-running-trial",
        objective="Observe the previously admitted trial and retain its measured outcome",
        task={"deliverable": "Measured outcome"},
        execution_mandate=execution_mandates.admission(
            roots=[
                f"cell:{binding['cell']}" for binding in campaign.specification["inputs"].values()
            ],
            authority="observe",
        ),
        budget={},
    )
    # Retained fixture: the trial was already admitted before observation-only supervision.
    campaign.research_assignment = observer
    campaign.specification["supervision"]["authority"] = "observe"
    campaign.save(update_fields=["research_assignment", "specification"])
    assert training_execution.pending_controls(execution) == []
    execution.refresh_from_db()
    assert execution.state == "running"
    session = runtime_for(execution, tmp_path / "observe-completion-runtime")
    monitor = compound_monitor(execution, tmp_path / "observe-completion-monitor")
    watching = training_campaign_agent.claim(campaign)
    assert watching is not None
    training_campaign_agent.accept(watching, wait_decision(campaign), {})
    compound_measure(monitor, execution, session, step=20, accuracy=0.75, training_loss=0.3)
    selected = compound_complete(execution, session, monitor)
    planner_calls = len([request for request in fake_llm.requests if planner_request(request)])
    provider_effects = list(fake_modal.log)
    # claim itself must settle bookkeeping before asking the model what to do next.
    assert training_campaign_agent.claim(campaign) is None
    for _ in range(3):
        advance_campaign(str(campaign.pk))
    campaign.refresh_from_db()
    assert campaign.state == "selected"
    proof = training_campaigns.selection_evidence(campaign.selected_trial, "eval_loss")
    assert proof["checkpoint"]["identity"] == selected.identity and proof["value"] == 0.25
    assert campaign.decisions.count() == 1 and not execution.controls.exists()
    assert campaign.evaluation_id is None and not training_campaigns.unsettled(campaign)
    assert list(fake_modal.log) == provider_effects
    assert (
        len([request for request in fake_llm.requests if planner_request(request)]) == planner_calls
    )


def invalidate_diagnostic_authority(parent, campaign, fault):
    if fault == "membership":
        ProjectMembership.objects.filter(
            project_id=campaign.project_id, user_id=campaign.created_by_id
        ).delete()
    elif fault == "parent_deadline":
        ResearchAssignment.objects.filter(pk=parent.pk).update(
            deadline=timezone.now() - timedelta(seconds=1)
        )
    else:
        ResearchAssignment.objects.filter(pk=parent.pk).update(state="cancelled")


@pytest.mark.covers("spend-stops")
@pytest.mark.parametrize("fault", ["membership", "parent_deadline", "parent_cancelled"])
@pytest.mark.parametrize("boundary", ["diagnostic", "campaign"])
def test_pending_diagnostic_rechecks_authority_before_its_first_provider_effect(
    settings, tmp_path, fake_modal, fault, boundary
):
    parent, campaign, _ = admission_owned_campaign(settings, tmp_path)
    fake_modal.deploy(campaign.runtime["app"], train_function_name("default"), lambda: None)
    episode = training_campaign_agent.claim(campaign)
    diagnostic = training_campaign_agent.accept(episode, admission_diagnostic(campaign), {})
    invalidate_diagnostic_authority(parent, campaign, fault)
    assert campaign.deadline > timezone.now()

    if boundary == "diagnostic":
        training_diagnostics.advance(diagnostic)
        training_diagnostics.advance(diagnostic)
    else:
        advance_campaign(str(campaign.pk))
        advance_campaign(str(campaign.pk))

    diagnostic.refresh_from_db()
    saved = diagnostic.result["diagnostic"]
    assert diagnostic.state == "completed"
    assert saved["outcome"]["state"] in {"cancelled", "failed"}
    assert not saved.get("submission")
    assert not fake_modal.sandboxes
    assert not [entry for entry in fake_modal.log if entry[0] == "sandbox"]
    assert campaign.trials.count() == 1


@pytest.mark.covers("spend-stops")
def test_diagnostic_rechecks_authority_after_provider_staging(
    settings, tmp_path, fake_modal, monkeypatch
):
    parent, campaign, _ = admission_owned_campaign(settings, tmp_path)
    fake_modal.deploy(campaign.runtime["app"], train_function_name("default"), lambda: None)
    episode = training_campaign_agent.claim(campaign)
    diagnostic = training_campaign_agent.accept(episode, admission_diagnostic(campaign), {})
    original = modal.Volume.from_name
    revoked = False

    def volume_with_revocation(name, **kwargs):
        nonlocal revoked
        volume = original(name, **kwargs)
        if not revoked:
            revoked = True
            invalidate_diagnostic_authority(parent, campaign, "membership")
        return volume

    # Inject the change at the fake external vendor boundary, not a product service.
    monkeypatch.setattr(modal.Volume, "from_name", volume_with_revocation)
    training_diagnostics.advance(diagnostic)
    diagnostic.refresh_from_db()
    assert revoked
    assert diagnostic.state == "completed"
    assert diagnostic.result["diagnostic"]["outcome"]["state"] in {"failed", "cancelled"}
    assert not diagnostic.result["diagnostic"].get("submission")
    assert not fake_modal.sandboxes


@pytest.mark.covers("recovery")
@pytest.mark.parametrize("fault", [None, "acknowledged", "unknown", "not_retryable", "inherited"])
def test_flow_lead_can_repair_only_owned_confirmed_unsubmitted_preparation(
    settings, tmp_path, fake_llm, fake_modal, fault
):
    parent, child, campaign, execution = compound_saved_train(settings, tmp_path, fake_llm)
    job = execution.job
    prep = training_preparation.for_job(job)
    job.refresh_from_db(fields=["preparation"])
    prep.state = "failed"
    prep.error = "Pinned preparation release was unavailable"
    prep.report = {"retryable": fault != "not_retryable"}
    prep.save(update_fields=["state", "error", "report"])
    execution.state = "failed"
    execution.save(update_fields=["state"])
    job.status = "failed"
    job.error_message = prep.error
    job.remote_job_id = "retained-provider-call" if fault == "acknowledged" else ""
    job.provider_submission = (
        {"state": "unknown", "attempt": "retained-attempt", "run_id": "retained-run"}
        if fault == "unknown"
        else {}
    )
    job.save(update_fields=["status", "error_message", "remote_job_id", "provider_submission"])
    campaign.state = "exhausted"
    campaign.save(update_fields=["state"])
    assignment = parent
    if fault == "inherited":
        assignment = research.initialize(
            parent.project,
            user=parent.created_by,
            request_key="checkpoint-observer",
            objective="Inspect the retained campaign",
            task={"deliverable": "Findings"},
            context_roots=[f"training_campaign:{campaign.pk}"],
            execution_mandate=execution_mandates.admission(
                roots=[f"campaign:{campaign.pk}"], families=["read", "author", "train"]
            ),
            budget={},
        )
    owner = assignment.agents.get(parent__isnull=True)
    action = research.claim(
        owner,
        "retry-owned-preparation",
        "training",
        {
            "operation": "retry_preparation",
            "campaign": str(campaign.pk),
            "arguments": {"trial": str(job.trial.pk)},
        },
    )
    retained = (job.remote_job_id, deepcopy(job.provider_submission), job.preparation_id)
    if fault != "inherited":
        assert research_tools.invoke(action)["executed"] is False
        prep.refresh_from_db()
        assert prep.state == "failed"
        job.refresh_from_db()
        assert (job.remote_job_id, job.provider_submission, job.preparation_id) == retained
    if fault is None:
        result = research_tools.training(action, Campaign.model_validate(action.arguments))
        assert result["preparation"] == str(prep.pk)
        assert result["state"] == "queued"
        assert result["trial"] == str(job.trial.pk)
        prep.refresh_from_db()
        assert prep.state == "queued"
    else:
        with pytest.raises(InputValidationError):
            research_tools.training(action, Campaign.model_validate(action.arguments))
        prep.refresh_from_db()
        assert prep.state == "failed"
    job.refresh_from_db()
    assert job.status == "failed"
    assert (job.remote_job_id, job.provider_submission, job.preparation_id) == retained
    assert campaign.trials.count() == 1
    assert child.campaigns.count() == 1
    assert not fake_modal.sandboxes


@pytest.mark.covers("work-once")
def test_repeated_identical_inspection_sleeps_until_new_evidence(settings, tmp_path):
    campaign, execution = active_campaign(settings, tmp_path)
    answer = CampaignDecision(
        action="inspect",
        proposal=None,
        rationale="Inspect the retained development examples",
        evidence=[f"campaign:{campaign.pk}"],
        inspection=TrainingInspection(kind="data", role="development", offset=0, limit=2),
    )
    first = training_campaign_agent.claim(campaign)
    first = training_campaign_agent.accept(first, answer, {})
    reasoning = training_campaign_agent.claim(campaign)
    assert reasoning is not None
    duplicate = training_campaign_agent.accept(reasoning, answer, {})
    assert duplicate.result["inspection"]["reference"] == first.result["inspection"]["reference"]
    assert duplicate.result["inspection"]["result"] == first.result["inspection"]["result"]
    count = campaign.decisions.count()
    for _ in range(3):
        assert training_campaign_agent.claim(campaign) is None
    assert campaign.decisions.count() == count

    training_execution.observe(execution, generation=1, events=[validation(2, 0.3)])
    changed = training_campaign_agent.claim(campaign)
    assert changed is not None
    assert (
        changed.input["observation"]["fingerprint"] != reasoning.input["observation"]["fingerprint"]
    )


def fresh_connection(callback):
    close_old_connections()
    try:
        return callback()
    finally:
        close_old_connections()


@pytest.mark.django_db(transaction=True)
def test_revoked_diagnostic_reader_cannot_complete_a_concurrently_submitted_intent(
    settings, tmp_path, fake_modal
):
    _, campaign, _ = admission_owned_campaign(settings, tmp_path)
    fake_modal.deploy(campaign.runtime["app"], train_function_name("default"), lambda: None)
    episode = training_campaign_agent.accept(
        training_campaign_agent.claim(campaign), admission_diagnostic(campaign), {}
    )
    paused, release = Event(), Event()

    def stale_reader():
        held = False

        def after_reading_unsubmitted(execute, sql, params, many, context):
            nonlocal held
            # advance has read the diagnostic before it first loads/refetches its campaign.
            if (
                not held
                and sql.lstrip().upper().startswith("SELECT")
                and (f'"{TrainingCampaign._meta.db_table}"' in sql)
            ):
                held = True
                paused.set()
                assert release.wait(timeout=20)
            return execute(sql, params, many, context)

        local = type(episode).objects.get(pk=episode.pk)
        with connection.execute_wrapper(after_reading_unsubmitted):
            return training_diagnostics.advance(local)

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(fresh_connection, stale_reader)
        try:
            assert paused.wait(timeout=15)
            fake_modal.sandbox_create_error = TimeoutError("creation response lost")
            training_diagnostics.advance(episode)
            fake_modal.sandbox_create_error = None
            episode.refresh_from_db()
            intent = episode.result["diagnostic"]["submission"]
            assert intent["intent_at"] and not intent.get("provider_id")
            assert len(fake_modal.sandboxes) == 1
            revoke_creator(campaign)
        finally:
            release.set()
        future.result(timeout=20)

    episode.refresh_from_db()
    assert episode.state == "executing"
    assert episode.result["diagnostic"]["submission"] == intent
    assert training_campaigns.unsettled(campaign)
    # Stop and reconcile the retained sandbox, never replace its unknown intent.
    training_campaigns.stop(campaign)
    training_diagnostics.advance(episode)
    episode.refresh_from_db()
    assert episode.state == "completed"
    assert episode.result["diagnostic"]["submission"].get("exit_confirmed_at")
    assert len(fake_modal.sandboxes) == 1


@pytest.mark.django_db(transaction=True)
def test_provider_poll_does_not_deliver_a_scientific_control_after_membership_revocation(
    settings, tmp_path, fake_modal
):
    campaign, execution = active_campaign(settings, tmp_path)
    accepted = training_campaign_agent.accept(
        training_campaign_agent.claim(campaign), control_decision(campaign, execution), {}
    )
    control_id = accepted.result["control_id"]
    sandbox = modal.Sandbox.create("fixture", name=f"training-{execution.pk}")
    execution.provider_id = sandbox.object_id
    execution.save(update_fields=["provider_id"])
    delivered = []

    def bridge(*args, **kwargs):
        path, value = args[3], json.loads(args[4])
        if path == "/status":
            response = {"identity": execution.program.fingerprint, "process": {"state": "running"}}
        elif path.startswith("/events?"):
            response = {"generation": execution.generation, "events": []}
        elif path == "/commands":
            delivered.extend(value["commands"])
            response = {"accepted": [item["id"] for item in value["commands"]]}
        else:
            raise AssertionError(f"Unexpected provider endpoint: {path}")
        return SimpleNamespace(stdout=io.StringIO(json.dumps(response)), wait=lambda: 0)

    fake_modal.sandbox_exec_handler = bridge
    revoke_creator(campaign)
    with suppress(InputValidationError):
        training_provider.poll(execution)
    assert all(item["id"] != control_id for item in delivered)
    assert all(item["operation"] == "stop" for item in delivered)
    assert not execution.controls.filter(pk=control_id, state="applied").exists()


@pytest.mark.django_db(transaction=True)
def test_losing_diagnostic_staging_failure_cannot_settle_another_workers_provider_intent(
    settings, tmp_path, fake_modal, monkeypatch
):
    _, campaign, _ = admission_owned_campaign(settings, tmp_path)
    fake_modal.deploy(campaign.runtime["app"], train_function_name("default"), lambda: None)
    episode = training_campaign_agent.accept(
        training_campaign_agent.claim(campaign), admission_diagnostic(campaign), {}
    )
    paused, release = Event(), Event()
    original = modal.Function.from_name

    def delayed_stage_lookup(*args, **kwargs):
        if not paused.is_set():
            paused.set()
            assert release.wait(timeout=20)
            raise modal.exception.InvalidError("staging image lookup rejected")
        return original(*args, **kwargs)

    monkeypatch.setattr(modal.Function, "from_name", delayed_stage_lookup)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(fresh_connection, lambda: training_diagnostics.advance(episode))
        try:
            assert paused.wait(timeout=15)
            fake_modal.sandbox_create_error = TimeoutError("creation response lost")
            training_diagnostics.advance(type(episode).objects.get(pk=episode.pk))
            fake_modal.sandbox_create_error = None
            retained = type(episode).objects.get(pk=episode.pk).result["diagnostic"]["submission"]
            assert retained["intent_at"] and not retained.get("provider_id")
        finally:
            release.set()
        future.result(timeout=20)
    episode.refresh_from_db()
    assert episode.state == "executing"
    assert episode.result["diagnostic"]["submission"] == retained
    assert len(fake_modal.sandboxes) == 1


@pytest.mark.django_db(transaction=True)
def test_controller_stop_fences_child_campaign_before_stop_worker_propagates(
    settings, tmp_path, fake_llm, fake_modal
):
    parent, child, campaign, _ = compound_saved_train(settings, tmp_path, fake_llm)
    fake_modal.deploy(campaign.runtime["app"], train_function_name("default"), lambda: None)
    diagnostic = training_campaign_agent.accept(
        training_campaign_agent.claim(campaign), admission_diagnostic(campaign), {}
    )
    with patch("overbae.tasks.research.settle_stop.delay"):
        research.stop(parent)
    child.refresh_from_db()
    assert child.state == "running"
    training_diagnostics.advance(diagnostic)
    diagnostic.refresh_from_db()
    assert not diagnostic.result["diagnostic"].get("submission")
    assert not fake_modal.sandboxes


@pytest.mark.django_db(transaction=True)
def test_late_diagnostic_acknowledgement_preserves_a_reconciled_terminal_exit_receipt(
    settings, tmp_path, fake_modal, monkeypatch
):
    _, campaign, _ = admission_owned_campaign(settings, tmp_path)
    fake_modal.deploy(campaign.runtime["app"], train_function_name("default"), lambda: None)
    episode = training_campaign_agent.accept(
        training_campaign_agent.claim(campaign), admission_diagnostic(campaign), {}
    )
    accepted, release_ack = Event(), Event()
    original_create = modal.Sandbox.create
    original_lookup = modal.Sandbox.from_name

    def held_creation_response(*args, **kwargs):
        sandbox = original_create(*args, **kwargs)
        accepted.set()
        assert release_ack.wait(timeout=20)
        return sandbox

    def recovered_then_exited(*args, **kwargs):
        sandbox = original_lookup(*args, **kwargs)
        # Name lookup finds it while live; it exits before the following provider poll.
        sandbox.exit_code = 0
        return sandbox

    monkeypatch.setattr(modal.Sandbox, "create", held_creation_response)
    monkeypatch.setattr(modal.Sandbox, "from_name", recovered_then_exited)

    class InterruptedAfterAcknowledgementError(RuntimeError):
        pass

    def creator():
        acknowledgement_written = False

        def stop_before_another_poll(execute, sql, params, many, context):
            nonlocal acknowledgement_written
            statement = sql.lstrip().upper()
            decision_table = f'"{TrainingCampaignDecision._meta.db_table}"' in sql
            if (
                acknowledgement_written
                and decision_table
                and statement.startswith("SELECT")
                and "FOR UPDATE" not in statement
            ):
                # The acknowledgement's transaction committed; its next refresh has not run.
                raise InterruptedAfterAcknowledgementError(
                    "worker stopped after late acknowledgement"
                )
            result = execute(sql, params, many, context)
            if release_ack.is_set() and decision_table and statement.startswith("UPDATE"):
                acknowledgement_written = True
            return result

        local = type(episode).objects.get(pk=episode.pk)
        with connection.execute_wrapper(stop_before_another_poll):
            return training_diagnostics.advance(local)

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(fresh_connection, creator)
        try:
            assert accepted.wait(timeout=15)
            current = type(episode).objects.get(pk=episode.pk)
            intent = current.result["diagnostic"]["submission"]
            fake_modal.files[f"{intent['volume']}:output/stdout.txt"] = b"Diagnostic completed"
            fake_modal.files[f"{intent['volume']}:output/result.json"] = b'{"count":4}'
            training_diagnostics.advance(current)
            current.refresh_from_db()
            assert current.state == "completed"
            terminal_submission = dict(current.result["diagnostic"]["submission"])
            assert terminal_submission["exit_code"] == 0
            assert terminal_submission["exit_confirmed_at"]
        finally:
            release_ack.set()
        # A repaired store may skip the terminal write entirely; either path must preserve it.
        with suppress(InterruptedAfterAcknowledgementError):
            future.result(timeout=20)

    episode.refresh_from_db()
    assert episode.state == "completed"
    assert episode.result["diagnostic"]["submission"] == terminal_submission
    assert len(fake_modal.sandboxes) == 1


def owned_preparation(settings, tmp_path):
    source, values = campaign_setup(settings, tmp_path)
    owner = research.initialize(
        source.project,
        user=source.created_by,
        request_key="preparation-owner",
        objective="Prepare admitted training data",
        task={"deliverable": "Prepared data"},
        execution_mandate=execution_mandates.admission(
            roots=[f"cell:{values[key]}" for key in ("train_cell", "development_cell")]
        ),
        budget={},
    )
    campaign = training_campaigns.create(
        source.project,
        user=source.created_by,
        research_assignment=owner,
        **{**values, "request_key": "preparation-campaign"},
    )
    trial = training_campaigns.propose(campaign, request_key="seed", proposal=proposal())
    return owner, campaign, trial, training_preparation.for_job(trial.job), values


@pytest.mark.covers("authentication")
@pytest.mark.parametrize("boundary", ["queued", "staged"])
@pytest.mark.parametrize("fault", ["membership", "owner_stopped", "owner_deadline"])
def test_preparation_rechecks_consumer_authority_before_submission(
    settings, tmp_path, sft, monkeypatch, boundary, fault
):
    owner, campaign, _, prep, _ = owned_preparation(settings, tmp_path)

    def invalidate():
        if fault == "membership":
            revoke_creator(campaign)
        elif fault == "owner_stopped":
            with patch("overbae.tasks.research.settle_stop.delay"):
                research.stop(owner)
        else:
            ResearchAssignment.objects.filter(pk=owner.pk).update(
                deadline=timezone.now() - timedelta(seconds=1)
            )

    original_put, staged = modal.Volume.put_file, []

    def put_then_revoke(volume, local, remote):
        result = original_put(volume, local, remote)
        if remote == f"/preparations/{prep.pk}/rows.jsonl.gz":
            staged.append(remote)
            invalidate()
        return result

    if boundary == "queued":
        invalidate()
    else:
        monkeypatch.setattr(modal.Volume, "put_file", put_then_revoke)
    training_preparation.advance(prep.pk)
    training_preparation.advance(prep.pk)
    prep.refresh_from_db()
    assert bool(staged) is (boundary == "staged")
    assert not prep.remote_id and not prep.submission.get("intent_at")
    assert not sft.cloud.spawns() and not sft.cloud.sandboxes


def test_shared_preparation_keeps_an_independently_authorized_consumer(
    settings, tmp_path, sft, monkeypatch
):
    owner, first, _, prep, values = owned_preparation(settings, tmp_path)
    user = User.objects.create_user(email="independent-consumer@example.test")
    ProjectMembership.objects.create(project=first.project, user=user)
    second = training_campaigns.create(
        first.project, user=user, **{**values, "request_key": "independent-preparation"}
    )
    trial = training_campaigns.propose(second, request_key="seed", proposal=proposal())
    assert training_preparation.for_job(trial.job).pk == prep.pk
    original_put = modal.Volume.put_file

    def put_then_revoke(volume, local, remote):
        result = original_put(volume, local, remote)
        if remote == f"/preparations/{prep.pk}/rows.jsonl.gz":
            revoke_creator(first)
        return result

    monkeypatch.setattr(modal.Volume, "put_file", put_then_revoke)
    training_preparation.advance(prep.pk)
    prep.refresh_from_db()
    assert prep.state == "running" and len(sft.cloud.spawns()) == 1
    call = sft.cloud.calls[prep.remote_id]
    call.run()
    training_preparation.advance(prep.pk)
    prep.refresh_from_db()
    assert prep.state == "ready" and not sft.cloud.sandboxes
    assert ProjectMembership.objects.filter(project=first.project, user=user).exists()


def test_revoked_preparation_still_settles_original_provider_call(settings, tmp_path, sft):
    _, campaign, _, prep, _ = owned_preparation(settings, tmp_path)
    training_preparation.advance(prep.pk)
    prep.refresh_from_db()
    call = sft.cloud.calls[prep.remote_id]
    call.cancel_deferred = True
    revoke_creator(campaign)
    training_preparation.advance(prep.pk)
    prep.refresh_from_db()
    assert prep.state == "running" and call.state == "pending"
    assert prep.remote_id == call.object_id and len(sft.cloud.spawns()) == 1
    call.state = "cancelled"
    training_preparation.advance(prep.pk)
    prep.refresh_from_db()
    assert prep.state == "failed" and prep.submission["exit_confirmed_at"]
    assert {identifier for identifier, _ in sft.cloud.cancelled} == {call.object_id}


@pytest.mark.covers("recovery")
@pytest.mark.parametrize(
    "disposition", ["model_call_limit", "model_provider_unavailable", "model_provider_rejected"]
)
def test_unavailable_decisions_keep_admitted_trial_and_its_publication(
    settings, tmp_path, fake_modal, disposition
):
    owner, campaign, execution = admission_owned_campaign(settings, tmp_path)
    owner.specification["budget"]["max_model_calls"] = 1 if disposition == "model_call_limit" else 4
    owner.save(update_fields=["specification"])
    session = runtime_for(execution, tmp_path / "owner-limit-runtime")
    monitor = compound_monitor(execution, tmp_path / "owner-limit-monitor")
    compound_measure(monitor, execution, session, step=20, accuracy=0.75, training_loss=0.5)
    lead = owner.agents.get(parent__isnull=True)
    last = research.claim(lead, "last-model", "model", {})
    research.complete(last, {}, cost=0)
    if disposition == "model_call_limit":
        research_agent.think(research_agent.lease(lead.pk), 1)
    else:
        owner.state, owner.result = "blocked", {"reason": disposition}
        owner.save(update_fields=["state", "result"])
        lead.state, lead.result = "blocked", {"provider_probe": True}
        lead.save(update_fields=["state", "result"])
        research_agent.reconcile(owner)
    owner.refresh_from_db()
    assert owner.state == ("exhausted" if disposition == "model_call_limit" else "blocked")
    assert owner.result["reason"] == disposition
    with patch("overbae.tasks.training_campaigns.decide.apply_async") as decisions:
        advance_campaign(str(campaign.pk))
        assert training_execution.pending_controls(execution) == []
        campaign.refresh_from_db()
        assert campaign.state == "running"
        assert not decisions.called
    assert training_campaign_agent.claim(campaign) is None
    with pytest.raises(InputValidationError):
        training_campaigns.propose(campaign, proposal=proposal(), request_key="new-trial")
    assert campaign.trials.count() == 1 and campaign.decisions.count() == 0
    assert not execution.controls.exists()

    selected = next(item for item in monitor.summary()["checkpoints"] if item["selected"])
    session.finish(artifact=selected["manifest"])
    session.journal.emit("state", session.journal.fact("result"))
    drain_runtime(execution, session)
    execution.refresh_from_db()
    execution.submission = {"run_id": "ft-owner-limit", "volume": "owner-limit-volume"}
    execution.save(update_fields=["submission"])
    fake_modal.deploy(
        campaign.runtime["app"],
        "publish_native_training",
        lambda **kwargs: {"execution_artifact": kwargs["identity"]},
        held=True,
    )
    assert training_provider.publish(execution) is None
    execution.refresh_from_db()
    identity = execution.submission["publication"]["call_id"]
    assert training_provider.publish(execution) is None
    assert not fake_modal.cancelled
    fake_modal.calls[identity].run()
    published = training_provider.publish(execution)
    assert published["execution_artifact"] == fingerprint(selected["manifest"])
    assert training_provider.publish(execution) == published
    assert fake_modal.spawns().count("publish_native_training") == 1
    execution.job.status = "succeeded"
    execution.job.completed_at = timezone.now()
    execution.job.result = {"checkpoint_selection": selected["key"]}
    execution.job.save(update_fields=["status", "completed_at", "result"])
    with patch("overbae.tasks.training_campaigns.decide.apply_async") as decisions:
        advance_campaign(str(campaign.pk))
        assert not decisions.called
    campaign.refresh_from_db()
    assert campaign.state == "selected" and campaign.selected_trial_id == execution.job.trial.pk
    assert not training_campaigns.unsettled(campaign)
    assert campaign.trials.count() == 1 and campaign.decisions.count() == 0
    assert lead.actions.filter(tool="model").count() == 1


@pytest.mark.covers("recovery")
def test_model_call_exhaustion_dispatches_the_retained_queued_trial_once(settings, tmp_path):
    source, values = campaign_setup(settings, tmp_path)
    owner = research.initialize(
        source.project,
        user=source.created_by,
        request_key="queued-trial-owner",
        objective="Execute the admitted trial",
        task={"deliverable": "Measured candidate"},
        execution_mandate=execution_mandates.admission(
            roots=[f"cell:{values[key]}" for key in ("train_cell", "development_cell")]
        ),
        context_roots=[f"cell:{values[key]}" for key in ("train_cell", "development_cell")],
        budget={"max_model_calls": 1},
    )
    campaign = training_campaigns.create(
        source.project,
        user=source.created_by,
        research_assignment=owner,
        **{**values, "request_key": "queued-retained-campaign"},
    )
    trial = training_campaigns.propose(campaign, proposal=proposal(), request_key="queued-seed")
    lead = owner.agents.get(parent__isnull=True)
    last = research.claim(lead, "last-model", "model", {})
    research.complete(last, {}, cost=0)
    research_agent.think(research_agent.lease(lead.pk), 1)
    with (
        patch(
            "overbae.services.training_experiments.run_finetuning.apply_async",
            return_value=SimpleNamespace(id="retained-queued-job-task"),
        ) as dispatched,
        patch("overbae.tasks.training_campaigns.decide.apply_async") as decisions,
    ):
        advance_campaign(str(campaign.pk))
        advance_campaign(str(campaign.pk))
        assert dispatched.call_count == 1
        assert dispatched.call_args.kwargs["kwargs"] == {"job_id": str(trial.job_id)}
        assert not decisions.called
    trial.job.refresh_from_db()
    intent = training_submission.claim(trial.job)
    training_submission.dispatching(trial.job, "retained-queued-job")
    trial.job.refresh_from_db()
    assert trial.job.provider_submission["attempt"] == intent["attempt"]
    assert campaign.trials.count() == 1 and not campaign.decisions.exists()
    with pytest.raises(InputValidationError):
        training_campaigns.propose(campaign, proposal=proposal(), request_key="extra-trial")


@pytest.mark.covers("authentication")
@pytest.mark.parametrize(
    "disposition", ["model_call_limit", "model_provider_unavailable", "model_provider_rejected"]
)
@pytest.mark.parametrize("fault", ["stopped", "revoked", "deadline", "other_block"])
def test_unavailable_decisions_do_not_preserve_training_after_authority_ends(
    settings, tmp_path, fault, disposition
):
    owner, campaign, execution = admission_owned_campaign(settings, tmp_path)
    owner.specification["budget"]["max_model_calls"] = 1 if disposition == "model_call_limit" else 4
    owner.save(update_fields=["specification"])
    lead = owner.agents.get(parent__isnull=True)
    last = research.claim(lead, "last-model", "model", {})
    research.complete(last, {}, cost=0)
    if disposition == "model_call_limit":
        research_agent.think(research_agent.lease(lead.pk), 1)
    else:
        owner.state, owner.result = "blocked", {"reason": disposition}
        owner.save(update_fields=["state", "result"])
        lead.state, lead.result = "blocked", {"provider_probe": True}
        lead.save(update_fields=["state", "result"])
        research_agent.reconcile(owner)
    if fault == "stopped":
        with patch("overbae.tasks.research.settle_stop.delay"):
            research.stop(owner)
    elif fault == "revoked":
        revoke_creator(campaign)
    elif fault == "deadline":
        ResearchAssignment.objects.filter(pk=owner.pk).update(
            deadline=timezone.now() - timedelta(seconds=1)
        )
    else:
        ResearchAssignment.objects.filter(pk=owner.pk).update(
            state="blocked", result={"reason": "unresolved_provider_effect"}
        )
    with patch("overbae.tasks.training_campaigns.decide.apply_async") as decisions:
        advance_campaign(str(campaign.pk))
        assert not decisions.called
    campaign.refresh_from_db()
    assert campaign.state == "stopping"
    assert execution.controls.filter(operation="stop").exists()
    assert campaign.trials.count() == 1 and not campaign.decisions.exists()


@pytest.mark.covers("recovery")
def test_model_call_exhaustion_preserves_the_accepted_diagnostic(settings, tmp_path, fake_modal):
    owner, campaign, execution = admission_owned_campaign(settings, tmp_path)
    episode = training_campaign_agent.accept(
        training_campaign_agent.claim(campaign), admission_diagnostic(campaign), {}
    )
    owner.specification["budget"]["max_model_calls"] = 1
    owner.save(update_fields=["specification"])
    lead = owner.agents.get(parent__isnull=True)
    last = research.claim(lead, "last-model", "model", {})
    research.complete(last, {}, cost=0)
    research_agent.think(research_agent.lease(lead.pk), 1)
    fake_modal.deploy(campaign.runtime["app"], train_function_name("default"), lambda: None)
    training_diagnostics.advance(episode)
    episode.refresh_from_db()
    assert episode.state == "executing"
    identity = episode.result["diagnostic"]["submission"]["provider_id"]
    training_diagnostics.advance(episode)
    assert training_campaign_agent.claim(campaign) is None
    assert campaign.decisions.count() == 1
    sandbox = admission_diagnostic_exit(episode, fake_modal)
    training_diagnostics.advance(episode)
    episode.refresh_from_db()
    assert episode.state == "completed" and sandbox.poll() == 0
    assert episode.result["diagnostic"]["submission"]["provider_id"] == identity
    assert sum(kind == "sandbox" for kind, *_ in fake_modal.log) == 1
    assert execution.job.trial.campaign_id == campaign.pk


@pytest.mark.covers("recovery")
def test_model_call_exhaustion_delivers_the_accepted_control(settings, tmp_path):
    owner, campaign, execution = admission_owned_campaign(settings, tmp_path)
    session = runtime_for(execution, tmp_path / "accepted-control-runtime")
    episode = training_campaign_agent.accept(
        training_campaign_agent.claim(campaign), control_decision(campaign, execution), {}
    )
    control = execution.controls.get(pk=episode.result["control_id"])
    owner.specification["budget"]["max_model_calls"] = 1
    owner.save(update_fields=["specification"])
    lead = owner.agents.get(parent__isnull=True)
    last = research.claim(lead, "last-model", "model", {})
    research.complete(last, {}, cost=0)
    research_agent.think(research_agent.lease(lead.pk), 1)
    effects = []
    commands = apply_runtime_commands(execution, session, effects, 11)
    assert [command["id"] for command in commands] == [str(control.pk)]
    execution, _ = drain_runtime(execution, session)
    control.refresh_from_db()
    assert control.state == "applied" and effects == [("set_learning_rate", 0.00005)]
    for step, loss in ((20, 0.35), (30, 0.3), (40, 0.25)):
        runtime_measure(session, step, loss)
    execution, _ = drain_runtime(execution, session)
    training_supervisor.verify_controls(execution)
    control.refresh_from_db()
    assert control.verification["state"] == "measured"
    with patch("overbae.tasks.training_campaigns.decide.apply_async") as decisions:
        advance_campaign(str(campaign.pk))
        assert not decisions.called
    assert training_campaign_agent.claim(campaign) is None
    assert campaign.decisions.count() == 1 and execution.controls.count() == 1


@pytest.mark.covers("recovery")
@pytest.mark.parametrize("boundary", ["queued", "submitted"])
def test_model_call_exhaustion_preserves_the_admitted_preparation(
    settings, tmp_path, sft, boundary
):
    owner, campaign, trial, prep, _ = owned_preparation(settings, tmp_path)
    if boundary == "submitted":
        training_preparation.advance(prep.pk)
        prep.refresh_from_db()
        assert prep.remote_id
    previous_id = prep.remote_id
    owner.specification["budget"]["max_model_calls"] = 1
    owner.save(update_fields=["specification"])
    lead = owner.agents.get(parent__isnull=True)
    last = research.claim(lead, "last-model", "model", {})
    research.complete(last, {}, cost=0)
    research_agent.think(research_agent.lease(lead.pk), 1)
    training_preparation.advance(prep.pk)
    prep.refresh_from_db()
    assert prep.state == "running" and prep.remote_id
    if previous_id:
        assert prep.remote_id == previous_id
    call = sft.cloud.calls[prep.remote_id]
    training_preparation.advance(prep.pk)
    assert call.state == "pending" and not sft.cloud.cancelled
    call.run()
    training_preparation.advance(prep.pk)
    prep.refresh_from_db()
    assert prep.state == "ready" and prep.remote_id == call.object_id
    assert len(sft.cloud.spawns()) == 1 and not sft.cloud.cancelled
    assert training_preparation.for_job(trial.job).pk == prep.pk
    assert campaign.trials.count() == 1 and not campaign.decisions.exists()


def campaign_before_first_check(settings, tmp_path, *, fixed=None, metric=None):
    source, values = campaign_setup(settings, tmp_path)
    values = deepcopy(values)
    values["request_key"] = "before-first-check"
    values["fixed_recipe"]["hyperparameters"].update(fixed or {})
    values["budget"].update(max_concurrent_trials=1, max_decisions=8)
    if metric:
        values["metric"] = metric
    campaign = training_campaigns.create(source.project, user=source.created_by, **values)
    parameters = {
        "max_steps": 200,
        "learning_rate": 0.0002,
        "head_learning_rate": 0.0001,
        "pre_training_baseline": False,
        "monitoring": {
            "mode": "steps",
            "interval_steps": 10,
            "selection": "development_loss",
        },
        **(fixed or {}),
    }
    trial = training_campaigns.propose(
        campaign, proposal=proposal(hyperparameters=parameters), request_key="initial"
    )
    program = native_training.author(trial.job)
    execution = training_execution.begin(
        trial.job,
        program=program,
        context=program.context,
        request_key="running",
        configuration=trial.job.hyperparameters,
        limits=trial.job.hyperparameters["execution_limits"],
    )
    # These are external boundary fixtures, not a claim of runtime qualification.
    execution = training_execution.observe(
        execution,
        generation=execution.generation,
        events=[
            event(
                1,
                "qualification",
                {
                    "identity": execution.qualification["identity"],
                    "state": "passed",
                    "evidence": {"fixture": "provider observation boundary"},
                },
            ),
            event(2, "state", {"state": "running"}),
        ],
    )
    return campaign, execution


def test_first_development_check_is_not_required_for_fault_and_recovery_decisions(
    settings, tmp_path
):
    campaign, execution = campaign_before_first_check(settings, tmp_path)
    initial = training_campaign_agent.claim(campaign)
    assert initial is not None
    training_campaign_agent.accept(initial, wait_decision(campaign), {})
    training_execution.observe(
        execution,
        generation=1,
        events=[
            event(3, "health", {"code": "healthy"}),
            event(4, "metrics", {"loss": 0.8, "total_steps": 200}, step=1),
            event(5, "heartbeat", {}),
        ],
    )
    assert training_campaign_agent.claim(campaign) is None

    fault = {"code": "checkpoint_write_failed", "message": "Storage unavailable"}
    retained = event(6, "health", fault)
    training_execution.observe(execution, generation=1, events=[retained])
    campaign.refresh_from_db()
    episode = training_campaign_agent.claim(campaign)
    assert episode is not None
    assert episode.input["observation"]["identities"]["trials"][0]["health"] == {
        "sequence": 6,
        "state": fault,
    }
    training_campaign_agent.accept(episode, wait_decision(campaign), {})
    training_execution.observe(execution, generation=1, events=[retained])
    training_execution.observe(
        execution,
        generation=1,
        events=[
            event(7, "health", fault),
            event(8, "heartbeat", {}),
        ],
    )
    assert training_campaign_agent.claim(campaign) is None

    training_execution.observe(
        execution, generation=1, events=[event(9, "health", {"code": "healthy"})]
    )
    recovery = training_campaign_agent.claim(campaign)
    assert recovery is not None
    assert recovery.input["observation"]["identities"]["trials"][0]["health"] == {
        "sequence": 9,
        "state": {},
    }
    training_campaign_agent.accept(recovery, wait_decision(campaign), {})
    assert training_campaign_agent.claim(campaign) is None
    assert not execution.observations.filter(kind__in=["validation", "error"]).exists()


def test_acknowledged_manual_control_wakes_owner_before_first_development_check(settings, tmp_path):
    campaign, execution = campaign_before_first_check(settings, tmp_path)
    initial = training_campaign_agent.claim(campaign)
    training_campaign_agent.accept(initial, wait_decision(campaign), {})
    control = training_execution.request_control(
        execution,
        request_key="manual-clip",
        expected_revision=0,
        operation="set_clip_norm",
        arguments={"value": 1.5},
        origin="user",
        reason="Apply the explicitly requested clipping parameter",
    )
    assert training_campaign_agent.claim(campaign) is None
    receipt = event(
        3,
        "command",
        {
            "id": str(control.pk),
            "fingerprint": control.fingerprint,
            "generation": 1,
            "state": "applied",
            "at_optimizer_boundary": True,
            "configuration": {**execution.configuration, "max_grad_norm": 1.5},
            "revision": 1,
        },
        step=1,
    )
    training_execution.observe(execution, generation=1, events=[receipt])
    episode = training_campaign_agent.claim(campaign)
    assert episode is not None
    retained = episode.input["observation"]["identities"]["trials"][0]["controls"]
    assert any(item["id"] == str(control.pk) and item["state"] == "applied" for item in retained)
    training_campaign_agent.accept(episode, wait_decision(campaign), {})
    training_execution.observe(execution, generation=1, events=[receipt])
    assert training_campaign_agent.claim(campaign) is None
    assert not execution.observations.filter(kind="validation").exists()


@pytest.mark.parametrize(
    "fixed,operation,value,rejected",
    [
        (
            {"learning_rate": 0.0002, "head_learning_rate": 0.0001},
            "set_learning_rate",
            0.0002,
            True,
        ),
        ({"head_learning_rate": 0.0001}, "set_learning_rate", 0.0002, True),
        ({"learning_rate": 0.0002}, "set_learning_rate", 0.0002, False),
        (
            {"learning_rate": 0.0002, "head_learning_rate": 0.0002},
            "set_learning_rate",
            0.0002,
            False,
        ),
        ({}, "set_learning_rate", 0.0003, False),
        ({"learning_rate": 0.0002, "head_learning_rate": 0.0001}, "set_clip_norm", 0.8, False),
    ],
)
def test_absolute_parameter_control_respects_all_affected_fixed_recipe_fields(
    settings, tmp_path, fixed, operation, value, rejected
):
    campaign, execution = campaign_before_first_check(settings, tmp_path, fixed=fixed)
    training_execution.observe(
        execution,
        generation=1,
        events=[
            validation(3, 0.4),
            validation(4, 0.7),
        ],
    )
    episode = training_campaign_agent.claim(campaign)
    assert episode is not None
    result = control_decision(
        campaign,
        execution,
        control={
            "execution": str(execution.pk),
            "expected_revision": 0,
            "operation": operation,
            "value": value,
            "metric": "eval_loss",
        },
    )
    original = deepcopy(execution.configuration)
    if rejected:
        with pytest.raises(InputValidationError, match="explicit recipe constraint"):
            training_campaign_agent.accept(episode, result, {})
        assert not execution.controls.exists()
        assert not campaign.investigations.exists()
        execution.refresh_from_db()
        assert execution.configuration == original and execution.revision == 0
    else:
        training_campaign_agent.accept(episode, result, {})
        requested = execution.controls.get()
        assert requested.state == "requested"
        assert requested.operation == operation and requested.arguments == {"value": value}
        assert campaign.investigations.count() == 1


@pytest.mark.parametrize("receipt_first", [False, True])
@pytest.mark.parametrize(
    "metric", ["eval_loss", "expected_score_mae", "task/quality", "generation/accuracy"]
)
def test_completed_check_and_observation_admit_only_one_review(
    settings, tmp_path, receipt_first, metric
):
    campaign, execution = campaign_before_first_check(settings, tmp_path, metric="/" + metric)
    initial = training_campaign_agent.claim(campaign)
    training_campaign_agent.accept(initial, wait_decision(campaign), {})

    def measured(value):
        if metric == "task/quality":
            return {"task": {"quality": value}}
        if metric == "generation/accuracy":
            return {
                "generation": {
                    "accuracy": value,
                    "expected": 4,
                    "scored": 4,
                    "coverage": 1.0,
                    "per_class": {"positive": {"recall": value}},
                }
            }
        return {metric: value}

    metrics = measured(0.5)
    receipt = monitoring_receipt(
        metrics=metrics,
        coverage={"expected": 4, "scored": 4},
        facts={"generation_sample_fingerprint": "c" * 64},
    )
    generated = metric == "generation/accuracy"
    observation = event(
        execution.observed_sequence + 1,
        "validation",
        {
            "sample_fingerprint": "c" * 64 if generated else receipt["sample_fingerprint"],
            "configuration_revision": execution.revision,
            "metrics": {
                "generation/" + key: value
                for key, value in metrics["generation"].items()
                if type(value) in {int, float}
            }
            if generated
            else {metric: 0.5},
            "coverage": {"expected": 4, "evaluated": 4, "complete": True},
        },
        step=receipt["step"],
    )

    def deliver_receipt():
        training_monitoring.observe(execution.job, {"checks": [receipt]})

    def deliver_observation():
        training_execution.observe(execution, generation=execution.generation, events=[observation])

    first, second = (
        (deliver_receipt, deliver_observation)
        if receipt_first
        else (deliver_observation, deliver_receipt)
    )
    first()
    review = training_campaign_agent.claim(campaign)
    assert review is not None
    training_campaign_agent.accept(review, wait_decision(campaign), {})
    second()
    assert training_campaign_agent.claim(campaign) is None
    assert execution.job.validation_runs.count() == 1
    assert execution.observations.filter(kind="validation").count() == 1
    second()
    assert training_campaign_agent.claim(campaign) is None
    next_receipt = monitoring_receipt(
        key=f"1:development:{receipt['step'] + 10}",
        step=receipt["step"] + 10,
        metrics=measured(0.4),
        coverage={"expected": 4, "scored": 4},
        facts={"generation_sample_fingerprint": "c" * 64},
    )
    training_monitoring.observe(execution.job, {"checks": [next_receipt]})
    assert training_campaign_agent.claim(campaign) is not None


def test_failed_first_development_receipt_wakes_owner_without_validation_observation(
    settings, tmp_path
):
    campaign, execution = campaign_before_first_check(settings, tmp_path)
    initial = training_campaign_agent.claim(campaign)
    assert initial is not None
    training_campaign_agent.accept(initial, wait_decision(campaign), {})
    pending = monitoring_receipt("running", metrics={}, coverage={"expected": 4, "scored": 0})
    training_monitoring.observe(execution.job, {"checks": [pending]})
    assert training_campaign_agent.claim(campaign) is None

    failed = {
        **pending,
        "state": "failed",
        "error": {"code": "development_worker_failed", "message": "Worker exited"},
    }
    training_monitoring.observe(execution.job, {"checks": [failed]})
    check = execution.job.validation_runs.get()
    campaign.refresh_from_db()
    episode = training_campaign_agent.claim(campaign)
    assert episode is not None
    retained = episode.input["observation"]["identities"]["trials"][0]["development_receipts"]
    assert retained == [
        {
            "id": str(check.pk),
            "state": "failed",
            "receipt_fingerprint": check.receipt_fingerprint,
            "sample_fingerprint": pending["sample_fingerprint"],
        }
    ]
    training_campaign_agent.accept(episode, wait_decision(campaign), {})
    training_monitoring.observe(execution.job, {"checks": [failed]})
    training_monitoring.observe(execution.job, {"checks": [pending]})
    assert training_campaign_agent.claim(campaign) is None
    assert execution.job.validation_runs.count() == 1
    assert not execution.observations.filter(kind__in=["validation", "error"]).exists()


def test_settled_diagnostic_wakes_waiting_owner_before_first_development_check(
    settings, tmp_path, fake_modal
):
    campaign, execution = campaign_before_first_check(settings, tmp_path)
    initial = training_campaign_agent.claim(campaign)
    assert initial is not None
    diagnostic = training_campaign_agent.accept(initial, admission_diagnostic(campaign), {})
    fake_modal.deploy(campaign.runtime["app"], train_function_name("default"), lambda: None)
    training_diagnostics.advance(diagnostic)
    diagnostic.refresh_from_db()
    assert diagnostic.state == "executing"

    waiting = training_campaign_agent.claim(campaign)
    assert waiting is not None
    training_campaign_agent.accept(waiting, wait_decision(campaign), {})
    training_diagnostics.advance(diagnostic)
    assert training_campaign_agent.claim(campaign) is None

    sandbox = admission_diagnostic_exit(diagnostic, fake_modal)
    training_diagnostics.advance(diagnostic)
    diagnostic.refresh_from_db()
    assert diagnostic.state == "completed" and sandbox.poll() == 0
    campaign.refresh_from_db()
    episode = training_campaign_agent.claim(campaign)
    assert episode is not None
    retained = episode.input["observation"]["identities"]["diagnostics"]
    assert len(retained) == 1 and retained[0]["id"] == str(diagnostic.pk)
    assert retained[0]["state"] == "completed"
    outcome = retained[0]["result__diagnostic__outcome"]
    assert outcome["state"] == "completed"
    assert outcome["observations"] == {"count": 4}
    training_campaign_agent.accept(episode, wait_decision(campaign), {})
    training_diagnostics.advance(diagnostic)
    assert training_campaign_agent.claim(campaign) is None
    assert not execution.observations.filter(kind__in=["validation", "error"]).exists()
    assert sum(item[0] == "sandbox" for item in fake_modal.log) == 1


def test_compute_allowance_band_wakes_owner_before_first_development_check(
    settings, tmp_path, fake_modal, time_machine
):
    time_machine.move_to(timezone.now(), tick=False)
    campaign, execution = campaign_before_first_check(settings, tmp_path)
    release = execution.program.manifest["runtime"]
    fake_modal.deploy(release["app"], train_function_name("default"), lambda: None)
    # Arrange the fixture's pre-submission phase before admitting its fake provider call.
    execution.state = "qualified"
    execution.save(update_fields=["state"])
    package = training_provider.stage(
        execution,
        run_id="before-first-check-budget",
        engine_environment={
            "UNSLOTH_IMAGE": "default",
            "BASE_MODEL_PATH": "/weights/.base_models/fixture",
            "LEARNING_RATE": "0.0002",
        },
        gpu_type="H100",
        gpu_count=1,
    )
    provider_id = training_provider.launch(execution, package)
    execution = training_execution.observe(
        execution, generation=1, events=[event(3, "state", {"state": "running"})]
    )
    lease = package["allowance"]["seconds"]
    initial = training_campaign_agent.claim(campaign)
    assert initial is not None
    assert initial.input["observation"]["identities"]["trials"][0]["compute_budget_band"] == 0
    training_campaign_agent.accept(initial, wait_decision(campaign), {})
    time_machine.shift(lease * 0.1)
    assert training_campaign_agent.claim(campaign) is None

    time_machine.shift(lease * 0.41)
    campaign.refresh_from_db()
    halfway = training_campaign_agent.claim(campaign)
    assert halfway is not None
    assert halfway.input["observation"]["identities"]["trials"][0]["compute_budget_band"] == 1
    training_campaign_agent.accept(halfway, wait_decision(campaign), {})
    time_machine.shift(lease * 0.05)
    assert training_campaign_agent.claim(campaign) is None

    time_machine.shift(lease * 0.25)
    low = training_campaign_agent.claim(campaign)
    assert low is not None
    assert low.input["observation"]["identities"]["trials"][0]["compute_budget_band"] == 2
    training_campaign_agent.accept(low, wait_decision(campaign), {})
    time_machine.shift(lease * 0.01)
    assert training_campaign_agent.claim(campaign) is None
    assert not execution.observations.filter(kind__in=["validation", "error"]).exists()
    assert fake_modal.sandboxes[provider_id].poll() is None
    assert sum(item[0] == "sandbox" for item in fake_modal.log) == 1


def test_sibling_first_measurement_wakes_owner_before_its_own_development_check(settings, tmp_path):
    campaign, execution = campaign_before_first_check(settings, tmp_path)
    assignment = research.create(
        campaign.project,
        user=campaign.created_by,
        request_key="before-first-check-comparison",
        objective="Compare the first retained development measurement",
        task={"deliverable": "Measured comparison"},
        context_roots=[
            f"cell:{campaign.specification['inputs'][role]['cell']}"
            for role in ("train", "development")
        ],
        budget={},
    )
    campaign.research_assignment = assignment
    campaign.save(update_fields=["research_assignment"])
    sibling = training_campaigns.create(
        campaign.project,
        user=campaign.created_by,
        research_assignment=assignment,
        **{
            **{key: value for key, value in campaign.specification.items() if key != "inputs"},
            "request_key": "before-first-check-sibling",
        },
    )
    sibling_trial = training_campaigns.propose(
        sibling, proposal=proposal(), request_key="comparison"
    )
    initial = training_campaign_agent.claim(campaign)
    assert initial is not None
    training_campaign_agent.accept(initial, wait_decision(campaign), {})
    assert training_campaign_agent.claim(campaign) is None

    measured = monitoring_receipt(metrics={"eval_loss": 0.2}, coverage={"expected": 4, "scored": 4})
    training_monitoring.observe(sibling_trial.job, {"checks": [measured]})
    check = sibling_trial.job.validation_runs.get()
    campaign.refresh_from_db()
    episode = training_campaign_agent.claim(campaign)
    assert episode is not None
    comparison = next(
        item
        for item in episode.input["comparisons"]
        if item["reference"] == f"campaign:{sibling.pk}"
    )
    retained_trial = next(
        item for item in comparison["trials"] if item["id"] == str(sibling_trial.pk)
    )
    assert len(retained_trial["development"]) == 1
    retained = retained_trial["development"][0]
    assert retained["reference"] == f"development:{check.pk}"
    assert retained["receipt"] == check.receipt_fingerprint
    assert retained["metrics"]["eval_loss"] == 0.2
    training_campaign_agent.accept(episode, wait_decision(campaign), {})
    training_monitoring.observe(sibling_trial.job, {"checks": [measured]})
    assert training_campaign_agent.claim(campaign) is None
    assert not execution.observations.filter(kind__in=["validation", "error"]).exists()
    assert not execution.job.validation_runs.exists()


def provider_campaign(settings, tmp_path, fake_modal, *, setup=None, parent=None):
    owner, campaign, execution = admission_owned_campaign(
        settings, tmp_path, decisions=1, running=False, setup=setup, parent=parent
    )
    fake_modal.deploy(campaign.runtime["app"], train_function_name("default"), lambda: None)
    package = training_provider.stage(
        execution,
        run_id=f"ft-expiry-{execution.pk.hex}",
        engine_environment={
            "UNSLOTH_IMAGE": "default",
            "BASE_MODEL_PATH": "/weights/.base_models/fixture",
            "LEARNING_RATE": "0.0002",
        },
        gpu_type="H100",
        gpu_count=1,
    )
    training_provider.launch(execution, package)
    execution.refresh_from_db()
    job = execution.job
    job.provider = "modal"
    job.remote_job_id = f"training:{execution.pk}"
    job.requested_configuration = {
        **(job.requested_configuration or {}),
        "runtime": campaign.runtime,
    }
    job.max_retries = 0
    job.save(update_fields=["provider", "remote_job_id", "requested_configuration", "max_retries"])
    session = runtime_for(execution, tmp_path / "expired-decision-runtime")
    session.journal.emit("state", {"state": "running"}, step=0)
    drain_runtime(execution, session)
    monitor = compound_monitor(execution, tmp_path / "expired-decision-monitor")
    compound_measure(monitor, execution, session, step=20, accuracy=0.75, training_loss=0.5)
    return owner, campaign, execution, session, monitor


def settle_provider_campaign(execution, session, monitor, fake_modal, *, succeeded):
    selected = next(item for item in monitor.summary()["checkpoints"] if item["selected"])
    if succeeded:
        session.finish(artifact=selected["manifest"])
    else:
        session.finish(error="The original provider execution failed")
    session.journal.emit("state", session.journal.fact("result"))
    execution.refresh_from_db()
    volume = execution.submission["volume"]
    fake_modal.files[f"{volume}:events.json"] = json.dumps(
        session.journal.events(0, limit=500)
    ).encode()
    fake_modal.files[f"{volume}:workspace/monitoring.json"] = json.dumps(monitor.summary()).encode()
    fake_modal.sandboxes[execution.provider_id].exit_code = 0 if succeeded else 1
    if succeeded:
        fake_modal.deploy(
            execution.program.manifest["runtime"]["app"],
            "publish_native_training",
            lambda **kwargs: {
                "execution_artifact": kwargs["identity"],
                "artifact_identity": kwargs["identity"],
            },
            held=True,
        )
        assert observe_finetuning_job(execution.job)["status"] == "running"
        execution.refresh_from_db()
        call = fake_modal.calls[execution.submission["publication"]["call_id"]]
        call.run()
    with patch("overbae.tasks.model_deployment.register_finetuned_model.delay") as deploy:
        observed = observe_finetuning_job(execution.job)
    execution.refresh_from_db()
    execution.job.refresh_from_db()
    assert observed["status"] == ("succeeded" if succeeded else "failed")
    assert deploy.call_count == 0
    if succeeded:
        proof = training_campaigns.published_checkpoint(execution.job)
        assert proof["checkpoint"]["identity"] == selected["identity"]
    assert execution.submission["exit_confirmed_at"]
    assert fake_modal.sandboxes[execution.provider_id].poll() is not None
    assert not training_provider.pending_publications(
        TrainingExecution.objects.filter(pk=execution.pk)
    ).exists()
    return execution.job.trial


@pytest.mark.covers("recovery")
@pytest.mark.parametrize(
    ("entry", "succeeded"),
    [("advance", True), ("advance", False), ("finish", True), ("finish", False), ("select", True)],
)
def test_settlement_retires_expired_decisions_after_provider_exit(
    settings, tmp_path, fake_modal, fake_llm, time_machine, entry, succeeded
):
    time_machine.move_to(timezone.now(), tick=False)
    owner, campaign, execution, session, monitor = provider_campaign(settings, tmp_path, fake_modal)
    episode = training_campaign_agent.claim(campaign)
    episode.refresh_from_db()
    assert episode is not None
    original = (
        episode.lease,
        deepcopy(episode.input),
        deepcopy(episode.usage),
        episode.reservation_usd,
    )
    trial = settle_provider_campaign(execution, session, monitor, fake_modal, succeeded=succeeded)
    assert training_campaigns.unsettled(campaign)
    time_machine.shift(301)
    with patch("overbae.tasks.training_campaigns.decide.apply_async") as scheduled:
        if entry == "advance":
            advance_campaign(str(campaign.pk))
        elif entry == "finish":
            training_campaigns.finish(campaign)
        else:
            training_campaigns.select(campaign, trial_id=trial.pk)
    episode.refresh_from_db()
    campaign.refresh_from_db()
    assert episode.state == "failed" and episode.result["reason"] == "lease_expired"
    assert (episode.lease, episode.input, episode.usage, episode.reservation_usd) == original
    assert episode.completed_at is not None
    assert campaign.decisions.count() == 1 and not scheduled.called
    assert campaign.state == ("selected" if succeeded else "exhausted")
    assert campaign.selected_trial_id == (trial.pk if succeeded else None)
    assert not training_campaigns.unsettled(campaign)
    owners = ResearchAssignment.objects.filter(pk=owner.pk)
    assert not training_campaigns.pending_work(owners)
    assert not research_effects.pending(owners)
    assert not [request for request in fake_llm.requests if planner_request(request)]
    assert len(fake_modal.sandboxes) == 1
    assert fake_modal.spawns().count("publish_native_training") == int(succeeded)


@pytest.mark.covers("recovery")
@pytest.mark.parametrize("succeeded", [False, True])
def test_periodic_reconciliation_retires_decisions_left_on_terminal_campaigns(
    settings, tmp_path, fake_modal, time_machine, succeeded
):
    time_machine.move_to(timezone.now(), tick=False)
    owner, campaign, execution, session, monitor = provider_campaign(settings, tmp_path, fake_modal)
    episode = training_campaign_agent.claim(campaign)
    episode.refresh_from_db()
    trial = settle_provider_campaign(execution, session, monitor, fake_modal, succeeded=succeeded)
    time_machine.shift(301)
    # An interrupted settlement can leave a running decision on a terminal campaign.
    TrainingCampaign.objects.filter(pk=campaign.pk).update(
        state="selected" if succeeded else "exhausted",
        selected_trial=trial if succeeded else None,
        completed_at=None if succeeded else timezone.now(),
    )
    campaign.refresh_from_db()
    retained = (campaign.state, campaign.selected_trial_id, campaign.completed_at)
    original_usage, original_reservation = deepcopy(episode.usage), episode.reservation_usd
    owners = ResearchAssignment.objects.filter(pk=owner.pk)
    assert training_campaigns.pending_work(owners) and research_effects.pending(owners)
    with patch("overbae.tasks.training_campaigns.advance.delay") as dispatch:
        campaign_tasks.reconcile()
    sent = [call.args[0] for call in dispatch.call_args_list]
    assert sent.count(str(campaign.pk)) == 1
    advance_campaign(str(campaign.pk))
    episode.refresh_from_db()
    campaign.refresh_from_db()
    assert episode.state == "failed" and episode.result["reason"] == "lease_expired"
    assert episode.usage == original_usage and episode.reservation_usd == original_reservation
    assert (campaign.state, campaign.selected_trial_id, campaign.completed_at) == retained
    assert not training_campaigns.pending_work(owners)
    assert not research_effects.pending(owners)
    completed = episode.completed_at
    advance_campaign(str(campaign.pk))
    episode.refresh_from_db()
    assert episode.completed_at == completed and campaign.decisions.count() == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.covers("work-once")
def test_terminal_settlement_fences_late_planner_effect_and_keeps_original_usage(
    settings, tmp_path, fake_modal, fake_llm, time_machine
):
    time_machine.move_to(timezone.now(), tick=False)
    _, campaign, execution, session, monitor = provider_campaign(settings, tmp_path, fake_modal)
    episode = training_campaign_agent.claim(campaign)
    episode.refresh_from_db()
    original_lease, original_reservation = episode.lease, episode.reservation_usd
    entered, release = Event(), Event()
    late = CampaignDecision(
        action="finish",
        proposal=None,
        rationale="Select the measured candidate",
        evidence=[f"campaign:{campaign.pk}"],
    )

    def response(request):
        entered.set()
        assert release.wait(15), "The test did not release the abandoned planner response"
        return llm_response(late, 0.03)

    fake_llm.on(planner_request, response)
    with patch("overbae.tasks.training_campaigns.decide.apply_async") as scheduled:
        thread, result = worker_result(
            lambda: training_campaign_agent.run(campaign, episode=episode)
        )
        try:
            assert entered.wait(15), "The planner did not reach the provider barrier"
            trial = settle_provider_campaign(
                execution, session, monitor, fake_modal, succeeded=True
            )
            time_machine.shift(301)
            advance_campaign(str(campaign.pk))
            episode.refresh_from_db()
            campaign.refresh_from_db()
            assert campaign.state == "selected" and campaign.selected_trial_id == trial.pk
            assert episode.state == "failed" and episode.result["reason"] == "lease_expired"
            assert episode.usage == {} and episode.reservation_usd == original_reservation
            retained = deepcopy(campaign.result)
        finally:
            release.set()
            succeeded, returned = join_result(thread, result)
        assert not scheduled.called
    assert not succeeded and isinstance(returned, InputValidationError)
    episode.refresh_from_db()
    campaign.refresh_from_db()
    assert episode.state == "failed" and episode.result["reason"] == "lease_expired"
    assert episode.lease == original_lease and episode.reservation_usd == original_reservation
    assert episode.usage["response_cost"] == pytest.approx(0.03)
    assert campaign.state == "selected" and campaign.selected_trial_id == trial.pk
    assert campaign.result == retained and campaign.decisions.count() == 1
    key = f"openrouter:{episode.usage['provider_request_id']}"
    charged = list(BillingTelemetry.objects.filter(idempotency_key=key).values("id", "amount"))
    assert len(charged) == 1 and charged[0]["amount"] < Decimal("0")
    model_meter.charge_generation(
        billing_ledger.cause(
            campaign.project_id,
            "finetuning-job",
            "training_campaign",
            campaign.pk,
            actor=campaign.created_by_id,
        ),
        episode.usage["provider_request_id"],
        Decimal(str(episode.usage["response_cost"])),
        episode.usage.get("model", ""),
        {},
    )
    assert (
        list(BillingTelemetry.objects.filter(idempotency_key=key).values("id", "amount")) == charged
    )
    assert len([request for request in fake_llm.requests if planner_request(request)]) == 1
    assert len(fake_modal.sandboxes) == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.covers("authentication")
@pytest.mark.parametrize(
    "change",
    ["current", "parent_stop", "membership", "parent_deadline", "campaign_deadline", "lease"],
)
def test_claimed_campaign_decision_rechecks_authority_before_model_send(
    settings, tmp_path, fake_llm, time_machine, change
):
    time_machine.move_to(timezone.now(), tick=False)
    parent, campaign, execution = admission_owned_campaign(
        settings,
        tmp_path,
        parent_seconds=60 if change == "parent_deadline" else 7200,
    )
    if change == "campaign_deadline":
        time_machine.move_to(campaign.deadline - timedelta(seconds=30), tick=False)
    episode = training_campaign_agent.claim(campaign)
    assert episode is not None
    episode.refresh_from_db()
    retained_lease, reservation = episode.lease, episode.reservation_usd
    answer = control_decision(campaign, execution)
    fake_llm.on(planner_request, lambda request: llm_response(answer, 0.02))
    before = len([request for request in fake_llm.requests if planner_request(request)])

    if change == "parent_stop":
        # Keep downstream cancellation queued: the parent fence alone must stop admission.
        with patch("overbae.tasks.research.settle_stop.delay"):
            research.stop(parent)
        campaign.refresh_from_db()
        assert campaign.state == "running"
    elif change == "membership":
        revoke_creator(campaign)
    elif change == "parent_deadline":
        time_machine.shift(61)
        assert parent.deadline <= timezone.now() < campaign.deadline
        assert episode.lease_expires_at > timezone.now()
    elif change == "campaign_deadline":
        time_machine.shift(31)
        assert campaign.deadline <= timezone.now() < parent.deadline
        assert episode.lease_expires_at > timezone.now()
    elif change == "lease":
        time_machine.shift(301)
        assert episode.lease_expires_at <= timezone.now()
        assert campaign.deadline > timezone.now() and parent.deadline > timezone.now()

    result = training_campaign_agent.run(campaign, episode=episode)
    episode.refresh_from_db()
    after = len([request for request in fake_llm.requests if planner_request(request)])
    if change == "current":
        assert result.state == "completed" and after == before + 1
        assert episode.usage["response_cost"] == pytest.approx(0.02)
        assert execution.controls.get().operation == "set_learning_rate"
    else:
        assert result is None and after == before
        assert episode.usage == {}
        assert not execution.controls.exists()
        assert not campaign.investigations.exists()
        assert not BillingTelemetry.objects.filter(
            cause_kind="training_campaign", cause_id=str(campaign.pk)
        ).exists()
    assert episode.lease == retained_lease and episode.reservation_usd == reservation
    assert campaign.trials.count() == 1 and campaign.decisions.count() == 1

    retained = (
        episode.state,
        deepcopy(episode.result),
        deepcopy(episode.usage),
        episode.completed_at,
    )
    controls = list(execution.controls.values_list("pk", flat=True))
    assert training_campaign_agent.run(campaign, episode=episode) is None
    episode.refresh_from_db()
    assert len([request for request in fake_llm.requests if planner_request(request)]) == after
    assert (episode.state, episode.result, episode.usage, episode.completed_at) == retained
    assert list(execution.controls.values_list("pk", flat=True)) == controls


@pytest.mark.django_db(transaction=True)
@pytest.mark.covers("authentication")
@pytest.mark.parametrize("owner", ["parent", "controller", "research"])
@pytest.mark.parametrize("stop_first", [False, True])
def test_campaign_response_serializes_with_owner_stop(
    settings, tmp_path, fake_llm, owner, stop_first
):
    if owner == "controller":
        stopping, _, campaign, execution = compound_saved_train(settings, tmp_path, fake_llm)
        training_execution.observe(execution, generation=1, events=[validation(2, 0.4)])
    else:
        stopping, campaign, execution = admission_owned_campaign(
            settings, tmp_path, research_owner=owner == "research"
        )
    decision = control_decision(campaign, execution)
    if owner == "research":
        action = research.claim(
            stopping.agents.get(parent__isnull=True),
            "admit-scientific-control",
            "training",
            {
                "operation": "experiment",
                "campaign": str(campaign.pk),
                "arguments": decision.model_dump(mode="json"),
            },
        )

        def accept():
            return research_tools.training(action, Campaign.model_validate(action.arguments))

    else:
        episode = training_campaign_agent.claim(campaign)
        assert episode is not None

        def accept():
            return training_campaign_agent.accept(episode, decision, {"response_cost": 0.01})

    with patch("overbae.tasks.research.settle_stop.delay"):
        if stop_first:
            research.stop(stopping)
            with pytest.raises(InputValidationError):
                accept()
            assert not execution.controls.exists()
            assert not campaign.investigations.exists()
            assert not campaign.decisions.filter(state="completed").exists()
            return

        held, release, stop_started, stop_finished = Event(), Event(), Event(), Event()
        backends = {}

        def connect(name):
            with connection.cursor() as cursor:
                cursor.execute("SET statement_timeout = '10s'")
                cursor.execute("SELECT pg_backend_pid()")
                backends[name] = cursor.fetchone()[0]

        def accept_while_held():
            connect("accept")

            def hold(execute, sql, params, many, context):
                result = execute(sql, params, many, context)
                if (
                    not held.is_set()
                    and sql.startswith("SELECT")
                    and f'FROM "{TrainingExecution._meta.db_table}"' in sql
                    and "FOR UPDATE" in sql
                ):
                    # The control has passed authority validation and reached its execution.
                    held.set()
                    assert release.wait(15), "Acceptance was not released"
                return result

            with connection.execute_wrapper(hold):
                return accept()

        def stop():
            connect("stop")
            stop_started.set()
            result = research.stop(stopping)
            stop_finished.set()
            return result

        accepting, accepted_result = worker_result(accept_while_held)
        stopper = None
        stopped_before_release = False
        try:
            assert held.wait(10), "Acceptance did not reach its control execution"
            stopper, stopped_result = worker_result(stop)
            assert stop_started.wait(5)
            deadline = time.monotonic() + 5
            while True:
                if stop_finished.is_set():
                    stopped_before_release = True
                    break
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT %s = ANY(pg_blocking_pids(%s))",
                        [backends["accept"], backends["stop"]],
                    )
                    if cursor.fetchone()[0]:
                        break
                assert stopper.is_alive(), "Stopping failed before reaching the authority fence"
                assert time.monotonic() < deadline, (
                    "Stop neither committed nor waited on acceptance"
                )
                time.sleep(0.01)
        finally:
            release.set()
            accepted, response = join_result(accepting, accepted_result)
            if stopper is not None:
                stopped, stop_response = join_result(stopper, stopped_result)
        assert stopped, stop_response
        stopping.refresh_from_db()
        assert stopping.state == "stopping"
        if stopped_before_release:
            assert not accepted and isinstance(response, InputValidationError)
            assert not execution.controls.exists()
            assert not campaign.investigations.exists()
            assert not campaign.decisions.filter(state="completed").exists()
        else:
            assert accepted, response
            retained = campaign.decisions.get()
            assert retained.state == "completed"
            assert execution.controls.count() == 1
            assert retained.result["control_id"] == str(execution.controls.get().pk)
            assert campaign.investigations.count() == 1
