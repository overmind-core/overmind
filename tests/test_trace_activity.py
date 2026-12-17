"""What the backend derives from the traces a project has received."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone
from factories import api_key_client, make_capability, make_project, make_span, make_user

from collector import store_spans
from overbae.models import Activity, Capability, EvalMatrix, ProjectMembership, TraceDay
from overbae.services import user_insights
from overbae.services.activity import record_first_traces

pytestmark = [pytest.mark.django_db, pytest.mark.covers("measured-facts")]


def _received(project, first, last=None, *, spans=3, traces=1):
    """What the collector counts for a day."""
    return TraceDay.objects.create(
        project=project,
        day=first.date(),
        spans=spans,
        traces=traces,
        first_received_at=first,
        last_received_at=last or first,
    )


def test_a_capability_lists_its_traces_and_an_unreachable_collector_leaves_them_unknown(
    trace_collector, settings
):
    user = make_user()
    project = make_project(member=user)
    busy, quiet = make_capability(project, "Busy"), make_capability(project, "Quiet")
    root = make_span(project, capability=busy)
    named_by_its_process = make_span(
        project, resource_attrs={"overmind.capability.id": str(busy.pk)}
    )
    store_spans(
        project,
        root,
        make_span(project, trace_id=root.trace_id, capability=busy),
        named_by_its_process,
    )
    client = api_key_client(user, project)

    def counts():
        rows = client.get("/api/capabilities/", {"project": str(project.pk)}).json()["results"]
        return {row["id"]: row["trace_count"] for row in rows}

    assert counts() == {str(busy.pk): 2, str(quiet.pk): 0}
    settings.OTEL_URL = ""
    assert counts() == {str(busy.pk): None, str(quiet.pk): None}


@pytest.mark.covers("identity")
def test_a_sync_gives_the_default_set_the_checks_for_the_span_types_seen(trace_collector, settings):
    user = make_user()
    project = make_project(member=user)
    client = api_key_client(user, project)

    def synced() -> set[str]:
        body = {
            "project_id": str(project.pk),
            "version": "0.2.1",
            "capabilities": [{"slug": "bot", "name": "Bot"}],
        }
        response = client.post("/api/v1/sync", body, format="json")
        assert response.status_code == 200, response.content
        capability = Capability.objects.get(project=project, slug="bot")
        return set(capability.active_eval_set.rows.values_list("name", flat=True))

    always = synced()
    # The seeded budget checks score model calls only.
    EvalMatrix.objects.filter(project=project, name="latency_budget").update(enabled=True)
    assert synced() == always
    capability = Capability.objects.get(project=project, slug="bot")
    store_spans(project, make_span(project, capability=capability, span_type="llm_call"))
    assert synced() == always | {"latency_budget"}
    # A collector that does not answer takes no check away, and the sync still lands.
    settings.OTEL_URL = ""
    assert synced() == always | {"latency_budget"}


def test_a_projects_first_day_becomes_one_activity_at_the_time_it_happened():
    project, silent = make_project(), make_project()
    first = timezone.now() - timedelta(days=9)
    _received(project, first)
    _received(project, first + timedelta(days=3))

    record_first_traces()
    record_first_traces()

    (event,) = Activity.objects.filter(kind="first_trace")
    assert (event.project_id, event.created_at, event.updated_at) == (project.pk, first, first)
    assert not Activity.objects.filter(project=silent).exists()


def test_traces_count_for_a_user_only_while_they_belong_to_the_project():
    now = timezone.now()
    project = make_project()
    early, late = make_user(email="early@example.com"), make_user(email="late@example.com")
    for user, joined in ((early, now - timedelta(days=20)), (late, now - timedelta(days=2))):
        type(user).objects.filter(pk=user.pk).update(date_joined=joined)
        membership = ProjectMembership.objects.create(project=project, user=user)
        ProjectMembership.objects.filter(pk=membership.pk).update(created_at=joined)
    _received(project, now - timedelta(days=10), spans=40, traces=4)
    since = user_insights.window_start(30)

    def reached() -> set[str]:
        found = user_insights.milestone_customers(since, step="sent_first_span", limit=25)
        return {row["email"] for row in found["customers"]}

    assert reached() == {early.email}
    activation = user_insights.activation(since)
    steps = {row["step"]: row["users"] for row in activation["steps"]}
    assert steps["sent_first_span"] == 1
    assert activation["median_hours_to_first_span"] == pytest.approx(240, abs=1)

    _received(project, now, spans=2, traces=1)
    assert reached() == {early.email, late.email}
    overview = user_insights.overview(since, user_insights.window_start(7))
    assert [point["value"] for point in overview["spans"]] == [40, 2]
    assert [point["value"] for point in overview["traces"]] == [4, 1]
    assert (overview["trace_active_users_7d"], overview["trace_active_users_window"]) == (2, 2)
    rows = {user.email: user for user in user_insights.users(since)}
    assert rows[late.email].spans == 42
    assert rows[late.email].last_span_at == now
