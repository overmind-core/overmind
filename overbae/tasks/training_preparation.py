from overbae.jobs import task
from overbae.models import TrainingPreparation
from overbae.services import operational_progress
from overbae.services.training_preparation import advance, next_look, sync_setup_jobs


@task("background", recheck=60, about="TrainingPreparation.cell__dataset__project")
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
    return next_look(preparation_id)
