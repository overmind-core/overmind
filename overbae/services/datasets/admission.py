"""Which waiting import starts next: one per project, as many at once as there are processes."""

import uuid
from datetime import timedelta

from django.conf import settings
from django.db import connection, transaction
from django.db.models import Exists, F, OuterRef, Subquery
from django.utils import timezone

from overbae import jobs
from overbae.models import DatasetImport, Project
from overbae.services.datasets import imports

State = DatasetImport.State
# How long an admitted import may wait for a compute process before it is admitted again.
ADMITTED_SECONDS = 30 * 60
REPORTED = {
    State.QUEUED: "waiting",
    State.COMPLETE: "finished",
    State.BLOCKED: "failed",
}


def wake():
    from overbae.tasks.datasets import dispatch_landings  # The task runs this service.

    jobs.enqueue(dispatch_landings)


def waiting(run_id) -> bool:
    return DatasetImport.objects.filter(pk=run_id, state__in=DatasetImport.OPEN).exists()


def capacity():
    """One landing for each compute process that people's jobs may use."""
    processes = sum("compute-interactive" in queues for queues in settings.WORKER_COMPUTE)
    processes *= jobs.workers()
    return min(settings.DATASET_LANDING_MAX_IN_FLIGHT, processes)


def dispatch():
    from overbae.tasks.datasets import land  # The task runs this service.

    now = timezone.now()
    active = DatasetImport.objects.filter(state__in=DatasetImport.ACTIVE)
    queued = DatasetImport.objects.filter(state=State.QUEUED).order_by("queued_at", "id")
    of_project = {"project_id": OuterRef("pk")}
    last = DatasetImport.objects.filter(**of_project, admitted_at__isnull=False)
    projects = (
        Project.objects.filter(
            ~Exists(active.filter(**of_project)),
            pk__in=queued.order_by().values("project_id"),
        )
        .annotate(
            last_admitted=Subquery(last.order_by("-admitted_at").values("admitted_at")[:1]),
            first_waiting=Subquery(queued.filter(**of_project).values("queued_at")[:1]),
        )
        .order_by(F("last_admitted").asc(nulls_first=True), "first_waiting", "pk")
    )
    admitted = 0
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [0x4F4D4C414E44])
        for project in projects[: max(0, capacity() - active.count())]:
            run_id = queued.filter(project=project).values_list("pk", flat=True).first()
            owner = uuid.uuid4()
            # A cancellation may have taken it since.
            if DatasetImport.objects.filter(pk=run_id, state=State.QUEUED).update(
                state=State.ADMITTED,
                owner=owner,
                admitted_at=now,
                lease_until=now + timedelta(seconds=ADMITTED_SECONDS),
                updated_at=now,
            ):
                jobs.enqueue(land, run_id, owner)
                admitted += 1
    return {"admitted": admitted}


def reconcile():
    now = timezone.now()
    DatasetImport.objects.filter(state=State.ADMITTED, lease_until__lt=now).update(
        state=State.QUEUED, owner=None, lease_until=None, updated_at=now
    )
    imports.recover()
    DatasetImport.objects.filter(state=State.QUEUED).exclude(dataset__state="landing").update(
        state=State.CANCELLED, finished_at=now, updated_at=now
    )
    return dispatch()


def status(dataset):
    task_id = dataset.operation.get("task_id")
    if not task_id:
        return None
    run = DatasetImport.objects.filter(dataset=dataset, pk=task_id).first()
    if run is None:
        return None
    return {
        "id": str(run.pk),
        "state": REPORTED.get(run.state, run.state),
        "queued_at": run.queued_at.isoformat(),
        "admitted_at": run.admitted_at.isoformat() if run.admitted_at else None,
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        "queue_seconds": (run.started_at - run.queued_at).total_seconds()
        if run.started_at
        else None,
        "per_project_limit": 1,
        "failure_code": run.failure_code or None,
        "error": run.error or None,
    }
