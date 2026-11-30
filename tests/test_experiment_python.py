import base64
import hashlib
import io
import json
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import modal
import pytest
from django.db import connection, transaction
from django.utils import timezone
from modal.exception import NotFoundError
from test_execution_settlement import in_worker
from test_experiment_engine import admit_node, exhaust_controller, flow
from test_experiment_engine import checkpoint_schema as checkpoint_schema
from test_experiment_preparation import seal_preparation_source
from test_research_experiments import setup_experiment, start
from test_research_team import assignment, invoke, specialist
from test_training_campaigns import campaign_setup, decision
from test_workshop_session import session as session
from test_workshop_session import settle

from agent_runtime.session import ensure, file_request, request
from overbae.core.errors import InputValidationError
from overbae.models import (
    Cell,
    Dataset,
    DatasetPipelinePackage,
    ProjectMembership,
    ResearchAction,
    ResearchAssignment,
    ResearchExperiment,
)
from overbae.services import (
    context_graph,
    execution_mandates,
    experiment_artifacts,
    experiment_dispatch,
    experiment_engine,
    experiment_execution,
    research,
    research_agent,
    research_evidence,
    research_experiments,
    research_workspace,
    training_campaign_agent,
    training_campaigns,
)
from overbae.services.datasets import land
from overbae.services.research_contract import Artifact, Workspace

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("state-machines")]


@pytest.fixture
def native_workspace(fake_modal, session):
    def local_transport(*args, **kwargs):
        try:
            if args[0] == "du":
                output = "1\t/workspace"
            elif args[:2] == ("python", "-c") and len(args) == 6:
                destination, temporary, digest = args[3:]
                data = kwargs["sandbox"].files.pop(temporary)
                assert hashlib.sha256(data).hexdigest() == digest
                relative = Path(destination).relative_to("/workspace")
                target = session / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                output = json.dumps({"path": destination, "sha256": digest, "bytes": len(data)})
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
    document = deepcopy(experiment.revisions.get(number=1).document)
    document["nodes"].append(
        {
            "id": "python",
            "kind": "transform",
            "title": "Retained Python execution",
            "position": {"x": 300, "y": 0},
            "config": {"outputs": {"data": {"path": "result.json", "kind": "data"}}},
            "operation": {
                "tool": "workspace",
                "arguments": {
                    "operation": "python",
                    "code": "from pathlib import Path\nPath('result.json').write_text('executed')",
                },
            },
        }
    )
    document["edges"] = [
        {"source": "data_0", "output": "data", "target": "python", "input": "data"}
    ]
    document["outputs"] = {"data": {"node": "python", "port": "data"}}
    revision = research_experiments.revise(
        experiment, expected_version=2, document=document, request_key="python"
    )
    run, receipt = admit_node(
        experiment, user, revision=revision.number, node="python", request_key="workspace-loss"
    )
    action = receipt.action
    agent = action.agent
    agent.refresh_from_db()
    sandbox = fake_modal.sandboxes[agent.workspace["sandbox"]]
    assert settle(native_workspace, str(action.pk))["exit_code"] == 0
    result_path = native_workspace / ".session" / "runs" / f"{action.pk}.json"
    retained_result = result_path.read_bytes()
    action.state, action.result, action.cost_usd = "unknown", {}, None
    action.save(update_fields=["state", "result", "cost_usd"])
    fake_modal.sandbox_expire_after_poll = True
    with pytest.raises(NotFoundError, match="Task has already finished"):
        experiment_execution.reconcile(action)
    assert list(fake_modal.sandboxes) == [sandbox.object_id]
    action.refresh_from_db()
    assert action.state in {"running", "unknown"}
    assert action.cost_usd is None
    experiment_execution.reconcile(action)
    assert list(fake_modal.sandboxes) == [sandbox.object_id]
    assert result_path.read_bytes() == retained_result


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("historical", [False, True])
def test_saved_python_outputs_retain_workspace_sources_beyond_their_pinned_input(
    native_workspace, historical
):
    experiment, user, source = setup_experiment()
    hidden = "withheld-python-source-423781"
    private = Dataset.objects.create(
        project=experiment.project, name="Private workspace input", intent="train"
    )
    land.land_rows(
        private,
        [{"input": f"{hidden}-{index}", "expected_output": str(index % 2)} for index in range(20)],
    )
    private.refresh_from_db()
    experiment = research_experiments.create(
        experiment.project,
        user,
        name="Saved Python provenance",
        objective="Retain exact workspace output",
        cells=[source.source.pk, private.source.pk],
        request_key="python-provenance",
    )
    document = deepcopy(experiment.revisions.get(number=1).document)
    document["nodes"].append(
        {
            "id": "copy",
            "kind": "transform",
            "title": "Copy staged source",
            "position": {"x": 400, "y": 0},
            "config": {"outputs": {"data": {"path": "result.jsonl", "kind": "data"}}},
            "operation": {
                "tool": "workspace",
                "arguments": {
                    "operation": "python",
                    "code": "from pathlib import Path\n"
                    "source = next(path for path in Path('../../../inputs').rglob('*') if path.is_file())\n"
                    "Path('result.jsonl').write_bytes(source.read_bytes())",
                },
            },
        }
    )
    document["edges"] = [{"source": "data_0", "output": "data", "target": "copy", "input": "data"}]
    document["outputs"] = {"copy": {"node": "copy", "port": "data"}}
    research_experiments.revise(
        experiment, expected_version=1, document=document, request_key="python-copy"
    )
    parent = research_experiments.start(
        experiment, user, revision=2, request_key="python-copy", budget={}
    )
    lead = parent.agents.get(parent__isnull=True)
    invoke(lead, "experiment", {"operation": "run", "revision": 2})
    run = experiment_dispatch.owned(parent).get()
    worker = run.agents.get(parent__isnull=True)
    invoke(worker, "inspect_source", {"cell": str(private.source.pk), "export": True})
    experiment_engine.advance(run.pk)
    node = run.execution.nodes.get(node="copy")
    assert node.action_id, node.error
    assert settle(native_workspace, str(node.action_id))["exit_code"] == 0
    experiment_engine.advance(run.pk)
    run.refresh_from_db()
    node.refresh_from_db()
    assert run.state == "completed", (run.result, node.error)
    artifact = research.accessible_artifact(parent, node.outputs["data"]["artifact"])
    assert hidden in research.artifact_bytes(artifact, limit=32000).decode()
    before = invoke(lead, "inspect_action", {"action": str(artifact.pk), "limit": 32000})
    assert hidden in before.result["text"]
    assert invoke(lead, "fetch_artifact", {"artifact": str(artifact.pk)}).result["bytes"] > 0
    if historical:
        artifact.metadata = {**artifact.metadata, "source_cells": []}
        artifact.save(update_fields=["metadata"])
        artifact.action.result = research.artifact_record(artifact)
        artifact.action.save(update_fields=["result"])
        node.action.result.pop("source_cells", None)
        node.action.save(update_fields=["result"])
    seal_preparation_source(private, "seal-python-source")

    assert not research_evidence.artifacts(parent).filter(pk=artifact.pk).exists()
    with pytest.raises(InputValidationError):
        invoke(lead, "fetch_artifact", {"artifact": str(artifact.pk)})
    after = invoke(lead, "inspect_action", {"action": str(artifact.pk), "limit": 32000})
    reopened = invoke(lead, "inspect_action", {"action": str(before.pk), "limit": 32000})
    assert hidden not in json.dumps(after.result)
    assert hidden not in json.dumps(reopened.result)
    assert hidden not in json.dumps(research_agent.tool_content(before))
    history = invoke(lead, "history", {"tool": "inspect_action", "query": hidden})
    assert history.result["actions"] == []
    assert hidden in research.artifact_bytes(artifact, limit=32000).decode()
    before.refresh_from_db()
    assert hidden in before.result["text"]


@pytest.mark.parametrize("disposition", ["stop", "revoked", "deadline", "mandate"])
@pytest.mark.parametrize("boundary", ["app", "name"])
def test_workspace_creation_rechecks_authority_after_provider_lookup(
    native_workspace, fake_modal, monkeypatch, disposition, boundary
):
    work, lead = assignment()
    entered, release = Event(), Event()
    provider = modal.App if boundary == "app" else modal.Sandbox
    method = "lookup" if boundary == "app" else "from_name"
    lookup = getattr(provider, method)

    def held_lookup(*args, **kwargs):
        entered.set()
        assert release.wait(20)
        return lookup(*args, **kwargs)

    monkeypatch.setattr(provider, method, held_lookup)
    monkeypatch.setattr("overbae.tasks.research.settle_stop.delay", lambda *_: None)
    with in_worker(lambda: research_workspace.attach(lead)) as future:
        try:
            assert entered.wait(20)
            if disposition == "stop":
                research.stop(work)
            elif disposition == "revoked":
                ProjectMembership.objects.filter(
                    project=work.project, user=work.created_by
                ).delete()
            elif disposition == "deadline":
                work.deadline = timezone.now() - timedelta(seconds=1)
                work.save(update_fields=["deadline"])
            else:
                work.execution_mandate["families"].remove("prepare")
                work.save(update_fields=["execution_mandate"])
        finally:
            release.set()
        with pytest.raises(InputValidationError):
            future.result(timeout=20)
    lead.refresh_from_db()
    lease = lead.actions.get(tool="workspace_lease")
    assert not fake_modal.sandboxes
    assert lease.state == "completed"
    assert lease.cost_usd == 0
    assert lease.result["not_submitted"]
    assert not lead.workspace["creation_started"]
    assert lead.workspace["stopped_at"]
    if disposition == "revoked":
        ProjectMembership.objects.create(project=work.project, user=work.created_by)
        restored = research_workspace.attach(lead)
        lead.refresh_from_db()
        lease.refresh_from_db()
        assert lead.workspace["generation"] == lease.arguments["generation"] + 1
        assert lead.workspace["lease"] != str(lease.pk)
        assert lead.workspace["sandbox"] == restored.object_id
        assert lease.state == "completed" and lease.result["not_submitted"]
        assert len(fake_modal.sandboxes) == 1
        assert research_workspace.stop(lead)


def test_workspace_stop_reconciles_unknown_creation_without_initialization(
    native_workspace, fake_modal, monkeypatch
):
    work, lead = assignment()
    monkeypatch.setattr("overbae.tasks.research.settle_stop.delay", lambda *_: None)
    fake_modal.sandbox_create_error = TimeoutError("Creation acknowledgement lost")
    with pytest.raises(TimeoutError):
        research_workspace.attach(lead)
    lead.refresh_from_db()
    name, environment = lead.workspace["name"], lead.workspace["environment"]
    sandbox = next(iter(fake_modal.sandboxes.values()))
    assert "sandbox" not in lead.workspace
    research.stop(work)
    fake_modal.sandbox_lookup_error = NotFoundError("Original creation is unresolved")
    assert not research_workspace.stop(lead)
    lead.refresh_from_db()
    lease = lead.actions.get(tool="workspace_lease")
    assert lease.state == "running"
    assert lease.cost_usd is None
    assert "stopped_at" not in lead.workspace
    assert "exit_code" not in lead.workspace
    fake_modal.sandbox_lookup_error = None
    assert research_workspace.stop(lead)
    lead.refresh_from_db()
    lease.refresh_from_db()
    assert lead.workspace["sandbox"] == sandbox.object_id
    assert (lead.workspace["name"], lead.workspace["environment"]) == (name, environment)
    assert lead.workspace["exit_code"] == sandbox.exit_code == 137
    assert lease.state == "completed"
    assert "not_submitted" not in lease.result
    assert len(fake_modal.sandboxes) == 1
    assert not [call for call in fake_modal.log if call[0] == "sandbox_exec"]


def test_workspace_creation_ack_after_stop_keeps_original_exit_receipt(
    native_workspace, fake_modal, monkeypatch
):
    work, lead = assignment()
    entered, release = Event(), Event()
    create = modal.Sandbox.create

    def held_ack(*args, **kwargs):
        sandbox = create(*args, **kwargs)
        entered.set()
        assert release.wait(20)
        return sandbox

    monkeypatch.setattr(modal.Sandbox, "create", held_ack)
    monkeypatch.setattr("overbae.tasks.research.settle_stop.delay", lambda *_: None)
    with in_worker(lambda: research_workspace.attach(lead)) as future:
        try:
            assert entered.wait(20)
            research.stop(work)
            assert research_workspace.stop(lead)
        finally:
            release.set()
        with pytest.raises(InputValidationError):
            future.result(timeout=20)
    lead.refresh_from_db()
    sandbox = next(iter(fake_modal.sandboxes.values()))
    lease = lead.actions.get(tool="workspace_lease")
    assert lead.workspace["sandbox"] == sandbox.object_id
    assert lead.workspace["exit_code"] == sandbox.exit_code == 137
    assert lease.state == "completed"
    assert lease.result["stopped_at"] == lead.workspace["stopped_at"]
    assert len(fake_modal.sandboxes) == 1
    assert not [call for call in fake_modal.log if call[0] == "sandbox_exec"]


def test_workspace_staging_rechecks_after_file_transfer_before_execution(
    native_workspace, fake_modal, monkeypatch
):
    work, lead = assignment()
    sandbox = research_workspace.attach(lead)
    entered, release = Event(), Event()
    write = sandbox.filesystem.write_bytes

    def held_write(*args, **kwargs):
        write(*args, **kwargs)
        entered.set()
        assert release.wait(20)

    monkeypatch.setattr(sandbox.filesystem, "write_bytes", held_write)
    monkeypatch.setattr("overbae.tasks.research.settle_stop.delay", lambda *_: None)
    before = len(fake_modal.log)
    with in_worker(
        lambda: research_workspace.stage(lead, "input.json", b"private rows", sandbox=sandbox)
    ) as future:
        try:
            assert entered.wait(20)
            research.stop(work)
        finally:
            release.set()
        with pytest.raises(InputValidationError):
            future.result(timeout=20)
    assert not (native_workspace / "inputs/input.json").exists()
    assert not [call for call in fake_modal.log[before:] if call[0] == "sandbox_exec"]
    assert research_workspace.stop(lead)


@pytest.mark.parametrize("operation", ["write", "python", "reset"])
def test_workspace_new_rpc_rechecks_current_authority_on_a_retained_sandbox(
    native_workspace, fake_modal, monkeypatch, operation
):
    work, lead = assignment()
    sandbox = research_workspace.attach(lead)
    request = Workspace(operation=operation, code="print('new work')", path="new.txt", text="new")
    action = research.claim(lead, "queued-rpc", "workspace", request.model_dump(mode="json"))
    monkeypatch.setattr("overbae.tasks.research.settle_stop.delay", lambda *_: None)
    research.stop(work)
    before = len(fake_modal.log)
    with pytest.raises(InputValidationError):
        research_workspace.execute(action, request, sandbox=sandbox)
    assert not [call for call in fake_modal.log[before:] if call[0] == "sandbox_exec"]
    assert not (native_workspace / "work/new.txt").exists()
    assert research_workspace.stop(lead)


def test_workspace_terminal_observation_and_stop_do_not_start_a_replacement(
    native_workspace, fake_modal, monkeypatch
):
    work, lead = assignment()
    action = invoke(lead, "workspace", {"operation": "python", "code": "print('original')"})
    sandbox = next(iter(fake_modal.sandboxes.values()))
    original = settle(native_workspace, str(action.pk))
    monkeypatch.setattr("overbae.tasks.research.settle_stop.delay", lambda *_: None)
    research.stop(work)
    result = research_workspace.checked_rpc(
        lead, sandbox, {"operation": "status", "execution": str(action.pk)}
    )
    assert result["output"] == original["output"]
    assert result["state"] == "completed"
    assert research_workspace.stop(lead)
    status = Workspace(operation="status", execution=action.pk)
    read = research_workspace.execute(action, status)
    assert read["state"] == "unknown"
    assert read["reason"] == "workspace_exited"
    assert len(fake_modal.sandboxes) == 1
    lead.refresh_from_db()
    assert lead.workspace["exit_code"] == 137


def test_workspace_report_retention_remains_readable_under_selection_lock(
    native_workspace, fake_modal
):
    work, lead = assignment()
    invoke(lead, "workspace", {"operation": "write", "path": "report.txt", "text": "Safe report"})
    work.result = {**work.result, "selection_locked": timezone.now().isoformat()}
    work.save(update_fields=["result"])
    before = len(fake_modal.log)
    retained = invoke(
        lead, "retain_artifact", {"kind": "report", "path": "report.txt", "title": "Report"}
    )
    artifact = research.accessible_artifact(work, retained.result["id"])
    assert research.artifact_bytes(artifact, limit=100) == b"Safe report"
    assert not any(
        call[0] == "sandbox_exec" and call[2][-1] == "ensure" for call in fake_modal.log[before:]
    )
    assert research_workspace.stop(lead)
    assert len(fake_modal.sandboxes) == 1


@pytest.mark.parametrize(
    "disposition", ["model_call_limit", "model_provider_unavailable", "model_provider_rejected"]
)
def test_pinned_python_next_node_and_output_collection_continue_under_decision_limits(
    native_workspace, fake_modal, monkeypatch, disposition
):
    experiment, user = flow()
    document = deepcopy(experiment.revisions.get(number=1).document)
    document["nodes"] += [
        {
            "id": name,
            "kind": "transform",
            "title": name,
            "position": {"x": 300 * index, "y": 0},
            "config": {"outputs": {"data": {"path": "result.json", "kind": "data"}}},
            "operation": {
                "tool": "workspace",
                "arguments": {
                    "operation": "python",
                    "code": f"from pathlib import Path\nPath('result.json').write_text({name!r})",
                },
            },
        }
        for index, name in enumerate(("first", "second"), start=1)
    ]
    document["edges"] = [
        {"source": "data_0", "output": "data", "target": "first", "input": "data"},
        {"source": "first", "output": "data", "target": "second", "input": "data"},
    ]
    document["outputs"] = {"data": {"node": "second", "port": "data"}}
    research_experiments.revise(
        experiment, expected_version=2, document=document, request_key="limited-python"
    )
    controller = research_experiments.start(
        experiment, user, revision=3, request_key="python-controller", budget={}
    )
    monkeypatch.setattr("overbae.tasks.research.advance_flow.delay", lambda *_: None)
    allocation = invoke(
        controller.agents.get(parent__isnull=True),
        "experiment",
        {"operation": "run", "revision": 3, "max_seconds": 600},
    )
    run = ResearchAssignment.objects.get(pk=allocation.result["run"])
    if disposition == "model_call_limit":
        exhaust_controller(controller)
    else:
        controller.state, controller.result = "blocked", {"reason": disposition}
        controller.save(update_fields=["state", "result"])
        lead = controller.agents.get(parent__isnull=True)
        lead.state, lead.result = "blocked", {"provider_probe": True}
        lead.save(update_fields=["state", "result"])
    scope = run.execution.scopes.get(parent__isnull=True)
    first = run.execution.nodes.get(node="first")
    for _ in range(3):
        experiment_engine.execute(
            {"execution": str(run.pk), "ready": experiment_engine.inspect_scope(scope)}
        )
        first.refresh_from_db()
        if first.action_id:
            break
    assert first.state == "waiting", first.error
    retained = first.action
    sandbox = research_workspace.existing(retained.agent)
    request = Workspace.model_validate(retained.arguments)
    before = len(fake_modal.log)
    with execution_mandates.continuing_node(retained):
        with pytest.raises(InputValidationError):
            research_workspace.checked_rpc(
                retained.agent,
                sandbox,
                {
                    "operation": "submit",
                    "execution": str(retained.pk),
                    "code": "print('changed code')",
                    "timeout": request.timeout,
                },
            )
        authored = research.claim(
            retained.agent,
            "unauthorized-extra-python",
            "workspace",
            Workspace(operation="python", code="print('new action')").model_dump(mode="json"),
        )
        with pytest.raises(InputValidationError):
            research_workspace.checked_rpc(
                retained.agent,
                sandbox,
                {
                    "operation": "submit",
                    "execution": str(authored.pk),
                    "code": "print('new action')",
                    "timeout": 120,
                },
            )
    assert not [call for call in fake_modal.log[before:] if call[0] == "sandbox_exec"]
    # The refused request is not part of the retained flow and must not block its settlement.
    research.complete(authored, {"error": "Refused by current authority"}, cost=0)
    for _ in range(6):
        experiment_engine.advance(run.pk)
        run.refresh_from_db()
        if run.state != "running":
            break
    assert run.state == "completed", run.result
    assert set(run.execution.nodes.values_list("state", flat=True)) == {"completed"}
    artifact = research.accessible_artifact(run, run.result["outputs"]["data"]["artifact"])
    assert research.artifact_bytes(artifact, limit=100) == b"second"
    assert len(fake_modal.sandboxes) == 1
    assert not ResearchAction.objects.filter(
        agent__assignment__in=[controller, run], tool__in=["model", "review_model"]
    ).exists()


def test_workspace_stop_during_initialization_cannot_publish_a_ready_session(
    native_workspace, fake_modal, monkeypatch
):
    work, lead = assignment()
    entered, release = Event(), Event()
    transport = fake_modal.sandbox_exec_handler

    def held_initialization(*args, **kwargs):
        result = transport(*args, **kwargs)
        if args[-1] == "ensure":
            entered.set()
            assert release.wait(20)
        return result

    fake_modal.sandbox_exec_handler = held_initialization
    monkeypatch.setattr("overbae.tasks.research.settle_stop.delay", lambda *_: None)
    with in_worker(lambda: research_workspace.attach(lead)) as future:
        try:
            assert entered.wait(20)
            research.stop(work)
            assert research_workspace.stop(lead)
        finally:
            release.set()
        with pytest.raises(InputValidationError):
            future.result(timeout=20)
    lead.refresh_from_db()
    assert lead.workspace["initialization_pending"]
    assert lead.workspace["stopped_at"]
    assert lead.workspace["exit_code"] == 137
    assert lead.actions.get(tool="workspace_lease").state == "completed"
    assert len(fake_modal.sandboxes) == 1


def test_workspace_interrupt_after_stop_uses_only_the_retained_execution(
    native_workspace, fake_modal, monkeypatch
):
    work, lead = assignment()
    sandbox = research_workspace.attach(lead)
    request = Workspace(operation="python", code="import time; time.sleep(60)")
    action = research.claim(lead, "active-python", "workspace", request.model_dump(mode="json"))
    result = research_workspace.checked_rpc(
        lead,
        sandbox,
        {
            "operation": "submit",
            "execution": str(action.pk),
            "code": request.code,
            "timeout": request.timeout,
        },
    )
    assert result["state"] in {"accepted", "running"}
    monkeypatch.setattr("overbae.tasks.research.settle_stop.delay", lambda *_: None)
    research.stop(work)
    research_workspace.checked_rpc(
        lead, sandbox, {"operation": "interrupt", "execution": str(action.pk)}
    )
    assert settle(native_workspace, str(action.pk))["state"] == "completed"
    assert research_workspace.stop(lead)
    assert len(fake_modal.sandboxes) == 1


def test_workspace_allocation_uses_the_action_journal_lock_order(native_workspace):
    experiment, user, _ = setup_experiment()
    work = start(experiment, user)
    lead = work.agents.get(parent__isnull=True)
    begin, awaiting_experiment = Event(), Event()

    def attach():
        assert begin.wait(20)

        def observe(execute, sql, params, many, context):
            if "FOR UPDATE" in sql and f'"{ResearchExperiment._meta.db_table}"' in sql:
                awaiting_experiment.set()
            return execute(sql, params, many, context)

        with connection.execute_wrapper(observe):
            return research_workspace.attach(lead)

    with in_worker(attach) as worker:
        try:
            with transaction.atomic():
                ResearchExperiment.objects.select_for_update(of=("self",)).get(pk=experiment.pk)
                begin.set()
                assert awaiting_experiment.wait(20)
                # A reversed allocator holds the assignment while awaiting our experiment.
                # Bound the failure instead of allowing the worker/owner cycle to hang.
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '1500ms'")
                action = research.claim(lead, "concurrent-owner", "remember", {"text": "Retained"})
                assert action.state == "pending"
                research.complete(action, {"retained": True}, cost=0)
        finally:
            begin.set()
        sandbox = worker.result(timeout=20)
    lead.refresh_from_db()
    assert lead.workspace["sandbox"] == sandbox.object_id
    assert lead.actions.filter(tool="workspace_lease").count() == 1
    assert research_workspace.stop(lead)


def artifact_context_flow(settings, tmp_path, native_workspace):
    initial, values = campaign_setup(settings, tmp_path)
    hidden = "withheld-artifact-context-683170"
    private = Dataset.objects.create(project=initial.project, name="Private notes", intent="train")
    land.land_rows(private, [decision(hidden, i) for i in range(20)], user=initial.created_by)
    private.refresh_from_db()
    owner = research.create(
        initial.project,
        user=initial.created_by,
        request_key="artifact-context-observer",
        objective="Inspect retained output evidence",
        task={"deliverable": "Output evidence"},
        context_roots=[f"cell:{values['train_cell']}", f"cell:{private.source.pk}"],
        budget={},
    )
    lead = owner.agents.get(parent__isnull=True)
    inspected = invoke(lead, "inspect_source", {"cell": str(private.source.pk)})
    assert hidden in json.dumps(inspected.result)
    reader = specialist(lead, "artifact-context-reader")
    experiment = research_experiments.create(
        initial.project,
        initial.created_by,
        name="Retained source notes",
        objective="Preserve inspected source notes",
        cells=[values["train_cell"], private.source.pk],
        request_key="artifact-context-flow",
    )
    document = deepcopy(experiment.revisions.get(number=1).document)
    document["nodes"].append(
        {
            "id": "notes",
            "kind": "transform",
            "title": "Retain notes",
            "position": {"x": 400, "y": 0},
            "config": {
                "outputs": {
                    "data": {
                        "path": "notes.jsonl",
                        "kind": "data",
                        "title": f"Notes about {hidden}",
                        "metadata": {"sample": decision(hidden, 0)["input"]},
                    }
                }
            },
            "operation": {
                "tool": "workspace",
                "arguments": {
                    "operation": "python",
                    "code": "from pathlib import Path\n"
                    "source = next(path for path in Path('../../../inputs').rglob('*') if path.is_file())\n"
                    "Path('notes.jsonl').write_bytes(source.read_bytes())",
                },
            },
        }
    )
    document["edges"] = [{"source": "data_0", "output": "data", "target": "notes", "input": "data"}]
    document["outputs"] = {"notes": {"node": "notes", "port": "data"}}
    research_experiments.revise(
        experiment, expected_version=1, document=document, request_key="artifact-context-definition"
    )
    parent = research_experiments.start(
        experiment, initial.created_by, revision=2, request_key="artifact-context-start", budget={}
    )
    invoke(
        parent.agents.get(parent__isnull=True), "experiment", {"operation": "run", "revision": 2}
    )
    run = experiment_dispatch.owned(parent).get()
    invoke(
        run.agents.get(parent__isnull=True),
        "inspect_source",
        {"cell": str(private.source.pk), "export": True},
    )
    experiment_engine.advance(run.pk)
    node = run.execution.nodes.get(node="notes")
    assert node.action_id, node.error
    assert settle(native_workspace, str(node.action_id))["exit_code"] == 0
    experiment_engine.advance(run.pk)
    node.refresh_from_db()
    artifact = research.accessible_artifact(parent, node.outputs["data"]["artifact"])
    assert hidden in research.artifact_bytes(artifact, limit=32000).decode()
    assert str(private.source.pk) in research_evidence.artifact_sources(artifact)
    public_owner = research.create(
        initial.project,
        user=initial.created_by,
        request_key="public-artifact-context",
        objective="Retain public evidence",
        task={"deliverable": "Public notes"},
        context_roots=[f"cell:{values['train_cell']}"],
        budget={},
    )
    control_action = research.claim(
        public_owner.agents.get(parent__isnull=True), "independent-notes", "artifact", {}
    )
    control = research.retain(
        control_action,
        Artifact(
            path="independent.txt",
            title="Independent notes",
            kind="report",
            metadata={"sample": "public"},
        ),
        b"Independent notes",
        source_cells=[values["train_cell"]],
    )
    research.complete(control_action, research.artifact_record(control), cost=0)
    return initial, values, private, reader, node, artifact, control, hidden


@pytest.mark.covers("privacy")
def test_artifact_context_labels_and_metadata_recheck_sources(settings, tmp_path, native_workspace):
    _, _, private, reader, node, artifact, control, hidden = artifact_context_flow(
        settings, tmp_path, native_workspace
    )
    requests = [
        {"operation": "search", "kind": "research_artifact"},
        {
            "operation": "traverse",
            "reference": f"node_execution:{node.pk}",
            "direction": "outgoing",
            "relationship": "produces",
            "kind": "research_artifact",
        },
        {"operation": "read", "reference": f"research_artifact:{artifact.pk}", "path": "/metadata"},
    ]
    cached = [invoke(reader, "explore_context", request) for request in requests]
    assert all(hidden in json.dumps(item.result) for item in cached)
    retained = deepcopy([(item.result, item.arguments) for item in cached])
    artifact_record = deepcopy(research.artifact_record(artifact))
    seal_preparation_source(private, "seal-artifact-context-source")
    for query, old in zip(requests, cached, strict=True):
        current = invoke(reader, "explore_context", query)
        assert hidden not in json.dumps(current.result)
        assert hidden not in json.dumps(research_agent.tool_content(current))
        assert hidden not in json.dumps(research_agent.tool_content(old))
    control_page = invoke(
        reader,
        "explore_context",
        {"operation": "read", "reference": f"research_artifact:{control.pk}"},
    )
    assert "Independent notes" in json.dumps(research_agent.tool_content(control_page))
    for item, saved in zip(cached, retained, strict=True):
        item.refresh_from_db()
        assert (item.result, item.arguments) == saved
    artifact.refresh_from_db()
    assert research.artifact_record(artifact) == artifact_record
    assert hidden in research.artifact_bytes(artifact, limit=32000).decode()


@pytest.mark.covers("privacy")
def test_campaign_context_projects_artifacts_reached_through_public_input(
    settings, tmp_path, native_workspace
):
    initial, values, private, _, node, artifact, _, hidden = artifact_context_flow(
        settings, tmp_path, native_workspace
    )
    before = training_campaigns.create(
        initial.project,
        user=initial.created_by,
        **{**values, "request_key": "artifact-context-before"},
    )
    references = {item["reference"] for item in before.context.manifest["nodes"]}
    assert {f"node_execution:{node.pk}", f"research_artifact:{artifact.pk}"} <= references
    retained = deepcopy(before.context.manifest)
    assert hidden in context_graph.canonical(retained)
    seal_preparation_source(private, "seal-artifact-campaign-context-source")
    after = training_campaigns.create(
        initial.project,
        user=initial.created_by,
        **{**values, "request_key": "artifact-context-after"},
    )
    for campaign in (before, after):
        assert f"research_artifact:{artifact.pk}" in {
            item["reference"] for item in campaign.context.manifest["nodes"]
        }
        episode = training_campaign_agent.claim(campaign)
        assert episode is not None
        assert hidden not in context_graph.canonical(episode.input["context"])
        assert values["train_cell"] in context_graph.canonical(episode.input["context"])
    before.context.refresh_from_db()
    assert before.context.manifest == retained
    artifact.refresh_from_db()
    assert hidden in artifact.title and hidden in json.dumps(artifact.metadata)
