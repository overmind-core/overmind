"""An offline benchmark carries its own criteria: runs freeze them, live scoring never sees
them, and a judge criterion scores with its own answers."""

from __future__ import annotations

import asyncio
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
