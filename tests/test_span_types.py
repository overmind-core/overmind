"""A span the collector sends reads as one operation of its trace."""

import pytest

from overbae.services.spans import span_from_record

pytestmark = pytest.mark.covers("otlp-ingest")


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
