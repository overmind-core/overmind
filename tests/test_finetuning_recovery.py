"""What one look does with a fine-tune whose worker was lost before or at its submission."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import modal
import pytest
from conftest import TRAIN_ROWS, frozen_dataset
from django.db import connection
from django.utils import timezone
from factories import look_at_training, make_project, prepare_training, start_training
from job_queue import queued

from overbae.jobs import enqueue
from overbae.models import DeployedModel, FinetuningJob
from overbae.services import training_release
from overbae.tasks.finetuning import export_training, submit_training
from overbae.tasks.model_deployment import advance_model_deployment

pytestmark = [pytest.mark.django_db, pytest.mark.covers("recovery")]


def _job(status: str, **submission) -> FinetuningJob:
    project = make_project()
    dataset = frozen_dataset(project, TRAIN_ROWS, name="recovery", contract="train")
    intent_at = (timezone.now() - timedelta(hours=1)).isoformat()
    return FinetuningJob.objects.create(
        project=project,
        dataset=dataset,
        cell=dataset.active_cell,
        base_model="meta-llama/Llama-3.2-3B-Instruct",
        provider="modal",
        status=status,
        provider_submission={**submission, "intent_at": intent_at} if submission else {},
        requested_configuration={"runtime": training_release.current()},
    )


def test_a_submission_that_may_have_reached_the_provider_is_looked_up_and_never_sent_again():
    job = _job("preparing", state="submitting", run_id="ft-saved")
    with patch("overbae.services.training_submission.recover") as recover:
        look_at_training(job)
    job.refresh_from_db()
    assert job.status == "submission_unknown"
    recover.assert_called_once()
    assert not queued(export_training) and not queued(submit_training)


@pytest.mark.parametrize("status", ["preparing", "submission_unknown"])
def test_staging_that_never_reached_the_provider_is_staged_again(status, sft, fake_modal):
    job = _job(status, state="submitting" if status == "preparing" else "unknown")
    look_at_training(job)
    job.refresh_from_db()
    assert job.status == "preparing" and not job.provider_submission
    assert job.progress["submission_recoveries"][-1]["submission"]["state"]


def test_a_submission_still_at_work_is_left_alone():
    job = _job("preparing", state="submitting")
    enqueue(submit_training, job.pk, {}, {})
    look_at_training(job)
    job.refresh_from_db()
    assert job.status == "preparing" and job.provider_submission["state"] == "submitting"
    assert len(queued(submit_training)) == 1


@pytest.mark.parametrize("status", ["preprocessing", "awaiting_launch", "succeeded"])
def test_a_fine_tune_before_its_launch_or_after_its_deployment_is_not_followed(status):
    job = _job(status)
    look_at_training(job)
    job.refresh_from_db()
    assert job.status == status and not queued(export_training)


def test_a_finished_run_whose_worker_stopped_before_its_deployment_is_deployed():
    job = _job("deploying")
    FinetuningJob.objects.filter(pk=job.pk).update(remote_job_id="ft-done:fc-done")
    look_at_training(job)
    assert DeployedModel.objects.filter(finetuning_job=job).count() == 1
    assert len(queued(advance_model_deployment)) == 1
    look_at_training(job)
    assert DeployedModel.objects.filter(finetuning_job=job).count() == 1


def test_a_submission_that_ends_during_a_look_is_not_checked_again(monkeypatch):
    """The look read the job before its submission was saved, and must not act on that."""
    job = _job("preparing", state="submitting")
    progress = {"stage": "transferring", "diagnostics": {"run_id": "ft-run"}}
    FinetuningJob.objects.filter(pk=job.pk).update(progress=progress)

    class Volume:
        def read_file(self, path):
            FinetuningJob.objects.filter(pk=job.pk).update(
                status="running", remote_job_id="ft-run:fc-run"
            )
            return iter(())

    monkeypatch.setattr(modal.Volume, "from_name", lambda *_, **__: Volume())
    look_at_training(job)
    job.refresh_from_db()
    assert (job.status, job.remote_job_id) == ("running", "ft-run:fc-run")


def test_a_retry_downloads_the_base_model_again_after_a_failed_download(sft, fake_modal):
    job = _job("queued")
    prepare_training(job, fake_modal)

    def broken(**_):
        raise RuntimeError("Hub unavailable")

    fake_modal.deploy("overmind-register", "fetch_base_model", broken)
    for _ in range(2):
        look_at_training(job)
    job.refresh_from_db()
    assert job.status == "failed"
    fake_modal.deploy("overmind-register", "fetch_base_model", lambda **_: {"ok": True})
    FinetuningJob.objects.filter(pk=job.pk).update(status="queued", error_message="")
    start_training(job)
    assert job.status == "running", job.error_message


def test_a_fine_tune_cancelled_as_its_run_starts_stops_that_run(sft, fake_modal):
    job = _job("queued")
    prepare_training(job, fake_modal)
    rows = FinetuningJob.objects.filter(pk=job.pk)

    def cancel_once_spawned(execute, sql, params, many, context):
        if (
            "FOR UPDATE" in sql
            and fake_modal.pending("sft_")
            and not rows.filter(status="cancelled")
        ):
            rows.update(status="cancelled")
        return execute(sql, params, many, context)

    with connection.execute_wrapper(cancel_once_spawned):
        start_training(job)
    assert job.status == "cancelled"
    assert [call for call, _ in fake_modal.cancelled] == [job.remote_job_id.split(":")[1]]
