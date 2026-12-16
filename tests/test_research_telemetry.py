import json
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from celery.signals import worker_process_shutdown, worker_shutdown
from django.utils import timezone
from factories import make_project, make_user
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from test_research_team import assignment

from overbae.models import Dataset, WorkshopAction, WorkshopTask
from overbae.services import research, research_runtime, research_telemetry
from overbae.services.agents import tasks
from overbae.services.agents.tracing import span_id
from overmind import tracing
from tests.fakes.otlp import collector

pytestmark = [pytest.mark.django_db, pytest.mark.covers("sdk-wire")]


@pytest.fixture(scope="module")
def telemetry_destination():
    with collector() as destination:
        yield destination


@pytest.fixture
def telemetry(settings, monkeypatch, telemetry_destination):
    monkeypatch.setenv("OVERMIND_ANALYTICS_ENABLED", "false")
    monkeypatch.setenv("OVERMIND_SPAN_FLUSH_INTERVAL_MS", "60000")
    endpoint, packets, statuses = telemetry_destination
    settings.RESEARCH_TELEMETRY_API_URL = endpoint
    packets.clear()
    statuses[:] = [200]
    yield packets, statuses


def test_native_receipts_export_correlated_usage_without_payloads(settings, telemetry):
    packets, statuses = telemetry
    work, lead = assignment()
    settings.RESEARCH_TELEMETRY_API_KEY = "ovr_harness_test"
    settings.RESEARCH_TELEMETRY_PROJECT_ID = str(work.project_id)
    action = research.claim(lead, "model:one", "model", {"prompt": "private-source-content"})
    action.started_at = timezone.now() - timedelta(seconds=2)
    action.save(update_fields=["started_at"])
    with research_telemetry.span("research.turn", work, agent=lead):
        research.complete(
            action,
            {"text": "private-generated-content"},
            usage={
                "prompt_tokens": 41,
                "completion_tokens": 9,
                "cached_tokens": 12,
                "provider_id": "resp_test",
                "cost_estimate": {"estimated_usd": 0.009},
            },
            cost=0.01,
        )
    # The completion caller still holds its pre-export model instance.
    research_telemetry.action_completed(action)
    action.refresh_from_db()
    research_telemetry.action_completed(action)
    with (
        pytest.raises(ValueError, match="private-credential"),
        research_telemetry.span("research.failure", work, agent=lead),
    ):
        raise ValueError("private-credential")
    worker_process_shutdown.send(sender=None)
    spans = [
        span
        for packet in packets
        for resource in ExportTraceServiceRequest.FromString(packet).resource_spans
        for scope in resource.scope_spans
        for span in scope.spans
    ]
    assert {span.name for span in spans} == {
        "research.assignment",
        "research.turn",
        "research.action",
        "research.failure",
        "research.event",
    }
    assert len({span.trace_id for span in spans}) == 1
    [emitted] = [span for span in spans if span.name == "research.action"]
    attributes = {item.key: item.value for item in emitted.attributes}
    assert attributes["research.action.id"].string_value == str(action.pk)
    assert attributes["research.usage.prompt_tokens"].int_value == 41
    assert attributes["research.usage.cached_tokens"].int_value == 12
    assert attributes["genai.prompt_tokens"].int_value == 41
    assert attributes["genai.completion_tokens"].int_value == 9
    assert attributes["genai.cache_read_tokens"].int_value == 12
    assert attributes["genai.cost"].double_value == 0.01
    assert attributes["research.provider.provider_id"].string_value == "resp_test"
    assert attributes["research.cost.estimated_usd"].double_value == 0.009
    assert attributes["research.cost.recorded_usd"].double_value == 0.01
    [turn] = [span for span in spans if span.name == "research.turn"]
    assert emitted.parent_span_id == turn.span_id
    assert emitted.end_time_unix_nano - emitted.start_time_unix_nano >= 2_000_000_000
    assert action.trace_context["traceparent"].split("-")[1] == emitted.trace_id.hex()
    assert "private-" not in str(spans)

    with research_telemetry.span("research.recycled", work, agent=lead):
        pass
    worker_shutdown.send(sender=None)
    assert any(b"research.recycled" in packet for packet in packets)

    statuses.append(400)
    another = research.claim(lead, "retained", "remember", {"text": "private-research"})
    research.complete(another, {"saved": True}, cost=0)
    tracing.flush_traces(timeout_millis=1000)
    another.refresh_from_db()
    assert another.state == "completed"

    statuses.append(200)
    settings.RESEARCH_TELEMETRY_CAPTURE_PAYLOADS = True
    model = research.claim(lead, "model:payload", "model", {"appended": ["new turn only"]})
    research.complete(
        model,
        {
            "text": "The tool found two items",
            "calls": [{"function": {"arguments": '{"api_key":"private-test-key","limit":2}'}}],
        },
        trace_inputs={
            "messages": [
                {"role": "system", "content": "First instruction"},
                {"role": "user", "content": "Read two items"},
                {"role": "assistant", "reasoning_details": "private-encrypted-reasoning"},
            ],
            "tools": [{"function": {"name": "read"}}],
        },
    )
    tool = research.claim(lead, "tool:payload", "workspace", {"code": "print(2)"})
    research.complete(tool, {"stdout": "2"})
    failed = research.claim(lead, "tool:failure", "workspace", {"path": "example.json"})
    research.complete(
        failed,
        {"outputs": {"internal": "private-binding"}},
        state="failed",
        trace_outputs={"error": "missing file"},
    )
    _, another_lead = assignment()
    outside = research.claim(another_lead, "tool:outside", "workspace", {"code": "private-outside"})
    research.complete(outside, {"stdout": "private-outside"})
    tracing.flush_traces(timeout_millis=1000)
    captured = {}
    for packet in packets:
        for resource in ExportTraceServiceRequest.FromString(packet).resource_spans:
            for scope in resource.scope_spans:
                for span in scope.spans:
                    values = {item.key: item.value.string_value for item in span.attributes}
                    if span.name == "research.action":
                        captured[values["research.action.id"]] = values
    model_io = captured[str(model.pk)]
    assert model_io["overmind.span.type"] == "llm_call"
    assert json.loads(model_io["inputs"])["messages"][0]["content"] == "First instruction"
    assert json.loads(model_io["inputs"])["tools"][0]["function"]["name"] == "read"
    assert json.loads(model_io["outputs"])["calls"][0]["function"]["arguments"] == {
        "api_key": "<redacted>",
        "limit": 2,
    }
    assert "private-" not in model_io["inputs"] + model_io["outputs"]
    tool_io = captured[str(tool.pk)]
    assert tool_io["overmind.span.type"] == "tool_call"
    assert json.loads(tool_io["inputs"]) == {"code": "print(2)"}
    assert json.loads(tool_io["outputs"]) == {"stdout": "2"}
    assert json.loads(captured[str(failed.pk)]["outputs"]) == {"error": "missing file"}
    assert "inputs" not in captured[str(outside.pk)]
    assert "outputs" not in captured[str(outside.pk)]


@pytest.mark.parametrize("served", ["served-snapshot", None])
def test_runner_emits_only_the_model_identity_returned_by_the_provider(settings, telemetry, served):
    packets, _ = telemetry
    work, lead = assignment()
    settings.RESEARCH_TELEMETRY_API_KEY = "ovr_harness_test"
    settings.RESEARCH_TELEMETRY_PROJECT_ID = str(work.project_id)
    action = research.claim(lead, "model:runner", "model", {"model": lead.model})
    research_runtime.settle_model_call(
        action,
        generation="generation" if served else None,
        usage=SimpleNamespace(cost=0),
        served_model=served,
        error=None if served else "Provider unavailable",
    )
    tracing.flush_traces(timeout_millis=1000)
    [attributes] = [
        {a.key: a.value.string_value for a in span.attributes}
        for packet in packets
        for resource in ExportTraceServiceRequest.FromString(packet).resource_spans
        for scope in resource.scope_spans
        for span in scope.spans
        if span.name == "research.action"
    ]
    assert attributes["gen_ai.request.model"]
    assert attributes.get("gen_ai.response.model") == served


def test_workshop_execution_exports_nested_calls_across_worker_runs(settings, telemetry):
    packets, _ = telemetry
    work, lead = assignment()
    settings.RESEARCH_TELEMETRY_API_KEY = "ovr_harness_test"
    settings.RESEARCH_TELEMETRY_PROJECT_ID = str(work.project_id)
    settings.RESEARCH_TELEMETRY_CAPTURE_PAYLOADS = True
    delegation = research.claim(lead, "prepare", "workshop", {"operation": "prepare"})
    dataset = Dataset.objects.create(project=work.project, name="Telemetry")
    task = WorkshopTask.objects.create(
        dataset=dataset,
        project=work.project,
        created_by=work.created_by,
        request_key=f"research:{delegation.pk}",
        objective="Prepare data",
        fingerprint="telemetry",
        parent_assignment=work,
    )
    action = WorkshopAction.objects.create(task=task, sequence=1, name="model", fingerprint="model")
    for generation in (1, 2):
        task.dispatch_generation = generation
        # Reload the delegation as another worker does; no active call context survives.
        saved = research_telemetry.workshop_delegation(task)
        with research_telemetry.workshop_execution(saved, task):
            with (
                research_telemetry.workshop_call(
                    saved, task, action, "model", {"model": "test"}
                ) as call,
                research_telemetry.span("provider.request", work),
            ):
                research_telemetry.workshop_result(
                    call,
                    {"status": 200, "body": {"model": "test-snapshot", "id": "response-id"}},
                    model_call=True,
                )
            with research_telemetry.workshop_call(
                saved, task, action, "python", {"code": "print(1)"}
            ):
                pass
    research.complete(delegation, {"state": "completed"})
    # A retry after settlement can use the retained action context as its parent.
    saved = research_telemetry.workshop_delegation(task)
    with research_telemetry.workshop_execution(saved, task):
        pass
    tracing.flush_traces(timeout_millis=1000)
    spans = [
        span
        for packet in packets
        for resource in ExportTraceServiceRequest.FromString(packet).resource_spans
        for scope in resource.scope_spans
        for span in scope.spans
    ]
    roots = [span for span in spans if span.name == "research.assignment"]
    executions = [span for span in spans if span.name == "research.workshop"]
    calls = [span for span in spans if span.name.startswith("research.workshop.")]
    assert len(roots) == 1 and len(executions) == 3 and len(calls) == 4
    assert len({span.trace_id for span in spans}) == 1
    assert all(span.parent_span_id == roots[0].span_id for span in executions[:2])
    for execution in executions[:2]:
        assert {call.name for call in calls if call.parent_span_id == execution.span_id} == {
            "research.workshop.model",
            "research.workshop.python",
        }
    for span in calls:
        tags = {a.key: a.value.string_value for a in span.attributes}
        if span.name == "research.workshop.model":
            assert tags["gen_ai.request.model"] == "test"
            assert tags["gen_ai.response.model"] == "test-snapshot"
            assert tags["gen_ai.response.id"] == "response-id"
        else:
            assert "gen_ai.response.model" not in tags
    model_ids = {span.span_id for span in calls if span.name == "research.workshop.model"}
    assert all(
        span.parent_span_id in model_ids for span in spans if span.name == "provider.request"
    )
    [finished] = [span for span in spans if span.name == "research.action"]
    assert executions[-1].parent_span_id == finished.span_id
    assert finished.parent_span_id == roots[0].span_id


def test_native_research_inherits_the_dispatching_agents_trace(settings, telemetry):
    packets, _ = telemetry
    user = make_user()
    project = make_project(member=user)
    settings.RESEARCH_TELEMETRY_API_KEY = "ovr_harness_test"
    settings.RESEARCH_TELEMETRY_PROJECT_ID = str(project.pk)
    task = tasks.submit_request(project, user, text="Investigate signals", request_key="start")
    parent = span_id("tool", uuid4())
    with research_telemetry.orchestration_parent(task, parent):
        work, _ = assignment(project=project, user=user)
    work.refresh_from_db()
    tracing.flush_traces(timeout_millis=1000)
    roots = [
        s
        for body in packets
        for r in ExportTraceServiceRequest.FromString(body).resource_spans
        for scope in r.scope_spans
        for s in scope.spans
        if s.name == "research.assignment"
    ]
    assert any(s.trace_id.hex() == task.pk.hex and s.parent_span_id.hex() == parent for s in roots)
    assert work.trace_context["traceparent"].split("-")[1] == task.pk.hex
