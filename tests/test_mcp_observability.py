from __future__ import annotations

import time
import uuid

import pytest
from asgiref.sync import async_to_sync
from factories import make_span
from mcp_fixtures import call_tool

from collector import store_spans
from overbae.models import (
    APIToken,
    Capability,
    Dataset,
    EvalRun,
    FinetuningJob,
    Project,
    ProjectMembership,
    User,
)
from overbae.services.mcp.catalog import CATALOG
from overbae.services.mcp.context import MCPContext

pytestmark = [pytest.mark.usefixtures("trace_collector"), pytest.mark.covers("mcp-surface")]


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
    store_spans(
        context.project,
        make_span(
            context.project,
            trace_id="b" * 32,
            capability=capability,
            name="support request",
            start_ns=2,
            end_time_ns=3,
            eval_attributes={"score": 0.5, "trajectory": {"score": 0.8}},
        ),
        make_span(
            context.project,
            trace_id="c" * 32,
            capability=capability,
            start_ns=1,
            end_time_ns=2,
            eval_attributes={"trajectory": {"reason": "No enabled check applies."}},
        ),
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

    scored, unscored = body["query_traces"]["traces"]
    assert scored["trace_id"] == "b" * 32
    assert (scored["eval_score"], scored["trajectory_score"]) == (0.5, 0.8)
    assert (scored["unscored_reason"], unscored["trajectory_score"]) == ("", None)
    assert unscored["unscored_reason"] == "No enabled check applies."
    assert body["inspect_capability_health"]["scoring"]["scored"] == 1
    assert eval_job["resource"]["uri"] == f"overmind://eval-runs/{eval_run.id}"
    assert finetune_job["resource"]["uri"] == f"overmind://finetunes/{finetune.id}"
    assert dataset_job["resource"]["uri"] == f"overmind://jobs/dataset_run/{dataset.id}"
    assert dataset_job["kind"] == "dataset_run"
    assert dataset_job["id"] == str(dataset.id)


def test_health_compares_each_check_with_the_period_before():
    context, capability, _ = _context()
    day = 86_400

    def scored(score, days_ago):
        at = time.time() - days_ago * day
        span = make_span(
            context.project,
            capability=capability,
            start_ns=int(at * 1e9),
            eval_attributes={"score": score, "metrics": {"format": {"score": score}}},
        )
        store_spans(context.project, span, scored_at=at)

    for score, days_ago in [(1.0, 1), (1.0, 2), (0.0, 8), (1.0, 9), (0.0, 20)]:
        scored(score, days_ago)

    result = call_tool("inspect_capability_health", {"capability": "support", "days": 7}, context)

    body = result.structuredContent
    assert (body["traces"]["n"], body["scoring"]["scored"]) == (2, 2)
    [check] = body["scoring"]["metrics"]
    assert (check["metric"], check["n"], check["pass_rate"]) == ("format", 2, 1.0)
    assert (check["pass_rate_delta"], check["avg_score_delta"]) == (0.5, 0.5)


def test_query_failures_includes_failed_check_when_span_average_passes():
    context, capability, _ = _context()
    store_spans(
        context.project,
        make_span(
            context.project,
            capability=capability,
            name="answer",
            start_ns=time.time_ns(),
            eval_attributes={
                "score": 0.8,
                "metrics": {
                    "format": {"score": 0.2, "reason": "Expected JSON"},
                    "grounding": {"score": 1.0},
                },
            },
        ),
    )
    result = call_tool("query_failures", {"capability": "support"}, context)

    assert result.isError is False
    assert result.structuredContent["failures"][0]["failed_scores"] == [
        {"metric": "format", "score": 0.2, "reason": "Expected JSON"}
    ]


def test_query_traces_exact_session_counts_root_traces():
    context, capability, _ = _context()
    correlation = "instrumentation-smoke-test"
    first_trace, second_trace = "1" * 32, "2" * 32
    root = make_span(context.project, trace_id=first_trace, capability=capability, name="run")
    spans = [
        root,
        make_span(
            context.project,
            trace_id=first_trace,
            parent_span_id=root.span_id,
            capability=capability,
            name="step",
        ),
        make_span(context.project, trace_id=second_trace, capability=capability, name="run"),
    ]
    for span in spans:
        span.attributes["conversation.id"] = correlation
    store_spans(context.project, *spans)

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


def test_query_traces_span_rows_carry_their_own_usage():
    context, capability, _ = _context()
    calls = [("2d5982f8aaf363cd", 10, 0.5), ("6d186313850c4830", 30, 1.5)]
    store_spans(
        context.project,
        *(
            make_span(
                context.project,
                span_id=span_id,
                trace_id="3" * 32,
                capability=capability,
                name="chat",
                start_ns=index,
                attributes={"genai.total_tokens": tokens, "genai.cost": cost},
            )
            for index, (span_id, tokens, cost) in enumerate(calls)
        ),
    )

    async def invoke(all_spans):
        return await CATALOG.call("query_traces", {"all_spans": all_spans, "limit": 10}, context)

    spans = async_to_sync(invoke)(True).structuredContent["traces"]
    assert {(r["span_id"], r["total_tokens"], r["total_cost"]) for r in spans} == set(calls)
    traces = async_to_sync(invoke)(False).structuredContent["traces"]
    assert [(r["total_tokens"], r["total_cost"]) for r in traces] == [(40, 2.0)]


@pytest.mark.parametrize("status", ["error", "2"])
def test_error_status_aliases_return_error_traces(status):
    context, capability, _ = _context()
    store_spans(
        context.project,
        *(
            make_span(
                context.project,
                trace_id=str(code + 1) * 32,
                capability=capability,
                status_code=code,
            )
            for code in (0, 1, 2)
        ),
    )
    result = call_tool("query_traces", {"status": status}, context)
    assert [trace["trace_id"] for trace in result.structuredContent["traces"]] == ["3" * 32]
