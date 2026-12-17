"""``GET /api/traces/{trace_id}/``: one trace from the collector."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
import time_machine
from django.utils import timezone
from factories import make_capability, make_project, make_span, member_client

from collector import store_spans

pytestmark = [pytest.mark.usefixtures("trace_collector"), pytest.mark.covers("live-console")]

# Prices are looked up at the span's start time, so a fixed date keeps them stable.
PRICED_AT_NS = int(datetime(2026, 1, 1, tzinfo=UTC).timestamp() * 1e9)


def _detail(project, *spans) -> dict:
    store_spans(project, *spans)
    response = member_client(project).get(f"/api/traces/{spans[0].trace_id}/")
    assert response.status_code == 200, response.content
    return response.json()


def test_a_trace_is_live_until_its_root_arrives_and_interrupted_once_it_goes_quiet(settings):
    settings.TRACE_SETTLE_SECONDS = 60
    project = make_project()
    child = make_span(project, parent_span_id="a" * 16, start_ns=5)

    assert _detail(project, child)["trace_status"] == "live"
    with time_machine.travel(timezone.now() + timedelta(minutes=5), tick=True):
        assert _detail_status(project, child.trace_id) == "interrupted"

    root = make_span(project, trace_id=child.trace_id, start_ns=1)
    detail = _detail(project, root)
    assert detail["trace_status"] == "completed"
    assert (detail["root"]["span_id"], detail["span_count"]) == (root.span_id, 2)


def _detail_status(project, trace_id) -> str:
    return member_client(project).get(f"/api/traces/{trace_id}/").json()["trace_status"]


@pytest.mark.covers("tenancy")
def test_a_trace_of_another_project_is_not_found():
    project = make_project()
    span = make_span(project)
    store_spans(project, span)
    assert member_client(make_project()).get(f"/api/traces/{span.trace_id}/").status_code == 404


@pytest.mark.covers("identity")
def test_a_span_belongs_to_the_current_capability_whose_id_it_carries():
    project = make_project()
    process_wide, scoped = make_capability(project), make_capability(project)
    retired = make_capability(project, status="leftover")
    key = "overmind.capability.id"
    trace_id = uuid.uuid4().hex
    resource = {key: str(process_wide.pk)}
    named = {
        "scoped": make_span(
            project, trace_id=trace_id, attributes={key: str(scoped.pk)}, resource_attrs=resource
        ),
        "process": make_span(project, trace_id=trace_id, resource_attrs=resource),
        "by name": make_span(project, trace_id=trace_id, attributes={key: scoped.name}),
        "retired": make_span(project, trace_id=trace_id, attributes={key: str(retired.pk)}),
        "unknown": make_span(project, trace_id=trace_id, attributes={key: str(uuid.uuid4())}),
    }
    spans = {span["span_id"]: span for span in _detail(project, *named.values())["spans"]}
    assert {name: spans[span.span_id]["capability"] for name, span in named.items()} == {
        "scoped": str(scoped.pk),
        "process": str(process_wide.pk),
        "by name": None,
        "retired": None,
        "unknown": None,
    }


@pytest.mark.covers("metrics-math")
@pytest.mark.parametrize(
    ("attributes", "expected"),
    [
        pytest.param(
            # 800 fresh x $2.50/M + 200 cached x $1.25/M + 500 out x $10/M
            {
                "gen_ai.system": "openai",
                "gen_ai.request.model": "gpt-4o",
                "gen_ai.usage.input_tokens": 1000,
                "gen_ai.usage.cache_read.input_tokens": 200,
                "gen_ai.usage.output_tokens": 500,
            },
            0.00725,
            id="priced from tokens",
        ),
        pytest.param(
            {
                "gen_ai.request.model": "openai/gpt-4o",
                "gen_ai.usage.input_tokens": 1000,
                "gen_ai.usage.output_tokens": 500,
            },
            0.0075,
            id="routed slug",
        ),
        pytest.param(
            # 100 fresh x $3/M + 1000 cached x $0.30/M + 50 out x $15/M
            {
                "gen_ai.system": "anthropic",
                "gen_ai.request.model": "claude-sonnet-4-5",
                "gen_ai.usage.input_tokens": 100,
                "gen_ai.usage.cache_read_input_tokens": 1000,
                "gen_ai.usage.output_tokens": 50,
            },
            0.00135,
            id="cache reads outside the input",
        ),
        pytest.param(
            {
                "gen_ai.request.model": "gpt-4o",
                "gen_ai.usage.input_tokens": 1000,
                "gen_ai.usage.cost": 0.42,
            },
            0.42,
            id="reported cost is kept",
        ),
        pytest.param(
            {"gen_ai.request.model": "overmind/ft-support", "gen_ai.usage.input_tokens": 1000},
            None,
            id="unpriced model",
        ),
    ],
)
def test_a_call_and_its_trace_carry_one_cost(attributes, expected):
    project = make_project()
    detail = _detail(project, make_span(project, start_ns=PRICED_AT_NS, attributes=attributes))
    cost = None if expected is None else pytest.approx(expected)
    assert detail["spans"][0]["attributes"].get("genai.cost") == cost
    assert detail["usage"]["total_cost"] == cost


@pytest.mark.parametrize(
    ("attributes", "input_attribute", "output_attribute"),
    [
        (
            {"gen_ai.input.messages": "[]", "gen_ai.output.messages": "[]"},
            "gen_ai.input.messages",
            "gen_ai.output.messages",
        ),
        (
            {"gen_ai.tool.call.arguments": '{"q": "w"}', "gen_ai.tool.call.result": "Result"},
            "gen_ai.tool.call.arguments",
            "gen_ai.tool.call.result",
        ),
        (
            {"gen_ai.tool.call.arguments": '{"q": "w"}', "anthropic.tool_result.content": "[]"},
            "gen_ai.tool.call.arguments",
            "anthropic.tool_result.content",
        ),
        (
            {"gen_ai.prompt": '{"messages": []}', "gen_ai.completion": '{"completion": "A"}'},
            "gen_ai.input.messages",
            "gen_ai.output.messages",
        ),
        ({"user_prompt": "Who won?"}, "user_prompt", None),
        (
            {"tool_input": '{"query": "w"}', "response.model_output": "Team A."},
            "tool_input",
            "response.model_output",
        ),
        (
            {"overmind.input.data": "q", "gen_ai.input.messages": "[]"},
            "overmind.input.data",
            None,
        ),
    ],
    ids=[
        "genai messages (Claude API)",
        "genai tool span",
        "Claude API tool span",
        "single-attribute prompt (OpenRouter)",
        "Claude Code prompt",
        "Claude Code detailed",
        "native payload wins",
    ],
)
def test_a_span_names_the_attributes_holding_its_input_and_output(
    attributes, input_attribute, output_attribute
):
    project = make_project()
    (span,) = _detail(project, make_span(project, attributes=attributes))["spans"]
    assert (span["input_attribute"], span["output_attribute"]) == (
        input_attribute,
        output_attribute,
    )
