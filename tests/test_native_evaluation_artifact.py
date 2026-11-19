import hashlib

import pytest
from test_native_evaluation_plan import setup_plan

from overbae.core.errors import InputValidationError
from overbae.models import Dataset, FinetuningJob, NativeEvaluationPlan, Project
from overbae.services import native_evaluation

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


@pytest.mark.parametrize("remote", ["training:execution-id", "old-run:provider-call"])
def test_predictions_use_the_published_artifact_instead_of_the_execution_id(fake_modal, remote):
    project = Project.objects.create(name="Artifact evaluation", slug="artifact-evaluation")
    dataset = Dataset.objects.create(project=project, name="Training")
    job = FinetuningJob.objects.create(
        project=project,
        dataset=dataset,
        remote_job_id=remote,
        result={"model": "modal/published-run/final"},
    )
    plan = NativeEvaluationPlan(
        project=project,
        config={
            "runtime": {"app": "evaluation-fixture", "environment": "test"},
            "participants": [{"key": "candidate", "kind": "trained", "job": str(job.pk)}],
            "inference": {"batch_size": 8},
        },
    )
    received = []
    fake_modal.deploy(
        "evaluation-fixture", "predict", lambda *args, **kwargs: received.append((args, kwargs))
    )
    native_evaluation.submit(plan, "final_candidate")
    assert received[0][0][1] == "published-run"
    job.result = {"model": "modal/../final"}
    job.save(update_fields=["result"])
    with pytest.raises(InputValidationError, match="no published Modal artifact"):
        native_evaluation.submit(plan, "final_candidate")
    assert len(received) == 1


def test_missing_runtime_fails_before_submission_and_can_resume_after_deployment(
    settings, tmp_path, fake_modal
):
    settings.MEDIA_ROOT = tmp_path
    plan = setup_plan()
    plan.job.status = "succeeded"
    plan.job.result = {"model": "modal/published-run/final"}
    plan.job.save()
    native_evaluation.advance(plan.pk)
    plan.refresh_from_db()
    call = plan.calls["calibration_prepare"]
    assert plan.state == "failed"
    assert call["submission_rejected"] and not call.get("id")
    assert not fake_modal.calls
    fake_modal.deploy("eval-release", "prepare", lambda *args, **kwargs: {}, held=True)
    native_evaluation.resume(plan, stage="calibration_prepare")
    native_evaluation.advance(plan.pk)
    plan.refresh_from_db()
    assert plan.calls["calibration_prepare"]["id"]
    assert len(fake_modal.calls) == 1


def test_collect_new_preparation_preserves_reused_participant_evidence(
    settings, tmp_path, fake_modal
):
    settings.MEDIA_ROOT = tmp_path
    plan = NativeEvaluationPlan(
        config={
            "runtime": {"environment": "test"},
            "participants": [
                {"key": "baseline", "kind": "trained", "job": "retained-job"},
                {"key": "candidate", "kind": "trained", "job": "new-job"},
            ],
            "reuse": {"baseline": {"evaluation": "previous"}},
        }
    )
    directory = native_evaluation.directory(plan, "final")
    directory.mkdir(parents=True)
    retained = directory / "baseline.failures.jsonl"
    retained.write_bytes(b"retained evidence\n")
    failures = b'{"key":"4","error":"over context limit"}\n'
    fake_modal.files[f"/decision-evaluations/{plan.pk}-final/failures.jsonl"] = failures
    checksum = hashlib.sha256(failures).hexdigest()
    native_evaluation.collect(plan, "final_prepare", {"failures_sha256": checksum})
    assert (directory / "candidate.failures.jsonl").read_bytes() == failures
    assert retained.read_bytes() == b"retained evidence\n"


def test_preparation_cannot_silently_drop_the_benchmarked_prompt():
    plan = NativeEvaluationPlan(
        config={
            "participants": [
                {
                    "key": "prompt",
                    "kind": "foundation",
                    "model": "Qwen/Qwen3.5-0.8B",
                    "instructions": "Classify from the stated evidence.",
                }
            ]
        }
    )
    with pytest.raises(InputValidationError, match="prompt instructions"):
        native_evaluation.collect(plan, "final_prepare", {"instructions": ""})
