from overbae.jobs import task
from overbae.models import TrainingCampaign
from overbae.services import training_campaigns


@task("background", deadline=300, recheck=360, about="TrainingCampaign.project")
def follow_campaign(campaign_id):
    """Plan the next run of a campaign once its newest run has ended."""
    training_campaigns.advance(campaign_id)
    running = TrainingCampaign.objects.filter(pk=campaign_id, state=TrainingCampaign.State.RUNNING)
    return 60 if running.exists() else None
