from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from conftest import TRAIN_ROWS, frozen_dataset
from django.contrib.auth import get_user_model

from overbae.models import BillingService, BillingTelemetry, Project
from overbae.models.finetuning import FinetuningJob
from overbae.services.finetuning_runner import PollSnapshot
from overbae.tasks.finetuning import _transition, observe_finetuning_job

pytestmark = [pytest.mark.django_db, pytest.mark.covers("ledger")]

User = get_user_model()


def _user(email: str) -> User:
    return User.objects.create_user(
        email=email,
        password="x",
        clerk_user_id=f"clerk_{uuid.uuid4().hex[:10]}",
    )


def _project() -> Project:
    return Project.objects.create(
        name=f"p-{uuid.uuid4().hex[:6]}",
        slug=f"p-{uuid.uuid4().hex[:8]}",
    )


@pytest.mark.parametrize("delay_minutes", [0, 5, 60])
def test_modal_terminal_transition_charges_recorded_worker_time_once(delay_minutes):
    user = _user("modal-ft@example.com")
    project = _project()
    dataset = frozen_dataset(project, TRAIN_ROWS, name="ds", contract="train")
    started = datetime(2026, 7, 28, 12, 0, tzinfo=UTC)
    job = FinetuningJob.objects.create(
        project=project,
        dataset=dataset,
        base_model="Qwen/Qwen3-8B",
        provider=FinetuningJob.Provider.MODAL,
        status=FinetuningJob.Status.RUNNING,
        triggered_by=user,
        started_at=started,
        remote_job_id="run:fc",
        progress={
            "compute_usage": [
                {"usage_id": "worker", "gpu_type": "H100", "gpu_count": 1, "elapsed_seconds": 60},
                {"usage_id": "worker", "gpu_type": "H100", "gpu_count": 1, "elapsed_seconds": 120},
                {"usage_id": "worker", "gpu_type": "H100", "gpu_count": 1, "elapsed_seconds": 120},
                {"usage_id": "retry", "gpu_type": "H200", "gpu_count": 2, "elapsed_seconds": 30},
            ]
        },
    )

    with (
        patch(
            "overbae.services.finetuning_runner.ModalRunner._select_training_gpu",
            side_effect=AssertionError("Billing must not guess hardware from today's planner"),
        ) as select_gpu,
    ):
        completed = started + timedelta(seconds=150, minutes=delay_minutes)
        with patch("overbae.tasks.finetuning.timezone.now", return_value=completed):
            _transition(job, FinetuningJob.Status.SUCCEEDED)
    select_gpu.assert_not_called()

    job.refresh_from_db()
    assert job.cost_usd == Decimal("0.2073")
    assert job.cost_synced_at is not None
    rows = BillingTelemetry.objects.filter(user=user, service=BillingService.FINETUNING_JOB)
    assert rows.count() == 1
    assert rows.get().amount == Decimal("-0.2073")
    assert rows.get().metadata["basis"] == "recorded_worker_gpu_seconds"
    assert len(rows.get().metadata["measurements"]) == 2

    with (
        patch(
            "overbae.services.finetuning_runner.ModalRunner._select_training_gpu",
            return_value=("H100", 1),
        ),
        patch(
            "overbae.tasks.finetuning.timezone.now",
            return_value=completed + timedelta(minutes=5),
        ),
    ):
        _transition(job, FinetuningJob.Status.SUCCEEDED)

    assert (
        BillingTelemetry.objects.filter(user=user, service=BillingService.FINETUNING_JOB).count()
        == 1
    )


def test_completed_chat_training_records_its_charge_before_deployment_and_never_twice():
    user = _user("modal-chat-charge@example.com")
    project = _project()
    job = FinetuningJob.objects.create(
        project=project,
        dataset=frozen_dataset(project, TRAIN_ROWS, name="chat", contract="train"),
        base_model="Qwen/Qwen3-8B",
        provider="modal",
        status="running",
        triggered_by=user,
        remote_job_id="run:call",
    )
    runner = MagicMock()
    runner.poll.return_value = PollSnapshot(
        state="succeeded",
        step=8,
        total_steps=8,
        raw={
            "run_id": "run",
            "meta": {
                "compute_usage": [
                    {
                        "usage_id": "worker",
                        "gpu_type": "H100",
                        "gpu_count": 1,
                        "elapsed_seconds": 120,
                    }
                ]
            },
        },
    )
    runner.is_terminal_ok.return_value = True
    runner.is_terminal_fail.return_value = False
    runner.is_terminal_cancelled.return_value = False
    runner.fetch_epoch_losses.return_value = []
    with (
        patch("overbae.services.finetuning_runner.get_runner", return_value=runner),
        patch("overbae.services.finetuning_eval.tick_job_evals"),
        patch("overbae.tasks.model_deployment.register_finetuned_model.delay") as deploy,
    ):
        observe_finetuning_job(job)
        job.refresh_from_db()
        assert job.status == "deploying"
        assert job.cost_usd is not None
        receipt = job.result["compute_charge"]
        assert receipt["measurements"][0]["seconds"] == 120
        assert deploy.call_count == 1
        observe_finetuning_job(job)
        _transition(job, FinetuningJob.Status.FAILED, error="injected deployment failure")
    job.refresh_from_db()
    assert job.result["compute_charge"] == receipt
    entries = BillingTelemetry.objects.filter(idempotency_key=f"finetuning-job:{job.id}")
    assert entries.count() == 1
    assert entries.get().amount == -job.cost_usd


@pytest.mark.parametrize(
    "usages",
    [
        [],
        [{"usage_id": "worker", "gpu_type": "H100", "gpu_count": 1}],
        [{"usage_id": "worker", "gpu_type": "unknown", "gpu_count": 1, "elapsed_seconds": 120}],
        [
            {"usage_id": "worker", "gpu_type": "H100", "gpu_count": 1, "elapsed_seconds": 120},
            {"usage_id": "worker", "gpu_type": "L4", "gpu_count": 1, "elapsed_seconds": 121},
        ],
    ],
)
def test_missing_or_conflicting_worker_usage_cannot_be_replaced_by_collector_elapsed(usages):
    project = _project()
    dataset = frozen_dataset(project, TRAIN_ROWS, name="ds", contract="train")
    job = FinetuningJob.objects.create(
        project=project,
        dataset=dataset,
        base_model="Qwen/Qwen3-8B",
        provider="modal",
        status="running",
        started_at=datetime(2026, 7, 28, 12, 0, tzinfo=UTC),
        progress={"compute_usage": usages},
    )
    _transition(job, FinetuningJob.Status.SUCCEEDED)
    job.refresh_from_db()
    assert job.cost_usd is None and job.cost_synced_at is None
