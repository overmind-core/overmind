"""Usage lives on child LLM spans, not the root the ``/api/traces/`` list renders,
so trace totals must sum every span sharing the ``trace_id``."""

from __future__ import annotations

import uuid
from importlib import import_module

import pytest
from django.apps import apps
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from overbae.api.serializers import SpanSerializer
from overbae.models import Project, ProjectMembership, Span, User
from overbae.services.trace_usage import trace_usage_totals

pytestmark = [pytest.mark.django_db, pytest.mark.covers("metrics-math")]

TRACES_URL = "/api/traces/"


def _client_and_project() -> tuple[APIClient, Project]:
    user = User.objects.create_user(
        email=f"u-{uuid.uuid4().hex[:6]}@example.com",
        password="test-pass-123",
        clerk_user_id=f"clerk_{uuid.uuid4().hex}",
    )
    project = Project.objects.create(name="P", slug=f"p-{uuid.uuid4().hex[:8]}")
    ProjectMembership.objects.create(user=user, project=project)
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}")
    return client, project


def _span(project, *, trace_id, parent=None, attributes=None, status_code=0, scope="") -> Span:
    return Span.objects.create(
        span_id=uuid.uuid4().hex[:16],
        trace_id=trace_id,
        parent_span_id=parent,
        project=project,
        status_code=status_code,
        scope_name=scope,
        attributes=attributes or {},
    )


def _trace_with_children(project) -> str:
    """A root span carrying NO usage + two child LLM spans that do."""
    trace_id = uuid.uuid4().hex[:32]
    _span(project, trace_id=trace_id, attributes={"genai.model": "gpt-5-nano"})
    _span(
        project,
        trace_id=trace_id,
        parent="a" * 16,
        attributes={"genai.prompt_tokens": 30, "genai.completion_tokens": 12, "genai.cost": 0.01},
    )
    _span(
        project,
        trace_id=trace_id,
        parent="a" * 16,
        attributes={"genai.total_tokens": 8, "genai.cost": 0.005},
    )
    return trace_id


def test_helper_counts_nested_double_instrumented_call_once():
    """A framework instrumentor's span wrapping a provider instrumentor's span
    reports the same call twice; only the leaf counts."""
    _, project = _client_and_project()
    trace_id = uuid.uuid4().hex[:32]
    root = _span(project, trace_id=trace_id)
    wrapper = _span(
        project,
        trace_id=trace_id,
        parent=root.span_id,
        attributes={"llm.usage.total_tokens": 930},
    )
    _span(
        project,
        trace_id=trace_id,
        parent=wrapper.span_id,
        attributes={"genai.usage.total_tokens": 930, "genai.cost": 0.02, "genai.model": "gpt-5.4"},
    )
    totals = trace_usage_totals([project.id], [trace_id])[trace_id]
    assert totals["total_tokens"] == 930
    assert totals["total_cost"] == 0.02


def test_helper_counts_cross_scope_twin_spans_once():
    """A framework instrumentor and a provider instrumentor keep separate
    context chains, so the same call lands twice under DIFFERENT parents:
    same trace, different scopes, overlapping windows, shared response ID. The
    richer row (cost, model) wins."""
    _, project = _client_and_project()
    trace_id = uuid.uuid4().hex[:32]
    root = _span(project, trace_id=trace_id)
    Span.objects.filter(span_id=root.span_id).update(start_time_ns=0, end_time_ns=10_000)
    chain = _span(project, trace_id=trace_id, parent=root.span_id, scope="openinference.langchain")
    Span.objects.filter(span_id=chain.span_id).update(start_time_ns=500, end_time_ns=6_000)
    wrapper = _span(
        project,
        trace_id=trace_id,
        parent=chain.span_id,
        scope="openinference.langchain",
        attributes={"llm.usage.total_tokens": 930, "gen_ai.response.id": "response-1"},
    )
    Span.objects.filter(span_id=wrapper.span_id).update(start_time_ns=1_000, end_time_ns=5_000)
    inner = _span(
        project,
        trace_id=trace_id,
        parent=root.span_id,
        scope="opentelemetry.instrumentation.openai.v1",
        attributes={
            "genai.usage.total_tokens": 930,
            "genai.cost": 0.02,
            "genai.model": "gpt-5.4",
            "gen_ai.response.id": "response-1",
        },
    )
    Span.objects.filter(span_id=inner.span_id).update(start_time_ns=1_200, end_time_ns=4_800)
    totals = trace_usage_totals([project.id], [trace_id])[trace_id]
    assert totals["total_tokens"] == 930
    assert totals["total_cost"] == 0.02
    assert totals["model"] == "gpt-5.4"


def test_response_ids_decide_twins_when_both_reports_carry_one():
    """The same response ID is one call even when the two instrumentors count tokens
    differently; different IDs are two calls despite equal totals and overlap."""
    _, project = _client_and_project()
    trace_id = uuid.uuid4().hex[:32]
    root = _span(project, trace_id=trace_id)
    reports = [
        ("openinference.langchain", "resp-1", 930, 0, 5_000),
        ("opentelemetry.instrumentation.openai.v1", "resp-1", 900, 100, 4_900),
        ("openinference.langchain", "resp-2", 500, 6_000, 9_000),
        ("opentelemetry.instrumentation.openai.v1", "resp-3", 500, 6_100, 8_900),
    ]
    for scope, response, tokens, start, end in reports:
        span = _span(
            project,
            trace_id=trace_id,
            parent=root.span_id,
            scope=scope,
            attributes={"gen_ai.usage.total_tokens": tokens, "gen_ai.response.id": response},
        )
        Span.objects.filter(span_id=span.span_id).update(start_time_ns=start, end_time_ns=end)
    totals = trace_usage_totals([project.id], [trace_id])[trace_id]
    assert totals["total_tokens"] == 900 + 500 + 500


def test_one_response_keeps_every_fact_and_unidentified_calls_remain_separate():
    """Reports of one response keep its tokens and its cost whichever span carries
    each; overlap alone does not identify the call of an ID-less span."""
    client, project = _client_and_project()
    trace_id = uuid.uuid4().hex[:32]
    root = _span(project, trace_id=trace_id)
    reports = [
        ("openinference.langchain", {"gen_ai.response.id": "resp-1", "genai.cost": 0.03}, 0, 5_000),
        (
            "opentelemetry.instrumentation.openai.v1",
            {
                "gen_ai.response.id": "resp-1",
                "gen_ai.usage.total_tokens": 700,
                "gen_ai.usage.input_tokens": 500,
                "gen_ai.usage.output_tokens": 200,
                "genai.cache_write_tokens": 12,
                "genai.reasoning_tokens": 8,
            },
            100,
            4_900,
        ),
        (
            "openinference.langchain",
            {"gen_ai.usage.total_tokens": 500, "genai.cost": 0.01},
            6_000,
            9_000,
        ),
        (
            "opentelemetry.instrumentation.openai.v1",
            {"gen_ai.response.id": "resp-2", "gen_ai.usage.total_tokens": 500},
            6_100,
            8_900,
        ),
        (
            "opentelemetry.instrumentation.openai.v1",
            {"gen_ai.response.id": "resp-3", "gen_ai.usage.total_tokens": 500},
            6_200,
            8_800,
        ),
    ]
    for scope, attributes, start, end in reports:
        span = _span(
            project, trace_id=trace_id, parent=root.span_id, scope=scope, attributes=attributes
        )
        Span.objects.filter(span_id=span.span_id).update(start_time_ns=start, end_time_ns=end)
    totals = trace_usage_totals([project.id], [trace_id])[trace_id]
    assert totals["total_tokens"] == 700 + 500 + 500 + 500
    assert totals["total_cost"] == pytest.approx(0.03 + 0.01)

    detail = client.get(f"{TRACES_URL}{trace_id}/").json()
    receipt = next(row for row in detail["receipt"] if row["total_cost"] == 0.03)
    assert (receipt["input_tokens"], receipt["output_tokens"]) == (500, 200)
    assert (receipt["cache_write_tokens"], receipt["reasoning_tokens"]) == (12, 8)


def test_helper_counts_sequential_identical_calls_separately():
    """Two identical calls that do NOT overlap in time are two real calls."""
    _, project = _client_and_project()
    trace_id = uuid.uuid4().hex[:32]
    root = _span(project, trace_id=trace_id)
    first = _span(
        project,
        trace_id=trace_id,
        parent=root.span_id,
        scope="opentelemetry.instrumentation.openai.v1",
        attributes={"genai.usage.total_tokens": 40},
    )
    Span.objects.filter(span_id=first.span_id).update(start_time_ns=0, end_time_ns=100)
    second = _span(
        project,
        trace_id=trace_id,
        parent=root.span_id,
        scope="openinference.langchain",
        attributes={"genai.usage.total_tokens": 40},
    )
    Span.objects.filter(span_id=second.span_id).update(start_time_ns=200, end_time_ns=300)
    totals = trace_usage_totals([project.id], [trace_id])[trace_id]
    assert totals["total_tokens"] == 80


@pytest.mark.parametrize("identified", [False, True])
def test_parallel_calls_from_different_providers_keep_both_costs(identified):
    _, project = _client_and_project()
    trace_id = uuid.uuid4().hex
    for scope, model, cost in [("openai", "gpt-5.4", 0.02), ("anthropic", "claude", 0.03)]:
        span = _span(
            project,
            trace_id=trace_id,
            scope=scope,
            attributes={
                "gen_ai.usage.total_tokens": 500,
                "gen_ai.response.model": model,
                "gen_ai.usage.cost": cost,
                **({"gen_ai.response.id": scope} if identified else {}),
            },
        )
        Span.objects.filter(pk=span.pk).update(start_time_ns=100, end_time_ns=200)
    totals = trace_usage_totals([project.id], [trace_id])[trace_id]
    assert totals["total_tokens"] == 1000
    assert totals["total_cost"] == 0.05


def test_helper_counts_parallel_identical_same_scope_calls_separately():
    """Two parallel sub-queries from ONE instrumentor with equal totals are two
    real calls — same scope never twin-merges, whatever the overlap."""
    _, project = _client_and_project()
    trace_id = uuid.uuid4().hex[:32]
    root = _span(project, trace_id=trace_id)
    for start, end in ((0, 1_000), (100, 900)):
        span = _span(
            project,
            trace_id=trace_id,
            parent=root.span_id,
            scope="opentelemetry.instrumentation.openai.v1",
            attributes={"genai.usage.total_tokens": 500},
        )
        Span.objects.filter(span_id=span.span_id).update(start_time_ns=start, end_time_ns=end)
    totals = trace_usage_totals([project.id], [trace_id])[trace_id]
    assert totals["total_tokens"] == 1_000


def test_helper_never_twin_merges_rows_without_a_scope_name():
    """No scope name means no instrumentor identity — overlap plus an equal
    total is not evidence enough to drop a row."""
    _, project = _client_and_project()
    trace_id = uuid.uuid4().hex[:32]
    root = _span(project, trace_id=trace_id)
    for start, end in ((0, 1_000), (100, 900)):
        span = _span(
            project,
            trace_id=trace_id,
            parent=root.span_id,
            attributes={"genai.usage.total_tokens": 500},
        )
        Span.objects.filter(span_id=span.span_id).update(start_time_ns=start, end_time_ns=end)
    totals = trace_usage_totals([project.id], [trace_id])[trace_id]
    assert totals["total_tokens"] == 1_000


def test_helper_returns_none_when_no_span_reports_usage():
    _, project = _client_and_project()
    trace_id = uuid.uuid4().hex[:32]
    _span(project, trace_id=trace_id, attributes={"genai.model": "gpt-5-nano"})

    totals = trace_usage_totals([project.id], [trace_id])
    assert totals[trace_id] == {
        "total_tokens": None,
        "total_cost": None,
        "cache_read_tokens": None,
        "model": "gpt-5-nano",
    }


@pytest.mark.parametrize(
    "attr_key",
    [
        "genai.model",
        "gen_ai.request.model",
        "gen_ai.response.model",
        "genai.response.model",
        "llm.model",
        "model",
    ],
)
def test_helper_surfaces_model_from_each_attribute_key(attr_key):
    _, project = _client_and_project()
    trace_id = uuid.uuid4().hex[:32]
    _span(project, trace_id=trace_id)
    _span(project, trace_id=trace_id, parent="a" * 16, attributes={attr_key: "claude-sonnet-4-5"})

    totals = trace_usage_totals([project.id], [trace_id])
    assert totals[trace_id]["model"] == "claude-sonnet-4-5"


def test_helper_model_none_when_absent():
    _, project = _client_and_project()
    trace_id = uuid.uuid4().hex[:32]
    _span(project, trace_id=trace_id, attributes={"genai.total_tokens": 10})

    totals = trace_usage_totals([project.id], [trace_id])
    assert totals[trace_id]["model"] is None


def test_list_row_reports_trace_model():
    client, project = _client_and_project()
    trace_id = _trace_with_children(project)

    res = client.get(TRACES_URL)
    assert res.status_code == 200
    row = next(r for r in res.json()["results"] if r["trace_id"] == trace_id)
    assert row["model"] == "gpt-5-nano"


def test_list_row_reports_trace_level_totals():
    client, project = _client_and_project()
    trace_id = _trace_with_children(project)

    res = client.get(TRACES_URL)
    assert res.status_code == 200
    rows = res.json()["results"]
    row = next(r for r in rows if r["trace_id"] == trace_id)
    assert row["total_tokens"] == 50
    assert row["total_cost"] == 0.015


def test_detail_reports_the_same_totals_as_the_list():
    """The trace header reads ``usage`` off the detail payload — the client
    never re-derives totals from spans."""
    client, project = _client_and_project()
    trace_id = _trace_with_children(project)

    res = client.get(f"{TRACES_URL}{trace_id}/")
    assert res.status_code == 200
    usage = res.json()["usage"]
    assert usage["total_tokens"] == 50
    assert usage["total_cost"] == 0.015
    assert usage["model"] == "gpt-5-nano"
    assert usage["cache_read_tokens"] is None


def test_receipt_breaks_down_retained_calls_without_counting_wrapper_usage_twice():
    client, project = _client_and_project()
    trace_id = uuid.uuid4().hex
    wrapper = _span(project, trace_id=trace_id, attributes={"genai.total_tokens": 110})
    first = _span(
        project,
        trace_id=trace_id,
        parent=wrapper.span_id,
        attributes={
            "genai.model": "model-a",
            "genai.prompt_tokens": 100,
            "genai.completion_tokens": 10,
            "genai.cache_read_tokens": 80,
            "genai.reasoning_tokens": 4,
            "genai.cost": 0.02,
        },
    )
    second = _span(
        project,
        trace_id=trace_id,
        attributes={
            "genai.model": "model-b",
            "gen_ai.usage.input_tokens": 200,
            "gen_ai.usage.output_tokens": 20,
            "genai.cost": 0.03,
        },
    )
    result = client.get(f"{TRACES_URL}{trace_id}/").json()
    rows = {row["span_id"]: row for row in result["receipt"]}
    assert set(rows) == {first.span_id, second.span_id}
    assert rows[first.span_id]["input_tokens"] == 100
    assert rows[first.span_id]["output_tokens"] == 10
    assert rows[first.span_id]["cache_read_tokens"] == 80
    assert rows[first.span_id]["reasoning_tokens"] == 4
    assert rows[second.span_id]["model"] == "model-b"
    assert rows[second.span_id]["input_tokens"] == 200
    assert rows[second.span_id]["cache_read_tokens"] is None
    assert (
        sum(row["total_tokens"] for row in rows.values()) == result["usage"]["total_tokens"] == 330
    )
    assert sum(row["total_cost"] for row in rows.values()) == result["usage"]["total_cost"] == 0.05


def test_receipt_preserves_unreported_usage_and_zero_cost():
    client, project = _client_and_project()
    trace_id = uuid.uuid4().hex
    known = _span(
        project, trace_id=trace_id, attributes={"genai.total_tokens": 20, "genai.cost": 0}
    )
    unknown = _span(project, trace_id=trace_id, attributes={"genai.model": "model-a"})
    result = client.get(f"{TRACES_URL}{trace_id}/").json()
    rows = {row["span_id"]: row for row in result["receipt"]}
    assert rows[known.span_id]["total_cost"] == 0
    assert rows[known.span_id]["input_tokens"] is None
    assert rows[known.span_id]["output_tokens"] is None
    assert rows[unknown.span_id]["total_tokens"] is None
    assert rows[unknown.span_id]["total_cost"] is None


def test_list_orders_by_aggregated_total_tokens():
    client, project = _client_and_project()
    low = uuid.uuid4().hex[:32]
    high = uuid.uuid4().hex[:32]
    _span(project, trace_id=low)
    _span(
        project,
        trace_id=low,
        parent="a" * 16,
        attributes={"genai.total_tokens": 10},
    )
    _span(project, trace_id=high)
    _span(
        project,
        trace_id=high,
        parent="a" * 16,
        attributes={"genai.total_tokens": 100},
    )

    asc = client.get(TRACES_URL, {"ordering": "total_tokens", "project": project.id})
    assert asc.status_code == 200
    asc_ids = [r["trace_id"] for r in asc.json()["results"] if r["trace_id"] in {low, high}]
    assert asc_ids == [low, high]

    desc = client.get(TRACES_URL, {"ordering": "-total_tokens", "project": project.id})
    assert desc.status_code == 200
    desc_ids = [r["trace_id"] for r in desc.json()["results"] if r["trace_id"] in {low, high}]
    assert desc_ids == [high, low]


def test_list_orders_by_model_and_eval_score():
    client, project = _client_and_project()
    a = uuid.uuid4().hex[:32]
    b = uuid.uuid4().hex[:32]
    root_a = _span(project, trace_id=a, attributes={"genai.model": "aaa-model"})
    root_b = _span(project, trace_id=b, attributes={"genai.model": "zzz-model"})
    Span.objects.filter(pk=root_a.pk).update(
        eval_attributes={"score": 0.95, "trajectory": {"score": 0.3}}
    )
    Span.objects.filter(pk=root_b.pk).update(eval_attributes={"score": 0.9})

    by_model = client.get(TRACES_URL, {"ordering": "model", "project": project.id})
    assert by_model.status_code == 200
    model_ids = [r["trace_id"] for r in by_model.json()["results"] if r["trace_id"] in {a, b}]
    assert model_ids == [a, b]

    by_scores = client.get(TRACES_URL, {"ordering": "-eval_score", "project": project.id})
    assert by_scores.status_code == 200
    score_ids = [r["trace_id"] for r in by_scores.json()["results"] if r["trace_id"] in {a, b}]
    assert score_ids == [b, a]


def test_model_filter_returns_only_traces_that_invoked_that_model():
    """The model id lives in child spans' ``attributes`` JSON, so a root that
    carries no model must still surface."""
    client, project = _client_and_project()
    hit = uuid.uuid4().hex[:32]
    miss = uuid.uuid4().hex[:32]
    _span(project, trace_id=hit)
    _span(project, trace_id=hit, parent="a" * 16, attributes={"genai.model": "ft-model-x"})
    _span(project, trace_id=miss, attributes={"genai.model": "some-other-model"})

    res = client.get(TRACES_URL, {"model": "ft-model-x", "project": project.id})
    assert res.status_code == 200
    ids = {r["trace_id"] for r in res.json()["results"]}
    assert hit in ids
    assert miss not in ids


def test_models_facet_lists_the_distinct_models_of_that_project_only():
    client, project = _client_and_project()
    trace_id = uuid.uuid4().hex[:32]
    _span(project, trace_id=trace_id)
    _span(project, trace_id=trace_id, parent="a" * 16, attributes={"genai.model": "gpt-5-nano"})
    _span(
        project,
        trace_id=trace_id,
        parent="a" * 16,
        attributes={"gen_ai.request.model": "claude-sonnet-4-5"},
    )
    # Same model twice — the facet is a distinct list, not a tally.
    _span(project, trace_id=uuid.uuid4().hex[:32], attributes={"llm.model": "gpt-5-nano"})
    other = Project.objects.create(name="Other", slug=f"o-{uuid.uuid4().hex[:8]}")
    _span(other, trace_id=uuid.uuid4().hex[:32], attributes={"genai.model": "leaked-model"})

    res = client.get(f"{TRACES_URL}models/", {"project": project.id})
    assert res.status_code == 200
    assert res.json() == ["claude-sonnet-4-5", "gpt-5-nano"]


def test_has_model_filter_matches_traces_with_evidence_of_an_llm_call():
    """A trace counts when any of its spans reported a model, whatever
    ``span_type`` the ingest heuristic stamped on it."""
    client, project = _client_and_project()
    hit = uuid.uuid4().hex[:32]
    miss = uuid.uuid4().hex[:32]
    _span(project, trace_id=hit, attributes={"overmind.span.type": "entry_point"})
    _span(project, trace_id=hit, parent="a" * 16, attributes={"genai.model": "gpt-5-nano"})
    _span(project, trace_id=miss, attributes={"tool.name": "search"})

    res = client.get(TRACES_URL, {"has_model": "true", "project": project.id})
    assert res.status_code == 200
    ids = {r["trace_id"] for r in res.json()["results"]}
    assert ids == {hit}

    res = client.get(TRACES_URL, {"has_model": "false", "project": project.id})
    assert res.status_code == 200
    assert {r["trace_id"] for r in res.json()["results"]} == {miss}


def test_has_model_matches_a_failed_llm_call_that_reported_no_model():
    """An auth rejection or connect timeout leaves a ``gen_ai.*`` span with no
    model and no tokens: ``?has_model`` counts it, ``?model=`` must not."""
    client, project = _client_and_project()
    failed = uuid.uuid4().hex[:32]
    quiet = uuid.uuid4().hex[:32]
    _span(project, trace_id=failed, attributes={"overmind.span.type": "entry_point"})
    _span(
        project,
        trace_id=failed,
        parent="a" * 16,
        status_code=2,
        attributes={"gen_ai.system": "openai", "error.type": "AuthenticationError"},
    )
    _span(project, trace_id=quiet, attributes={"tool.name": "search"})

    res = client.get(TRACES_URL, {"has_model": "true", "project": project.id})
    assert res.status_code == 200
    assert {r["trace_id"] for r in res.json()["results"]} == {failed}

    res = client.get(TRACES_URL, {"has_model": "false", "project": project.id})
    assert res.status_code == 200
    assert {r["trace_id"] for r in res.json()["results"]} == {quiet}

    res = client.get(TRACES_URL, {"model": "gpt-5-nano", "project": project.id})
    assert res.status_code == 200
    assert res.json()["results"] == []


@pytest.mark.parametrize(
    ("attributes", "is_match"),
    [
        ({"genai.model": "gpt-5-nano"}, True),
        ({"model": "gpt-5-nano"}, True),
        ({"genai.total_tokens": 42}, True),
        ({"genai.prompt_tokens": 30, "genai.completion_tokens": 12}, True),
        ({"gen_ai.system": "anthropic"}, True),
        ({"llm.request.type": "chat"}, True),
        # The semconv reuses ``gen_ai.operation.name`` for tool invocations, which
        # ingest types as ``tool_call`` — every other operation is a model call.
        ({"gen_ai.operation.name": "execute_tool"}, False),
        ({"gen_ai.operation.name": "EXECUTE_TOOL "}, False),
        ({"gen_ai.operation.name": "chat"}, True),
        ({"gen_ai.operation.name": "embeddings"}, True),
        ({}, False),
        ({"tool.name": "search"}, False),
        ({"overmind.span.type": "entry_point", "http.method": "POST"}, False),
    ],
)
def test_has_model_matches_any_evidence_of_a_genai_operation(attributes, is_match):
    client, project = _client_and_project()
    trace_id = uuid.uuid4().hex[:32]
    _span(project, trace_id=trace_id)
    _span(project, trace_id=trace_id, parent="a" * 16, attributes=attributes)

    res = client.get(TRACES_URL, {"has_model": "true", "project": project.id})
    assert res.status_code == 200
    matched = trace_id in {r["trace_id"] for r in res.json()["results"]}
    assert matched is is_match, attributes


def test_root_list_aggregates_when_all_spans_false_string():
    """``all_spans=false`` arrives as a truthy string, so the list view must parse
    it as a boolean rather than test raw truthiness."""
    client, project = _client_and_project()
    trace_id = _trace_with_children(project)

    res = client.get(TRACES_URL, {"all_spans": "false"})
    assert res.status_code == 200
    rows = res.json()["results"]
    row = next(r for r in rows if r["trace_id"] == trace_id)
    assert row["total_tokens"] == 50
    assert row["total_cost"] == 0.015


def test_helper_aggregates_cache_read_tokens_separately():
    _, project = _client_and_project()
    trace_id = uuid.uuid4().hex[:32]
    _span(project, trace_id=trace_id, attributes={"genai.model": "gpt-5-nano"})
    _span(
        project,
        trace_id=trace_id,
        parent="a" * 16,
        attributes={"genai.total_tokens": 100, "genai.cache_read_tokens": 40},
    )
    _span(
        project,
        trace_id=trace_id,
        parent="a" * 16,
        attributes={"genai.total_tokens": 20, "genai.cache_read_tokens": 5},
    )

    totals = trace_usage_totals([project.id], [trace_id])
    assert totals[trace_id]["total_tokens"] == 120  # cache-read NOT folded in
    assert totals[trace_id]["cache_read_tokens"] == 45  # 40 + 5


def test_helper_reads_the_usage_projection_not_attributes():
    """Rollups read only the ``Span.usage`` slice ingest projects — a multi-MB
    ``attributes`` blob must never be detoasted by a list query."""
    _, project = _client_and_project()
    trace_id = uuid.uuid4().hex[:32]
    _span(
        project,
        trace_id=trace_id,
        attributes={"genai.total_tokens": 7, "snapshot": "x" * 2_000},
    )
    with CaptureQueriesContext(connection) as ctx:
        totals = trace_usage_totals([project.id], [trace_id])
    assert totals[trace_id]["total_tokens"] == 7
    sql = " ".join(q["sql"] for q in ctx.captured_queries)
    assert '"usage"' in sql
    assert '"attributes"' not in sql


def test_response_identity_without_usage_does_not_hide_parent_cost():
    _, project = _client_and_project()
    trace_id = uuid.uuid4().hex
    parent = _span(
        project,
        trace_id=trace_id,
        attributes={"genai.total_tokens": 100, "genai.cost": 0.02},
    )
    _span(
        project,
        trace_id=trace_id,
        parent=parent.span_id,
        attributes={"gen_ai.response.id": "response-1"},
    )
    totals = trace_usage_totals([project.id], [trace_id])[trace_id]
    assert totals["total_tokens"] == 100
    assert totals["total_cost"] == 0.02


def test_retained_response_identity_backfill_preserves_usage():
    _, project = _client_and_project()
    trace_id = uuid.uuid4().hex
    span = _span(
        project,
        trace_id=trace_id,
        attributes={"genai.total_tokens": 100, "gen_ai.response.id": "response-1"},
    )
    Span.objects.filter(pk=span.pk).update(usage={"genai.total_tokens": 100})
    backfill = import_module("overbae.migrations.0092_span_response_identity").retain_response_ids
    with connection.schema_editor(atomic=False) as editor:
        backfill(apps, editor)
        backfill(apps, editor)
    span.refresh_from_db()
    assert span.usage == {"genai.total_tokens": 100, "gen_ai.response.id": "response-1"}


def test_list_row_reports_cache_read_tokens():
    client, project = _client_and_project()
    trace_id = uuid.uuid4().hex[:32]
    _span(project, trace_id=trace_id, attributes={"genai.model": "gpt-5-nano"})
    _span(
        project,
        trace_id=trace_id,
        parent="a" * 16,
        attributes={"genai.total_tokens": 100, "genai.cache_read_tokens": 40},
    )

    res = client.get(TRACES_URL)
    assert res.status_code == 200
    row = next(r for r in res.json()["results"] if r["trace_id"] == trace_id)
    assert row["total_tokens"] == 100
    assert row["cache_read_tokens"] == 40


def test_span_serializer_surfaces_new_genai_and_retrieval_keys():
    _, project = _client_and_project()
    trace_id = uuid.uuid4().hex[:32]
    attributes = {
        "genai.model": "gpt-5-nano",
        "genai.cache_read_tokens": 40,
        "genai.request.temperature": 0.7,
        "genai.request.max_tokens": 512,
        "genai.request.top_p": 0.95,
        "genai.response.finish_reason": "stop",
        "genai.response.message_chars": 128,
        "genai.streaming": True,
        "genai.time_to_first_token_seconds": 0.42,
        "overmind.retrieval.query_chars": 64,
        "overmind.retrieval.result_count": 5,
    }
    span = _span(project, trace_id=trace_id, attributes=attributes)

    serialized = SpanSerializer(span).data["attributes"]
    for key, value in attributes.items():
        assert serialized[key] == value


def test_usage_filters_match_the_trace_wide_totals_the_row_shows():
    client, project = _client_and_project()
    trace_id = _trace_with_children(project)  # 50 tokens / $0.015, all on children

    for params, should_match in (
        ({"total_tokens__gte": 20}, True),
        ({"total_tokens__lte": 20}, False),
        ({"total_cost__gte": 0.01}, True),
        ({"total_cost__lte": 0.01}, False),
    ):
        res = client.get(TRACES_URL, {**params, "all_spans": "false", "project": project.id})
        assert res.status_code == 200
        matched = trace_id in {r["trace_id"] for r in res.json()["results"]}
        assert matched is should_match, params


def test_usage_filter_is_per_span_in_the_all_spans_view():
    client, project = _client_and_project()
    _trace_with_children(project)  # children carry 42 and 8 tokens

    res = client.get(
        TRACES_URL, {"all_spans": "true", "total_tokens__gte": 40, "project": project.id}
    )
    assert res.status_code == 200
    assert len(res.json()["results"]) == 1


def test_no_n_plus_one_query_growth_with_more_traces():
    client, project = _client_and_project()
    _trace_with_children(project)

    with CaptureQueriesContext(connection) as few:
        assert client.get(TRACES_URL).status_code == 200
    few_count = len(few.captured_queries)

    for _ in range(5):
        _trace_with_children(project)

    with CaptureQueriesContext(connection) as many:
        assert client.get(TRACES_URL).status_code == 200
    many_count = len(many.captured_queries)

    # Per-page totals are one extra query, so the count must not grow with rows.
    assert many_count == few_count


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity"])
def test_nonfinite_usage_does_not_break_trace_reads(value):
    client, project = _client_and_project()
    trace_id = uuid.uuid4().hex
    _span(
        project,
        trace_id=trace_id,
        attributes={
            "genai.total_tokens": value,
            "genai.cache_read_tokens": value,
            "genai.cost": value,
            "genai.prompt_tokens": 10,
            "genai.completion_tokens": 2,
        },
    )
    result = client.get(f"{TRACES_URL}{trace_id}/")
    assert result.status_code == 200
    assert result.json()["usage"]["total_tokens"] == 12
    assert result.json()["usage"]["total_cost"] is None
    assert result.json()["receipt"][0]["cache_read_tokens"] is None
    assert client.get(TRACES_URL, {"project": project.id}).status_code == 200


def test_reported_zero_input_and_output_remain_zero_in_receipt():
    client, project = _client_and_project()
    trace_id = uuid.uuid4().hex
    _span(
        project,
        trace_id=trace_id,
        attributes={"genai.prompt_tokens": 0, "genai.completion_tokens": 0},
    )
    result = client.get(f"{TRACES_URL}{trace_id}/").json()
    assert result["usage"]["total_tokens"] == 0
    assert result["receipt"][0]["total_tokens"] == 0


@pytest.mark.parametrize("value", ["n/a", "1e999", "abc", ""])
def test_usage_text_that_is_not_a_number_does_not_break_ordering_or_filtering(value):
    client, project = _client_and_project()
    good, odd = uuid.uuid4().hex, uuid.uuid4().hex
    _span(project, trace_id=good, attributes={"genai.total_tokens": 40, "cost": 0.5})
    _span(project, trace_id=odd, attributes={"genai.total_tokens": value, "cost": value})

    for query in (
        {"ordering": "-total_cost"},
        {"ordering": "total_tokens"},
        {"total_cost__gte": "0.01"},
        {"total_tokens__gte": "1", "all_spans": "true"},
    ):
        result = client.get(TRACES_URL, {"project": project.id, **query})
        assert result.status_code == 200, (query, result.content)
    filtered = client.get(TRACES_URL, {"project": project.id, "total_tokens__gte": "1"}).json()
    assert [row["trace_id"] for row in filtered["results"]] == [good]
    assert client.get(TRACES_URL, {"project_id": "1"}).status_code == 200
