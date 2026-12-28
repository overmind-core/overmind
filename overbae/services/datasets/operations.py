from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from overbae.core.errors import DatasetError
from overbae.models import Dataset, DatasetImport
from overbae.services.activity import update_task


def cancellation_requested(dataset_id):
    return Dataset.objects.filter(pk=dataset_id, operation__state="cancelled").exists()


def check_cancelled(dataset_id):
    from overbae.services.datasets import imports  # Imports record their end here.

    imports.check_current()
    if cancellation_requested(dataset_id):
        raise DatasetError("Source import was cancelled.", code="cancelled")


@transaction.atomic
def cancel(dataset_id, *, only_landing=False):
    imports = DatasetImport.objects.filter(Q(dataset_id=dataset_id) | Q(evaluation_id=dataset_id))
    members = {pk for pair in imports.values_list("dataset_id", "evaluation_id") for pk in pair}
    locked = {
        dataset.pk: dataset
        for dataset in Dataset.objects.select_for_update()
        .filter(pk__in=(members - {None}) | {dataset_id})
        .order_by("pk")
    }
    dataset = locked[dataset_id]
    if only_landing and dataset.state != Dataset.State.LANDING:
        return None
    now = timezone.now()
    running = imports.filter(state__in=DatasetImport.OPEN)
    siblings = {pk for pair in running.values_list("dataset_id", "evaluation_id") for pk in pair}
    running.update(
        state=DatasetImport.State.CANCELLED,
        owner=None,
        lease_until=None,
        finished_at=now,
        updated_at=now,
    )
    for sibling in (locked[pk] for pk in siblings - {None, dataset_id}):
        sibling.state = Dataset.State.ERROR
        sibling.error = "The paired source import was cancelled. Attach a source to retry."
        sibling.operation = {
            **sibling.operation,
            "state": "cancelled",
            "finished_at": now.isoformat(),
        }
        sibling.save(update_fields=["state", "error", "operation", "updated_at"])
    operation = {**dataset.operation, "state": "cancelled", "cancelled_at": now.isoformat()}
    Dataset.objects.filter(pk=dataset_id).update(
        operation=operation, state=Dataset.State.IDLE, error=""
    )
    update_task(dataset.project_id, "dataset_run", dataset_id, operation["state"])
    return operation


@transaction.atomic
def finished(dataset_id, *, task_id):
    dataset = Dataset.objects.select_for_update().get(pk=dataset_id)
    if dataset.operation.get("task_id") != task_id:
        return dataset.operation
    cancelled = dataset.operation.get("state") == "cancelled"
    operation = {
        **dataset.operation,
        "state": "cancelled"
        if cancelled
        else "failed"
        if dataset.state == Dataset.State.ERROR
        else "completed",
        "finished_at": timezone.now().isoformat(),
    }
    fields = {"operation": operation}
    if cancelled:
        fields.update(state=Dataset.State.IDLE, error="")
    Dataset.objects.filter(pk=dataset_id).update(**fields)

    update_task(dataset.project_id, "dataset_run", dataset_id, operation["state"])
    return operation
