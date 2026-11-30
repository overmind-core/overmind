from datetime import timedelta
from uuid import uuid4

from celery import shared_task
from django.db import transaction
from django.utils import timezone

from overbae.core.errors import InputValidationError
from overbae.models import TrainingCampaign
from overbae.services import (
    native_evaluation,
    training_campaign_agent,
    training_campaigns,
    training_diagnostics,
    training_sources,
)
from overbae.services.training_experiments import dispatch


def notify(campaign):
    from overbae.services import research_wakes  # Wakes dispatch these tasks after commit.

    if campaign.research_assignment_id:
        research_wakes.notify(campaign.research_assignment)


@transaction.atomic
def schedule_decision(identifier):
    campaign = TrainingCampaign.objects.select_for_update().get(pk=identifier)
    now = timezone.now()
    if campaign.state != "running" or campaign.decision_owner != "planner":
        return
    if campaign.decisions.filter(state="running", lease_expires_at__gt=now).exists():
        return
    if campaign.planner_dispatch.get("expires_at", "") > now.isoformat():
        return
    token = str(uuid4())
    campaign.planner_dispatch = {
        "token": token,
        "expires_at": (now + timedelta(seconds=300)).isoformat(),
    }
    campaign.save(update_fields=["planner_dispatch"])
    transaction.on_commit(lambda: decide.apply_async((str(identifier), token), expires=300))


@shared_task(acks_late=True, reject_on_worker_lost=True, time_limit=300, soft_time_limit=280)
def decide(campaign_id, token):
    with transaction.atomic():
        campaign = TrainingCampaign.objects.select_for_update().filter(pk=campaign_id).first()
        if (
            campaign is None
            or campaign.planner_dispatch.get("token") != token
            or campaign.planner_dispatch.get("expires_at", "") <= timezone.now().isoformat()
        ):
            return
        campaign.planner_dispatch = {}
        campaign.save(update_fields=["planner_dispatch"])
        episode = training_campaign_agent.claim(campaign)
    if episode is None:
        return
    try:
        training_campaign_agent.run(campaign, episode=episode)
    finally:
        advance.delay(campaign_id)


@shared_task(acks_late=True)
def advance(campaign_id):
    campaign = (
        TrainingCampaign.objects.select_related("created_by", "research_assignment")
        .filter(pk=campaign_id)
        .first()
    )
    if campaign is None:
        return
    training_campaigns.retire_expired_decisions(campaign)
    if (
        campaign.state in {"running", "selected", "evaluating"}
        and campaign.deadline <= timezone.now()
    ):
        campaign = training_campaigns.stop(campaign)
        campaign.result = {**campaign.result, "stopped_reason": "campaign_deadline"}
        campaign.save(update_fields=["result"])
    for episode in campaign.decisions.filter(state="executing"):
        training_diagnostics.advance(episode)
    campaign.refresh_from_db()
    if campaign.state == "selected" and not campaign.research_assignment_id:
        if training_campaigns.supervision(campaign)["authority"] != "act":
            return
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
        if not training_campaigns.unsettled(campaign):
            campaign.state = (
                "exhausted"
                if campaign.result.get("stopped_reason") == "campaign_deadline"
                else "stopped"
            )
            campaign.completed_at = timezone.now()
            campaign.save(update_fields=["state", "completed_at"])
            notify(campaign)
        return
    if campaign.state == "evaluating":
        training_campaigns.settle_qualification(campaign)
        notify(campaign)
        return
    if campaign.state != "running":
        notify(campaign)
        return
    try:
        training_campaigns.require_readable_inputs(campaign)
        training_campaigns.validate_continuation(campaign, family="read")
    except training_sources.InputAccessChangedError as exc:
        training_campaigns.record_input_access_change(campaign, exc)
        training_campaigns.stop(campaign)
        return
    except InputValidationError:
        training_campaigns.stop(campaign)
        return
    for trial in campaign.trials.filter(job__status="queued").select_related("job"):
        dispatch(trial.job)
    try:
        training_campaigns.validate_mutation(campaign, family="read")
    except InputValidationError:
        if not training_campaigns.unsettled(campaign):
            campaign.result = {**campaign.result, "limitation": "owner_decisions_unavailable"}
            campaign.save(update_fields=["result"])
            training_campaigns.finish(campaign)
            notify(campaign)
        return
    if campaign.decision_owner != "planner":
        return
    limited = campaign.decisions.count() >= campaign.specification["budget"]["max_decisions"]
    observing = training_campaigns.supervision(campaign)["authority"] == "observe"
    if (
        campaign.trials.exists()
        and (limited or observing)
        and not training_campaigns.unsettled(campaign)
    ):
        if limited:
            campaign.result = {**campaign.result, "limitation": "decision_allowance_exhausted"}
            campaign.save(update_fields=["result"])
        training_campaigns.finish(campaign)
        notify(campaign)
        return
    schedule_decision(campaign.pk)


@shared_task
def reconcile():
    for identifier in (
        training_campaigns.reconcilable()
        .order_by("created_at", "pk")
        .values_list("pk", flat=True)
        .iterator(chunk_size=100)
    ):
        advance.delay(str(identifier))
