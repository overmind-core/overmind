import logging
import re
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from overbae.core.errors import InputValidationError
from overbae.models import (
    AgentEvent,
    AgentObjective,
    AgentOccurrence,
    AgentSubscription,
    Project,
    ProjectMembership,
)
from overbae.services import context_graph, otel_collector
from overbae.services.agents import objectives, tasks

logger = logging.getLogger(__name__)
SOURCES = frozenset({"schedule", "signal", "webhook"})


def active_memberships(project_id):
    return ProjectMembership.objects.filter(
        project_id=project_id, project__is_active=True, user__is_active=True
    )


def owner(subscription):
    membership = (
        active_memberships(subscription.project_id)
        .select_for_update(of=("self",))
        .select_related("user")
        .filter(pk=subscription.owner_membership_id)
        .first()
    )
    if membership is None:
        raise InputValidationError("This trigger needs a project member to take ownership")
    return membership


@transaction.atomic
def take_ownership(subscription, user, *, request_key=None, expected_revision=None):
    Project.objects.lock(subscription.project_id)
    subscription.refresh_from_db()
    member = (
        active_memberships(subscription.project_id)
        .select_for_update(of=("self",))
        .filter(user=user)
        .first()
    )
    if member is None:
        raise InputValidationError("Active project membership is required")
    if subscription.objective_record_id:
        if not request_key or expected_revision is None:
            raise InputValidationError(
                "Bound trigger takeover requires an objective authority revision and request key"
            )
        target = subscription.objective_record
        objectives.control(
            subscription.project, user, target.pk, "take_ownership", expected_revision, request_key
        )
    if subscription.owner_membership_id == member.pk:
        return subscription
    if (
        active_memberships(subscription.project_id)
        .filter(pk=subscription.owner_membership_id)
        .exists()
    ):
        raise InputValidationError("This trigger already has an active owner")
    subscription.owner_membership = member
    subscription.save(update_fields=["owner_membership"])
    return subscription


@transaction.atomic
def create(
    project,
    user,
    *,
    name,
    source,
    objective,
    request_key,
    agent=None,
    filters=None,
    every_seconds=None,
    approved_plans=None,
    operations=None,
    limits=None,
    deliverable="answer",
    objective_id=None,
):
    Project.objects.lock(project.pk)
    if source not in SOURCES or not name.strip() or not objective.strip():
        raise InputValidationError("Supply a trigger name, source and objective")
    if source == "schedule" and (not every_seconds or not 60 <= every_seconds <= 31536000):
        raise InputValidationError("Schedule intervals must be between one minute and one year")
    if source != "schedule" and every_seconds is not None:
        raise InputValidationError("Only schedules accept an interval")
    if deliverable not in {
        "answer",
        "execution",
        "proposal",
        "launch",
        "artifact",
        "product_verdict",
    }:
        raise InputValidationError("Select an available task deliverable")
    filters = filters or {}
    allowed = {
        "signal": {"signalType", "serviceName", "severity"},
        "webhook": {"type"},
        "schedule": set(),
    }
    if set(filters) - allowed[source] or any(not isinstance(v, str) for v in filters.values()):
        raise InputValidationError("Choose filters supported by this trigger source")
    if agent and agent.project_id != project.pk:
        raise InputValidationError("Choose a bot in this project")
    approved_plans = approved_plans or []
    if len(approved_plans) > 20 or any(
        len(p) != 64 or any(c not in "0123456789abcdef" for c in p) for p in approved_plans
    ):
        raise InputValidationError("Supply reviewed plan fingerprints")
    operations = tasks.operation_grant(operations)
    fingerprint = context_graph.fingerprint(
        dict(
            name=name,
            source=source,
            objective=objective,
            **({"objective_id": str(objective_id)} if objective_id else {}),
            agent=str(agent.pk) if agent else None,
            filters=filters,
            every_seconds=every_seconds,
            **({"limits": limits} if limits else {}),
            **({"operations": operations} if operations is not None else {}),
            **({"deliverable": deliverable} if deliverable != "answer" else {}),
            approved_plans=approved_plans,
        )
    )
    membership = (
        active_memberships(project.pk).select_for_update(of=("self",)).filter(user=user).first()
    )
    if membership is None:
        raise InputValidationError("Active project membership is required")
    target = None
    if objective_id:
        target = AgentObjective.objects.filter(pk=objective_id, project=project).first()
        if target is None or objectives.owner(target).pk != membership.pk:
            raise InputValidationError("Bind a trigger to an objective you currently own")
        if (
            limits is not None
            or operations is not None
            or approved_plans
            or deliverable != "answer"
        ):
            raise InputValidationError("A bound trigger retains its objective's execution grant")
    row, created = AgentSubscription.objects.get_or_create(
        project=project,
        request_key=request_key,
        defaults=dict(
            created_by=user,
            owner_membership=membership,
            name=name,
            source=source,
            objective=objective,
            objective_record=target,
            agent=agent,
            filters=filters,
            every_seconds=every_seconds,
            next_at=timezone.now() + timedelta(seconds=every_seconds) if every_seconds else None,
            fingerprint=fingerprint,
            policy={
                "approved_plans": approved_plans,
                "deliverable": deliverable,
                **({"limits": limits} if limits else {}),
                **({"operations": operations} if operations is not None else {}),
            },
        ),
    )
    if row.created_by_id != user.pk:
        raise InputValidationError("This trigger key belongs to another member")
    if not created and row.fingerprint != fingerprint:
        raise InputValidationError("This trigger request key has a different payload")
    return row


@transaction.atomic
def receive(subscription, source_id, payload):
    Project.objects.lock(subscription.project_id)
    subscription.refresh_from_db()
    owner(subscription)
    if not source_id or len(source_id) > 255:
        raise InputValidationError("Supply a source event identifier")
    if not isinstance(payload, dict) or len(context_graph.canonical(payload)) > 32000:
        raise InputValidationError("Supply an event object of at most 32000 characters")
    fingerprint = context_graph.fingerprint(payload)
    previous = subscription.occurrences.filter(source_id=source_id).first()
    if previous:
        if previous.fingerprint != fingerprint:
            raise InputValidationError("This source event identity has a different payload")
        return previous
    if subscription.source not in SOURCES or not subscription.enabled:
        raise InputValidationError("This trigger is paused")
    if any(payload.get(k) != v for k, v in subscription.filters.items()):
        return None
    return AgentOccurrence.objects.create(
        subscription=subscription, source_id=source_id, fingerprint=fingerprint, payload=payload
    )


@transaction.atomic
def admit(identifier):
    occurrence = AgentOccurrence.objects.select_related(
        "subscription__project", "subscription__agent", "subscription__created_by"
    ).get(pk=identifier)
    subscription = occurrence.subscription
    Project.objects.lock(subscription.project_id)
    occurrence.refresh_from_db()
    subscription.refresh_from_db()
    if occurrence.state != "pending":
        return occurrence
    if (
        subscription.source not in SOURCES
        or not subscription.enabled
        or subscription.agent_id
        and not subscription.agent.enabled
    ):
        return occurrence
    member = owner(subscription)
    # One active root per subscription keeps a signal burst in the durable backlog.
    if (
        not subscription.objective_record_id
        and subscription.occurrences.filter(task__isnull=False)
        .exclude(task__state__in=tasks.STOPPED)
        .exists()
    ):
        return occurrence
    occurrence.task = tasks.admit(
        subscription.project,
        member.user,
        source=subscription.source,
        event_key=f"{subscription.pk}:{occurrence.pk}",
        objective=subscription.objective,
        agent=subscription.agent,
        payload={
            **occurrence.payload,
            "target_agent": str(subscription.agent_id) if subscription.agent_id else None,
        },
        approved_plans=subscription.policy.get("approved_plans", []),
        limits=subscription.policy.get("limits"),
        operations=subscription.policy.get("operations"),
        deliverable=subscription.policy.get("deliverable", "answer"),
        objective_id=subscription.objective_record_id,
    )
    occurrence.objective_record_id = (
        subscription.objective_record_id or occurrence.task.objective_record_id
    )
    source = AgentEvent.objects.get(
        project=subscription.project,
        source=subscription.source,
        source_id=f"{subscription.pk}:{occurrence.pk}",
    )
    occurrence.input_event = occurrence.objective_record.events.get(
        objective_key=f"event:{source.pk}"
    )
    occurrence.state = "admitted" if occurrence.task_id else "retained"
    occurrence.save(update_fields=["state", "task", "objective_record", "input_event"])
    return occurrence


@transaction.atomic
def schedule(identifier, now):
    row = AgentSubscription.objects.get(pk=identifier)
    Project.objects.lock(row.project_id)
    row.refresh_from_db()
    if not row.enabled or row.next_at is None or row.next_at > now:
        return
    receive(row, row.next_at.isoformat(), {"scheduled_at": row.next_at.isoformat()})
    row.next_at += timedelta(seconds=row.every_seconds)
    row.save(update_fields=["next_at"])


def scan_signals(subscription):
    cursor = subscription.cursor
    since = cursor.get("since_ms", int(subscription.created_at.timestamp() * 1000))
    result = otel_collector.list_signal_events(
        subscription.project_id,
        pageSize=100,
        sinceMs=since,
        pageToken=cursor.get("page", ""),
        **subscription.filters,
    )
    with transaction.atomic():
        Project.objects.lock(subscription.project_id)
        row = AgentSubscription.objects.get(pk=subscription.pk)
        if row.cursor != cursor or not row.enabled:
            return
        maximum = cursor.get("maximum", since)
        events = result.get("events", [])
        members = {
            e["id"]: (e.get("details") or {}).get("traceIds") or [e.get("traceId")] for e in events
        }
        trace_ids = {
            t
            for ids in members.values()
            for t in ids
            if isinstance(t, str) and re.fullmatch(r"[0-9a-f]{32}", t)
        }
        lineage = {
            task_id.hex: [*(path or []), str(subscription_id)]
            for task_id, subscription_id, path in AgentOccurrence.objects.filter(
                subscription__project_id=row.project_id, task_id__in=trace_ids
            ).values_list("task_id", "subscription_id", "task__event__payload__subscription_chain")
        }
        for event in events:
            chain = sorted(
                {ancestor for t in members[event["id"]] for ancestor in lineage.get(t, [])}
            )
            maximum = max(maximum, int(event.get("occurredAtMs", since)))
            if str(row.pk) in chain or len(chain) >= 8:
                continue
            # Collector events can gain seen state or more evidence without becoming a new event.
            if not row.occurrences.filter(source_id=event["id"]).exists():
                receive(
                    row, event["id"], {**event, "subscription_chain": chain} if chain else event
                )
        page = result.get("nextPageToken", "")
        # Inclusive boundary plus event identity dedupe retains equal-timestamp events.
        row.cursor = (
            {"since_ms": since, "maximum": maximum, "page": page} if page else {"since_ms": maximum}
        )
        if not page:
            row.cursor["scanned_at"] = timezone.now().isoformat()
        row.save(update_fields=["cursor"])


def tick():
    objectives.pause_unowned()
    now = timezone.now()
    for row in (
        AgentSubscription.objects.filter(
            enabled=True, owner_membership__user__is_active=True, project__is_active=True
        )
        .select_related("project")
        .order_by("pk")
        .iterator(chunk_size=100)
    ):
        try:
            if row.source == "schedule":
                schedule(row.pk, now)
            elif row.source == "signal":
                scan_signals(row)
        except (InputValidationError, otel_collector.CollectorError):
            logger.exception("Agent trigger scan failed for subscription %s", row.pk)
    for identifier in (
        AgentOccurrence.objects.filter(
            state="pending",
            subscription__enabled=True,
            subscription__source__in=SOURCES,
            subscription__owner_membership__user__is_active=True,
            subscription__project__is_active=True,
        )
        .order_by("created_at")
        .values_list("pk", flat=True)
        .iterator(chunk_size=100)
    ):
        try:
            admit(identifier)
        except InputValidationError:
            logger.exception("Agent occurrence admission failed for occurrence %s", identifier)


@transaction.atomic
def configure(subscription, user, *, enabled=None, limits=None):
    Project.objects.lock(subscription.project_id)
    subscription.refresh_from_db()
    member = owner(subscription)
    if member.user_id != user.pk:
        raise InputValidationError("Only the trigger owner can change its state")
    if enabled and subscription.source not in SOURCES:
        raise InputValidationError("This trigger source has been retired")
    fields = []
    if enabled is not None:
        subscription.enabled = enabled
        fields.append("enabled")
    if limits is not None:
        if subscription.objective_record_id:
            raise InputValidationError("A bound trigger retains its objective's execution grant")
        current = dict(subscription.policy.get("limits") or {})
        for key, value in limits.model_dump(mode="json", exclude_unset=True).items():
            if value is None:
                current.pop(key, None)
            else:
                current[key] = value
        subscription.policy = {**subscription.policy, "limits": current}
        fields.append("policy")
    if not fields:
        raise InputValidationError("Supply an enabled state or limits to configure")
    subscription.save(update_fields=fields)
    return subscription


def is_enabled(subscription):
    return bool(
        subscription.source in SOURCES
        and subscription.enabled
        and subscription.owner_membership_id
        and subscription.owner_membership.user.is_active
    )


def describe(subscription):
    return dict(
        id=str(subscription.pk),
        project=str(subscription.project_id),
        agent=str(subscription.agent_id) if subscription.agent_id else None,
        name=subscription.name,
        source=subscription.source,
        objective=subscription.objective,
        objective_id=str(subscription.objective_record_id)
        if subscription.objective_record_id
        else None,
        filters=subscription.filters,
        enabled=is_enabled(subscription),
        owner=str(subscription.owner_membership.user_id)
        if subscription.owner_membership_id
        else None,
        every_seconds=subscription.every_seconds,
        scanned_at=subscription.cursor.get("scanned_at"),
        limits=subscription.policy.get("limits"),
        operations=subscription.policy.get("operations"),
        deliverable=subscription.policy.get("deliverable", "answer"),
        next_at=subscription.next_at.isoformat() if subscription.next_at else None,
    )
