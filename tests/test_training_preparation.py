import gzip
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from conftest import TRAIN_ROWS, frozen_dataset
from django.utils import timezone
from factories import make_project, make_user
from modal.exception import NotFoundError
from rest_framework.test import APIClient

from modal_shared.preparation import preparation_failure
from overbae.core.errors import DatasetError
from overbae.models import FinetuningJob, Project, ProjectMembership, User
from overbae.services import training_preparation as preparation
from overbae.services.sft_assets.preprocess import preprocess_rows
from overbae.tasks.finetuning import run_finetuning

pytestmark = [pytest.mark.django_db, pytest.mark.covers("model-runtime")]


@pytest.fixture(autouse=True)
def preparation_volume(monkeypatch):
    monkeypatch.setattr(preparation.training_release, "verify", lambda release: release)
    uploaded = []

    class Batch:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def put_file(self, local, remote):
            with gzip.open(local, "rt", encoding="utf-8") as source:
                uploaded.append((remote, [json.loads(line) for line in source]))

    monkeypatch.setattr(
        preparation.modal.Volume,
        "from_name",
        Mock(
            return_value=SimpleNamespace(
                batch_upload=lambda **kwargs: Batch(), read_file=lambda _: iter([])
            )
        ),
    )
    return uploaded


@pytest.fixture
def cell(settings):
    settings.FINETUNING_BACKEND = "modal"
    project = make_project("Prep", member=make_user())
    return frozen_dataset(project, TRAIN_ROWS, contract="train").active_cell


def begin(cell, model, context_length, **kwargs):
    user = cell.dataset.project.memberships.select_related("user").first().user
    return preparation.begin_preparation(cell, model, context_length, user=user, **kwargs)


def test_exact_preprocessing_reports_tokens_targets_and_incompatible_rows():
    tokenizer = SimpleNamespace(decode=lambda tokens: " ".join(map(str, tokens)))
    samples = [{"messages": [], "source_row": i} for i in range(4)]

    def tokenize(_tok, _model, messages, tools):
        return next(results)

    results = iter(
        [
            {"input_ids": [1, 2, 3, 4], "labels": [-100, -100, 3, 4]},
            {"input_ids": [1, 2, 3], "labels": [-100, -100, -100]},
            {"input_ids": [1, 2, 3, 4, 5], "labels": [-100, 2, 3, 4, 5]},
            {"input_ids": [1], "labels": [1]},
        ]
    )
    artifact, report = preprocess_rows(samples, tokenizer, "test", 4, tokenize)
    assert not report["ready"] and report["incompatible_rows"] == 3
    assert len(artifact) == 1 and artifact[0]["labels"] == [-100, -100, 3, 4]
    assert report["previews"][0]["supervised_content"] == "3 4"
    assert report["previews"][0]["supervised_tokens"] == 2
    assert {issue["row"] for issue in report["issues"]} == {1, 2, 3}


def test_preparation_caches_exact_version_and_configuration(cell):
    first = preparation.request_preparation(cell, "Qwen/Qwen3.5-9B", 4096)
    same = preparation.request_preparation(cell, "Qwen/Qwen3.5-9B", 4096)
    different = preparation.request_preparation(cell, "Qwen/Qwen3.5-9B", 8192)
    assert first.id == same.id and first.id != different.id
    cell.fingerprint = "different"
    cell.save(update_fields=["fingerprint"])
    with pytest.raises(DatasetError, match="changed") as error:
        preparation.request_preparation(cell, "Qwen/Qwen3.5-9B", 4096)
    assert error.value.code == "workshop_validation"


def test_preparation_verifies_each_target_once_then_rechecks_in_worker(cell, monkeypatch):
    validation = frozen_dataset(cell.dataset.project, TRAIN_ROWS, contract="train").active_cell
    with patch.object(
        preparation.row_store, "verify", wraps=preparation.row_store.verify
    ) as verify:
        prep = begin(cell, "Qwen/Qwen3.5-9B", 4096, validation_cell=validation)
    assert [call.args[0].id for call in verify.call_args_list] == [cell.id, validation.id]
    validation.fingerprint = "tampered-after-request"
    validation.save(update_fields=["fingerprint"])
    lookup = Mock()
    monkeypatch.setattr(preparation.modal.Function, "from_name", lookup)
    preparation.advance(prep.id)
    prep.refresh_from_db()
    assert prep.state == "failed" and "changed" in prep.error
    lookup.assert_not_called()


@pytest.mark.parametrize("problem", ["shape", "project"])
def test_preparation_keeps_validation_dataset_boundaries(cell, problem):
    project = (
        Project.objects.create(name="Other", slug="other")
        if problem == "project"
        else cell.dataset.project
    )
    validation = frozen_dataset(project, contract="eval" if problem == "shape" else "train")
    with pytest.raises(ValueError, match="messages" if problem == "shape" else "same project"):
        preparation.request_preparation(
            cell, "Qwen/Qwen3.5-9B", 4096, validation_cell=validation.active_cell
        )


def test_export_format_changes_invalidate_cached_preprocessing(cell, monkeypatch):
    first = preparation.request_preparation(cell, "Qwen/Qwen3.5-9B", 4096)
    monkeypatch.setattr(
        preparation.training_release,
        "current",
        lambda: {**first.config["runtime"], "data_format": "new-format"},
    )
    changed = preparation.request_preparation(cell, "Qwen/Qwen3.5-9B", 4096)
    assert changed.id != first.id
    assert changed.config["data_format"] == "new-format"


def test_worker_reconnects_to_existing_call_without_spawning_again(
    cell, monkeypatch, preparation_volume
):
    prep = begin(cell, "Qwen/Qwen3.5-9B", 4096)
    spawn = Mock(return_value=SimpleNamespace(object_id="fc-prep"))
    monkeypatch.setattr(
        preparation.modal.Function, "from_name", Mock(return_value=SimpleNamespace(spawn=spawn))
    )
    poll = Mock(side_effect=[TimeoutError(), {"ready": True, "tokens": 20}])
    monkeypatch.setattr(
        preparation.modal.FunctionCall, "from_id", Mock(return_value=SimpleNamespace(get=poll))
    )
    preparation.advance(prep.id)
    preparation.advance(prep.id)
    preparation.advance(prep.id)
    prep.refresh_from_db()
    assert spawn.call_count == 1 and prep.state == "ready" and prep.remote_id == "fc-prep"
    assert prep.report["tokens"] == 20
    assert len(preparation_volume) == 1
    request = spawn.call_args.args[1]
    assert "rows" not in request and request["rows_sha256"]
    assert request["rows_path"].endswith(preparation_volume[0][0])


def test_preparation_reports_exported_rows_before_upload(cell, monkeypatch):
    prep = begin(cell, "Qwen/Qwen3.5-9B", 4096)
    observed = []

    class Batch:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def put_file(self, _local, _remote):
            prep.refresh_from_db()
            observed.append(prep.report["progress"])

    monkeypatch.setattr(
        preparation.modal.Volume,
        "from_name",
        Mock(return_value=SimpleNamespace(batch_upload=lambda **_: Batch())),
    )
    monkeypatch.setattr(
        preparation.modal.Function,
        "from_name",
        Mock(
            return_value=SimpleNamespace(
                spawn=Mock(return_value=SimpleNamespace(object_id="fc-prep"))
            )
        ),
    )

    preparation.advance(prep.id)
    prep.refresh_from_db()
    assert observed, prep.error
    assert observed == [
        {
            "stage": "uploading",
            "completed_rows": cell.rows,
            "files_completed": 0,
            "files_total": 1,
            "total_rows": cell.rows,
        }
    ]
    assert prep.report["progress"]["files_completed"] == 1


class _LayerBatch:
    """First upload raises Modal's layer-limit error; the next one commits."""

    def __init__(self, attempts):
        self.attempts = attempts

    def __enter__(self):
        self.attempts["n"] += 1
        if self.attempts["n"] == 1:
            raise RuntimeError("Volume commit failed: Too Many Layers in volume")
        return self

    def __exit__(self, *args):
        return False

    def put_file(self, _local, _remote):
        return None


def test_volume_layer_limit_is_retried_for_the_same_preparation(cell, monkeypatch):
    prep = begin(cell, "Qwen/Qwen3.5-9B", 4096)
    attempts = {"n": 0}
    spawn = Mock(return_value=SimpleNamespace(object_id="fc-prep"))
    monkeypatch.setattr(
        preparation.modal.Volume,
        "from_name",
        Mock(return_value=SimpleNamespace(batch_upload=lambda **_: _LayerBatch(attempts))),
    )
    monkeypatch.setattr(
        preparation.modal.Function,
        "from_name",
        Mock(return_value=SimpleNamespace(spawn=spawn)),
    )

    preparation.advance(prep.id)
    prep.refresh_from_db()
    assert prep.state == "queued" and not prep.error and not prep.report
    assert spawn.call_count == 0
    assert preparation.request_preparation(cell, "Qwen/Qwen3.5-9B", 4096).id == prep.id

    preparation.advance(prep.id)
    prep.refresh_from_db()
    same = preparation.request_preparation(cell, "Qwen/Qwen3.5-9B", 4096)
    assert same.id == prep.id and same.state == "running" and same.remote_id == "fc-prep"
    assert spawn.call_count == 1


@pytest.mark.parametrize("where", ["enter", "put_file", "exit"])
def test_volume_layer_limit_at_each_upload_step_stays_retriable(cell, monkeypatch, where):
    prep = begin(cell, "Qwen/Qwen3.5-9B", 4096)

    class Batch:
        def __enter__(self):
            if where == "enter":
                raise RuntimeError("too many layers in volume. Please wait and retry.")
            return self

        def __exit__(self, exc_type, exc, tb):
            if where == "exit" and exc_type is None:
                raise RuntimeError("too many layers in volume. Please wait and retry.")
            return False

        def put_file(self, _local, _remote):
            if where == "put_file":
                raise RuntimeError("too many layers in volume. Please wait and retry.")

    monkeypatch.setattr(
        preparation.modal.Volume,
        "from_name",
        Mock(return_value=SimpleNamespace(batch_upload=lambda **_: Batch())),
    )
    preparation.advance(prep.id)
    prep.refresh_from_db()
    assert prep.state == "queued" and not prep.error and not prep.report


def test_other_upload_errors_still_fail_the_preparation(cell, monkeypatch):
    prep = begin(cell, "Qwen/Qwen3.5-9B", 4096)

    class Batch:
        def __enter__(self):
            raise RuntimeError("dataset bytes changed during export")

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(
        preparation.modal.Volume,
        "from_name",
        Mock(return_value=SimpleNamespace(batch_upload=lambda **_: Batch())),
    )
    preparation.advance(prep.id)
    prep.refresh_from_db()
    assert prep.state == "failed" and "dataset bytes changed" in prep.error
    assert prep.report["retryable"] is False
    with pytest.raises(ValueError, match="safely"):
        preparation.retry_preparation(prep)


def test_layer_limit_on_a_running_call_keeps_the_remote_id(cell, monkeypatch):
    prep = begin(cell, "Qwen/Qwen3.5-9B", 4096)
    prep.state, prep.remote_id = "running", "fc-live"
    prep.save(update_fields=["state", "remote_id"])
    call = SimpleNamespace(
        get=Mock(side_effect=RuntimeError("too many layers in volume. Please wait and retry.")),
        cancel=Mock(),
    )
    monkeypatch.setattr(
        preparation.modal.FunctionCall,
        "from_id",
        Mock(return_value=call),
    )
    preparation.advance(prep.id)
    prep.refresh_from_db()
    assert prep.state == "failed" and prep.remote_id == "fc-live"
    assert prep.report["retryable"] is True and call.cancel.call_count == 0
    assert preparation.retry_preparation(prep).state == "queued"
    call.cancel.assert_called_once()


def test_a_start_lost_before_submission_starts_again(cell, monkeypatch):
    prep = begin(cell, "Qwen/Qwen3.5-9B", 4096)
    prep.__class__.objects.filter(pk=prep.pk).update(
        state="starting", touched_at=timezone.now() - timedelta(minutes=6)
    )
    spawn = Mock(return_value=SimpleNamespace(object_id="fc-prep"))
    monkeypatch.setattr(
        preparation.modal.Function, "from_name", Mock(return_value=SimpleNamespace(spawn=spawn))
    )
    preparation.advance(prep.id)
    prep.refresh_from_db()
    assert spawn.call_count == 1 and prep.state == "running" and prep.remote_id == "fc-prep"


def test_uncertain_submission_and_expired_operations_fail_closed(cell):
    prep = begin(cell, "Qwen/Qwen3.5-9B", 4096)
    prep.__class__.objects.filter(pk=prep.pk).update(
        state="starting",
        report={"submitting": True},
        touched_at=timezone.now() - timedelta(minutes=6),
    )
    preparation.advance(prep.id)
    prep.refresh_from_db()
    assert prep.state == "failed" and "acknowledgement" in prep.error
    with pytest.raises(ValueError, match="safely"):
        preparation.retry_preparation(prep)
    other = begin(cell, "Qwen/Qwen3.5-9B", 8192)
    other.deadline = timezone.now() - timedelta(seconds=1)
    other.save(update_fields=["deadline"])
    preparation.advance(other.id)
    other.refresh_from_db()
    assert other.state == "failed" and "deadline" in other.error
    assert preparation.retry_preparation(other).state == "queued"


@pytest.mark.parametrize(
    ("report", "state", "error"),
    [
        (preparation_failure("worker_out_of_date"), "failed", "out of date"),
        (preparation_failure("process_failed"), "failed", "worker logs"),
        ({}, "failed", "invalid report"),
        ({"ready": False, "incompatible_rows": 1, "issues": []}, "incompatible", ""),
    ],
)
def test_preparation_distinguishes_worker_failures_from_incompatible_data(
    cell, monkeypatch, report, state, error
):
    prep = begin(cell, "Qwen/Qwen3.5-9B", 4096)
    prep.state, prep.remote_id = "running", "fc-prep"
    prep.save()
    monkeypatch.setattr(
        preparation.modal.FunctionCall,
        "from_id",
        Mock(return_value=SimpleNamespace(get=Mock(return_value=report))),
    )
    preparation.advance(prep.id)
    prep.refresh_from_db()
    assert prep.state == state and error in prep.error
    if state == "failed":
        assert prep.report["retryable"] is True and prep.error == prep.report["error"]


def test_processor_update_does_not_reuse_failed_preparation(cell, monkeypatch):
    previous = preparation.request_preparation(cell, "Qwen/Qwen3.5-9B", 4096)
    previous.state, previous.report = "failed", preparation_failure("worker_out_of_date")
    previous.save()
    monkeypatch.setattr(
        preparation.training_release,
        "current",
        lambda: {**previous.config["runtime"], "processor": "updated-processor"},
    )
    current = preparation.request_preparation(cell, "Qwen/Qwen3.5-9B", 4096)
    assert current.id != previous.id and current.state == "queued"
    previous.refresh_from_db()
    assert previous.state == "failed"


def test_retry_cancels_confirmed_remote_attempt_and_preserves_uncertain_failures(cell, monkeypatch):
    prep = begin(cell, "Qwen/Qwen3.5-9B", 4096)
    prep.state, prep.remote_id, prep.report = "failed", "fc-old", {"retryable": True}
    prep.save()
    cancel = Mock()
    monkeypatch.setattr(
        preparation.modal.FunctionCall, "from_id", Mock(return_value=SimpleNamespace(cancel=cancel))
    )
    preparation.retry_preparation(prep)
    cancel.assert_called_once()
    assert prep.state == "queued" and not prep.remote_id and not prep.report


def test_preparation_api_is_project_scoped_and_does_not_start_training(cell, monkeypatch):
    user = User.objects.create_user(
        email="prep@example.test", password="test", clerk_user_id="prep"
    )
    ProjectMembership.objects.create(project=cell.dataset.project, user=user)
    client = APIClient()
    client.force_authenticate(user)
    queue = Mock()
    monkeypatch.setattr("overbae.api.training_preparation.inspect_preparation.delay", queue)
    body = {"dataset": str(cell.dataset_id), "model": "Qwen/Qwen3.5-9B", "context_length": 4096}
    response = client.post("/api/training-preparations/", body, format="json")
    assert response.status_code == 202, response.data
    job = FinetuningJob.objects.get(pk=response.data["training_job"])
    assert job.status == "preprocessing" and str(job.preparation_id) == response.data["id"]
    assert job.triggered_by == user and not job.requested_configuration
    repeated = client.post("/api/training-preparations/", body, format="json")
    assert repeated.data["training_job"] == str(job.pk)
    assert FinetuningJob.objects.count() == 1
    listed = client.get("/api/finetuning-jobs/runs/", {"project": str(cell.dataset.project_id)})
    assert listed.status_code == 200, listed.data
    assert listed.data["results"][0]["jobs"][0]["id"] == str(job.pk)
    assert queue.call_count == 2
    assert client.get(f"/api/training-preparations/{response.data['id']}/").status_code == 200
    failure = preparation_failure("worker_out_of_date")
    preparation.TrainingPreparation.objects.filter(pk=response.data["id"]).update(
        state="failed", report=failure, error=failure["error"]
    )
    failed = client.get(f"/api/training-preparations/{response.data['id']}/")
    assert failed.data["state"] == "failed" and failed.data["error"] == failure["error"]
    assert failed.data["report"]["retryable"] is True
    ProjectMembership.objects.filter(user=user).delete()
    assert client.get(f"/api/training-preparations/{response.data['id']}/").status_code == 404
    assert client.post("/api/training-preparations/", body, format="json").status_code == 404


def test_preparation_job_waits_for_launch_and_promotes_once(
    cell, monkeypatch, settings, django_capture_on_commit_callbacks
):
    settings.STRIPE_SECRET_KEY = ""
    user = User.objects.create_user(email="setup-launch@example.test", password="test")
    ProjectMembership.objects.create(project=cell.dataset.project, user=user)
    client = APIClient()
    client.force_authenticate(user)
    submit = Mock(return_value=SimpleNamespace(id="training-task"))
    monkeypatch.setattr(run_finetuning, "apply_async", submit)
    prep = preparation.begin_preparation(cell, "Qwen/Qwen3.5-9B", 4096, user=user)
    job = prep.training_jobs.get()
    assert run_finetuning(job_id=str(job.pk)) == {"status": "preprocessing"}
    prep.state = "ready"
    prep.report = {"ready": True}
    prep.save()
    preparation.sync_setup_jobs(prep)
    job.refresh_from_db()
    assert job.status == "awaiting_launch"
    assert run_finetuning(job_id=str(job.pk)) == {"status": "awaiting_launch"}
    submit.assert_not_called()
    launch = {
        "project": str(cell.dataset.project_id),
        "dataset": str(cell.dataset_id),
        "cell": str(cell.pk),
        "base_model": "Qwen/Qwen3.5-9B",
        "hyperparameters": {"context_length": 4096},
        "eval_model_before": False,
        "eval_model_after": False,
        "request_key": "setup-launch",
    }
    with django_capture_on_commit_callbacks(execute=True):
        response = client.post("/api/finetuning-jobs/", launch, format="json")
    assert response.status_code == 201, response.data
    assert response.data["id"] == str(job.pk)
    assert response.data["status"] == "queued"
    repeated = client.post("/api/finetuning-jobs/", launch, format="json")
    assert repeated.status_code == 201, repeated.data
    assert repeated.data["id"] == str(job.pk)
    assert FinetuningJob.objects.count() == 1
    submit.assert_called_once()
    preparation.sync_setup_jobs(prep)
    job.refresh_from_db()
    assert job.status == "queued" and job.requested_configuration
    changed = {**launch, "hyperparameters": {"context_length": 8192}}
    assert client.post("/api/finetuning-jobs/", changed, format="json").status_code == 400


def test_failed_setup_retry_and_cancel_cannot_dispatch_training(cell, monkeypatch, settings):
    settings.STRIPE_SECRET_KEY = ""
    user = User.objects.create_user(email="setup-retry@example.test", password="test")
    ProjectMembership.objects.create(project=cell.dataset.project, user=user)
    client = APIClient()
    client.force_authenticate(user)
    submit, inspect = Mock(), Mock()
    monkeypatch.setattr(run_finetuning, "apply_async", submit)
    monkeypatch.setattr("overbae.tasks.training_preparation.inspect_preparation.delay", inspect)
    prep = preparation.begin_preparation(cell, "Qwen/Qwen3.5-9B", 4096, user=user)
    job = prep.training_jobs.get()
    prep.state, prep.error, prep.report = "failed", "Worker unavailable", {"retryable": True}
    prep.save()
    preparation.sync_setup_jobs(prep)
    job.refresh_from_db()
    assert job.status == "failed" and job.error_message == "Worker unavailable"
    retried = client.post(f"/api/finetuning-jobs/{job.pk}/retry/")
    assert retried.status_code == 200, retried.data
    assert retried.data["status"] == "preprocessing"
    inspect.assert_called_once_with(str(prep.pk))
    cancelled = client.post(f"/api/finetuning-jobs/{job.pk}/cancel/")
    assert cancelled.status_code == 200, cancelled.data
    prep.refresh_from_db()
    preparation.sync_setup_jobs(prep)
    job.refresh_from_db()
    assert job.status == "cancelled"
    submit.assert_not_called()


@pytest.mark.parametrize("context_length", [128, 5000])
def test_preparation_api_rejects_settings_that_would_be_changed(cell, monkeypatch, context_length):
    user = User.objects.create_user(email="prep-context@example.test", password="test")
    ProjectMembership.objects.create(project=cell.dataset.project, user=user)
    client = APIClient()
    client.force_authenticate(user)
    queue = Mock()
    monkeypatch.setattr("overbae.api.training_preparation.inspect_preparation.delay", queue)
    response = client.post(
        "/api/training-preparations/",
        {
            "dataset": str(cell.dataset_id),
            "model": "Qwen/Qwen3.5-9B",
            "context_length": context_length,
        },
        format="json",
    )
    assert response.status_code == 400, response.data
    assert "context_length" in str(response.data)
    assert not preparation.TrainingPreparation.objects.exists()
    queue.assert_not_called()


@pytest.fixture
def retry_job(cell, monkeypatch, settings):
    settings.STRIPE_SECRET_KEY = ""
    user = User.objects.create_user(
        email="retry@example.test", password="test", clerk_user_id="retry"
    )
    ProjectMembership.objects.create(project=cell.dataset.project, user=user)
    job = FinetuningJob.objects.create(
        requested_configuration={"runtime": preparation.training_release.current()},
        project=cell.dataset.project,
        dataset=cell.dataset,
        cell=cell,
        base_model="Qwen/Qwen3.5-9B",
        hyperparameters={"context_length": 4096},
        provider="modal",
        status="failed",
        error_message="Original preprocessing error",
        triggered_by=user,
    )
    queue = Mock(return_value=SimpleNamespace(id="training-task"))
    monkeypatch.setattr("overbae.tasks.finetuning.run_finetuning.apply_async", queue)
    reset_evals = Mock()
    monkeypatch.setattr(
        "overbae.services.finetuning_eval.reset_before_evals_for_retry", reset_evals
    )
    client = APIClient()
    client.force_authenticate(user)
    return job, client, queue, reset_evals


def test_training_retry_recovers_cached_missing_function_failure(retry_job, monkeypatch):
    job, client, queue, _ = retry_job
    job.status = "queued"
    job.save(update_fields=["status"])
    prep = preparation.for_job(job)
    old_deadline = prep.deadline
    spawn = Mock(side_effect=NotFoundError("prepare_sft_u2026_8_18 not found"))
    monkeypatch.setattr(
        preparation.modal.Function, "from_name", Mock(return_value=SimpleNamespace(spawn=spawn))
    )
    preparation.advance(prep.id)
    prep.refresh_from_db()
    assert prep.state == "failed" and prep.report["retryable"]
    assert not prep.remote_id
    assert preparation.for_job(job).id == prep.id
    run_finetuning.run(job_id=str(job.pk))

    response = client.post(f"/api/finetuning-jobs/{job.id}/retry/")
    assert response.status_code == 200, response.data
    prep.refresh_from_db()
    job.refresh_from_db()
    assert prep.state == "queued" and not prep.error and not prep.report
    assert prep.deadline > old_deadline
    assert job.status == "queued" and not job.error_message
    queue.assert_called_once_with(kwargs={"job_id": str(job.id)})

    spawn.side_effect = None
    spawn.return_value = SimpleNamespace(object_id="fc-prepared")
    preparation.advance(prep.id)
    prep.refresh_from_db()
    assert prep.state == "running" and prep.remote_id == "fc-prepared"
    assert spawn.call_count == 2


@pytest.mark.parametrize("state", ["ready", "queued", "starting", "running"])
def test_training_retry_preserves_usable_or_inflight_preparation(retry_job, state):
    job, client, queue, _ = retry_job
    prep = preparation.for_job(job)
    prep.state, prep.remote_id, prep.report = state, "fc-existing", {"tokens": 100}
    prep.save()
    deadline = prep.deadline
    response = client.post(f"/api/finetuning-jobs/{job.id}/retry/")
    assert response.status_code == 200, response.data
    prep.refresh_from_db()
    assert prep.state == state and prep.remote_id == "fc-existing"
    assert prep.report == {"tokens": 100} and prep.deadline == deadline
    queue.assert_called_once()


@pytest.mark.parametrize("state", ["failed", "incompatible"])
def test_training_retry_does_not_requeue_unsafe_or_incompatible_preparation(retry_job, state):
    job, client, queue, reset_evals = retry_job
    prep = preparation.for_job(job)
    prep.state, prep.report = state, {"retryable": False}
    prep.save()
    response = client.post(f"/api/finetuning-jobs/{job.id}/retry/")
    assert response.status_code == 400, response.data
    prep.refresh_from_db()
    job.refresh_from_db()
    assert prep.state == state and job.status == "failed"
    assert job.error_message == "Original preprocessing error"
    queue.assert_not_called()
    reset_evals.assert_not_called()


@pytest.mark.parametrize("remote", ["fc-training", ""])
def test_preparation_retry_skips_submitted_training_or_other_backends(retry_job, settings, remote):
    job, _, _, _ = retry_job
    job.remote_job_id = remote
    if not remote:
        settings.FINETUNING_BACKEND = "other"
    with patch.object(preparation, "for_job") as request:
        preparation.retry_for_job(job)
    request.assert_not_called()


@pytest.mark.parametrize(
    "model", ["Qwen/Qwen3.5-9B", "Qwen/Qwen3.6-27B", "meta-llama/Llama-3.1-8B-Instruct"]
)
def test_job_preparation_sizes_pinned_rows_despite_smaller_requested_context(retry_job, model):
    job, _, _, _ = retry_job
    job.base_model = model
    job.cell.stats = {**job.cell.stats, "max_token_length": 7145}
    prep = preparation.for_job(job)
    assert prep.config["context_length"] == 8192
    assert prep.cell_id == job.cell_id
    assert job.hyperparameters["context_length"] == 4096


@pytest.mark.parametrize("enabled", [False, True])
def test_job_preparation_includes_only_enabled_validation_rows(retry_job, enabled):
    job, _, _, _ = retry_job
    validation = frozen_dataset(job.project, TRAIN_ROWS, contract="train").active_cell
    validation.stats = {**validation.stats, "max_token_length": 10_000}
    job.validation_enabled = enabled
    job.validation_cell = validation
    prep = preparation.for_job(job)
    assert prep.config["context_length"] == (16384 if enabled else 4096)
    assert prep.validation_cell_id == (validation.id if enabled else None)


def test_exact_overflow_requests_matching_larger_artifact_before_training(retry_job):
    job, _, _, _ = retry_job
    first = preparation.for_job(job)
    first.state = "incompatible"
    first.report = {"max_tokens": 7190, "incompatible_rows": 3}
    first.save()
    resized = preparation.for_job(job)
    assert resized.id != first.id and resized.state == "queued"
    assert resized.config["context_length"] == 8192
    assert resized.cell_id == first.cell_id
    resized.state = "ready"
    resized.save()
    assert preparation.for_job(job).id == resized.id
    assert preparation.ready_for_job(job, 8192).id == resized.id
    first.refresh_from_db()
    assert first.state == "incompatible" and first.report["max_tokens"] == 7190


def test_training_retry_recovers_undersized_context_through_normal_queue(retry_job):
    job, client, queue, _ = retry_job
    first = preparation.for_job(job)
    first.state, first.report = "incompatible", {"max_tokens": 7190, "incompatible_rows": 3}
    first.save()
    response = client.post(f"/api/finetuning-jobs/{job.id}/retry/")
    assert response.status_code == 200, response.data
    job.refresh_from_db()
    assert job.status == "queued"
    assert preparation.for_job(job).config["context_length"] == 8192
    queue.assert_called_once_with(kwargs={"job_id": str(job.id)})


def test_training_waits_for_resized_preparation_without_submitting_gpu_work(retry_job):
    job, _, queue, _ = retry_job
    job.status = "queued"
    job.save(update_fields=["status"])
    first = preparation.for_job(job)
    first.state, first.report = "incompatible", {"max_tokens": 7190, "incompatible_rows": 3}
    first.save()
    with (
        patch("overbae.services.finetuning_runner.get_runner") as runner,
        patch("overbae.tasks.finetuning.inspect_preparation.delay") as inspect,
    ):
        result = run_finetuning(job_id=str(job.id))
    resized = preparation.for_job(job)
    assert result["status"] == "preparing"
    inspect.assert_called_once_with(str(resized.id))
    queue.assert_called_once_with(kwargs={"job_id": str(job.id)}, countdown=15)
    runner.return_value.submit.assert_not_called()
    job.refresh_from_db()
    assert job.status == "preparing" and not job.remote_job_id


def test_training_reports_configuration_check_before_exact_preprocessing(retry_job):
    job, _, _, _ = retry_job
    job.status = "queued"
    job.save(update_fields=["status"])
    observed = []
    original = preparation.for_job

    def inspect_start(current):
        current.refresh_from_db()
        observed.append((current.status, current.progress.get("stage")))
        return original(current)

    with (
        patch("overbae.services.finetuning_runner.get_runner"),
        patch("overbae.tasks.finetuning.for_job", side_effect=inspect_start),
        patch("overbae.tasks.finetuning.inspect_preparation.delay"),
    ):
        assert run_finetuning(job_id=str(job.id))["status"] == "preparing"
    assert observed == [("preparing", "checking_training_configuration")]


def test_live_training_metrics_include_preprocessing_counts(retry_job):
    job, client, _, _ = retry_job
    job.status = "preparing"
    job.progress = {
        "preparation": {
            "state": "running",
            "stage": "tokenizing",
            "completed_rows": 250,
            "total_rows": 1000,
        }
    }
    job.save(update_fields=["status", "progress"])

    response = client.get(f"/api/finetuning-jobs/{job.id}/loss-curves/")
    assert response.status_code == 200
    assert response.data["progress"]["preparation"]["completed_rows"] == 250


def test_live_training_metrics_read_newer_preprocessing_counts(retry_job):
    job, client, _, _ = retry_job
    prep = preparation.for_job(job)
    prep.state = "running"
    prep.report = {"progress": {"stage": "tokenizing", "completed_rows": 500, "total_rows": 1000}}
    prep.save(update_fields=["state", "report"])
    job.status = "preparing"
    job.progress = {
        "preparation": {
            "id": str(prep.id),
            "state": "running",
            "stage": "tokenizing",
            "completed_rows": 250,
            "total_rows": 1000,
        }
    }
    job.save(update_fields=["status", "progress"])

    response = client.get(f"/api/finetuning-jobs/{job.id}/loss-curves/")
    assert response.status_code == 200
    assert response.data["progress"]["preparation"]["completed_rows"] == 500


def test_resizing_does_not_accept_other_incompatibilities(retry_job):
    job, _, queue, _ = retry_job
    first = preparation.for_job(job)
    first.state, first.report = "incompatible", {"max_tokens": 7190, "incompatible_rows": 3}
    first.save()
    resized = preparation.for_job(job)
    resized.state = "incompatible"
    resized.report = {
        "max_tokens": 7190,
        "incompatible_rows": 1,
        "issues": [{"row": 2, "reason": "No supervised next-token targets"}],
    }
    resized.save()
    with pytest.raises(ValueError, match="1 rows are incompatible"):
        preparation.retry_for_job(job)
    queue.assert_not_called()


@pytest.mark.parametrize("extra_tokens", [0, 1])
def test_exact_sizing_respects_training_limit_without_estimate_headroom(retry_job, extra_tokens):
    job, _, _, _ = retry_job
    maximum = preparation.training_context_length(
        preparation.get_model_config_any_backend(job.base_model), "lora"
    )
    first = preparation.for_job(job)
    first.state = "incompatible"
    first.report = {"max_tokens": maximum + extra_tokens, "incompatible_rows": 1}
    first.save()
    current = preparation.for_job(job)
    if extra_tokens:
        assert current.id == first.id and current.state == "incompatible"
        assert f"{maximum + extra_tokens:,}" in preparation.preparation_error(current)
        with pytest.raises(ValueError, match="larger training context"):
            preparation.retry_for_job(job)
    else:
        assert current.id != first.id and current.config["context_length"] == maximum


def test_overestimated_lengths_do_not_reject_data_before_exact_preparation(retry_job):
    job, _, _, _ = retry_job
    job.cell.stats = {**job.cell.stats, "max_token_length": 2_000_000}
    current = preparation.for_job(job)
    maximum = preparation.training_context_length(
        preparation.get_model_config_any_backend(job.base_model), "lora"
    )
    assert current.config["context_length"] == maximum and current.state == "queued"


def test_preparation_timeout_exposes_committed_counters_without_restarting(cell, monkeypatch):
    prep = begin(cell, "Qwen/Qwen3.5-9B", 4096)
    prep.state, prep.remote_id = "running", "fc-existing"
    prep.save()
    monkeypatch.setattr(
        preparation.modal.FunctionCall,
        "from_id",
        Mock(return_value=SimpleNamespace(get=Mock(side_effect=TimeoutError()))),
    )
    monkeypatch.setattr(
        preparation.modal.Volume,
        "from_name",
        Mock(
            return_value=SimpleNamespace(
                read_file=lambda _: iter(
                    [
                        json.dumps(
                            {
                                "stage": "tokenizing",
                                "completed_rows": 1,
                                "reused_rows": 1,
                                "committed_shards": 1,
                                "updated_at": 123,
                            }
                        ).encode()
                    ]
                )
            )
        ),
    )
    preparation.advance(prep.id)
    prep.refresh_from_db()
    assert prep.state == "running" and prep.remote_id == "fc-existing"
    assert prep.report["progress"]["completed_rows"] == 1
    assert prep.report["progress"]["total_rows"] == cell.rows


def test_exact_overflow_raises_a_requested_context_that_matches_the_estimate(retry_job):
    job, _, _, _ = retry_job
    job.cell.stats = {**job.cell.stats, "max_token_length": 7145}
    job.cell.save(update_fields=["stats"])
    job.hyperparameters = {**job.hyperparameters, "context_length": 8192}
    job.requested_configuration["configuration"] = {"hyperparameters": {"context_length": 8192}}
    job.save(update_fields=["hyperparameters", "requested_configuration"])
    first = preparation.for_job(job)
    assert first.config["context_length"] == 8192
    first.state, first.report = "incompatible", {"max_tokens": 9925, "incompatible_rows": 4}
    first.save()
    resized = preparation.for_job(job)
    assert resized.id != first.id and resized.state == "queued"
    assert resized.config["context_length"] == 16384


def test_setup_job_follows_measured_context_when_preparation_used_the_estimate(cell, monkeypatch):
    cell.stats = {**cell.stats, "max_token_length": 7145}
    cell.save(update_fields=["stats"])
    user = User.objects.create_user(email="measured-context@example.test", password="test")
    prep = preparation.begin_preparation(cell, "Qwen/Qwen3.5-9B", 8192, user=user)
    job = prep.training_jobs.get()
    prep.state = "incompatible"
    prep.report = {"max_tokens": 9925, "incompatible_rows": 4, "ready": False}
    prep.save()
    queue = Mock()
    monkeypatch.setattr("overbae.tasks.training_preparation.inspect_preparation.delay", queue)
    preparation.sync_setup_jobs(prep)
    job.refresh_from_db()
    assert job.status == "preprocessing" and not job.error_message
    assert job.preparation_id != prep.id
    assert job.preparation.config["context_length"] == 16384
    queue.assert_called_once_with(str(job.preparation_id))


def test_setup_job_raises_a_context_the_measured_rows_exceed(cell, monkeypatch):
    cell.stats = {**cell.stats, "max_token_length": 7145}
    cell.save(update_fields=["stats"])
    user = User.objects.create_user(email="fixed-context@example.test", password="test")
    prep = preparation.begin_preparation(cell, "Qwen/Qwen3.5-9B", 4096, user=user)
    job = prep.training_jobs.get()
    prep.state = "incompatible"
    prep.report = {"max_tokens": 7190, "incompatible_rows": 3, "ready": False}
    prep.save()
    queue = Mock()
    monkeypatch.setattr("overbae.tasks.training_preparation.inspect_preparation.delay", queue)
    preparation.sync_setup_jobs(prep)
    job.refresh_from_db()
    assert job.status == "preprocessing" and not job.error_message
    assert job.preparation_id != prep.id
    assert job.preparation.config["context_length"] == 8192
    queue.assert_called_once_with(str(job.preparation_id))


def test_exact_preparation_raises_an_explicit_context_the_rows_exceed(retry_job):
    job, _, _, _ = retry_job
    job.requested_configuration["configuration"] = {"hyperparameters": {"context_length": 4096}}
    job.save(update_fields=["requested_configuration"])
    job.cell.stats = {**job.cell.stats, "max_token_length": 7145}
    job.cell.save(update_fields=["stats"])
    first = preparation.for_job(job)
    assert first.config["context_length"] == 4096
    first.state, first.report = "incompatible", {"max_tokens": 7190, "incompatible_rows": 3}
    first.save()
    resized = preparation.for_job(job)
    assert resized.id != first.id and resized.state == "queued"
    assert resized.config["context_length"] == 8192


def test_exact_preparation_keeps_a_context_the_model_cannot_cover(retry_job):
    job, _, _, _ = retry_job
    job.requested_configuration["configuration"] = {"hyperparameters": {"context_length": 4096}}
    job.save(update_fields=["requested_configuration"])
    first = preparation.for_job(job)
    first.state, first.report = "incompatible", {"max_tokens": 10**9, "incompatible_rows": 1}
    first.save()
    assert preparation.for_job(job).id == first.id


def test_preparation_retains_late_provider_handle_when_cancellation_is_unconfirmed(
    cell, monkeypatch
):
    prep = begin(cell, "Qwen/Qwen3.5-9B", 4096)
    job = prep.training_jobs.get()

    def spawn(*args, **kwargs):
        job.status = "cancelled"
        job.save(update_fields=["status"])
        preparation.cancel_for_job(job)
        return SimpleNamespace(object_id="fc-late")

    cancelled = Mock(side_effect=RuntimeError("provider temporarily unavailable"))
    monkeypatch.setattr(
        preparation.modal.Function, "from_name", Mock(return_value=SimpleNamespace(spawn=spawn))
    )
    monkeypatch.setattr(
        preparation.modal.FunctionCall,
        "from_id",
        Mock(return_value=SimpleNamespace(cancel=cancelled)),
    )
    preparation.advance(prep.pk)
    prep.refresh_from_db()
    assert prep.state == "cancelled" and prep.remote_id == "fc-late"
    cancelled.assert_called_once()
    cancelled.side_effect = None
    with pytest.raises(Exception, match="not stopped"):
        begin(cell, "Qwen/Qwen3.5-9B", 4096)
    preparation.stop_remote(prep)
    assert begin(cell, "Qwen/Qwen3.5-9B", 4096).state == "queued"


def test_preparation_refuses_a_consumer_bound_to_other_inputs(cell, monkeypatch):
    prep = begin(cell, "Qwen/Qwen3.5-9B", 4096)
    job = prep.training_jobs.get()
    other = frozen_dataset(cell.dataset.project, TRAIN_ROWS, contract="train").active_cell
    job.cell = other
    job.save(update_fields=["cell"])
    lookup = Mock()
    monkeypatch.setattr(preparation.modal.Function, "from_name", lookup)
    preparation.advance(prep.pk)
    prep.refresh_from_db()
    assert prep.state == "cancelled"
    lookup.assert_not_called()
