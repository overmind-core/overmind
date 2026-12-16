import base64
import hashlib
import json
from datetime import timedelta
from uuid import uuid4

import pytest
from agent_fixtures import decision_response, select_operation
from django.utils import timezone
from mcp_fixtures import mcp_context
from test_workshop_agent import local_sandbox as local_sandbox
from test_workshop_session import session as session
from test_workshop_session import settle

from overbae.models import AgentAction, AgentArtifact, Dataset
from overbae.services import managed_agents, otel_collector, platform_operations
from overbae.services.agents import runtime, tasks
from overbae.services.platform_operations import lifecycle
from overbae.services.platform_operations.contracts import Caller

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


def admitted(fake_llm, *, inputs=None, code=None, ctx=None, read_input=None):
    ctx = ctx or mcp_context(["read", "write"])
    agent = next(
        a for a in managed_agents.install_specialists(ctx.project) if a.specialty == "data"
    )
    task = tasks.admit(
        ctx.project,
        ctx.user,
        source="api",
        event_key="workspace",
        objective="Retain a calculation",
        agent=agent,
        payload={},
    )
    if read_input:
        operation, arguments = read_input
        select_operation(fake_llm, task, operation)
        fake_llm.on(
            lambda request: request.schema_name == "AgentDecision",
            json.dumps(decision_response(operation=operation, parameters=arguments)),
        )
        runtime.advance(task.pk)
        source = task.runs.latest("step").action
        assert source.state == "succeeded", source.result
        current = platform_operations.OPERATIONS[operation].workspace_source(
            Caller(ctx.project, task.event.created_at, task=task), source
        )
        assert current == source.result
        inputs = [{"reference": f"action:{source.pk}", "path": "source.json"}]
    parameters = {
        "title": "Calculation",
        "inputs": inputs or [],
        "code": code
        or "from pathlib import Path\nimport json\nPath('report.txt').write_text('The answer is 42')\nPath('result.json').write_text(json.dumps({'answer':42}))",
        "outputs": [
            {
                "name": "report.txt",
                "path": "report.txt",
                "kind": "report",
                "media_type": "text/plain",
            },
            {
                "name": "result.json",
                "path": "result.json",
                "kind": "json",
                "media_type": "application/json",
            },
        ],
    }
    select_operation(fake_llm, task, "execute_workspace")
    fake_llm.on(
        lambda request: request.schema_name == "AgentDecision",
        json.dumps(decision_response(operation="execute_workspace", parameters=parameters)),
    )
    runtime.advance(task.pk)
    action = task.runs.latest("step").action
    assert action.native_state == "running", action.result
    return ctx, task, action


def test_workspace_retains_exact_outputs_after_episode_expiry_without_a_dataset(
    fake_llm, local_sandbox
):
    _, root = local_sandbox
    ctx, task, action = admitted(fake_llm)
    before = Dataset.objects.filter(project=ctx.project).count()
    task.deadline = timezone.now() - timedelta(seconds=1)
    task.save(update_fields=["deadline"])
    tasks.expire_episode(task)
    lifecycle.reconcile(action.pk)
    settle(root, str(action.pk))
    lifecycle.reconcile(action.pk)
    action.refresh_from_db()
    assert action.native_state == "succeeded", action.result
    assert Dataset.objects.filter(project=ctx.project).count() == before
    assert action.artifacts.count() == 2
    caller = Caller(ctx.project, timezone.now())
    for artifact in action.artifacts.all():
        result = platform_operations.execute(
            "inspect_agent_artifact", caller, {"artifact": str(artifact.pk)}
        )
        data = base64.b64decode(result["base64"])
        assert len(data) == artifact.size and hashlib.sha256(data).hexdigest() == artifact.sha256
    lifecycle.reconcile(action.pk)
    assert action.artifacts.count() == 2
    assert (root / "work/result.json").read_text() == '{"answer": 42}'


@pytest.mark.parametrize("kind", ["symlink", "missing", "exception"])
def test_invalid_workspace_outputs_never_publish_artifacts(fake_llm, local_sandbox, kind):
    _, root = local_sandbox
    code = {
        "symlink": "from pathlib import Path\nPath('report.txt').symlink_to('/etc/passwd')\nPath('result.json').write_text('{}')",
        "missing": "print('No declared outputs')",
        "exception": "raise ValueError('Computation failed')",
    }[kind]
    _, _, action = admitted(fake_llm, code=code)
    lifecycle.reconcile(action.pk)
    settle(root, str(action.pk))
    lifecycle.reconcile(action.pk)
    action.refresh_from_db()
    assert action.native_state == "failed", action.result
    assert not AgentArtifact.objects.filter(owner_action=action).exists()


def test_workspace_cancellation_before_provider_creation_starts_nothing(fake_llm, local_sandbox):
    cloud, _ = local_sandbox
    _, task, action = admitted(fake_llm)
    tasks.stop_task(task)
    lifecycle.reconcile(action.pk)
    action.refresh_from_db()
    assert action.native_state == "cancelled"
    assert not cloud.sandboxes
    assert not action.artifacts.exists()


def test_lost_workspace_creation_reply_reuses_the_same_provider_instance(fake_llm, local_sandbox):
    cloud, root = local_sandbox
    _, _, action = admitted(fake_llm)
    cloud.sandbox_create_error = TimeoutError("Creation reply lost")
    lifecycle.reconcile(action.pk)
    action.refresh_from_db()
    assert action.native_state == "running"
    assert not action.retained["workspace"].get("stopped_at")
    assert len(cloud.sandboxes) == 1
    cloud.sandbox_create_error = None
    lifecycle.reconcile(action.pk)
    settle(root, str(action.pk))
    lifecycle.reconcile(action.pk)
    action.refresh_from_db()
    assert action.native_state == "succeeded", action.result
    assert len(cloud.sandboxes) == 1


def test_lost_workspace_process_is_never_replaced_to_replay_unknown_code(fake_llm, local_sandbox):
    cloud, root = local_sandbox
    _, _, action = admitted(fake_llm)
    lifecycle.reconcile(action.pk)
    settle(root, str(action.pk))
    assert len(cloud.sandboxes) == 1
    sandbox = next(iter(cloud.sandboxes.values()))
    sandbox.terminate()
    lifecycle.reconcile(action.pk)
    lifecycle.reconcile(action.pk)
    action.refresh_from_db()
    assert action.native_state == "failed", action.result
    assert list(cloud.sandboxes) == [sandbox.object_id]
    assert not action.artifacts.exists()


@pytest.mark.parametrize("cleanup_retained", [True, False])
def test_uploaded_workspace_outputs_recover_after_provider_is_gone(
    fake_llm, local_sandbox, cleanup_retained
):
    cloud, root = local_sandbox
    _, _, action = admitted(fake_llm)
    lifecycle.reconcile(action.pk)
    settle(root, str(action.pk))
    claimed = lifecycle.claim(action.pk)
    observed = platform_operations.OPERATIONS["execute_workspace"].settle_action(claimed)
    assert observed.state == "succeeded"
    assert not action.artifacts.exists()
    cloud.sandboxes.clear()
    if not cleanup_retained:
        saved = claimed.retained["workspace"]
        saved.pop("stopped_at")
        saved.pop("sandbox")
        saved["expires_at"] = (timezone.now() - timedelta(seconds=1)).isoformat()
        AgentAction.objects.filter(pk=action.pk).update(retained=claimed.retained)
    AgentAction.objects.filter(pk=action.pk).update(
        native_lease_until=timezone.now() - timedelta(seconds=1)
    )
    lifecycle.reconcile(action.pk)
    action.refresh_from_db()
    assert action.native_state == "succeeded", action.result
    assert action.artifacts.count() == 2
    assert not cloud.sandboxes


def test_stale_workspace_observer_cannot_terminate_the_current_workers_sandbox(
    fake_llm, local_sandbox
):
    cloud, _ = local_sandbox
    _, _, action = admitted(fake_llm, code="import time\ntime.sleep(10)")
    lifecycle.reconcile(action.pk)
    stale = lifecycle.claim(action.pk)
    AgentAction.objects.filter(pk=action.pk).update(
        native_lease_until=timezone.now() - timedelta(seconds=1)
    )
    current = lifecycle.claim(action.pk)
    with pytest.raises(platform_operations.workspaces.ObservationClaimChangedError):
        platform_operations.OPERATIONS["execute_workspace"].settle_action(stale)
    action.refresh_from_db()
    assert action.native_claim_token == current.native_claim_token
    assert all(box.poll() is None for box in cloud.sandboxes.values())


def test_workspace_log_can_be_reconstructed_after_provider_termination(fake_llm, local_sandbox):
    cloud, root = local_sandbox
    ctx, _, action = admitted(
        fake_llm,
        code="from pathlib import Path\nprint('長' * 40000)\nPath('report.txt').write_text('done')\nPath('result.json').write_text('{}')",
    )
    lifecycle.reconcile(action.pk)
    settle(root, str(action.pk))
    lifecycle.reconcile(action.pk)
    action.refresh_from_db()
    assert action.native_state == "succeeded", action.result
    cloud.sandboxes.clear()
    caller = Caller(ctx.project, timezone.now())
    offset = 0
    data = b""
    while offset is not None:
        result = platform_operations.execute(
            "inspect_workspace", caller, {"action": str(action.pk), "offset": offset}
        )["output"]
        data += base64.b64decode(result["base64"])
        offset = result["next_offset"]
    assert hashlib.sha256(data).hexdigest() == result["sha256"]
    assert len(data) == result["size"]
    events = [json.loads(line) for line in data.decode().splitlines()]
    output = "".join(e["content"]["text"] for e in events if e["type"] == "stream")
    assert output == "長" * 40000 + "\n"


def test_trace_receipt_input_reopens_the_exact_source_before_publication(
    fake_llm, local_sandbox, trace_collector
):
    _, root = local_sandbox
    ctx = mcp_context(["read", "write"])
    trace_id, span_id = uuid4().hex, uuid4().hex[:16]
    stamp = int(timezone.now().timestamp() * 1_000_000_000)
    span = {
        "trace_id": trace_id,
        "span_id": span_id,
        "name": "answer",
        "service_name": "product",
        "start_time_ns": stamp,
        "end_time_ns": stamp + 1000,
        "attributes": {"gen_ai.input.messages": [{"role": "user", "content": "Original request"}]},
    }
    otel_collector.ingest_spans(ctx.project.pk, [span])
    _, _, action = admitted(
        fake_llm,
        ctx=ctx,
        read_input=(
            "inspect_trace_evidence",
            {"trace_id": trace_id, "span_id": span_id, "field": "model_input"},
        ),
    )
    lifecycle.reconcile(action.pk)
    action.refresh_from_db()
    assert action.native_state == "running", action.result
    settle(root, str(action.pk))
    span["attributes"] = {"gen_ai.input.messages": [{"role": "user", "content": "Changed request"}]}
    otel_collector.ingest_spans(ctx.project.pk, [span])
    lifecycle.reconcile(action.pk)
    action.refresh_from_db()
    # Publication rechecks source identity in the fenced transaction; the next observation retains failure.
    lifecycle.reconcile(action.pk)
    action.refresh_from_db()
    assert action.native_state == "failed", action.result
    assert not action.artifacts.exists()
