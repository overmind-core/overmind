import base64
import json
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor

import redis
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections
from django.db.models import Q
from django.utils import timezone

from overbae.models import (
    ExperimentExecution,
    FinetuningJob,
    ResearchAction,
    ResearchAssignment,
    TrainingPreparation,
)
from overbae.services import research_agent, research_tools, training_submission
from overbae.services.datasets import workbench
from overbae.services.deployment import due_deployments
from overbae.tasks.datasets import check_pipeline_runtime
from overbae.tasks.finetuning import observe_finetuning_job, run_finetuning
from overbae.tasks.model_deployment import advance_model_deployment
from overbae.tasks.native_evaluation import advance_plan
from overbae.tasks.research import advance, advance_flow, qualify
from overbae.tasks.training_campaigns import advance as advance_campaign
from overbae.tasks.training_preparation import inspect_preparation


class Command(BaseCommand):
    help = "Reconcile scoped experiments on the isolated local Research broker."

    def handle(self, *args, **options):
        broker = redis.Redis.from_url(settings.CELERY_BROKER_URL)
        if not settings.CELERY_BROKER_URL.endswith("/14"):
            raise CommandError("The local Research driver requires its isolated Redis database 14.")
        if not os.environ.get("RESEARCH_LOCAL_CREATED_SINCE"):
            raise CommandError("Set RESEARCH_LOCAL_CREATED_SINCE before starting the local driver.")
        outstanding = {}
        active_task_ids = None
        inventory_checked_at = 0.0
        observers = ThreadPoolExecutor(max_workers=4)
        observations = {}

        def observe_job(job_id):
            close_old_connections()
            try:
                return observe_finetuning_job(FinetuningJob.objects.get(pk=job_id))
            finally:
                close_old_connections()

        def delivery_key(message):
            args, kwargs, _ = json.loads(base64.b64decode(message["body"]))
            return json.dumps([message["headers"]["task"], args, kwargs], sort_keys=True)

        def queued_deliveries():
            deliveries = set()
            for queue in ["interactive", "control", "batch", "io", "landing"]:
                for raw in reversed(broker.lrange(queue, 0, -1)):
                    key = delivery_key(json.loads(raw))
                    if key in deliveries:
                        broker.lrem(queue, 1, raw)
                    else:
                        deliveries.add(key)
            for tag, raw in broker.hgetall("unacked").items():
                message, _, _ = json.loads(raw)
                reserved = broker.zscore("unacked_index", tag)
                if (
                    reserved is not None
                    and reserved < time.time() - 300
                    and (
                        message["headers"]["task"] == advance.name
                        or (
                            active_task_ids is not None
                            and message["headers"]["id"] not in active_task_ids
                        )
                    )
                ):
                    continue
                deliveries.add(delivery_key(message))
            return deliveries

        def enqueue(task, *args, **kwargs):
            key = json.dumps([task.name, list(args), kwargs], sort_keys=True)
            previous = outstanding.get(key)
            if key in pending or (
                previous
                and not previous[0].ready()
                and (task.name != advance.name or time.monotonic() - previous[1] < 300)
            ):
                return
            outstanding[key] = (task.delay(*args, **kwargs), time.monotonic())
            pending.add(key)

        # Only new Experiment-owned work is driven. No copied schedule or unrelated job is eligible.
        runtime_checked_at = 0.0
        while True:
            try:
                if time.monotonic() - inventory_checked_at >= 30:
                    inspector = advance.app.control.inspect(timeout=2)
                    active, reserved, scheduled = (
                        inspector.active(),
                        inspector.reserved(),
                        inspector.scheduled(),
                    )
                    active_task_ids = None
                    if active and reserved is not None and scheduled is not None:
                        active_task_ids = {
                            item.get("request", item).get("id")
                            for response in (active, reserved, scheduled)
                            for tasks in response.values()
                            for item in tasks
                        }
                    inventory_checked_at = time.monotonic()
                eligible = ResearchAssignment.objects.filter(
                    Q(request_key__startswith="flow-research:")
                    | Q(
                        experiment_revision__experiment__created_at__gte=os.environ[
                            "RESEARCH_LOCAL_CREATED_SINCE"
                        ]
                    )
                    | Q(
                        experiment_revision__experiment_id__in=[
                            value
                            for value in os.environ.get("RESEARCH_LOCAL_EXPERIMENT_IDS", "").split(
                                ","
                            )
                            if value
                        ]
                    )
                )
                pending = queued_deliveries()
                for identifier in ExperimentExecution.objects.filter(
                    assignment__in=eligible, assignment__state="running"
                ).values_list("pk", flat=True):
                    enqueue(advance_flow, str(identifier))
                if time.monotonic() - runtime_checked_at >= 15:
                    check_pipeline_runtime()
                    runtime_checked_at = time.monotonic()
                for run in eligible:
                    try:
                        owned_pipelines, _ = research_tools.owned_work(run)
                        expired_before = timezone.now()
                        for pipeline in owned_pipelines.filter(
                            state__in=["queued", "running"], lease_until__lt=expired_before
                        ):
                            workbench.fail(
                                pipeline.pk,
                                "Execution timed out. No output was published. Submit a new request key to retry.",
                                expired_before=expired_before,
                            )
                        research_agent.reconcile(run)
                        run.refresh_from_db()
                        if run.state == "running":
                            for agent in run.agents.filter(state__in=["ready", "waiting"]):
                                enqueue(advance, str(agent.pk))
                            for action in run.agents.model.objects.filter(
                                assignment=run
                            ).values_list("pk", flat=True):
                                for receipt in ResearchAction.objects.filter(
                                    agent_id=action, tool="qualification", state="pending"
                                ):
                                    enqueue(qualify, str(receipt.pk))
                        for preparation_id in run.campaigns.values_list(
                            "trials__job__preparation_id", flat=True
                        ).distinct():
                            if (
                                preparation_id
                                and TrainingPreparation.objects.filter(
                                    pk=preparation_id, state__in=["queued", "starting", "running"]
                                ).exists()
                            ):
                                enqueue(inspect_preparation, str(preparation_id))
                        for campaign in run.campaigns.filter(
                            state__in=["running", "selected", "evaluating", "stopping"]
                        ).select_related("evaluation"):
                            enqueue(advance_campaign, str(campaign.pk))
                            if campaign.evaluation_id and campaign.evaluation.state in {
                                "preparing",
                                "predicting",
                                "scoring",
                                "queued",
                                "running",
                            }:
                                enqueue(advance_plan, str(campaign.evaluation_id))
                            for trial in campaign.trials.select_related("job"):
                                job = trial.job
                                if job.preparation_id and job.preparation.state in {
                                    "queued",
                                    "starting",
                                    "running",
                                }:
                                    enqueue(inspect_preparation, str(job.preparation_id))
                                if (
                                    active_task_ids is not None
                                    and job.celery_task_id not in active_task_ids
                                    and (timezone.now() - job.updated_at).total_seconds() >= 120
                                ):
                                    training_submission.restage(job)
                                if (
                                    not job.remote_job_id
                                    and not job.provider_submission
                                    and job.status in {"queued", "preparing"}
                                ):
                                    enqueue(run_finetuning, job_id=str(job.pk))
                                if job.remote_job_id and job.status in {
                                    "queued",
                                    "preparing",
                                    "running",
                                }:
                                    observation = observations.get(str(job.pk))
                                    if observation is None or observation.done():
                                        if observation is not None and observation.exception():
                                            logging.error(
                                                "Provider observation failed for %s: %s",
                                                job.pk,
                                                observation.exception(),
                                            )
                                        observations[str(job.pk)] = observers.submit(
                                            observe_job, str(job.pk)
                                        )
                        for identifier in (
                            due_deployments()
                            .filter(serving_runtime__lease__assignment=str(run.pk))
                            .values_list("pk", flat=True)
                        ):
                            enqueue(advance_model_deployment, deployment_id=str(identifier))
                    except Exception:
                        logging.exception("Experiment reconciliation failed for %s", run.pk)
            except Exception:
                logging.exception("Experiment-owned reconciliation failed")
            time.sleep(5)
