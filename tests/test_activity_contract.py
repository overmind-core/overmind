import json
import re
from pathlib import Path

import pytest
from asgiref.sync import async_to_sync
from mcp.shared.exceptions import McpError
from mcp_fixtures import call_tool, mcp_context
from rest_framework.test import APIClient

from overbae.models import (
    Activity,
    Dataset,
    FinetuningJob,
    ProjectMembership,
)
from overbae.services.activity import actor
from overbae.services.datasets import land
from overbae.services.mcp.context import bind_context
from overbae.services.mcp.resources import read_resource
from tests.workshop_script_fixtures import identity_script, retained_package

pytestmark = [pytest.mark.django_db, pytest.mark.covers("live-console")]


def call(context, tool, **arguments):
    result = call_tool(tool, arguments, context)
    assert not result.isError, result.content
    return result.structuredContent


def read_activity(context, project_id=None):
    with bind_context(context):
        uri = "overmind://activity" + (f"?project_id={project_id}" if project_id else "")
        return json.loads(async_to_sync(read_resource)(uri)[0].content)


def client_for(context):
    client = APIClient()
    client.force_authenticate(context.user, context.token)
    return client


@pytest.mark.covers("privacy")
def test_feed_never_copies_tool_arguments_and_failed_calls_record_nothing():
    context = mcp_context(permission=["read", "write"], client_name="codex")
    created = call(
        context,
        "create_eval_matrix_row",
        name="Grounded answer",
        type="llm",
        source="Do not include this criterion in notifications: secret-evidence",
    )
    feed = client_for(context).get("/api/activity/", {"project": str(context.project.pk)})
    assert feed.status_code == 200, feed.data
    assert "secret-evidence" not in str(feed.data)

    call(context, "delete_eval_matrix_row", row=created["row"]["id"])
    after = read_activity(context)
    assert any(item["action"] == "Deleted an evaluation" for item in after["results"])
    rejected = call_tool("create_eval_matrix_row", {"name": "Invalid"}, context)
    assert rejected.isError
    assert read_activity(context)["count"] == after["count"]


def test_pipeline_started_over_mcp_appears_in_the_activity_feed():
    context = mcp_context(permission=["read", "write"])
    dataset = Dataset.objects.create(project=context.project, name="Preparation")
    land.land_rows(dataset, [{"value": 1}])
    dataset.refresh_from_db()
    pipeline = call(
        context,
        "save_dataset_pipeline",
        name="Copy",
        request_key="copy",
        package=retained_package(context.project, context.user, [identity_script()]),
    )["pipeline"]
    call(
        context,
        "run_dataset_pipeline",
        dataset=str(dataset.pk),
        pipeline=pipeline["id"],
        source_cell=str(dataset.active_cell.pk),
        source_fingerprint=dataset.active_cell.fingerprint,
        request_key="run-copy",
    )
    [event] = [
        item
        for item in read_activity(context)["results"]
        if item["task_kind"] == "dataset_preparation" and item["task_id"] == str(dataset.pk)
    ]
    assert event["status"] == "running"
    assert event["assets"][0]["id"] == str(dataset.pk)


@pytest.mark.covers("tenancy")
def test_activity_read_state_is_per_user_scoped_and_cannot_acknowledge_future_changes():
    context = mcp_context(permission=["read", "write"])
    peer = mcp_context(permission=["read", "write"])
    ProjectMembership.objects.create(user=peer.user, project=context.project)
    call(context, "create_eval_matrix_row", name="First", type="llm", source="First criterion")
    project = str(context.project.pk)
    client = client_for(context)
    first = client.get("/api/activity/", {"project": project}).data
    ids = [item["id"] for item in first["results"]]
    seen = client.post(
        "/api/activity/mark-seen/",
        {"project": project, "ids": ids, "through": first["observed_at"]},
        format="json",
    )
    assert seen.status_code == 200, seen.data
    assert client.get("/api/activity/", {"project": project}).data["unseen_count"] == 0

    peer_client = APIClient()
    peer_client.force_authenticate(peer.user)
    assert peer_client.get("/api/activity/", {"project": project}).data["unseen_count"] == len(ids)
    assert client.get("/api/activity/", {"project": str(peer.project.pk)}).status_code == 403
    with pytest.raises(McpError):
        read_activity(context, str(peer.project.pk))

    call(context, "create_eval_matrix_row", name="Second", type="llm", source="Second criterion")
    current = client.get("/api/activity/", {"project": project}).data
    client.post(
        "/api/activity/mark-seen/",
        {
            "project": project,
            "ids": [item["id"] for item in current["results"]],
            "through": first["observed_at"],
        },
        format="json",
    )
    assert client.get("/api/activity/", {"project": project}).data["unseen_count"] == 1


def test_sync_milestones_and_training_cancellation_are_deduplicated_outcomes():
    context = mcp_context(permission=["read", "write"], client_name="claude-code")
    call(context, "list_datasets")
    client = client_for(context)
    project = str(context.project.pk)
    snapshot = {
        "project_id": project,
        "version": "1",
        "capabilities": [{"slug": "support", "name": "Support", "entrypoint_fn": "support.run"}],
    }
    for _ in range(2):
        synced = client.post("/api/v1/sync", snapshot, format="json")
        assert synced.status_code == 200, synced.data
    progress = read_activity(context)["milestones"]
    assert [step["kind"] for step in progress if step["completed_at"]] == [
        "agent_connected",
        "repository_synced",
    ]
    assert Activity.objects.filter(project=context.project, kind="repository_synced").count() == 1

    dataset = Dataset.objects.create(project=context.project, name="Cancellation fixture")
    job = FinetuningJob.objects.create(
        project=context.project, dataset=dataset, status="awaiting_launch"
    )
    for _ in range(2):
        cancelled = call(context, "cancel_finetune", job=str(job.pk))
        assert cancelled["status"] == "cancelled"
    events = read_activity(context)["results"]
    cancellations = [event for event in events if event["kind"] == "task_cancelled"]
    assert len(cancellations) == 1
    assert cancellations[0]["actor_name"] == "Claude Code"
    assert cancellations[0]["status"] == "cancelled"
    assert cancellations[0]["task_id"] == str(job.pk)
    assert cancellations[0]["assets"][0]["id"] == str(dataset.pk)


def test_reported_onboarding_uses_current_roadmap_without_notification_noise():
    from uuid import uuid4

    context = mcp_context(permission=["read", "write"], client_name="codex")
    call(context, "list_datasets")
    before = read_activity(context)["count"]
    run_id = str(uuid4())
    for count in (2, 5, 5):
        result = call(context, "report_onboarding_progress", run_id=run_id, completed_steps=count)
    labels = [step["label"] for step in result["milestones"]]
    assert labels == [
        "Install Overmind",
        "Connect project",
        "Inspect repository",
        "Discover capabilities",
        "Describe capabilities",
        "Verify source references",
        "Write snapshot",
        "Validate configuration",
        "Sync capabilities",
        "Instrument capabilities",
    ]
    roadmap = (
        Path(__file__).resolve().parents[1]
        / "overmind/skills/overmind/references/onboarding-progress.md"
    )
    assert labels == re.findall(r"^1\. \*\*(.*?)\*\*", roadmap.read_text(), re.MULTILINE)
    assert sum(bool(step["completed_at"]) for step in result["milestones"]) == 5
    assert read_activity(context)["count"] == before
    client = client_for(context)
    progress = client.get("/api/activity/onboarding/", {"project": str(context.project.pk)}).data
    assert [step["label"] for step in progress] == labels
    assert sum(bool(step["completed_at"]) for step in progress) == 5
    assert {(step["actor_kind"], step["actor_name"]) for step in progress} == {("codex", "Codex")}
    # Older reports cannot regress a running attempt; a new attempt starts independently.
    call(context, "report_onboarding_progress", run_id=run_id, completed_steps=2)
    assert sum(bool(step["completed_at"]) for step in read_activity(context)["milestones"]) == 5
    reset = call(context, "report_onboarding_progress", run_id=str(uuid4()), completed_steps=2)
    assert sum(bool(step["completed_at"]) for step in reset["milestones"]) == 2
    for count in (-1, 11):
        rejected = call_tool(
            "report_onboarding_progress", {"run_id": run_id, "completed_steps": count}, context
        )
        assert rejected.isError


@pytest.mark.parametrize(
    "client,kind",
    [
        ("claude-code", "claude"),
        ("Codex", "codex"),
        ("cursor-vscode", "cursor"),
        ("opencode", "opencode"),
        ("some-client", "coding_agent"),
    ],
)
def test_every_supported_harness_keeps_its_identity(client, kind):
    assert actor(client)[0] == kind


@pytest.mark.covers("tenancy")
def test_mark_all_seen_reaches_unloaded_events_but_not_later_ones():
    context = mcp_context(permission=["read", "write"])
    for name in ("First", "Second"):
        call(context, "create_eval_matrix_row", name=name, type="llm", source=f"{name} criterion")
    project = str(context.project.pk)
    client = client_for(context)
    through = client.get("/api/activity/", {"project": project, "limit": 1}).data["observed_at"]
    call(context, "create_eval_matrix_row", name="Later", type="llm", source="Later criterion")
    seen = client.post(
        "/api/activity/mark-seen/",
        {"all": True, "ids": [], "project": project, "through": through},
        format="json",
    )
    assert seen.status_code == 200, seen.data
    assert client.get("/api/activity/", {"project": project}).data["unseen_count"] == 1
