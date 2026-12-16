import math
import time
import uuid

import modal
from django.db import transaction
from django.utils import timezone

from overbae.models import FinetuningJob, FinetuningJobEvent, Project
from overbae.services import operational_progress, training_release
from overbae.services.datasets import use


class SubmissionUnresolvedError(ValueError):
    pass


def record_measured_stage_progress(
    job,
    progress,
    *,
    stage,
    label,
    completed,
    total,
    unit,
    previous=None,
    measurement=None,
    reused_rows=None,
    committed_shards=None,
    emit_event=True,
):
    if (
        type(completed) not in (int, float)
        or not math.isfinite(completed)
        or completed < 0
        or type(total) not in (int, float)
        or not math.isfinite(total)
        or total <= 0
        or not unit
    ):
        return False
    previous = previous or {}
    details = {
        key: value
        for key, value in (("reused_rows", reused_rows), ("committed_shards", committed_shards))
        if type(value) is int and value >= 0
    }
    if (
        previous.get("stage") == stage
        and previous.get("completed") == completed
        and previous.get("total") == total
        and previous.get("unit") == unit
        and all(previous.get(key) == value for key, value in details.items())
    ):
        return False
    count = f"{completed:,} / {total:,} {unit}"
    if "committed_shards" in details:
        count += f" · {details['committed_shards']:,} shards committed"
    if "reused_rows" in details:
        count += f" · {details['reused_rows']:,} rows reused"
    entry = {
        "ts": int(time.time() * 1000),
        "kind": "progress",
        "stage": stage,
        "message": f"{label} · {count}",
    }
    activity = list(progress.get("activity") or [])
    if activity and activity[-1].get("kind") == "progress" and activity[-1].get("stage") == stage:
        activity[-1] = entry
    else:
        activity.append(entry)
    progress["activity"] = activity[-50:]
    if emit_event:
        data = {"stage": stage, "completed": completed, "total": total, "unit": unit, **details}
        if measurement:
            data["measurement"] = measurement
        FinetuningJobEvent.objects.create(
            job=job,
            event_type=FinetuningJobEvent.EventType.PROGRESS,
            message=entry["message"],
            data=data,
        )
    return True


@transaction.atomic
def claim(job):
    locked = FinetuningJob.objects.select_for_update().get(pk=job.pk)
    if locked.remote_job_id or locked.provider_submission:
        raise SubmissionUnresolvedError(
            "A provider submission already exists. Reconcile its receipt before any retry."
        )
    intent = {
        "state": "submitting",
        "attempt": uuid.uuid4().hex,
        "intent_at": timezone.now().isoformat(),
        "job": str(job.pk),
    }
    FinetuningJob.objects.filter(pk=job.pk).update(provider_submission=intent)
    job.provider_submission = intent
    return intent


@transaction.atomic
def release_before_dispatch(job):
    locked = FinetuningJob.objects.select_for_update().get(pk=job.pk)
    intent = locked.provider_submission or {}
    if (
        not intent.get("attempt")
        or intent.get("attempt") != (job.provider_submission or {}).get("attempt")
        or intent.get("run_id")
        or intent.get("dispatch_at")
        or locked.remote_job_id
    ):
        return False
    FinetuningJob.objects.filter(pk=job.pk).update(provider_submission={})
    job.provider_submission = {}
    return True


@transaction.atomic
def record_preparation_stage(job, stage, message, *, completed=None, total=None, unit=None):
    locked = FinetuningJob.objects.select_for_update().get(pk=job.pk)
    if (
        locked.status != FinetuningJob.Status.PREPARING
        or locked.provider_submission
        or locked.remote_job_id
    ):
        raise SubmissionUnresolvedError("The job is no longer preparing local training data.")
    progress = dict(locked.progress or {})
    previous = {"stage": progress.get("stage"), **(progress.get("diagnostics") or {})}
    activity = list(progress.get("activity") or [])
    if progress.get("stage") != stage:
        activity.append({"ts": int(time.time() * 1000), "kind": "stage", "message": message})
    diagnostics = {}
    if completed is not None:
        diagnostics["completed"] = completed
    if total is not None:
        diagnostics["total"] = total
    if unit is not None:
        diagnostics["unit"] = unit
    progress.update(
        phase="preparing", stage=stage, diagnostics=diagnostics, activity=activity[-50:]
    )
    record_measured_stage_progress(
        job,
        progress,
        stage=stage,
        label=message,
        completed=completed,
        total=total,
        unit=unit,
        previous=previous,
    )
    FinetuningJob.objects.filter(pk=job.pk).update(progress=progress)
    job.progress = progress


@transaction.atomic
def record_pre_dispatch_stage(job, stage, message, *, diagnostics=None, expected_stage=None):
    locked = FinetuningJob.objects.select_for_update().get(pk=job.pk)
    intent = locked.provider_submission or {}
    if (
        intent.get("state") != "submitting"
        or not intent.get("attempt")
        or intent.get("attempt") != (job.provider_submission or {}).get("attempt")
        or intent.get("dispatch_at")
        or locked.status in {"cancelled", "failed", "succeeded"}
        or locked.remote_job_id
    ):
        raise SubmissionUnresolvedError("The staging task no longer owns this submission.")
    progress = dict(locked.progress or {})
    if expected_stage and progress.get("stage") != expected_stage:
        return
    previous = progress.get("diagnostics") or {}
    detail = dict(diagnostics or {})
    now = detail.get("source_at", time.time())
    if progress.get("stage") == stage and now < previous.get("source_at", 0):
        return
    changed_stage = progress.get("stage") != stage or previous.get("stage") != detail.get("stage")
    advanced = changed_stage or (detail.get("completed") or 0) > (previous.get("completed") or 0)
    detail.update(
        source_at=now,
        stage_started_at=now if changed_stage else previous.get("stage_started_at", now),
        last_progress_at=now if advanced else previous.get("last_progress_at", now),
    )
    activity = list(progress.get("activity") or [])
    if changed_stage:
        activity.append({"ts": int(now * 1000), "kind": "stage", "message": message})
    progress.update(
        phase="preparing",
        stage=stage,
        diagnostics=detail,
        activity=activity[-50:],
    )
    if detail.get("measurement") == "provider_acknowledged_files":
        completed, total, unit = detail.get("files_completed"), detail.get("files_total"), "files"
        prior = {
            "stage": previous.get("stage") or progress.get("stage"),
            "completed": previous.get("files_completed"),
            "total": previous.get("files_total"),
            "unit": "files",
        }
    else:
        completed, total, unit = detail.get("completed"), detail.get("total"), detail.get("unit")
        prior = {"stage": previous.get("stage") or progress.get("stage"), **previous}
    record_measured_stage_progress(
        job,
        progress,
        stage=detail.get("stage") or stage,
        label=message,
        completed=completed,
        total=total,
        unit=unit,
        previous=prior,
        measurement=detail.get("measurement"),
    )
    FinetuningJob.objects.filter(pk=job.pk).update(progress=progress)
    job.progress = progress
    operational_progress.training(job)


@transaction.atomic
def restage(job):
    """Called only after the reconciler confirms the staging task is absent."""
    locked = FinetuningJob.objects.select_for_update().get(pk=job.pk)
    intent = locked.provider_submission
    if (
        locked.provider != "modal"
        or locked.status not in {"preparing", "submission_unknown"}
        or locked.remote_job_id
        or not intent
        or intent.get("state") not in {"submitting", "unknown"}
        or intent.get("run_id")
        or intent.get("dispatch_at")
        or locked.celery_task_id != job.celery_task_id
        or intent != job.provider_submission
    ):
        return False
    progress = locked.progress or {}
    recovered = {
        "task_id": locked.celery_task_id,
        "submission": intent,
        "recovered_at": timezone.now().isoformat(),
        "reason": "Staging task exited before GPU dispatch",
    }
    FinetuningJob.objects.filter(pk=job.pk).update(
        status="queued",
        provider_submission={},
        celery_task_id="",
        error_message="",
        progress={
            **progress,
            "submission_recoveries": [*progress.get("submission_recoveries", []), recovered],
        },
        updated_at=timezone.now(),
    )
    job.refresh_from_db()
    return True


@transaction.atomic
def unknown(job, error):
    locked = FinetuningJob.objects.select_for_update().get(pk=job.pk)
    if locked.remote_job_id or locked.provider_submission.get("attempt") != (
        job.provider_submission or {}
    ).get("attempt"):
        return
    FinetuningJob.objects.filter(pk=job.pk).update(
        status=locked.status if locked.is_terminal else "submission_unknown",
        provider_submission={
            **locked.provider_submission,
            "state": "unknown",
            "error_type": type(error).__name__,
        },
        error_message="Provider submission acknowledgement is unresolved. Reconcile the existing call; do not submit another job.",
    )


@transaction.atomic
def acknowledge(job, remote_id):
    locked = FinetuningJob.objects.select_for_update().get(pk=job.pk)
    if locked.remote_job_id and locked.remote_job_id != remote_id:
        raise ValueError("This job already belongs to a different provider call.")
    FinetuningJob.objects.filter(pk=job.pk).update(
        remote_job_id=remote_id,
        provider_submission={
            **{
                key: value
                for key, value in locked.provider_submission.items()
                if key != "cancellation"
            },
            "state": "acknowledged",
            "remote_id": remote_id,
            "acknowledged_at": timezone.now().isoformat(),
        },
    )
    if locked.status == "cancelled":
        # Cancellation imports submission recovery; defer this boundary until acknowledgement is durable.
        from overbae.services.training_cancellation import cancel

        transaction.on_commit(lambda: cancel(FinetuningJob.objects.get(pk=job.pk)))


def reconcile(job, remote_id):
    # The runner imports submission ownership when dispatching.
    from overbae.services.finetuning_runner import get_runner

    if (
        job.provider != "modal"
        or not remote_id.startswith(f"ft-{job.id}-")
        or ":fc-" not in remote_id
    ):
        raise ValueError("Supply the saved Modal call for this exact training job.")
    snapshot = get_runner("modal", job=job).poll(remote_id)
    if snapshot.state not in {"running", "succeeded", "failed", "cancelled"}:
        raise ValueError("The provider has not confirmed this call.")
    if (snapshot.raw or {}).get("meta", {}).get("call_id") != remote_id.split(":", 1)[1]:
        raise ValueError("The provider call does not belong to the saved training attempt.")
    acknowledge(job, remote_id)
    FinetuningJob.objects.filter(pk=job.pk, status="submission_unknown").update(
        status="running", error_message=""
    )
    job.refresh_from_db()
    return job


@transaction.atomic
def dispatching(job, run_id):
    from overbae.services.platform_operations import (
        training,
    )  # Training admission uses the submission service.

    Project.objects.lock(job.project_id)
    locked = (
        FinetuningJob.objects.select_for_update(of=("self",))
        .select_related("cell__dataset", "validation_cell__dataset")
        .get(pk=job.pk)
    )
    training.require_submission_authority(locked)
    if locked.status in {"cancelled", "failed", "succeeded"}:
        raise SubmissionUnresolvedError("The training job no longer permits provider dispatch.")
    if locked.cell_id:
        use.require_training_partition(locked.cell)
    if locked.validation_cell_id:
        use.require_training_partition(locked.validation_cell, development=True)
    if (
        locked.provider_submission.get("state") != "submitting"
        or not job.provider_submission.get("attempt")
        or locked.provider_submission.get("attempt") != job.provider_submission["attempt"]
    ):
        raise SubmissionUnresolvedError("The submission is not owned by this task.")
    FinetuningJob.objects.filter(pk=job.pk).update(
        provider_submission={
            **locked.provider_submission,
            "run_id": run_id,
            "dispatch_at": timezone.now().isoformat(),
        }
    )


def recover(job):
    run_id = job.provider_submission.get("run_id")
    if not run_id or job.remote_job_id:
        return job
    release = training_release.for_job(job)
    snapshot = modal.Function.from_name(
        release["app"], "get_progress", environment_name=release["environment"]
    ).remote(run_id)
    call_id = (snapshot.get("meta") or {}).get("call_id")
    if call_id and snapshot.get("run_id") == run_id:
        return reconcile(job, f"{run_id}:{call_id}")
    return job
