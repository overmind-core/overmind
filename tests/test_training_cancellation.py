import pytest
from conftest import TRAIN_ROWS, frozen_dataset
from django.utils import timezone
from factories import make_project, make_user
from test_model_deployment_resume import deployed as deployed

from overbae.core.errors import InputValidationError
from overbae.models import DeployedModel, FinetuningJob
from overbae.services import deployment, training_preparation
from overbae.services.training_cancellation import cancel

pytestmark = [pytest.mark.django_db, pytest.mark.covers("spend-stops")]

MODEL = "Qwen/Qwen3.5-9B"


@pytest.fixture
def setup(settings, sft):
    settings.FINETUNING_BACKEND = "modal"
    user = make_user()
    cell = frozen_dataset(make_project(member=user), TRAIN_ROWS, contract="train").active_cell
    prep = training_preparation.begin_preparation(cell, MODEL, 4096, user=user, retry_failed=True)
    return user, cell, prep, prep.training_jobs.get()


def prepare_calls(fake_modal):
    return [call for call in fake_modal.calls.values() if call.name.startswith("prepare_")]


def test_cancel_stops_the_preparation_and_a_new_request_starts_it_again(setup, fake_modal):
    user, cell, prep, job = setup
    training_preparation.advance(prep.pk)
    [call] = prepare_calls(fake_modal)
    assert call.state == "pending"

    cancel(job)

    prep.refresh_from_db()
    assert (prep.state, call.state) == ("running", "pending")
    assert prep.submission["cancel_requested_at"]
    training_preparation.advance(prep.pk)
    prep.refresh_from_db()
    assert (prep.state, call.state) == ("failed", "cancelled")
    assert prep.submission["exit_confirmed_at"]
    assert len(prepare_calls(fake_modal)) == 1
    again = training_preparation.begin_preparation(cell, MODEL, 4096, user=user, retry_failed=True)
    assert again.pk == prep.pk and again.state == "queued"
    assert again.training_jobs.exclude(status="cancelled").get().status == "preprocessing"


def test_an_unacknowledged_cancel_is_retried_before_the_preparation_starts_again(setup, fake_modal):
    user, cell, prep, job = setup
    training_preparation.advance(prep.pk)
    [call] = prepare_calls(fake_modal)
    call.unreachable = ConnectionError("modal offline")

    cancel(job)

    prep.refresh_from_db()
    training_preparation.advance(prep.pk)
    prep.refresh_from_db()
    assert (prep.state, prep.remote_id, call.state) == ("running", call.object_id, "pending")
    with pytest.raises(InputValidationError):
        training_preparation.retry_preparation(prep)
    call.unreachable = None
    training_preparation.advance(prep.pk)
    prep.refresh_from_db()
    assert (prep.state, prep.remote_id, call.state) == ("failed", call.object_id, "cancelled")
    assert prep.submission["exit_confirmed_at"]
    again = training_preparation.begin_preparation(cell, MODEL, 4096, user=user, retry_failed=True)
    assert again.pk == prep.pk and again.state == "queued"
    assert again.submission["history"][-1]["provider_id"] == call.object_id


def test_a_preparation_another_job_waits_on_keeps_running(setup, fake_modal):
    _, cell, prep, job = setup
    FinetuningJob.objects.create(
        project=job.project, dataset=cell.dataset, cell=cell, preparation=prep, status="queued"
    )
    training_preparation.advance(prep.pk)

    cancel(job)

    prep.refresh_from_db()
    assert prep.state == "running"
    assert [call.state for call in prepare_calls(fake_modal)] == ["pending"]


def test_a_call_submitted_while_cancelling_is_cancelled_too(setup, fake_modal):
    _, _, prep, job = setup

    def stop_before_ack(call):
        fake_modal.function_spawn_acknowledger = None
        call.cancel_deferred = True
        cancel(job)

    fake_modal.function_spawn_acknowledger = stop_before_ack
    training_preparation.advance(prep.pk)
    training_preparation.advance(prep.pk)
    prep.refresh_from_db()
    [call] = prepare_calls(fake_modal)
    assert prep.remote_id == call.object_id and call.state == "pending"
    assert prep.submission["cancel_requested_at"]
    assert "exit_confirmed_at" not in prep.submission
    call.state = "cancelled"
    training_preparation.advance(prep.pk)
    prep.refresh_from_db()
    assert prep.state == "failed" and prep.submission["exit_confirmed_at"]
    assert prep.remote_id == call.object_id
    assert call.object_id in [cancelled for cancelled, _ in fake_modal.cancelled]


def test_cancel_stops_publication_of_the_trained_model(deployed, fake_modal):
    published = deployed
    job = published.finetuning_job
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
