"""What a request to an experiment's lead measured about itself, read from its records.

A value no record holds is ``None``: an unreported token count or cost is unknown, not zero.
"""

from django.db.models import Avg, F, Min, OuterRef, Q, Subquery, Sum, Window
from django.db.models.functions import Lag
from django.utils import timezone

from overbae.models import (
    ResearchAction,
    ResearchAssignment,
    ResearchTriggerEvent,
    ResearchTriggerFire,
    TrainingCampaignDecision,
    TrainingControl,
)
from overbae.services import research_requests

NAMESPACE = "Overmind/Research"
PUBLISHED = (
    ("SecondsToRun", "seconds_to_run", "Seconds"),
    ("ModelCallsBeforeRun", "model_calls_before_run", "Count"),
)


def automation(experiment):
    owners = ResearchAssignment.objects.filter(
        Q(experiment_revision__experiment=experiment)
        | Q(execution_mandate__experiment=str(experiment.pk)),
        project_id=experiment.project_id,
    )
    fires = ResearchTriggerFire.objects.filter(trigger__experiment=experiment)
    decisions = TrainingCampaignDecision.objects.filter(campaign__research_assignment__in=owners)
    controls = TrainingControl.objects.filter(
        execution__job__trial__campaign__research_assignment__in=owners,
        verification__state="pending",
    )
    now = timezone.now()

    def age(query, field):
        first = query.aggregate(first=Min(field))["first"]
        return max(0, (now - first).total_seconds()) if first else None

    first_call = (
        ResearchAction.objects.filter(
            agent__assignment_id=OuterRef("assignment_id"),
            tool="model",
            started_at__gte=OuterRef("admitted_at"),
        )
        .order_by("started_at")
        .values("started_at")[:1]
    )
    delay = (
        fires.filter(admitted_at__isnull=False)
        .annotate(decided_at=Subquery(first_call))
        .filter(decided_at__isnull=False)
        .aggregate(delay=Avg(F("decided_at") - F("received_at")))["delay"]
    )
    unchanged = (
        decisions.annotate(
            previous=Window(
                expression=Lag("input__observation__fingerprint"),
                partition_by=[F("campaign_id")],
                order_by="revision",
            )
        )
        .filter(input__observation__fingerprint=F("previous"))
        .exclude(input__observation__fingerprint="")
        .count()
    )
    return {
        "pending_fires": fires.filter(state="pending").count(),
        "oldest_pending_fire_seconds": age(fires.filter(state="pending"), "received_at"),
        "mean_event_to_decision_seconds": delay.total_seconds() if delay is not None else None,
        "duplicate_events": ResearchTriggerEvent.objects.filter(experiment=experiment).aggregate(
            total=Sum("duplicate_deliveries")
        )["total"]
        or 0,
        "stale_decisions": decisions.filter(result__reason="lease_expired").count(),
        "decisions_with_unchanged_evidence": unchanged,
        "pending_verifications": controls.count(),
        "oldest_pending_verification_seconds_since_request": age(controls, "created_at"),
        "unresolved_diagnostic_acknowledgements": decisions.filter(
            result__diagnostic__submission__intent_at__isnull=False
        )
        .filter(
            Q(result__diagnostic__submission__provider_id__isnull=True)
            | Q(result__diagnostic__submission__provider_id="")
        )
        .count(),
        "unresolved_training_acknowledgements": owners.filter(
            campaigns__trials__job__status="submission_unknown"
        )
        .values("campaigns__trials__job_id")
        .distinct()
        .count(),
    }


def total(calls, read):
    """The sum over every call, or ``None`` when any call did not report it."""
    values = [read(call) for call in calls]
    return None if not values or any(value is None for value in values) else sum(values)


def request(run):
    """Timings, model calls, tokens and estimated model cost of the run's request in hand."""
    scope = research_requests.for_assignment(run)
    if scope is None:
        return None
    actions = ResearchAction.objects.filter(
        agent__assignment=run, agent__parent__isnull=True, created_at__gte=scope["started_at"]
    )
    calls = list(
        actions.filter(tool="model", completed_at__isnull=False)
        .order_by("created_at")
        .values("created_at", "started_at", "usage")
    )
    started = (
        actions.filter(tool="experiment", state="completed", result__run__isnull=False)
        .order_by("completed_at")
        .values_list("completed_at", flat=True)
        .first()
    )
    first = next((call["started_at"] or call["created_at"] for call in calls), None)

    def seconds(moment):
        return round((moment - scope["started_at"]).total_seconds(), 1) if moment else None

    usage = [call["usage"] or {} for call in calls]
    cost = total(usage, lambda item: (item.get("cost_estimate") or {}).get("estimated_usd"))
    milliseconds = total(usage, lambda item: item.get("response_ms"))
    return {
        "request": scope["id"],
        "seconds_to_first_model_call": seconds(first),
        "seconds_to_run": seconds(started),
        "model_calls": len(calls),
        "model_calls_before_run": sum(call["created_at"] <= started for call in calls)
        if started
        else None,
        "model_seconds": round(milliseconds / 1000, 1) if milliseconds is not None else None,
        "prompt_tokens": total(usage, lambda item: item.get("prompt_tokens")),
        "cached_tokens": total(usage, lambda item: item.get("cached_tokens")),
        "completion_tokens": total(usage, lambda item: item.get("completion_tokens")),
        # Reported tokens at published prices: an estimate, not a provider invoice.
        "estimated_model_cost_usd": round(cost, 6) if cost is not None else None,
    }


def reached_run(after, until):
    """What each request whose lead started a run in ``(after, until]`` measured."""
    runs = ResearchAssignment.objects.filter(
        agents__parent__isnull=True,
        agents__actions__tool="experiment",
        agents__actions__state="completed",
        agents__actions__result__run__isnull=False,
        agents__actions__completed_at__gt=after,
        agents__actions__completed_at__lte=until,
    ).distinct()
    return [measured for run in runs if (measured := request(run))]


def metric_data(measured, *, cluster):
    """One CloudWatch datapoint per measured figure. A figure nothing measured is left out:
    a missing sample must not read as a fast request."""
    return [
        {
            "MetricName": name,
            "Dimensions": [{"Name": "ClusterName", "Value": cluster}],
            "Value": item[key],
            "Unit": unit,
        }
        for item in measured
        for name, key, unit in PUBLISHED
        if item[key] is not None
    ]
