from django.core.management.base import BaseCommand
from django.db import connection
from django.db.models import Q

from overbae import models
from overbae.jobs import enqueue, pending
from overbae.models.slack import SlackDelivery
from overbae.services import (
    deployment,
    inference_requests,
    model_activation,
    research_qualification,
    training_experiments,
)
from overbae.tasks import (
    connector_sync,
    data_exploration,
    data_partitions,
    datasets,
    decision_performance,
    finetuning,
    innermind,
    model_deployment,
    native_evaluation,
    research,
    slack,
    training_agent,
    training_campaigns,
    training_preparation,
)
from overbae.tasks import inference_requests as inference_tasks
from overbae.tasks import training_experiments as experiment_tasks

LEASED = ["queued", "running", "preparing"]


def unfinished():
    """Each job that follows or runs one item, with the items that still need it."""
    yield data_exploration.explore, models.DataExploration.objects.filter(state__in=LEASED)
    yield data_partitions.build_plan, models.DataPartitionPlan.objects.filter(state__in=LEASED)
    yield (
        decision_performance.measure,
        models.DecisionPerformanceRun.objects.filter(state__in=LEASED),
    )
    yield (
        experiment_tasks.prepare_experiment,
        models.TrainingExperiment.objects.filter(state="preparing"),
    )
    yield (
        experiment_tasks.follow_experiment,
        models.TrainingExperiment.objects.filter(state__in=training_experiments.OPEN),
    )
    yield (
        training_campaigns.follow_campaign,
        models.TrainingCampaign.objects.filter(state=models.TrainingCampaign.State.RUNNING),
    )
    yield (
        finetuning.follow_training,
        models.FinetuningJob.objects.filter(finetuning.UNFINISHED),
    )
    yield (
        training_agent.send_controls,
        models.FinetuningJob.objects.filter(training_controls__state="requested"),
    )
    yield (
        model_deployment.follow_training_evaluations,
        models.FinetuningJob.objects.filter(
            progress__before_evals_started_at__isnull=False
        ).exclude(status__in=["failed", "cancelled"]),
    )
    yield (
        training_preparation.inspect_preparation,
        models.TrainingPreparation.objects.filter(
            Q(state__in=["queued", "starting", "running"]) | Q(state="cancelled") & ~Q(remote_id="")
        ),
    )
    yield (
        model_deployment.advance_model_deployment,
        models.DeployedModel.objects.filter(
            Q(status__in=deployment.ACTIVE_STATUSES)
            | Q(deployment_cancel_pending=True)
            | Q(deployment_notify=True)
        ),
    )
    yield (
        model_deployment.advance_dedicated_deployment,
        models.DedicatedDeployment.objects.filter(status__in=models.DedicatedDeployment.LIVE),
    )
    yield (
        model_deployment.advance_model_activation,
        models.ModelActivation.objects.filter(stage__in=model_activation.ACTIVE_STAGES),
    )
    yield (
        inference_tasks.inspect_inference_request,
        models.InferenceRequest.objects.filter(state__in=inference_requests.ACTIVE),
    )
    yield (
        native_evaluation.follow_evaluation,
        models.NativeEvaluationPlan.objects.filter(deleted_at=None).exclude(
            state__in=native_evaluation.SETTLED
        ),
    )
    yield (
        innermind.follow_eval_run,
        models.EvalRun.objects.exclude(status__in=models.EvalRun.TERMINAL),
    )
    yield (
        research.follow_run,
        models.ResearchAssignment.objects.filter(
            Q(cleanup_completed_at__isnull=True) | Q(state="running")
        ),
    )
    yield (
        research.follow_triggers,
        models.ResearchExperiment.objects.filter(deleted_at__isnull=True).filter(
            Q(triggers__enabled=True) | Q(triggers__fires__state__in=["pending", "admitted"])
        ),
    )
    yield research.predict_row, models.PredictionAttempt.objects.filter(state="queued")
    yield research.execute_component, models.ComponentExecution.objects.filter(state="queued")
    yield (
        research.qualify,
        research_qualification.pending_actions(),
    )
    yield (
        datasets.follow_landing,
        models.DatasetImport.objects.filter(state__in=models.DatasetImport.OPEN),
    )
    yield (
        datasets.execute_pipeline,
        models.DatasetPipelineRun.objects.filter(state__in=["queued", "running"]),
    )
    yield (
        datasets.follow_binding,
        models.DatasetPipelineBinding.objects.filter(enabled=True).exclude(trigger="manual"),
    )
    yield (
        connector_sync.follow_connector,
        models.ConnectorCredential.objects.filter(
            Q(auto_sync_enabled=True) | Q(sync_status="backfilling"), is_active=True
        ),
    )
    yield (
        slack.deliver_notification,
        SlackDelivery.objects.filter(status="pending", connection__enabled=True),
    )


# Attachments that the release with two import tables left open. One whose dataset went on without
# it, or was cancelled, stays gone. The next release drops this.
ADOPT = """
WITH open AS (
    DELETE FROM overbae_datasetlandingwork
    WHERE state IN ('waiting', 'admitted', 'running') RETURNING *
)
INSERT INTO overbae_datasetimport (
    id, project_id, dataset_id, evaluation_id, attachment, state, inputs, source_manifest,
    queued_at, attempts, failure_code, error, result, created_at, updated_at
)
SELECT
    open.id, dataset.project_id, dataset.id,
    (SELECT id FROM overbae_dataset
        WHERE id::text = open.inputs -> 'split' ->> 'eval_dataset_id'),
    true, 'queued', open.inputs, '[]', open.queued_at, 0, '', '', '{}', open.created_at, now()
FROM open JOIN overbae_dataset AS dataset ON dataset.id = open.dataset_id
WHERE dataset.state = 'landing' AND dataset.operation ->> 'task_id' = open.id::text
    AND dataset.operation ->> 'state' IS DISTINCT FROM 'cancelled'
ON CONFLICT (id) DO NOTHING
"""


class Command(BaseCommand):
    help = "Give every unfinished item the job that drives it. Running it again changes nothing."

    def handle(self, *args, **options):
        if "overbae_datasetlandingwork" in connection.introspection.table_names():
            with connection.cursor() as cursor:
                cursor.execute(ADOPT)
        for job, items in unfinished():
            identifiers = list(items.order_by().values_list("pk", flat=True).distinct())
            for identifier in identifiers:
                enqueue(job, identifier)
            self.stdout.write(f"{job.name}: {len(identifiers)}")
        # These jobs carry the token of the attempt they run.
        for row in models.EvalRunRow.objects.filter(state="queued"):
            enqueue(innermind.generate_row, row.pk, row.task_id)
        for run in models.EvalRun.objects.filter(status="running", scoring_started_at=None).exclude(
            scoring_task_id=""
        ):
            enqueue(innermind.score_eval_run, run.pk, run.scoring_task_id)
        for run in models.DatasetImport.objects.filter(state="admitted"):
            if not pending(datasets.land, task_id=run.pk, owner=run.owner):
                enqueue(datasets.land, run.pk, run.owner)
        for run in models.ConnectorSyncRun.objects.filter(mode="manual", status="queued"):
            enqueue(connector_sync.import_connector_run, run.credential_id, run.pk)
