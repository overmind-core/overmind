from __future__ import annotations

import pytest
from asgiref.sync import async_to_sync
from factories import make_project, make_span, make_user

from overbae.innermind import comparison, deterministic, evals, evidence, trajectory
from overbae.models import EvalRun, EvalScore, Span
from overbae.services.transcripts.envelope import MAX_EXPECTATIONS

pytestmark = pytest.mark.covers("metrics-math")


@pytest.mark.django_db
def test_comparison_uses_the_same_nonnull_pairs_for_both_means():
    project = make_project()
    baseline = EvalRun.objects.create(project=project, name="baseline")
    candidate = EvalRun.objects.create(project=project, name="candidate")
    for run, values in [(baseline, [0.1, 0.9]), (candidate, [0.1, None])]:
        for index, value in enumerate(values):
            EvalScore.objects.create(
                project=project,
                run=run,
                source_id=str(index),
                source_type="dataset_row",
                score=value,
                metrics={"quality": {"score": value}},
            )
    result = comparison.compare(baseline, candidate)
    assert result["overall"]["delta"] == 0
    assert result["metrics"][0]["delta"] == 0
    assert result["paired"] == result["ties"] == 1
    assert result["wins"] == result["losses"] == 0
    assert result["coverage"] == {"observed_rows": 2, "baseline_scored": 2, "candidate_scored": 1}


@pytest.mark.parametrize("value", ['float("nan")', '(float("nan"), "reason")', 'float("inf")'])
def test_deterministic_nonfinite_scores_are_errors(value):
    span = Span(span_id="span", trace_id="trace", attributes={}, usage={})
    result = async_to_sync(deterministic.run)(
        f"def evaluate(span):\n    return {value}\n", span, [span]
    )
    assert result["outcome"] == "error"
    assert result["score"] is None


@pytest.mark.covers("capacity")
def test_cyclic_ancestry_terminates_without_inventing_intent():
    a = Span(span_id="a", parent_span_id="b", attributes={})
    b = Span(span_id="b", parent_span_id="a", attributes={})
    assert evidence.read_intent(a, {"a": a, "b": b}) == ""


@pytest.mark.covers("tenancy")
@pytest.mark.django_db(transaction=True)
def test_trajectory_scores_only_the_admitted_project():
    a, b = make_project(member=make_user()), make_project(member=make_user())
    root = make_span(a, trace_id="shared", eval_attributes={"score": 0.8})
    other = make_span(b, trace_id="shared", eval_attributes={"score": 0.1})
    assert async_to_sync(trajectory.score_traces)(a.pk, ["shared"]) == 1
    root.refresh_from_db()
    other.refresh_from_db()
    assert root.eval_attributes["trajectory"]["score"] == pytest.approx(0.8)
    assert "trajectory" not in other.eval_attributes


def test_one_span_cannot_declare_more_judge_calls_than_the_envelope_allows():
    span = Span(attributes={"overmind.expectations": [f"states fact {n}" for n in range(2000)]})

    assert len(evals.expectation_rows(span)) == MAX_EXPECTATIONS


@pytest.mark.parametrize(
    ("usage", "reported"),
    [
        ({"gen_ai.usage.input_tokens": 21, "gen_ai.usage.output_tokens": 9}, "30 tokens"),
        ({"genai.total_tokens": 12, "genai.cost": 0.5}, "12 tokens, $0.5"),
        ({}, None),
    ],
    ids=["input-and-output", "total-and-cost", "unreported"],
)
def test_efficiency_reports_the_usage_spans_carry_and_nothing_for_usage_they_do_not(
    usage, reported
):
    spans = [
        Span(span_id="root", trace_id="t", name="run", start_time_ns=1, end_time_ns=5),
        Span(
            span_id="call",
            trace_id="t",
            parent_span_id="root",
            name="chat",
            span_type="llm_call",
            start_time_ns=2,
            end_time_ns=4,
            usage=usage or None,
        ),
    ]

    reason = async_to_sync(trajectory.EfficiencyEvaluator().score)(spans).reason

    assert ("tokens" in reason, "$" in reason) == (bool(reported), "$" in (reported or ""))
    assert reported is None or reported in reason


@pytest.mark.covers("sandbox")
@pytest.mark.parametrize(
    "body",
    [
        # a class pattern reads any attribute by keyword
        "    try:\n        1 / 0\n    except Exception as exc:\n        match exc:\n"
        "            case Exception(__traceback__=tb):\n                return 0.0\n",
        # a traceback or a generator leads to the runner's own frame and its builtins
        "    return span.tb.tb_frame.f_back.f_builtins\n",
        "    gen = (x for x in [1])\n    return gen.gi_frame.f_back.f_globals\n",
    ],
    ids=["match-keyword", "traceback-frame", "generator-frame"],
)
def test_an_evaluator_cannot_reach_the_frames_of_the_process_that_runs_it(body):
    assert deterministic.audit("def evaluate(span):\n" + body) is not None
