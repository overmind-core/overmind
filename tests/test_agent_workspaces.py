import base64
import hashlib
import json
from datetime import timedelta
from time import perf_counter
from uuid import uuid4

import pytest
from agent_fixtures import (
    admit_assignment,
    assignment_definition,
    decision_response,
    select_operation,
)
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from mcp_fixtures import mcp_context
from pydantic import ValidationError
from test_workshop_agent import local_sandbox as local_sandbox
from test_workshop_session import session as session
from test_workshop_session import settle

from overbae.core.errors import InputValidationError
from overbae.models import AgentAction, AgentArtifact, Dataset
from overbae.services import managed_agents, otel_collector, platform_operations
from overbae.services.agents import (
    findings,
    objectives,
    observations,
    plans,
    provider_messages,
    receipts,
    runtime,
    tasks,
)
from overbae.services.datasets import land, rows
from overbae.services.platform_operations import lifecycle, resources
from overbae.services.platform_operations.contracts import Caller

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


def admitted(
    fake_llm,
    *,
    inputs=None,
    code=None,
    ctx=None,
    read_input=None,
    outputs=(),
    after=(),
    deliverable="answer",
    limits=None,
):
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
        limits=limits,
        deliverable=deliverable,
        agent=agent,
        payload={},
        operations=[
            read_input[0],
            "execute_workspace",
            "inspect_workspace",
            "inspect_agent_artifact",
            "inspect_receipt",
            "inspect_handoff",
        ]
        if read_input
        else None,
    )
    if read_input:
        operation, arguments = read_input
        select_operation(fake_llm, task, operation)
        fake_llm.on(
            lambda request: request.is_agent_turn,
            decision_response(operation=operation, parameters=arguments),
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
            *(outputs or ()),
        ],
    }
    if outputs is None:
        parameters.pop("outputs")
    select_operation(fake_llm, task, "execute_workspace")
    fake_llm.on(
        lambda request: request.is_agent_turn,
        decision_response(
            operation="execute_workspace",
            parameters=parameters,
            calls=[{"operation": "execute_workspace", "parameters": parameters}, *after]
            if after
            else None,
        ),
    )
    runtime.advance(task.pk)
    action = task.runs.filter(action__operation="execute_workspace").latest("step").action
    assert action.native_state == "running", action.result
    return ctx, task, action


def test_workspace_probe_retains_logs_without_claiming_an_artifact(fake_llm, local_sandbox):
    _, root = local_sandbox
    ctx, task, action = admitted(fake_llm, code="print(6 * 7)", outputs=None)
    lifecycle.reconcile(action.pk)
    settle(root, str(action.pk))
    lifecycle.reconcile(action.pk)
    action.refresh_from_db()
    assert action.native_state == "succeeded", action.result
    execution = next(
        item for item in tasks.describe_task(task)["actions"] if item["id"] == action.pk
    )
    assert execution["result"]["source_code"] == "print(6 * 7)"
    result = platform_operations.execute(
        "inspect_workspace",
        Caller(ctx.project, timezone.now(), task=task),
        {"action": str(action.pk)},
    )
    assert result["content"]["text"].strip() == "42"
    assert not result["artifacts"]
    caller = Caller(ctx.project, task.event.created_at, task=task)
    operation = platform_operations.OPERATIONS["execute_workspace"]
    for validator, expected in [
        ("execution.completed.v1", "accepted"),
        ("artifact.retained.v1", "unavailable"),
    ]:
        result = findings.check_operation(
            caller,
            operation,
            action,
            findings.OutputSelection(
                validator=validator,
                references=[],
                validity="revalidate",
            ),
        )
        assert result.status == expected, result
    projection = operation.inspect_output(caller, action, f"action:{action.pk}")
    assert projection.projection["exit_code"] == 0
    action.result["execution"]["execution"] = str(uuid4())
    assert (
        findings.check_operation(
            caller,
            operation,
            action,
            findings.OutputSelection(
                validator="execution.completed.v1",
                references=[],
                validity="revalidate",
            ),
        ).status
        == "unavailable"
    )


@pytest.mark.parametrize("paths", [["data/result"], ["file", "file/nested"]])
def test_impossible_publication_paths_are_rejected_before_workspace_dispatch(paths):
    with pytest.raises(ValidationError):
        platform_operations.OPERATIONS["execute_workspace"].arguments.model_validate(
            {
                "title": "Check paths",
                "code": "print(42)",
                "outputs": [
                    {"path": path, "name": f"out{i}", "kind": "report"}
                    for i, path in enumerate(paths)
                ],
            }
        )


def test_forwarding_a_workspace_diagnostic_does_not_share_its_files(fake_llm, local_sandbox):
    _, sandbox = local_sandbox
    ctx, root, action = admitted(fake_llm)
    lifecycle.reconcile(action.pk)
    settle(sandbox, str(action.pk))
    lifecycle.reconcile(action.pk)
    artifact = action.artifacts.get(name="report.txt")
    child = admit_assignment(
        root,
        assignment_definition(
            root,
            root.agent,
            key="diagnostic",
            brief="Check the execution status",
            operations=[
                "execute_workspace",
                "inspect_agent_artifact",
                "inspect_workspace",
                "inspect_receipt",
            ],
        ),
    )
    fake_llm.on(
        lambda request: request.is_agent_turn,
        decision_response(
            operation="send_feedback",
            text=f"The job finished, file {artifact.pk}",
            feedback={
                "recipient": {"key": "diagnostic", "revision": 1},
                "outcome": "delivered",
                "actions": [str(action.pk)],
            },
        ),
    )
    runtime.advance(root.pk)
    assert any(
        item["input"].get("summary") == f"The job finished, file {artifact.pk}"
        for item in objectives.offered_inputs(child)["items"]
    )
    with pytest.raises(InputValidationError):
        platform_operations.execute(
            "inspect_agent_artifact",
            Caller(ctx.project, root.event.created_at, task=child),
            {"artifact": str(artifact.pk)},
        )

    reference = f"agent_artifact:{artifact.pk}"
    fake_llm.on(
        lambda request: request.is_agent_turn,
        decision_response(
            operation="send_feedback",
            text="Use this report",
            feedback={
                "recipient": {"key": "diagnostic", "revision": 1},
                "outcome": "delivered",
                "files": [reference],
            },
        ),
    )
    runtime.advance(root.pk)
    items = objectives.offered_inputs(child)["items"]
    delivered = next(
        item["input"] for item in items if item["input"].get("summary") == "Use this report"
    )
    attachment = delivered["attachments"][0]
    assert attachment["reference"] == reference and attachment["fingerprint"] == artifact.sha256
    caller = Caller(ctx.project, root.event.created_at, task=child)
    read = attachment["readback"]
    page = platform_operations.execute(read["operation"], caller, read["parameters"])
    assert page["content"]["text"] == "The answer is 42"
    other = action.artifacts.exclude(pk=artifact.pk).get()
    with pytest.raises(InputValidationError):
        platform_operations.execute("inspect_agent_artifact", caller, {"artifact": str(other.pk)})
    with pytest.raises(InputValidationError):
        receipts.reachable(child, action.pk)


def test_workspace_can_stage_and_publish_many_small_files(fake_llm, local_sandbox):
    _, sandbox = local_sandbox
    ctx = mcp_context(["read", "write"])
    dataset = Dataset.objects.create(project=ctx.project, name="Sources")
    land.land_rows(dataset, [{"input": "source", "output": "measured"}])
    cell = dataset.active_cell
    _, task, action = admitted(
        fake_llm,
        ctx=ctx,
        inputs=[
            {
                "path": f"{i}.parquet",
                "reference": f"cell:{cell.pk}",
                "fingerprint": cell.fingerprint,
            }
            for i in range(21)
        ],
        code="""from pathlib import Path
import json
sources = list((Path.cwd().parent / "inputs").glob("*.parquet"))
for source in sources:
    Path(source.stem + ".txt").write_text(str(source.stat().st_size))
Path("report.txt").write_text(str(len(sources)))
Path("result.json").write_text(json.dumps({"count": len(sources)}))""",
        outputs=[{"name": f"{i}.txt", "path": f"{i}.txt", "kind": "report"} for i in range(21)],
    )
    lifecycle.reconcile(action.pk)
    settle(sandbox, str(action.pk))
    lifecycle.reconcile(action.pk)
    action.refresh_from_db()
    assert action.native_state == "succeeded", action.result
    assert action.artifacts.count() == 23
    assert receipts.evidence_source(task, action, allow_outputs=True) == action


def test_workspace_retains_exact_outputs_after_episode_expiry_without_a_dataset(
    fake_llm, local_sandbox
):
    _, root = local_sandbox
    ctx, task, action = admitted(
        fake_llm, after=[{"operation": "search_tools", "parameters": {"query": "dataset"}}]
    )
    tail = task.runs.latest("step")
    assert tail.action.state == "succeeded" and tail.action.operation == "search_tools"
    assert tail.call_metrics["model_call"] is False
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
            "inspect_agent_artifact", caller, {"artifact": str(artifact.pk), "view": "bytes"}
        )
        data = base64.b64decode(result["base64"])
        assert len(data) == artifact.size and hashlib.sha256(data).hexdigest() == artifact.sha256
    lifecycle.reconcile(action.pk)
    assert action.artifacts.count() == 2
    assert (root / "work/result.json").read_text() == '{"answer": 42}'
    artifact = action.artifacts.get(name="result.json")
    page = platform_operations.execute(
        "inspect_agent_artifact", caller, {"artifact": str(artifact.pk)}
    )
    artifact.file.storage.delete(artifact.file.name)
    assert platform_operations.OPERATIONS["inspect_agent_artifact"].reopen(caller, page)[
        "unavailable"
    ]


@pytest.mark.parametrize("kind", ["symlink", "missing", "exception"])
def test_invalid_workspace_outputs_never_publish_artifacts(fake_llm, local_sandbox, kind):
    _, root = local_sandbox
    code = {
        "symlink": "from pathlib import Path\nPath('report.txt').symlink_to('/etc/passwd')\nPath('result.json').write_text('{}')",
        "missing": "print('No declared outputs')",
        "exception": "raise ValueError('Computation failed')",
    }[kind]
    ctx, task, action = admitted(fake_llm, code="print('diagnostic context ' * 600)\n" + code)
    lifecycle.reconcile(action.pk)
    settle(root, str(action.pk))
    lifecycle.reconcile(action.pk)
    action.refresh_from_db()
    assert action.native_state == "failed", action.result
    assert not AgentArtifact.objects.filter(owner_action=action).exists()
    caller = Caller(ctx.project, timezone.now(), task=task)
    inspection = platform_operations.execute(
        "inspect_workspace", caller, {"action": str(action.pk), "limit": 15000}
    )
    select_operation(fake_llm, task, "inspect_receipt")
    fake_llm.on(
        lambda request: request.is_agent_turn,
        decision_response(operation="inspect_receipt", parameters={"action": str(action.pk)}),
    )
    runtime.advance(task.pk)
    read = task.runs.latest("step").action
    assert read.state == "succeeded", read.result
    reopened = receipts.display(read, task)
    assert receipts.shareable_result(task, task)
    with pytest.raises(InputValidationError):
        receipts.evidence_source(task, read, allow_outputs=True)
    task.grant["operations"] = ["inspect_receipt"]
    assert not receipts.shareable_result(task, task)
    compacted = observations.observed(inspection, 1800)
    expected_exit = 1 if kind == "exception" else 0
    for value in (inspection, compacted, read.result.get("page", {}), reopened.get("page", {})):
        assert value.get("execution", {}).get("exit_code") == expected_exit, value
        assert value["execution"]["state"] not in {"accepted", "running"}
        if kind != "exception":
            assert value.get("error"), value


@pytest.mark.parametrize("valid", [True, False])
def test_workspace_preserves_independent_diagnostics_before_publication(
    fake_llm, local_sandbox, valid
):
    _, sandbox = local_sandbox
    ctx = mcp_context(["read", "write"])
    dataset = Dataset.objects.create(project=ctx.project, name="Quality checks")
    land.land_rows(
        dataset,
        [{"entry": 1, "score": 0.4}, {"entry": 2 if valid else 1, "score": 0.2 if valid else -1.0}],
    )
    code = """
import json
from pathlib import Path
import pandas as pd
rows = pd.read_parquet("data/values.parquet")
checks = {"duplicate":bool(rows.entry.duplicated().any()),"negative":bool((rows.score < 0).any())}
print(json.dumps(checks))
if any(checks.values()):
    print("aggregate skipped")
    raise ValueError("Invalid measurements")
Path("result.json").write_text(json.dumps({"average":float(rows.score.mean())}))
Path("report.txt").write_text("Checks complete")
"""
    _, task, action = admitted(
        fake_llm,
        ctx=ctx,
        code=code,
        inputs=[{"reference": f"cell:{dataset.active_cell.pk}", "path": "values.parquet"}],
    )
    lifecycle.reconcile(action.pk)
    settle(sandbox, str(action.pk))
    lifecycle.reconcile(action.pk)
    observation = platform_operations.execute(
        "inspect_workspace",
        Caller(ctx.project, task.event.created_at, task=task),
        {"action": str(action.pk)},
    )
    text = observation["content"]["text"]
    assert json.dumps({"duplicate": not valid, "negative": not valid}) in text
    if valid:
        assert observation["state"] == "succeeded"
        assert action.artifacts.filter(kind="json").count() == 1
    else:
        assert "aggregate skipped" in text
        assert observation["state"] == "failed" and not action.artifacts.exists()


def test_workspace_cancellation_before_provider_creation_starts_nothing(fake_llm, local_sandbox):
    cloud, _ = local_sandbox
    _, task, action = admitted(fake_llm)
    tasks.stop_task(task)
    lifecycle.reconcile(action.pk)
    action.refresh_from_db()
    assert action.native_state == "cancelled"
    assert not cloud.sandboxes
    assert not action.artifacts.exists()


def test_finish_uses_verified_origins_for_cited_validations(fake_llm, local_sandbox):
    _, sandbox = local_sandbox
    _, task, action = admitted(fake_llm, deliverable="execution")
    lifecycle.reconcile(action.pk)
    settle(sandbox, str(action.pk))
    lifecycle.reconcile(action.pk)
    artifacts = list(action.artifacts.order_by("name"))
    plans.update_assignments(
        task,
        expected_revision=0,
        reason="Retain both requested files",
        cause="report",
        obligations=[
            {
                "key": artifact.kind,
                "description": "Retain " + artifact.name,
                "output_kind": "artifact",
                "operation": "execute_workspace",
                "validator": "artifact.file.v1",
                "validator_parameters": {"content_kind": artifact.kind},
                "validity": "pinned_snapshot",
            }
            for artifact in artifacts
        ],
    )

    def call(operation, **arguments):
        select_operation(fake_llm, task, operation)
        fake_llm.on(
            lambda request: request.is_agent_turn,
            decision_response(operation=operation, **arguments),
        )
        runtime.advance(task.pk)
        return task.runs.latest("step").action

    read = call("inspect_agent_artifact", parameters={"artifact": str(artifacts[0].pk)})
    validation = call(
        "validate_outputs",
        nominations=[
            {
                "obligation": {"key": artifact.kind, "revision": 1},
                "actions": [str(action.pk)],
                "references": [f"agent_artifact:{artifact.pk}"],
            }
            for artifact in artifacts
        ],
    )
    assert validation.state == "succeeded", validation.result
    finished = call(
        "finish",
        text="Both requested files are retained.",
        evidence_actions=[str(action.pk), str(read.pk), str(validation.pk)],
    )
    assert finished.state == "succeeded", finished.result
    task.refresh_from_db()
    assert task.state == "succeeded", task.result
    assert task.result["outputs"]["execution"] == [f"action:{action.pk}"]
    assert set(task.result["outputs"]["artifact"]) == {
        f"agent_artifact:{artifact.pk}" for artifact in artifacts
    }
    assert f"action:{read.pk}" in task.result["evidence"]
    assert f"action:{action.pk}" in task.result["evidence"]
    assert f"action:{validation.pk}" not in task.result["evidence"]
    assert task.runs.filter(action__operation="execute_workspace").count() == 1


def test_one_finish_retains_every_verified_stage_of_a_derived_file(fake_llm, local_sandbox):
    _, sandbox = local_sandbox
    ctx = mcp_context(["read", "write"])
    inputs = []
    outputs = []
    for index in range(3):
        code = (
            "from pathlib import Path\nimport json\n"
            + (
                f"n = json.loads(Path('data/prior{index}.json').read_text())['value'] + 1\n"
                if inputs
                else "n = 1\n"
            )
            + "Path('report.txt').write_text(str(n))\n"
            + "Path('result.json').write_text(json.dumps({'value': n}))"
        )
        _, task, action = admitted(
            fake_llm, ctx=ctx, inputs=inputs, code=code, deliverable="execution"
        )
        lifecycle.reconcile(action.pk)
        settle(sandbox, str(action.pk))
        lifecycle.reconcile(action.pk)
        artifact = action.artifacts.get(name="result.json")
        reference = f"agent_artifact:{artifact.pk}"
        inputs = [
            {
                "reference": reference,
                "path": f"prior{index + 1}.json",
                "fingerprint": artifact.sha256,
            }
        ]
        outputs.append((f"item_{index}", str(action.pk), reference))
    plans.update_assignments(
        task,
        expected_revision=0,
        reason="Keep the source and each transformation",
        cause="lineage",
        obligations=[
            {
                "key": key,
                "description": "Retain " + key,
                "output_kind": "artifact",
                "operation": "execute_workspace",
                "validator": "artifact.file.v1",
                "validator_parameters": {"content_kind": "json"},
                "validity": "revalidate",
            }
            for key, _, _ in outputs
        ],
    )
    fake_llm.on(
        lambda request: request.is_agent_turn,
        decision_response(
            operation="validate_outputs",
            nominations=[
                {
                    "obligation": {"key": key, "revision": 1},
                    "actions": [identifier],
                    "references": [reference],
                }
                for key, identifier, reference in outputs
            ],
        ),
    )
    runtime.advance(task.pk)
    proof = task.runs.latest("step").action
    assert proof.state == "succeeded", proof.result
    task.refresh_from_db()
    for limit in (observations.PACKET_BYTES, 7200):
        plan = runtime.decision_packet(task, limit)["context"]["shared_plan"]
        assert {item["key"]: item["last_validation"] for item in plan["obligations"]} == {
            key: "accepted" for key, _, _ in outputs
        }
    fake_llm.on(
        lambda request: request.is_agent_turn,
        decision_response(
            operation="finish",
            text="All three files are retained.",
            evidence_actions=[str(proof.pk)],
        ),
    )
    start = perf_counter()
    runtime.advance(task.pk)
    print("verified_closeout_ms", (perf_counter() - start) * 1000)
    task.refresh_from_db()
    assert task.state == "succeeded", task.result
    assert set(task.result["outputs"]["execution"]) == {
        f"action:{identifier}" for _, identifier, _ in outputs
    }
    assert {reference for _, _, reference in outputs} <= set(task.result["outputs"]["artifact"])
    assert task.runs.filter(action__operation="execute_workspace").count() == 3


def test_lost_workspace_creation_reply_reuses_the_same_provider_instance(fake_llm, local_sandbox):
    cloud, root = local_sandbox
    _, task, action = admitted(fake_llm)
    assert receipts.task_result(action, task)["native_execution"]["stage"] == "preparing"
    cloud.sandbox_create_error = TimeoutError("Creation reply lost")
    lifecycle.reconcile(action.pk)
    action.refresh_from_db()
    assert action.native_state == "running"
    assert not action.retained["workspace"].get("stopped_at")
    assert len(cloud.sandboxes) == 1
    assert receipts.task_result(action, task)["native_execution"]["stage"] == "provisioning"
    cloud.sandbox_create_error = None
    lifecycle.reconcile(action.pk)
    settle(root, str(action.pk))
    lifecycle.reconcile(action.pk)
    action.refresh_from_db()
    assert "stage" not in receipts.task_result(action, task)["native_execution"]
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
        code="from pathlib import Path\nprint('長' * 20000, end='', flush=True)\nprint('長' * 20000)\nPath('report.txt').write_text('done')\n_ = Path('result.json').write_text('{}')",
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
            "inspect_workspace",
            caller,
            {"action": str(action.pk), "offset": offset, "limit": 16384, "view": "bytes"},
        )["output"]
        data += base64.b64decode(result["base64"])
        offset = result["next_offset"]
    assert hashlib.sha256(data).hexdigest() == result["sha256"]
    assert len(data) == result["size"]
    events = [json.loads(line) for line in data.decode().splitlines()]
    output = "".join(e["content"]["text"] for e in events if e["type"] == "stream")
    assert output == "長" * 40000 + "\n"
    collected, offset = [], 0
    while offset is not None:
        page = platform_operations.execute(
            "inspect_workspace",
            caller,
            {"action": str(action.pk), "offset": offset, "limit": 65536},
        )
        compacted = observations.observed(
            {
                "id": str(uuid4()),
                "operation": "inspect_workspace",
                "state": "succeeded",
                "result": page,
            },
            8000,
        )
        assert observations.size(compacted) <= 8000
        content = compacted["result"]["content"]
        collected.append(content["text"])
        offset = content["next_offset"]
    assert "".join(collected) == output


@pytest.mark.parametrize("condition", ["changed", "unchanged", "revoked", "span_page"])
def test_trace_receipt_input_reopens_the_exact_source_before_publication(
    fake_llm, local_sandbox, trace_collector, condition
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
    _, task, action = admitted(
        fake_llm,
        ctx=ctx,
        read_input=("inspect_trace", {"trace_id": trace_id})
        if condition == "span_page"
        else (
            "inspect_trace_evidence",
            {"trace_id": trace_id, "span_id": span_id, "field": "model_input"},
        ),
    )
    if condition == "revoked":
        task.grant["operations"].remove("inspect_trace_evidence")
        task.save(update_fields=["grant"])
        lifecycle.reconcile(action.pk)
        action.refresh_from_db()
        assert action.native_state == "cancelled"
        assert action.result["reason"] == "authority_unavailable"
        assert "inspect_trace_evidence" in action.result["error"]
        assert not action.retained["workspace"]["creation_started"]
        return
    lifecycle.reconcile(action.pk)
    action.refresh_from_db()
    assert action.native_state == "running", action.result
    settle(root, str(action.pk))
    if condition != "changed":
        lifecycle.reconcile(action.pk)
        action.refresh_from_db()
        assert action.native_state == "succeeded", action.result
        assert receipts.evidence_source(task, action, allow_outputs=True) == action
        caller = Caller(ctx.project, task.event.created_at, task=task)
        handoff = platform_operations.execute("inspect_handoff", caller, {"producer": str(task.pk)})
        outputs = handoff["sources"][0]["outputs"]
        assert {output["kind"] for output in outputs} == {"artifact", "execution"}
        for output in outputs:
            assert output["reads"]
            for handle in output["reads"]:
                result = platform_operations.execute(
                    handle["operation"], caller, handle["parameters"]
                )
                assert result["reference"] == output["reference"]
        return
    span["attributes"] = {"gen_ai.input.messages": [{"role": "user", "content": "Changed request"}]}
    caller = Caller(ctx.project, task.event.created_at, task=task)
    pin = action.result["plan"]["inputs"][0]["receipt"]
    with receipts.receipt_projection():
        first = resources.validate_pinned_receipt(caller, pin)
        otel_collector.ingest_spans(ctx.project.pk, [span])
        assert resources.validate_pinned_receipt(caller, pin) == first
        task.grant["operations"].remove("inspect_trace_evidence")
        with pytest.raises(InputValidationError):
            resources.validate_pinned_receipt(caller, pin)
    task.refresh_from_db()
    with receipts.receipt_projection(), pytest.raises(InputValidationError):
        resources.validate_pinned_receipt(caller, pin)
    lifecycle.reconcile(action.pk)
    action.refresh_from_db()
    # Publication rechecks source identity in the fenced transaction; the next observation retains failure.
    lifecycle.reconcile(action.pk)
    action.refresh_from_db()
    assert action.native_state == "failed", action.result
    assert not action.artifacts.exists()


def test_artifact_views_and_file_acceptance_verify_transitive_sources(fake_llm, local_sandbox):
    _, sandbox = local_sandbox
    ctx = mcp_context(["read", "write"])
    dataset = Dataset.objects.create(project=ctx.project, name="Source")
    land.land_rows(dataset, [{"input": "original", "output": "measured"}])
    dataset.refresh_from_db()
    source = {
        "reference": f"cell:{dataset.active_cell.pk}",
        "fingerprint": dataset.active_cell.fingerprint,
    }
    _, task, first = admitted(
        fake_llm, ctx=ctx, inputs=[{"reference": source["reference"], "path": "source.parquet"}]
    )
    assert first.result["plan"]["inputs"][0]["fingerprint"] == dataset.active_cell.fingerprint
    lifecycle.reconcile(first.pk)
    settle(sandbox, str(first.pk))
    lifecycle.reconcile(first.pk)
    intermediate = first.artifacts.get(name="result.json")
    _, task, second = admitted(
        fake_llm,
        ctx=ctx,
        inputs=[
            {
                "reference": f"agent_artifact:{intermediate.pk}",
                "path": "prior.json",
            }
        ],
        code="from pathlib import Path\nimport json\nPath('report.txt').write_text('Measured original rows')\nPath('result.json').write_text(json.dumps({'counts': {'rows': 1}, 'labels': '長' * 4000}, ensure_ascii=False))\nPath('invalid.json').write_text('{invalid')\n_ = Path('binary.bin').write_bytes(bytes([255, 0, 128]))",
        outputs=[
            {
                "name": "invalid.json",
                "path": "invalid.json",
                "kind": "json",
                "media_type": "application/json",
            },
            {
                "name": "binary.bin",
                "path": "binary.bin",
                "kind": "binary",
                "media_type": "application/octet-stream",
            },
        ],
    )
    assert second.result["plan"]["inputs"][0]["fingerprint"] == intermediate.sha256
    lifecycle.reconcile(second.pk)
    settle(sandbox, str(second.pk))
    lifecycle.reconcile(second.pk)
    second.refresh_from_db()
    assert second.native_state == "succeeded", second.result
    report = second.artifacts.get(name="report.txt")
    data = second.artifacts.get(name="result.json")
    caller = Caller(ctx.project, task.event.created_at, task=task)
    args = {"artifact": str(data.pk), "view": "json", "value_path": "/counts"}
    page = platform_operations.execute("inspect_agent_artifact", caller, args)
    assert json.loads(page["content"]["text"]) == {"rows": 1}
    args.update(view="text", value_path="", limit=65536)
    page = platform_operations.execute("inspect_agent_artifact", caller, args)
    envelope = observations.observed(
        {
            "id": str(uuid4()),
            "operation": "inspect_receipt",
            "state": "succeeded",
            "result": {"page": page},
        },
        6000,
    )
    envelope = observations.compact_packet(
        {"actions": [envelope], "operations": [{"name": "inspect_receipt"}]}, 1800
    )["actions"][0]
    assert observations.size(envelope) <= 1800
    content = envelope["result"]["page"]["content"]
    assert isinstance(content["text"], str) and content["next_offset"] == len(content["text"])
    handle = content["readback"]
    reopened = platform_operations.execute(handle["operation"], caller, handle["parameters"])
    assert reopened["content"]["text"] == content["text"]
    assert reopened["content"]["next_offset"] == content["next_offset"]
    expected = json.dumps({"counts": {"rows": 1}, "labels": "長" * 4000}, ensure_ascii=False)
    collected = content["text"]
    while content["next_offset"] is not None:
        next_args = {**handle["parameters"], "offset": content["next_offset"], "limit": 65536}
        page = platform_operations.execute("inspect_agent_artifact", caller, next_args)
        envelope["result"]["page"] = page
        envelope = observations.observed(envelope, 1800)
        content = envelope["result"]["page"]["content"]
        collected += content["text"]
    assert collected == expected
    proof = platform_operations.execute(
        "inspect_receipt",
        caller,
        {"action": str(second.pk), "output_reference": f"agent_artifact:{data.pk}"},
    )["page"]
    assert base64.b64decode(proof["base64"]) == expected.encode()[:12000]
    assert proof["next_offset"] == 12000
    assert "readback" not in proof
    binary = second.artifacts.get(name="binary.bin")
    probe = {"artifact": str(binary.pk), "limit": 2}
    info = platform_operations.execute("inspect_agent_artifact", caller, probe)
    assert info["sha256"] == binary.sha256 and info["size"] == 3
    assert "base64" not in info and "content" not in info
    handle = info["readback"]
    first_page = platform_operations.execute(handle["operation"], caller, handle["parameters"])
    assert base64.b64decode(first_page["base64"]) == bytes([255, 0])
    assert first_page["next_offset"] == 2
    with pytest.raises(InputValidationError):
        platform_operations.execute("inspect_agent_artifact", caller, {**probe, "view": "text"})

    inspection = platform_operations.execute(
        "inspect_receipt",
        caller,
        {"action": str(second.pk), "output_reference": f"agent_artifact:{binary.pk}"},
    )
    assert base64.b64decode(inspection["page"]["base64"]) == bytes([255, 0, 128])
    plans.update_assignments(
        task,
        expected_revision=0,
        reason="Validate the requested files",
        cause="files",
        obligations=[
            {
                "key": "report",
                "description": "Retain the report",
                "output_kind": "artifact",
                "operation": "execute_workspace",
                "validator": "artifact.file.v1",
                "validator_parameters": {"content_kind": "report", "sources": [source]},
                "validity": "revalidate",
            }
        ],
    )
    request = findings.AcceptanceRequest(
        objective=task.objective_record_id,
        assignment_key=None,
        assignment_revision=None,
        obligation_key="report",
        obligation_revision=1,
        validator="artifact.file.v1",
        validator_parameters={"content_kind": "report", "sources": [source]},
        validity="revalidate",
        actions=[second.pk],
        references=[f"agent_artifact:{report.pk}"],
        cause="report",
    )
    event = findings.resolve_acceptance(caller, request)
    assert event.payload["result"]["status"] == "accepted", event.payload
    assert event.payload["result"]["outputs"] == [f"agent_artifact:{report.pk}"]
    assert source in event.payload["result"]["source_stamps"]
    wrong = findings.resolve_acceptance(
        caller,
        request.model_copy(
            update={"references": [f"agent_artifact:{data.pk}"], "cause": "wrong-file"}
        ),
    )
    assert wrong.payload["result"]["status"] == "unavailable"
    assert wrong.payload["result"]["reasons"][0]["code"] == "wrong_file_kind"
    for output in (report, data):
        self_source = platform_operations.OPERATIONS["execute_workspace"].check_acceptance(
            caller,
            second,
            request.model_copy(
                update={
                    "validator_parameters": findings.FileParameters(
                        content_kind="report",
                        sources=[
                            {
                                "reference": f"agent_artifact:{output.pk}",
                                "fingerprint": output.sha256,
                            }
                        ],
                    ),
                    "cause": f"self-source:{output.pk}",
                }
            ),
        )
        assert self_source.status == "unavailable"
        assert self_source.reasons[0].code == "source_mismatch"
    invalid = second.artifacts.get(name="invalid.json")
    invalid_result = platform_operations.OPERATIONS["execute_workspace"].check_acceptance(
        caller,
        second,
        request.model_copy(
            update={
                "validator_parameters": findings.FileParameters(
                    content_kind="json", sources=[source]
                ),
                "references": [f"agent_artifact:{invalid.pk}"],
            }
        ),
    )
    assert invalid_result.status == "unavailable"
    assert invalid_result.reasons[0].code == "invalid_file_content"
    assert AgentAction.objects.filter(run__task=task, operation="execute_workspace").count() == 2
    task.grant["operations"] = ["inspect_agent_artifact", "inspect_workspace"]
    task.save(update_fields=["grant"])
    assert platform_operations.OPERATIONS["inspect_agent_artifact"].reopen(caller, page)[
        "unavailable"
    ]


@pytest.mark.parametrize("validator", ["artifact.retained.v1", "artifact.file.v1"])
@pytest.mark.parametrize("include_sibling", [False, True])
def test_artifact_handoff_validates_receiver_scope_without_requiring_an_admitted_task(
    fake_llm, local_sandbox, validator, include_sibling
):
    _, sandbox = local_sandbox
    ctx = mcp_context(["read", "write"])
    dataset = Dataset.objects.create(project=ctx.project, name="Input")
    land.land_rows(dataset, [{"input": "source", "output": "measured"}])
    cell = dataset.active_cell
    _, root, action = admitted(
        fake_llm,
        ctx=ctx,
        inputs=[
            {
                "reference": f"cell:{cell.pk}",
                "fingerprint": cell.fingerprint,
                "path": "source.parquet",
            }
        ],
    )
    lifecycle.reconcile(action.pk)
    settle(sandbox, str(action.pk))
    lifecycle.reconcile(action.pk)
    intermediate = action.artifacts.get(name="result.json")
    _, root, action = admitted(
        fake_llm,
        ctx=ctx,
        inputs=[
            {
                "reference": f"agent_artifact:{intermediate.pk}",
                "fingerprint": intermediate.sha256,
                "path": "intermediate.json",
            }
        ],
    )
    lifecycle.reconcile(action.pk)
    settle(sandbox, str(action.pk))
    lifecycle.reconcile(action.pk)
    artifact = action.artifacts.get(name="report.txt")
    reference = f"agent_artifact:{artifact.pk}"
    parameters = (
        {"content_kind": "report"}
        if validator == "artifact.file.v1"
        else {"artifact_kind": "agent_artifact"}
    )
    plans.update_assignments(
        root,
        expected_revision=0,
        reason="Inspect the retained report",
        cause="report",
        obligations=[
            {
                "key": "report",
                "description": "Retain the report",
                "output_kind": "artifact",
                "operation": "execute_workspace",
                "validator": validator,
                "validator_parameters": parameters,
                "validity": "revalidate",
            }
        ],
    )
    accepted = findings.resolve_acceptance(
        Caller(ctx.project, root.event.created_at, task=root),
        findings.AcceptanceRequest(
            objective=root.objective_record_id,
            assignment_key=None,
            assignment_revision=None,
            obligation_key="report",
            obligation_revision=1,
            validator=validator,
            validator_parameters=parameters,
            validity="revalidate",
            actions=[action.pk],
            references=[reference],
            cause="report-produced",
        ),
    )
    assert accepted.payload["result"]["status"] == "accepted", accepted.payload
    prerequisite = plans.Prerequisite(
        assignment=None, obligation=plans.AssignmentRef(key="report", revision=1)
    )
    receiver = plans.AssignmentDefinition(
        key="reader",
        agent_id=root.agent_id,
        brief="Read the accepted report",
        scope=plans.AssignmentScope(
            operations=[
                "read_project_records",
                "inspect_agent_artifact"
                if validator == "artifact.file.v1"
                else "query_dataset_version",
            ],
            limits={},
            decision_allowance=4,
            max_children=0,
        ),
        prerequisites=[prerequisite],
        input_bindings=[
            plans.InputBinding(prerequisite=prerequisite, name="report", output_reference=reference)
        ],
    )
    plan = plans.update_assignments(
        root,
        expected_revision=plans.snapshot(root).revision,
        assignments=[receiver],
        reason="Assign report inspection",
        cause="reader",
    )
    with pytest.raises(InputValidationError, match="cannot.*(?:read|inspect)"):
        tasks.admit_assignment(
            root,
            plans.AssignmentRef(key="reader", revision=1),
            expected_plan=plan.revision,
            source_events=[accepted],
        )
    producer = Caller(ctx.project, root.event.created_at, task=root)
    offered = platform_operations.execute("inspect_handoff", producer, {"producer": str(root.pk)})
    output = next(
        item
        for source in offered["sources"]
        for item in source["outputs"]
        if item["reference"] == reference
    )
    readers = output.pop("required_readers")
    assert readers == ["inspect_agent_artifact", "query_dataset_version"]
    reopened = platform_operations.OPERATIONS["inspect_handoff"].reopen(producer, offered)
    assert reopened["sources"]
    sibling = action.artifacts.exclude(pk=artifact.pk).get()
    sibling_ref = f"agent_artifact:{sibling.pk}"
    receiver.revision = 2
    if include_sibling:
        receiver.scope.sources = [sibling_ref]
    receiver.scope.operations = [*readers, "inspect_receipt", "inspect_handoff"]
    plan = plans.update_assignments(
        root,
        expected_revision=plans.snapshot(root).revision,
        assignments=[receiver],
        reason="Include source read permission",
        cause="reader-scope",
    )
    child = tasks.admit_assignment(
        root,
        plans.AssignmentRef(key="reader", revision=2),
        expected_plan=plan.revision,
        source_events=[accepted],
    )
    page = platform_operations.execute(
        "inspect_agent_artifact",
        Caller(ctx.project, root.event.created_at, task=child),
        {"artifact": str(artifact.pk)},
    )
    assert page["content"]["text"] == "The answer is 42"
    assert child.grant["accepted_inputs"]["report"]["reference"] == reference
    caller = Caller(ctx.project, root.event.created_at, task=child)
    handoff = platform_operations.execute("inspect_handoff", caller, {"producer": str(root.pk)})
    source = next(item for item in handoff["sources"] if item["action"] == str(action.pk))
    handle = source["read"]
    projection = platform_operations.execute(handle["operation"], caller, handle["parameters"])
    if include_sibling:
        assert set(projection["outputs"]["artifact"]) == {reference, sibling_ref}
        pin = next(
            item
            for item in runtime.packet(child)["source_bindings"]
            if item["reference"] == sibling_ref
        )
        assert pin["fingerprint"] == sibling.sha256
        page = platform_operations.execute(
            pin["readback"]["operation"], caller, pin["readback"]["parameters"]
        )
        assert page["sha256"] == sibling.sha256
    else:
        assert projection["outputs"]["artifact"] == [reference]
        with pytest.raises(InputValidationError):
            platform_operations.execute(
                "inspect_agent_artifact", caller, {"artifact": str(sibling.pk)}
            )
        with pytest.raises(InputValidationError):
            platform_operations.execute(
                "inspect_receipt",
                caller,
                {**handle["parameters"], "output_reference": sibling_ref},
            )
    assert "plan" not in projection and "page" not in projection
    for reader in (producer, Caller(ctx.project, root.event.created_at)):
        manifest = platform_operations.execute(
            "inspect_receipt", reader, {**handle["parameters"], "value_path": "/outputs"}
        )
        assert set(json.loads(manifest["value_chunk"])["artifact"]) == {
            reference,
            f"agent_artifact:{sibling.pk}",
        }
    for path, expected in [
        ("/outputs", projection["outputs"]),
        ("/outputs/artifact/0", projection["outputs"]["artifact"][0]),
        ("/artifact", projection["outputs"]["artifact"]),
    ]:
        fragment = platform_operations.execute(
            "inspect_receipt",
            caller,
            {
                **handle["parameters"],
                "value_path": path,
                "limit": 100,
            },
        )
        assert json.loads(fragment["value_chunk"]) == expected
        assert "plan" not in fragment and "outputs" not in fragment and "page" not in fragment
    with pytest.raises(InputValidationError):
        platform_operations.execute(
            "inspect_receipt",
            caller,
            {
                **handle["parameters"],
                "value_path": "/plan/inputs",
            },
        )
    assert receipts.display(action, child) == {"outputs": projection["outputs"]}
    assert receipts.evidence_source(child, action, allow_outputs=True) == action
    binding = next(
        item for item in runtime.packet(child)["source_bindings"] if item["reference"] == reference
    )
    handle = binding["readback"]
    assert (
        platform_operations.execute(
            handle["operation"],
            Caller(ctx.project, root.event.created_at, task=child),
            handle["parameters"],
        )["content"]["text"]
        == "The answer is 42"
    )
    child.grant["operations"].remove("query_dataset_version")
    child.save(update_fields=["grant"])
    with pytest.raises(InputValidationError):
        platform_operations.execute(
            "inspect_receipt",
            caller,
            {
                "action": str(action.pk),
                "value_path": "/outputs",
            },
        )
    assert receipts.display(action, child)["unavailable"]
    assert not platform_operations.execute("inspect_handoff", caller, {"producer": str(root.pk)})[
        "sources"
    ]
    with pytest.raises(InputValidationError):
        platform_operations.execute("inspect_receipt", caller, {"action": str(action.pk)})
    with pytest.raises(InputValidationError):
        receipts.evidence_source(child, action, allow_outputs=True)


def derived_files(fake_llm, local_sandbox):
    _, sandbox = local_sandbox
    ctx = mcp_context(["read", "write"])
    dataset = Dataset.objects.create(project=ctx.project, name="Measurement source")
    land.land_rows(dataset, [{"input": "private source", "output": "measured"}])
    cell = dataset.active_cell
    _, task, action = admitted(
        fake_llm,
        ctx=ctx,
        limits={"max_steps": 100},
        inputs=[{"reference": f"cell:{cell.pk}", "path": "source.parquet"}],
        code="from pathlib import Path\nPath('report.txt').write_text('measured file ' * 700)\nPath('result.json').write_text('{}')",
    )
    lifecycle.reconcile(action.pk)
    settle(sandbox, str(action.pk))
    lifecycle.reconcile(action.pk)
    select_operation(fake_llm, task, "inspect_agent_artifact")
    return task, cell, list(action.artifacts.order_by("name"))


def inspect_files(fake_llm, task, artifacts, offset):
    fake_llm.on(
        lambda request: request.is_agent_turn,
        decision_response(
            operation="calls",
            calls=[
                {
                    "operation": "inspect_agent_artifact",
                    "parameters": {
                        "artifact": str(file.pk),
                        "offset": offset if file.kind == "report" else 0,
                    },
                }
                for file in artifacts
            ],
        ),
    )
    runtime.advance(task.pk)
    assert (
        list(task.runs.order_by("-step").values_list("action__state", flat=True)[:2])
        == ["succeeded"] * 2
    )


@pytest.mark.parametrize("fault", ["missing", "changed"])
def test_history_survives_lost_workspace_input(fake_llm, local_sandbox, fault):
    task, cell, files = derived_files(fake_llm, local_sandbox)
    inspect_files(fake_llm, task, files, 0)
    task.refresh_from_db()
    metrics = {}
    runtime.decision_packet(task, metrics=metrics)
    assert metrics["file_opens"] == metrics["distinct_sources"] == 3
    path = rows.frame_path(cell)
    if fault == "missing":
        path.unlink()
    else:
        path.write_bytes(b"altered")
    task.refresh_from_db()
    packet = runtime.decision_packet(task)
    assert "measured file measured file" not in json.dumps(provider_messages.messages(packet))
    assert packet["context"]["actions"][-1]["result"]["unavailable"]
    fake_llm.on(lambda request: request.is_agent_turn, decision_response(operation="inspect_plan"))
    runtime.advance(task.pk)
    assert task.runs.latest("step").action.state == "succeeded"


@pytest.mark.load
def test_decision_projection(fake_llm, local_sandbox):
    task, _, files = derived_files(fake_llm, local_sandbox)
    for count in range(33):
        if count:
            inspect_files(fake_llm, task, files, count)
        if count not in {0, 2, 32}:
            continue
        task.refresh_from_db()
        metrics = {}
        with CaptureQueriesContext(connection) as queries:
            packet = runtime.decision_packet(task, metrics=metrics)
        expected = provider_messages.messages(packet)
        if count == 32:
            assert (
                0
                < metrics["history_emitted"]
                <= metrics["history_expanded"]
                < metrics["history_candidates"]
            )
        else:
            assert metrics["history_expanded"] == metrics["history_candidates"]
        timings = []
        for _ in range(3):
            start = perf_counter()
            check = runtime.decision_packet(task)
            timings.append((perf_counter() - start) * 1000)
            assert provider_messages.messages(check) == expected
        last = task.runs.filter(call_started_at__isnull=False).latest("step")
        print(
            "projection",
            json.dumps(
                {
                    "pairs": count,
                    "packet_ms": timings,
                    "queries": len(queries),
                    "projection": metrics,
                    "history": len(packet["context"]["actions"]),
                    "bytes": observations.size(expected),
                    "preceding_decision": last.call_metrics.get("preparation"),
                }
            ),
        )
    assert task.runs.filter(action__operation="inspect_agent_artifact").count() == 64
    assert "measured file measured file" in json.dumps(expected)


def test_workspace_pin_shares_only_the_verified_file_without_a_named_prerequisite(
    fake_llm, local_sandbox
):
    root, cell, files = derived_files(fake_llm, local_sandbox)
    selected, private = files
    reference = f"agent_artifact:{selected.pk}"
    receiver = plans.AssignmentDefinition(
        key="reader",
        agent_id=root.agent_id,
        brief="Inspect the file",
        scope=plans.AssignmentScope(
            operations=["inspect_agent_artifact", "query_dataset_version", "inspect_receipt"],
            sources=[reference],
            limits={},
            decision_allowance=3,
            max_children=0,
        ),
    )
    current = plans.update_assignments(
        root, expected_revision=0, assignments=[receiver], reason="Read files", cause="files"
    )
    child = tasks.admit_assignment(
        root, plans.AssignmentRef(key="reader", revision=1), expected_plan=current.revision
    )
    pin = next(
        item for item in runtime.packet(child)["source_bindings"] if item["reference"] == reference
    )
    assert pin["fingerprint"] == selected.sha256 and pin["file"]["name"] == selected.name
    caller = Caller(root.project, root.event.created_at, task=child)
    with pytest.raises(InputValidationError):
        platform_operations.execute("inspect_agent_artifact", caller, {"artifact": str(private.pk)})
    rows.frame_path(cell).unlink()
    with pytest.raises(InputValidationError):
        platform_operations.execute(
            "inspect_agent_artifact", caller, {"artifact": str(selected.pk)}
        )


def test_lead_accepts_named_specialist_files_without_replaying_or_claiming_the_execution(
    fake_llm, local_sandbox
):
    _, sandbox = local_sandbox
    ctx = mcp_context(["read", "write"])
    agent = next(
        a for a in managed_agents.install_specialists(ctx.project) if a.specialty == "data"
    )
    operations = [
        "execute_workspace",
        "inspect_agent_artifact",
        "inspect_workspace",
        "inspect_receipt",
    ]
    root = tasks.submit_request(
        ctx.project, ctx.user, text="Retain a report", request_key="adopt", operations=operations
    )
    owner = assignment_definition(
        root, agent, key="author", brief="Write a report", operations=operations
    )
    child = admit_assignment(root, owner)
    select_operation(fake_llm, child, "execute_workspace")
    fake_llm.on(
        lambda request: request.is_agent_turn,
        decision_response(
            operation="execute_workspace",
            parameters={
                "title": "Publish report",
                "code": "from pathlib import Path; Path('result.txt').write_text('final')",
                "outputs": [
                    {
                        "name": "result",
                        "path": "result.txt",
                        "kind": "report",
                        "media_type": "text/plain",
                    }
                ],
            },
        ),
    )
    runtime.advance(child.pk)
    action = child.runs.filter(action__operation="execute_workspace").get().action
    lifecycle.reconcile(action.pk)
    settle(sandbox, str(action.pk))
    lifecycle.reconcile(action.pk)
    ref = f"agent_artifact:{action.artifacts.get().pk}"
    obligation = plans.Obligation.model_validate(
        {
            "key": "file",
            "description": "Use the report",
            "output_kind": "artifact",
            "validator": "artifact.retained.v1",
            "operation": "execute_workspace",
            "validity": "revalidate",
        }
    )
    caller = Caller(ctx.project, root.event.created_at, task=root)
    request = findings.AcceptanceRequest(
        objective=root.objective_record_id,
        assignment_key=None,
        assignment_revision=None,
        obligation_key="file",
        obligation_revision=1,
        validator=obligation.validator,
        validator_parameters=obligation.validator_parameters,
        validity="revalidate",
        actions=[action.pk],
        references=[ref],
        cause="original",
    )
    plans.update_assignments(
        root,
        expected_revision=plans.snapshot(root).revision,
        obligations=[obligation],
        reason="Retain the output",
        cause="file",
    )
    acceptance = findings.resolve_acceptance(caller, request)
    result = acceptance.payload["result"]
    assert result["status"] == "accepted" and result["outputs"] == [ref], result
    assert {s["reference"] for s in result["source_stamps"]} >= {ref, f"action:{action.pk}"}
    assert (
        findings.operation_evidence(
            caller, request.model_copy(update={"references": []}), obligation
        ).status
        == "unavailable"
    )
    assert (
        findings.operation_evidence(
            caller,
            request.model_copy(update={"assignment_key": "other", "assignment_revision": 1}),
            obligation,
        ).status
        == "unavailable"
    )
    assert (
        findings.operation_evidence(
            caller,
            request.model_copy(update={"references": [f"agent_artifact:{uuid4()}"]}),
            obligation,
        ).status
        == "unavailable"
    )
    assert action.run.task_id == child.pk

    dependency = plans.Prerequisite(obligation=plans.AssignmentRef(key="file", revision=1))
    receiver = assignment_definition(
        root,
        agent,
        key="recipient",
        brief="Use the report",
        operations=operations,
        prerequisites=[dependency],
    )
    receiver.input_bindings = [
        plans.InputBinding(name="report", prerequisite=dependency, output_reference=ref)
    ]
    plan = plans.update_assignments(
        root,
        expected_revision=plans.snapshot(root).revision,
        assignments=[receiver],
        reason="Hand off report",
        cause="send",
    )
    consumer = tasks.admit_assignment(
        root,
        plans.AssignmentRef(key=receiver.key, revision=1),
        expected_plan=plan.revision,
        source_events=[acceptance],
    )
    assert plans.accepted_inputs(consumer)["bindings"]["report"]["reference"] == ref
    plans.update_assignments(
        root,
        expected_revision=plans.snapshot(root).revision,
        cancel=[receiver.key],
        reason="Closed",
        cause="close",
    )

    owner.revision = 2
    owner.obligation_ids = [plans.AssignmentRef(key="file", revision=1)]
    owner.scope.sources = [ref]
    successor = admit_assignment(root, owner)
    revised = request.model_copy(
        update={"assignment_key": owner.key, "assignment_revision": 2, "cause": "reuse"}
    )
    recipient = Caller(ctx.project, root.event.created_at, task=successor)
    adopted = findings.resolve_acceptance(recipient, revised).payload["result"]
    assert adopted["status"] == "accepted" and adopted["outputs"] == [ref], adopted
    rows = AgentAction.objects.filter(
        run__task__objective_record_id=root.objective_record_id, operation="execute_workspace"
    )
    assert list(rows.values_list("pk", flat=True)) == [action.pk]
