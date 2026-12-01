from __future__ import annotations

import uuid

import pytest
from asgiref.sync import async_to_sync
from mcp_fixtures import call_tool

from overbae.models import (
    APIToken,
    Capability,
    Conversation,
    Dataset,
    EvalRun,
    FinetuningJob,
    Project,
    ProjectMembership,
    Span,
    User,
)
from overbae.services.mcp.catalog import CATALOG
from overbae.services.mcp.context import MCPContext

pytestmark = [pytest.mark.django_db, pytest.mark.covers("mcp-surface")]


def _context() -> tuple[MCPContext, Capability, Dataset]:
    user = User.objects.create_user(
        email=f"mcp-tool-{uuid.uuid4().hex[:8]}@test.com",
        password="pw",
        clerk_user_id=f"clerk_{uuid.uuid4().hex}",
    )
    project = Project.objects.create(name="Tools", slug=f"tools-{uuid.uuid4().hex[:8]}")
    ProjectMembership.objects.create(user=user, project=project)
    token = APIToken(scope={"scope": "project", "permission": ["read"]})
    capability = Capability.objects.create(project=project, name="Support", slug="support")
    dataset = Dataset.objects.create(project=project, name="Eval", capability=capability)
    return MCPContext(user=user, token=token, project=project), capability, dataset


def test_all_tools_return_structured_content_and_project_scoped_rows():
    context, capability, dataset = _context()
    Span.objects.create(
        span_id="tool-root",
        trace_id="b" * 32,
        project=context.project,
        capability=capability,
        name="support request",
        start_time_ns=1,
        end_time_ns=2,
        duration_ns=1,
        status_code=1,
        eval_attributes={"score": 0.5, "trajectory": {"score": 0.8}},
    )
    eval_run = EvalRun.objects.create(project=context.project, name="Eval", dataset=dataset)
    finetune = FinetuningJob.objects.create(
        project=context.project,
        capability=capability,
        dataset=dataset,
        base_model="model/base",
    )

    calls = [
        ("inspect_capability_health", {"capability": "support", "days": 7}),
        ("query_failures", {"capability": "support"}),
        ("query_traces", {"capability": "support"}),
        ("get_job", {"kind": "eval_run", "id": str(eval_run.id)}),
        ("get_job", {"kind": "finetune", "id": str(finetune.id)}),
        ("get_job", {"kind": "dataset_run", "id": str(dataset.id)}),
    ]

    async def invoke():
        results = []
        for name, args in calls:
            results.append(await CATALOG.call(name, args, context))
        return results

    results = async_to_sync(invoke)()
    for (name, _), result in zip(calls, results, strict=True):
        assert result.isError is False, (name, result.content, result.structuredContent)
    assert all(result.structuredContent for result in results)
    # Keyed by call, not index, so adding or dropping a tool cannot silently reindex.
    body = {
        name: result.structuredContent for (name, _), result in zip(calls, results, strict=True)
    }
    eval_job, finetune_job, dataset_job = (r.structuredContent for r in results[-3:])

    assert body["query_traces"]["traces"][0]["trace_id"] == "b" * 32
    assert body["query_traces"]["traces"][0]["eval_score"] == 0.5
    assert body["query_traces"]["traces"][0]["trajectory_score"] == 0.8
    assert eval_job["resource"]["uri"] == f"overmind://eval-runs/{eval_run.id}"
    assert finetune_job["resource"]["uri"] == f"overmind://finetunes/{finetune.id}"
    assert dataset_job["resource"]["uri"] == f"overmind://jobs/dataset_run/{dataset.id}"
    assert dataset_job["kind"] == "dataset_run"
    assert dataset_job["id"] == str(dataset.id)


def test_query_failures_includes_failed_check_when_span_average_passes():
    context, capability, _ = _context()
    Span.objects.create(
        span_id="failed-check",
        trace_id="c" * 32,
        project=context.project,
        capability=capability,
        name="answer",
        start_time_ns=1,
        eval_attributes={
            "score": 0.8,
            "metrics": {
                "format": {"score": 0.2, "reason": "Expected JSON"},
                "grounding": {"score": 1.0},
            },
        },
    )

    result = call_tool("query_failures", {"capability": "support"}, context)

    assert result.isError is False
    assert result.structuredContent["failures"][0]["failed_scores"] == [
        {"metric": "format", "score": 0.2, "reason": "Expected JSON"}
    ]


def test_query_traces_exact_session_counts_root_traces():
    context, capability, _ = _context()
    correlation = "instrumentation-smoke-test"
    session = Conversation.objects.create(
        project=context.project,
        capability=capability,
        external_id=correlation,
    )
    first_trace = "1" * 32
    second_trace = "2" * 32
    Span.objects.bulk_create(
        [
            Span(
                span_id="session-root-one",
                trace_id=first_trace,
                project=context.project,
                capability=capability,
                conversation=session,
                name="run",
                start_time_ns=1,
            ),
            Span(
                span_id="session-child-1",
                trace_id=first_trace,
                parent_span_id="session-root-one",
                project=context.project,
                capability=capability,
                conversation=session,
                name="step",
                start_time_ns=2,
            ),
            Span(
                span_id="session-root-two",
                trace_id=second_trace,
                project=context.project,
                capability=capability,
                conversation=session,
                name="run",
                start_time_ns=3,
            ),
        ]
    )

    async def invoke():
        return await CATALOG.call(
            "query_traces",
            {"session": correlation, "all_spans": False, "limit": 2},
            context,
        )

    result = async_to_sync(invoke)()

    assert result.isError is False
    assert result.structuredContent["page"]["total"] == 2
    assert {row["trace_id"] for row in result.structuredContent["traces"]} == {
        first_trace,
        second_trace,
    }


@pytest.mark.parametrize("status", ["error", "2"])
def test_error_status_aliases_return_error_traces(status):
    context, capability, _ = _context()
    for code in (0, 1, 2):
        Span.objects.create(
            span_id=f"status-{code}",
            trace_id=str(code) * 32,
            project=context.project,
            capability=capability,
            status_code=code,
        )
    result = call_tool("query_traces", {"status": status}, context)
    assert [trace["trace_id"] for trace in result.structuredContent["traces"]] == ["2" * 32]


def test_span_rows_carry_their_own_usage_and_trace_rows_the_trace_total():
    context, capability, _ = _context()
    trace_id = "c" * 32
    usage = {"genai.model": "m", "genai.total_tokens": 40, "cost": 0.5}
    Span.objects.bulk_create(
        [
            Span(span_id="usage-root", trace_id=trace_id, project=context.project, name="run"),
            Span(
                span_id="usage-call",
                trace_id=trace_id,
                parent_span_id="usage-root",
                project=context.project,
                name="chat",
                start_time_ns=1,
                attributes=usage,
                usage=usage,
            ),
        ]
    )

    def rows(all_spans):
        result = call_tool("query_traces", {"trace_id": trace_id, "all_spans": all_spans}, context)
        return {
            row["name"]: (row["total_tokens"], row["total_cost"], row["model"])
            for row in result.structuredContent["traces"]
        }

    assert rows(False) == {"run": (40, 0.5, "m")}
    assert rows(True) == {"run": (None, None, None), "chat": (40, 0.5, "m")}
