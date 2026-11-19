from celery import shared_task
from django.utils import timezone

from overbae.core.errors import InputValidationError
from overbae.models import TrainingCampaign
from overbae.services import (
    native_evaluation,
    training_campaign_agent,
    training_campaigns,
    training_diagnostics,
)
from overbae.services.training_experiments import dispatch


@shared_task(acks_late=True, time_limit=300, soft_time_limit=280)
def advance(campaign_id):
    campaign = TrainingCampaign.objects.filter(pk=campaign_id).first()
    if campaign is None:
        return
    if (
        campaign.state in {"running", "selected", "evaluating"}
        and campaign.deadline <= timezone.now()
    ):
        campaign = training_campaigns.stop(campaign)
        campaign.result = {**campaign.result, "stopped_reason": "campaign_deadline"}
        campaign.save(update_fields=["result"])
    for episode in campaign.decisions.filter(state="executing"):
        training_diagnostics.advance(episode)
    if campaign.state == "selected" and not campaign.research_assignment_id:
        try:
            training_campaigns.qualify(campaign)
        except InputValidationError as exc:
            campaign.state = "failed"
            campaign.result = {"error": str(exc), "stage": "final_qualification"}
            campaign.completed_at = timezone.now()
            campaign.save(update_fields=["state", "result", "completed_at"])
        return
    if campaign.state == "stopping":
        if campaign.evaluation_id and native_evaluation.cancel(campaign.evaluation).state not in {
            "completed",
            "cancelled",
        }:
            return
        if not campaign.trials.exclude(job__status__in=training_campaigns.TERMINAL_JOBS).exists():
            campaign.state = (
                "exhausted"
                if campaign.result.get("stopped_reason") == "campaign_deadline"
                else "stopped"
            )
            campaign.completed_at = timezone.now()
            campaign.save(update_fields=["state", "completed_at"])
        return
    if campaign.state == "evaluating":
        if campaign.evaluation.state in {"completed", "failed", "cancelled"}:
            completion = campaign.evaluation.results.get("completion", {})
            qualified = (
                campaign.evaluation.state == "completed" and completion.get("status") == "complete"
            )
            campaign.state = "completed" if qualified else "failed"
            campaign.completed_at = timezone.now()
            campaign.result = {
                **campaign.result,
                "evaluation": str(campaign.evaluation_id),
                "evaluation_state": campaign.evaluation.state,
                "qualification": completion,
            }
            campaign.save(update_fields=["state", "result", "completed_at"])
        return
    if campaign.state != "running":
        return
    if campaign.research_assignment_id is None:
        training_campaign_agent.run(campaign)
    for trial in campaign.trials.filter(job__status="queued").select_related("job"):
        dispatch(trial.job)


@shared_task
def reconcile():
    for identifier in TrainingCampaign.objects.filter(
        state__in=["running", "selected", "evaluating", "stopping"]
    ).values_list("pk", flat=True)[:100]:
        advance.delay(str(identifier))
