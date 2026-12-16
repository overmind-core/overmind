import json
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from overbae.models import AgentAction, AgentRun
from workshop_runtime import environment

pytestmark = [pytest.mark.django_db, pytest.mark.covers("boot")]


def test_runtime_diagnostics_report_declarations_without_starting_work(fake_llm):
    output = StringIO()
    before = AgentRun.objects.count(), AgentAction.objects.count()
    call_command("inspect_agent_runtime", stdout=output)
    report = json.loads(output.getvalue())
    assert report["configuration_ready"] and report["declared_profile"] == environment.identity()
    assert report["worker_liveness"] == "unknown" and report["installed_profile"] is None
    assert report["operations"]["execute_workspace"]["execution"] == "async"
    assert (AgentRun.objects.count(), AgentAction.objects.count()) == before
    assert not fake_llm.requests


@pytest.mark.parametrize(
    "content",
    [
        None,
        "invalid",
        "{}",
        "null",
        "[]",
        '"manifest"',
        "1",
        json.dumps(
            dict.fromkeys(("interpreter", "packages", "files", "assets"), "invalid")
            | {"version": 1}
        ),
    ],
)
def test_runtime_diagnostics_fail_closed_for_unavailable_profile(tmp_path, monkeypatch, content):
    path = tmp_path / "manifest.json"
    if content is not None:
        path.write_text(content)
    monkeypatch.setenv("OVERMIND_RUNTIME_MANIFEST", str(path))
    output = StringIO()
    with pytest.raises(CommandError):
        call_command("inspect_agent_runtime", stdout=output)
    report = json.loads(output.getvalue())
    assert not report["configuration_ready"] and report["worker_liveness"] == "unknown"
    assert "private" not in output.getvalue()
