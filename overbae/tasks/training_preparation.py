from celery import shared_task
from django.db.models import Q

from overbae.models import TrainingPreparation
from overbae.services import operational_progress
from overbae.services.training_preparation import advance, sync_setup_jobs


@shared_task
def reconcile():
    live = Q(state__in=["queued", "starting", "running"])
    unstopped = Q(state="cancelled") & ~Q(remote_id="")
    for preparation in TrainingPreparation.objects.filter(live | unstopped).values_list(
        "id", flat=True
    )[:100]:
        inspect_preparation.delay(str(preparation))


@shared_task(acks_late=True)
def inspect_preparation(preparation_id):
    try:
        advance(preparation_id)
    finally:
        prep = (
            TrainingPreparation.objects.select_related("cell__dataset")
            .filter(pk=preparation_id)
            .first()
        )
        if prep:
            sync_setup_jobs(prep)
            operational_progress.preparation(prep)
