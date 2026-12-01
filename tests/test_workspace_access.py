import io
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_research_experiments import setup_experiment, start
from test_research_request_edits import invoke

from agent_runtime.session import Session, kernel_environment
from overbae.core.errors import InputValidationError
from overbae.models import Dataset
from overbae.models.mcp_connection import McpConnection
from overbae.services import experiment_conversation, research, research_agent

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]

ACCESS = {"purpose": "Download the training set", "hosts": ["huggingface.co"]}


@pytest.fixture
def workspace(fake_modal):
    def transport(*args, sandbox, **kwargs):
        if args[0] == "stat":
            data = sandbox.files.get(args[-1])
            return SimpleNamespace(
                stdout=io.StringIO("" if data is None else str(len(data))),
                stderr=io.StringIO(),
                wait=lambda: data is None,
            )
        output = "1\t/workspace" if args[0] == "du" else "{}"
        return SimpleNamespace(stdout=io.StringIO(output), stderr=io.StringIO(), wait=lambda: 0)

    fake_modal.sandbox_exec_handler = transport
    return fake_modal


def running_lead():
    experiment, user, _ = setup_experiment()
    run = start(experiment, user)
    return experiment, user, run.agents.get(parent__isnull=True)


def write(lead):
    invoke(lead, "workspace", {"operation": "write", "path": "notes.md", "text": "x"})
    lead.refresh_from_db()
    return lead.workspace["sandbox"]


def decide(experiment, user, lead, request, **reply):
    experiment_conversation.send(experiment, user, question=request.pk, **reply)
    assert research_agent.prepare(lead)
    lead.refresh_from_db()
    return lead


def test_approved_access_restarts_the_workspace_with_network_and_the_named_credential(workspace):
    experiment, user, lead = running_lead()
    McpConnection.objects.create(
        project=experiment.project,
        name="huggingface",
        endpoint="https://huggingface.co/mcp",
        token="hf_access_secret",
    )
    closed = workspace.sandboxes[write(lead)]
    assert closed.options["block_network"] and closed.options["secrets"] == []
    request, _ = invoke(lead, "request_access", ACCESS | {"credentials": ["huggingface"]})
    row = next(row for row in experiment_conversation.conversation(experiment) if row.get("access"))
    assert row["status"] == "question_pending" and row["approved"] is None
    lead = decide(experiment, user, lead, request, text="Approved", approved=True, request_key="a")
    opened = workspace.sandboxes[write(lead)]
    assert closed.exit_code is not None
    assert opened.options["block_network"] is False
    assert [secret.values for secret in opened.options["secrets"]] == [
        {"OVERMIND_NETWORK": "1", "HF_TOKEN": "hf_access_secret"}
    ]
    row = next(row for row in experiment_conversation.conversation(experiment) if row.get("access"))
    assert row["status"] == "question_answered" and row["approved"] is True


@pytest.mark.parametrize("reply", [{"approved": False}, {}])
def test_access_stays_closed_unless_the_user_approves(workspace, reply):
    experiment, user, lead = running_lead()
    request, _ = invoke(lead, "request_access", ACCESS)
    lead = decide(
        experiment, user, lead, request, text="Use project data", request_key="d", **reply
    )
    assert workspace.sandboxes[write(lead)].options["block_network"] is True
    row = next(row for row in experiment_conversation.conversation(experiment) if row.get("access"))
    assert row["approved"] is False


def test_a_later_denial_closes_an_approved_workspace(workspace):
    experiment, user, lead = running_lead()
    first, _ = invoke(lead, "request_access", ACCESS)
    lead = decide(experiment, user, lead, first, text="Approved", approved=True, request_key="a")
    opened = workspace.sandboxes[write(lead)]
    second, _ = invoke(lead, "request_access", ACCESS | {"hosts": ["example.org"]})
    lead = decide(experiment, user, lead, second, text="No", approved=False, request_key="d")
    assert workspace.sandboxes[write(lead)].options["block_network"] is True
    assert opened.exit_code is not None


def test_access_request_refuses_a_credential_the_project_has_not_connected():
    _, _, lead = running_lead()
    with pytest.raises(InputValidationError, match="not connected"):
        invoke(lead, "request_access", ACCESS | {"credentials": ["huggingface"]})


def test_workspace_file_lands_as_one_project_dataset_the_agent_can_read(
    workspace, tmp_path, settings, django_capture_on_commit_callbacks
):
    settings.MEDIA_ROOT = str(tmp_path)
    experiment, _, lead = running_lead()
    sandbox = workspace.sandboxes[write(lead)]
    sandbox.files["/workspace/work/data/rows.jsonl"] = b'{"input": "a"}\n{"input": "b"}\n'
    arguments = {"path": "data/rows.jsonl", "name": "Downloaded rows"}
    with django_capture_on_commit_callbacks(execute=True):
        _, result = invoke(lead, "import_dataset", arguments)
    assert result["rows"] == 2 and result["state"] == "landing"
    dataset = Dataset.objects.get(pk=result["dataset"])
    assert dataset.project_id == experiment.project_id and dataset.name == "Downloaded rows"
    _, landed = invoke(lead, "import_dataset", arguments)
    assert landed["dataset"] == result["dataset"] and landed["state"] == "landed"
    assert Dataset.objects.filter(name="Downloaded rows").count() == 1
    _, source = invoke(lead, "inspect_source", {"cell": landed["cell"]})
    assert [row["input"] for row in source["rows"]] == ["a", "b"]
    with pytest.raises(InputValidationError, match="not a file"):
        invoke(lead, "import_dataset", arguments | {"path": "missing.jsonl"})
    with pytest.raises(InputValidationError, match="relative"):
        invoke(lead, "import_dataset", arguments | {"path": "/etc/passwd.csv"})


def test_kernel_reaches_the_network_and_its_credential_only_in_an_approved_sandbox(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("HF_TOKEN", "hf_access_secret")
    monkeypatch.delenv("OVERMIND_NETWORK", raising=False)
    closed = kernel_environment(tmp_path)
    assert closed["HF_HUB_OFFLINE"] == "1" and "HF_TOKEN" not in closed
    monkeypatch.setenv("OVERMIND_NETWORK", "1")
    opened = kernel_environment(tmp_path)
    assert opened["HF_TOKEN"] == "hf_access_secret" and "HF_HUB_OFFLINE" not in opened


def test_a_terminal_job_and_the_later_reads_of_it_are_one_terminal_showing_the_newest_output():
    experiment, _, lead = running_lead()
    command = "hf download jerryyan/mle-traj-v1 --repo-type dataset"
    download = research.claim(
        lead, "download", "workspace", {"operation": "terminal", "command": command}
    )
    analysis = research.claim(lead, "analysis", "workspace", {"operation": "python", "code": "1"})
    research.complete(analysis, {"state": "completed", "exit_code": 0, "output": ""}, cost=0)

    def shown():
        rows = [
            row
            for row in experiment_conversation.conversation(experiment)
            if row["role"] == "activity"
        ]
        # A python cell stays an ordinary step.
        assert [row["tool"] for row in rows] == ["terminal", "python"] and "terminal" not in rows[1]
        return rows[0]["text"], rows[0]["status"], rows[0]["terminal"]

    assert shown() == (command, "preparing", {"output": "", "truncated": False})
    running = {"state": "running", "started_at": 100.0, "tail_truncated": False}
    research.complete(download, running | {"tail": "10%"}, cost=0)
    assert shown()[1] == "running" and shown()[2]["started_at"] == 100000
    read = {"operation": "status", "execution": str(download.pk)}
    research.complete(
        research.claim(lead, "first", "workspace", read), running | {"tail": "60%"}, cost=0
    )
    assert shown()[2]["output"] == "60%"
    finished = {"state": "completed", "exit_code": 1, "finished_at": 130.5, "tail": "Disk full"}
    research.complete(research.claim(lead, "second", "workspace", read), running | finished, cost=0)
    _, status, terminal = shown()
    assert status == "failed"
    assert (terminal["output"], terminal["exit_code"], terminal["duration_ms"]) == (
        "Disk full",
        1,
        30500,
    )


def test_terminal_takes_a_long_timeout_that_a_python_cell_may_not():
    _, _, lead = running_lead()
    with pytest.raises(Exception, match="Only a terminal job"):
        invoke(lead, "workspace", {"operation": "python", "code": "1", "timeout": 3600})


@pytest.fixture
def session(tmp_path, monkeypatch):
    # The supervisor's kernel is not under test: a terminal job is its own process.
    monkeypatch.setattr(Session, "start_kernel", lambda self: None)
    return Session(tmp_path)


def settled(session, execution):
    deadline = time.monotonic() + 20
    while (status := session.handle({"operation": "status", "execution": execution}))[
        "state"
    ] == "running":
        assert time.monotonic() < deadline
        time.sleep(0.05)
    return status


def test_a_terminal_job_outlives_its_call_and_reports_what_it_drew(session):
    execution = str(uuid4())
    request = {
        "operation": "start",
        "execution": execution,
        "command": "printf ' 10%%\\r100%%\\n'; echo done >&2; exit 3",
        "timeout": 30,
    }
    assert session.handle(request)["state"] == "running"
    status = settled(session, execution)
    assert (status["exit_code"], status["tail"], status["tail_truncated"]) == (
        3,
        "100%\ndone\n",
        False,
    )
    # The same request is a read of the same job, never a second run.
    assert session.handle(request)["exit_code"] == 3
    with pytest.raises(ValueError, match="conflicts"):
        session.handle(request | {"command": "true"})


def test_interrupt_stops_a_terminal_job_and_its_children(session):
    execution = str(uuid4())
    session.handle(
        {"operation": "start", "execution": execution, "command": "sleep 60 & wait", "timeout": 90}
    )
    assert session.health()["active"] == execution
    session.handle({"operation": "interrupt", "execution": execution})
    status = settled(session, execution)
    assert status["reason"] == "interrupted" and status["exit_code"] != 0
    assert session.health()["active"] is None
