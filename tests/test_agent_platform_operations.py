import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from agent_fixtures import (
    admit_assignment,
    assignment_definition,
    decision_response,
    plan_decision,
    record_plan,
    select_operation,
)
from django.db import connections, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from factories import make_matrix_row
from mcp_fixtures import call_tool, mcp_context, training_setup
from test_agent_orchestration import reply
from test_research_team import assignment

from overbae.core.errors import DatasetError, InputValidationError
from overbae.core.model_registry import TaskType, pricing_slug, resolve_model
from overbae.models import (
    AgentAction,
    AgentRun,
    AgentTask,
    Dataset,
    DatasetImport,
    DatasetPipelineRun,
    DeployedModel,
    EvalSet,
    FinetuningJob,
    InferenceCall,
    ManagedAgent,
    NativeEvaluationPlan,
    Project,
    ResearchAction,
    ResearchArtifact,
)
from overbae.services import (
    context_graph,
    graph_memory,
    managed_agents,
    otel_collector,
    platform_operations,
    research,
)
from overbae.services.agents import (
    budgets,
    findings,
    observations,
    outcomes,
    plans,
    provider_messages,
    runtime,
    scheduling,
    signal_data,
    tasks,
)
from overbae.services.datasets import land, pipeline_runner, rows, workbench
from overbae.services.platform_operations import lifecycle as native_lifecycle
from overbae.services.platform_operations import training
from overbae.services.platform_operations.contracts import Caller
from overbae.services.workshop_agent import agent as workshop_agent
from overbae.services.workshop_agent import captures, lifecycle
from overbae.tasks.datasets import land as land_task
from tests.test_reusable_workshop_journey import call, execute
from tests.workshop_script_fixtures import identity_script, retained_package

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


def test_inference_catalog_exposes_recent_models_to_project_and_agent(fake_llm):
    ctx = mcp_context()
    fake_llm.catalog_payload = [
        {"id": "example/older", "created": 100},
        {
            "id": "example/release",
            "supported_parameters": ["tools"],
            "created": 200,
            "pricing": {"prompt": "0", "completion": "0"},
        },
        {
            "id": "example/image-output",
            "created": 400,
            "architecture": {"output_modalities": ["image", "text"]},
        },
        {"id": "example/image", "created": 300, "architecture": {"modality": "text->image"}},
    ]
    args = {"operation": "search_inference_models", "parameters": {"query": "example/", "limit": 1}}
    page = call_tool("read_project_operation", args, ctx).structuredContent["result"]
    assert page["total"] == 2 and page["next_offset"] == 1
    assert page["models"][0]["supported_parameters"] == ["tools"]
    assert page["models"][0]["id"] == "example/release"
    assert page["models"][0]["prompt_price"] == 0 and page["models"][0]["created"] == 200
    bot = ManagedAgent.objects.create(
        project=ctx.project,
        created_by=ctx.user,
        name="Evaluator",
        goal="Evaluate releases",
        request_key="catalog",
        fingerprint="a" * 64,
    )
    task = tasks.submit(bot, ctx.user, text="Find a new release", request_key="release")
    packet = runtime.packet(task)
    assert "families" not in packet["limits"]
    operations = {d["name"] for d in packet["operations"]}
    assert {"search_inference_models", "evaluate"} <= operations
    assert operations.isdisjoint({"run_workflow", "create_comparison", "draft_workflow"})
    select_operation(fake_llm, task, args["operation"])
    fake_llm.on(
        lambda r: r.is_agent_turn,
        decision_response(**{"operation": args["operation"], "parameters": args["parameters"]}),
    )
    runtime.advance(task.pk)
    assert task.runs.latest("step").action.result["models"] == page["models"]


def test_project_operation_reachable_by_bot_and_mcp_with_scoped_authority(fake_llm):
    ctx = mcp_context()
    suite = EvalSet.objects.create(project=ctx.project, name="Support quality")
    evaluator = make_matrix_row(ctx.project, "Accuracy")
    suite.rows.add(evaluator)
    operation = "inspect_evaluation_set"
    parameters = {"eval_set": str(suite.pk)}
    args = {"operation": operation, "parameters": parameters}
    available = call_tool("read_project_operation", {}, ctx).structuredContent["result"][
        "operations"
    ]
    assert operation in {item["name"] for item in available}
    receipt = call_tool("read_project_operation", args, ctx).structuredContent["result"]
    assert receipt["evaluators"] == [f"evaluator:{evaluator.pk}"]
    other = call_tool("read_project_operation", args, mcp_context())
    assert other.isError
    assert call_tool(
        "read_project_operation",
        {"operation": "draft_workflow", "parameters": {"objective": "example"}},
        ctx,
    ).isError
    bot = ManagedAgent.objects.create(
        project=ctx.project,
        created_by=ctx.user,
        name="Quality investigator",
        goal="Inspect evaluator relationships",
        request_key="quality",
        fingerprint="c" * 64,
    )
    task = tasks.submit(
        bot,
        ctx.user,
        text="Which evaluators does our support benchmark use?",
        request_key="inspect",
    )
    select_operation(fake_llm, task, operation)
    fake_llm.on(
        lambda req: req.is_agent_turn,
        decision_response(**{"operation": operation, "parameters": parameters}),
    )
    runtime.advance(task.pk)
    first = task.runs.latest("step").action
    assert first.state == "succeeded" and first.result["evaluators"] == receipt["evaluators"]
    graph = call_tool(
        "read_project_operation",
        {"operation": "resolve_resource", "parameters": {"reference": f"action:{first.pk}"}},
        ctx,
    )
    assert not graph.isError
    assert any(
        edge["source"] == f"action:{first.pk}"
        and edge["target"] == f"agent_decision_run:{first.run_id}"
        for edge in graph.structuredContent["result"]["edges"]
    )
    task.grant = {**task.grant, "operations": []}
    task.save(update_fields=["grant"])
    runtime.advance(task.pk)
    second = task.runs.latest("step")
    assert {op["name"] for op in second.packet["context"]["operations"]} == {
        "search_tools",
        "inspect_task_context",
    }
    assert second.state == "invalid_response" and not hasattr(second, "action")


def test_large_fan_in_history_and_export_fit_whole_packet():
    payload = {"report": "測" * 32000}
    context = {
        "objective": "Which export succeeded?",
        "actions": [{"id": str(i), "result": payload} for i in range(30)],
        "prior_artifacts": [
            {"reference": "cell:" + str(uuid4()), "produced_by": "capture_selection"}
            for _ in range(6)
        ],
        "children": [{"id": str(i), "result": payload} for i in range(20)],
        "event": payload,
        "workflows": [],
        "operations": [{"name": "inspect_evaluation_set"}],
    }
    packet = observations.packet(context)
    assert observations.size(packet) <= observations.PACKET_BYTES
    assert packet["operations"] == context["operations"]
    assert packet["children"][-1]["id"] == "19"
    assert packet["actions"][-1]["id"] == "29"


def test_compressed_packet_keeps_callable_schemas_and_reopenable_sources():
    source = {
        "action": "read-action",
        "operation": "search_training_models",
        "cited": True,
        "evidence": {"total": 0},
    }
    descriptor = {
        "name": "inspect_receipt",
        "required": ["action"],
        "parameters": {"action": {"description": "detail " * 5000}, "offset": {}},
    }
    context = {
        "objective": "Compare candidate responses. "
        + "Use matched cases and recorded evidence. " * 4
        + "Return the scores.",
        "operations": [descriptor],
        "children": [
            {
                "id": "child-task",
                "state": "failed",
                "result": {
                    "reason": "unmet_prerequisite",
                    "sources": [source],
                    "summary": "x" * 80000,
                },
            }
        ],
        "actions": [
            {
                "id": "bad-action",
                "operation": "inspect_receipt",
                "state": "failed",
                "result": {"error": "invalid " * 12000},
            }
        ],
    }
    for limit in (observations.PACKET_BYTES, 7200, 1800):
        frame = observations.packet(context, limit)
        assert observations.size(frame) <= limit
        assert frame["objective"] == context["objective"]
        assert frame["operations"][0]["required"] == ["action"]
        child = frame["children"][0]
        assert child["id"] == "child-task"
        assert child["result"]["sources"][0]["action"] == "read-action"
        assert child["result"]["sources"][0]["evidence"] == {"total": 0}
        assert "receipt" not in child and "receipt" not in frame["actions"][0]


def test_compact_workload_keeps_its_executable_dataset_capture():
    capture = {
        "operation": "capture_selection",
        "parameters": {"selection": "source", "model_actions": ["item"]},
    }
    source = {"examples": [{"input": "x" * 3000} for _ in range(12)], "capture": capture}
    packet = observations.observed(source, 300, "source")
    assert packet["capture"] == {
        "operation": "capture_selection",
        "parameters": {"selection": "source"},
    }
    assert observations.size(packet) <= 300


@pytest.mark.parametrize("field", ["rows", "preview_rows"])
def test_compacted_dataset_row_keeps_small_fields_and_points_to_large_values(field):
    shape = {f"nested_{i}": {"child": "VARCHAR"} for i in range(200)}
    result = {field: [{"sampled_rows": 8, "shape": shape}], "cell": "source"}
    preview = observations.observed(result, 460, {"action": "read"})
    assert preview["returned_rows"] == 1
    assert preview[field][0]["sampled_rows"] == 8
    assert preview[field][0]["shape"]["value_path"] == f"/{field}/0/shape"
    assert preview["inspect_receipt"] == {"action": "read", "limit": 1}
    assert observations.size(preview) <= 460


def test_compacted_trace_keeps_receipt_and_collector_cursors_independent(trace_collector):
    ctx = mcp_context()
    task = tasks.submit_request(ctx.project, ctx.user, text="Inspect a trace", request_key="trace")
    run = runtime.claim(task.pk)
    caller = Caller(ctx.project, task.event.created_at, task=task)
    trace_id = uuid4().hex
    stamp = int(timezone.now().timestamp() * 1_000_000_000)
    spans = [
        {
            "trace_id": trace_id,
            "span_id": uuid4().hex[:16],
            "name": f"request-{i}",
            "service_name": "product",
            "start_time_ns": stamp + i * 1000,
            "end_time_ns": stamp + i * 1000 + 500,
        }
        for i in range(41)
    ]
    otel_collector.ingest_spans(ctx.project.pk, spans)
    result = platform_operations.execute(
        "inspect_trace", caller, {"trace_id": trace_id, "limit": 40}
    )
    action = AgentAction.objects.create(
        run=run, operation="inspect_trace", state="succeeded", result=result
    )
    selected = {"action": str(action.pk), "limit": 40, "value_path": "/spans"}
    field = platform_operations.execute("inspect_receipt", caller, selected)
    assert json.loads(field["value_chunk"]) == result["spans"]
    assert field["next_value_offset"] is None
    excerpt = observations.observed(field, 1800, selected, operation="inspect_receipt")
    assert observations.size(excerpt) <= 1800
    assert excerpt["value_chunk"] and excerpt["value_path"] == selected["value_path"]
    rest = platform_operations.execute("inspect_receipt", caller, excerpt["inspect_receipt"])
    assert json.loads(excerpt["value_chunk"] + rest["value_chunk"]) == result["spans"]
    full = runtime.packet(task)["actions"][-1]["result"]
    assert full["spans"] == result["spans"]
    preview = runtime.packet(task, limit=observations.size(result))["actions"][-1]["result"]
    assert preview["next_offset"] == result["next_offset"]
    consumed = list(preview["spans"])
    assert 0 < len(consumed) < 40
    handle = preview["inspect_receipt"]
    while handle:
        assert handle["offset"] == len(consumed)
        page = platform_operations.execute("inspect_receipt", caller, handle)["page"]
        consumed.extend(page["spans"])
        handle = (
            {**handle, "offset": page["next_receipt_offset"]}
            if page["next_receipt_offset"]
            else None
        )
    assert consumed == result["spans"]
    assert len(consumed) == 40
    for limit in (7200, 12000):
        compact = runtime.packet(task, limit=limit)["actions"][-1]
        shown = compact.get("result", {})
        handle = shown.get("inspect_receipt") or compact["inspect_receipt"]
        assert handle.get("offset", 0) == len(shown.get("spans", []))
        assert shown.get("spans", []) == consumed[: handle.get("offset", 0)]
    continuation = platform_operations.execute(
        "inspect_trace", caller, {"trace_id": trace_id, "offset": int(preview["next_offset"])}
    )
    assert [s["spanId"] for s in consumed + continuation["spans"]] == [s["span_id"] for s in spans]


def test_trace_workspace_rechecks_original_summary_examples_and_total(trace_collector):
    ctx = mcp_context()
    task = tasks.submit_request(
        ctx.project, ctx.user, text="Inspect failures", request_key="failures"
    )
    run = runtime.claim(task.pk)
    caller = Caller(ctx.project, task.event.created_at, task=task)
    trace_id = uuid4().hex
    stamp = int(timezone.now().timestamp() * 1_000_000_000)
    spans = [
        {
            "trace_id": trace_id,
            "span_id": uuid4().hex[:16],
            "name": f"failure-{i}",
            "service_name": "product",
            "start_time_ns": stamp + i * 1000,
            "end_time_ns": stamp + i * 1000 + 500,
            "status_code": 2,
        }
        for i in range(10)
    ]
    otel_collector.ingest_spans(ctx.project.pk, spans)
    params = {"trace_id": trace_id, "field": "summary"}
    current = platform_operations.execute("inspect_trace_evidence", caller, params)
    assert len(current["errors"]) == current["error_spans"] == 10
    saved = {**current, "errors": current["errors"][:8]}
    action = AgentAction.objects.create(
        run=run,
        operation="inspect_trace_evidence",
        arguments={"validated_parameters": params},
        state="succeeded",
        result=saved,
    )
    pin = platform_operations.resources.pin_receipt(caller, action.pk)
    reopened = platform_operations.resources.validate_pinned_receipt(caller, pin)
    assert reopened["errors"] == saved["errors"]
    assert reopened["error_spans"] == 10
    otel_collector.ingest_spans(ctx.project.pk, [{**spans[-1], "status_code": 1}])
    with pytest.raises(InputValidationError):
        platform_operations.resources.validate_pinned_receipt(caller, pin)


@pytest.mark.parametrize(
    "operation,field,cursor",
    [
        (
            "inspect_handoff",
            "sources",
            {"next_read": {"operation": "inspect_handoff", "parameters": {"offset": 30}}},
        ),
        ("inspect_trace_evidence", "request_outcomes", {"next_request_offset": 30}),
    ],
)
def test_collection_preview_preserves_independent_continuation_handles(operation, field, cursor):
    page = {field: [{"sequence": i, "value": "detail" * 30} for i in range(30)], **cursor}
    preview = observations.observed(page, 1400, {"action": "saved"}, operation=operation)
    assert cursor.items() <= preview.items()
    assert preview["inspect_receipt"]["offset"] == len(preview[field]) < 30


def test_large_saved_page_reopens_at_the_same_position_in_a_smaller_window():
    page = {
        "rows": [{"id": i, "value": "value " * 240} for i in range(10)],
        "next_receipt_offset": None,
    }
    saved = {"id": "source", "page": page}
    params = {"offset": 20, "limit": 10}
    handle = observations.readback(
        "inspect_receipt", "wrapper", saved, {"validated_parameters": params}
    )
    preview = observations.observed(saved, 1000, handle)
    assert preview["inspect_receipt"] == {"action": "source", "offset": 20, "limit": 1}
    assert observations.observed(saved, 20000, handle) == saved


def test_execution_outcome_requires_an_actual_execution(fake_llm):
    ctx = mcp_context()
    task = tasks.submit_request(
        ctx.project, ctx.user, text="Run validation", request_key="execute", deliverable="execution"
    )
    select_operation(fake_llm, task, "finish")
    fake_llm.on(
        lambda req: req.is_agent_turn,
        decision_response(**{"operation": "finish", "text": "Executed"}),
    )
    runtime.advance(task.pk)
    task.refresh_from_db()
    assert task.state != "succeeded" and task.runs.latest("step").action.state == "failed"


def test_signal_scan_and_exact_handoff_are_independent_of_source_volume(trace_collector, fake_llm):
    ctx = mcp_context()
    bot = ManagedAgent.objects.create(
        project=ctx.project,
        created_by=ctx.user,
        name="Evidence",
        goal="Prepare a trace selection",
        request_key="signals",
        fingerprint="a" * 64,
    )
    at = int((timezone.now() - timedelta(minutes=1)).timestamp() * 1000)
    ids = [uuid4().hex for _ in range(9)]
    for count in (2, 200):
        events = [
            {
                "id": f"{count}-{i}",
                "traceId": ids[i % len(ids)],
                "signalType": f"source_{count}",
                "dedupeKey": f"{count}-{i}",
                "severity": "warning",
                "occurredAtMs": at + i,
            }
            for i in range(count)
        ]
        # Seed in small transactions so test setup does not benchmark bulk import.
        for offset in range(0, len(events), 20):
            otel_collector.import_demo_state(ctx.project.pk, [], events[offset : offset + 20])
        task = tasks.submit(
            bot, ctx.user, text="Freeze matching traces", request_key=f"count-{count}"
        )
        select_operation(fake_llm, task, "inspect_signals")
        fake_llm.on(
            lambda req: req.is_agent_turn,
            decision_response(
                **{
                    "operation": "inspect_signals",
                    "parameters": {"signalType": f"source_{count}"},
                }
            ),
        )
        runtime.advance(task.pk)
        assert task.runs.count() == 2
        action = task.runs.latest("step").action
        assert action.result["complete"] and action.result["events_seen"] == count
        assert action.result["source_pages_scanned"] == (count + 99) // 100
        page = call_tool(
            "read_project_operation",
            {
                "operation": "inspect_receipt",
                "parameters": {"action": str(action.pk), "limit": 100},
            },
            ctx,
        )
        assert page.structuredContent["result"]["trace_ids"] == sorted(ids[: min(count, 9)])
    select_operation(fake_llm, task, "capture_selection")
    fake_llm.on(
        lambda req: req.is_agent_turn,
        decision_response(
            **{
                "operation": "capture_selection",
                "parameters": {"selection": str(action.pk)},
            }
        ),
    )
    runtime.advance(task.pk)
    capture = task.runs.latest("step").action.result["plan"]
    assert (
        capture["trace_ids"] == sorted(ids)
        and capture["selection_fingerprint"] == action.retained["fingerprint"]
    )


@pytest.mark.parametrize("selected_subset", [True, False])
def test_control_and_failure_selections_capture_exact_source_traces(
    trace_collector, fake_llm, selected_subset
):
    ctx = mcp_context()
    agent = ManagedAgent.objects.create(
        project=ctx.project,
        created_by=ctx.user,
        name="Reviewer",
        goal="Save case evidence",
        request_key="review",
        fingerprint="a" * 64,
    )
    stamp = int((timezone.now() - timedelta(minutes=1)).timestamp() * 1_000_000_000)
    spans = [
        {
            "trace_id": uuid4().hex,
            "span_id": uuid4().hex[:16],
            "name": "lookup",
            "service_name": service,
            "status_code": status,
            "start_time_ns": stamp,
            "end_time_ns": stamp + 1000,
        }
        for service, status in [("workload", 1), ("workload", 2), ("other", 1)]
    ]
    otel_collector.ingest_spans(ctx.project.pk, spans)
    root = tasks.submit_request(
        ctx.project, ctx.user, text="Capture source cases", request_key="mixed"
    )
    for key, objective in (("controls", "Find controls"), ("failures", "Find failures")):
        reply(
            fake_llm,
            **plan_decision(root, assignment_definition(root, agent, key=key, brief=objective)),
        )
        runtime.advance(root.pk)
        scheduling.advance(root, cause="release")
    producers = list(root.children.order_by("-created_at"))
    assert len(producers) == 2
    selected = []
    for producer, status in zip(producers, (2, 1), strict=True):
        select_operation(fake_llm, producer, "select_trace_cases")
        reply(
            fake_llm,
            operation="select_trace_cases",
            parameters={"service": "workload", "status_code": status},
        )
        runtime.advance(producer.pk)
        selected.append(str(producer.runs.latest("step").action.pk))
        select_operation(fake_llm, producer, "finish")
        reply(
            fake_llm,
            operation="finish",
            text="Selected the source traces.",
            evidence_actions=[selected[-1]],
        )
        runtime.advance(producer.pk)
    reply(
        fake_llm,
        **plan_decision(
            root,
            assignment_definition(
                root,
                agent,
                key="join",
                brief="Join both selections",
                receipt_bindings=selected,
                decision_allowance=12,
            ),
        ),
    )
    runtime.advance(root.pk)
    scheduling.advance(root, cause="release")
    task = root.children.get(assignment_key="join")
    assert {item["action"] for item in runtime.packet(task)["shared_sources"]} == set(selected)
    select_operation(fake_llm, task, "inspect_trace_collection")
    reply(
        fake_llm,
        operation="inspect_trace_collection",
        parameters={"selection": selected[0]},
    )
    runtime.advance(task.pk)
    inspected = task.runs.latest("step").action.result
    assert [item["trace_id"] for item in inspected["traces"]] == [spans[1]["trace_id"]]
    assert inspected["since_ms"] <= stamp // 1_000_000 <= inspected["until_ms"]
    assert inspected["traces"][0]["root_io"] == {
        "span_id": spans[1]["span_id"],
        "name": "lookup",
        "has_recorded_input": False,
        "has_recorded_output": False,
    }
    select_operation(fake_llm, task, "capture_selection")
    reply(
        fake_llm,
        operation="capture_selection",
        parameters={"selection": selected[0], "trace_ids": [spans[2]["trace_id"]]},
    )
    runtime.advance(task.pk)
    rejected = task.runs.latest("step").action
    assert rejected.state == "failed"
    select_operation(fake_llm, task, "capture_selection")
    reply(
        fake_llm,
        operation="capture_selection",
        parameters={
            "selection": selected[0],
            "additional_selections": [selected[1], selected[0]],
            **({"trace_ids": [spans[1]["trace_id"]]} if selected_subset else {}),
        },
    )
    runtime.advance(task.pk)
    plan = task.runs.latest("step").action.result["plan"]
    assert plan["trace_ids"] == (
        [spans[1]["trace_id"]] if selected_subset else sorted(s["trace_id"] for s in spans[:2])
    )
    assert set(plan["selections"]) == set(selected)
    landing = DatasetImport.objects.get(pk=task.runs.latest("step").action.result["import"])
    signal_data.require_owner(landing)
    with pytest.raises(InputValidationError):
        outcomes.gap(
            task,
            "Capture alone cannot establish a missing input",
            [task.runs.latest("step").action.pk],
        )
    capture = task.runs.latest("step").action
    with pytest.raises(InputValidationError):
        outcomes.gap(task, "Rejected request alone", [rejected.pk])
    with pytest.raises(InputValidationError):
        outcomes.gap(root, "Another task’s failed request", [selected[0], rejected.pk])
    _, gap = outcomes.gap(task, "No matching correction", [capture.pk, selected[0], rejected.pk])
    assert gap["failed_actions"] == [f"action:{rejected.pk}"]
    assert gap["evidence"] == [f"action:{selected[0]}"]
    assert gap["related_actions"] == [f"action:{capture.pk}"]
    task.refresh_from_db()
    task.grant = {**task.grant, "operations": ["capture_selection"]}
    task.save(update_fields=["grant"])
    with pytest.raises(DatasetError, match="no longer authorized"):
        signal_data.require_owner(landing)


def test_confirmed_context_rejection_retries_while_the_packet_can_shrink(fake_llm):
    ctx = mcp_context()
    task = tasks.submit_request(
        ctx.project,
        ctx.user,
        text="Investigate " + "previous evidence " * 800,
        request_key="context",
    )
    fake_llm.fail(
        lambda req: req.is_agent_turn,
        status=400,
        message={
            "message": "Request rejected",
            "metadata": {"provider_error_code": "context_length_exceeded"},
        },
    )
    runtime.advance(task.pk)
    first = runtime.claim(task.pk)
    AgentRun.objects.filter(pk=first.pk).update(lease_until=timezone.now() - timedelta(seconds=1))
    reclaimed = runtime.claim(task.pk)
    assert reclaimed.pk == first.pk and reclaimed.epoch != first.epoch
    assert not runtime.mark_calling(first)
    assert observations.size(reclaimed.packet["context"]) == observations.size(
        first.packet["context"]
    )
    AgentRun.objects.filter(pk=first.pk).update(lease_until=timezone.now() - timedelta(seconds=1))
    for _ in range(10):
        runtime.advance(task.pk)
        task.refresh_from_db()
        if task.state == "blocked":
            break
    runs = list(task.runs.order_by("step"))
    assert task.state == "blocked" and task.result["reason"] == "context_length_exceeded"
    sizes = [observations.size(run.packet["context"]) for run in runs]
    assert len(sizes) >= 2 and all(a > b for a, b in zip(sizes, sizes[1:], strict=False))


def test_zero_spend_grant_blocks_even_the_first_model_call(fake_llm):
    ctx = mcp_context()
    task = tasks.submit_request(
        ctx.project,
        ctx.user,
        text="Inspect sources",
        request_key="no-spend",
        limits={"max_spend_usd": "0"},
    )
    runtime.advance(task.pk)
    task.refresh_from_db()
    assert task.result["reason"] == "budget" and not fake_llm.requests


def test_serving_registration_is_callable_from_trigger_and_mcp(fake_llm):
    ctx = mcp_context()
    model = DeployedModel.objects.create(
        project=ctx.project, model_id="candidate-blue", status="ready"
    )
    failed = DeployedModel.objects.create(project=ctx.project, model_id="unserved", status="failed")
    InferenceCall.objects.create(project=ctx.project, deployed_model=model)
    InferenceCall.objects.create(project=ctx.project, deployed_model=failed, outcome="failed")
    inventory = call_tool(
        "read_project_operation",
        {"operation": "inspect_deployments", "parameters": {"limit": 1}},
        ctx,
    ).structuredContent["result"]
    assert inventory["by_status"] == {"ready": 1, "failed": 1}
    assert inventory["next_offset"] == 1
    assert inventory["traffic"]["confirmed_deployments"] == 1
    assert inventory["traffic"]["deployments"][0]["deployment"] == str(model.pk)
    params = {"deployment": str(model.pk)}
    operation = "inspect_deployments"
    api = call_tool("read_project_operation", {"operation": operation, "parameters": params}, ctx)
    assert not api.isError
    task = tasks.admit(
        ctx.project,
        ctx.user,
        source="schedule",
        event_key="deploy-health",
        objective="Check the deployed model",
        payload={},
        operations=[operation],
    )
    select_operation(fake_llm, task, operation)
    fake_llm.on(
        lambda req: req.is_agent_turn,
        decision_response(**{"operation": operation, "parameters": params}),
    )
    runtime.advance(task.pk)
    action = task.runs.latest("step").action
    assert (
        action.result["deployments"]
        == api.structuredContent["result"]["deployments"]
        == [
            {
                "id": str(model.pk),
                "reference": f"deployment:{model.pk}",
                "model": "candidate-blue",
                "status": "ready",
                "checkpoint": None,
                "deployment_generation": str(model.deployment_generation),
                "serving_release": None,
                "verified_decision_inference": None,
                "training_job": None,
            }
        ]
    )


def test_price_ceiling_reaches_provider_and_settles_only_measured_cost(fake_llm):
    ctx = mcp_context()
    model = resolve_model(TaskType.ASSISTANT)
    fake_llm.catalog_payload = [
        {
            "id": pricing_slug(model),
            "context_length": 20000,
            "pricing": {"prompt": "0.000001", "completion": "0.000002"},
        }
    ]
    task = tasks.submit_request(
        ctx.project,
        ctx.user,
        text="Inspect deployments",
        request_key="metered",
        limits={"max_spend_usd": "2.00"},
    )
    fake_llm.on(
        lambda req: req.is_agent_turn,
        {
            **decision_response(operation="search_tools", parameters={"query": "deployments"}),
            "usage": {"cost": 0.005},
        },
    )
    runtime.advance(task.pk)
    run = task.runs.get()
    assert run.action.state == "succeeded"
    request = next(r for r in fake_llm.requests if r.is_agent_turn)
    assert request.body["provider"]["max_price"] == run.packet["spend_hold"]["max_price"]
    task.refresh_from_db()
    usage = tasks.describe_task(task)["result"]["usage"]
    assert Decimal(usage["recorded_decision_usd"]) == Decimal("0.005")
    assert Decimal(usage["reserved_decision_usd"]) == 0
    assert usage["decision_attempts"] == 1
    assert usage["tool_calls"] == 1


def test_contending_decision_reuses_its_unsent_step_after_settlement(fake_llm):
    ctx = mcp_context()
    bot = ManagedAgent.objects.create(
        project=ctx.project,
        created_by=ctx.user,
        name="Inspector",
        goal="Inspect receipts",
        request_key="inspector",
        fingerprint="a" * 64,
    )
    fake_llm.catalog_payload = [
        {
            "id": pricing_slug(resolve_model(TaskType.ASSISTANT)),
            "context_length": 60000,
            "pricing": {"prompt": "0.000001", "completion": "0"},
        }
    ]
    root = tasks.submit_request(
        ctx.project,
        ctx.user,
        text="Investigate",
        request_key="parallel",
        limits={"max_decision_spend_usd": "0.10", "max_concurrent": 2},
    )
    fake_llm.on(
        lambda req: req.is_agent_turn,
        {
            **decision_response(
                **plan_decision(
                    root, assignment_definition(root, bot, key="reader", brief="Check receipts")
                ),
            ),
            "usage": {"cost": 0.005},
        },
    )
    runtime.advance(root.pk)
    scheduling.advance(root, cause="release")
    child = root.children.get()
    first, second = runtime.claim(child.pk), runtime.claim(root.pk)
    assert runtime.mark_calling(first)
    assert not runtime.mark_calling(second)
    second.refresh_from_db()
    assert second.state == "prepared" and second.call_started_at is None
    assert runtime.accept(
        first, decision_response(operation="finish", text="Done"), {"response_cost": 0.005}
    )
    retry = runtime.claim(root.pk)
    assert retry.pk == second.pk and runtime.mark_calling(retry)
    assert root.runs.count() == 2


def test_restart_after_accepted_delegation_is_idempotent_and_root_exposes_lost_ack(fake_llm):
    ctx = mcp_context()
    bot = ManagedAgent.objects.create(
        project=ctx.project,
        created_by=ctx.user,
        name="Audit",
        goal="Inspect records",
        request_key="audit",
        fingerprint="b" * 64,
    )
    root = tasks.submit_request(
        ctx.project, ctx.user, text="Inspect records", request_key="restart"
    )
    run = runtime.claim(root.pk)
    assert runtime.mark_calling(run)
    assert runtime.accept(
        run,
        decision_response(
            **plan_decision(
                root, assignment_definition(root, bot, key="audit", brief="Inspect source records")
            )
        ),
        {},
    )
    runtime.advance(root.pk)
    scheduling.advance(root, cause="release")
    runtime.apply(run)
    child = root.children.get()
    child_run = runtime.claim(child.pk)
    assert runtime.mark_calling(child_run)
    child_run.lease_until = timezone.now() - timedelta(seconds=1)
    child_run.save(update_fields=["lease_until"])
    runtime.advance(child.pk)
    receipt = tasks.describe_task(root)
    assert not receipt["result"].get("blockers")
    replacement = child.runs.latest("step")
    assert replacement.replacement_of_id == child_run.pk
    assert root.children.count() == 1 and child.runs.count() == 2 and not fake_llm.requests
    runtime.apply(run)
    assert root.children.count() == 1


def test_bot_retains_validated_evaluation_design_without_starting_evaluation(fake_llm):
    ctx = mcp_context()
    bot = ManagedAgent.objects.create(
        project=ctx.project,
        created_by=ctx.user,
        name="Eval designer",
        goal="Design evaluations",
        request_key="design",
        fingerprint="d" * 64,
    )
    task = tasks.admit(
        ctx.project,
        ctx.user,
        agent=bot,
        source="direct",
        event_key="evaluation",
        objective="Propose a tool-reliability evaluation",
        payload={},
        deliverable="proposal",
    )
    required = plans.Obligation(
        key="design",
        description="Retain the evaluation design",
        output_kind="artifact",
        operation="propose_evaluation",
        validity="pinned_snapshot",
    )
    plans.update_assignments(
        task,
        expected_revision=0,
        obligations=[required],
        reason="Require the retained draft",
        cause="design",
    )
    design = {
        "name": "Tool recovery",
        "description": "\n".join(
            f"Case {index}: assess recovery on frozen failure cases and matched controls."
            for index in range(100)
        ),
        "criteria": [
            {
                "name": "Uses an allowed tool",
                "type": "llm",
                "source": "Did the agent select an available tool?",
                "output": "yes_no",
                "options": [{"label": "Yes", "score": 1}, {"label": "No", "score": 0}],
            }
        ],
    }
    select_operation(fake_llm, task, "propose_evaluation")
    fake_llm.on(
        lambda req: req.is_agent_turn,
        decision_response(**{"operation": "propose_evaluation", "parameters": design}),
    )
    runtime.advance(task.pk)
    proposal = task.runs.latest("step").action
    assert proposal.state == "succeeded", proposal.result
    select_operation(fake_llm, task, "finish")
    fake_llm.on(
        lambda req: req.is_agent_turn,
        decision_response(
            **{
                "operation": "finish",
                "text": "Proposed the tool-recovery evaluation.",
                "nominations": [
                    {
                        "obligation": {"key": required.key, "revision": 1},
                        "actions": [str(proposal.pk)],
                    }
                ],
            }
        ),
    )
    runtime.advance(task.pk)
    task.refresh_from_db()
    assert task.state == "succeeded" and task.result["outputs"]["artifact"] == [
        f"action:{proposal.pk}"
    ]
    assert task.result["deliverable"] == "proposal"
    assert not EvalSet.objects.filter(project=ctx.project).exists()
    receipt = call_tool(
        "read_project_operation",
        {
            "operation": "inspect_receipt",
            "parameters": {
                "action": str(proposal.pk),
                "output_reference": f"action:{proposal.pk}",
            },
        },
        ctx,
    )
    assert not receipt.isError, receipt
    result = receipt.structuredContent["result"]
    assert result["page"]["description"] == design["description"]
    acceptance = task.objective_record.events.get(
        kind="acceptance_recorded", payload__result__status="accepted"
    ).payload["result"]
    assert result["inspection"] in acceptance["source_stamps"]


def test_mcp_bot_with_no_automations_completes_a_direct_task(fake_llm):
    ctx = mcp_context(["read", "write"])
    created = call_tool(
        "save_agent_setup",
        {
            "operation": "create",
            "name": "Inventory bot",
            "goal": "Inspect deployed models",
            "request_key": "inventory",
        },
        ctx,
    )
    assert not created.isError
    bot = created.structuredContent["agent"]
    assert "workflows" not in bot and bot["goal"] == "Inspect deployed models"
    submitted = call_tool(
        "submit_agent_task",
        {"agent": bot["id"], "text": "Inspect deployments", "request_key": "health"},
        ctx,
    )
    assert not submitted.isError
    task = AgentTask.objects.get(pk=submitted.structuredContent["submitted_task"])
    select_operation(fake_llm, task, "inspect_deployments")
    reply(fake_llm, operation="inspect_deployments")
    runtime.advance(task.pk)
    source = task.runs.latest("step").action
    select_operation(fake_llm, task, "finish")
    reply(
        fake_llm,
        operation="finish",
        text="No saved deployments.",
        evidence_actions=[str(source.pk)],
    )
    runtime.advance(task.pk)
    task.refresh_from_db()
    assert (
        task.state == "succeeded"
        and "automation_runs" not in task.result
        and task.result["evidence"]
    )
    assert not task.agent.workflows.exists()
    assert not task.messages.exists()


def test_directed_binding_rejects_unavailable_work_before_task_admission():
    ctx = mcp_context(["read", "write"])
    response = call_tool(
        "overmind_task",
        {
            "operation": "submit",
            "text": "Use the requested automation",
            "workflow_binding": str(uuid4()),
            "request_key": "invoke",
        },
        ctx,
    )
    assert response.isError and not AgentTask.objects.filter(project=ctx.project).exists()


def test_unverified_product_verdict_is_grounded_even_when_summary_claims_improvement():
    ctx = mcp_context()
    task = tasks.submit_request(
        ctx.project,
        ctx.user,
        text="Is the product better?",
        request_key="assess",
        deliverable="product_verdict",
    )
    with pytest.raises(outcomes.MissingEvidenceError):
        outcomes.finish(task, "The challenger improved tool reliability.")


def test_resolving_an_untyped_id_finds_only_the_callers_project():
    ctx = mcp_context()
    suite = EvalSet.objects.create(project=ctx.project, name="Tool reliability")
    args = {"operation": "resolve_resource", "parameters": {"reference": str(suite.pk)}}
    found = call_tool("read_project_operation", args, ctx)
    assert not found.isError
    assert any(
        n["reference"] == f"evaluation_set:{suite.pk}"
        for n in found.structuredContent["result"]["nodes"]
    )
    assert call_tool("read_project_operation", args, mcp_context()).isError


@pytest.mark.django_db(transaction=True)
def test_source_read_releases_project_lock_and_disposes_revoked_result(fake_llm, scripted):
    ctx = mcp_context()
    task = tasks.submit_request(ctx.project, ctx.user, text="Discover models", request_key="race")
    record_plan(task)
    select_operation(fake_llm, task, "search_inference_models")
    fake_llm.on(
        lambda r: r.is_agent_turn,
        decision_response(operation="search_inference_models"),
    )
    completed = []

    def revoke_during_read(identifier):
        try:
            with transaction.atomic():
                Project.objects.select_for_update(nowait=True).get(pk=ctx.project.pk)
                active = AgentTask.objects.get(pk=identifier)
                active.version += 1
                active.save(update_fields=["version"])
        finally:
            connections.close_all()

    def catalogue_response(_call):
        with ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(revoke_during_read, task.pk).result()
        completed.append(True)
        return 200, {"content-type": "application/json"}, b'{"data":[{"id":"example/model"}]}'

    scripted("https://openrouter.ai/api/v1/models").then(catalogue_response)
    runtime.advance(task.pk)
    run = task.runs.latest("step")
    assert completed and run.state == "superseded"
    assert not run.action.result and not run.action.retained


def test_operation_schema_lookup_respects_task_grant(fake_llm):
    ctx = mcp_context()
    task = tasks.submit_request(
        ctx.project,
        ctx.user,
        text="Inspect operations",
        request_key="schema",
        operations=["inspect_evaluation_set"],
    )
    for name, expected in [("inspect_evaluation_set", "succeeded"), ("inspect_signals", "failed")]:
        select_operation(fake_llm, task, "describe_operation")
        fake_llm.on(
            lambda r: r.is_agent_turn,
            decision_response(**{"operation": "describe_operation", "text": name}),
        )
        runtime.advance(task.pk)
        action = task.runs.latest("step").action
        assert action.state == expected
        if expected == "succeeded":
            assert "eval_set" in action.result["required"]
        else:
            assert "parameters" not in action.result


def test_preview_receipt_reads_redacted_output_until_its_source_is_sealed():
    ctx = mcp_context()
    data = Dataset.objects.create(project=ctx.project, name="Observed failures")
    land.land_rows(data, [{"input": "observed"}])
    data.refresh_from_db()
    cell = data.active_cell
    bot = ManagedAgent.objects.create(
        project=ctx.project,
        created_by=ctx.user,
        name="Investigator",
        goal="Inspect failures",
        request_key="preview",
        fingerprint="a" * 64,
    )
    lead = tasks.submit_request(
        ctx.project, ctx.user, text="Inspect a sample", request_key="read-preview"
    )
    task = admit_assignment(
        lead, assignment_definition(lead, bot, key="preview", brief="Prepare preview")
    )
    native = DatasetPipelineRun.objects.create(
        dataset=data,
        source=cell,
        source_fingerprint=cell.fingerprint,
        mode="preview",
        state="completed",
        result={
            "steps": [
                {
                    "output_rows": 1,
                    "sample": [{"category": "invalid port", "api_key": "restricted"}],
                }
            ]
        },
    )
    action = AgentAction.objects.create(
        run=runtime.claim(task.pk),
        operation="prepare_dataset",
        state="succeeded",
        result={
            "plan": {
                "source": str(cell.pk),
                "source_fingerprint": cell.fingerprint,
                "mode": "preview",
            },
            "run": str(native.pk),
            "state": "completed",
        },
    )
    caller = Caller(ctx.project, timezone.now(), task=task)
    args = {"action": str(action.pk)}
    result = platform_operations.execute("inspect_receipt", caller, args)
    assert result["page"]["preview_rows"] == [{"category": "invalid port", "api_key": "<redacted>"}]
    reader = Caller(ctx.project, timezone.now(), task=lead)
    for path in ("/preview_rows/0/category", "/page/preview_rows/0/category"):
        field = {**args, "value_path": path}
        assert (
            json.loads(platform_operations.execute("inspect_receipt", reader, field)["value_chunk"])
            == "invalid port"
        )
    envelope = platform_operations.execute(
        "inspect_receipt", reader, {**args, "value_path": "/page"}
    )
    assert json.loads(envelope["value_chunk"]) == result["page"]
    assignment(project=ctx.project, user=ctx.user, sealed_cells=[cell.pk])
    with pytest.raises(InputValidationError, match="source is unavailable"):
        platform_operations.execute("inspect_receipt", caller, args)
    with pytest.raises(InputValidationError, match="source is unavailable"):
        platform_operations.execute("inspect_receipt", reader, field)


def test_training_specialist_requires_a_platform_checkpoint_instead_of_a_workspace_bundle():
    ctx = mcp_context()
    roles = {agent.specialty: agent for agent in managed_agents.install_specialists(ctx.project)}
    root = tasks.submit_request(ctx.project, ctx.user, text="Train a model", request_key="train")
    assignment = assignment_definition(
        root,
        roles["training"],
        key="fit",
        brief="Fit a classifier",
        obligation_ids=[{"key": "model", "revision": 1}],
    )
    obligation = {
        "key": "model",
        "description": "Fitted model",
        "validator_parameters": {"content_kind": "binary"},
        "output_kind": "artifact",
        "validator": "artifact.file.v1",
        "validity": "revalidate",
    }
    with pytest.raises(InputValidationError, match="train_model"):
        admit_assignment(root, assignment, obligations=[obligation])
    obligation.update(
        operation="train_model", validator="artifact.retained.v1", validator_parameters={}
    )
    trainer = admit_assignment(root, assignment, obligations=[obligation])
    caller = Caller(ctx.project, timezone.now(), task=trainer)
    assert platform_operations.OPERATIONS["train_model"].allowed(caller)
    assert not platform_operations.OPERATIONS["execute_workspace"].allowed(caller)


def test_training_delegate_can_read_workshop_outputs_without_the_assembler_role(fake_llm):
    ctx = mcp_context()
    specialists = {
        agent.specialty: agent for agent in managed_agents.install_specialists(ctx.project)
    }
    root = tasks.submit_request(ctx.project, ctx.user, text="Train a model", request_key="handoff")
    producer = admit_assignment(
        root, assignment_definition(root, specialists["data"], key="data", brief="Prepare data")
    )
    ds = Dataset.objects.create(project=ctx.project, name="Published data")
    land.land_rows(ds, [{"input": "record"}])
    ds.refresh_from_db()
    cell = str(ds.active_cell.pk)
    other = Dataset.objects.create(project=ctx.project, name="Development sibling")
    land.land_rows(other, [{"input": "independent record"}])
    other.refresh_from_db()
    publications = [
        {"prepared": {"cell": str(version.pk)}, "outputs": []}
        for version in (other.active_cell, ds.active_cell)
    ]
    expected = {"artifact": [f"cell:{other.active_cell.pk}", f"cell:{cell}"]}
    saved = AgentAction.objects.create(
        run=runtime.claim(producer.pk),
        operation="assemble_dataset",
        state="succeeded",
        result={"state": "completed", "published": publications[0], "publications": publications},
    )
    select_operation(fake_llm, root, "inspect_receipt")
    reply(fake_llm, operation="inspect_receipt", parameters={"action": str(saved.pk)})
    runtime.advance(root.pk)
    inspected = root.runs.latest("step").action
    assert inspected.result["outputs"] == expected
    trainer = admit_assignment(
        root,
        assignment_definition(
            root,
            specialists["training"],
            key="training",
            brief="Train on the published data",
            receipt_bindings=[saved.pk],
        ),
    )
    assert runtime.packet(trainer)["shared_sources"] == [
        {
            "action": str(saved.pk),
            "operation": "assemble_dataset",
            "outputs": expected,
        }
    ]
    caller = Caller(ctx.project, timezone.now(), task=trainer)
    assert (
        platform_operations.execute("inspect_receipt", caller, {"action": str(saved.pk)})["outputs"]
        == expected
    )


def test_preparation_pins_source_and_dispatches_without_intervention(fake_llm):
    ctx = mcp_context()
    data = Dataset.objects.create(project=ctx.project, name="Observed samples")
    land.land_rows(data, [{"input": "sample", "expected_output": "label"}])
    data.refresh_from_db()
    cell = data.active_cell
    bot = ManagedAgent.objects.create(
        project=ctx.project,
        created_by=ctx.user,
        name="Data steward",
        goal="Prepare evidence",
        request_key="prep",
        fingerprint="b" * 64,
    )
    task = tasks.admit(
        ctx.project,
        ctx.user,
        agent=bot,
        source="chat",
        event_key="prepare",
        objective="Preview rows",
        payload={},
        chat=tasks.create_chat(ctx.project, ctx.user, "prep-chat"),
    )
    args = dict(
        source_cell=str(cell.pk),
        source_fingerprint=cell.fingerprint,
        name="Preview evidence",
        validate_for="model_eval",
        python="import json, sys\nwith open(sys.argv[2], 'w') as out:\n    for line in open(sys.argv[1]):\n        out.write(line)\n",
        output_schema={"source_row": "integer"},
        mode="preview",
    )
    required = plans.Obligation(
        key="preview",
        description="Complete the preview",
        output_kind="execution",
        operation="prepare_dataset",
        argument_constraints={"source_cell": str(cell.pk), "mode": "preview"},
        validity="revalidate",
    )
    plans.update_assignments(
        task,
        expected_revision=0,
        obligations=[required],
        reason="Require the completed preview",
        cause="preview",
    )
    result = platform_operations.execute(
        "query_dataset_version",
        Caller(ctx.project, task.event.created_at, task=task),
        {
            "cell": str(cell.pk),
            "fingerprint": cell.fingerprint,
            "sql": "SELECT expected_output FROM t",
        },
    )
    assert result["rows"] == [{"expected_output": "label"}]
    assert any(item["id"] == str(task.agent_id) for item in runtime.packet(task)["available_bots"])
    select_operation(fake_llm, task, "prepare_dataset")
    fake_llm.on(
        lambda r: r.is_agent_turn,
        decision_response(**{"operation": "prepare_dataset", "parameters": args}),
    )
    runtime.advance(task.pk)
    assert not task.decisions.exists()
    action = task.runs.latest("step").action
    assert action.result["plan"]["source_fingerprint"] == cell.fingerprint
    run = DatasetPipelineRun.objects.get(dataset=data)
    assert run.source_id == cell.pk and run.mode == "preview"
    assert run.pipeline.package.manifest["steps"][-1]["consumer"] == "model_eval"
    assert run.specification["context"]["agent_action"] == str(action.pk)
    ref = {
        "operation": "read_project_records",
        "parameters": {"reference": f"pipeline_run:{run.pk}"},
    }
    read = call_tool("read_project_operation", ref, ctx)
    assert not read.isError
    (record,) = read.structuredContent["result"]["records"]
    assert (
        record["facts"]["mode"] == "preview" and record["related"]["source_id"] == f"cell:{cell.pk}"
    )
    assert not call_tool("read_project_operation", ref, mcp_context()).structuredContent["result"][
        "records"
    ]
    workbench.cancel_run(ctx.project, run.pk)
    select_operation(fake_llm, task, "finish")
    reply(
        fake_llm,
        operation="finish",
        text="Preview completed",
        nominations=[
            {
                "obligation": {"key": required.key, "revision": 1},
                "actions": [str(action.pk)],
            }
        ],
    )
    runtime.advance(task.pk)
    task.refresh_from_db()
    assert task.state != "succeeded"
    assert task.runs.latest("step").action.state == "failed"
    assert not task.result.get("outputs", {}).get("execution")
    assert not task.objective_record.events.filter(
        kind="acceptance_recorded", payload__result__status="accepted"
    ).exists()


@pytest.mark.parametrize("change", [None, "source", "consumer"])
def test_corrected_preparation_requires_the_same_declared_output(fake_llm, change):
    ctx = mcp_context()
    bot = ManagedAgent.objects.create(
        project=ctx.project,
        created_by=ctx.user,
        name="Preparer",
        goal="Prepare cases",
        request_key="preparer",
    )
    task = tasks.submit(bot, ctx.user, text="Publish cases", request_key="cases")
    sources = []
    for index in range(2):
        dataset = Dataset.objects.create(project=ctx.project, name=f"Source {index}")
        land.land_rows(dataset, [{"input": f"case {index}", "expected_output": "answer"}])
        dataset.refresh_from_db()
        sources.append(dataset.active_cell)
    args = {
        "source_cell": str(sources[0].pk),
        "source_fingerprint": sources[0].fingerprint,
        "name": "Prepared cases",
        "mode": "publish",
        "output_schema": {"source_row": "integer"},
        "validate_for": None,
        "python": "raise RuntimeError('Invalid transform')",
    }
    obligation = plans.Obligation(
        key="cases",
        description="Publish the pinned source with its requested consumer checks",
        output_kind="artifact",
        operation="prepare_dataset",
        validity="revalidate",
        argument_constraints={
            key: args[key]
            for key in (
                "source_cell",
                "source_fingerprint",
                "name",
                "mode",
                "output_schema",
                "validate_for",
            )
        },
    )
    plans.update_assignments(
        task,
        expected_revision=0,
        obligations=[obligation],
        reason="Pin the deliverable",
        cause="cases",
    )
    for repaired in (False, True):
        if repaired:
            args["python"] = "import sys\nopen(sys.argv[2], 'w').write(open(sys.argv[1]).read())\n"
            if change == "source":
                args.update(
                    source_cell=str(sources[1].pk), source_fingerprint=sources[1].fingerprint
                )
            elif change == "consumer":
                args["validate_for"] = "model_eval"
        select_operation(fake_llm, task, "prepare_dataset")
        reply(fake_llm, operation="prepare_dataset", parameters=args)
        runtime.advance(task.pk)
        action = task.runs.latest("step").action
        assert action.state == "succeeded", action.result
        workbench.execute(action.result["run"], script_executor=pipeline_runner.execute_script)
        native_lifecycle.reconcile(action.pk)
        action.refresh_from_db()
        assert action.native_state == ("succeeded" if repaired else "failed"), action.result
        select_operation(fake_llm, task, "finish")
        reply(
            fake_llm,
            operation="finish",
            text="Prepared the requested cases",
            nominations=[
                {
                    "obligation": {"key": "cases", "revision": 1},
                    "actions": [str(action.pk)],
                }
            ],
        )
        runtime.advance(task.pk)
        task.refresh_from_db()
        assert (task.state == "succeeded") == (repaired and change is None)
        if task.state != "succeeded":
            assert task.runs.latest("step").action.state == "failed"
    if change is None:
        assert task.result["outputs"]["artifact"] == [f"cell:{action.result['cell']}"]


@pytest.mark.covers("privacy")
def test_export_finding_rechecks_relationship_grant_and_current_source(fake_llm):
    ctx = mcp_context()
    work, actor = assignment(project=ctx.project, user=ctx.user)
    action = research.claim(actor, "export", "artifact", {})
    research.complete(action, {}, cost=0)
    artifact = ResearchArtifact.objects.create(
        assignment=work,
        agent=actor,
        action=action,
        kind="data",
        title="A retained export",
        file="research/export.jsonl",
        sha256="b" * 64,
        size=64,
        metadata={"format": "jsonl"},
    )
    bot = ManagedAgent.objects.create(
        project=ctx.project,
        created_by=ctx.user,
        name="Reader",
        goal="Inspect exports",
        request_key="reader",
        fingerprint="b" * 64,
    )
    root = tasks.submit_request(
        ctx.project, ctx.user, text="Verify the retained export", request_key="export"
    )
    producer = admit_assignment(
        root, assignment_definition(root, bot, key="read", brief="Read the export")
    )
    select_operation(fake_llm, producer, "resolve_resource")
    reply(
        fake_llm,
        operation="resolve_resource",
        parameters={"reference": str(artifact.pk)},
    )
    runtime.advance(producer.pk)
    source = producer.runs.latest("step").action
    select_operation(fake_llm, producer, "finish")
    reply(
        fake_llm,
        operation="finish",
        text="Inspected the retained export",
        evidence_actions=[str(source.pk)],
    )
    runtime.advance(producer.pk)
    producer.refresh_from_db()
    assert producer.state == "succeeded", [
        (a.operation, a.state, a.result) for a in (r.action for r in producer.runs.all())
    ]

    def reopen(consumer):
        return platform_operations.execute(
            "inspect_receipt",
            Caller(ctx.project, timezone.now(), task=consumer),
            {"action": str(source.pk)},
        )

    assert reopen(root)["export_artifact"]["sha256"] == artifact.sha256
    unrelated = tasks.submit_request(
        ctx.project, ctx.user, text="Another task", request_key="unrelated"
    )
    with pytest.raises(InputValidationError):
        reopen(unrelated)
    original_grant = root.grant
    root.grant = {**root.grant, "operations": ["inspect_receipt"]}
    root.save(update_fields=["grant"])
    with pytest.raises(InputValidationError):
        reopen(root)
    root.grant = original_grant
    root.save(update_fields=["grant"])
    artifact.metadata = {"access": "final_data", "format": "jsonl"}
    artifact.save(update_fields=["metadata"])
    assert "export_artifact" not in reopen(root)


@pytest.mark.parametrize("expected_calls", [2, 4, 8])
def test_nested_investigation_returns_with_capacity_for_its_requester(
    fake_llm, expected_calls, settings
):
    ctx = mcp_context()
    agents = [
        ManagedAgent.objects.create(
            project=ctx.project,
            created_by=ctx.user,
            name=name,
            goal="Inspect records",
            request_key=name,
            fingerprint=name[0] * 64,
        )
        for name in ["analyst", "builder"]
    ]
    root = tasks.submit_request(
        ctx.project,
        ctx.user,
        text="Build from evidence",
        request_key="bounded",
        limits={"max_steps": 12},
    )
    reply(
        fake_llm,
        **plan_decision(
            root,
            assignment_definition(
                root,
                agents[1],
                key="builder",
                brief="Build result",
                decision_allowance=10,
                max_children=1,
            ),
        ),
    )
    runtime.advance(root.pk)
    scheduling.advance(root, cause="release")
    builder = root.children.get()
    settings.AGENT_SPECIALIST_MAX_ITERATIONS = expected_calls
    reply(
        fake_llm,
        **plan_decision(
            builder,
            assignment_definition(
                builder,
                agents[0],
                key="analyst",
                brief="Find evidence",
                decision_allowance=expected_calls,
            ),
        ),
    )
    runtime.advance(builder.pk)
    analyst = builder.children.get()
    for offset in range(expected_calls):
        select_operation(fake_llm, analyst, "inspect_deployments")
        reply(
            fake_llm,
            operation="inspect_deployments",
            parameters={"offset": offset},
        )
        runtime.advance(analyst.pk)
    assert runtime.claim(analyst.pk) is None
    analyst.refresh_from_db()
    assert analyst.steps == expected_calls and analyst.result["reason"] == "handoff_limit"
    packet = runtime.packet(builder)
    assert packet["remaining_calls"] == 10 - expected_calls
    assert packet["children"][0]["result"]["sources"]
    source = analyst.runs.get(action__operation="inspect_deployments", step=2).action
    _, result = outcomes.finish(builder, "Inspected deployments.", evidence_actions=[source.pk])
    assert source.run.task_id == analyst.pk
    assert f"action:{source.pk}" in result["evidence"]
    select_operation(fake_llm, builder, "report_gap")
    reply(
        fake_llm,
        operation="report_gap",
        text="No deployments exist.",
        evidence_actions=[str(source.pk)],
    )
    runtime.advance(builder.pk)
    builder.refresh_from_db()
    assert builder.result["evidence"] == [f"action:{source.pk}"]


def test_parallel_delegates_have_independent_iterations_under_an_explicit_objective_limit(
    fake_llm, settings
):
    ctx = mcp_context()
    actors = [
        ManagedAgent.objects.create(
            project=ctx.project,
            created_by=ctx.user,
            name=name,
            goal="Inspect records",
            request_key=name,
            fingerprint=name[0] * 64,
        )
        for name in ["builder", "sibling", "reader"]
    ]
    root = tasks.submit_request(
        ctx.project,
        ctx.user,
        text="Compare findings",
        request_key="parallel",
        limits={"max_steps": 12},
    )
    for role, allowance, children in [(actors[0], 6, 1), (actors[1], 3, 0)]:
        settings.AGENT_SPECIALIST_MAX_ITERATIONS = allowance
        reply(
            fake_llm,
            **plan_decision(
                root,
                assignment_definition(
                    root,
                    role,
                    key=role.name,
                    brief=role.name,
                    decision_allowance=allowance,
                    max_children=children,
                ),
            ),
        )
        runtime.advance(root.pk)
        scheduling.advance(root, cause="release")
    builder = root.children.get(agent=actors[0])
    sibling = root.children.get(agent=actors[1])
    settings.AGENT_SPECIALIST_MAX_ITERATIONS = 2
    reply(
        fake_llm,
        **plan_decision(
            builder,
            assignment_definition(
                builder, actors[2], key="reader", brief="Inspect source", decision_allowance=2
            ),
        ),
    )
    runtime.advance(builder.pk)
    analyst = builder.children.get()
    for task, calls in [(sibling, 3), (analyst, 2)]:
        for offset in range(calls):
            select_operation(fake_llm, task, "inspect_deployments")
            reply(
                fake_llm,
                operation="inspect_deployments",
                parameters={"offset": offset},
            )
            runtime.advance(task.pk)
        assert runtime.claim(task.pk) is None
        task.refresh_from_db()
        assert task.steps == calls and task.result["reason"] == "handoff_limit"
    assert runtime.packet(builder)["remaining_calls"] == 4
    select_operation(fake_llm, builder, "inspect_deployments")
    reply(fake_llm, operation="inspect_deployments")
    runtime.advance(builder.pk)
    assert builder.runs.latest("step").action.state == "succeeded"


def test_explicit_objective_limit_counts_child_calls_without_reserving_parent_calls(fake_llm):
    ctx = mcp_context()
    bot = ManagedAgent.objects.create(
        project=ctx.project,
        created_by=ctx.user,
        name="Observer",
        goal="Inspect sources",
        request_key="observer",
        fingerprint="a" * 64,
    )
    root = tasks.submit_request(
        ctx.project,
        ctx.user,
        text="Inspect inventory",
        request_key="inspect",
        limits={"max_steps": 2},
    )
    reply(
        fake_llm,
        **plan_decision(
            root,
            assignment_definition(
                root,
                bot,
                key="reader",
                brief="Read deployment counts",
                decision_allowance=1,
            ),
        ),
    )
    runtime.advance(root.pk)
    scheduling.advance(root, cause="release")
    attempt = root.runs.get()
    assert attempt.action.state == "succeeded"
    child = root.children.get()
    assert runtime.claim(child.pk)
    assert budgets.remaining(root) == 0
    assert runtime.claim(root.pk) is None


def test_exhausted_child_returns_source_receipts_and_preserves_parent_decision(fake_llm, settings):
    settings.AGENT_SPECIALIST_MAX_ITERATIONS = 2
    ctx = mcp_context()
    bot = ManagedAgent.objects.create(
        project=ctx.project,
        created_by=ctx.user,
        name="Observer",
        goal="Inspect sources",
        request_key="observer",
        fingerprint="a" * 64,
    )
    root = tasks.submit_request(
        ctx.project,
        ctx.user,
        text="Inspect inventory",
        request_key="inspect",
        limits={"max_steps": 4},
    )
    reply(
        fake_llm,
        **plan_decision(
            root,
            assignment_definition(
                root,
                bot,
                key="reader",
                brief="Read deployment counts",
                decision_allowance=2,
            ),
        ),
    )
    runtime.advance(root.pk)
    scheduling.advance(root, cause="release")
    child = root.children.get()
    select_operation(fake_llm, child, "inspect_deployments")
    reply(fake_llm, operation="inspect_deployments")
    runtime.advance(child.pk)
    runtime.advance(child.pk)
    runtime.advance(child.pk)
    child.refresh_from_db()
    assert child.result["reason"] == "handoff_limit"
    source = child.runs.latest("step").action
    handoff = next(
        item
        for item in runtime.packet(root)["children"][0]["result"]["sources"]
        if item["action"] == str(source.pk)
    )
    assert handoff["action"] == str(source.pk)
    assert handoff["evidence"]["total"] == 0
    select_operation(fake_llm, root, "finish")
    reply(
        fake_llm,
        operation="finish",
        text="The project has no saved deployments.",
        evidence_actions=[str(source.pk)],
    )
    runtime.advance(root.pk)
    root.refresh_from_db()
    assert root.steps + child.steps == 4
    assert root.state == "succeeded"


def test_successor_can_use_evidence_from_a_sourced_gap_under_its_own_grant(fake_llm):
    ctx = mcp_context()
    bot = ManagedAgent.objects.create(
        project=ctx.project,
        created_by=ctx.user,
        name="Analyst",
        goal="Inspect records",
        request_key="handoff",
        fingerprint="c" * 64,
    )
    parent = tasks.submit_request(
        ctx.project, ctx.user, text="Find a deployable candidate", request_key="candidate"
    )
    producer = admit_assignment(
        parent, assignment_definition(parent, bot, key="search", brief="Inspect candidates")
    )
    select_operation(fake_llm, producer, "search_training_models")
    reply(
        fake_llm,
        operation="search_training_models",
        parameters={"query": "absent-model-17"},
    )
    runtime.advance(producer.pk)
    source = producer.runs.latest("step").action
    select_operation(fake_llm, producer, "report_gap")
    reply(
        fake_llm,
        operation="report_gap",
        text="No candidate present",
        evidence_actions=[str(source.pk)],
    )
    runtime.advance(producer.pk)
    successor = admit_assignment(
        parent,
        assignment_definition(
            parent,
            bot,
            key="alternatives",
            brief="Check alternatives",
            receipt_bindings=[source.pk],
        ),
    )
    producer.refresh_from_db()
    predecessor = {
        "id": str(producer.pk),
        "result": runtime.predecessor_result(producer, successor),
    }
    (gap_source,) = predecessor["result"]["sources"]
    assert gap_source["cited"]
    assert gap_source["evidence"]["total"] == 0
    assert gap_source["evidence"]["filters"]["query"] == "absent-model-17"
    compact = observations.compact_handoff(predecessor, 350)
    handle = compact["result"]["handoff_read"]
    fresh = type(successor).objects.get(pk=successor.pk)
    reader = Caller(ctx.project, timezone.now(), task=fresh)
    page = platform_operations.execute(handle["operation"], reader, handle["parameters"])
    (entry,) = page["sources"]
    assert page["state"] == "failed" and entry["owner"] == str(producer.pk)
    assert entry["cited"] and entry["read"]["parameters"] == {"action": str(source.pk)}
    assert (
        platform_operations.execute(
            entry["read"]["operation"], reader, entry["read"]["parameters"]
        )["page"]["total"]
        == 0
    )
    fresh.grant = {**fresh.grant, "operations": ["inspect_handoff", "inspect_receipt"]}
    fresh.save(update_fields=["grant"])
    assert (
        platform_operations.execute(handle["operation"], reader, handle["parameters"])["sources"]
        == []
    )
    with pytest.raises(InputValidationError):
        platform_operations.execute(entry["read"]["operation"], reader, entry["read"]["parameters"])
    successor.grant = {**successor.grant, "operations": ["inspect_receipt"]}
    successor.save(update_fields=["grant"])
    assert not runtime.predecessor_result(producer, successor)["sources"]
    select_operation(fake_llm, successor, "inspect_receipt")
    reply(
        fake_llm,
        operation="inspect_receipt",
        parameters={"action": str(source.pk)},
    )
    runtime.advance(successor.pk)
    assert successor.runs.latest("step").action.state == "failed"


def test_readiness_diagnostics_do_not_override_an_unmet_prerequisite_report(fake_llm):
    ctx = mcp_context()
    task = tasks.submit_request(
        ctx.project, ctx.user, text="Train the split", request_key="retarget-blocker"
    )
    task.steps = 1
    task.save(update_fields=["steps"])
    run = AgentRun.objects.create(task=task, step=1, state="accepted", lease_until=timezone.now())
    AgentAction.objects.create(
        run=run,
        operation="define_training_job",
        state="failed",
        arguments={"parameters": {"cell": "f2834c22-ea4f-401b-958c-b0c37b0a9ea1"}},
        result={
            "error": (
                "Select the training partition. This version includes reserved evaluation data."
            ),
            "error_type": "InputValidationError",
        },
    )
    select_operation(fake_llm, task, "report_missing_input")
    reply(fake_llm, operation="report_missing_input", text="The train cell is reserved.")
    runtime.advance(task.pk)
    task.refresh_from_db()
    assert task.state == "failed" and task.result["reason"] == "unmet_prerequisite"
    assert task.runs.latest("step").action.state == "succeeded"


def test_wait_requires_outstanding_work_and_a_repeat_does_not_stop_the_task(fake_llm):
    ctx = mcp_context()
    task = tasks.submit_request(
        ctx.project, ctx.user, text="Inspect availability", request_key="empty-wait"
    )
    for _ in range(2):
        select_operation(fake_llm, task, "wait")
        reply(fake_llm, operation="wait")
        runtime.advance(task.pk)
    task.refresh_from_db()
    assert task.state != "blocked"
    assert task.result.get("reason") != "repeated_invalid_action"
    assert task.runs.get(step=2).action.result["code"] == "no_pending_work"
    assert runtime.claim(task.pk) is not None


def test_compact_tool_inventory_keeps_callable_limits_within_its_byte_budget():
    ctx = mcp_context()
    task = tasks.submit_request(ctx.project, ctx.user, text="Find sources", request_key="contracts")
    for limit in (56000, 32000):
        packet = runtime.packet(task, limit=limit)
        by_name = {op["name"]: op for op in packet["operations"]}
        assert observations.size(packet) <= limit
        assert "dataset_versions" in by_name["discover"]["constraints"]["collection"]["enum"]
        assert by_name["inspect_trace_collection"]["constraints"]["limit"]["maximum"] == 25
        assert "FROM t" in by_name["query_dataset_version"]["constraints"]["sql"]["examples"][0]


def test_discovery_page_survives_both_packet_limits_and_obeys_grant():
    ctx = mcp_context()
    ManagedAgent.objects.bulk_create(
        [
            ManagedAgent(
                project=ctx.project,
                created_by=ctx.user,
                name=f"Role {i:02d}",
                goal="Inspect source evidence. " * 25,
                request_key=f"directory-{i}",
                fingerprint="a" * 64,
            )
            for i in range(32)
        ]
    )
    task = tasks.submit_request(
        ctx.project, ctx.user, text="Find a specialist", request_key="directory"
    )
    run = runtime.claim(task.pk)
    caller = Caller(ctx.project, task.event.created_at, task=task)
    offset = 0
    while offset is not None:
        page = platform_operations.execute(
            "discover", caller, {"collection": "bots", "offset": offset}
        )
        action = AgentAction.objects.create(
            run=run, operation="discover", state="succeeded", result=page
        )
        for limit in (56000, 7200):
            frame = runtime.packet(task, limit=limit)
            retained = next(item for item in frame["actions"] if item["id"] == str(action.pk))
            assert retained["result"]["next_offset"] == page["next_offset"]
        offset = retained["result"]["next_offset"]
        if offset is not None:
            run.state = "applied"
            run.save(update_fields=["state"])
            run = runtime.claim(task.pk)
    assert page["bots"][-1]["name"] == "Role 31"
    restricted = tasks.submit_request(
        ctx.project,
        ctx.user,
        text="Inspect serving",
        request_key="limited",
        operations=["inspect_deployments"],
    )
    assert not runtime.packet(restricted)["available_bots"]


def test_record_grant_exposes_callable_specialists_in_the_delegation_roster():
    ctx = mcp_context()
    roles = managed_agents.install_specialists(ctx.project)
    ManagedAgent.objects.bulk_create(
        [
            ManagedAgent(
                project=ctx.project,
                created_by=ctx.user,
                name=f"Custom {i}",
                goal="A custom remit. " * 30,
                request_key=f"custom-{i}",
                fingerprint="a" * 64,
            )
            for i in range(32)
        ]
    )
    root = tasks.submit_request(
        ctx.project,
        ctx.user,
        text="Prepare training data",
        request_key="roles",
        operations=["read_project_records", "prepare_dataset", "train_model"],
    )
    for limit in (56000, 12000):
        roster = runtime.packet(root, limit=limit)["available_bots"]
        assert {(r["id"], r["specialty"]) for r in roster if r.get("specialty")} == {
            (str(role.pk), role.specialty) for role in roles
        }
        assert {r["specialty"]: r["writes"] for r in roster if r.get("specialty")} == {
            "tracing": [],
            "data": ["prepare_dataset"],
            "training": ["train_model"],
            "benchmarking": [],
        }
    narrow = tasks.submit_request(
        ctx.project,
        ctx.user,
        text="Split the source",
        request_key="route",
        operations=["partition_dataset"],
    )
    roster = runtime.packet(narrow)["available_bots"]
    assert {row["id"] for row in roster} == {str(role.pk) for role in roles}
    assert all("name" not in row and "goal" not in row for row in roster)
    assert next(row for row in roster if row["specialty"] == "data")["writes"] == [
        "partition_dataset"
    ]


def test_immutable_version_can_be_read_with_its_catalogue_id_and_checks_any_supplied_pin():
    ctx = mcp_context()
    dataset = Dataset.objects.create(project=ctx.project, name="Observed rows")
    land.land_rows(dataset, [{"n": 1}])
    dataset.refresh_from_db()
    cell = dataset.active_cell
    task = tasks.submit_request(
        ctx.project, ctx.user, text="Inspect rows", request_key="catalogue-rows"
    )
    caller = Caller(ctx.project, timezone.now(), task=task)
    found = platform_operations.execute(
        "discover", caller, {"collection": "dataset_versions", "query": "Observed rows"}
    )
    (item,) = found["dataset_versions"]
    params = {"cell": item["id"], "sql": "SELECT count(*) AS n FROM t"}
    result = platform_operations.execute("query_dataset_version", caller, params)
    assert (
        result["rows"] == [{"n": 1}]
        and result["fingerprint"] == item["fingerprint"] == cell.fingerprint
    )
    with pytest.raises(InputValidationError):
        platform_operations.execute(
            "query_dataset_version", caller, {**params, "fingerprint": "incorrect"}
        )


def test_decision_dataset_format_is_available_through_the_headless_catalogue():
    ctx = mcp_context()
    result = call_tool(
        "read_project_operation",
        {"operation": "inspect_dataset_contract", "parameters": {"consumer": "decision_eval"}},
        ctx,
    )
    assert not result.isError, result.structuredContent
    row = result.structuredContent["result"]["example"]
    assert "target_probabilities" not in row["input"]["decision"]
    assert len(row["expected_output"]["probabilities"]) == len(row["input"]["decision"]["options"])

    chat = platform_operations.execute(
        "inspect_dataset_contract", Caller(ctx.project, timezone.now()), {"consumer": "chat_train"}
    )["example"]
    assert (
        chat["messages"][-1]["tool_calls"][0]["function"]["name"]
        == chat["tools"][0]["function"]["name"]
    )


def test_dataset_query_can_discover_nested_fields_without_copying_values():
    ctx = mcp_context()
    dataset = Dataset.objects.create(project=ctx.project, name="Tool receipts")
    land.land_rows(
        dataset,
        [
            {"output": {"calls": [{"function": {"name": "lookup"}}]}},
            {"output": {"text": "private example"}},
        ],
    )
    dataset.refresh_from_db()
    params = {"cell": f"cell:{dataset.active_cell.pk}", "describe_column": "output"}
    caller = Caller(ctx.project, timezone.now())
    result = platform_operations.execute("query_dataset_version", caller, params)
    assert result["rows"] == [
        {
            "sampled_rows": 2,
            "json_rows": 2,
            "shape": {"calls": [{"function": {"name": "VARCHAR"}}], "text": "VARCHAR"},
        }
    ]
    subset = platform_operations.execute(
        "query_dataset_version",
        caller,
        {
            **params,
            "describe_column": "selected",
            "sql": "SELECT output AS selected FROM t WHERE json_exists(output, '$.text')",
        },
    )
    assert subset["rows"] == [{"sampled_rows": 1, "json_rows": 1, "shape": {"text": "VARCHAR"}}]
    with pytest.raises(InputValidationError):
        platform_operations.execute(
            "query_dataset_version", caller, {**params, "describe_column": "missing"}
        )

    big = Dataset.objects.create(project=ctx.project, name="Nested schemas")
    land.land_rows(
        big,
        [
            {
                "input": {
                    "messages": [{"role": "user"}],
                    "tools": {"properties": {f"key{i}": i for i in range(500)}},
                }
            }
        ],
    )
    big.refresh_from_db()
    query = {"cell": str(big.active_cell.pk), "describe_column": "input", "limit": 1}
    root = platform_operations.execute("query_dataset_version", caller, query)["rows"][0]
    assert "shape" not in root and root["next_field_offset"] == 1
    children = (
        root["fields"]
        + platform_operations.execute(
            "query_dataset_version", caller, {**query, "field_offset": 1}
        )["rows"][0]["fields"]
    )
    assert {child["path"] for child in children} == {"/tools", "/messages"}
    leaf = platform_operations.execute(
        "query_dataset_version", caller, {**query, "shape_path": "/messages/0/role"}
    )
    assert leaf["rows"][0]["shape"] == "VARCHAR"


def test_dataset_query_retains_json_text_boundaries_when_redacting_nested_calls():
    ctx = mcp_context()
    dataset = Dataset.objects.create(project=ctx.project, name="Captured calls")
    arguments = json.dumps({"cursor": json.dumps({"offset": 50, "access_token": "private"})})
    land.land_rows(dataset, [{"output": {"arguments": arguments}}])
    dataset.refresh_from_db()
    result = platform_operations.execute(
        "query_dataset_version",
        Caller(ctx.project, timezone.now()),
        {
            "cell": str(dataset.active_cell.pk),
            "sql": "SELECT json_extract_string(output, '$.arguments') AS arguments FROM t",
        },
    )
    projected = json.loads(result["rows"][0]["arguments"])
    assert json.loads(projected["cursor"]) == {"offset": 50, "access_token": "<redacted>"}


def test_dataset_query_distinguishes_a_withheld_excerpt_from_a_missing_source():
    ctx = mcp_context()
    dataset = Dataset.objects.create(project=ctx.project, name="Observed requests")
    land.land_rows(dataset, [{"input": {"prompt": "query"}}])
    dataset.refresh_from_db()
    cell = dataset.active_cell
    caller = Caller(ctx.project, timezone.now())
    params = {"cell": str(cell.pk), "fingerprint": cell.fingerprint}
    truncated = platform_operations.execute(
        "query_dataset_version",
        caller,
        {**params, "sql": "select left(cast(input as varchar), 3) as snippet from t"},
    )
    assert truncated["rows"] == [{"snippet": "[unparsed structured text]"}]
    assert truncated["projection_notice"]
    exact = platform_operations.execute(
        "query_dataset_version",
        caller,
        {**params, "sql": "select json_extract_string(input, '$.prompt') as prompt from t"},
    )
    assert exact["rows"] == [{"prompt": "query"}] and "projection_notice" not in exact


@pytest.mark.parametrize(
    ("captured", "expected"),
    [
        (
            {"services": ["research", "workshop", "serving"]},
            {"services": ["workshop"], "next_receipt_offset": 2},
        ),
        (
            {"service": "research", "trace_baseline_model": "served-model", "request_count": 3},
            {"service": "research", "trace_baseline_model": "served-model", "request_count": 3},
        ),
    ],
)
def test_workload_receipt_returns_the_facts_cited_by_the_source(captured, expected):
    ctx = mcp_context()
    task = tasks.submit_request(
        ctx.project, ctx.user, text="Inspect traffic", request_key="traffic"
    )
    action = AgentAction.objects.create(
        run=runtime.claim(task.pk), operation="inspect_workload", state="succeeded", result=captured
    )
    result = platform_operations.execute(
        "inspect_receipt",
        Caller(ctx.project, timezone.now(), task=task),
        {"action": str(action.pk), "offset": 1, "limit": 1},
    )
    assert result["page"] == expected


def test_named_catalogue_receipt_reopens_the_captured_page_after_live_records_change():
    ctx = mcp_context()
    matched = [EvalSet.objects.create(project=ctx.project, name=f"Latency {i}") for i in range(3)]
    EvalSet.objects.create(project=ctx.project, name="Other")
    task = tasks.submit_request(
        ctx.project, ctx.user, text="Find latency suites", request_key="catalogue"
    )
    run = runtime.claim(task.pk)
    caller = Caller(ctx.project, task.event.created_at, task=task)
    result = platform_operations.execute(
        "discover", caller, {"collection": "evaluation_sets", "query": "LATENCY", "limit": 2}
    )
    action = AgentAction.objects.create(
        run=run, operation="discover", state="succeeded", result=result
    )
    matched[1].name = "Renamed"
    matched[1].save(update_fields=["name"])
    for offset in (0, 1):
        page = platform_operations.execute(
            "inspect_receipt", caller, {"action": str(action.pk), "offset": offset, "limit": 1}
        )
        assert page["evaluation_sets"] == [
            {"id": str(matched[offset].pk), "name": f"Latency {offset}"}
        ]
        assert page["next_offset"] == 2
        assert page["next_receipt_offset"] == (1 if offset == 0 else None)
    matched[0].delete()
    page = platform_operations.execute(
        "inspect_receipt", caller, {"action": str(action.pk), "offset": 0, "limit": 1}
    )
    assert page["evaluation_sets"] == [] and page["next_receipt_offset"] == 1


def test_training_scale_counts_independent_sessions_and_declared_synthetic_rows():
    ctx = mcp_context()
    dataset = Dataset.objects.create(project=ctx.project, name="Exposure")
    land.land_rows(
        dataset,
        [
            {
                "conversation_id": session,
                "input": {"messages": [{"role": "user", "content": f"case {index}"}]},
                "synthetic": generated,
            }
            for index, (session, generated) in enumerate(
                [("one", False), ("one", True), ("one", True), ("two", False)]
            )
        ],
    )
    dataset.refresh_from_db()
    population = training.training_population(dataset.active_cell)
    assert population == {
        "rows": 4,
        "linked_sessions": 2,
        "linked_traces": 0,
        "declared_synthetic_rows": 2,
    }


@pytest.mark.parametrize("actor,method", [("bot", None), ("bot", "full"), ("lead", None)])
def test_native_training_dispatches_automatically_and_rechecks_grant(
    fake_llm, monkeypatch, django_capture_on_commit_callbacks, actor, method
):
    ctx = mcp_context()
    _, dataset, _, _ = training_setup(ctx)
    chat = tasks.create_chat(ctx.project, ctx.user, "training-chat")
    if actor == "lead":
        roles = {role.specialty: role for role in managed_agents.install_specialists(ctx.project)}
        task = tasks.send(
            chat,
            text=f"Train [source](/datasets/{dataset.pk}?projectId={ctx.project.pk})",
            request_key="run",
        )
    else:
        agent = ManagedAgent.objects.create(
            project=ctx.project,
            created_by=ctx.user,
            name="Trainer",
            goal="Train candidates",
            request_key="train",
            fingerprint="a" * 64,
        )
        task = tasks.admit(
            ctx.project,
            ctx.user,
            agent=agent,
            source="chat",
            event_key="run",
            objective="Train a model",
            payload={},
            chat=chat,
        )
    submitted = []
    monkeypatch.setattr(
        "overbae.tasks.finetuning.run_finetuning.apply_async",
        lambda **kwargs: submitted.append(kwargs) or SimpleNamespace(id="worker"),
    )
    select_operation(fake_llm, task, "train_model")
    reply(
        fake_llm,
        operation="train_model",
        parameters={
            "name": "Candidate",
            "base_model": "Qwen/Qwen3.5-9B",
            "cell": str(dataset.active_cell.pk),
            "epochs": 1,
            **({"method": method} if method else {}),
        },
    )
    with django_capture_on_commit_callbacks(execute=True):
        runtime.advance(task.pk)
    assert not task.decisions.exists()
    job = FinetuningJob.objects.get(project=ctx.project)
    assert job.hyperparameters["training_type"]["type"] == ("Full" if method else "Lora")
    assert submitted == [{"kwargs": {"job_id": str(job.pk)}}]
    training.require_submission_authority(job)
    if actor == "lead":
        assert not task.children.exists()
        managed_agents.configure(roles["training"], ctx.user, enabled=False)
        with pytest.raises(InputValidationError, match="role policy"):
            training.require_submission_authority(job)
        return
    task.grant = {**task.grant, "operations": []}
    task.save(update_fields=["grant"])
    with pytest.raises(InputValidationError, match="train_model"):
        training.require_submission_authority(job)


@pytest.mark.parametrize(
    ("grant", "state", "reason"),
    [
        ({"deliverable": "proposal"}, "proposed", None),
        ({"approved_plans": ["a" * 64]}, "not_authorized", "outside_plan_grant"),
        ({"limits": {"max_decision_spend_usd": "1"}}, "not_authorized", "decision_spend_only"),
        ({"limits": {"max_spend_usd": "1"}}, "not_authorized", "unenforceable_spend_limit"),
    ],
)
def test_training_respects_unattended_task_constraints(fake_llm, grant, state, reason):
    ctx = mcp_context()
    _, dataset, _, _ = training_setup(ctx)
    bot = ManagedAgent.objects.create(
        project=ctx.project,
        created_by=ctx.user,
        name="Trainer",
        goal="Train candidates",
        request_key="trainer",
        fingerprint="a" * 64,
    )
    task = tasks.admit(
        ctx.project,
        ctx.user,
        source="signal",
        event_key="release",
        objective="Train a candidate",
        payload={},
        agent=bot,
        **grant,
    )
    fake_llm.catalog_payload = [
        {
            "id": pricing_slug(resolve_model(TaskType.ASSISTANT)),
            "context_length": 60000,
            "pricing": {"prompt": "0.000001", "completion": "0"},
        }
    ]
    select_operation(fake_llm, task, "train_model")
    reply(
        fake_llm,
        operation="train_model",
        parameters={
            "name": "Candidate",
            "base_model": "Qwen/Qwen3.5-9B",
            "cell": str(dataset.active_cell.pk),
            "epochs": 1,
        },
    )
    runtime.advance(task.pk)
    result = task.runs.latest("step").action.result
    assert result["state"] == state and result.get("reason") == reason
    assert result["plan"]["cell"] == str(dataset.active_cell.pk)
    assert not FinetuningJob.objects.filter(project=ctx.project).exists()
    assert not task.decisions.exists()


def test_reviewer_can_reopen_training_receipt_and_resolve_its_checkpoint():
    ctx = mcp_context()
    _, dataset, _, _ = training_setup(ctx)
    digest = "ab" * 32
    job = FinetuningJob.objects.create(
        project=ctx.project,
        dataset=dataset,
        cell=dataset.active_cell,
        base_model="fixture",
        status="succeeded",
        result={"artifact_identity": digest},
    )
    task = tasks.submit_request(ctx.project, ctx.user, text="Verify training", request_key="review")
    action = AgentAction.objects.create(
        run=runtime.claim(task.pk),
        operation="train_model",
        state="succeeded",
        result={"job": str(job.pk), "state": "succeeded", "checkpoint": {"fingerprint": digest}},
    )
    caller = Caller(ctx.project, timezone.now())
    proof = platform_operations.execute(
        "inspect_receipt",
        caller,
        {"action": str(action.pk), "value_path": "/checkpoint/fingerprint"},
    )
    reference = {"reference": f"checkpoint:{json.loads(proof['value_chunk'])}"}
    page = platform_operations.execute("read_project_records", caller, reference)
    (record,) = page["records"]
    assert record["reference"] == f"training_run:{job.pk}"
    assert record["facts"]["artifact_identity"] == digest
    other = Caller(mcp_context().project, timezone.now())
    assert platform_operations.execute("read_project_records", other, reference)["records"] == []


def test_unknown_record_kind_search_pages_visible_matches_across_domains():
    ctx = mcp_context()
    caller = Caller(ctx.project, timezone.now())
    dataset = Dataset.objects.create(project=ctx.project, name="Lineage pilot")
    suite = EvalSet.objects.create(project=ctx.project, name="Lineage pilot")
    Dataset.objects.create(project=mcp_context().project, name="Lineage pilot")
    page = platform_operations.execute(
        "read_project_records", caller, {"query": "Lineage pilot", "limit": 1}
    )
    next_page = platform_operations.execute(
        "read_project_records", caller, {**page["selection"], "offset": page["next_offset"]}
    )
    assert page["total"] == 2 and next_page["next_offset"] is None
    assert {x["reference"] for x in [*page["records"], *next_page["records"]]} == {
        f"dataset:{dataset.pk}",
        f"evaluation_set:{suite.pk}",
    }

    task = tasks.submit_request(
        ctx.project, ctx.user, text="Inspect previous page", request_key="reopen"
    )
    action = AgentAction.objects.create(
        run=runtime.claim(task.pk),
        operation="read_project_records",
        state="succeeded",
        result=next_page,
    )
    Dataset.objects.create(project=ctx.project, name="Lineage pilot new dataset")
    checked = platform_operations.execute("inspect_receipt", caller, {"action": str(action.pk)})
    assert checked["page"]["records"] == next_page["records"]
    assert checked["page"]["total"] == 3

    agent = Caller(ctx.project, task.event.created_at, task=task)
    available = {"read_project_records", "inspect_receipt"}
    with CaptureQueriesContext(connections["default"]) as narrow:
        history = runtime.history_result(action, task, agent, available, {})
    with CaptureQueriesContext(connections["default"]) as live:
        current = runtime.history_result(action, task, agent, available, {}, latest=True)
    assert history["records"] == next_page["records"] == current["records"]
    assert "total" not in history and history["selection"] == next_page["selection"]
    assert current["total"] == 3 and len(narrow) < len(live)
    dataset.name = suite.name = "Moved"
    dataset.save(update_fields=["name"])
    suite.save(update_fields=["name"])
    assert runtime.history_result(action, task, agent, available, {})["records"] == []


def test_handoff_pages_reopen_each_cited_record_without_losing_the_cursor():
    ctx = mcp_context()
    caller = Caller(ctx.project, timezone.now())
    dataset = Dataset.objects.create(project=ctx.project, name="Training observations")
    suite = EvalSet.objects.create(project=ctx.project, name="Held-out observations")
    producer = tasks.submit_request(
        ctx.project, ctx.user, text="Inspect the available observations", request_key="observations"
    )
    expected = {}
    for step, reference in enumerate((f"dataset:{dataset.pk}", f"evaluation_set:{suite.pk}"), 1):
        result = platform_operations.execute(
            "read_project_records", caller, {"reference": reference}
        )
        action = AgentAction.objects.create(
            run=AgentRun.objects.create(
                task=producer, step=step, state="accepted", lease_until=timezone.now()
            ),
            operation="read_project_records",
            state="succeeded",
            result=result,
        )
        expected[str(action.pk)] = reference
    producer.state = "succeeded"
    producer.result = {"evidence": [f"action:{action}" for action in expected]}
    producer.save(update_fields=["state", "result"])
    handle = {
        "operation": "inspect_handoff",
        "parameters": {"producer": str(producer.pk), "limit": 1},
    }
    observed = {}
    while handle:
        page = platform_operations.execute(handle["operation"], caller, handle["parameters"])
        for source in page["sources"]:
            assert source["action"] not in observed
            (output,) = source["outputs"]
            read = output["reads"][0]
            reopened = platform_operations.execute(read["operation"], caller, read["parameters"])
            observed[source["action"]] = reopened["records"][0]["reference"]
        handle = page["next_read"]
    assert observed == expected


def test_checkpoint_handoff_pins_producer_when_two_jobs_retain_identical_weights(fake_llm):
    ctx = mcp_context()
    _, dataset, _, _ = training_setup(ctx)
    bot = ManagedAgent.objects.create(
        project=ctx.project,
        created_by=ctx.user,
        name="Trainer",
        goal="Train models",
        request_key="trainer",
        fingerprint="f" * 64,
    )
    parent = tasks.submit_request(
        ctx.project, ctx.user, text="Review the checkpoint", request_key="review-model"
    )
    producer = admit_assignment(
        parent, assignment_definition(parent, bot, key="training", brief="Produce a checkpoint")
    )
    digest = "af" * 32
    job_params = dict(
        project=ctx.project,
        dataset=dataset,
        cell=dataset.active_cell,
        base_model="fixture",
        status="succeeded",
        result={"artifact_identity": digest},
    )
    job = FinetuningJob.objects.create(**job_params)
    FinetuningJob.objects.create(**job_params)
    action = AgentAction.objects.create(
        run=runtime.claim(producer.pk),
        operation="train_model",
        state="succeeded",
        result={
            "job": str(job.pk),
            "checkpoint": {"fingerprint": digest},
            "state": "succeeded",
            "private": "do not relay",
        },
    )
    producer.state, producer.result = "succeeded", {"evidence": [f"action:{action.pk}"]}
    producer.save(update_fields=["state", "result"])
    parent.grant = {
        **parent.grant,
        "operations": [
            "inspect_handoff",
            "read_project_records",
            "inspect_receipt",
            "inspect_graph_memory",
            "traverse_platform_graph",
        ],
    }
    parent.save(update_fields=["grant"])
    caller = Caller(ctx.project, timezone.now(), task=parent)
    params = {"producer": str(producer.pk)}
    page = platform_operations.execute("inspect_handoff", caller, params)
    assert page["objective"] is None
    (source,) = page["sources"]
    (checkpoint,) = [x for x in source["outputs"] if x["kind"] == "artifact"]
    assert checkpoint["resource"] == f"training_run:{job.pk}"
    assert checkpoint["reference"] == f"checkpoint:{digest}"
    subject = checkpoint["resource"]
    node = next(
        n
        for n in context_graph.inspect(ctx.project, roots=[subject])["nodes"]
        if n["reference"] == subject
    )
    evidence = [{"reference": subject, "fingerprint": node["fingerprint"]}]
    claim = graph_memory.publish(
        ctx.project,
        ctx.user,
        subject=subject,
        claim="Needs external validation",
        limitations="Pilot only",
        evidence=evidence,
        request_key="first-claim",
    )
    graph_memory.publish(
        ctx.project,
        ctx.user,
        subject=subject,
        claim="Independent verification still pending",
        limitations="Pilot only",
        evidence=evidence,
        request_key="revised-claim",
        supersedes=claim.pk,
    )
    for read in checkpoint["reads"]:
        facts = platform_operations.execute(read["operation"], caller, read["parameters"])
        if read["operation"] == "read_project_records":
            assert facts["records"][0]["facts"]["artifact_identity"] == digest
        if read["operation"] == "inspect_graph_memory":
            assert [entry["status"] for entry in facts["entries"]] == ["superseded", "current"]
            assert facts["entries"][1]["evidence"][subject]["fingerprint"] == node["fingerprint"]
    shared = platform_operations.execute(
        source["read"]["operation"], caller, source["read"]["parameters"]
    )
    assert shared["outputs"]["artifact"] == [f"checkpoint:{digest}"] and "private" not in str(
        shared
    )
    with pytest.raises(InputValidationError):
        platform_operations.execute(
            "inspect_handoff", Caller(mcp_context().project, timezone.now()), params
        )
    unrelated = tasks.submit_request(
        ctx.project, ctx.user, text="Unrelated work", request_key="unrelated"
    )
    with pytest.raises(InputValidationError):
        platform_operations.execute(
            "inspect_handoff", Caller(ctx.project, timezone.now(), task=unrelated), params
        )


def test_checkpoint_comparison_refuses_an_unverified_job_without_starting_compute(fake_llm):
    ctx = mcp_context()
    _, dataset, evaluation, _ = training_setup(ctx)
    job = FinetuningJob.objects.create(
        project=ctx.project,
        dataset=dataset,
        cell=dataset.active_cell,
        base_model="fixture",
        status="succeeded",
        hyperparameters={"objective": "decision_cross_entropy"},
    )
    agent = ManagedAgent.objects.create(
        project=ctx.project,
        created_by=ctx.user,
        name="Qualifier",
        goal="Qualify checkpoints",
        request_key="qualifier",
        fingerprint="a" * 64,
    )
    task = tasks.submit(agent, ctx.user, text="Benchmark the checkpoint", request_key="benchmark")
    select_operation(fake_llm, task, "benchmark_checkpoint")
    reply(
        fake_llm,
        operation="benchmark_checkpoint",
        parameters={"job": str(job.pk), "held_out_cell": str(evaluation.active_cell.pk)},
    )
    runtime.advance(task.pk)
    action = task.runs.latest("step").action
    assert action.state == "failed" and not task.decisions.exists()
    assert not NativeEvaluationPlan.objects.filter(project=ctx.project).exists()


@pytest.mark.parametrize("correction", ["object", "still-invalid", "second-field"])
def test_schema_rejection_requires_complete_correction_before_dispatch(fake_llm, correction):
    ctx = mcp_context()
    data = Dataset.objects.create(project=ctx.project, name="Source")
    land.land_rows(data, [{"metadata": {"value": 1}}])
    data.refresh_from_db()
    bot = ManagedAgent.objects.create(
        project=ctx.project,
        created_by=ctx.user,
        name="Steward",
        goal="Prepare data",
        request_key="steward",
    )
    task = tasks.submit(bot, ctx.user, text="Prepare data", request_key="repair")
    args = dict(
        source_cell=str(data.active_cell.pk),
        source_fingerprint=data.active_cell.fingerprint,
        name="Reformat",
        python="import json, sys",
        output_schema={"metadata": "object", "request_id": "string"},
    )
    select_operation(fake_llm, task, "prepare_dataset")
    rejected = decision_response(operation="prepare_dataset", parameters=args)
    rejected["tool_calls"][0]["function"]["arguments"] = json.dumps(
        {**args, "output_schema": {"metadata": "json"}}
    )
    fake_llm.on(lambda req: req.is_agent_turn, rejected)
    runtime.advance(task.pk)
    rejection = task.runs.latest("step")
    assert rejection.state == "invalid_response" and not hasattr(rejection, "action")
    feedback = runtime.packet(type(task).objects.get(pk=task.pk))["decision_feedback"]
    assert feedback["validation"] == {
        "code": "enum",
        "field": "/output_schema/metadata",
    }
    assert not DatasetPipelineRun.objects.filter(dataset=data).exists()
    corrected = decision_response(operation="prepare_dataset", parameters=args)
    parameters = json.loads(corrected["tool_calls"][0]["function"]["arguments"])
    if correction == "still-invalid":
        parameters["output_schema"]["metadata"] = "json"
    elif correction == "second-field":
        parameters["mode"] = "wrong"
    corrected["tool_calls"][0]["function"]["arguments"] = json.dumps(parameters)
    fake_llm.on(lambda req: req.is_agent_turn, corrected)
    runtime.advance(task.pk)
    task.refresh_from_db()
    run = task.runs.latest("step")
    if correction == "object":
        action = run.action
        assert action.state == "succeeded"
        assert action.result["plan"]["source_fingerprint"] == data.active_cell.fingerprint
        assert action.result["plan"]["output_schema"] == {
            "metadata": "object",
            "request_id": "string",
        }
        assert DatasetPipelineRun.objects.filter(dataset=data).count() == 1
    else:
        assert task.state == "queued" and task.result["reason"] == "invalid_decision"
        assert run.state == "invalid_response" and not hasattr(run, "action")
        assert not DatasetPipelineRun.objects.filter(dataset=data).exists()
        fake_llm.on(
            lambda req: req.is_agent_turn,
            decision_response(operation="prepare_dataset", parameters=args),
        )
        runtime.advance(task.pk)
        assert task.runs.latest("step").action.state == "succeeded"
        assert DatasetPipelineRun.objects.filter(dataset=data).count() == 1


def test_received_malformed_decision_can_be_corrected_without_dispatch(fake_llm, caplog):
    ctx = mcp_context()
    task = tasks.submit_request(
        ctx.project, ctx.user, text="Inspect deployments", request_key="repair-format"
    )
    fake_llm.on(
        lambda req: req.is_agent_turn,
        'Inspecting. {"operation":"inspect_deployments"}',
    )
    runtime.advance(task.pk)
    task.refresh_from_db()
    assert task.state == "queued" and not AgentAction.objects.filter(run__task=task).exists()
    assert "Inspecting. " not in caplog.text
    select_operation(fake_llm, task, "inspect_deployments")
    reply(fake_llm, operation="inspect_deployments", parameters={})
    runtime.advance(task.pk)
    assert task.runs.latest("step").action.operation == "inspect_deployments"


@pytest.mark.parametrize("paired, expected_state", [(0, "failed"), (2, "completed")])
def test_checkpoint_settlement_requires_shared_scored_cases(paired, expected_state):
    ctx = mcp_context()
    _, dataset, _, _ = training_setup(ctx)
    task = tasks.submit_request(
        ctx.project, ctx.user, text="Compare", request_key="checkpoint-settlement"
    )
    run = AgentRun.objects.create(task=task, step=1, lease_until=timezone.now())
    action = AgentAction.objects.create(
        run=run, operation="benchmark_checkpoint", state="succeeded"
    )
    arms = ["base", "candidate"]
    plan = NativeEvaluationPlan.objects.create(
        project=ctx.project,
        request_key=f"agent-checkpoint:{action.pk}",
        final_cell=dataset.active_cell,
        config={"participants": [{"key": key} for key in arms]},
        state="completed",
        results={
            "comparisons": {
                "candidate": {
                    "raw": {"benchmarks": {"suite": {"expected": 2, "paired_decisions": paired}}}
                }
            },
            "completion": {
                "coverage": {
                    "final": {key: {"expected": 2, "scored": 2 if paired else 1} for key in arms}
                }
            },
        },
    )
    action.result = {"evaluation": str(plan.pk)}
    action.save(update_fields=["result"])
    observation = training.settle_comparison(action)
    assert observation.result["state"] == expected_state
    assert bool(training.comparison_outputs(observation.result)) == (expected_state == "completed")


def test_wide_dataset_query_keeps_small_fields_and_can_read_an_exact_large_value_slice():
    ctx = mcp_context()
    ds = Dataset.objects.create(project=ctx.project, name="Wide receipts")
    land.land_rows(
        ds, [{"id": "first", "text": "a" * 40000}, {"id": "second", "text": "z" * 40000}]
    )
    ds.refresh_from_db()
    caller = Caller(ctx.project, timezone.now())
    params = {"cell": str(ds.active_cell.pk), "sql": "SELECT id, text FROM t ORDER BY id"}
    preview = platform_operations.execute("query_dataset_version", caller, params)
    assert preview["rows"] == [{"id": "first"}] and preview["has_more"]
    assert preview["omitted_values"][0]["fields"]["text"]["encoded_bytes"] >= 40000
    result = platform_operations.execute(
        "query_dataset_version",
        caller,
        {**params, "sql": "SELECT right(text,3) AS tail FROM t WHERE id='second'"},
    )
    assert result["rows"] == [{"tail": "zzz"}] and not result["has_more"]


def test_saved_signal_selection_opens_without_restating_its_filters(trace_collector, fake_llm):
    ctx = mcp_context()
    trace_ids = sorted(uuid4().hex for _ in range(2))
    stamp = int((timezone.now() - timedelta(minutes=1)).timestamp() * 1000)
    events = [
        {
            "id": f"event-{i}",
            "dedupeKey": f"signal-{i}",
            "traceId": trace_ids[index],
            "signalType": kind,
            "serviceName": service,
            "occurredAtMs": stamp + i,
            "severity": "warning",
        }
        for i, (index, kind, service) in enumerate(
            [(0, "errors", "research"), (0, "high_cost", "tools"), (1, "high_cost", "tools")]
        )
    ]
    otel_collector.import_demo_state(ctx.project.pk, [], events)
    task = tasks.submit_request(
        ctx.project, ctx.user, text="Review signals", request_key="mixed-signals"
    )
    record_plan(task)
    select_operation(fake_llm, task, "inspect_signals")
    reply(fake_llm, operation="inspect_signals", parameters={})
    runtime.advance(task.pk)
    selection = str(task.runs.latest("step").action.pk)

    def page(**filters):
        select_operation(fake_llm, task, "inspect_trace_collection")
        reply(
            fake_llm,
            operation="inspect_trace_collection",
            parameters={"selection": selection, **filters},
        )
        runtime.advance(task.pk)
        action = task.runs.latest("step").action
        assert action.state == "succeeded", action.result
        return action.result

    first = page(limit=1)
    assert first["total"] == 2 and first["traces"][0]["trace_id"] == trace_ids[0]
    assert {item["signal_type"] for item in first["traces"][0]["memberships"]} == {
        "errors",
        "high_cost",
    }
    last = page(limit=1, offset=first["next_offset"])
    assert last["traces"][0]["trace_id"] == trace_ids[1] and last["next_offset"] is None
    narrow = page(signalType="errors", serviceName="research")
    assert [row["trace_id"] for row in narrow["traces"]] == [trace_ids[0]]
    assert narrow["traces"][0]["signal_type"] == "errors"

    params = {
        "operation": "inspect_trace_collection",
        "parameters": {"selection": selection, "limit": 1},
    }
    replayed = call_tool("read_project_operation", params, ctx)
    assert replayed.structuredContent["result"]["traces"] == first["traces"]
    assert call_tool("read_project_operation", params, mcp_context()).isError


@pytest.mark.parametrize("terminal", ["completed", "blocked"])
def test_delegated_workshop_keeps_pinned_sources_and_rejects_empty_completion(fake_llm, terminal):
    ctx = mcp_context(["read", "write"])
    agent = next(
        a for a in managed_agents.install_specialists(ctx.project) if a.specialty == "data"
    )
    dataset = Dataset.objects.create(project=ctx.project, name="Evidence")
    land.land_rows(dataset, [{"input": "observation", "result": "success"}])
    dataset.refresh_from_db()
    source = dataset.active_cell
    # Each request has its own pre-action context and a receipt for the actual execution.
    for state in ("failed", "completed"):
        _, lead = assignment(project=ctx.project, user=ctx.user, request_key=state)
        ResearchAction.objects.create(
            agent=lead,
            request_key="model-call",
            tool="model",
            fingerprint="a" * 64,
            state="completed",
            completed_at=timezone.now(),
            usage={"served_model": lead.model},
            arguments={
                "messages": [{"role": "user", "content": "Inspect the project"}],
                "tools": [
                    {
                        "type": "function",
                        "function": {"name": "explore_context", "parameters": {"type": "object"}},
                    }
                ],
            },
            result={
                "calls": [
                    {
                        "id": "call",
                        "function": {
                            "name": "explore_context",
                            "arguments": '{"operation":"catalog"}',
                        },
                    }
                ]
            },
        )
        ResearchAction.objects.create(
            agent=lead,
            request_key="call",
            arguments={"operation": "catalog"},
            tool="explore_context",
            fingerprint="b" * 64,
            state=state,
            completed_at=timezone.now(),
            result={"error": "Source missing", "type": "DatasetError"}
            if state == "failed"
            else {"count": 1},
        )
    task = tasks.admit(
        ctx.project,
        ctx.user,
        agent=agent,
        source="chat",
        event_key="workshop",
        objective="Prepare training examples",
        payload={},
        chat=tasks.create_chat(ctx.project, ctx.user, "workshop"),
    )
    params = {
        "source": {"cell": str(source.pk), "fingerprint": source.fingerprint},
        "objective": "Find defensible training labels and publish if suitable",
    }
    select_operation(fake_llm, task, "assemble_dataset")
    reply(fake_llm, operation="assemble_dataset", parameters=params)
    runtime.advance(task.pk)
    task.refresh_from_db()
    action = task.runs.latest("step").action
    assert task.state == "running" and action.native_state == "running", action.result
    work = action.workshop_task
    assert work.dataset_id != source.dataset_id
    assert work.actions.get(sequence=0).receipt["source_cell"] == str(source.pk)
    assert work.execution_mandate["sources"][0]["fingerprint"] == source.fingerprint
    turn = workshop_agent.Turn(work, source, {}, None)
    candidate = [{"tool": "explore_context", "arguments": {"operation": "catalog"}}]
    discovered = turn.find_sources("dataset", "Evidence")
    assert str(dataset.pk) in {item["id"] for item in discovered["records"]}
    validated = turn.check_tool_calls(candidate)
    assert validated["checks"][0]["status"] == "accepted"
    catalog = turn.search_training_models(family="decision", limit=1)
    assert catalog["total"] >= 1 and catalog["models"][0]["family"] == "decision"
    args = captures.WorkloadCases(role=lead.role, tool="explore_context")
    gather, _ = lifecycle.claim(work.pk, 2, "capture_workload_cases", args.model_dump())
    landing = captures.submit(work, gather, args)
    assert captures.submit(work, gather, args).pk == landing.pk
    land_task.apply(kwargs=landing.inputs, task_id=str(landing.pk), throw=True)
    capture = captures.capture(work, gather, args)
    extracted = list(rows.iter_rows(Dataset.objects.get(pk=capture["dataset"]).active_cell))
    assert {r.extra["tool_execution_receipts"][0]["state"] for r in extracted} == {
        "failed",
        "completed",
    }
    assert len({r.extra["conversation_id"] for r in extracted}) == 2
    available = turn.read_case_evidence(cell=capture["cell"], row=0)
    assert [item["timing"] for item in available["calls"]] == ["outcome"]
    detail = turn.read_case_evidence(cell=capture["cell"], row=0, tool_call_id="call")
    assert detail["receipt"] == extracted[0].extra["tool_execution_receipts"][0]["receipt"]
    with pytest.raises(DatasetError, match="No matching retained tool execution"):
        turn.read_case_evidence(cell=capture["cell"], row=0, tool_call_id="unrelated")
    with pytest.raises(DatasetError, match="no retained executable publication"):
        turn.read_preparation_source(cell=capture["cell"])
    package = retained_package(ctx.project, ctx.user, [identity_script()])
    recipe = call(
        ctx,
        "save_dataset_pipeline",
        name="Saved transform",
        request_key="code-read",
        package=package,
    )["pipeline"]
    execution = execute(ctx, dataset, recipe, "saved-code", source_cell=source)
    output = execution["details"]["output_cell"]
    retained = turn.read_preparation_source(cell=output, path="step_0.py", offset=4)
    assert retained["run"] == execution["id"]
    assert retained["file"]["content"].startswith("transform(rows, parameters)")
    lifecycle.record_action(gather.pk, "completed", capture)
    checked = platform_operations.execute(
        "check_captured_tool_arguments",
        Caller(ctx.project, timezone.now(), task=task),
        {"cell": capture["cell"], "tool": "explore_context", "state": "completed"},
    )
    assert checked["checks"][0]["status"] == "accepted"
    task.grant["operations"] = ["assemble_dataset"]
    task.save(update_fields=["grant"])
    assert "check_tool_calls" not in {tool["name"] for tool in workshop_agent.tools(work)}
    with pytest.raises(DatasetError, match="delegated grant"):
        turn.check_tool_calls(candidate)
    with pytest.raises(DatasetError, match="delegated grant"):
        turn.find_sources("dataset", "Evidence")
    with pytest.raises(DatasetError, match="delegated grant"):
        turn.read_receipt(str(action.pk))
    work.state = terminal
    work.save(update_fields=["state"])
    select_operation(fake_llm, task, "finish")
    reply(fake_llm, operation="finish", text="Completed")
    runtime.advance(task.pk)
    action.refresh_from_db()
    assert action.result["workshop_state"] == terminal
    assert action.state == "failed" and action.result["published"] is None
    checked = platform_operations.OPERATIONS["assemble_dataset"].check_acceptance(
        Caller(ctx.project, timezone.now()),
        action,
        findings.OutputSelection(validator="artifact.retained.v1", validity="revalidate"),
    )
    assert checked.status != "accepted" and not checked.outputs


def test_comparison_manifest_resolves_detached_training_job_and_frozen_input():
    ctx = mcp_context()
    _, dataset, _, _ = training_setup(ctx)
    cell = dataset.active_cell
    job = FinetuningJob.objects.create(
        project=ctx.project, dataset=dataset, cell=cell, status="succeeded"
    )
    plan = NativeEvaluationPlan.objects.create(
        project=ctx.project,
        final_cell=cell,
        state="completed",
        config={
            "participants": [{"key": "candidate", "kind": "trained", "job": str(job.pk)}],
            "suites": {
                "final": {
                    "cell": str(cell.pk),
                    "fingerprint": cell.fingerprint,
                    "rows": cell.rows,
                    "expected_output": "sealed answer",
                }
            },
        },
    )
    ref = f"native_evaluation:{plan.pk}"

    def read(operation, params):
        result = call_tool(
            "read_project_operation", {"operation": operation, "parameters": params}, ctx
        )
        assert not result.isError, result
        return result.structuredContent["result"]

    row = read("read_project_records", {"reference": ref})["records"][0]
    locator = row["manifest_read"]
    page = read(locator["operation"], locator["parameters"])
    manifest = next(n["input_manifest"] for n in page["nodes"] if n["reference"] == ref)
    assert manifest["participants"][0]["training_run"] == f"training_run:{job.pk}"
    assert manifest["suites"]["final"] == {
        "cell": f"cell:{cell.pk}",
        "fingerprint": cell.fingerprint,
        "rows": cell.rows,
        "sealed": True,
        "fingerprint_of": "pinned dataset version bytes",
    }
    linked = read(
        "traverse_platform_graph",
        {"reference": ref, "kind": "training_run", "relationship": "compares_checkpoint"},
    )
    assert any(e["target"] == f"training_run:{job.pk}" for e in linked["edges"])
    assert not read("read_project_records", {"reference": f"cell:{cell.pk}"})["records"]


def admitted_connector(fake_llm, *, vendor=None):
    from fakes.vendors import LangfuseAPI, Step

    from collector import make_connector
    from overbae.models import ConnectorSyncRun

    ctx = mcp_context(["read", "write"])
    vendor = vendor or LangfuseAPI()
    start = timezone.now() - timedelta(hours=1)
    vendor.record(
        uuid4().hex, [Step("request", "span", None, start=start, end=start + timedelta(seconds=1))]
    )
    fake_llm.network.vendors.append(vendor)
    credential = make_connector(
        "langfuse",
        project=ctx.project,
        base_url=vendor.host,
        api_secret="secret",
        source_project_id="lf-project",
        lookback_days=1,
    )
    credential.capability_mapping_confirmed = True
    credential.save(update_fields=["capability_mapping_confirmed"])
    role = next(
        agent
        for agent in managed_agents.install_specialists(ctx.project)
        if agent.specialty == "data"
    )
    task = tasks.admit(
        ctx.project,
        ctx.user,
        source="api",
        event_key="connector",
        objective="Import the configured observations",
        agent=role,
        payload={},
    )
    operation = platform_operations.OPERATIONS["sync_connector"]
    caller = Caller(ctx.project, task.event.created_at, task=task)
    assert operation.allowed(caller)
    original = task.grant
    task.grant = {**task.grant, "operations": ["read_project_records"]}
    assert not operation.allowed(caller)
    task.grant = original
    select_operation(fake_llm, task, "sync_connector")
    fake_llm.on(
        lambda request: request.is_agent_turn,
        decision_response(operation="sync_connector", parameters={"connector": str(credential.pk)}),
    )
    runtime.advance(task.pk)
    action = task.runs.latest("step").action
    assert action.native_state == "running", action.result
    sync = ConnectorSyncRun.objects.get(pk=action.result["connector_sync"])
    assert sync.request_key == f"agent-connector:{action.pk}"
    return ctx, role, credential, task, action, sync, vendor


@pytest.mark.usefixtures("trace_collector", "slept")
@pytest.mark.parametrize("outcome", ["completed", "cancelled", "role_revoked", "source_changed"])
def test_configured_connector_is_a_native_data_capability(fake_llm, outcome):
    from collector import stored_spans
    from overbae.models import ConnectorSyncRun
    from overbae.services.platform_operations import connectors
    from overbae.tasks.connector_sync import sync_connector_chunk

    ctx, role, credential, task, action, sync, vendor = admitted_connector(fake_llm)
    if outcome == "cancelled":
        native_lifecycle.cancel(task)
        native_lifecycle.reconcile(action.pk)
    elif outcome == "role_revoked":
        role.enabled = False
        role.save(update_fields=["enabled"])
    elif outcome == "source_changed":
        credential.api_key = "other-source"
        credential.save(update_fields=["api_key"])
    else:
        task.deadline = timezone.now() - timedelta(seconds=1)
        task.save(update_fields=["deadline"])
        tasks.expire_episode(task)
    sync_connector_chunk(str(credential.pk), str(sync.pk))
    native_lifecycle.reconcile(action.pk)
    action.refresh_from_db()
    sync.refresh_from_db()
    if outcome == "completed":
        assert action.native_state == "succeeded", action.result
        assert sync.status == "completed" and sync.spans_created == 1
        assert connectors.outputs(action.result) == {"execution": [f"connector_sync:{sync.pk}"]}
        assert len(stored_spans(ctx.project)) == 1
    else:
        assert action.native_state in {"cancelled", "failed"}, action.result
        assert not stored_spans(ctx.project) and not vendor.requests
        assert connectors.outputs(action.result) == {}
    calls = len(vendor.requests)
    sync_connector_chunk(str(credential.pk), str(sync.pk))
    assert len(vendor.requests) == calls
    assert ConnectorSyncRun.objects.filter(credential=credential).count() == 1


@pytest.mark.usefixtures("trace_collector", "slept")
@pytest.mark.parametrize("fault", ["before", "after", "rollback"])
def test_revoked_connector_reconciles_staged_publication_without_republishing(
    fake_llm, settings, scripted, fault
):
    import httpx
    from django.db import connection

    from collector import stored_spans
    from overbae.services.platform_operations import connectors
    from overbae.tasks.connector_sync import sync_connector_chunk

    ctx, role, credential, task, action, sync, vendor = admitted_connector(fake_llm)
    upstream = settings.OTEL_URL
    settings.OTEL_URL = "https://collector-revocation.test"
    failed = True

    def forward(call):
        publication = call.path.endswith("/PublishTraceImport")
        if publication and failed and fault == "before":
            raise httpx.ReadTimeout("Publication not acknowledged")
        response = httpx.post(upstream + call.path, content=call.body, headers=call.headers)
        if publication and failed and fault == "after":
            raise httpx.ReadTimeout("Reply lost after commit")
        return response.status_code, {"content-type": "application/json"}, response.content

    proxy = scripted(settings.OTEL_URL).then(forward)

    class WorkerExit(BaseException):
        pass

    def crash_after_ingestion(execute, sql, params, many, context):
        if sql.startswith('UPDATE "overbae_connectorsyncrun"') and stored_spans(ctx.project):
            raise WorkerExit()
        return execute(sql, params, many, context)

    if fault == "rollback":
        with pytest.raises(WorkerExit), connection.execute_wrapper(crash_after_ingestion):
            sync_connector_chunk(str(credential.pk), str(sync.pk))
    else:
        sync_connector_chunk(str(credential.pk), str(sync.pk))
    sync.refresh_from_db()
    publication = dict(sync.result["publication"])
    observation = connectors.observe(action)
    assert observation.result["counts_status"] == "pending_readback"
    assert observation.result["traces_seen"] is observation.result["spans_created"] is None
    vendor_calls, collector_calls = len(vendor.requests), len(proxy.calls)
    role.enabled = False
    role.save(update_fields=["enabled"])
    failed = False
    native_lifecycle.reconcile(action.pk)
    action.refresh_from_db()
    sync.refresh_from_db()
    assert action.native_state == sync.status == "cancelled", action.result
    observation = connectors.observe(action)
    assert observation.cancellation_acknowledged
    expected = 0 if fault == "before" else 1
    assert observation.result["spans_created"] == observation.result["traces_seen"] == expected
    assert len(stored_spans(ctx.project)) == expected
    native_lifecycle.reconcile(action.pk)
    sync_connector_chunk(str(credential.pk), str(sync.pk))
    sync.refresh_from_db()
    assert sync.spans_created == expected and len(vendor.requests) == vendor_calls
    cancellation_calls = [
        call for call in proxy.calls[collector_calls:] if call.path.endswith("/PublishTraceImport")
    ]
    assert cancellation_calls
    assert all(
        call.json["cancel"]
        and call.json["requestKey"] == publication["request_key"]
        and call.json["fingerprint"] == publication["fingerprint"]
        for call in cancellation_calls
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("trace_collector", "slept")
@pytest.mark.parametrize("change", ["cancel", "configuration", "claim", "expired_failure"])
def test_connector_fetch_releases_locks_and_fences_late_publication(fake_llm, change):
    from fakes.vendors import LangfuseAPI

    from collector import stored_spans
    from overbae.models import ConnectorSyncRun
    from overbae.services.connectors.feedforward import save_sync_config
    from overbae.tasks.connector_sync import sync_connector_chunk

    class ControlledProvider(LangfuseAPI):
        callback = None

        def handle(self, method, url, body, headers=None):
            response = super().handle(method, url, body, headers)
            if self.callback and response is not None:
                callback, self.callback = self.callback, None
                callback()
            return response

    ctx, _, credential, task, action, sync, vendor = admitted_connector(
        fake_llm, vendor=ControlledProvider()
    )
    new_claim = uuid4()

    def change_authority():
        try:
            with transaction.atomic():
                Project.objects.select_for_update(nowait=True).get(pk=ctx.project.pk)
                if change == "cancel":
                    native_lifecycle.cancel(task)
                    native_lifecycle.reconcile(action.pk)
                elif change == "configuration":
                    save_sync_config(credential, lookback_days=2)
                elif change == "claim":
                    ConnectorSyncRun.objects.filter(pk=sync.pk).update(attempt=new_claim)
                else:
                    ConnectorSyncRun.objects.filter(pk=sync.pk).update(
                        lease_until=timezone.now() - timedelta(seconds=1)
                    )
        finally:
            connections.close_all()

    def during_fetch():
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(change_authority).result(timeout=15)
        if change == "expired_failure":
            raise ValueError("Provider response failed after the worker lost its lease")

    vendor.callback = during_fetch
    sync_connector_chunk(str(credential.pk), str(sync.pk))
    sync.refresh_from_db()
    assert not stored_spans(ctx.project)
    if change in {"claim", "expired_failure"}:
        assert sync.status == "running" and not sync.error
        if change == "claim":
            assert sync.attempt == new_claim
    else:
        assert sync.status == ("cancelled" if change == "cancel" else "failed"), sync.error
    assert sync.result["pages"] == 0 and sync.spans_created == 0


def test_compaction_keeps_the_current_read_after_a_shortened_tool_description():
    lookup = {
        "id": "description",
        "operation": "describe_operation",
        "state": "succeeded",
        "round": "first",
        "result": {"name": "read_project_records", "compacted": True},
    }
    read = {
        "id": "records",
        "operation": "read_project_records",
        "state": "succeeded",
        "round": "second",
        "result": {"records": [], "total": 0},
    }
    context = {
        "continuation": {"task": "source"},
        "inputs": {"offered_ids": [], "high_water": 0, "has_more": False},
        "messages": [{"text": "older evidence" * 1000}],
        "actions": [lookup, read],
    }
    view = observations.packet(context, 7200)
    assert observations.size(view) <= 7200
    assert view["actions"] == [lookup, read]


def test_compaction_preserves_full_recent_tool_results_when_they_fit():
    action = {
        "id": "current",
        "operation": "read",
        "state": "succeeded",
        "round": "round",
        "tool_call_id": "source",
        "parameters": {"offset": 0},
        "result": {
            "content": {
                "text": "x" * 20000,
                "offset": 0,
                "next_offset": None,
                "total_chars": 20000,
                "readback": {"operation": "read", "parameters": {"offset": 0}},
            }
        },
    }
    context = {
        "continuation": {"task": "source"},
        "inputs": {"offered_ids": [], "high_water": 0, "has_more": False},
        "operations": [{"name": "read"}, {"name": "inspect_receipt"}],
        "actions": [{**action, "id": str(i)} for i in range(8)] + [action],
        "messages": [{"text": "older evidence" * 5000}],
        "objective": "Read the complete result",
    }
    view = observations.packet(context)
    assert observations.size(view) <= observations.PACKET_BYTES
    assert view["actions"][-1] == action


@pytest.mark.parametrize("latest", ["discover", "describe_operation", "inspect_receipt"])
@pytest.mark.parametrize("limit", [7200, 56000, 500000])
def test_history_projection_preserves_the_rendered_tool_conversation(latest, limit):
    operations = ["inspect_receipt", "describe_operation", "discover"]
    rows = [
        {
            "id": str(i),
            "state": "failed" if i == 61 else "succeeded",
            "operation": "inspect_receipt",
            "parameters": {"offset": i},
            "round": str(i // 2),
            "tool_call_id": f"call_{i % 2}",
            "result": {"page": "é" * 850, "next_offset": i + 1}
            if i != 61
            else {"error": "missing"},
        }
        for i in range(64)
    ]
    rows[-2]["result"] = {"unavailable": True}
    rows[-1]["operation"] = latest
    if latest == "discover":
        rows[-1]["result"] = {"collection": "datasets", "offset": 3, "next_offset": 4}
    if latest == "describe_operation":
        rows[-1]["result"] = {"name": "discover", "input_schema": {"type": "object"}}
    context = {
        "continuation": {"task": "task"},
        "inputs": {"offered_ids": [], "high_water": 0, "has_more": False},
        "operations": [{"name": name} for name in operations],
        "actions": rows,
    }
    expected = observations.packet(context, limit)
    expanded = []

    def expand(identifier):
        expanded.append(identifier)
        return rows[int(identifier)]["result"]

    headers = [{k: v for k, v in item.items() if k != "result"} for item in rows]
    actual = observations.packet({**context, "actions": headers}, limit, expand=expand)
    assert actual == expected
    assert provider_messages.messages({"context": actual}) == provider_messages.messages(
        {"context": expected}
    )
    assert len(expanded) == len(set(expanded))
    if limit < observations.size(context):
        assert len(expanded) < len(rows)


def test_unanswered_round_preserves_every_result_and_next_character():
    rows = []
    for index, body in enumerate(["a" * 6200, "歯" * 6000, "c" * 15000]):
        read = {
            "operation": "inspect_agent_artifact",
            "parameters": {"artifact": str(uuid4()), "offset": 0, "limit": 18000},
        }
        rows.append(
            {
                "id": str(uuid4()),
                "round": "last",
                "tool_call_id": f"native_{index}",
                "state": "succeeded",
                "operation": read["operation"],
                "parameters": read["parameters"],
                "result": {
                    "content": {
                        "text": body,
                        "total_chars": len(body),
                        "offset": 0,
                        "next_offset": None,
                        "readback": read,
                    }
                },
            }
        )
    context = {
        "objective": "Summarize the evidence",
        "continuation": {"readback": {"operation": "inspect_task_context", "parameters": {}}},
        "inputs": {"offered_ids": [], "high_water": 0, "has_more": False},
        "actions": [{**rows[0], "round": "older", "id": str(uuid4())}, *rows],
        "operations": [{"name": "inspect_agent_artifact"}],
    }
    for limit in (14000, 120000):
        view = observations.packet(context, limit)
        assert observations.size(view) <= limit
        wire = provider_messages.messages({"context": view})
        messages = [m for m in wire if m["role"] == "tool"][-3:]
        assert [m["tool_call_id"] for m in messages] == [row["tool_call_id"] for row in rows]
        for result, row in zip(messages, rows, strict=True):
            payload = json.loads(result["content"])["result"]
            chunk = payload["content"]
            original = row["result"]["content"]["text"]
            assert chunk["text"] and original.startswith(chunk["text"])
            if chunk["next_offset"] is not None:
                args = payload["continue_read"]["parameters"]
                assert args["artifact"] == row["parameters"]["artifact"]
                assert chunk["text"] + original[args["offset"] :] == original
            else:
                assert chunk["text"] == original


def test_history_does_not_request_a_second_read_when_the_text_still_fits():
    read = {
        "operation": "inspect_agent_artifact",
        "parameters": {"artifact": str(uuid4()), "offset": 0, "limit": 16000},
    }
    body = "model, probability\n" * 500
    page = {
        "text": body,
        "offset": 0,
        "next_offset": None,
        "total_chars": len(body),
        "readback": read,
    }
    prior = {
        "id": "page",
        "round": "first",
        "operation": read["operation"],
        "state": "succeeded",
        "parameters": read["parameters"],
        "tool_call_id": "call1",
        "result": {"content": page},
    }
    last = {
        "id": "check",
        "round": "second",
        "state": "succeeded",
        "operation": "inspect_workspace",
        "tool_call_id": "call2",
        "parameters": {},
        "result": {"state": "running"},
    }
    context = {
        "continuation": {"task": "source"},
        "inputs": {"offered_ids": [], "high_water": 0, "has_more": False},
        "operations": [{"name": read["operation"]}, {"name": "inspect_receipt"}],
        "actions": [prior, last],
        "messages": [{"text": "older history" * 6000}],
    }
    view = observations.packet(context, 24000)
    assert observations.size(view) <= 24000
    assert view["actions"][-1] == last
    observed = view["actions"][0]["result"]
    assert observed["content"] == page and "continue_read" not in observed


def test_record_page_factors_only_identical_read_contracts():
    records = []
    for index in range(5):
        identifier = str(uuid4())
        ref = f"cell:{identifier}"
        parent = str(uuid4())
        records.append(
            {
                "reference": ref,
                "id": identifier,
                "resource_type": "dataset_version",
                "manifest_read": {
                    "operation": "traverse_platform_graph",
                    "parameters": {
                        "reference": ref,
                        "kind": "schema_field",
                        "relationship": "declares_field",
                    },
                },
                "facts": {"dataset_id": parent, **({"value": None} if index else {})},
                "related": {"dataset_id": f"dataset:{parent}"},
            }
        )
    page = {"records": records, "next_offset": 5, "total": 9}
    reduced = observations.record_page(page)
    assert observations.size(reduced) < observations.size(page)
    schema = reduced.pop("row_schema")
    assert {
        **reduced,
        "records": [observations.expand_record(row, schema) for row in reduced["records"]],
    } == page
    for variation in (
        {"related": {}},
        {"resource_type": "another_type"},
        {"manifest_read": None},
        {"id": None},
    ):
        mixed = {**page, "records": [*records[:-1], {**records[-1], **variation}]}
        assert observations.record_page(mixed) == mixed
