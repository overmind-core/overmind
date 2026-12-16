import pytest
from conftest import TRAIN_ROWS, frozen_dataset
from django.utils import timezone
from factories import make_project, make_user

from modal_shared.stacks import TRAIN_FUNCTION_NAMES
from overbae.core.errors import InputValidationError
from overbae.models import DeployedModel, FinetuningJob
from overbae.services import deployment, training_preparation, training_release, training_submission
from overbae.services.training_cancellation import cancel
from overbae.tasks.finetuning import run_finetuning

pytestmark = [pytest.mark.django_db, pytest.mark.covers("spend-stops")]

MODEL = "Qwen/Qwen3.5-9B"


@pytest.fixture
def setup(settings, sft):
    settings.FINETUNING_BACKEND = "modal"
    user = make_user()
    cell = frozen_dataset(make_project(member=user), TRAIN_ROWS, contract="train").active_cell
    prep = training_preparation.begin_preparation(cell, MODEL, 4096, user=user)
    return user, cell, prep, prep.training_jobs.get()


def prepare_calls(fake_modal):
    return [call for call in fake_modal.calls.values() if call.name.startswith("prepare_")]


def test_cancel_stops_the_preparation_and_a_new_request_starts_it_again(setup, fake_modal):
    user, cell, prep, job = setup
    training_preparation.advance(prep.pk)
    [call] = prepare_calls(fake_modal)
    assert call.state == "pending"

    cancel(job)
    assert job.events.get(message="Cancelled by user").data["cancellation_acknowledged"] is True

    prep.refresh_from_db()
    assert (prep.state, call.state) == ("cancelled", "cancelled")
    training_preparation.advance(prep.pk)
    assert len(prepare_calls(fake_modal)) == 1
    again = training_preparation.begin_preparation(cell, MODEL, 4096, user=user)
    assert again.pk == prep.pk and again.state == "queued"
    assert again.training_jobs.exclude(status="cancelled").get().status == "preprocessing"


def test_an_unacknowledged_cancel_is_retried_before_the_preparation_starts_again(
    setup, fake_modal, django_capture_on_commit_callbacks
):
    user, cell, prep, job = setup
    training_preparation.advance(prep.pk)
    [call] = prepare_calls(fake_modal)
    call.unreachable = ConnectionError("modal offline")

    cancel(job)

    prep.refresh_from_db()
    assert (prep.state, prep.remote_id, call.state) == ("cancelled", call.object_id, "pending")
    with pytest.raises(InputValidationError):
        training_preparation.begin_preparation(cell, MODEL, 4096, user=user)
    call.unreachable = None
    with django_capture_on_commit_callbacks(execute=True):
        training_preparation.advance(prep.pk)
    prep.refresh_from_db()
    assert (prep.remote_id, call.state) == ("", "cancelled")
    again = training_preparation.begin_preparation(cell, MODEL, 4096, user=user)
    assert again.pk == prep.pk and again.state == "queued"


def test_a_preparation_another_job_waits_on_keeps_running(setup, fake_modal):
    _, cell, prep, job = setup
    FinetuningJob.objects.create(
        project=job.project,
        dataset=cell.dataset,
        cell=cell,
        preparation=prep,
        base_model=MODEL,
        status="queued",
    )
    training_preparation.advance(prep.pk)

    cancel(job)

    prep.refresh_from_db()
    assert prep.state == "running"
    assert [call.state for call in prepare_calls(fake_modal)] == ["pending"]


def test_a_call_submitted_while_cancelling_is_cancelled_too(setup, fake_modal):
    _, _, prep, job = setup
    app = training_release.current()["app"]
    for name in TRAIN_FUNCTION_NAMES.values():
        fake_modal.deploy(app, f"prepare_{name}", lambda *args: cancel(job))

    training_preparation.advance(prep.pk)

    prep.refresh_from_db()
    [call] = prepare_calls(fake_modal)
    assert prep.state == "cancelled" and prep.remote_id == ""
    assert call.object_id in [cancelled for cancelled, _ in fake_modal.cancelled]


def test_cancel_stops_publication_of_the_trained_model(setup, serving, fake_modal):
    _, _, _, job = setup
    FinetuningJob.objects.filter(pk=job.pk).update(
        status="deploying", remote_job_id="run:call", base_model="Qwen/Qwen3-8B"
    )
    published = deployment.ensure_training_deployment(str(job.pk))
    DeployedModel.objects.filter(pk=published.pk).update(
        deployment_stage="weights",
        deployment_call_id="fc-weights",
        deployment_next_poll_at=timezone.now() + timezone.timedelta(minutes=1),
    )
    call = fake_modal.adopt("fc-weights", "weights")

    cancel(job)
    deployment.advance_deployment(published.pk)
    DeployedModel.objects.filter(pk=published.pk).update(deployment_next_poll_at=timezone.now())
    deployment.advance_deployment(published.pk)

    published.refresh_from_db()
    assert published.status == "cancelled"
    assert call.state == "cancelled"


def test_cancelled_submission_keeps_late_identity_and_never_dispatches_again(
    setup, fake_modal, django_capture_on_commit_callbacks
):
    _, _, _, job = setup
    job.requested_configuration = {"runtime": training_release.current()}
    job.save(update_fields=["requested_configuration"])
    training_submission.claim(job)
    training_submission.dispatching(job, f"ft-{job.pk}-late")
    cancel(job)
    training_submission.unknown(job, TimeoutError("reply lost"))
    job.refresh_from_db()
    assert job.status == "cancelled" and job.provider_submission["state"] == "unknown"
    call = fake_modal.adopt("fc-late")
    with django_capture_on_commit_callbacks(execute=True):
        training_submission.acknowledge(job, f"ft-{job.pk}-late:{call.object_id}")
    job.refresh_from_db()
    assert job.status == "cancelled" and job.remote_job_id.endswith(call.object_id)
    assert call.state == "cancelled"
    with pytest.raises(training_submission.SubmissionUnresolvedError):
        training_submission.dispatching(job, "another-generation")


def test_provider_cancel_failure_does_not_write_a_cancelled_marker(setup, fake_modal):
    _, _, _, job = setup
    job.requested_configuration = {"runtime": training_release.current()}
    job.save(update_fields=["requested_configuration"])
    call = fake_modal.adopt("fc-running")
    call.unreachable = ConnectionError("provider unavailable")
    job.remote_job_id = f"ft-{job.pk}-running:{call.object_id}"
    job.save(update_fields=["remote_job_id"])
    cancel(job)
    job.refresh_from_db()
    assert job.provider_submission["cancellation"]["cancellation_acknowledged"] is False
    markers = [r for r in fake_modal.log if r[:2] == ("remote", "mark_cancelled")]
    assert markers == []
    call.unreachable = None
    cancel(job)
    job.refresh_from_db()
    assert call.state == "cancelled"
    assert job.provider_submission["cancellation"]["cancellation_acknowledged"] is True


def test_cancel_during_staging_error_cannot_retry_the_training_job(setup, fake_modal):
    _, _, prep, job = setup
    training_preparation.advance(prep.pk)
    [preparing] = prepare_calls(fake_modal)
    preparing.run()
    training_preparation.advance(prep.pk)
    prep.refresh_from_db()
    assert prep.state == "ready"
    job.status = "queued"
    job.max_retries = 1
    job.requested_configuration = {"runtime": training_release.current()}
    job.save(update_fields=["status", "max_retries", "requested_configuration"])
    attempts = []

    def upload(*args, **kwargs):
        attempts.append(args)
        cancel(job)
        raise ValueError("Staging connection ended after cancellation")

    fake_modal.deploy(training_release.current()["app"], "upload_dataset", upload)
    run_finetuning(job_id=str(job.pk))
    job.refresh_from_db()
    assert len(attempts) == 1
    assert job.status == "cancelled" and job.retry_count == 0
    assert not job.remote_job_id


def test_provider_cancel_acknowledgement_survives_metadata_failure(setup, fake_modal):
    _, _, _, job = setup
    job.requested_configuration = {"runtime": training_release.current()}
    call = fake_modal.adopt("fc-cancel-without-marker")
    job.remote_job_id = f"ft-{job.pk}-running:{call.object_id}"
    job.save(update_fields=["remote_job_id", "requested_configuration"])

    def unavailable_marker(*args):
        raise ConnectionError("Cancellation marker store unavailable")

    fake_modal.deploy(training_release.current()["app"], "mark_cancelled", unavailable_marker)
    cancel(job)
    job.refresh_from_db()
    receipt = job.provider_submission["cancellation"]
    assert call.state == "cancelled"
    assert receipt["remote_acknowledged"] is True
    assert receipt["cancellation_acknowledged"] is True
    assert receipt["provider_call_id"] == job.remote_job_id
    assert receipt["metadata_error"] and "remote_error" not in receipt
