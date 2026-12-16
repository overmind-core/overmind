import json
from copy import deepcopy
from datetime import timedelta
from threading import Event

import modal
import pytest
from django.db import connection, transaction
from django.utils import timezone
from factories import decision_campaign, decision_row
from fakes.modal import FakeProcess
from modal.exception import NotFoundError
from test_execution_settlement import in_worker
from test_experiment_engine import exhaust_controller, flow
from test_research_team import assignment, invoke, specialist
from test_workshop_session import session as session
from test_workshop_session import settle

from agent_runtime.session import ensure, file_request, request, stage_input
from overbae.core.errors import InputValidationError
from overbae.models import (
    Dataset,
    ProjectMembership,
    ResearchAction,
    ResearchAssignment,
)
from overbae.services import (
    execution_mandates,
    experiment_dispatch,
    experiment_engine,
    research,
    research_evidence,
    research_experiments,
    research_workspace,
)
from overbae.services.datasets import land
from overbae.services.research_contract import Artifact, Workspace

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("state-machines")]


@pytest.fixture
def native_workspace(fake_modal, session):
    def local_transport(*args, sandbox, **kwargs):
        if args[0] == "du":
            return FakeProcess(0, "1\t/workspace", "")
        assert args[1:3] == ("-m", "agent_runtime.session")
        operation = args[5]

        def finish(data):
            try:
                payload = json.loads(data) if data else None
                if operation == "stage":
                    name = "/workspace/.session/transfer-" + payload["transfer"]
                    (session / ".session" / ("transfer-" + payload["transfer"])).write_bytes(
                        sandbox.files.pop(name)
                    )
                result = (
                    ensure(session)
                    if operation == "ensure"
                    else {"file": file_request, "stage": stage_input, "request": request}[
                        operation
                    ](session, payload)
                )
                return 0, json.dumps(result), ""
            except Exception as error:
                return 1, "", str(error)

        return FakeProcess(0, "", "", input_handler=finish)

    fake_modal.sandbox_exec_handler = local_transport
    return session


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
        agent__assignment__in=[controller, run], tool="model"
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
    work, lead = assignment()
    begin, awaiting_assignment = Event(), Event()

    def attach():
        assert begin.wait(20)

        def observe(execute, sql, params, many, context):
            if "FOR UPDATE" in sql and f'"{ResearchAssignment._meta.db_table}"' in sql:
                awaiting_assignment.set()
            return execute(sql, params, many, context)

        with connection.execute_wrapper(observe):
            return research_workspace.attach(lead)

    with in_worker(attach) as worker:
        try:
            with transaction.atomic():
                ResearchAssignment.objects.select_for_update(of=("self",)).get(pk=work.pk)
                begin.set()
                assert awaiting_assignment.wait(20)
                # A reversed allocator holds the agent while awaiting our assignment.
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
    initial, values = decision_campaign(settings, tmp_path)
    hidden = "withheld-artifact-context-683170"
    private = Dataset.objects.create(
        project=initial.project,
        name="Private notes",
    )
    land.land_rows(private, [decision_row(hidden, i) for i in range(20)], user=initial.created_by)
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
                        "metadata": {"sample": decision_row(hidden, 0)["input"]},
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
