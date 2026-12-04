from celery import shared_task

from overbae.models import TrainingCampaign, TrainingTrial
from overbae.services import training_campaigns


@shared_task(name="overbae.tasks.training_campaigns.reconcile")
def reconcile():
    """Advance each running campaign whose newest run has ended."""
    for campaign in TrainingCampaign.objects.filter(state=TrainingCampaign.State.RUNNING):
        latest = TrainingTrial.objects.filter(campaign=campaign).select_related("job").last()
        if latest is not None and latest.job.is_terminal:
            advance.delay(str(campaign.pk))


@shared_task(name="overbae.tasks.training_campaigns.advance", soft_time_limit=300, time_limit=330)
def advance(campaign_id):
    training_campaigns.advance(campaign_id)
