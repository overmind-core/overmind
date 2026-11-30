from celery import shared_task
from django.utils import timezone

from overbae.models import TrainingAgentRun
from overbae.services import training_agent


@shared_task(acks_late=True, time_limit=300, soft_time_limit=280)
def run_episode(episode_id):
    episode = TrainingAgentRun.objects.filter(pk=episode_id).first()
    if episode is None:
        return
    result = training_agent.run(episode)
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
    TrainingAgentRun.objects.filter(state="running", lease_expires_at__lt=timezone.now()).update(
        state="failed",
        error="Authoring worker lease expired; provider usage may be unreported",
        completed_at=timezone.now(),
    )
    for episode in TrainingAgentRun.objects.filter(state="queued").values_list("pk", flat=True)[
        :100
    ]:
        run_episode.delay(str(episode))
