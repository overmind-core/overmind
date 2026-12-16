import hashlib
import json
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import pytest
from asgiref.sync import async_to_sync
from django.db import connection
from django.utils import timezone
from job_queue import queued, run_jobs
from rest_framework.test import APIClient
from test_research_experiments import setup_experiment, start

from overbae.core.errors import InputValidationError
from overbae.models import APIToken, Project, ProjectMembership, User
from overbae.models.slack import SlackAuthorization, SlackConnection, SlackDelivery
from overbae.services import activity, slack
from overbae.services.mcp.context import MCPContext, bind_context
from overbae.services.mcp.resources import read_resource
from overbae.tasks.slack import deliver_notification

pytestmark = [pytest.mark.django_db, pytest.mark.covers("vendor-connectors")]


@pytest.fixture
def setup(settings):
    settings.SLACK_CLIENT_ID = "client-id"
    settings.SLACK_CLIENT_SECRET = "client-secret"
    settings.SLACK_REDIRECT_URI = "https://local.example.test/api/slack/callback/"
    user = User.objects.create_user(email="slack@example.test", password="pw")
    project = Project.objects.create(name="Slack project", slug="slack-project")
    ProjectMembership.objects.create(user=user, project=project)
    client = APIClient()
    client.force_authenticate(user)
    return user, project, client


def installation():
    return {
        "ok": True,
        "team": {"id": "T123", "name": "Workspace"},
        "incoming_webhook": {
            "channel_id": "C123",
            "channel": "#updates",
            "url": "https://hooks.slack.com/services/T123/B123/secret",
        },
    }


def connect(setup, scripted):
    user, project, client = setup
    api = scripted("https://slack.com").reply(json_body=installation())
    response = client.post(f"/api/slack-integrations/{project.pk}/authorize/")
    assert response.status_code == 200
    params = parse_qs(urlsplit(response.json()["url"]).query)
    assert params["scope"] == ["incoming-webhook"]
    state = params["state"][0]
    result = APIClient().get("/api/slack/callback/", {"state": state, "code": "code"})
    assert result.status_code == 302 and "slack=connected" in result.url
    return SlackConnection.objects.get(project=project), state, api


def test_oauth_state_is_one_use_and_secrets_never_leave_storage(setup, scripted):
    connected, state, api = connect(setup, scripted)
    result = APIClient().get("/api/slack/callback/", {"state": state, "code": "again"})
    assert "slack=error" in result.url
    assert len(api.calls) == 1
    status = setup[2].get(f"/api/slack-integrations/{setup[1].pk}/").json()
    assert status["connected"] and status["channel_name"] == "#updates"
    assert "secret" not in str(status) and "webhook" not in str(status)
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT webhook_url FROM overbae_slackconnection WHERE id = %s", [connected.pk]
        )
        assert "hooks.slack.com" not in cursor.fetchone()[0]


def test_unauthorized_project_and_expired_state_never_exchange_code(setup, scripted):
    user, project, client = setup
    other = Project.objects.create(name="Other", slug="other")
    assert client.post(f"/api/slack-integrations/{other.pk}/authorize/").status_code == 404
    assert client.get(f"/api/slack-integrations/{other.pk}/").status_code == 404
    state = parse_qs(urlsplit(slack.begin_authorization(project, user)).query)["state"][0]
    SlackAuthorization.objects.filter(state_hash=hashlib.sha256(state.encode()).hexdigest()).update(
        expires_at=timezone.now() - timedelta(seconds=1)
    )
    with pytest.raises(InputValidationError):
        slack.finish_authorization(state, "code")
    assert not SlackConnection.objects.exists()


def test_membership_removal_and_non_slack_webhook_are_rejected(setup, scripted):
    user, project, _ = setup
    state = parse_qs(urlsplit(slack.begin_authorization(project, user)).query)["state"][0]
    ProjectMembership.objects.filter(user=user, project=project).delete()
    with pytest.raises(InputValidationError):
        slack.finish_authorization(state, "code")
    ProjectMembership.objects.create(user=user, project=project)
    state = parse_qs(urlsplit(slack.begin_authorization(project, user)).query)["state"][0]
    payload = installation()
    payload["incoming_webhook"]["url"] = "http://127.0.0.1/private"
    scripted("https://slack.com").reply(json_body=payload)
    with pytest.raises(InputValidationError):
        slack.finish_authorization(state, "code")
    assert not SlackConnection.objects.exists()


def test_notification_delivery_deduplicates_and_respects_pause(setup, scripted):
    connected, _, _ = connect(setup, scripted)
    vendor = scripted("https://hooks.slack.com").reply(text="ok")
    activity.record(
        project_id=setup[1].pk,
        key="run-complete",
        kind="task",
        task_kind="evaluation",
        task_id="run",
        status="running",
        action="Private prompt <!channel>",
    )
    assert queued(deliver_notification) == []
    for _ in range(2):
        activity.update_task(setup[1].pk, "evaluation", "run", "completed")
    run_jobs()
    assert len(vendor.calls) == 1
    assert "Private prompt" not in str(vendor.calls[0].json)
    assert SlackDelivery.objects.get().status == "sent"
    connected.refresh_from_db()
    assert connected.last_sent_at is not None
    slack.update_connection(setup[1], enabled=False)
    with pytest.raises(InputValidationError):
        slack.queue_test(setup[1], uuid4())
    activity.record(
        project_id=setup[1].pk,
        key="run-failed",
        kind="task",
        task_kind="evaluation",
        status="failed",
        action="Failed",
    )
    run_jobs()
    assert len(vendor.calls) == 1


def test_rate_limit_retries_but_uncertain_acknowledgement_does_not(setup, scripted):
    connect(setup, scripted)
    vendor = (
        scripted("https://hooks.slack.com")
        .reply(429, headers={"Retry-After": "30"})
        .reply(text="ok")
    )
    key = uuid4()
    delivery = slack.queue_test(setup[1], key)
    assert slack.queue_test(setup[1], key).pk == delivery.pk
    run_jobs()
    delivery.refresh_from_db()
    assert delivery.status == "pending" and delivery.next_attempt_at > timezone.now()
    assert queued(deliver_notification) == [{"delivery_id": str(delivery.pk)}]
    deliver_notification(str(delivery.pk))
    assert len(vendor.calls) == 2
    vendor.fail(httpx.ReadTimeout("unknown"))
    second = slack.queue_test(setup[1], uuid4())
    deliver_notification(str(second.pk))
    second.refresh_from_db()
    assert second.status == "unknown"
    lost = slack.queue_test(setup[1], uuid4())
    SlackDelivery.objects.filter(pk=lost.pk).update(status="sending")
    for sent in (second, lost):
        deliver_notification(str(sent.pk))
    lost.refresh_from_db()
    assert lost.status == "unknown" and len(vendor.calls) == 3


def test_disconnect_clears_credentials_and_pending_delivery(setup, scripted):
    connect(setup, scripted)
    slack.queue_test(setup[1], uuid4())
    response = setup[2].post(f"/api/slack-integrations/{setup[1].pk}/disconnect/")
    assert response.status_code == 200 and not response.json()["connected"]
    assert not SlackConnection.objects.exists() and not SlackDelivery.objects.exists()


@pytest.mark.covers("mcp-surface")
def test_mcp_reads_connection_without_credentials(setup, scripted):
    connect(setup, scripted)
    user, project, _ = setup
    context = MCPContext(
        user=user,
        token=APIToken(scope={"scope": "project", "permission": ["read"]}),
        project=project,
    )

    async def read():
        with bind_context(context):
            contents = list(await read_resource("overmind://slack"))
        return json.loads(contents[0].content)

    result = async_to_sync(read)()
    assert result["connected"] and result["channel_name"] == "#updates"
    assert "secret" not in json.dumps(result)


@pytest.mark.parametrize("state", ["completed", "failed", "cancelled"])
def test_run_notification_is_opt_in_project_scoped_and_delivered_once(state, scripted):
    experiment, user, _ = setup_experiment()
    run = start(experiment, user)
    connection = SlackConnection.objects.create(
        project=experiment.project,
        workspace_id="T123",
        workspace_name="Workspace",
        channel_id="C123",
        channel_name="#updates",
        webhook_url="https://hooks.slack.com/services/T123/B123/secret",
    )
    client = APIClient()
    client.force_authenticate(user)
    url = f"/api/slack-integrations/{experiment.project_id}/runs/{run.pk}/"
    assert client.get(url).json()["enabled"] is False
    response = client.patch(url, {"enabled": True}, format="json")
    assert response.status_code == 200 and response.json()["enabled"]
    assert not SlackDelivery.objects.filter(connection=connection).exists()
    run.state = state
    for _ in range(2):
        slack.run_ended(run)
    delivery = SlackDelivery.objects.get(connection=connection)
    assert str(experiment.pk) in delivery.text and str(run.pk) in delivery.text
    assert run.specification.get("objective", "PRIVATE_SENTINEL") not in delivery.text
    provider = scripted("https://hooks.slack.com").reply(text="ok")
    run_jobs(deliver_notification)
    delivery.refresh_from_db()
    assert delivery.status == "sent" and len(provider.calls) == 1


def test_turning_off_run_notification_cancels_queued_delivery_and_rejects_other_project(scripted):
    experiment, user, _ = setup_experiment()
    run = start(experiment, user)
    connection = SlackConnection.objects.create(
        project=experiment.project,
        workspace_id="T123",
        workspace_name="Workspace",
        channel_id="C123",
        channel_name="#updates",
        webhook_url="https://hooks.slack.com/services/T123/B123/secret",
    )
    other = Project.objects.create(name="Other", slug="other-notification")
    with pytest.raises(InputValidationError):
        slack.run_notification(other, run.pk, enabled=True)
    slack.run_notification(experiment.project, run.pk, enabled=True)
    run.state = "completed"
    slack.run_ended(run)
    slack.run_notification(experiment.project, run.pk, enabled=False)
    run_jobs(deliver_notification)
    assert SlackDelivery.objects.get(connection=connection).status == "cancelled"


@pytest.mark.covers("mcp-surface")
def test_mcp_reads_run_notification_without_changing_subscription():
    experiment, user, _ = setup_experiment()
    run = start(experiment, user)
    context = MCPContext(
        user=user,
        token=APIToken(scope={"scope": "project", "permission": ["read"]}),
        project=experiment.project,
    )

    async def read():
        with bind_context(context):
            contents = list(await read_resource(f"overmind://slack?run={run.pk}"))
        return json.loads(contents[0].content)

    result = async_to_sync(read)()
    assert result["run"] == str(run.pk)
    assert result["notification"] == {
        "enabled": False,
        "available": False,
        "channel_name": "",
        "delivery_status": "",
    }
