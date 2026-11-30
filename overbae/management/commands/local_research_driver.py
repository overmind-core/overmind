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
from django.db.models import CharField, Q
from django.db.models.fields.json import KT
from django.db.models.functions import Cast
from django.utils import timezone

from overbae.models import (
    ExperimentExecution,
    FinetuningJob,
    NativeEvaluationPlan,
    ResearchAssignment,
    ResearchExperiment,
    TrainingCampaign,
    TrainingPreparation,
)
from overbae.services import (
    native_evaluation,
    research_agent,
    research_effects,
    research_qualification,
    research_tools,
    research_triggers,
    research_wakes,
    training_campaigns,
)
from overbae.services.datasets import workbench
from overbae.services.deployment import due_deployments
from overbae.tasks.datasets import check_pipeline_runtime
from overbae.tasks.finetuning import run_finetuning, settle_training_publication
from overbae.tasks.finetuning_reconciler import reconcile_job
from overbae.tasks.model_deployment import advance_model_deployment
from overbae.tasks.native_evaluation import advance_plan
from overbae.tasks.research import advance, advance_flow, qualify
from overbae.tasks.training_campaigns import advance as advance_campaign
from overbae.tasks.training_preparation import inspect_preparation


class DeliveryQueue:
    def __init__(self):
        self.pending = set()
        self.outstanding = {}
        self.active_task_ids = None
        self.inventory_checked_at = 0.0
        self.inventory_observed_at = 0.0

    def update_inventory(self, active_task_ids, *, observed_at=None, observed_monotonic=None):
        self.active_task_ids = active_task_ids
        self.inventory_checked_at = (
            time.monotonic() if observed_monotonic is None else observed_monotonic
        )
        self.inventory_observed_at = time.time() if observed_at is None else observed_at

    def retry_after(self, task_name):
        return 30 if task_name in {advance_plan.name, qualify.name} else 300

    def worker_absent(self, task_id):
        return (
            self.active_task_ids is not None
            and task_id not in self.active_task_ids
            and 0 <= time.time() - self.inventory_observed_at < 60
            and 0 <= time.monotonic() - self.inventory_checked_at < 60
        )

    def reservation_pending(self, task_name, task_id, reserved_at):
        if reserved_at is None or time.time() - reserved_at < self.retry_after(task_name):
            return True
        # Temporal coalesces repeated wakes into the original agent workflow.
        if task_name == advance.name:
            return False
        return not (reserved_at < self.inventory_observed_at and self.worker_absent(task_id))

    def enqueue(self, task, *args, **kwargs):
        key = json.dumps([task.name, list(args), kwargs], sort_keys=True)
        previous = self.outstanding.get(key)
        if key in self.pending:
            return
        if previous and not previous[0].ready():
            result, submitted_at = previous
            retry = time.monotonic() - submitted_at >= self.retry_after(task.name) and (
                task.name == advance.name
                or submitted_at < self.inventory_checked_at
                and self.worker_absent(result.id)
            )
            if not retry:
                return
        self.outstanding[key] = (task.delay(*args, **kwargs), time.monotonic())
        self.pending.add(key)


def reconcile_training_job(job_id, *, active_task_ids=None):
    return reconcile_job(FinetuningJob.objects.get(pk=job_id), active_task_ids=active_task_ids)


def reconcile_publications(campaigns, enqueue):
    for execution_id in training_campaigns.pending_publications(campaigns).values_list(
        "pk", flat=True
    ):
        enqueue(settle_training_publication, str(execution_id))


def owned_evaluations(assignments):
    plans = research_effects.json_owned(
        NativeEvaluationPlan.objects.all(), assignments, "config__research__assignment"
    )
    campaigns = TrainingCampaign.objects.filter(research_assignment__in=assignments)
    return NativeEvaluationPlan.objects.filter(
        Q(pk__in=plans.values("pk")) | Q(pk__in=campaigns.values("evaluation_id"))
    )


def reconciliation_batch(eligible, after=None):
    campaigns = training_campaigns.reconcilable().filter(research_assignment__in=eligible)
    plans = owned_evaluations(eligible)
    pending_plans = plans.filter(
        Q(pk__in=native_evaluation.reconcilable(plans).values("pk"))
        | Q(pk__in=research_effects.pending_calls(plans).values("pk"))
    )
    plan_owners = pending_plans.annotate(
        assignment_reference=KT("config__research__assignment")
    ).values("assignment_reference")
    benchmark_owners = eligible.alias(assignment_reference=Cast("pk", CharField())).filter(
        assignment_reference__in=plan_owners
    )
    qualifications = research_qualification.pending_actions(eligible)
    active = (
        Q(state__in=["running", "stopping", "blocked"])
        | Q(campaigns__in=campaigns)
        | Q(pk__in=benchmark_owners.values("pk"))
        | Q(campaigns__evaluation__in=pending_plans)
        | Q(pk__in=qualifications.values("agent__assignment_id"))
    )
    history = eligible.exclude(active).order_by("pk")
    if after:
        history = history.filter(pk__gt=after)
    history = list(history[:10])
    cursor = history[-1].pk if len(history) == 10 else None
    return [*eligible.filter(active).distinct().order_by("created_at"), *history], cursor


def reconcile_agents(assignment, enqueue):
    for agent in assignment.agents.filter(state__in=["ready", "waiting"]).select_related(
        "assignment__project", "assignment__created_by"
    ):
        enqueue(advance, str(agent.pk), wake=research_agent.wake_needed(agent))


def reconcile_assignment(assignment, enqueue):
    research_agent.reconcile(assignment)
    assignment.refresh_from_db()
    if assignment.state == "running":
        reconcile_agents(assignment, enqueue)
    for receipt in research_qualification.pending_actions([assignment.pk]).select_related(
        "agent__assignment"
    ):
        research_qualification.reconcile(receipt)
        receipt.refresh_from_db()
        if receipt.state == "pending":
            enqueue(qualify, str(receipt.pk))
    owned = owned_evaluations(ResearchAssignment.objects.filter(pk=assignment.pk))
    for identifier in native_evaluation.reconcilable(owned).values_list("pk", flat=True):
        enqueue(advance_plan, str(identifier))


class Command(BaseCommand):
    help = "Reconcile scoped experiments on the isolated local Research broker."

    def handle(self, *args, **options):
        broker = redis.Redis.from_url(settings.CELERY_BROKER_URL)
        if not settings.CELERY_BROKER_URL.endswith("/14"):
            raise CommandError("The local Research driver requires its isolated Redis database 14.")
        if not os.environ.get("RESEARCH_LOCAL_CREATED_SINCE"):
            raise CommandError("Set RESEARCH_LOCAL_CREATED_SINCE before starting the local driver.")
        deliveries = DeliveryQueue()
        enqueue = deliveries.enqueue
        active_task_ids = None
        inventory_checked_at = 0.0
        observers = ThreadPoolExecutor(max_workers=4)
        observations = {}
        history_cursor = None

        def observe_job(job_id, task_ids):
            close_old_connections()
            try:
                return reconcile_training_job(job_id, active_task_ids=task_ids)
            finally:
                close_old_connections()

        def delivery_key(message):
            args, kwargs, _ = json.loads(base64.b64decode(message["body"]))
            return json.dumps([message["headers"]["task"], args, kwargs], sort_keys=True)

        def queued_deliveries():
            pending = set()
            for queue in ["interactive", "control", "batch", "io", "landing"]:
                for raw in reversed(broker.lrange(queue, 0, -1)):
                    key = delivery_key(json.loads(raw))
                    if key in pending:
                        broker.lrem(queue, 1, raw)
                    else:
                        pending.add(key)
            for tag, raw in broker.hgetall("unacked").items():
                message, _, _ = json.loads(raw)
                reserved = broker.zscore("unacked_index", tag)
                if deliveries.reservation_pending(
                    message["headers"]["task"], message["headers"]["id"], reserved
                ):
                    pending.add(delivery_key(message))
            return pending

        # Only new Experiment-owned work is driven. No copied schedule or unrelated job is eligible.
        runtime_checked_at = triggers_checked_at = 0.0
        selected = [
            value
            for value in os.environ.get("RESEARCH_LOCAL_EXPERIMENT_IDS", "").split(",")
            if value
        ]
        while True:
            try:
                if time.monotonic() - inventory_checked_at >= 30:
                    observation_started_at = time.time()
                    observation_started_monotonic = time.monotonic()
                    inspector = advance.app.control.inspect(timeout=2)
                    active, reserved, scheduled = (
                        inspector.active(),
                        inspector.reserved(),
                        inspector.scheduled(),
                    )
                    active_task_ids = None
                    if active and set(active) == set(reserved or {}) == set(scheduled or {}):
                        active_task_ids = {
                            item.get("request", item).get("id")
                            for response in (active, reserved, scheduled)
                            for tasks in response.values()
                            for item in tasks
                        }
                    inventory_checked_at = time.monotonic()
                    deliveries.update_inventory(
                        active_task_ids,
                        observed_at=observation_started_at,
                        observed_monotonic=observation_started_monotonic,
                    )
                eligible = ResearchAssignment.objects.filter(
                    Q(request_key__startswith="flow-research:")
                    | Q(
                        experiment_revision__experiment__created_at__gte=os.environ[
                            "RESEARCH_LOCAL_CREATED_SINCE"
                        ]
                    )
                    | Q(experiment_revision__experiment_id__in=selected)
                )
                deliveries.pending = queued_deliveries()
                research_wakes.deliver(assignments=eligible)
                for identifier in ExperimentExecution.objects.filter(
                    assignment__in=eligible, assignment__state="running"
                ).values_list("pk", flat=True):
                    enqueue(advance_flow, str(identifier))
                if time.monotonic() - runtime_checked_at >= 15:
                    check_pipeline_runtime()
                    runtime_checked_at = time.monotonic()
                runs, history_cursor = reconciliation_batch(eligible, history_cursor)
                for run in runs:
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
                        reconcile_assignment(run, enqueue)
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
                        campaigns = training_campaigns.reconcilable(run.campaigns.all())
                        reconcile_publications(campaigns, enqueue)
                        for campaign in campaigns:
                            enqueue(advance_campaign, str(campaign.pk))
                            for trial in campaign.trials.select_related("job"):
                                job = trial.job
                                if job.preparation_id and job.preparation.state in {
                                    "queued",
                                    "starting",
                                    "running",
                                }:
                                    enqueue(inspect_preparation, str(job.preparation_id))
                                observation = observations.get(str(job.pk))
                                if observation is None or observation.done():
                                    if observation is not None:
                                        if observation.exception():
                                            logging.error(
                                                "Training reconciliation failed for %s: %s",
                                                job.pk,
                                                observation.exception(),
                                            )
                                        elif observation.result() == "dispatch":
                                            enqueue(run_finetuning, job_id=str(job.pk))
                                    observations[str(job.pk)] = observers.submit(
                                        observe_job, str(job.pk), active_task_ids
                                    )
                        for identifier in (
                            due_deployments()
                            .filter(serving_runtime__lease__assignment=str(run.pk))
                            .values_list("pk", flat=True)
                        ):
                            enqueue(advance_model_deployment, deployment_id=str(identifier))
                    except Exception:
                        logging.exception("Experiment reconciliation failed for %s", run.pk)
                if time.monotonic() - triggers_checked_at >= 60:
                    triggers_checked_at = time.monotonic()
                    trigger_scope = ResearchExperiment.objects.filter(
                        Q(created_at__gte=os.environ["RESEARCH_LOCAL_CREATED_SINCE"])
                        | Q(pk__in=selected)
                    )
                    research_triggers.match_events(experiments=trigger_scope)
                    research_triggers.reconcile(experiments=trigger_scope)
            except Exception:
                logging.exception("Experiment-owned reconciliation failed")
            time.sleep(5)
