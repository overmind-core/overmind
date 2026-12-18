import logging

from django.db import models, transaction
from django.utils import timezone

from overbae.celery import app as celery_app
from overbae.models import DeployedModel, FinetuningJob, FinetuningJobEvent, Project
from overbae.services import (
    deployment,
    training_monitoring,
    training_preparation,
    training_submission,
)
from overbae.services.activity import asset, record, update_task
from overbae.services.agents import tasks as agent_tasks
from overbae.services.finetuning_eval import cancel_related_evals
from overbae.services.finetuning_runner import get_runner

logger = logging.getLogger(__name__)


def cancel(job):
    with transaction.atomic():
        Project.objects.lock(job.project_id)
        current = FinetuningJob.objects.select_for_update().get(pk=job.pk)
        if current.is_terminal and current.status != "cancelled":
            job.refresh_from_db()
            return job
        FinetuningJob.objects.filter(pk=job.pk).exclude(status="cancelled").update(
            status=FinetuningJob.Status.CANCELLED,
            completed_at=timezone.now(),
        )

        update_task(current.project_id, "finetune_job", current.pk, "cancelled")
        assets = [asset("dataset", current.dataset_id, current.dataset.name)]
        if current.capability_id:
            assets.append(asset("capability", current.capability_id, current.capability.name))
        record(
            key=f"cancel-training:{current.pk}",
            project_id=current.project_id,
            kind="task_cancelled",
            action="Requested training cancellation",
            status="cancelled",
            task_kind="finetune_job",
            task_id=current.pk,
            assets=assets,
        )
    remote_error = ""
    metadata_error = None
    acknowledged = None
    if not current.remote_job_id and current.provider_submission.get("run_id"):
        try:
            training_submission.recover(current)
        except Exception as exc:
            remote_error = str(exc)
            logger.warning("Cancelled training submission is unresolved for %s: %s", job.pk, exc)
    if current.remote_job_id:
        try:
            runner = get_runner(current.provider, job=current)
            metadata_error = runner.cancel(current.remote_job_id)
            acknowledged = True
        except Exception as exc:
            acknowledged = False
            remote_error = str(exc)
            logger.warning("Training cancellation not acknowledged for %s: %s", job.pk, exc)
    elif not current.provider_submission.get("dispatch_at") and not current.provider_submission.get(
        "run_id"
    ):
        acknowledged = True
    if current.celery_task_id:
        try:
            celery_app.control.revoke(current.celery_task_id, terminate=True)
        except Exception:
            logger.exception("Training task revoke failed for %s", job.pk)
    if remote_error:
        FinetuningJob.objects.filter(pk=job.pk).update(
            error_message=f"Cancelled (remote cancel warning: {remote_error})"
        )
    job.refresh_from_db()
    training_preparation.cancel_for_job(job)
    deployment.stop_for_cancelled_job(job.pk)
    training_monitoring.interrupt(job, reason="cancelled")
    if job.remote_job_id:
        # Import after service initialization: the task imports the shared training lifecycle.
        from overbae.tasks.finetuning import collect_training_evidence

        try:
            collect_training_evidence.apply_async(kwargs={"job_id": str(job.pk)}, countdown=30)
        except Exception:
            logger.exception("Failed to enqueue retained evidence collection for %s", job.pk)
    try:
        cancel_related_evals(job)
    except Exception:
        logger.exception("Failed cancelling related evaluations for %s", job.pk)
    preparation_stopped = True
    if job.preparation_id:
        prep = job.preparation
        preparation_stopped = (
            training_preparation.has_authorized_consumers(prep, exclude_job=job)
            or not prep.remote_id
            and not prep.report.get("submitting")
        )
    deployment_stopped = (
        not DeployedModel.objects.filter(finetuning_job=job)
        .filter(
            models.Q(deployment_dispatching=True)
            | models.Q(deployment_cancel_pending=True)
            | ~models.Q(deployment_call_id="")
            & ~models.Q(status__in=["deleted", "failed", "cancelled"])
        )
        .exists()
    )
    data = {
        "status": "cancelled",
        "remote_acknowledged": acknowledged,
        "preparation_stopped": preparation_stopped,
        "deployment_stopped": deployment_stopped,
        "cancellation_acknowledged": acknowledged is True
        and preparation_stopped
        and deployment_stopped,
        "provider_call_id": current.remote_job_id or None,
        **({"remote_error": remote_error} if remote_error else {}),
        **({"metadata_error": metadata_error} if metadata_error else {}),
    }
    previous = (
        job.events.filter(data__has_key="cancellation_acknowledged").order_by("created_at").last()
    )
    if previous is None or previous.data != data:
        FinetuningJobEvent.objects.create(
            job=job,
            event_type="status_change",
            message="Cancelled by user",
            data=data,
        )
    with transaction.atomic():
        current = FinetuningJob.objects.select_for_update().get(pk=job.pk)
        if (current.remote_job_id or None) == data["provider_call_id"]:
            current.provider_submission = {
                **current.provider_submission,
                "cancellation": data,
            }
            current.save(update_fields=["provider_submission"])
            agent_tasks.wake_for_request(current)
    return job
