from datetime import timedelta

import pytest
from django.utils import timezone
from test_training_execution import event, running

from overbae.core.errors import InputValidationError
from overbae.models import User
from overbae.services import training_execution, training_supervisor

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


def validation(sequence, loss, *, sample="a" * 64, revision=0):
    return event(
        sequence,
        "validation",
        {
            "sample_fingerprint": sample,
            "configuration_revision": revision,
            "metrics": {"eval_loss": loss},
            "coverage": {"expected": 10, "evaluated": 10, "complete": True},
        },
        step=sequence * 10,
    )


def test_monitor_requires_comparable_development_measurements_and_deduplicates_its_review():
    execution = running()
    execution.job.triggered_by = User.objects.create_user(email="monitor@example.test")
    execution.job.save(update_fields=["triggered_by"])
    execution = training_execution.observe(
        execution,
        generation=1,
        events=[validation(2, 1.0), validation(3, 1.2, sample="b" * 64), validation(4, 1.4)],
    )
    assert training_supervisor.inspect(execution) is None
    execution = training_execution.observe(
        execution, generation=1, events=[validation(5, 1.6), validation(6, 1.8), validation(7, 2.0)]
    )
    episode = training_supervisor.inspect(execution)
    assert episode.reason == "review"
    assert training_supervisor.inspect(execution) is None
    assert not execution.controls.exists()


@pytest.mark.parametrize(
    "before,outcome", [(1.4, "improved"), (1.11, "unchanged"), (0.9, "degraded")]
)
def test_pending_intervention_is_verified_only_with_measurements_at_its_applied_revision(
    before, outcome
):
    execution = running()
    control = training_execution.request_control(
        execution,
        request_key="change",
        expected_revision=0,
        operation="set_learning_rate",
        arguments={"value": 0.00005},
        origin="agent",
        reason="Rising comparable loss",
    )
    control.state = "applied"
    control.receipt = {"payload": {"revision": 1}}
    control.verification = {
        "state": "pending",
        "metric": "eval_loss",
        "direction": "minimize",
        "before": before,
        "sample_fingerprint": "a" * 64,
        "coverage": {"expected": 10, "evaluated": 10, "complete": True},
        "after_sequence": 1,
    }
    control.save()
    training_execution.observe(
        execution,
        generation=1,
        events=[
            validation(2, 1.5, revision=0),
            validation(3, 1.4, revision=0),
            validation(4, 1.2, revision=1),
            validation(5, 1.1, revision=1),
            validation(6, 1.0, revision=1),
        ],
    )
    training_supervisor.verify_controls(execution)
    control.refresh_from_db()
    assert control.verification["outcome"] == outcome
    assert control.verification["after"] == pytest.approx(1.1)


def test_completed_optimizer_does_not_schedule_a_review_during_artifact_finalization():
    execution = running()
    execution.configuration["max_steps"] = 40
    execution.save(update_fields=["configuration"])
    execution = training_execution.observe(
        execution, generation=1, events=[validation(2, 1.0), validation(3, 1.2), validation(4, 1.4)]
    )
    assert training_supervisor.inspect(execution) is None
    assert not execution.job.agent_runs.exists()


def test_interleaved_generation_and_loss_events_verify_the_requested_metric():
    execution = running()
    execution.configuration.update(max_steps=1000, monitoring={"interval_steps": 10})
    execution.save(update_fields=["configuration"])
    events = []
    for sequence, loss, revision in [(2, 1.5, 0), (4, 1.2, 1), (6, 1.1, 1), (8, 1.0, 1)]:
        events.append(validation(sequence, loss, revision=revision))
        generated = validation(sequence + 1, loss, revision=revision)
        generated["payload"]["metrics"] = {"generation/pass_rate": 0.5}
        events.append(generated)
    training_execution.observe(execution, generation=1, events=events[:2])
    verification = training_execution.intervention_verification(
        execution, revision=0, metric="eval_loss", expected_effect="Lower loss"
    )
    assert verification["before"] == 1.5
    control = training_execution.request_control(
        execution,
        request_key="interleaved",
        expected_revision=0,
        operation="set_learning_rate",
        arguments={"value": 0.00005},
        origin="agent",
        reason="Measured regression",
    )
    control.state, control.receipt, control.verification = (
        "applied",
        {"payload": {"revision": 1}},
        verification,
    )
    control.save()
    training_execution.observe(execution, generation=1, events=events[2:])
    training_supervisor.verify_controls(execution)
    control.refresh_from_db()
    assert control.verification["outcome"] == "improved"
    assert control.verification["after"] == pytest.approx(1.1)


def test_persistent_regression_is_reviewed_after_two_comparable_worse_checks():
    execution = running()
    execution.configuration["max_steps"] = 200
    execution.save(update_fields=["configuration"])
    events = [validation(2, 0.22), validation(3, 0.15), validation(4, 0.18), validation(5, 0.19)]
    for item, step in zip(events, [40, 80, 120, 150], strict=True):
        item["step"] = step
    execution = training_execution.observe(execution, generation=1, events=events)
    episode = training_supervisor.inspect(execution)
    assert any(
        f["code"] == "persistent_development_regression"
        for f in episode.input["evidence"]["findings"]
    )
    assert episode.input["evidence"]["trajectory"]["max_steps"] == 200


def test_compute_expiry_finishes_a_measured_checkpoint_before_the_hard_lease():
    execution = running()
    execution.program.manifest["controls"].append("finish")
    execution.program.save(update_fields=["manifest"])
    execution.configuration.update(max_steps=1000, monitoring={"selection": "development_loss"})
    execution.submission = {
        "allowance": {"seconds": 600},
        "intent_at": (timezone.now() - timedelta(seconds=490)).isoformat(),
    }
    execution.save(update_fields=["configuration", "submission"])
    assert training_supervisor.inspect(execution) is None
    assert not execution.controls.exists()
    execution = training_execution.observe(execution, generation=1, events=[validation(2, 1.0)])
    training_supervisor.inspect(execution)
    control = execution.controls.get()
    assert control.operation == "finish" and control.origin == "guard"
    training_supervisor.inspect(execution)
    assert execution.controls.count() == 1


@pytest.mark.parametrize(
    "losses",
    [
        [1.0, 0.9, 0.8, 0.7, 0.6, 0.5],
        [0.2, 0.201, 0.198, 0.203, 0.199, 0.202],
        [0.4, 0.3, 0.2, 0.6, 0.19, 0.18],
        [0.4, 0.3, 0.2, 0.19, 0.21, 0.18],
    ],
)
def test_healthy_plateau_and_single_spike_do_not_spend_a_model_call(losses):
    execution = running()
    execution.configuration["max_steps"] = 1000
    execution.save(update_fields=["configuration"])
    for sequence, loss in enumerate(losses, 2):
        execution = training_execution.observe(
            execution, generation=1, events=[validation(sequence, loss)]
        )
        assert training_supervisor.inspect(execution) is None
    assert not execution.job.agent_runs.exists()


@pytest.mark.parametrize("change", ["sample", "revision", "incomplete"])
def test_regression_across_incomparable_windows_cannot_trigger_intervention(change):
    execution = running()
    events = [validation(2, 0.2), validation(3, 0.19), validation(4, 0.4), validation(5, 0.5)]
    if change == "incomplete":
        events[-1]["payload"]["coverage"]["complete"] = False
    else:
        key = "sample_fingerprint" if change == "sample" else "configuration_revision"
        events[-1]["payload"][key] = "b" * 64 if change == "sample" else 1
    execution = training_execution.observe(execution, generation=1, events=events)
    assert training_supervisor.inspect(execution) is None
    assert not execution.job.agent_runs.exists()


def test_continue_decision_cannot_be_repolled_into_a_model_call_storm():
    execution = running()
    execution = training_execution.observe(
        execution,
        generation=1,
        events=[validation(2, 1.0), validation(3, 0.9), validation(4, 1.2), validation(5, 1.3)],
    )
    episode = training_supervisor.inspect(execution)
    episode.state = "completed"
    episode.result = {"action": "continue"}
    episode.save(update_fields=["state", "result"])
    for _ in range(10):
        assert training_supervisor.inspect(execution) is None
    execution = training_execution.observe(execution, generation=1, events=[validation(6, 1.4)])
    assert training_supervisor.inspect(execution) is None
    execution = training_execution.observe(execution, generation=1, events=[validation(7, 1.5)])
    assert training_supervisor.inspect(execution) is not None
    assert execution.job.agent_runs.count() == 2


def test_healthy_runtime_health_event_does_not_trigger_diagnosis():
    execution = running()
    execution = training_execution.observe(
        execution, generation=1, events=[event(2, "health", {"code": "healthy"}, step=10)]
    )
    assert training_supervisor.inspect(execution) is None
    assert not execution.job.agent_runs.exists()


def test_acknowledged_parameter_change_can_trigger_same_sample_regression_review():
    execution = running()
    execution = training_execution.observe(execution, generation=1, events=[validation(2, 0.2)])
    control = training_execution.request_control(
        execution,
        request_key="scheduled-change",
        expected_revision=0,
        operation="set_learning_rate",
        arguments={"value": 0.0005},
        origin="user",
        reason="Scheduled parameter update",
    )
    control.state = "applied"
    control.receipt = {"payload": {"revision": 1}}
    control.save(update_fields=["state", "receipt"])
    execution = training_execution.observe(
        execution,
        generation=1,
        events=[validation(3, 0.8, revision=1), validation(4, 0.9, revision=1)],
    )
    episode = training_supervisor.inspect(execution)
    assert episode is not None
    assert any(
        f["code"] == "configuration_transition_regression"
        for f in episode.input["evidence"]["findings"]
    )


@pytest.mark.parametrize(
    "origins,remaining",
    [
        (["user"], 2),
        (["user", "user", "user"], 1),
        (["user"] * 4, 0),
        (["agent"], 1),
        (["agent", "agent"], 0),
    ],
)
def test_review_allowance_matches_agent_and_shared_execution_limits(origins, remaining):
    execution = running()
    sequence = 2
    for origin in origins:
        control = training_execution.request_control(
            execution,
            request_key=f"prior:{sequence}",
            expected_revision=execution.revision,
            operation="set_learning_rate",
            arguments={"value": 0.00005},
            origin=origin,
            reason="Prior acknowledged adjustment",
        )
        execution = training_execution.observe(
            execution,
            generation=1,
            events=[
                event(
                    sequence,
                    "command",
                    {
                        "id": str(control.pk),
                        "fingerprint": control.fingerprint,
                        "generation": 1,
                        "state": "applied",
                        "revision": execution.revision + 1,
                        "configuration": {"learning_rate": 0.00005, "max_grad_norm": 1.0},
                        "at_optimizer_boundary": True,
                    },
                )
            ],
        )
        sequence += 1
    execution = training_execution.observe(
        execution,
        generation=1,
        events=[
            validation(sequence + index, loss, revision=execution.revision)
            for index, loss in enumerate([0.2, 0.19, 0.4, 0.5])
        ],
    )
    episode = training_supervisor.inspect(execution)
    if remaining:
        assert episode.input["evidence"]["trajectory"]["remaining_interventions"] == remaining
    else:
        assert episode is None
        assert not execution.job.agent_runs.exists()
        with pytest.raises(InputValidationError):
            training_execution.request_control(
                execution,
                request_key="exhausted-agent-request",
                expected_revision=execution.revision,
                operation="set_learning_rate",
                arguments={"value": 0.00004},
                origin="agent",
                reason="Cannot exceed either allowance",
            )
