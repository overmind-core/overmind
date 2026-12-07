from urllib.parse import parse_qs, urlsplit

import pytest
from django.db import connection
from rest_framework.test import APIClient
from test_research_experiments import setup_experiment
from test_research_runtime import dispatch, publish, session
from test_research_team import assignment

from overbae.models import Project, ProjectMembership, ResearchAction, User
from overbae.models.mcp_connection import McpAuthorization, McpConnection
from overbae.services import agent_mcp, research, research_team

pytestmark = [pytest.mark.django_db, pytest.mark.covers("agent-mcp")]


def rpc(result):
    return {"jsonrpc": "2.0", "id": 1, "result": result}


@pytest.fixture
def setup():
    user = User.objects.create_user(email="mcp@example.test", password="pw")
    project = Project.objects.create(name="MCP project", slug="mcp-project")
    ProjectMembership.objects.create(user=user, project=project)
    client = APIClient()
    client.force_authenticate(user)
    return user, project, client


def script_sign_in(scripted):
    api = scripted("https://huggingface.co")
    api.reply(json_body={"client_id": "client-id", "client_secret": "client-secret"})
    api.reply(
        json_body={
            "access_token": "hf_access_secret",
            "refresh_token": "hf_refresh_secret",
            "expires_in": 3600,
            "token_type": "Bearer",
        }
    )
    api.reply(json_body=rpc({"protocolVersion": "2025-03-26", "capabilities": {}}))
    api.reply(json_body=rpc({}))
    api.reply(
        json_body=rpc(
            {
                "tools": [
                    {
                        "name": "hub_repo_search",
                        "description": "Search the Hub",
                        "inputSchema": {"type": "object", "properties": {}},
                    }
                ]
            }
        )
    )
    return api


def test_sign_in_stores_tools_and_the_credential_stays_on_the_connection(setup, scripted, settings):
    settings.FRONTEND_URL = "http://localhost:5173"
    _user, project, client = setup
    api = script_sign_in(scripted)
    response = client.post(
        f"/api/mcp-connections/{project.pk}/authorize/",
        {"provider": "huggingface"},
        format="json",
    )
    assert response.status_code == 200
    url = response.json()["url"]
    params = parse_qs(urlsplit(url).query)
    assert urlsplit(url).hostname == "huggingface.co"
    assert urlsplit(url).path == "/oauth/authorize"
    assert params["code_challenge_method"] == ["S256"]
    assert params["resource"] == ["https://huggingface.co/mcp"]
    assert api.calls[0].json["logo_uri"] == "http://localhost:5173/favicon.png"
    assert "hf_access_secret" not in url and "client-secret" not in url
    result = APIClient().get(
        "/api/mcp-connections/callback/",
        {"state": params["state"][0], "code": "code"},
    )
    assert result.status_code == 302
    assert "huggingface=connected" in result.url and str(project.pk) in result.url
    assert "hf_access_secret" not in result.url and "client-secret" not in result.url
    saved = McpConnection.objects.get(project=project)
    assert saved.tools[0]["name"] == "hub_repo_search"
    status = client.get(f"/api/mcp-connections/{project.pk}/").json()
    rendered = str(status)
    assert "hf_access_secret" not in rendered and "client-secret" not in rendered
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT token, refresh_token, oauth_client_secret FROM overbae_mcpconnection WHERE id = %s",
            [saved.pk],
        )
        stored = " ".join(cursor.fetchone())
    assert "hf_access_secret" not in stored and "hf_refresh_secret" not in stored
    assert "client-secret" not in stored
    offered = agent_mcp.catalogue(project.pk)
    assert offered[0]["function"]["name"] == "huggingface__hub_repo_search"
    api.reply(json_body=rpc({"protocolVersion": "2025-03-26", "capabilities": {}}))
    api.reply(json_body=rpc({}))
    api.reply(json_body=rpc({"content": [{"type": "text", "text": "found"}], "isError": False}))
    called = agent_mcp.call(
        agent_mcp.binding(project.pk, "huggingface__hub_repo_search"),
        {"query": "imdb"},
    )
    assert called["content"][0]["text"] == "found"
    assert api.calls[-1].headers["authorization"] == "Bearer hf_access_secret"
    replay = APIClient().get(
        "/api/mcp-connections/callback/",
        {"state": params["state"][0], "code": "again"},
    )
    assert "huggingface=error" in replay.url
    assert len(api.calls) == 8


def test_rejected_sign_in_stores_nothing(setup, scripted):
    _user, project, client = setup
    other = Project.objects.create(name="Other", slug="other-mcp")
    assert (
        client.post(
            f"/api/mcp-connections/{other.pk}/authorize/",
            {"provider": "huggingface"},
            format="json",
        ).status_code
        == 404
    )
    scripted("https://huggingface.co").reply(status=401)
    failed = client.post(
        f"/api/mcp-connections/{project.pk}/authorize/",
        {"provider": "huggingface"},
        format="json",
    )
    assert failed.status_code == 400
    assert not McpAuthorization.objects.exists()
    assert not McpConnection.objects.exists()


def connected(project):
    return McpConnection.objects.create(
        project=project,
        name="huggingface",
        endpoint="https://huggingface.co/mcp",
        token="hf_access_secret",
        tools=[
            {
                "name": "hub_repo_search",
                "description": "Search the Hub",
                "input_schema": {"type": "object", "properties": {"query": {"type": "string"}}},
            }
        ],
    )


def test_in_process_agent_queues_a_connected_tool_for_execution():
    work, lead = assignment()
    connected(work.project)
    pending = research.claim(lead, "remote", "huggingface__hub_repo_search", {"query": "imdb"})
    assert [action.pk for action in research_team.next_tools(lead)] == [pending.pk]


def test_launched_agent_calls_a_connected_tool_through_native_dispatch(scripted):
    experiment, user, dataset = setup_experiment()
    connected(experiment.project)
    client, agent, _, _, _ = session(experiment=experiment, user=user, dataset=dataset)
    offered = {
        tool["name"] for tool in agent.checkpoint_manifest["runtime_contract"]["payload"]["tools"]
    }
    assert "huggingface__hub_repo_search" in offered
    api = scripted("https://huggingface.co")
    api.reply(json_body=rpc({"protocolVersion": "2025-03-26", "capabilities": {}}))
    api.reply(json_body=rpc({}))
    api.reply(json_body=rpc({"content": [{"type": "text", "text": "found"}], "isError": False}))
    event = publish(
        client,
        agent,
        kind="action",
        tool="huggingface__hub_repo_search",
        arguments={"query": "imdb", "summary": "Find the dataset"},
    )
    response = dispatch(client, event, arguments={"query": "imdb"})
    assert response.status_code == 200, response.data
    assert response.data["status"] == "completed", response.data
    assert response.data["data"]["content"][0]["text"] == "found"
    assert api.calls[-1].json["params"] == {
        "name": "hub_repo_search",
        "arguments": {"query": "imdb"},
    }
    assert api.calls[-1].headers["authorization"] == "Bearer hf_access_secret"
    assert "hf_access_secret" not in str(response.data)
    unknown = publish(client, agent, kind="action", tool="huggingface__missing", arguments={})
    assert dispatch(client, unknown).status_code == 400
    assert ResearchAction.objects.filter(request_key__startswith="sdk:").count() == 1
