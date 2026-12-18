import asyncio
import base64
import hashlib
import json
import os
import subprocess
import threading
from concurrent.futures import Future
from types import SimpleNamespace
from uuid import uuid4

import pytest
from agent_fixtures import decision_response
from django.utils import timezone
from factories import make_matrix_row, make_project, make_span
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from collector import seed_trace_rows
from overbae.models import (
    AgentChat,
    Dataset,
    DatasetPipelineRun,
    EvalSet,
    ManagedAgent,
)
from overbae.services import otel_collector, platform_operations
from overbae.services.agents import delivery, tracing, triggers
from overbae.services.agents.contracts import TaskLimits
from overbae.services.datasets import land, paths, store
from workflows.agents import AgentTaskWorkflow
from workflows.research import TASK_QUEUE

from .stack import settle

pytestmark = pytest.mark.covers("agent-orchestration")


@pytest.fixture
def local_sandbox(fake_modal):
    containers = {}

    def transport(*args, sandbox, **kwargs):
        if sandbox.object_id not in containers:
            containers[sandbox.object_id] = subprocess.check_output(
                [
                    "docker",
                    "run",
                    "--rm",
                    "-d",
                    "--network=none",
                    "--workdir=/workspace",
                    "--entrypoint=sleep",
                    os.environ.get("SANDBOX_TEST_IMAGE", "overmind-dev"),
                    "infinity",
                ],
                text=True,
            ).strip()
        container = containers[sandbox.object_id]
        buffer = bytearray()
        result = {"out": "", "err": "", "code": 0}

        def execute():
            if args[-1] == "stage":
                payload = json.loads(buffer)
                name = "/workspace/.session/transfer-" + payload["transfer"]
                subprocess.run(
                    [
                        "docker",
                        "exec",
                        "-i",
                        container,
                        args[0],
                        "-c",
                        "import pathlib,sys; pathlib.Path(sys.argv[1]).write_bytes(sys.stdin.buffer.read())",
                        name,
                    ],
                    input=sandbox.files.pop(name),
                    check=True,
                    capture_output=True,
                )
            completed = subprocess.run(
                ["docker", "exec", "-i", container, *args],
                input=bytes(buffer),
                capture_output=True,
                timeout=90,
            )
            result.update(
                out=completed.stdout.decode(),
                err=completed.stderr.decode(),
                code=completed.returncode,
            )

        if args[1:] == ("-m", "workshop_runtime.environment"):
            execute()
        return SimpleNamespace(
            stdin=SimpleNamespace(write=buffer.extend, write_eof=execute, drain=lambda: None),
            stdout=SimpleNamespace(read=lambda: result["out"]),
            stderr=SimpleNamespace(read=lambda: result["err"]),
            wait=lambda: result["code"],
        )

    fake_modal.sandbox_exec_handler = transport
    try:
        yield
    finally:
        for container in containers.values():
            subprocess.run(["docker", "rm", "-f", container], capture_output=True, check=True)


@pytest.fixture
def orchestration_worker(settings, worker):
    ready = Future()
    stopped = threading.Event()

    async def run():
        try:
            async with await WorkflowEnvironment.start_time_skipping() as environment:
                settings.TEMPORAL_ADDRESS = environment.client.service_client.config.target_host
                settings.TEMPORAL_NAMESPACE = "default"
                settings.TEMPORAL_API_KEY = ""
                async with Worker(
                    environment.client,
                    task_queue=TASK_QUEUE,
                    max_cached_workflows=0,
                    workflows=[AgentTaskWorkflow],
                    activities=[delivery.advance_activity],
                ):
                    ready.set_result(True)
                    while not stopped.is_set():
                        await asyncio.sleep(0.05)
        except BaseException as error:
            if not ready.done():
                ready.set_exception(error)
            else:
                raise

    thread = threading.Thread(target=lambda: asyncio.run(run()), daemon=True)
    thread.start()
    ready.result(timeout=30)
    yield
    stopped.set()
    thread.join(timeout=30)
    assert not thread.is_alive()


def task_client(mcp, project, worker):
    def call(operation, **fields):
        return mcp.call(
            "overmind_task", {"project_id": str(project.pk), "operation": operation, **fields}
        )

    def wait(task):
        def inspect():
            receipt = call("inspect", task=task)
            if receipt["task"]["state"] in {"succeeded", "failed", "cancelled", "blocked"}:
                return receipt
            return None

        try:
            return settle(worker, inspect)
        except TimeoutError as error:
            receipt = call("inspect", task=task)
            states = [receipt["task"], *receipt["children"]]
            raise AssertionError(
                [
                    {
                        "id": state["id"],
                        "state": state["state"],
                        "result": state["result"],
                        "actions": state["actions"],
                    }
                    for state in states
                ]
            ) from error

    return call, wait


def read_packet(request):
    packet = {}
    results = []
    for message in request.messages:
        if message["role"] == "user":
            packet.update(json.loads(message["content"]))
        elif message["role"] == "tool":
            results.append(json.loads(message["content"]))
    packet["actions"].extend(results)
    # The message lists deferred tools. The provider receives the other grants as functions.
    packet["operations"].extend(
        {"name": name}
        for tool in request.body["tools"]
        if (name := tool["function"]["name"]) in platform_operations.OPERATIONS
    )
    return packet


def encoded_decision(request, decision):
    operation = decision["operation"]
    if operation not in {tool["function"]["name"] for tool in request.body["tools"]}:
        decision = {"operation": "describe_operation", "text": operation}
    return decision_response(**decision)


def assign_work(packet, bot, operation, output_kind):
    writes = next(
        (item["writes"] for item in packet["available_bots"] if item["id"] == str(bot.pk)), []
    )
    return {
        "operation": "revise_plan",
        "expected_plan_revision": packet["shared_plan"]["revision"],
        "text": "Assign the requested output",
        "assignments": [
            {
                "key": "produce",
                "revision": 1,
                "agent_id": str(bot.pk),
                "brief": packet["objective"],
                "scope": {
                    "operations": sorted(
                        {
                            operation,
                            *writes,
                            *(item["name"] for item in packet["operations"]),
                        }
                    ),
                    "limits": {
                        key: packet["limits"][key]
                        for key in TaskLimits.model_fields
                        if key in packet["limits"]
                    },
                    "max_children": 0,
                },
                "obligation_ids": [{"key": "output", "revision": 1}],
            }
        ],
        "obligations": [
            {
                "key": "output",
                "revision": 1,
                "description": "Retain the requested output",
                "output_kind": output_kind,
                "operation": operation,
                "validity": "revalidate",
            }
        ],
    }


def test_headless_requests_and_triggers_orchestrate_persistent_bots(
    account,
    mcp_for,
    trace_collector,
    worker,
    orchestration_worker,
    fake_llm,
    settings,
    local_sandbox,
):
    user, key = account
    project = make_project(member=user)
    settings.RESEARCH_TELEMETRY_PROJECT_ID = str(project.pk)
    settings.RESEARCH_TELEMETRY_CAPTURE_PAYLOADS = True
    mcp = mcp_for(key)
    call, wait = task_client(mcp, project, worker)
    setup = {
        "project_id": str(project.pk),
        "operation": "create",
        "name": "Model evaluator",
        "goal": "Grade recorded product responses and investigate signals",
        "request_key": "evaluator",
    }
    saved = mcp.call("save_agent_setup", setup)["agent"]
    assert mcp.call("save_agent_setup", setup)["agent"]["id"] == saved["id"]
    bot = ManagedAgent.objects.get(pk=saved["id"])
    assert "workflows" not in saved and not bot.workflows.exists()
    data = Dataset.objects.create(
        project=project,
        name="Support benchmark",
    )
    land.land_rows(
        data,
        [
            {"input": "Say one", "output": "one", "expected_output": "one"},
            {"input": "Say two", "output": "two", "expected_output": "two"},
        ],
    )
    data.refresh_from_db()
    cell_id = str(data.active_cell.pk)
    evaluation = EvalSet.objects.create(project=project, name="Response score")
    evaluation.rows.add(
        make_matrix_row(
            project, type="deterministic", source="def evaluate(span):\n    return 1.0\n"
        )
    )

    def decision(request):
        packet = read_packet(request)
        actions = [a["operation"] for a in packet["actions"]]
        if packet["shared_plan"]["your_assignment"] is None and packet["actor"]["role"] == "lead":
            if "revise_plan" not in actions:
                return encoded_decision(request, assign_work(packet, bot, "evaluate", "execution"))
            if not packet["children"] or any(
                child["state"] != "succeeded" for child in packet["children"]
            ):
                return encoded_decision(
                    request,
                    {"operation": "wait", "handled_inputs": packet["inputs"]["offered_ids"]},
                )
            return encoded_decision(
                request,
                {"operation": "finish", "text": "The grader finished on the recorded responses."},
            )
        if packet["shared_plan"]["your_assignment"] is None and "revise_plan" not in actions:
            return encoded_decision(
                request, {**assign_work(packet, bot, "evaluate", "execution"), "assignments": []}
            )
        if "evaluate" not in actions:
            return encoded_decision(
                request,
                {
                    "operation": "evaluate",
                    "parameters": {
                        "name": "Recorded quality",
                        "eval_set": str(evaluation.pk),
                        "cell": cell_id,
                        "max_items": 2,
                    },
                },
            )
        return encoded_decision(
            request,
            {
                "operation": "finish",
                "text": "Graded the two recorded responses.",
                "nominations": [
                    {
                        "obligation": {"key": "output", "revision": 1},
                        "actions": [
                            next(a["id"] for a in packet["actions"] if a["operation"] == "evaluate")
                        ],
                    }
                ],
            },
        )

    fake_llm.on(lambda request: not request.is_agent_turn, "prediction")
    fake_llm.on(lambda request: request.is_agent_turn, decision)
    request = {
        "text": "Grade our recorded product responses",
        "request_key": "benchmark",
        "deliverable": "execution",
    }
    root = call("submit", **request)["task"]["id"]
    assert call("submit", **request)["task"]["id"] == root
    final = wait(root)
    assert final["task"]["state"] == "succeeded", json.dumps(final, default=str)
    (child,) = final["children"]
    assert child["state"] == "succeeded"
    assert final["task"]["result"]["acceptances"]
    assert child["result"]["acceptances"]
    assert (
        final["task"]["result"]["outputs"]["execution"] == child["result"]["outputs"]["execution"]
    )
    assert "automations" not in child
    measured = next(a["result"] for a in child["actions"] if a["operation"] == "evaluate")
    assert measured["jobs"][0]["state"] == "completed" and measured["jobs"][0]["score"] == 1
    (output,) = child["result"]["outputs"]["execution"]
    (evaluation_record,) = mcp.call(
        "read_project_operation",
        {
            "project_id": str(project.pk),
            "operation": "read_project_records",
            "parameters": {"reference": output},
        },
    )["result"]["records"]
    assert evaluation_record["id"] == measured["runs"][0]
    assert evaluation_record["related"]["cell_id"] == f"cell:{cell_id}"
    trigger = mcp.call(
        "agent_triggers",
        {
            "project_id": str(project.pk),
            "operation": "create",
            "agent": str(bot.pk),
            "source": "webhook",
            "name": "Compare on release",
            "objective": "Repeat the approved benchmark",
            "request_key": "release-trigger",
            "approved_plans": [measured["plan"]["fingerprint"]],
        },
    )["triggers"][0]
    event = {
        "operation": "receive",
        "project_id": str(project.pk),
        "trigger": trigger["id"],
        "source_id": "release-1",
        "payload": {"type": "release"},
    }
    occurrence = mcp.call("agent_triggers", event)["occurrence"]
    assert mcp.call("agent_triggers", event)["occurrence"]["task"] == occurrence["task"]
    history = mcp.call(
        "agent_triggers",
        {"project_id": str(project.pk), "operation": "occurrences", "trigger": trigger["id"]},
    )
    assert [e["task"] for e in history["occurrences"]] == [occurrence["task"]]
    background = wait(occurrence["task"])
    assert background["task"]["state"] == "succeeded", background
    assert background["children"] == []
    executor = background["task"]
    assert executor["agent"] == str(bot.pk)
    repeated = next(a["result"] for a in executor["actions"] if a["operation"] == "evaluate")
    assert repeated["plan"] == measured["plan"] and repeated["group"] != measured["group"]
    assert not executor["decisions"] and repeated["authority"] == "standing_policy"
    assert not child["decisions"] and measured["authority"] == "task_grant"
    trace_id = background["task"]["trace_id"]
    trace = mcp.call(
        "read_project_operation",
        {
            "project_id": str(project.pk),
            "operation": "inspect_agent_trace",
            "parameters": {"task": executor["id"], "limit": 100},
        },
    )["result"]
    assert trace["trace_id"] == trace_id
    cell_node = mcp.call(
        "read_project_operation",
        {
            "project_id": str(project.pk),
            "operation": "resolve_resource",
            "parameters": {"reference": f"cell:{cell_id}"},
        },
    )["result"]["nodes"]
    version = next(n for n in cell_node if n["reference"] == f"cell:{cell_id}")
    assert version["content_fingerprint"] == data.active_cell.fingerprint and version["rows"] == 2
    spans = trace["spans"]
    assert {s["kind"] for s in spans} >= {
        "ingress",
        "wake",
        "task",
        "turn",
        "model",
        "tool",
    }
    assert any(
        s["name"] == "webhook" and s["attributes"]["subscription"] == trigger["id"] for s in spans
    )
    assert any(s["attributes"].get("temporal.workflow_run_id") for s in spans)
    ids = {s["span_id"] for s in spans}
    assert all(not s["parent_span_id"] or s["parent_span_id"] in ids for s in spans)
    tracing.drain()
    searchable = mcp.call(
        "query_traces",
        {"project_id": str(project.pk), "trace_id": trace_id, "all_spans": True, "limit": 100},
    )
    assert {row["span_id"] for row in searchable["traces"]} == {
        s["span_id"]
        for s in spans
        if s["start_time_ns"] or s["attributes"].get("record_created_ns")
    }
    for kind in ("model", "tool"):
        span = next(s for s in spans if s["kind"] == kind and s["end_time_ns"])
        for field in (
            ("model_input", "model_output")
            if kind == "model"
            else ("tool_arguments", "tool_result")
        ):
            payload = mcp.call(
                "read_project_operation",
                {
                    "project_id": str(project.pk),
                    "operation": "inspect_trace_evidence",
                    "parameters": {
                        "trace_id": trace_id,
                        "span_id": span["span_id"],
                        "field": field,
                    },
                },
            )["result"]
            assert payload["available"] and payload["excerpt"], (kind, field)
    exercise_signal_preparation(mcp, wait, fake_llm, project, bot)
    exercise_workspace(call, wait, mcp, fake_llm, project, bot, data.active_cell)
    assert not AgentChat.objects.filter(project=project).exists()


def exercise_workspace(call, wait, mcp, fake_llm, project, bot, cell):
    before = Dataset.objects.filter(project=project).count()

    def decide(request):
        packet = read_packet(request)
        actions = {item["operation"]: item for item in packet["actions"]}
        if packet["shared_plan"]["your_assignment"] is None:
            if "revise_plan" not in actions:
                return encoded_decision(
                    request, assign_work(packet, bot, "execute_workspace", "artifact")
                )
            if not packet["children"] or packet["children"][0]["state"] != "succeeded":
                return encoded_decision(
                    request,
                    {"operation": "wait", "handled_inputs": packet["inputs"]["offered_ids"]},
                )
            return encoded_decision(
                request, {"operation": "finish", "text": "Retained the source summary."}
            )
        if "execute_workspace" not in actions:
            return encoded_decision(
                request,
                {
                    "operation": "execute_workspace",
                    "parameters": {
                        "title": "Source summary",
                        "inputs": [
                            {
                                "reference": f"cell:{cell.pk}",
                                "fingerprint": cell.fingerprint,
                                "path": "source.parquet",
                            }
                        ],
                        "code": "from pathlib import Path\nimport json, polars as pl\nframe=pl.read_parquet('data/source.parquet')\nPath('summary.json').write_text(json.dumps({'rows':frame.height,'columns':frame.columns}))",
                        "outputs": [
                            {
                                "name": "summary.json",
                                "path": "summary.json",
                                "kind": "json",
                                "media_type": "application/json",
                            }
                        ],
                    },
                },
            )
        return encoded_decision(
            request,
            {
                "operation": "finish",
                "text": "Retained the source summary.",
                "nominations": [
                    {
                        "obligation": {"key": "output", "revision": 1},
                        "actions": [actions["execute_workspace"]["id"]],
                    }
                ],
            },
        )

    fake_llm.on(lambda request: request.is_agent_turn, decide)
    root = call(
        "submit",
        text="Summarise the pinned source as a JSON artifact",
        sources=[f"cell:{cell.pk}"],
        deliverable="artifact",
        request_key="general-computation",
    )["task"]["id"]
    receipt = wait(root)
    assert receipt["task"]["state"] == "succeeded", json.dumps(receipt, default=str)
    (reference,) = receipt["task"]["result"]["outputs"]["artifact"]
    artifact = mcp.call(
        "read_project_operation",
        {
            "project_id": str(project.pk),
            "operation": "inspect_agent_artifact",
            "parameters": {"artifact": reference.partition(":")[2], "view": "bytes"},
        },
    )["result"]
    data = base64.b64decode(artifact["base64"])
    assert json.loads(data) == {
        "rows": 2,
        "columns": ["input", "output", "expected_output", "source_row"],
    }
    assert hashlib.sha256(data).hexdigest() == artifact["sha256"]
    assert Dataset.objects.filter(project=project).count() == before
    bundle = mcp.call(
        "read_project_operation",
        {
            "project_id": str(project.pk),
            "operation": "inspect_agent_execution",
            "parameters": {"task": root},
        },
    )["result"]
    assert json.loads(bundle["content"])["outcome"] == "achieved"

    fake_llm.on(
        lambda request: request.is_agent_turn,
        lambda request: encoded_decision(
            request,
            {
                "operation": "wait",
                "handled_inputs": read_packet(request)["inputs"]["offered_ids"],
            },
        ),
    )
    controlled = call("submit", text="Wait for the next input", request_key="objective-control")
    objective = controlled["objective"]
    for operation in ("pause", "resume", "cancel"):
        controlled = call(
            operation,
            objective_id=objective["id"],
            expected_authority_revision=objective["authority_revision"],
            request_key=f"control-{operation}",
        )
        objective = controlled["objective"]
    assert objective["state"] == "cancelled"


def exercise_signal_preparation(mcp, wait, fake_llm, project, bot):
    subscription = mcp.call(
        "agent_triggers",
        {
            "project_id": str(project.pk),
            "operation": "create",
            "source": "signal",
            "name": "Investigate tool failures",
            "filters": {"signalType": "tool_errors"},
            "objective": "Prepare examples to predict recorded execution failures from requests in recent signals.",
            "request_key": "signal-training",
        },
    )["triggers"][0]
    signal, selected = str(uuid4()), uuid4().hex
    for trace_id, status in [(selected, 2), (uuid4().hex, 1)]:
        make_span(
            project,
            trace_id=trace_id,
            status_code=status,
            span_type="entry_point",
            start_ns=int(timezone.now().timestamp() * 1e9),
            attributes={
                "overmind.input": "Where is my order?",
                "overmind.output": "unverified answer",
            },
        )
    seed_trace_rows(project)
    otel_collector.import_demo_state(
        project.pk,
        [],
        [
            {
                "id": signal,
                "traceId": selected,
                "dedupeKey": signal,
                "signalType": "tool_errors",
                "severity": "warning",
                "occurredAtMs": int(timezone.now().timestamp() * 1000),
            }
        ],
    )

    def decide(request):
        packet = read_packet(request)
        operations = {a["operation"]: a for a in packet["actions"]}
        if packet["shared_plan"]["your_assignment"] is None:
            if "revise_plan" not in operations:
                return encoded_decision(
                    request, assign_work(packet, bot, "prepare_dataset", "artifact")
                )
            if not packet["children"] or packet["children"][0]["state"] != "succeeded":
                return encoded_decision(
                    request,
                    {"operation": "wait", "handled_inputs": packet["inputs"]["offered_ids"]},
                )
            return encoded_decision(
                request, {"operation": "finish", "text": "Prepared observed outcomes."}
            )
        if "inspect_signals" not in operations:
            return encoded_decision(
                request, {"operation": "inspect_signals", "parameters": {"eventId": signal}}
            )
        if "capture_signal_traces" not in operations:
            event = operations["inspect_signals"]["result"]["events"][0]["id"]
            return encoded_decision(
                request,
                {
                    "operation": "capture_signal_traces",
                    "parameters": {"signal_event": event},
                },
            )
        capture = operations["capture_signal_traces"]["result"]
        if packet["continuation"]["pending_native"]["count"] and "cell" not in capture:
            return encoded_decision(
                request, {"operation": "wait", "handled_inputs": packet["inputs"]["offered_ids"]}
            )
        if "prepare_dataset" not in operations:
            return encoded_decision(
                request,
                {
                    "operation": "prepare_dataset",
                    "parameters": {
                        "source_cell": capture["cell"],
                        "source_fingerprint": capture["fingerprint"],
                        "name": "Project incident rows",
                        "mode": "publish",
                        "python": (
                            "import sys, json\nwith open(sys.argv[2], 'w') as out:\n"
                            "    for line in open(sys.argv[1]):\n        row = json.loads(line)\n"
                            "        out.write(json.dumps({k:row[k] for k in ['source_row','trace_id','status']})+'\\n')\n"
                        ),
                        "output_schema": {
                            "source_row": "integer",
                            "trace_id": "string",
                            "status": "string",
                        },
                    },
                },
            )
        return encoded_decision(
            request,
            {
                "operation": "finish",
                "text": "Prepared observed outcomes.",
                "nominations": [
                    {
                        "obligation": {"key": "output", "revision": 1},
                        "actions": [operations["prepare_dataset"]["id"]],
                    }
                ],
            },
        )

    fake_llm.on(lambda request: request.is_agent_turn, decide)
    triggers.tick()
    triggers.tick()
    (wake,) = mcp.call(
        "agent_triggers",
        {"project_id": str(project.pk), "operation": "occurrences", "trigger": subscription["id"]},
    )["occurrences"]
    assert wake["source_id"] == signal
    receipt = wait(wake["task"])
    (child,) = receipt["children"]
    assert child["state"] == "succeeded", {
        "result": child["result"].get("summary"),
        "reason": child["result"].get("reason"),
        "pipelines": list(
            DatasetPipelineRun.objects.filter(dataset__project=project).values("state", "error")
        ),
    }
    assert not child["decisions"]
    capture = next(
        a["result"] for a in child["actions"] if a["operation"] == "capture_signal_traces"
    )
    run = DatasetPipelineRun.objects.select_related("output").get(source_id=capture["cell"])
    assert run.state == "completed", run.error
    assert capture["plan"]["signal_event"] == signal and capture["rows"] == capture["selected"] == 1
    assert capture["fit"]["eval"]["ok"] is False
    assert capture["fit"]["eval"]["reason"]
    assert run.source_fingerprint == capture["fingerprint"]
    (row,) = store.head(paths.cell_path(run.dataset_id, run.output_id), 2)
    assert row["trace_id"] == selected
    assert "error" in str(row["status"]).lower()
