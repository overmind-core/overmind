"""MCP signal tools call the collector."""

import uuid

import pytest

from overbae.models import Project, ProjectMembership, User
from overbae.services.mcp.catalog import CATALOG
from overbae.services.mcp.context import MCPContext, PlatformCredential

pytestmark = [pytest.mark.django_db, pytest.mark.asyncio, pytest.mark.covers("metrics-math")]


@pytest.fixture
def context():
    user = User.objects.create_user(email=f"{uuid.uuid4()}@test.com", password="pw")
    project = Project.objects.create(name="Signals", slug=f"signals-{uuid.uuid4()}", owner=user)
    ProjectMembership.objects.create(user=user, project=project)
    return MCPContext(user=user, token=PlatformCredential(project_id=project.id), project=project)


async def test_list_signals_reports_a_missing_collector(context, settings):
    settings.OTEL_URL = ""
    result = await CATALOG.call("list_signals", {}, context)
    assert result.isError
    assert result.structuredContent["error"]["code"] == "collector_unavailable"
