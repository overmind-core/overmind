"""A look observes a Modal run; it never babysits the GPU lease.

A live FunctionCall past 4h must stay ``running``. A poll loop with a limit marks
it ``failed`` while train.py keeps going.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone
from factories import look_at_training

from overbae.models import DeployedModel, FinetuningJob
from overbae.services.finetuning_runner import PollSnapshot

pytestmark = [pytest.mark.django_db, pytest.mark.covers("recovery")]


def test_inflight_function_call_beats_stale_volume_failed():
    """Modal retries rewrite meta.json to failed between attempts."""
    from overbae.services.finetuning_runner import resolve_modal_job_state

    assert resolve_modal_job_state("failed", in_flight=True, call_ok=False) == "running"
    assert resolve_modal_job_state("cancelled", in_flight=True, call_ok=False) == "cancelled"
    assert resolve_modal_job_state("running", in_flight=False, call_ok=True) == "succeeded"
    # Finished train, FunctionCall expired / from_id blip: still deploy.
    assert resolve_modal_job_state("succeeded", in_flight=False, call_ok=False) == "succeeded"
    assert (
        resolve_modal_job_state("failed", in_flight=False, call_ok=False, has_final=True)
        == "succeeded"
    )
    # Call error with no checkpoint: stay running (stall/poll-error budget fails it).
    assert resolve_modal_job_state("failed", in_flight=False, call_ok=False) == "running"
    assert resolve_modal_job_state("running", in_flight=False, call_ok=False) == "running"


def _job(**kwargs) -> FinetuningJob:
    from overbae.models import Dataset, Project

    project = Project.objects.create(name=f"observe-{uuid.uuid4().hex[:6]}")
    dataset = Dataset.objects.create(project=project, name="observe-ds", intent="train")
    defaults = {
        "project": project,
        "dataset": dataset,
        "base_model": "Qwen/Qwen3-8B",
        "status": FinetuningJob.Status.RUNNING,
        "provider": FinetuningJob.Provider.MODAL,
        "remote_job_id": "ft-abc:fc-123",
        "started_at": timezone.now() - timedelta(hours=5),
    }
    defaults.update(kwargs)
    return FinetuningJob.objects.create(**defaults)


def _runner(*, state: str = "running", error: str = "") -> MagicMock:
    runner = MagicMock()
    snap = PollSnapshot(state=state, error=error)
    runner.poll.return_value = snap
    runner.is_terminal_ok.side_effect = lambda s: s in {"succeeded", "completed"}
    runner.is_terminal_fail.side_effect = lambda s: s in {"failed", "error"}
    runner.is_terminal_cancelled.side_effect = lambda s: s in {"cancelled", "canceled"}
    runner.fetch_epoch_losses.return_value = []
    return runner


def _look(job, runner) -> None:
    with patch("overbae.services.finetuning_runner.get_runner", return_value=runner):
        look_at_training(job)
    job.refresh_from_db()


def test_running_job_past_four_hours_stays_running_while_remote_alive():
    job = _job()
    runner = _runner(state="running")
    _look(job, runner)
    assert job.status == FinetuningJob.Status.RUNNING
    assert job.error_message == ""
    runner.poll.assert_called_once_with(job.remote_job_id)


def test_succeeded_poll_finalizes_once():
    job = _job(started_at=timezone.now())
    runner = _runner(state="succeeded")
    _look(job, runner)
    assert job.status == FinetuningJob.Status.DEPLOYING
    _look(job, runner)
    assert job.status == FinetuningJob.Status.DEPLOYING
    assert job.events.filter(message="Fine-tuning completed — deploying model").count() == 1


@pytest.mark.parametrize("native", [False, True])
def test_completion_preserves_monitoring_manifest_and_final_observation(native):
    from modal_shared.training_monitoring import freeze_plan, resolve_policy
    from overbae.services import training_monitoring

    policy = resolve_policy(None, has_development=True, provider="modal")
    job = _job(
        started_at=timezone.now(),
        hyperparameters={
            "monitoring": policy,
            "objective": "decision_supervised" if native else "assistant_cross_entropy",
        },
    )
    plan = freeze_plan(policy, [{"key": "train"}], [{"key": "development"}])
    training_monitoring.save_plan(job, plan)
    DeployedModel.objects.create(project=job.project, finetuning_job=job, model_id="ft-observed")
    runner = _runner(state="succeeded")
    runner.poll.return_value.raw = {
        "monitoring": {"optimizer_seconds": 12, "monitoring_seconds": 3}
    }
    _look(job, runner)
    snapshot = training_monitoring.snapshot(job)
    assert job.status == FinetuningJob.Status.DEPLOYING
    assert snapshot["current"]["monitoring_seconds"] == 3
    assert snapshot["current"]["optimizer_seconds"] == 12
    assert snapshot["probes"]["development"]["actual_rows"] == 1
    assert training_monitoring.probe_rows(job, "development")["items"][0]["index"] == 0


def test_preparing_with_remote_id_is_observed():
    job = _job(status=FinetuningJob.Status.PREPARING, started_at=None)
    runner = _runner(state="running")
    _look(job, runner)
    runner.poll.assert_called_once()
    assert job.status == FinetuningJob.Status.RUNNING


def test_queued_with_remote_is_observed_not_resubmitted():
    job = _job(status=FinetuningJob.Status.QUEUED)
    runner = _runner(state="running")
    _look(job, runner)
    runner.poll.assert_called_once_with(job.remote_job_id)
    runner.submit.assert_not_called()


def test_failed_poll_with_weights_deploys():
    job = _job()
    runner = _runner(state="failed", error="OutputExpired")
    runner.poll.return_value = PollSnapshot(
        state="failed",
        output_model_name="modal/ft-abc/final",
        weights_url="/data/runs/ft-abc/final",
        error="OutputExpired",
    )
    _look(job, runner)
    assert job.status == FinetuningJob.Status.DEPLOYING
    assert job.output_model_name == "modal/ft-abc/final"
    runner.cancel.assert_not_called()


def test_failed_poll_without_weights_cancels_remote():
    job = _job()
    runner = _runner(state="failed", error="train.py exited 1")
    _look(job, runner)
    assert job.status == FinetuningJob.Status.FAILED
    runner.cancel.assert_called_once_with(job.remote_job_id)


def test_stalled_progress_fails_and_cancels():
    job = _job()
    job.progress = {
        "trained_steps": 100,
        "latest_train_loss": 1.2,
        "checkpoints": [],
        "metrics": {"loss": [], "learning_rate": [], "grad_norm": []},
        "observe": {
            "last_move_at": (timezone.now() - timedelta(minutes=31)).isoformat(),
            "saw_step": True,
        },
    }
    job.save(update_fields=["progress"])
    runner = _runner(state="running")
    runner.poll.return_value = PollSnapshot(
        state="running", step=100, trained_steps=100, train_loss=1.2
    )
    _look(job, runner)
    assert job.status == FinetuningJob.Status.FAILED
    runner.cancel.assert_called_once_with(job.remote_job_id)


def test_training_stage_stalls_before_the_first_step():
    job = _job(
        progress={
            "stage": "training",
            "observe": {
                "last_move_at": (timezone.now() - timedelta(minutes=31)).isoformat(),
            },
        }
    )
    runner = _runner(state="running")
    runner.poll.return_value = PollSnapshot(state="running", stage="training")
    _look(job, runner)
    assert job.status == FinetuningJob.Status.FAILED
    runner.cancel.assert_called_once_with(job.remote_job_id)


def test_weight_load_without_a_step_is_not_a_stall():
    job = _job(
        progress={
            "stage": "loading_model",
            "observe": {
                "last_move_at": (timezone.now() - timedelta(minutes=31)).isoformat(),
            },
        }
    )
    runner = _runner(state="running")
    runner.poll.return_value = PollSnapshot(state="running", stage="loading_model")
    _look(job, runner)
    assert job.status == FinetuningJob.Status.RUNNING
    runner.cancel.assert_not_called()


def test_poll_errors_fail_after_budget():
    job = _job()
    job.progress = {"observe": {"poll_errors": 19}}
    job.save(update_fields=["progress"])
    runner = _runner()
    runner.poll.side_effect = RuntimeError("revoked key")
    _look(job, runner)
    assert job.status == FinetuningJob.Status.FAILED
    runner.cancel.assert_called_once_with(job.remote_job_id)


@pytest.mark.parametrize(
    ("previous", "current"),
    [
        (
            {"stage": "final_validation", "completed": 24960, "attempt": 1},
            {"stage": "final_validation", "completed": 25024, "attempt": 1},
        ),
        (
            {"stage": "final_validation", "completed": 58201, "attempt": 1},
            {"stage": "verifying_checkpoint", "completed": 0, "attempt": 1},
        ),
        (
            {"stage": "loading_model", "completed": None, "attempt": 1},
            {"stage": "loading_model", "completed": None, "attempt": 2},
        ),
    ],
)
def test_native_stage_progress_prevents_false_stall(previous, current):
    job = _job(
        progress={
            "trained_steps": 782,
            "latest_train_loss": 1.25,
            "stage": previous["stage"],
            "diagnostics": previous,
            "observe": {
                "last_move_at": (timezone.now() - timedelta(minutes=31)).isoformat(),
                "saw_step": True,
            },
        }
    )
    runner = _runner()
    runner.poll.return_value = PollSnapshot(
        state="running",
        trained_steps=782,
        step=782,
        train_loss=1.25,
        stage=current["stage"],
        diagnostics={**current, "heartbeat_at": timezone.now().timestamp()},
    )
    _look(job, runner)
    assert job.status == FinetuningJob.Status.RUNNING
    assert job.progress["diagnostics"]["completed"] == current["completed"]
    runner.cancel.assert_not_called()
    runner.submit.assert_not_called()


def test_worker_heartbeat_does_not_hide_stalled_validation():
    diagnostics = {"stage": "final_validation", "completed": 25024, "attempt": 1}
    job = _job(
        progress={
            "trained_steps": 782,
            "latest_train_loss": 1.25,
            "stage": "final_validation",
            "diagnostics": {
                **diagnostics,
                "heartbeat_at": (timezone.now() - timedelta(seconds=15)).timestamp(),
            },
            "observe": {
                "last_move_at": (timezone.now() - timedelta(minutes=31)).isoformat(),
                "saw_step": True,
            },
        }
    )
    runner = _runner()
    runner.poll.return_value = PollSnapshot(
        state="running",
        trained_steps=782,
        step=782,
        train_loss=1.25,
        stage="final_validation",
        diagnostics={**diagnostics, "heartbeat_at": timezone.now().timestamp()},
    )
    _look(job, runner)
    assert job.status == FinetuningJob.Status.FAILED
    runner.cancel.assert_called_once_with(job.remote_job_id)
