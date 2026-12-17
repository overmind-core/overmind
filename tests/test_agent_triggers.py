from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone
from factories import make_project, make_user
from rest_framework.test import APIClient

from overbae.core.errors import InputValidationError
from overbae.services import otel_collector
from overbae.services.agents import tasks, triggers

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


def test_schedule_occurrence_survives_duplicate_tick_and_serializes_work():
    user = make_user()
    project = make_project(member=user)
    subscription = triggers.create(
        project,
        user,
        name="Monitor",
        source="schedule",
        objective="Inspect quality",
        request_key="monitor",
        every_seconds=60,
    )
    due = subscription.next_at
    triggers.schedule(subscription.pk, due)
    triggers.schedule(subscription.pk, due)
    first = subscription.occurrences.get()
    triggers.configure(subscription, user, enabled=False)
    triggers.admit(first.pk)
    first.refresh_from_db()
    assert first.state == "pending" and first.task_id is None
    triggers.configure(subscription, user, enabled=True)
    triggers.admit(first.pk)
    triggers.admit(first.pk)
    first.refresh_from_db()
    assert first.task_id is not None
    assert first.task.chat_id is None
    triggers.schedule(subscription.pk, due + timedelta(seconds=60))
    second = subscription.occurrences.exclude(pk=first.pk).get()
    triggers.admit(second.pk)
    second.refresh_from_db()
    assert second.state == "pending"
    tasks.stop_task(first.task)
    triggers.admit(second.pk)
    second.refresh_from_db()
    assert second.task_id and second.task_id != first.task_id


@pytest.mark.parametrize("bound", [False, True])
def test_collector_signals_preserve_each_distinct_input_across_ticks(trace_collector, bound):
    user = make_user()
    project = make_project(member=user)
    target = (
        tasks.submit_request(project, user, text="Track failures", request_key="track")
        if bound
        else None
    )
    subscription = triggers.create(
        project,
        user,
        name="Reliability",
        source="signal",
        filters={"signalType": "tool_errors"},
        objective="Track failures",
        request_key="errors",
        objective_id=target.objective_record_id if target else None,
    )

    def publish():
        key = str(uuid4())
        otel_collector.import_demo_state(
            project.pk,
            [],
            [
                {
                    "id": key,
                    "traceId": uuid4().hex,
                    "dedupeKey": key,
                    "signalType": "tool_errors",
                    "severity": "warning",
                    "occurredAtMs": int(timezone.now().timestamp() * 1000),
                }
            ],
        )
        triggers.tick()
        triggers.tick()
        return subscription.occurrences.get(source_id=key)

    first = publish()
    second = publish()
    assert subscription.occurrences.count() == 2
    assert first.task_id and first.input_event_id
    if target:
        assert first.task_id == second.task_id == target.pk
        assert first.objective_record_id == second.objective_record_id == target.objective_record_id
    else:
        assert second.state == "pending" and second.task_id is None
        tasks.stop_task(first.task)
        triggers.tick()
        second.refresh_from_db()
        assert second.task_id and second.task_id != first.task_id
    assert second.input_event_id and first.input_event_id != second.input_event_id


def test_webhook_source_is_authenticated_scoped_and_idempotent():
    user = make_user()
    project = make_project(member=user)
    subscription = triggers.create(
        project,
        user,
        name="Changes",
        source="webhook",
        objective="Inspect incoming change",
        request_key="changes",
        filters={"type": "quality"},
        operations=["inspect_signals"],
    )
    client = APIClient()
    endpoint = f"/api/agent-subscriptions/{subscription.pk}/events/"
    body = {"source_id": "event-1", "payload": {"type": "quality", "score": 0.3}}
    assert client.post(endpoint, body, format="json").status_code in {401, 403}
    client.force_authenticate(user)
    first = client.post(endpoint, body, format="json")
    assert first.status_code == 200, first.data
    assert client.post(endpoint, body, format="json").data == first.data
    assert subscription.occurrences.get().task.grant["operations"] == ["inspect_signals"]
    assert first.data["task"]
    changed = {**body, "payload": {"type": "quality", "score": 0.9}}
    assert client.post(endpoint, changed, format="json").status_code == 400
    client.force_authenticate(make_user())
    assert client.post(endpoint, body, format="json").status_code == 404
    subscription.enabled = False
    subscription.save(update_fields=["enabled"])
    with pytest.raises(InputValidationError, match="paused"):
        triggers.receive(subscription, "event-2", body["payload"])


def test_removed_membership_pauses_queued_trigger_until_explicit_takeover():
    from overbae.models import ProjectMembership

    original, successor = make_user(), make_user()
    project = make_project(member=original)
    ProjectMembership.objects.create(project=project, user=successor)
    subscription = triggers.create(
        project,
        original,
        name="Release",
        source="webhook",
        objective="Inspect release",
        request_key="release",
        approved_plans=["a" * 64],
    )
    pending = triggers.receive(subscription, "release-1", {})
    with pytest.raises(InputValidationError, match="active owner"):
        triggers.take_ownership(subscription, successor)
    project.memberships.filter(user=original).delete()
    ProjectMembership.objects.create(project=project, user=original)
    triggers.tick()
    pending.refresh_from_db()
    assert pending.task_id is None
    with pytest.raises(InputValidationError, match="ownership"):
        triggers.receive(subscription, "release-2", {})
    triggers.take_ownership(subscription, successor)
    admitted = triggers.admit(pending.pk)
    assert admitted.task.created_by == successor
    assert admitted.task.grant["approved_plans"] == ["a" * 64]
    assert triggers.admit(pending.pk).task_id == admitted.task_id


def test_independent_subscriptions_can_wake_the_same_role_while_one_waits():
    from overbae.services import managed_agents

    user = make_user()
    project = make_project(member=user)
    agent = managed_agents.create(
        project,
        user,
        name="On-call",
        goal="Investigate alerts",
        icon="agent",
        request_key="on-call",
    )
    subscriptions = [
        triggers.create(
            project,
            user,
            agent=agent,
            name=name,
            source="webhook",
            objective=name,
            request_key=name,
        )
        for name in ("release", "incident")
    ]
    first, second = [triggers.receive(s, "event-1", {}) for s in subscriptions]
    waiting = triggers.admit(first.pk).task
    waiting.state = "blocked"
    waiting.save(update_fields=["state"])
    awakened = triggers.admit(second.pk).task
    assert awakened.agent_id == waiting.agent_id and awakened.pk != waiting.pk


def test_signal_admission_retains_subscription_budget_across_ownership_transfer():
    from overbae.models import ProjectMembership

    first, second = make_user(), make_user()
    project = make_project(member=first)
    limits = {"max_steps": 4, "max_spend_usd": "0.50"}
    sub = triggers.create(
        project,
        first,
        name="Alert",
        source="signal",
        objective="Investigate",
        request_key="bounded",
        limits=limits,
        deliverable="artifact",
    )
    event = triggers.receive(sub, "signal-id", {"signalType": "tool_errors"})
    project.memberships.filter(user=first).delete()
    ProjectMembership.objects.create(user=second, project=project)
    triggers.take_ownership(sub, second)
    task = triggers.admit(event.pk).task
    assert task.grant["deliverable"] == "artifact"
    assert task.grant["max_spend_usd"] == "0.50" and task.grant["max_steps"] == 4
