from celery import shared_task


@shared_task(name="overbae.tasks.experiments.advance_run")
def advance_run(run_id):
    # Lazy: stages reach the MCP catalog, which imports the serializers that import tasks.
    from overbae.services.experiments import runs

    runs.advance(run_id)


@shared_task(name="overbae.tasks.experiments.reconcile")
def reconcile():
    """Advance every run whose last advance is older than the polling interval: running
    stages are read again, and a run whose task was lost moves on."""
    from overbae.services.experiments import runs

    due = runs.due()
    for run_id in due:
        advance_run.delay(run_id)
    return {"advanced": len(due)}


@shared_task(name="overbae.tasks.experiments.fire_triggers")
def fire_triggers():
    from overbae.services.experiments import triggers

    return {"sent": triggers.fire_due()}
