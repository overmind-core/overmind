import base64
import io
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest
from django.utils import timezone
from test_experiment_engine import checkpoint_schema as checkpoint_schema
from test_experiment_engine import flow
from test_research_experiments import setup_experiment, start
from test_workshop_session import session as session
from test_workshop_session import settle

from agent_runtime.session import ensure, file_request, request
from overbae.models import Cell, DatasetPipelinePackage
from overbae.services import (
    experiment_artifacts,
    experiment_engine,
    experiment_execution,
    research,
    research_agent,
    research_experiments,
    research_workspace,
)

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("state-machines")]


@pytest.fixture
def native_workspace(fake_modal, session):
    def local_transport(*args, **kwargs):
        try:
            if args[0] == "du":
                output = "1\t/workspace"
            else:
                assert args[:3] == ("python", "-m", "agent_runtime.session")
                operation = args[5]
                payload = json.loads(base64.b64decode(args[7])) if len(args) > 6 else None
                result = (
                    ensure(session)
                    if operation == "ensure"
                    else file_request(session, payload)
                    if operation == "file"
                    else request(session, payload)
                )
                output = json.dumps(result)
            return SimpleNamespace(stdout=io.StringIO(output), stderr=io.StringIO(), wait=lambda: 0)
        except Exception as exc:
            return SimpleNamespace(
                stdout=io.StringIO(), stderr=io.StringIO(str(exc)), wait=lambda: 1
            )

    fake_modal.sandbox_exec_handler = local_transport
    return session


def test_unplanned_agent_executes_python_and_retains_transformation_package(native_workspace):
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    lead = run.agents.get(parent__isnull=True)

    def invoke(key, tool, arguments):
        action = research.claim(lead, key, tool, arguments)
        assert research_agent.run_tools(lead)
        action.refresh_from_db()
        assert action.state == "completed", action.result
        return action

    source = invoke("inspect", "inspect_source", {"cell": str(dataset.active_cell.pk)})
    package = invoke("contract", "retain_pipeline", {"describe": True}).result
    manifest = package["manifest"]
    manifest["steps"] = [{"name": "Preserve", "entrypoint": "transform.py"}]
    execution = invoke(
        "author",
        "workspace",
        {
            "operation": "python",
            "code": (
                "import json, zipfile\n"
                f"rows = json.loads({json.dumps(source.result['rows'])!r})\n"
                "assert rows and all(row['expected_output'] == 'yes' for row in rows)\n"
                "with zipfile.ZipFile('transform.zip', 'w') as archive:\n"
                f"    archive.writestr('manifest.json', {json.dumps(manifest)!r})\n"
                f"    archive.writestr('transform.py', {package['starter_script']!r})\n"
            ),
        },
    )
    assert settle(native_workspace, str(execution.pk))["exit_code"] == 0
    retained = invoke("retain", "retain_pipeline", {"path": "transform.zip"})
    saved = DatasetPipelinePackage.objects.get(pk=retained.result["id"])
    assert saved.project_id == dataset.project_id
    assert saved.manifest["steps"] == manifest["steps"]
    assert not experiment.revisions.get(number=1).document["outputs"]
    assert experiment.revisions.count() == 1


@pytest.mark.parametrize("produces_output", [True, False])
@pytest.mark.parametrize("interrupted", [None, "running", "unknown"])
def test_python_branches_share_capacity_but_not_output_files(
    native_workspace, produces_output, interrupted
):
    session = native_workspace
    experiment, user = flow()
    document = deepcopy(experiment.revisions.get(number=1).document)
    release = session / "work" / "release"
    document["nodes"] += [
        {
            "id": name,
            "kind": "transform",
            "title": name,
            "position": {"x": 400, "y": index * 200},
            "config": {"outputs": {"data": {"path": "result.json", "kind": "data"}}},
            "operation": {"tool": "workspace", "arguments": {"operation": "python", "code": code}},
        }
        for index, (name, code) in enumerate(
            [
                (
                    "first",
                    "from pathlib import Path\nimport time\n"
                    f"while not Path({str(release)!r}).exists(): time.sleep(0.01)\n"
                    "Path('result.json').write_text('first output')",
                ),
                (
                    "second",
                    "from pathlib import Path\nPath('result.json').write_text('second output')"
                    if produces_output
                    else "pass",
                ),
            ]
        )
    ]
    document["edges"] = [
        {"source": "data_0", "target": name, "output": "data", "input": "data"}
        for name in ("first", "second")
    ]
    document["outputs"] = {name: {"node": name, "port": "data"} for name in ("first", "second")}
    research_experiments.revise(
        experiment, expected_version=2, document=document, request_key="python-branches"
    )
    run = experiment_engine.start(
        experiment, user, revision=3, request_key="python-branches", budget={}
    )
    if interrupted:
        receipt = run.execution.nodes.get(node="first")
        node = run.execution.document["nodes"][1]
        source = run.execution.document["nodes"][0]["config"]
        inputs = {"data": experiment_execution.cell_output(Cell.objects.get(pk=source["cell"]))}
        key = f"flow:{receipt.pk}"
        arguments = experiment_execution.arguments(node, inputs)
        arguments["code"] = experiment_artifacts.execution_code(arguments["code"], key)
        action = research.claim(run.agents.get(parent__isnull=True), key, "workspace", arguments)
        action.state = interrupted
        action.experiment_revision = run.execution.revision
        action.experiment_node = "first"
        action.experiment_inputs = inputs
        action.started_at = timezone.now()
        action.save()
    experiment_engine.advance(run.pk)
    first = run.execution.nodes.get(node="first")
    second = run.execution.nodes.get(node="second")
    assert first.state == "waiting", first.error
    experiment_engine.advance(run.pk)
    assert second.state == "pending", second.error
    release.write_text("continue")
    assert settle(session, str(first.action_id))["exit_code"] == 0
    experiment_engine.advance(run.pk)
    second.refresh_from_db()
    assert second.state in {"waiting", "completed", "failed"}, second.error
    assert settle(session, str(second.action_id))["exit_code"] == 0
    experiment_engine.advance(run.pk)
    run.refresh_from_db()
    second.refresh_from_db()
    assert run.state == ("completed" if produces_output else "unmet")
    first.refresh_from_db()
    artifact = research.accessible_artifact(run, first.outputs["data"]["artifact"])
    assert research.artifact_bytes(artifact, limit=100) == b"first output"
    if produces_output:
        artifact = research.accessible_artifact(run, second.outputs["data"]["artifact"])
        assert research.artifact_bytes(artifact, limit=100) == b"second output"
    else:
        assert not second.outputs
        assert "result.json" in second.error


def test_unknown_python_recovery_cannot_allocate_a_replacement_sandbox(
    fake_modal, native_workspace
):
    experiment, user = flow()
    run = experiment_engine.start(
        experiment, user, revision=2, request_key="workspace-loss", budget={}
    )
    agent = run.agents.get(parent__isnull=True)
    sandbox = research_workspace.attach(agent)
    action = research.claim(
        agent, "lost-submit", "workspace", {"operation": "python", "code": "print('executed')"}
    )
    action.state = "unknown"
    action.save(update_fields=["state"])
    fake_modal.sandbox_expire_after_poll = True
    with pytest.raises(RuntimeError, match="Sandbox has terminated"):
        experiment_execution.reconcile(action)
    assert list(fake_modal.sandboxes) == [sandbox.object_id]
    action.refresh_from_db()
    assert action.state in {"running", "unknown"}
    assert action.cost_usd is None
    assert not (native_workspace / ".session" / "runs" / f"{action.pk}.json").exists()
