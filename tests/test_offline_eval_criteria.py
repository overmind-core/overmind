"""An offline benchmark carries its own criteria: runs freeze them, live scoring never sees
them, and a judge criterion scores with its own answers."""

from __future__ import annotations

import asyncio
import json
import uuid

import pytest
from factories import (
    auth_client,
    make_matrix_row,
    make_member,
    make_project,
    make_span,
    make_user,
)

from overbae.innermind.evals import JevEvaluator
from overbae.innermind.metrics import grade_validity
from overbae.models import EvalMatrix, EvalSet

pytestmark = [pytest.mark.django_db, pytest.mark.covers("metrics-math")]

TONE = {
    "name": "Tone",
    "type": "llm",
    "source": "How polite is the reply?",
    "output": "multiple_choice",
    "options": [
        {"label": "Polite", "score": 1.0},
        {"label": "Neutral", "score": 0.6},
        {"label": "Rude", "score": 0.0},
    ],
}
LENGTH = {
    "name": "Short",
    "type": "deterministic",
    "source": "def evaluate(span):\n    return 1.0",
    "output": "yes_no",
}


def test_benchmark_criteria_freeze_into_runs_without_creating_online_rules():
    user, project = make_user(), make_project()
    make_member(user, project)
    client = auth_client(user)

    created = client.post(
        "/api/eval-sets/",
        {"name": "Replies", "project": str(project.id), "criteria": [TONE, LENGTH]},
        format="json",
    )

    assert created.status_code == 201, created.data
    eval_set = EvalSet.objects.get(id=created.data["id"])
    assert not EvalMatrix.objects.filter(project=project).exists()
    # Python criteria drop judge-only fields.
    assert eval_set.matrix_snapshot() == [TONE, {k: v for k, v in LENGTH.items() if k != "output"}]
    frozen = EvalMatrix.from_snapshot(eval_set.matrix_snapshot()[0])
    assert frozen.judge_options == TONE["options"]

    duplicate = {**TONE, "options": [{"label": "Yes", "score": 1}, {"label": "Yes", "score": 0}]}
    rejected = client.patch(
        f"/api/eval-sets/{eval_set.id}/", {"criteria": [duplicate]}, format="json"
    )
    assert rejected.status_code == 400
    importing = {**LENGTH, "source": "import os\ndef evaluate(span):\n    return 1.0"}
    assert (
        client.patch(
            f"/api/eval-sets/{eval_set.id}/", {"criteria": [importing]}, format="json"
        ).status_code
        == 400
    )

    check = client.post("/api/eval-sets/validate-python/", {"source": "import os"}, format="json")
    assert check.data["valid"] is False and check.data["error"]
    assert client.post(
        "/api/eval-sets/validate-python/", {"source": LENGTH["source"]}, format="json"
    ).data == {"valid": True, "error": ""}


def test_a_set_that_follows_online_rows_cannot_take_its_own_criteria():
    user, project = make_user(), make_project()
    make_member(user, project)
    client = auth_client(user)
    row = make_matrix_row(project)
    linked = client.post(
        "/api/eval-sets/",
        {"name": "Linked", "project": str(project.id), "rows": [str(row.id)]},
        format="json",
    )

    edited = client.patch(
        f"/api/eval-sets/{linked.data['id']}/", {"criteria": [TONE]}, format="json"
    )

    assert edited.status_code == 400
    assert EvalSet.objects.get(id=linked.data["id"]).criteria is None
    assert (
        client.post(
            "/api/eval-sets/",
            {"name": "Both", "project": str(project.id), "rows": [str(row.id)], "criteria": [TONE]},
            format="json",
        ).status_code
        == 400
    )


def test_a_judge_criterion_scores_with_its_own_answers(fake_llm, settings, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "criteria-test-key")
    settings.CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": "redis://localhost:6379/15",
        }
    }
    project = make_project()
    span = make_span(project, trace_id=uuid.uuid4().hex, attributes={"output": "Fine."})
    fake_llm.decide = lambda _key, question, _state: "Neutral"
    row = EvalMatrix.from_snapshot(TONE)

    metric = asyncio.run(JevEvaluator(str(project.id)).score(row, span, [span]))

    assert metric.score == pytest.approx(0.6)
    assert metric.verdict == "Neutral"
    assert set(fake_llm.decisions[-1]["questions"]["meets"]["criteria"]) == {
        "Polite",
        "Neutral",
        "Rude",
    }


def test_pinned_rubric_scores_long_evidence_with_a_measured_provider(fake_llm):
    project = make_project()
    marker = "final observed event"
    span = make_span(
        project,
        trace_id=uuid.uuid4().hex,
        attributes={"input": "observed " * 5000 + marker, "output": "Fine."},
    )
    model = "example/rubric"
    fake_llm.extra_models.append(model)

    def grade(request):
        assert marker in json.dumps(request.messages)
        return {
            "content": json.dumps({"answers": {"meets": {"choice": "Neutral"}}}),
            "response_model": model,
        }

    fake_llm.on(lambda request: request.schema_name == "QuestionResolution", grade)
    evaluator = JevEvaluator(str(project.pk), {"rubric_model": model})
    metric = asyncio.run(evaluator.score(EvalMatrix.from_snapshot(TONE), span, [span]))
    assert metric.score == 0.6
    assert metric.grader == {
        "method": "categorical_rubric",
        "requested_model": model,
        "served_model": model,
        "option_values": {item["label"]: item["score"] for item in TONE["options"]},
    }


def test_tool_grade_uses_declared_schema_and_preserves_malformed_arguments():
    project = make_project()
    judge = JevEvaluator(str(project.pk))
    schema = {
        "name": "lookup",
        "parameters": {
            "type": "object",
            "required": ["key"],
            "properties": {"key": {"type": "integer"}},
        },
    }

    def grade(args):
        span = make_span(
            project,
            trace_id=uuid.uuid4().hex,
            attributes={
                "output": json.dumps(
                    {
                        "content": "Checking",
                        "tool_calls": [{"function": {"name": "lookup", "arguments": args}}],
                    }
                ),
                "overmind.declared_tools": json.dumps([schema]),
            },
        )
        return judge.evidence(span, "Call lookup")["output"]

    assert grade('{"key":2}') == grade({"key": 2})
    assert grade({"key": 2})["tool_calls"][0]["valid"] is True
    assert grade('{"key":"2"}')["tool_calls"][0]["valid"] is False
    assert grade("broken")["tool_calls"][0]["valid"] is False
    assert grade({})["content"] == "Checking"


def test_judge_abstains_when_decisive_evidence_would_have_to_be_dropped(fake_llm):
    project = make_project()
    judge = JevEvaluator(str(project.pk))
    state = {"input": "a" * 16000 + " DECISIVE FACT " + "b" * 16000, "output": "Yes"}
    metric = asyncio.run(judge.judge(state, "Answer the question"))
    assert metric.score is None and metric.verdict == "abstain"
    assert not fake_llm.decisions


def test_grade_validity_distinguishes_raw_binary_verdicts_and_weighted_means():
    rubric = {"option_values": {"yes": 1, "no": 0}, "method": "categorical_rubric"}
    assert grade_validity({"score": 0.4, "verdict": "yes", "grader": rubric}) == "invalid"
    assert grade_validity({"score": 0.0, "verdict": "no", "grader": rubric}) == "verified"
    weighted = {
        **rubric,
        "method": "probability_weighted_options",
        "probabilities": {"yes": 0.4, "no": 0.6},
    }
    assert grade_validity({"score": 0.4, "verdict": "no", "grader": weighted}) == "verified"
    assert grade_validity({"score": 0.8, "verdict": "yes", "grader": weighted}) == "invalid"
    assert grade_validity({"score": 0.4}) == "unknown"
