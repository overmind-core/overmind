import json
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from agent_fixtures import assignment_definition, decision_response, record_plan, select_operation
from django.utils import timezone
from fakes.responses_api import ResponsesAPI, response
from mcp_fixtures import call_tool, mcp_context

from overbae.core.errors import InputValidationError
from overbae.innermind import evidence
from overbae.models import AgentAction, AgentRun, AgentTask, Dataset, EvalRun
from overbae.services import (
    billing_ledger,
    managed_agents,
    otel_collector,
    platform_operations,
    research,
)
from overbae.services.agents import plans, provider_messages, runtime, tasks, tracing, triggers
from overbae.services.datasets import land
from overbae.services.platform_operations import lifecycle as native_lifecycle
from overbae.services.platform_operations.contracts import Caller
from overbae.services.workshop_agent import agent as workshop_agent
from overbae.services.workshop_agent import lifecycle as workshop_lifecycle
from overbae.services.workshop_agent import model_stream

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


def test_restoring_older_history_keeps_provider_calls_paired_with_their_own_results():
    actions = [
        {
            "round": i,
            "operation": "lookup",
            "parameters": {"row": i},
            "tool_call_id": "call_0",
            "result": {"found": i},
        }
        for i in (1, 2)
    ]
    messages = provider_messages.messages({"context": {"actions": actions}})
    calls = [tc for m in messages for tc in m.get("tool_calls", [])]
    results = {
        m["tool_call_id"]: json.loads(m["content"])["result"]
        for m in messages
        if m["role"] == "tool"
    }
    assert len(results) == len(calls) == 2
    for tc in calls:
        assert results[tc["id"]]["found"] == json.loads(tc["function"]["arguments"])["row"]


def test_specialist_diagnostics_expose_its_scope_and_only_explicitly_shared_sibling_results(
    fake_llm, settings
):
    ctx = mcp_context(["read", "write"])
    settings.RESEARCH_TELEMETRY_PROJECT_ID = str(ctx.project.pk)
    settings.RESEARCH_TELEMETRY_CAPTURE_PAYLOADS = True
    agents = managed_agents.install_specialists(ctx.project)
    root = tasks.submit_request(
        ctx.project,
        ctx.user,
        text="Investigate two independent sources",
        request_key="scoped-diagnostics",
    )
    producer = assignment_definition(root, agents[0], key="producer", brief="Inspect deployments")
    consumer = assignment_definition(root, agents[1], key="consumer", brief="Inspect the receipt")
    plan = plans.update_assignments(
        root,
        expected_revision=0,
        assignments=[producer, consumer],
        reason="Independent investigations",
        cause="initial",
    )
    producer_task = tasks.admit_assignment(
        root, plans.AssignmentRef(key="producer", revision=1), expected_plan=plan.revision
    )
    select_operation(fake_llm, producer_task, "inspect_deployments")
    fake_llm.on(
        lambda request: request.is_agent_turn,
        decision_response(operation="inspect_deployments", parameters={}),
    )
    runtime.advance(producer_task.pk)
    run = producer_task.runs.latest("step")
    consumer = consumer.model_copy(
        update={
            "revision": 2,
            "scope": consumer.scope.model_copy(update={"receipt_bindings": [run.action.pk]}),
        }
    )
    plan = plans.update_assignments(
        root,
        expected_revision=plans.snapshot(root).revision,
        assignments=[consumer],
        reason="Share the exact deployment observation",
        cause="share",
    )
    consumer_task = tasks.admit_assignment(
        root, plans.AssignmentRef(key="consumer", revision=2), expected_plan=plan.revision
    )
    caller = Caller(ctx.project, timezone.now(), task=consumer_task)
    page = platform_operations.execute(
        "inspect_agent_trace", caller, {"task": str(consumer_task.pk)}
    )
    assert {s["record_id"] for s in page["spans"] if s["kind"] == "task"} == {str(consumer_task.pk)}
    assert all(
        s["parent_span_id"] is None or s["parent_span_id"] in {t["span_id"] for t in page["spans"]}
        for s in page["spans"]
    )
    with pytest.raises(InputValidationError):
        platform_operations.execute("inspect_agent_trace", caller, {"task": str(producer_task.pk)})
    with pytest.raises(InputValidationError):
        platform_operations.execute(
            "inspect_agent_step", caller, {"run": str(run.pk), "section": "context"}
        )
    result = platform_operations.execute(
        "inspect_agent_step", caller, {"run": str(run.pk), "section": "result"}
    )
    assert (
        result["captured"] and json.loads(result["content"])["operation"] == "inspect_deployments"
    )
    usage = platform_operations.execute("summarize_agent_performance", caller, {})["model_usage"]
    assert usage["model_calls"] == 0
    operator = platform_operations.execute(
        "inspect_agent_trace", Caller(ctx.project, timezone.now()), {"task": str(root.pk)}
    )
    assert {str(root.pk), str(producer_task.pk), str(consumer_task.pk)} <= {
        s["record_id"] for s in operator["spans"] if s["kind"] == "task"
    }


def read(ctx, operation, **parameters):
    return call_tool(
        "read_project_operation", {"operation": operation, "parameters": parameters}, ctx
    )


def owned_workshop(fake_llm, capture_settings=None):
    ctx = mcp_context(["read", "write"])
    if capture_settings:
        capture_settings.RESEARCH_TELEMETRY_PROJECT_ID = str(ctx.project.pk)
        capture_settings.RESEARCH_TELEMETRY_CAPTURE_PAYLOADS = True
    bot = next(
        agent
        for agent in managed_agents.install_specialists(ctx.project)
        if agent.specialty == "data"
    )
    dataset = Dataset.objects.create(project=ctx.project, name="Trace source")
    land.land_rows(dataset, [{"input": "observation", "result": "success"}], user=ctx.user)
    dataset.refresh_from_db()
    source = dataset.active_cell
    task = tasks.admit(
        ctx.project,
        ctx.user,
        agent=bot,
        source="direct",
        event_key="workshop-trace",
        objective="Inspect the source contract",
        payload={},
    )
    select_operation(fake_llm, task, "assemble_dataset")
    fake_llm.on(
        lambda request: request.is_agent_turn,
        decision_response(
            **{
                "operation": "assemble_dataset",
                "parameters": {
                    "source": {"cell": str(source.pk), "fingerprint": source.fingerprint},
                    "objective": "Inspect the contract and report what it requires",
                },
            }
        ),
    )
    runtime.advance(task.pk)
    task.refresh_from_db()
    action = task.runs.latest("step").action
    assert task.state == "running" and action.native_state == "running", action.result
    return ctx, task, action, action.workshop_task


@pytest.mark.parametrize("lost_stream", [False, True])
def test_owned_workshop_calls_are_retained_once(fake_llm, lost_stream, settings, trace_collector):
    ctx, task, owner, work = owned_workshop(fake_llm)
    settings.RESEARCH_TELEMETRY_PROJECT_ID = str(ctx.project.pk)
    settings.RESEARCH_TELEMETRY_CAPTURE_PAYLOADS = True
    contract = response(
        "contract", {"topic": "decision_train"}, summary=["private-workshop-reasoning"]
    )
    finish = response("finish", {"outcome": "answered", "text": "Inspected the training contract."})

    def lose_stream(send, request):
        send({"type": "response.created", "response": {"id": "resp_lost"}})
        raise ConnectionResetError("stream lost")

    replies = ([lose_stream] if lost_stream else []) + [contract, finish]
    AgentTask.objects.filter(pk=task.pk).update(trace_export_due_at=None)
    with (
        ResponsesAPI(*replies) as api,
        model_stream.ModelStream(url=api.url, api_key="test", waits=(0,)) as model,
    ):
        assert workshop_agent.run(work.pk, model)["state"] == "completed"
        first = read(ctx, "inspect_agent_trace", task=str(task.pk), limit=100).structuredContent[
            "result"
        ]
        assert workshop_agent.run(work.pk, model)["state"] == "completed"
        repeated = read(ctx, "inspect_agent_trace", task=str(task.pk), limit=100).structuredContent[
            "result"
        ]
        assert len(api.requests) == (3 if lost_stream else 2)
    assert first == repeated
    spans = first["spans"]
    workshop = next(span for span in spans if span["record_id"] == str(work.pk))
    assert workshop["parent_span_id"] == tracing.span_id("tool", owner.pk)
    models = [span for span in spans if span["kind"] == "workshop_model"]
    assert len(models) == 2
    assert {span["attributes"]["gen_ai.response.id"] for span in models} == {
        contract["id"],
        finish["id"],
    }
    assert sum(span["attributes"]["gen_ai.usage.input_tokens"] for span in models) == 20
    assert sum(span["attributes"]["gen_ai.usage.output_tokens"] for span in models) == 10
    assert all("cost_usd" not in span["attributes"] for span in models)
    usage = first["summary"]["model_usage"]
    assert usage["retained_calls"] == (3 if lost_stream else 2) + task.runs.count()
    assert usage["incomplete_calls"] == int(lost_stream)
    attempts = [span for span in spans if span["kind"] == "workshop_attempt"]
    assert len(attempts) == (3 if lost_stream else 2)
    if lost_stream:
        lost = next(
            span for span in attempts if span["attributes"].get("gen_ai.response.id") == "resp_lost"
        )
        assert lost["state"] == "unknown"
        assert "gen_ai.usage.input_tokens" not in lost["attributes"]
    report = read(ctx, "summarize_agent_performance").structuredContent["result"]
    assert report["model_usage"]["all_models"] == usage
    tool = work.actions.get(name="contract")
    contract_model = next(
        span for span in models if span["attributes"]["gen_ai.response.id"] == contract["id"]
    )
    assert sum(span["record_id"] == str(tool.pk) for span in spans) == 1
    assert (
        next(span for span in spans if span["record_id"] == str(tool.pk))["parent_span_id"]
        == contract_model["span_id"]
    )
    task.refresh_from_db()
    assert task.trace_export_due_at is not None
    assert read(mcp_context(), "inspect_agent_trace", task=str(task.pk)).isError
    tracing.export(task, include_retained=True)
    exported = otel_collector.fetch_traces(ctx.project.pk, [task.pk.hex])[task.pk.hex]
    payloads = json.dumps([span.attributes for span in exported])
    assert "private-workshop-reasoning" not in payloads
    assert "opaque-reasoning" not in payloads
    exported_model = next(span for span in exported if span.span_id == contract_model["span_id"])
    assert json.loads(exported_model.attributes["overmind.output"])["body"]["id"] == contract["id"]
    for label in ("input", "output"):
        assert (
            sum(span.attributes.get(f"gen_ai.usage.{label}_tokens", 0) for span in exported)
            == usage[label]["reported_tokens"]
        )


def test_workshop_model_receipt_schedules_trace_while_parent_waits(fake_llm):
    _, task, _, work = owned_workshop(fake_llm)
    AgentTask.objects.filter(pk=task.pk).update(trace_export_due_at=None)
    with (
        ResponsesAPI(response("contract", {"topic": "decision_train"})) as api,
        model_stream.ModelStream(url=api.url, api_key="test", waits=(0,)) as model,
    ):
        workshop_agent.reason(work, {"turn": 0, "items": []}, model)
    task.refresh_from_db()
    assert task.state == "running"
    assert task.trace_export_due_at is not None


@pytest.mark.parametrize("capture_native", [False, True])
def test_workshop_capture_is_pinned_per_call(fake_llm, settings, trace_collector, capture_native):
    ctx, task, _, work = owned_workshop(fake_llm, settings)
    settings.RESEARCH_TELEMETRY_CAPTURE_PAYLOADS = capture_native
    with (
        ResponsesAPI(
            response("finish", {"outcome": "answered", "text": "Source inspected"})
        ) as api,
        model_stream.ModelStream(url=api.url, api_key="test") as model,
    ):
        workshop_agent.run(work.pk, model)
    settings.RESEARCH_TELEMETRY_CAPTURE_PAYLOADS = True
    tracing.export(task)
    exported = otel_collector.fetch_traces(ctx.project.pk, [task.pk.hex])[task.pk.hex]
    native = [
        span
        for span in exported
        if span.attributes.get("overmind.orchestration.kind", "").startswith("workshop")
    ]
    assert native
    models = [
        span
        for span in native
        if span.attributes.get("overmind.orchestration.kind")
        in {"workshop_model", "workshop_attempt"}
    ]
    assert all(("overmind.input" in span.attributes) is capture_native for span in models)
    root = next(
        span for span in native if span.attributes.get("overmind.orchestration.kind") == "workshop"
    )
    assert "overmind.input" in root.attributes
    assert ("overmind.output" in root.attributes) is capture_native
    tracing.export(task, include_retained=True)
    retained = otel_collector.fetch_traces(ctx.project.pk, [task.pk.hex])[task.pk.hex]
    assert any(
        span.attributes.get("overmind.output")
        for span in retained
        if span.span_id in {n.span_id for n in native}
    )


def test_research_usage_counts_responses_and_refreshes_the_owning_trace(trace_collector):
    ctx = mcp_context()
    task = tasks.submit_request(
        ctx.project, ctx.user, text="Inspect source evidence", request_key="native-owner"
    )
    work = research.create(
        ctx.project,
        user=ctx.user,
        request_key="research-evidence",
        objective="Inspect source evidence",
        task={"deliverable": "Source evidence"},
        context_roots=[],
        budget={},
    )
    lead = work.agents.get(parent__isnull=True)
    AgentAction.objects.create(
        run=runtime.claim(task.pk),
        operation="draft_workflow",
        state="succeeded",
        result={"authoring_run": str(work.pk)},
    )
    before = read(ctx, "inspect_agent_trace", task=str(task.pk)).structuredContent["result"][
        "summary"
    ]["model_usage"]
    first = research.claim(lead, "native-response", "model", {"model": lead.model})
    research.claim(lead, "not-submitted", "review_model", {"model": lead.model})
    AgentTask.objects.filter(pk=task.pk).update(trace_export_due_at=None)
    research.complete(
        first,
        {},
        usage={
            "provider_request_id": "observed-response",
            "prompt_tokens": 10,
            "completion_tokens": 5,
        },
    )
    task.refresh_from_db()
    assert task.trace_export_due_at is not None
    duplicate = research.claim(lead, "response-copy", "review_model", {"model": lead.model})
    research.complete(
        duplicate,
        {},
        usage={"provider_request_id": "observed-response", "prompt_tokens": 10},
        cost="0.12",
    )
    work.deadline = timezone.now() - timedelta(seconds=1)
    work.save(update_fields=["deadline"])
    assert research.claim(lead, "denied", "model", {}).state == "denied"
    page = read(ctx, "inspect_agent_trace", task=str(task.pk)).structuredContent["result"]
    usage = page["summary"]["model_usage"]
    assert usage["retained_calls"] == before["retained_calls"] + 1
    assert usage["input"]["reported_tokens"] == 10
    assert usage["output"]["reported_tokens"] == 5
    assert Decimal(usage["cost"]["reported_usd"]) == Decimal("0.12")
    report = read(ctx, "summarize_agent_performance").structuredContent["result"]
    assert report["model_usage"]["all_models"] == usage
    research.complete(
        duplicate, {}, usage={"provider_request_id": "observed-response", "prompt_tokens": 11}
    )
    conflict = read(ctx, "inspect_agent_trace", task=str(task.pk)).structuredContent["result"][
        "summary"
    ]["model_usage"]
    assert conflict["input"]["reported_tokens"] is None
    assert conflict["input"]["conflicting_calls"] == 1
    tracing.export(task)
    exported = otel_collector.fetch_traces(ctx.project.pk, [task.pk.hex])[task.pk.hex]
    assert all("gen_ai.usage.input_tokens" not in span.attributes for span in exported)
    assert sum(span.attributes.get("gen_ai.usage.output_tokens", 0) for span in exported) == 5


def test_unsubmitted_workshop_model_claim_is_not_usage(fake_llm):
    ctx, task, _, work = owned_workshop(fake_llm)
    before = read(ctx, "inspect_agent_trace", task=str(task.pk)).structuredContent["result"][
        "summary"
    ]["model_usage"]
    workshop_lifecycle.claim(work.pk, 1, "reason", {"request": {"model": "test"}})
    after = read(ctx, "inspect_agent_trace", task=str(task.pk)).structuredContent["result"][
        "summary"
    ]["model_usage"]
    assert after == before
    assert (
        read(ctx, "summarize_agent_performance").structuredContent["result"]["model_usage"][
            "all_models"
        ]
        == after
    )


@pytest.mark.parametrize("terminal", ["response.incomplete", "response.failed", "error"])
def test_workshop_terminal_provider_evidence_survives_agent_error_translation(fake_llm, terminal):
    ctx, task, _, work = owned_workshop(fake_llm)

    def end_stream(send, request):
        send({"type": "response.created", "response": {"id": "observed-partial"}})
        if terminal == "error":
            return {"type": "error", "status": 400, "error": {"code": "invalid_request_error"}}
        send(
            {
                "type": terminal,
                "response": {
                    "id": "observed-partial",
                    "model": "test",
                    "usage": {"input_tokens": 7, "output_tokens": 2, "total_tokens": 9},
                    "error": {"code": "invalid_request_error"},
                },
            }
        )
        raise ConnectionResetError("terminal response sent")

    with (
        ResponsesAPI(end_stream) as api,
        model_stream.ModelStream(url=api.url, api_key="test") as model,
    ):
        assert workshop_agent.run(work.pk, model)["state"] == "blocked"
        assert len(api.requests) == 1
    page = read(ctx, "inspect_agent_trace", task=str(task.pk), limit=100).structuredContent[
        "result"
    ]
    attempt = next(span for span in page["spans"] if span["kind"] == "workshop_attempt")
    assert attempt["attributes"]["gen_ai.response.id"] == "observed-partial"
    if terminal == "error":
        assert attempt["state"] == "failed"
        assert "gen_ai.usage.input_tokens" not in attempt["attributes"]
    else:
        assert attempt["state"] == terminal.removeprefix("response.")
        assert attempt["attributes"]["gen_ai.usage.input_tokens"] == 7
        assert attempt["attributes"]["gen_ai.usage.output_tokens"] == 2


def test_failed_then_corrected_tool_has_one_trace_and_private_drilldown(
    fake_llm, trace_collector, settings
):
    ctx = mcp_context()
    settings.RESEARCH_TELEMETRY_PROJECT_ID = str(ctx.project.pk)
    settings.RESEARCH_TELEMETRY_CAPTURE_PAYLOADS = True
    task = tasks.submit_request(ctx.project, ctx.user, text="Inspect serving", request_key="trace")
    record_plan(task)
    select_operation(fake_llm, task, "inspect_deployments")
    discovery = task.runs.latest("step")
    missing_deployment = str(uuid4())
    malformed = decision_response(operation="inspect_deployments")
    malformed["tool_calls"][0]["function"]["arguments"] = json.dumps(
        dict(limit="wrong", api_key="never-publish-me", reasoning_content="hidden-test-value")
    )
    for decision in [
        malformed,
        decision_response(
            operation="inspect_deployments", parameters={"deployment": missing_deployment}
        ),
        decision_response(operation="inspect_deployments"),
        decision_response(operation="finish", text="Inspected serving."),
    ]:
        fake_llm.on(lambda r: r.is_agent_turn, decision)
        runtime.advance(task.pk)
    task.refresh_from_db()
    assert task.state == "succeeded"
    args = {"task": str(task.pk)}
    page = read(ctx, "inspect_agent_trace", **args).structuredContent["result"]
    spans = page["spans"]
    assert page["summary"]["tool_outcomes"] == {"succeeded": 3, "failed": 1}
    assert page["summary"]["coordinator_and_bot_model_calls"] == 5
    discovery_fingerprint = discovery.packet["decision_contract"]["fingerprint"]
    (selected_fingerprint,) = {
        run.packet["decision_contract"]["fingerprint"] for run in task.runs.exclude(pk=discovery.pk)
    }
    assert selected_fingerprint != discovery_fingerprint
    expected_catalogues = {discovery_fingerprint: 1, selected_fingerprint: 4}
    assert {
        s["attributes"].get("tool_catalogue_fingerprint") for s in spans if s["kind"] == "model"
    } == set(expected_catalogues)
    early_page = read(ctx, "inspect_agent_trace", task=str(task.pk), limit=1).structuredContent[
        "result"
    ]
    assert early_page["summary"]["calls_by_tool_catalogue"] == expected_catalogues
    (failed,) = [s for s in spans if s["kind"] == "tool" and s["state"] == "failed"]
    assert failed["attributes"]["error.type"] == "InputValidationError"
    assert "validation.field" not in failed["attributes"]
    parent = next(s for s in spans if s["span_id"] == failed["parent_span_id"])
    model = next(
        s for s in spans if s["parent_span_id"] == parent["span_id"] and s["kind"] == "model"
    )
    assert (
        model["start_time_ns"]
        <= model["end_time_ns"]
        <= failed["start_time_ns"]
        <= failed["end_time_ns"]
    )
    detail = {"run": model["record_id"], "section": "arguments"}
    section = read(ctx, "inspect_agent_step", **detail).structuredContent["result"]
    assert json.loads(section["content"])["deployment"] == missing_deployment
    outside = mcp_context()
    assert read(outside, "inspect_agent_step", **detail).isError
    assert read(outside, "inspect_agent_trace", **args).isError
    assert "never-publish-me" not in str(spans)
    report = read(ctx, "summarize_agent_performance", source="request").structuredContent["result"]
    assert report["task_states"] == {"succeeded": 1}
    assert report["terminal_latency_ms"]["p95"] == pytest.approx(page["summary"]["elapsed_ms"])
    assert report["tool_failures"] == [{"operation": "inspect_deployments", "count": 1}]
    assert report["recent_failed_steps"] == [
        {"operation": "inspect_deployments", "trace_id": task.pk.hex, "span_id": failed["span_id"]}
    ]
    assert report["model_usage"]["model_calls"] == 5
    empty = read(outside, "summarize_agent_performance").structuredContent["result"]
    assert (
        empty["terminal_latency_ms"]["p50"] is None
        and empty["model_usage"]["reported_decision_cost_usd"] is None
    )
    settings.RESEARCH_TELEMETRY_CAPTURE_PAYLOADS = False
    assert not read(ctx, "inspect_agent_step", **detail).structuredContent["result"]["captured"]

    healthy = settings.OTEL_URL
    settings.OTEL_URL = "http://127.0.0.1:1"
    tracing.drain()
    task.refresh_from_db()
    assert task.state == "succeeded" and task.trace_export_due_at > timezone.now()
    assert (
        read(ctx, "inspect_agent_trace", **args).structuredContent["result"]["summary"]
        == page["summary"]
    )
    settings.OTEL_URL = healthy
    AgentTask.objects.filter(pk=task.pk).update(trace_export_due_at=timezone.now())
    tracing.drain()
    task.refresh_from_db()
    assert task.trace_export_due_at is None
    structural = otel_collector.fetch_traces(ctx.project.pk, [task.pk.hex])[task.pk.hex]
    assert all(
        "overmind.input" not in s.attributes and "overmind.output" not in s.attributes
        for s in structural
    )
    settings.RESEARCH_TELEMETRY_CAPTURE_PAYLOADS = True
    # An acknowledgement can be lost between collector ingestion and the local commit.
    AgentTask.objects.filter(pk=task.pk).update(
        trace_export_due_at=timezone.now() - timedelta(seconds=1)
    )
    tracing.drain()
    exported = otel_collector.fetch_traces(ctx.project.pk, [task.pk.hex])[task.pk.hex]
    expected = {
        s["span_id"]
        for s in spans
        if s["start_time_ns"] or s["attributes"].get("record_created_ns")
    }
    assert len(exported) == len(expected) and {s.span_id for s in exported} == expected
    (error,) = [s for s in exported if s.span_id == failed["span_id"]]
    assert error.status_code == 2 and error.parent_span_id == parent["span_id"]
    assert evidence.input_attribute(error) == "overmind.input"
    assert evidence.output_attribute(error) == "overmind.output"
    assert json.loads(error.attributes["overmind.input"])["deployment"] == missing_deployment
    assert json.loads(error.attributes["overmind.output"])["error_type"] == "InputValidationError"
    success = next(s for s in exported if s.name == "inspect_deployments" and s.status_code != 2)
    assert json.loads(success.attributes["overmind.input"])["limit"] > 0
    assert json.loads(success.attributes["overmind.output"])["total"] == 0
    request = next(s for s in exported if s.span_id == model["span_id"])
    messages = json.loads(request.attributes["overmind.input"])
    assert [m["role"] for m in messages[:2]] == ["system", "user"]
    assert (
        [c["id"] for m in messages for c in m.get("tool_calls", [])]
        == [m["tool_call_id"] for m in messages if m["role"] == "tool"]
        == [discovery.action.retained["tool_call_id"]]
    )
    assert (
        json.loads(request.attributes["overmind.output"])[0]["content"]["tool_calls"][0][
            "function"
        ]["name"]
        == "inspect_deployments"
    )
    for span in exported:
        encoded = json.dumps(span.attributes)
        assert "never-publish-me" not in encoded and "hidden-test-value" not in encoded

    rejected = task.runs.get(state="invalid_response")
    rejected_model = next(
        span for span in spans if span["kind"] == "model" and span["record_id"] == str(rejected.pk)
    )
    assert not hasattr(rejected, "action")
    payload_args = {
        "trace_id": task.pk.hex,
        "span_id": rejected_model["span_id"],
        "field": "model_output",
    }
    payload = read(ctx, "inspect_trace_evidence", **payload_args).structuredContent["result"]
    assert payload["available"] and payload["next_offset"] is None
    parameters = json.loads(payload["excerpt"])[0]["content"]["tool_calls"][0]["function"][
        "arguments"
    ]
    assert parameters["limit"] == "wrong" and parameters["api_key"] == "<redacted>"
    assert "reasoning_content" not in parameters
    assert read(outside, "inspect_trace_evidence", **payload_args).isError


def test_live_trace_distinguishes_provider_rejection_from_missing_usage(fake_llm):
    ctx = mcp_context()
    task = tasks.submit_request(
        ctx.project, ctx.user, text="Review evidence", request_key="rejected"
    )
    fake_llm.fail(
        lambda r: r.is_agent_turn,
        status=400,
        message={
            "message": "Rejected",
            "metadata": {"provider_error_code": "context_length_exceeded"},
        },
    )
    runtime.advance(task.pk)
    runtime.advance(task.pk)
    result = read(ctx, "inspect_agent_trace", task=str(task.pk)).structuredContent["result"]
    models = [s for s in result["spans"] if s["kind"] == "model"]
    assert len(models) == 2 and all(s["state"] == "rejected" for s in models)
    assert all(s["attributes"]["context_rejected"] for s in models)
    assert "gen_ai.usage.input_tokens" not in models[0]["attributes"]
    assert result["summary"]["reported_decision_cost_usd"] is None


def test_exported_signal_task_cannot_trigger_its_own_subscription(trace_collector):
    ctx = mcp_context()

    def monitor(key):
        return triggers.create(
            ctx.project,
            ctx.user,
            name=key,
            source="signal",
            objective="Review failures",
            request_key=key,
        )

    first, second = monitor("first"), monitor("second")
    initial = triggers.receive(first, "customer-event", {})
    root = triggers.admit(initial.pk).task

    def add_signal(trace_id):
        key = str(uuid4())
        otel_collector.import_demo_state(
            ctx.project.pk,
            [],
            [
                {
                    "id": key,
                    "traceId": trace_id,
                    "dedupeKey": key,
                    "signalType": "tool_errors",
                    "severity": "warning",
                    "occurredAtMs": int(timezone.now().timestamp() * 1000),
                }
            ],
        )

    add_signal(root.pk.hex)
    triggers.scan_signals(first)
    triggers.scan_signals(second)
    assert first.occurrences.count() == 1
    child = triggers.admit(second.occurrences.get().pk).task
    add_signal(child.pk.hex)
    first.refresh_from_db()
    triggers.scan_signals(first)
    assert first.occurrences.count() == 1


def test_trace_finds_all_native_evaluation_arms_and_only_their_posted_charges(trace_collector):
    ctx = mcp_context()
    task = tasks.submit_request(ctx.project, ctx.user, text="Compare", request_key="trace-compute")
    run = AgentRun.objects.create(task=task, step=1, lease_until=timezone.now())
    action = AgentAction.objects.create(run=run, operation="evaluate", state="succeeded")
    key = f"agent-evaluation:{action.pk}"
    group = uuid4()
    arms = [
        EvalRun.objects.create(project=ctx.project, name=name, request_key=key, group=group)
        for name in ("first", "second")
    ]
    action.result = {"plan": {}, "group": str(group), "runs": [str(arm.pk) for arm in arms]}
    action.save(update_fields=["result"])
    native_lifecycle.bind(action)

    def trace():
        return read(ctx, "inspect_agent_trace", task=str(task.pk)).structuredContent["result"]

    page = trace()
    span = next(s for s in page["spans"] if s["kind"] == "tool")
    assert set(span["attributes"]["native_records"]) == {f"evaluation_run:{arm.pk}" for arm in arms}
    assert page["summary"]["attributed_compute"]["posted_provider_cost_usd"] is None
    task.state = "succeeded"
    task.completed_at = timezone.now()
    task.save(update_fields=["state", "completed_at"])
    tracing.drain()
    task.refresh_from_db()
    assert task.trace_export_due_at is None
    ctx.project.owner = ctx.user
    ctx.project.save(update_fields=["owner"])
    for index, identifier in enumerate([arms[0].pk, arms[1].pk, uuid4()]):
        billing_ledger.charge(
            billing_ledger.cause(ctx.project.pk, "inference", "eval_run", identifier),
            Decimal(index + 1),
            key=f"late-charge:{identifier}",
            resource="test",
            quantity=None,
            unit="request",
            unit_usd=None,
        )
    task.refresh_from_db()
    assert task.trace_export_due_at is not None
    cost = trace()["summary"]["attributed_compute"]
    assert cost["posted_charge_rows"] == 2 and float(cost["posted_provider_cost_usd"]) == 3
    tracing.drain()
    exported = otel_collector.fetch_traces(ctx.project.pk, [task.pk.hex])[task.pk.hex]
    assert (
        Decimal(
            next(s for s in exported if s.span_id == span["span_id"]).attributes[
                "posted_provider_cost_usd"
            ]
        )
        == 3
    )
    billing_ledger.accrue(
        billing_ledger.cause(ctx.project.pk, "inference", "eval_run", arms[0].pk),
        Decimal("0.5"),
        key=f"late-charge:{arms[0].pk}",
        resource="test",
        seconds=Decimal("1"),
        provider_ref="test",
        started_at=timezone.now() - timedelta(seconds=1),
        ended_at=timezone.now(),
        components={},
    )
    task.refresh_from_db()
    assert task.trace_export_due_at is not None
    assert Decimal(trace()["summary"]["attributed_compute"]["posted_provider_cost_usd"]) == Decimal(
        "3.5"
    )


@pytest.mark.parametrize(
    ("status", "retryable", "expected_calls"), [(403, False, 1), (503, True, 2), (429, True, 1)]
)
def test_source_failure_preserves_retry_semantics_across_mcp_and_headless_tools(
    settings, scripted, fake_llm, status, retryable, expected_calls
):
    ctx = mcp_context()
    settings.OTEL_URL = "https://trace-source.test"
    source = scripted(settings.OTEL_URL).reply(status)
    result = read(ctx, "inspect_workload")
    assert result.isError
    error = result.structuredContent["error"]
    assert (error["code"], error["retryable"]) == ("source_read_failed", retryable)
    assert len(source.calls) == expected_calls
    task = tasks.submit_request(
        ctx.project,
        ctx.user,
        text="Inspect the recorded services",
        request_key="unavailable-source",
    )
    record_plan(task)
    select_operation(fake_llm, task, "inspect_workload")
    fake_llm.on(
        lambda r: r.is_agent_turn,
        decision_response(**{"operation": "inspect_workload"}),
    )
    runtime.advance(task.pk)
    action = AgentAction.objects.get(run__task=task, operation="inspect_workload")
    assert action.state == "failed" and action.result["code"] == "source_read_failed"
    assert action.result["retryable"] is retryable
    assert len(source.calls) == expected_calls * 2


def test_transient_read_reopens_same_source_page_without_another_decision(settings, scripted):
    ctx = mcp_context()
    settings.OTEL_URL = "https://trace-source.test"
    source = (
        scripted(settings.OTEL_URL).reply(503).reply(200, json_body={"serviceNames": ["research"]})
    )
    result = read(ctx, "inspect_workload")
    assert not result.isError and result.structuredContent["result"]["services"] == ["research"]
    assert len(source.calls) == 2 and source.calls[0].json == source.calls[1].json


def test_collector_does_not_repeat_a_subscription_write_after_an_uncertain_ack(settings, scripted):
    ctx = mcp_context()
    settings.OTEL_URL = "https://trace-source.test"
    source = scripted(settings.OTEL_URL).reply(503).reply(200, json_body={})
    with pytest.raises(otel_collector.CollectorError) as failure:
        otel_collector.set_signal_subscription(
            ctx.project.pk, signal_type="tool_errors", enabled_flag=True
        )
    assert not failure.value.retryable and len(source.calls) == 1


def test_execution_bundle_pages_evidence_without_recursive_inspection_or_writes(fake_llm, settings):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    ctx = mcp_context(["read", "write"])
    task = tasks.submit_request(
        ctx.project, ctx.user, text="Inspect retained work", request_key="bundle"
    )
    record_plan(task)
    select_operation(fake_llm, task, "inspect_agent_execution")
    fake_llm.on(
        lambda request: request.is_agent_turn,
        decision_response(
            operation="inspect_agent_execution",
            parameters={"task": str(task.pk), "section": "actions"},
        ),
    )
    runtime.advance(task.pk)
    action = task.runs.latest("step").action
    assert action.state == "succeeded", action.result
    caller = Caller(ctx.project, timezone.now(), task=task)
    parameters = {"task": str(task.pk), "section": "actions", "limit": 100}
    text = ""
    with CaptureQueriesContext(connection) as queries:
        while True:
            page = platform_operations.execute("inspect_agent_execution", caller, parameters)
            text += page["content"]
            if page["next_offset"] is None:
                break
            parameters = {**page["selection"], "offset": page["next_offset"]}
        reopened = platform_operations.execute(
            "inspect_receipt", caller, {"action": str(action.pk)}
        )
    assert json.loads(text)["action"]
    assert reopened["id"] == str(action.pk)
    assert reopened["page"]["selection"]["task"] == str(task.pk)
    assert "action" in json.loads(reopened["page"]["content"])
    assert not any(
        query["sql"].lstrip().split()[0].upper() in {"UPDATE", "INSERT", "DELETE"}
        for query in queries
    )
    identity = platform_operations.execute(
        "inspect_agent_execution", caller, {"task": str(task.pk)}
    )
    assert json.loads(identity["content"])["objective"] == str(task.objective_record_id)
    with pytest.raises(InputValidationError):
        platform_operations.execute(
            "inspect_agent_execution",
            Caller(mcp_context().project, timezone.now()),
            {"task": str(task.pk)},
        )


def test_specialist_execution_events_never_expand_private_sibling_plan_payloads():
    from overbae.models import AgentTaskEvent

    ctx = mcp_context(["read", "write"])
    agents = managed_agents.install_specialists(ctx.project)
    root = tasks.submit_request(
        ctx.project, ctx.user, text="Independent work", request_key="event-scope"
    )
    plan = plans.update_assignments(
        root,
        expected_revision=0,
        assignments=[
            assignment_definition(root, agents[0], key="left", brief="Read left evidence"),
            assignment_definition(root, agents[1], key="right", brief="sibling private brief"),
        ],
        reason="Independent assignments",
        cause="initial",
    )
    child = tasks.admit_assignment(
        root, plans.AssignmentRef(key="left", revision=1), expected_plan=plan.revision
    )
    event = AgentTaskEvent.objects.create(
        task=child,
        objective_record=root.objective_record,
        key="retained-plan",
        kind="plan_updated",
        payload=plans.snapshot(root).model_dump(mode="json"),
    )
    caller = Caller(ctx.project, timezone.now(), task=child)
    offset = child.activity.filter(pk__lt=event.pk).count()
    page = platform_operations.execute(
        "inspect_agent_execution",
        caller,
        {"task": str(child.pk), "section": "events", "item_offset": offset},
    )
    assert str(event.pk) in page["content"]
    assert "sibling private brief" not in page["content"] and "secret" not in page["content"]
    identity = platform_operations.execute(
        "inspect_agent_execution", caller, {"task": str(child.pk)}
    )
    assert "sibling private brief" not in identity["content"]
    with pytest.raises(InputValidationError):
        platform_operations.execute("inspect_agent_execution", caller, {"task": str(root.pk)})


def test_execution_bundle_reads_cancelled_assignment_with_current_caller_authority():
    ctx = mcp_context(["read", "write"])
    specialist = managed_agents.install_specialists(ctx.project)[0]
    root = tasks.submit_request(
        ctx.project, ctx.user, text="Inspect prior work", request_key="historical-bundle"
    )
    plan = plans.update_assignments(
        root,
        expected_revision=0,
        assignments=[assignment_definition(root, specialist, key="prior", brief="Read evidence")],
        reason="Independent investigation",
        cause="initial",
    )
    child = tasks.admit_assignment(
        root, plans.AssignmentRef(key="prior", revision=1), expected_plan=plan.revision
    )
    tasks.stop_task(child)
    for active in (None, root):
        page = platform_operations.execute(
            "inspect_agent_execution",
            Caller(ctx.project, timezone.now(), task=active),
            {"task": str(child.pk)},
        )
        assert json.loads(page["content"])["state"] == "cancelled"
