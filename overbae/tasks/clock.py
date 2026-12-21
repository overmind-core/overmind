"""The jobs that start because time passed. Everything else starts in the commit that asks
for it."""

import logging

from overbae import jobs
from overbae.services import activity, container_meter, provider_check, workspaces
from overbae.services.datasets import ocr_cache
from overbae.services.workspaces import idle as idle_workspaces
from overbae.tasks import cleanup_modal, cleanup_tmp, connector_sync, guest_cleanup, queue_metrics

logger = logging.getLogger(__name__)


def _each(*steps, every=None):
    """One step's failure does not stop the others. A step that runs again within minutes
    is reported once it keeps failing."""
    for step in steps:
        try:
            step()
        except Exception:
            level = logging.ERROR
            if every:
                level = jobs.failure_level(f"clock:{step.__name__}", every)
            logger.log(level, "Scheduled step %s failed", step.__name__, exc_info=True)
        else:
            if every:
                jobs.recovered(f"clock:{step.__name__}")


@jobs.task("control", cron="* * * * *")
def jobs_tick(timestamp):
    _each(jobs.run_lost_again, queue_metrics.publish, every=60)


@jobs.task("background", cron="* * * * *")
def meter_usage(timestamp):
    """Charge the Modal containers and workspaces that did customers' work."""
    _each(container_meter.collect, workspaces.provider().bill, every=60)


@jobs.task("background", cron="* * * * *")
def note_first_traces(timestamp):
    _each(activity.record_first_traces, every=60)


@jobs.task("background", cron="17 3 * * *")
def retention(timestamp):
    _each(
        jobs.forget_finished,
        cleanup_tmp.cleanup_data_tmp,
        cleanup_tmp.cleanup_uploads,
        connector_sync.sweep_abandoned_drafts,
        ocr_cache.prune,
        guest_cleanup.sweep_guest_workspaces,
    )


@jobs.task("background", cron="41 3 * * *")
def reconcile_providers(timestamp):
    """Compare our records with what Modal and OpenRouter hold and bill."""
    _each(
        cleanup_modal.prune_modal_sft_volume,
        idle_workspaces.sweep,
        provider_check.check,
    )
