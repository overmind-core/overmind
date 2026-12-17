import pytest
from factories import make_project, make_user
from mcp_fixtures import call_tool, mcp_context
from rest_framework.test import APIClient

from overbae.core.errors import InputValidationError
from overbae.models import (
    AgentTask,
    AgentWorkflow,
    ManagedAgent,
    ResearchAssignment,
    ResearchExperiment,
    ResearchExperimentTrigger,
)
from overbae.services import experiment_engine, research_triggers
from overbae.services.platform_operations import OPERATIONS
from overbae.services.platform_operations.contracts import Caller

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


def setup():
    user = make_user()
    project = make_project(member=user)
    client = APIClient()
    client.force_authenticate(user)
    body = {
        "project": str(project.pk),
        "name": "Quality monitor",
        "icon": "eval",
        "goal": "Keep response quality high",
        "request_key": "quality-monitor",
    }
    return client, body


def test_setup_survives_reopening_and_conflicting_retry():
    client, body = setup()
    saved = client.post("/api/managed-agents/", body, format="json")
    assert saved.status_code == 201, saved.data
    replay = client.post("/api/managed-agents/", body, format="json")
    assert replay.data == saved.data
    shown = client.get(f"/api/managed-agents/{saved.data['id']}/")
    assert shown.data == saved.data
    listed = client.get("/api/managed-agents/", {"project": body["project"]})
    assert listed.data["results"] == [saved.data]
    assert not ResearchAssignment.objects.exists()
    assert not ResearchExperiment.objects.exists()
    body["goal"] = "Changed intent"
    assert client.post("/api/managed-agents/", body, format="json").status_code == 400
    assert ManagedAgent.objects.count() == 1
    assert not AgentWorkflow.objects.exists()


def test_run_detail_includes_the_agents_working_on_it():
    client, body = setup()
    agent = client.post("/api/managed-agents/", body, format="json").data
    lead = client.post(
        f"/api/managed-agents/{agent['id']}/tasks/",
        {"text": "Prepare and train", "request_key": "lead"},
        format="json",
    ).data["id"]
    child = client.post(
        f"/api/managed-agents/{agent['id']}/tasks/",
        {"text": "Publish the split", "request_key": "child"},
        format="json",
    ).data["id"]
    AgentTask.objects.filter(pk=child).update(parent_id=lead, root_id=lead, agent_id=agent["id"])

    shown = client.get(f"/api/agent-tasks/{lead}/")

    assert shown.status_code == 200
    (participant,) = shown.data["result"]["participants"]
    assert participant["id"] == child
    assert participant["name"] == "Quality monitor"
    assert participant["parent"] == lead
    assert "participants" not in client.get(f"/api/agent-tasks/{child}/").data["result"]


def test_retired_entry_points_cannot_start_work():
    client, body = setup()
    saved = client.post("/api/managed-agents/", body, format="json").data
    for route in (
        "research-experiments",
        "experiment-assets",
        "training-experiments",
        f"managed-agents/{saved['id']}/build",
    ):
        assert client.post(f"/api/{route}/", {}, format="json").status_code == 404
    assert (
        client.post("/api/managed-agents/", {**body, "workflows": []}, format="json").status_code
        == 400
    )
    assert not AgentWorkflow.objects.exists() and not ResearchAssignment.objects.exists()


@pytest.mark.covers("experiments")
def test_archived_experiment_cannot_start_a_run_or_schedule():
    context = mcp_context(["read", "write"])
    archived = ResearchExperiment.objects.create(
        project=context.project,
        created_by=context.user,
        name="Archived",
        objective="Inspect",
        request_key="historical",
        fingerprint="a" * 64,
    )
    revision = archived.revisions.create(
        number=1, document={"nodes": [], "edges": []}, fingerprint="b" * 64, request_key="revision"
    )
    with pytest.raises(InputValidationError, match="retired"):
        experiment_engine.start(archived, context.user, revision=1, request_key="new", budget={})
    with pytest.raises(research_triggers.TriggerError, match="retired"):
        research_triggers.configure(archived, context.user, operation="create", payload={})
    assert archived.revisions.get().pk == revision.pk
    assert not ResearchAssignment.objects.filter(project=context.project).exists()
    assert not ResearchExperimentTrigger.objects.filter(experiment=archived).exists()


@pytest.mark.covers("mcp-surface")
def test_mcp_can_create_and_inspect_the_same_agent_as_console():
    context = mcp_context(["read", "write"])
    result = call_tool(
        "save_agent_setup",
        {
            "operation": "create",
            "name": "Quality",
            "goal": "Check quality",
            "request_key": "setup",
        },
        context,
    )
    assert not result.isError, result
    saved = result.structuredContent["agent"]
    shown = call_tool("inspect_agent_setup", {"agent": saved["id"]}, context)
    assert not shown.isError, shown
    assert shown.structuredContent["agent"] == saved
    changed = call_tool(
        "configure_agent", {"agent": saved["id"], "goal": "Review serving costs"}, context
    )
    assert changed.structuredContent["agent"]["goal"] == "Review serving costs"
    assert ManagedAgent.objects.get(pk=saved["id"]).goal == "Review serving costs"


def test_direct_bot_requests_use_the_durable_task_runtime():
    client, body = setup()
    saved = client.post("/api/managed-agents/", body, format="json").data
    route = f"/api/managed-agents/{saved['id']}/tasks/"
    request = {"text": "Inspect recent signals", "request_key": "direct-task"}
    first = client.post(route, request, format="json")
    assert first.status_code == 200, first.data
    task = AgentTask.objects.get(pk=first.data["id"])
    assert task.chat_id is None
    assert task.event.source == "direct"
    assert client.post(route, request, format="json").data["id"] == first.data["id"]
    assert (
        client.post(route, {**request, "text": "Different work"}, format="json").status_code == 400
    )
    assert client.get(route).data[0]["id"] == first.data["id"]
    stranger, _ = setup()
    assert stranger.post(route, request, format="json").status_code == 404


def test_agent_sidebar_and_execution_history_follow_durable_calls():
    from django.utils import timezone

    client, body = setup()
    agent = client.post("/api/managed-agents/", body, format="json").data
    selected = {"agent": agent["id"], "project": body["project"]}
    task_id = client.post(
        f"/api/managed-agents/{agent['id']}/tasks/",
        {"text": "Check release quality", "request_key": "release"},
        format="json",
    ).data["id"]
    task = AgentTask.objects.get(pk=task_id)

    def card():
        return client.get("/api/managed-agents/cards/", {"project": body["project"]}).data[
            "results"
        ][0]

    def execution():
        return client.get("/api/agent-tasks/executions/", selected).data["results"][0]

    for query, expected in [("RELEASE", 1), ("monitor", 1), ("missing", 0)]:
        response = client.get("/api/agent-tasks/executions/", {**selected, "search": query})
        assert response.data["count"] == expected

    assert card()["activity_state"] == "queued"
    assert execution()["decision_cost_usd"] is None
    now = timezone.now()
    task.runs.create(step=1, lease_until=now, call_started_at=now, usage={"response_cost": "0.017"})
    AgentTask.objects.filter(pk=task_id).update(state="running")
    assert card()["activity_state"] == "running"
    assert execution()["decision_cost_usd"] == 0.017
    task.runs.create(step=2, lease_until=now, call_started_at=now)
    assert execution()["decision_cost_usd"] is None
    AgentTask.objects.filter(pk=task_id).update(state="succeeded", completed_at=now)
    assert card()["activity_state"] == "succeeded"
    assert execution()["completed_at"]
    stranger, _ = setup()
    for path in ["/api/managed-agents/cards/", "/api/agent-tasks/executions/"]:
        assert stranger.get(path, selected).data["count"] == 0


@pytest.mark.covers("mcp-surface")
def test_installed_specialists_share_task_runtime_with_distinct_write_authority():
    context = mcp_context(["read", "write"])

    def install():
        result = call_tool("install_project_specialists", {}, context)
        assert not result.isError, result.content
        return {a["specialty"]: a for a in result.structuredContent["agents"]}

    agents = install()
    assert set(agents) == {"tracing", "training", "benchmarking", "data"}
    assert install() == agents
    assert not AgentTask.objects.filter(project=context.project).exists()
    for role, permitted in {
        "tracing": set(),
        "training": {"train_model"},
        "benchmarking": {"evaluate", "benchmark_checkpoint"},
        "data": {"prepare_dataset"},
    }.items():
        saved = call_tool(
            "submit_agent_task",
            {
                "agent": agents[role]["id"],
                "text": "Inspect available evidence",
                "request_key": "same-request",
            },
            context,
        )
        assert not saved.isError, saved.content
        task = AgentTask.objects.get(pk=saved.structuredContent["submitted_task"])
        caller = Caller(context.project, task.event.created_at, task=task)
        names = {op.name for op in OPERATIONS.values() if op.allowed(caller)}
        assert "inspect_workload" in names
        assert (
            names & {"train_model", "benchmark_checkpoint", "evaluate", "prepare_dataset"}
            == permitted
        )
        task.grant["operations"] = ["inspect_workload"]
        assert {name for name in permitted if OPERATIONS[name].allowed(caller)} == set()
    kept = call_tool(
        "configure_agent", {"agent": agents["tracing"]["id"], "enabled": False}, context
    )
    assert not kept.isError
    assert install()["tracing"]["enabled"] is False
    refused = call_tool(
        "configure_agent", {"agent": agents["training"]["id"], "goal": "Benchmark instead"}, context
    )
    assert refused.isError


def test_board_groups_specialists_under_the_run_and_credits_the_agent_creator():
    client, body = setup()
    agent = client.post("/api/managed-agents/", body, format="json").data
    route = f"/api/managed-agents/{agent['id']}/tasks/"
    lead, child = [
        client.post(route, {"text": goal, "request_key": goal}, format="json").data["id"]
        for goal in ("Assess quality", "Check traces")
    ]
    creator = ManagedAgent.objects.select_related("created_by").get(pk=agent["id"]).created_by
    creator.first_name = "Maya"
    creator.avatar_url = "https://example.com/maya.png"
    creator.save()
    specialist = AgentTask.objects.get(pk=child)
    specialist.agent_id = agent["id"]
    specialist.root_id = specialist.parent_id = lead
    specialist.created_by = make_user(first_name="Another")
    specialist.save()
    specialist.activity.create(
        objective_record=specialist.objective_record,
        key="inspection",
        kind="action",
        payload={
            "operation": "inspect_trace",
            "state": "succeeded",
            "arguments": {"private": True},
        },
    )
    endpoint = "/api/agent-tasks/board/"
    params = {"project": body["project"]}
    response = client.get(endpoint, params)
    assert response.status_code == 200, response.data
    first = response.data["results"][0]
    assert first["run"] == lead
    assert first["task"] == child
    assert first["owner"] == "Maya"
    assert first["owner_avatar"] == creator.avatar_url
    assert first["operation"] == "inspect_trace"
    assert "private" not in str(first)
    assert client.get(endpoint).status_code == 400
    stranger, _ = setup()
    assert stranger.get(endpoint, params).data["results"] == []


def test_board_cursor_keeps_earlier_activity_stable_when_a_new_event_arrives():
    client, body = setup()
    agent = client.post("/api/managed-agents/", body, format="json").data
    task_id = client.post(
        f"/api/managed-agents/{agent['id']}/tasks/",
        {"text": "Review signal", "request_key": "signal"},
        format="json",
    ).data["id"]
    task = AgentTask.objects.get(pk=task_id)
    task.objective = '{"signalType":"tool_loop","serviceName":"search"}'
    task.agent = None
    task.save()
    for i in range(80):
        task.activity.create(
            objective_record=task.objective_record, kind="action", key=f"check-{i}"
        )
    first = client.get("/api/agent-tasks/board/", {"project": body["project"]}).data
    latest = first["results"][0]
    assert latest["title"] == "Tool loop in search"
    assert latest["system_owned"] and latest["name"] == "Overmind"
    task.activity.create(objective_record=task.objective_record, kind="finished", key="newer")
    second = client.get(first["next"]).data
    seen = [event["id"] for event in first["results"] + second["results"]]
    assert seen == list(
        task.activity.filter(pk__lte=latest["id"]).order_by("-id").values_list("id", flat=True)
    )
