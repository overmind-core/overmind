"""What a trace used: each model call counts once, however many spans report it."""

from __future__ import annotations

from itertools import count

import pytest

from overbae.services.spans import Span
from overbae.services.trace_usage import trace_receipt, trace_totals

pytestmark = pytest.mark.covers("metrics-math")

LANGCHAIN = "openinference.langchain"
OPENAI = "opentelemetry.instrumentation.openai.v1"
_ids = count(1)


def _span(attributes=None, *, parent="root", scope="", start=0, end=0, name="chat") -> Span:
    return Span(
        span_id=f"s{next(_ids)}",
        trace_id="t",
        parent_span_id=parent,
        name=name,
        scope_name=scope,
        start_time_ns=start,
        end_time_ns=end,
        attributes=attributes or {},
    )


def _totals(*spans: Span) -> dict:
    return trace_totals(trace_receipt(spans))


def test_a_nested_double_instrumented_call_counts_once():
    wrapper = _span({"llm.usage.total_tokens": 930})
    inner = _span(
        {"genai.usage.total_tokens": 930, "genai.cost": 0.02, "genai.model": "gpt-5.4"},
        parent=wrapper.span_id,
    )
    totals = _totals(wrapper, inner)
    assert (totals["total_tokens"], totals["total_cost"]) == (930, 0.02)


def test_overlapping_twins_of_two_instrumentors_count_once_and_the_richer_report_stands():
    chain = _span(scope=LANGCHAIN, start=500, end=6_000)
    wrapper = _span(
        {"llm.usage.total_tokens": 930},
        parent=chain.span_id,
        scope=LANGCHAIN,
        start=1_000,
        end=5_000,
    )
    inner = _span(
        {"genai.usage.total_tokens": 930, "genai.cost": 0.02, "genai.model": "gpt-5.4"},
        scope=OPENAI,
        start=1_200,
        end=4_800,
    )
    assert _totals(chain, wrapper, inner) == {
        "total_tokens": 930,
        "total_cost": 0.02,
        "cache_read_tokens": None,
        "model": "gpt-5.4",
    }


def test_response_ids_decide_twins_when_both_reports_carry_one():
    """The same response ID is one call even when the two instrumentors count tokens
    differently; different IDs are two calls despite equal totals and overlap."""
    reports = [
        (LANGCHAIN, "resp-1", 930, 0, 5_000),
        (OPENAI, "resp-1", 900, 100, 4_900),
        (LANGCHAIN, "resp-2", 500, 6_000, 9_000),
        (OPENAI, "resp-3", 500, 6_100, 8_900),
    ]
    spans = [
        _span(
            {"gen_ai.usage.total_tokens": tokens, "gen_ai.response.id": response},
            scope=scope,
            start=start,
            end=end,
        )
        for scope, response, tokens, start, end in reports
    ]
    assert _totals(*spans)["total_tokens"] == 900 + 500 + 500


def test_one_response_keeps_every_fact_and_an_id_less_twin_stands_for_one_call():
    spans = [
        _span(
            {"gen_ai.response.id": "resp-1", "genai.cost": 0.03},
            scope=LANGCHAIN,
            start=0,
            end=5_000,
        ),
        _span(
            {
                "gen_ai.response.id": "resp-1",
                "gen_ai.usage.total_tokens": 700,
                "gen_ai.usage.input_tokens": 500,
                "gen_ai.usage.output_tokens": 200,
                "genai.cache_write_tokens": 12,
                "genai.reasoning_tokens": 8,
            },
            scope=OPENAI,
            start=100,
            end=4_900,
        ),
        _span(
            {"gen_ai.usage.total_tokens": 500, "genai.cost": 0.01},
            scope=LANGCHAIN,
            start=6_000,
            end=9_000,
        ),
        _span(
            {"gen_ai.response.id": "resp-2", "gen_ai.usage.total_tokens": 500},
            scope=OPENAI,
            start=6_100,
            end=8_900,
        ),
        _span(
            {"gen_ai.response.id": "resp-3", "gen_ai.usage.total_tokens": 500},
            scope=OPENAI,
            start=6_200,
            end=8_800,
        ),
    ]
    receipt = trace_receipt(spans)
    totals = trace_totals(receipt)
    assert totals["total_tokens"] == 700 + 500 + 500
    assert totals["total_cost"] == pytest.approx(0.03 + 0.01)
    call = next(row for row in receipt if row["total_cost"] == 0.03)
    assert (call["total_tokens"], call["input_tokens"], call["output_tokens"]) == (700, 500, 200)
    assert (call["cache_write_tokens"], call["reasoning_tokens"]) == (12, 8)


@pytest.mark.parametrize(
    ("scopes", "windows"),
    [
        ((OPENAI, LANGCHAIN), ((0, 100), (200, 300))),
        ((OPENAI, OPENAI), ((0, 1_000), (100, 900))),
        (("", ""), ((0, 1_000), (100, 900))),
    ],
    ids=["no overlap", "one instrumentor", "no scope name"],
)
def test_equal_totals_alone_do_not_make_two_calls_one(scopes, windows):
    spans = [
        _span({"genai.usage.total_tokens": 500}, scope=scope, start=start, end=end)
        for scope, (start, end) in zip(scopes, windows, strict=True)
    ]
    assert _totals(*spans)["total_tokens"] == 1_000


@pytest.mark.parametrize(
    "key",
    [
        "genai.model",
        "gen_ai.request.model",
        "gen_ai.response.model",
        "genai.response.model",
        "llm.model",
        "model",
    ],
)
def test_the_model_is_read_from_each_attribute_key_and_the_rest_stays_unknown(key):
    assert _totals(_span(), _span({key: "claude-sonnet-4-5"})) == {
        "total_tokens": None,
        "total_cost": None,
        "cache_read_tokens": None,
        "model": "claude-sonnet-4-5",
    }


def test_usage_text_that_is_not_a_number_is_not_usage():
    totals = _totals(_span({"genai.total_tokens": "n/a", "genai.cost": "1e999"}))
    assert (totals["total_tokens"], totals["total_cost"]) == (None, None)


def test_the_receipt_lists_each_counted_call_and_sums_to_the_totals():
    wrapper = _span({"genai.total_tokens": 330}, parent=None)
    first = _span(
        {
            "genai.model": "model-a",
            "genai.prompt_tokens": 100,
            "genai.completion_tokens": 10,
            "genai.cache_read_tokens": 80,
            "genai.reasoning_tokens": 4,
            "genai.cost": 0.02,
        },
        parent=wrapper.span_id,
        start=1,
    )
    second = _span(
        {"gen_ai.request.model": "model-b", "gen_ai.usage.input_tokens": 200},
        parent=wrapper.span_id,
        start=2,
    )
    receipt = trace_receipt([second, wrapper, first])
    assert receipt[0] == {
        "span_id": first.span_id,
        "name": "chat",
        "model": "model-a",
        "total_tokens": 110,
        "total_cost": 0.02,
        "input_tokens": 100,
        "output_tokens": 10,
        "cache_read_tokens": 80,
        "cache_write_tokens": None,
        "reasoning_tokens": 4,
    }
    assert [call["model"] for call in receipt] == ["model-a", "model-b"]
    assert (receipt[1]["output_tokens"], receipt[1]["total_cost"]) == (None, None)
    # Cache reads are reported beside the total, never inside it.
    assert trace_totals(receipt) == {
        "total_tokens": 310,
        "total_cost": 0.02,
        "cache_read_tokens": 80,
        "model": "model-a",
    }
