"""Observe live trains; re-enqueue submission only when the driving task is gone.
Beat: every 15 s."""

import logging

from celery import shared_task
from django.db.models import Q
from django.utils import timezone

from overbae.services import (
    operational_progress,
    training_cancellation,
    training_submission,
    training_transfer,
)
from overbae.tasks.utils.task_lock import acquire_task_lock, with_task_lock

logger = logging.getLogger(__name__)

_ACTIVE_STATUSES = {"queued", "preparing", "running", "submission_unknown"}


_RUN_TASK = "overbae.tasks.finetuning.run_finetuning"


def _resolve_lost_submission(job, inventory_known) -> bool:
    stale = (timezone.now() - job.updated_at).total_seconds() >= 120
    if job.status in {"preparing", "submission_unknown"} and inventory_known and stale:
        training_submission.restage(job)
    if job.status == "submission_unknown":
        try:
            training_submission.recover(job)
        except Exception:
            logger.exception("Provider submission reconciliation unavailable for %s", job.id)
        return False
    if job.status == "preparing" and not job.remote_job_id:
        if not inventory_known or not stale:
            return False
        if job.provider_submission:
            training_submission.unknown(job, RuntimeError("Submission task disappeared"))
            job.refresh_from_db()
            try:
                training_submission.recover(job)
            except Exception:
                logger.exception("Lost submission could not yet be reconciled for %s", job.id)
            return False
    return True


def _reconcile() -> dict:
    from overbae.celery import get_celery_app
    from overbae.models.finetuning import FinetuningJob
    from overbae.tasks.finetuning import observe_finetuning_job

    operational_progress.reconcile_training_terminals()
    for cancelled in (
        FinetuningJob.objects.filter(status="cancelled")
        .filter(
            Q(provider_submission__cancellation__cancellation_acknowledged__isnull=True)
            | Q(provider_submission__cancellation__cancellation_acknowledged=False)
        )
        .iterator()
    ):
        try:
            training_cancellation.cancel(cancelled)
        except Exception:
            logger.exception("Training cancellation remains unresolved for %s", cancelled.pk)
    celery_app = get_celery_app()
    inspect = celery_app.control.inspect(timeout=2)

    active_response, reserved_response, scheduled_response = (
        inspect.active(),
        inspect.reserved(),
        inspect.scheduled(),
    )
    inventory_known = (
        bool(active_response) and reserved_response is not None and scheduled_response is not None
    )
    active, reserved, scheduled = (
        active_response or {},
        reserved_response or {},
        scheduled_response or {},
    )
    running_task_ids: set[str] = set()
    for tasks in (*active.values(), *reserved.values(), *scheduled.values()):
        for t in tasks:
            req = t.get("request", t)  # scheduled entries nest under "request"
            running_task_ids.add(req.get("id"))

    orphaned_jobs = list(
        FinetuningJob.objects.filter(status__in=_ACTIVE_STATUSES).order_by("created_at")
    )
    kicked = 0
    observed = 0
    for job in orphaned_jobs:
        training_transfer.observe(job)
        if job.celery_task_id and job.celery_task_id in running_task_ids:
            continue
        if job.remote_job_id and job.status in {"running", "preparing", "queued"}:
            try:
                observe_finetuning_job(job)
            except Exception:
                logger.exception("Provider observation failed for %s", job.id)
            else:
                observed += 1
            continue
        # Inventory can miss a task it just dispatched; run_finetuning holds this lock while it
        # stages. Release it before enqueueing, or the new task finds it taken and exits.
        with acquire_task_lock(f"training_submission:{job.pk}", timeout=30) as idle:
            enqueue = idle and _resolve_lost_submission(job, inventory_known)
        if not enqueue:
            continue
        logger.info(
            "Reconciler: re-enqueuing %s for orphaned job %s (status=%s)",
            _RUN_TASK,
            job.id,
            job.status,
        )
        result = celery_app.send_task(_RUN_TASK, kwargs={"job_id": str(job.id)})
        job.celery_task_id = result.id
        job.save(update_fields=["celery_task_id"])
        kicked += 1

    return {"orphaned_found": len(orphaned_jobs), "kicked": kicked, "observed": observed}


@shared_task(name="overbae.tasks.finetuning_reconciler.reconcile_finetuning_jobs")
# Provider observation can outlive one tick; only a live collector renews its lease.
@with_task_lock(lock_name="finetuning_reconciler", timeout=30, renew=True)
def reconcile_finetuning_jobs() -> dict:
    return _reconcile()
