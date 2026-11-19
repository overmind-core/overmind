import json
from datetime import timedelta

import pytest
from conftest import frozen_dataset
from django.utils import timezone
from test_training_campaigns import campaign_setup, proposal
from test_training_execution import event
from test_training_supervisor import validation

from modal_shared.stacks import train_function_name
from overbae.core.errors import InputValidationError
from overbae.models import TrainingExecution
from overbae.services import (
    native_training,
    research,
    training_campaign_agent,
    training_campaigns,
    training_execution,
    training_provider,
    training_supervisor,
)
from overbae.services.context_graph import fingerprint
from overbae.services.training_campaign_contract import CampaignDecision, TrainingInspection

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


def active_campaign(settings, tmp_path):
    campaign, _ = campaign_setup(settings, tmp_path)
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
    campaign, execution = active_campaign(settings, tmp_path)
    control_trial = None
    if source == "control_campaign":
        assignment = research.create(
            campaign.project,
            user=campaign.created_by,
            request_key="comparison-wakeup",
            objective="Observe the healthy control during recovery",
            task={"deliverable": "Measured comparison"},
            budget={},
        )
        campaign.research_assignment = assignment
        campaign.save(update_fields=["research_assignment"])
        control = training_campaigns.create(
            campaign.project,
            user=campaign.created_by,
            **{
                **{key: value for key, value in campaign.specification.items() if key != "inputs"},
                "request_key": "healthy-control",
            },
        )
        control.research_assignment = assignment
        control.save(update_fields=["research_assignment"])
        control_trial = training_campaigns.propose(
            control, proposal=proposal(), request_key="healthy"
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
