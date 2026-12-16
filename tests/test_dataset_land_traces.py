"""Trace landing: one row per trace with the traces-table facts, the wire
transcript, the delivered output and the trace's score; two queries per chunk."""

from __future__ import annotations

import json
import uuid

import pandas as pd
import pytest
from conftest import read_table
from factories import make_project

from collector import seed_trace_rows
from overbae.models import Capability, Conversation, Dataset, Span
from overbae.services.datasets import land, paths, selection

pytestmark = [pytest.mark.usefixtures("trace_collector"), pytest.mark.covers("data-logic")]

NS = 1_700_000_000_000_000_000
COLUMNS = [spec["name"] for spec in land.TRACE_MANIFEST]


def _span(project, trace_id, *, parent=None, span_type="llm_call", attrs=None, start=NS, **fields):
    return Span.objects.create(
        span_id=uuid.uuid4().hex[:16],
        trace_id=trace_id,
        parent_span_id=parent,
        project=project,
        span_type=span_type,
        name=fields.pop("name", span_type),
        start_time_ns=start,
        end_time_ns=start + fields.get("duration_ns", 1_000_000_000),
        duration_ns=fields.pop("duration_ns", 1_000_000_000),
        attributes=attrs or {},
        **fields,
    )


def _messages(text):
    return json.dumps([{"role": "user", "parts": [{"type": "text", "content": "q"}]}]), json.dumps(
        [{"role": "assistant", "parts": [{"type": "text", "content": text}]}]
    )


def _chat_trace(project, *, text="a", capability=None, conversation=None, error=False):
    trace = uuid.uuid4().hex
    root = _span(
        project,
        trace,
        span_type="entry_point",
        attrs={"overmind.span.type": "entry_point"},
        capability=capability,
        conversation=conversation,
        status_code=2 if error else 0,
        status_message="boom" if error else "",
    )
    inn, out = _messages(text)
    _span(
        project,
        trace,
        parent=root.span_id,
        start=NS + 10,
        attrs={
            "gen_ai.input.messages": inn,
            "gen_ai.output.messages": out,
            "genai.prompt_tokens": 100,
            "genai.completion_tokens": 20,
            "genai.cost": 0.001,
            "genai.model": "openai/gpt-5-mini",
        },
        conversation=conversation,
    )
    return trace, root


def _land(project, spec):
    dataset = Dataset.objects.create(project=project, name="t")
    seed_trace_rows(project)
    land.land_traces(dataset, spec)
    dataset.refresh_from_db()
    return dataset, read_table(paths.cell_path(dataset.id, dataset.source.id))


def test_one_row_per_trace_in_selection_order_with_the_fixed_columns():
    project = make_project()
    capability = Capability.objects.create(project=project, name="Concierge", slug="concierge")
    first, _ = _chat_trace(project, text="one", capability=capability)
    second, _ = _chat_trace(project, text="two", capability=capability)
    dataset, df = _land(project, {"trace_ids": [second, first, second]})
    assert list(df.columns) == COLUMNS
    assert df["trace_id"].tolist() == [second, first]
    row = df.iloc[0]
    assert (row["capability"], row["capability_id"]) == ("Concierge", str(capability.id))
    assert row["status"] == "ok" and pd.isna(row["error"])
    assert (row["prompt_tokens"], row["completion_tokens"]) == (100, 20)
    assert row["cost_usd"] == pytest.approx(0.001)
    assert row["model"] == "openai/gpt-5-mini"
    assert row["duration_ms"] == 1000
    assert [m["role"] for m in row["messages"]] == ["user", "assistant"]
    assert row["messages"][-1]["content"] == "two"
    assert pd.isna(row["score"])
    assert dataset.capability_id == capability.id
    assert dataset.source_spec["trace_ids"] == [second, first]
    assert "grain" not in dataset.source_spec


def test_usage_sums_every_span_under_the_attribute_names_as_sent():
    project = make_project()
    trace, root = _chat_trace(project)
    inn, out = _messages("b")
    _span(
        project,
        trace,
        parent=root.span_id,
        start=NS + 20,
        attrs={
            "gen_ai.input.messages": inn,
            "gen_ai.output.messages": out,
            "gen_ai.usage.input_tokens": 50,
            "gen_ai.usage.output_tokens": 10,
            "gen_ai.usage.cost": 0.0005,
            "gen_ai.request.model": "openai/gpt-5",
            "gen_ai.response.model": "returned-snapshot",
        },
    )
    _, df = _land(project, {"trace_ids": [trace]})
    row = df.iloc[0]
    assert (row["prompt_tokens"], row["completion_tokens"]) == (150, 30)
    assert row["cost_usd"] == pytest.approx(0.0015)
    assert row["model"] == "returned-snapshot"
    calls = row["model_calls"]
    assert [(c["requested_model"], c["served_model"]) for c in calls] == [
        ("openai/gpt-5-mini", None),
        ("openai/gpt-5", "returned-snapshot"),
    ]
    assert all(c["parent_span_id"] == root.span_id for c in calls)


def test_usage_no_span_reported_lands_unknown_not_zero():
    project = make_project()
    trace = uuid.uuid4().hex
    root = _span(
        project, trace, span_type="entry_point", attrs={"overmind.span.type": "entry_point"}
    )
    inn, out = _messages("a")
    _span(
        project,
        trace,
        parent=root.span_id,
        start=NS + 10,
        attrs={"gen_ai.input.messages": inn, "gen_ai.output.messages": out},
    )
    _, df = _land(project, {"trace_ids": [trace]})
    row = df.iloc[0]
    assert all(
        pd.isna(row[column]) for column in ("prompt_tokens", "completion_tokens", "cost_usd")
    )


def test_delivered_output_wins_over_the_root_output():
    project = make_project()
    trace, root = _chat_trace(project, text="draft")
    _span(
        project,
        trace,
        parent=root.span_id,
        start=NS + 30,
        span_type="tool",
        attrs={"overmind.delivery": "true", "overmind.output.data": json.dumps({"reply": "final"})},
    )
    _, df = _land(project, {"trace_ids": [trace]})
    assert df.iloc[0]["output"] == {"reply": "final"}


def test_score_is_the_root_trajectory_score_and_session_id_is_the_wire_id():
    project = make_project()
    conversation = Conversation.objects.create(project=project, external_id="conv-42")
    trace, root = _chat_trace(project, conversation=conversation)
    Span.objects.filter(pk=root.pk).update(
        eval_attributes={"score": 0.2, "trajectory": {"score": 0.9}}
    )
    _, df = _land(project, {"trace_ids": [trace]})
    row = df.iloc[0]
    assert row["score"] == pytest.approx(0.9)
    assert row["conversation_id"] == "conv-42"


def test_a_failed_trace_carries_its_status_and_error():
    project = make_project()
    trace, _ = _chat_trace(project, error=True)
    _, df = _land(project, {"trace_ids": [trace]})
    assert (df.iloc[0]["status"], df.iloc[0]["error"]) == ("error", "boom")


def test_an_interrupted_trace_lands_from_the_span_whose_parent_is_missing():
    project = make_project()
    trace = uuid.uuid4().hex
    orphan = _span(
        project,
        trace,
        parent=uuid.uuid4().hex[:16],
        span_type="entry_point",
        attrs={"overmind.span.type": "entry_point"},
    )
    inn, out = _messages("partial")
    _span(
        project,
        trace,
        parent=orphan.span_id,
        start=NS + 10,
        duration_ns=5_000_000_000,
        attrs={"gen_ai.input.messages": inn, "gen_ai.output.messages": out},
    )
    spec = {"filters": {"project": str(project.id)}, "ordering": "-start_time_ns"}
    seed_trace_rows(project)
    assert list(selection.TraceSource.parse(spec).iter_trace_ids(project.id)) == [trace]
    _, df = _land(project, spec)
    assert df["trace_id"].tolist() == [trace]
    assert df.iloc[0]["messages"][-1]["content"] == "partial"
    assert df.iloc[0]["duration_ms"] == 1000


def test_sibling_spans_with_missing_parent_keep_model_evidence_without_a_request_outcome():
    project = make_project()
    trace, missing = uuid.uuid4().hex, uuid.uuid4().hex[:16]
    _span(
        project,
        trace,
        parent=missing,
        span_type="entry_point",
        attrs={"outputs": '{"result": "internal"}'},
        eval_attributes={"trajectory": {"score": 0.8}},
    )
    call = _span(project, trace, parent=missing, attrs={"gen_ai.response.model": "returned-model"})

    _, table = _land(project, {"trace_ids": [trace]})
    row = table.iloc[0]
    assert all(pd.isna(row[key]) for key in ("boundary_span_id", "duration_ms", "score", "output"))
    assert [(c["span_id"], c["parent_span_id"], c["served_model"]) for c in row["model_calls"]] == [
        (call.span_id, missing, "returned-model")
    ]


def _agent_trace(project, router, answer, *, answers=1):
    """A router capability whose wrapper carries no I/O, delegating to ``answer``."""
    trace = uuid.uuid4().hex
    root = _span(project, trace, span_type="entry_point", capability=router)
    _span(
        project,
        trace,
        parent=root.span_id,
        start=NS + 5,
        span_type="tool",
        attrs={"overmind.input.data": json.dumps({"tool": "args"})},
        capability=router,
    )
    invocations = []
    for n in range(answers):
        invocation = _span(
            project,
            trace,
            parent=root.span_id,
            start=NS + 10 + n * 100,
            span_type="entry_point",
            attrs={
                "overmind.input": json.dumps({"question": n}),
                "overmind.output": json.dumps({"answer": n}),
            },
            capability=answer,
        )
        inn, out = _messages(f"answer {n}")
        _span(
            project,
            trace,
            parent=invocation.span_id,
            start=NS + 20 + n * 100,
            attrs={"gen_ai.input.messages": inn, "gen_ai.output.messages": out},
            capability=answer,
        )
        invocations.append(invocation)
    return trace, root, invocations


def test_a_selected_capability_lands_its_own_invocation_and_score():
    project = make_project()
    router = Capability.objects.create(project=project, name="Router", slug="router")
    answer = Capability.objects.create(project=project, name="Answer", slug="answer")
    trace, root, [invocation] = _agent_trace(project, router, answer)
    for unit, score in ((invocation, 0.8), (root, 0.1)):
        Span.objects.filter(pk=unit.pk).update(eval_attributes={"trajectory": {"score": score}})

    _, whole = _land(project, {"trace_ids": [trace]})
    assert pd.isna(whole.iloc[0]["capability_id"])

    bare, _, _ = _agent_trace(project, router, answer, answers=0)
    _, tool_only = _land(project, {"trace_ids": [bare]})
    assert pd.isna(tool_only.iloc[0]["input"])

    _, scoped = _land(project, {"filters": {"capability": str(answer.id)}})
    row = scoped.iloc[0]
    assert (row["capability"], row["capability_id"]) == ("Answer", str(answer.id))
    assert (row["input"], row["output"]) == ({"question": 0}, {"answer": 0})
    assert row["score"] == pytest.approx(0.8)


def test_a_selected_capability_absent_from_a_trace_lands_the_whole_trace():
    project = make_project()
    matched = Capability.objects.create(project=project, name="Matched", slug="matched")
    selected = Capability.objects.create(project=project, name="Selected", slug="selected")
    trace, _ = _chat_trace(project, text="kept", capability=matched)
    dataset = Dataset.objects.create(project=project, name="t", capability=selected)
    seed_trace_rows(project)
    land.land_traces(dataset, {"trace_ids": [trace]})
    df = read_table(paths.cell_path(dataset.id, dataset.source.id))
    assert df["trace_id"].tolist() == [trace]
    assert df.iloc[0]["messages"][-1]["content"] == "kept"


def test_repeated_invocations_of_the_selected_capability_fail_the_landing():
    project = make_project()
    router = Capability.objects.create(project=project, name="Router", slug="router")
    answer = Capability.objects.create(project=project, name="Answer", slug="answer")
    trace, _, _ = _agent_trace(project, router, answer, answers=2)
    dataset = Dataset.objects.create(project=project, name="t", capability=answer)
    seed_trace_rows(project)
    with pytest.raises(land.LandError, match="2 separate invocations"):
        land.land_traces(dataset, {"trace_ids": [trace]})


def test_a_chunk_fetches_capabilities_once(django_assert_num_queries):
    project = make_project()
    ids = [_chat_trace(project)[0] for _ in range(5)]
    seed_trace_rows(project)
    with django_assert_num_queries(2):
        rows = list(land.iter_trace_rows(project.id, ids))
    assert len(rows) == 5


def test_unknown_and_empty_traces_are_skipped_and_nothing_matching_is_an_error():
    project = make_project()
    trace, _ = _chat_trace(project)
    _, df = _land(project, {"trace_ids": [trace, uuid.uuid4().hex]})
    assert len(df) == 1
    with pytest.raises(land.LandError):
        _land(project, {"trace_ids": [uuid.uuid4().hex]})
