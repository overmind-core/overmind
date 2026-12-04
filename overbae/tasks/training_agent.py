from celery import shared_task
from django.db.models import Q
from django.utils import timezone

from overbae.models import TrainingAgentRun, TrainingExecution
from overbae.services import training_agent, training_supervisor
from overbae.tasks.utils.task_lock import acquire_task_lock


@shared_task(acks_late=True, time_limit=300, soft_time_limit=280)
def run_episode(episode_id):
    episode = TrainingAgentRun.objects.filter(pk=episode_id).first()
    if episode is None:
        return
    try:
        result = training_agent.run(episode)
    finally:
        if episode.execution_id:
            inspect_execution.delay(str(episode.execution_id))
    if (
        result
        and result.state == "completed"
        and result.reason == "setup"
        and result.job.status in {"queued", "preparing"}
    ):
        # The finetuning task imports this agent through the submission service.
        from overbae.tasks.finetuning import run_finetuning

        run_finetuning.delay(job_id=str(result.job_id))


@shared_task
def reconcile():
    for identifier in (
        TrainingExecution.objects.exclude(monitoring={})
        .filter(
            Q(monitoring__final_assessment__isnull=True)
            | ~Q(
                monitoring__final_assessment__state__in=[
                    "completed",
                    "owned_by_campaign",
                    "blocked",
                    "failed",
                    "cancelled",
                ]
            )
        )
        .order_by("created_at")
        .values_list("pk", flat=True)[:100]
    ):
        inspect_execution.delay(str(identifier))
    TrainingAgentRun.objects.filter(state="running", lease_expires_at__lt=timezone.now()).update(
        state="failed",
        error="Authoring worker lease expired; provider usage may be unreported",
        completed_at=timezone.now(),
    )
    for episode in TrainingAgentRun.objects.filter(state="queued").values_list("pk", flat=True)[
        :100
    ]:
        run_episode.delay(str(episode))


@shared_task(queue="io")
def inspect_execution(execution_id):
    with acquire_task_lock(f"training-monitor:{execution_id}", timeout=30, renew=True) as acquired:
        if not acquired:
            return
        execution = TrainingExecution.objects.filter(pk=execution_id).first()
        if execution is None:
            return
        episode = training_supervisor.inspect(execution)
        if episode and episode.state == "queued":
            run_episode.delay(str(episode.pk))
