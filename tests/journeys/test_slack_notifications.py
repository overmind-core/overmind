import pytest

pytestmark = pytest.mark.covers("http-api")


def test_slack_card_reports_missing_server_configuration(console, workshop):
    project = workshop.project()["id"]
    console.goto(f"/observability/integrations?projectId={project}")
    console.press("Connect Slack")
    console.sees("Slack app setup is not complete on this server.")
    console.healthy()
