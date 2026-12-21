import logging

from procrastinate import RetryStrategy

from overbae.jobs import task
from overbae.models import Dataset, DatasetContext

logger = logging.getLogger(__name__)


@task(
    "background", once=True, retry=RetryStrategy(max_attempts=2, wait=30), about="Dataset.project"
)
def refresh_dataset_context(dataset_id):
    """The API keeps serving the stale context until this lands."""
    # Lazy: overbae.tasks imports this module through the recommendation services.
    from overbae.services.datasets.profiler import extract_and_save

    dataset = Dataset.objects.filter(pk=dataset_id).first()
    if dataset is None:
        logger.warning("refresh_dataset_context: dataset %s not found", dataset_id)
        return
    contexts = DatasetContext.objects.filter(dataset=dataset)
    try:
        extract_and_save(dataset)
    except Exception as exc:
        contexts.update(refresh_error=f"Context refresh failed: {exc}"[:1000])
        raise
    contexts.exclude(refresh_error="").update(refresh_error="")
