"""Observe live trains; re-enqueue submission only when the driving task is gone.
Beat: every 15 s."""

import logging

from celery import shared_task
from django.utils import timezone

from overbae.services import (
    operational_progress,
    training_provider,
    training_submission,
    training_transfer,
)
from overbae.tasks.utils.task_lock import acquire_task_lock, with_task_lock

logger = logging.getLogger(__name__)

_ACTIVE_STATUSES = {"queued", "preparing", "running", "submission_unknown"}


_RUN_TASK = "overbae.tasks.finetuning.run_finetuning"


def reconcile_job(job, *, active_task_ids=None, inventory_known=None):
    from overbae.tasks.finetuning import observe_finetuning_job

    if inventory_known is None:
        inventory_known = active_task_ids is not None
    training_transfer.observe(job)
    job.refresh_from_db()
    if job.status not in _ACTIVE_STATUSES:
        return "settled"
    if active_task_ids is not None and job.celery_task_id in active_task_ids:
        return "driving"
    stale = (timezone.now() - job.updated_at).total_seconds() >= 120
    restaged = False
    if job.status in {"preparing", "submission_unknown"} and inventory_known and stale:
        # Worker inventory can miss a newly dispatched task or retain its previous ID.
        # The submission driver renews this lease throughout local and provider staging.
        with acquire_task_lock(f"training_submission:{job.pk}", timeout=30, renew=True) as acquired:
            if not acquired:
                return "driving"
            restaged = training_submission.restage(job)
    if job.status == "submission_unknown":
        training_submission.recover(job)
        job.refresh_from_db()
    elif job.status == "preparing" and not job.remote_job_id and job.provider_submission:
        if not inventory_known or not stale:
            return "waiting"
        training_submission.unknown(job, RuntimeError("Submission task disappeared"))
        job.refresh_from_db()
        training_submission.recover(job)
        job.refresh_from_db()
    if job.status == "submission_unknown":
        return "submission_unknown"
    if job.remote_job_id and job.status in {"running", "preparing", "queued"}:
        observe_finetuning_job(job)
        return "observed"
    if not restaged and not stale:
        return "waiting"
    if job.status == "preparing" and not inventory_known:
        return "waiting"
    return "dispatch"


def _reconcile() -> dict:
    from overbae.celery import get_celery_app
    from overbae.models.finetuning import FinetuningJob
    from overbae.tasks.finetuning import settle_training_publication

    for execution_id in (
        training_provider.pending_publications().values_list("pk", flat=True).iterator()
    ):
        settle_training_publication.delay(str(execution_id))
    operational_progress.reconcile_training_terminals()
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
        try:
            outcome = reconcile_job(
                job, active_task_ids=running_task_ids, inventory_known=inventory_known
            )
        except Exception:
            logger.exception("Training reconciliation failed for %s", job.pk)
            continue
        if outcome == "dispatch":
            logger.info(
                "Reconciler: re-enqueuing %s for orphaned job %s (status=%s)",
                _RUN_TASK,
                job.pk,
                job.status,
            )
            result = celery_app.send_task(_RUN_TASK, kwargs={"job_id": str(job.pk)})
            job.celery_task_id = result.id
            job.save(update_fields=["celery_task_id"])
            kicked += 1
        observed += outcome == "observed"

    return {"orphaned_found": len(orphaned_jobs), "kicked": kicked, "observed": observed}


@shared_task(name="overbae.tasks.finetuning_reconciler.reconcile_finetuning_jobs")
# Provider observation can outlive one tick; only a live collector renews its lease.
@with_task_lock(lock_name="finetuning_reconciler", timeout=30, renew=True)
def reconcile_finetuning_jobs() -> dict:
    return _reconcile()
