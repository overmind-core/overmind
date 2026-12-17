"""What a span asked and answered, for display and for instrumentation checks. The collector
reads the same attributes when it scores (``packages/evals/src/evidence.rs``)."""

from __future__ import annotations

import json
from contextlib import suppress
from typing import Any

from overbae.services.spans import Span, is_tool_operation
from overbae.services.transcripts import chatml
from overbae.services.transcripts.envelope import MAX_EXPECTATIONS, extract_envelope
from overbae.services.transcripts.span_evidence import unwrap_payload

ARG_PREFIX = "overmind.arg."
INPUT_KEYS = ("overmind.input", "input", *chatml.INPUT_KEYS, "input.value")
OUTPUT_KEYS = ("overmind.output", "output", *chatml.OUTPUT_KEYS, "output.value")


def as_text(value: Any) -> str:
    if value is None or (isinstance(value, (dict, list)) and not value):
        return ""
    if isinstance(value, str):
        return value.strip()
    return json.dumps(value, ensure_ascii=False, default=str)


def first_text(attributes: dict, *keys: str) -> str:
    for key in keys:
        value = attributes.get(key)
        if isinstance(value, (str, int, float)) and str(value).strip():
            return str(value).strip()
    return ""


def _messages(span: Span) -> tuple[list[dict] | None, list[dict] | None]:
    attributes = span.attributes or {}
    prompt, completion = chatml.parse_genai_semconv_messages(attributes)
    if prompt is None and completion is None:
        prompt, completion = chatml.parse_indexed_genai_messages(attributes)
    return prompt, completion


def _first_present(attributes: dict, keys: tuple[str, ...]) -> str | None:
    return next((key for key in keys if attributes.get(key) not in (None, "")), None)


def input_attribute(span: Span) -> str | None:
    """The attribute holding the span's input: a native payload, else the GenAI messages."""
    return _first_present(span.attributes or {}, (*INPUT_KEYS, chatml.GENAI_SEMCONV_INPUT_KEY))


def output_attribute(span: Span) -> str | None:
    """The attribute holding the span's output: a native payload, else the GenAI messages."""
    return _first_present(span.attributes or {}, (*OUTPUT_KEYS, chatml.GENAI_SEMCONV_OUTPUT_KEY))


def read_input(span: Span) -> str:
    attributes = span.attributes or {}
    value = chatml.pick(attributes, INPUT_KEYS)
    if value is not None:
        return as_text(unwrap_payload(value))
    args = {
        key.removeprefix(ARG_PREFIX): value
        for key, value in attributes.items()
        if key.startswith(ARG_PREFIX)
    }
    if len(args) == 1:
        (value,) = args.values()
        if isinstance(value, str):
            return value.strip()
    if args:
        return json.dumps(args, ensure_ascii=False, default=str)
    prompt, _ = _messages(span)
    return chatml.messages_text(prompt) if prompt else ""


def read_output(span: Span) -> str:
    attributes = span.attributes or {}
    value = chatml.pick(attributes, OUTPUT_KEYS)
    if value is not None:
        return as_text(unwrap_payload(value))
    _, completion = _messages(span)
    if not completion:
        return ""
    if len(completion) == 1 and not completion[0].get("tool_calls"):
        return str(completion[0].get("content") or "").strip()
    return json.dumps(completion, ensure_ascii=False, default=str)


def declared_constraints(span: Span) -> list[str]:
    """``overmind.expect("constraint", ...)`` events: natural-language expectations."""
    return [
        expectation["spec"].strip()
        for expectation in extract_envelope([span])["expectations"]
        if expectation["kind"] == "constraint" and isinstance(expectation["spec"], str)
    ]


def read_expectations(attributes: dict) -> list[str]:
    value = attributes.get("overmind.expectations", attributes.get("expectations"))
    # OTLP array attributes can arrive as a JSON-encoded string.
    if isinstance(value, str) and value.lstrip().startswith("["):
        with suppress(json.JSONDecodeError):
            value = json.loads(value)
    if isinstance(value, str):
        value = [value]
    if isinstance(value, (list, tuple)):
        # Each one is a judge call the platform pays for; events are capped the same way.
        texts = [item.strip() for item in value if isinstance(item, str) and item.strip()]
        return texts[:MAX_EXPECTATIONS]
    expect = first_text(attributes, "overmind.expect", "expect")
    return [expect] if expect else []


def is_tool(span: Span) -> bool:
    return is_tool_operation(span.span_type)
