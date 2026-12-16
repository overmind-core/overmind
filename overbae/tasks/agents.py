from celery import shared_task
from django.utils import timezone

from overbae.tasks.utils.task_lock import with_task_lock


@shared_task(bind=True, acks_late=True, max_retries=None)
def dispatch(self, native_action=None):
    # Celery registers tasks while the native workflow compiler is still importing.
    from overbae.services.agents import delivery
    from overbae.services.platform_operations import lifecycle

    if native_action is not None:
        if busy_until := lifecycle.reconcile(native_action):
            raise self.retry(
                countdown=max(1, min(5, (busy_until - timezone.now()).total_seconds()))
            )
    else:
        delivery.deliver()


@shared_task(acks_late=True)
@with_task_lock("agent_trigger_scan", timeout=60, renew=True)
def scan():
    # Binding readiness imports the same compiler during Celery registration.
    from overbae.services.agents import delivery, reconciliation, triggers
    from overbae.services.platform_operations import lifecycle

    try:
        triggers.tick()
        lifecycle.reconcile_due()
        reconciliation.reconcile_due()
    finally:
        delivery.deliver()


@shared_task(acks_late=True)
@with_task_lock("agent_trace_export", timeout=120, renew=True)
def export_traces():
    from overbae.services.agents import tracing  # The collector imports settings during startup.

    tracing.drain()
