from __future__ import annotations

import logging

from procrastinate import RetryStrategy

from overbae.core.errors import DatasetError
from overbae.jobs import DeadlineExceededError, task
from overbae.models import Dataset, DatasetPipelineRun, User
from overbae.services.billing_ledger import can_spend
from overbae.services.datasets import admission, heartbeat, imports
from overbae.services.workshop_agent import conversation

logger = logging.getLogger(__name__)


@task("control", recheck=120, about="DatasetImport.project")
def follow_landing(task_id):
    """Admit an import when its project's turn comes, and recover one that lost its worker."""
    admission.reconcile()
    return 60 if admission.waiting(task_id) else None


@task("control", alone=True)
def dispatch_landings():
    admission.reconcile()


@task("compute-interactive", deadline=55 * 60, about="DatasetImport.project")
def land(task_id, owner):
    """Read an import's source and publish its rows."""
    try:
        imports.execute(task_id, owner)
    finally:
        admission.wake()


@task(
    "control",
    alone=True,
    retry=RetryStrategy(max_attempts=5, wait=10),
    about="Dataset.project",
)
def prepare_landed(dataset_id, user_id):
    """Start the Workshop agent on a landed dataset whose creator asked for it."""
    dataset = Dataset.objects.select_related("project").filter(pk=dataset_id).first()
    user = User.objects.filter(pk=user_id).first()
    if dataset is None or user is None:
        return
    if not can_spend(dataset.project_id):
        logger.info("dataset %s was not prepared: its project has no credits", dataset_id)
        return
    try:
        conversation.prepare_landed(dataset, user)
    except DatasetError as exc:
        logger.warning("dataset %s was not prepared: %s", dataset_id, exc.detail)


@task("compute-batch", deadline=540, recheck=600, about="DatasetPipelineBinding.project")
def follow_binding(binding_id):
    from overbae.services.datasets import pipeline_bindings

    return pipeline_bindings.follow(binding_id)


@task("interactive", deadline=1500, recheck=60, about="DatasetPipelineRun.dataset__project")
def execute_pipeline(run_id):
    """Run a pipeline once its project has a free place, and follow it until it ends."""
    from overbae.services.datasets import pipeline_run, pipeline_runner, workbench

    runs = DatasetPipelineRun.objects.filter(pk=run_id, state__in=["queued", "running"])
    workbench.settle_lost(run_id)
    run = runs.select_related("dataset").first()
    if run is None:
        return None
    if run.state == "queued":
        beat = heartbeat.start(pipeline_runner.heartbeat, owner=f"pipeline {run.pk}")
        try:
            pipeline_run.execute(run_id, script_executor=pipeline_runner.execute_script)
        except DeadlineExceededError:
            workbench.fail(
                run_id,
                "The interactive task exceeded its 25 minute deadline. No output was published.",
                attempt=run.attempt,
            )
            raise
        finally:
            beat.set()
            if not runs.exists():
                workbench.wake_next(run.dataset.project_id)
    return 15 if runs.exists() else None
