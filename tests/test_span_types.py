"""The backend's span type agrees with the collector's, which decides the scoring rows."""

import pytest

from overbae.services.spans import classify_span_type, span_from_record

pytestmark = pytest.mark.covers("otlp-ingest")


@pytest.mark.parametrize(
    ("name", "attributes", "expected"),
    [
        ("llm.chat", {}, "llm_call"),
        ("tool_call.search", {}, "tool_call"),
        ("function call", {}, "llm_call"),
        ("assistant", {"gen_ai.operation.name": "execute_tool"}, "tool_call"),
        ("assistant", {"overmind.span.type": "tool_call"}, "tool_call"),
        ("assistant", {"overmind.span.type": "llm"}, "llm_call"),
        ("assistant", {"overmind.span.type": "tool"}, "tool_call"),
        ("assistant", {"overmind.span_type": "tool_call"}, "tool_call"),
        ("assistant", {"type": "tool_call"}, "tool_call"),
        ("SearchAPIRetriever", {"openinference.span.kind": "RETRIEVER"}, "retrieval"),
        ("duckduckgo_search", {"openinference.span.kind": "TOOL"}, "tool_call"),
        ("ChatOpenAI", {"openinference.span.kind": "LLM"}, "llm_call"),
        ("AgentExecutor", {"openinference.span.kind": "CHAIN"}, "workflow"),
        (
            "assistant",
            {"overmind.span.type": "retrieval", "openinference.span.kind": "LLM"},
            "retrieval",
        ),
    ],
)
def test_each_dialect_reads_as_its_native_span_type(name, attributes, expected):
    assert classify_span_type(name, attributes) == expected


@pytest.mark.parametrize(
    ("attributes", "operation"),
    [
        ({"gen_ai.operation.name": "execute_tool"}, "execute_tool"),
        ({"operation": "custom.op"}, "custom.op"),
        ({}, "chat.completion"),
    ],
)
def test_the_operation_prefers_gen_ai_then_operation_then_the_span_name(attributes, operation):
    record = {
        "span_id": "s",
        "trace_id": "t",
        "name": "chat.completion",
        "start_time_ns": 9_000,
        "end_time_ns": 1_000,
        "attributes": attributes,
    }
    span = span_from_record("p", record)
    assert span.operation == operation
    # An end before the start is no duration.
    assert span.duration_ns == 0
