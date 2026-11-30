import os
import uuid

import pytest
from asgiref.sync import async_to_sync
from rest_framework.test import APIClient

from overbae.innermind.span_processor import SpanProcessor
from overbae.models import EvalMatrix, EvalSet, Project, ProjectMembership, Span, User

pytestmark = [pytest.mark.django_db, pytest.mark.covers("data-logic")]


def test_offline_benchmark_edits_freeze_without_changing_online_rules():
    user = User.objects.create_user(email=f"criteria-{uuid.uuid4()}@test.com")
    project = Project.objects.create(name="Criteria", slug=str(uuid.uuid4()))
    ProjectMembership.objects.create(project=project, user=user)
    client = APIClient()
    client.force_authenticate(user)
    criterion = {
        "name": "Correct",
        "type": "llm",
        "source": "Is it correct?",
        "output": "yes_no",
        "options": [{"label": "Yes", "score": 1}, {"label": "No", "score": 0}],
    }
    response = client.post(
        "/api/eval-sets/",
        {"project": str(project.pk), "name": "Benchmark", "criteria": [criterion]},
        format="json",
    )
    assert response.status_code == 201, response.data
    saved = EvalSet.objects.get(pk=response.data["id"])
    frozen = saved.matrix_snapshot()
    assert EvalMatrix.objects.filter(project=project).count() == 0
    changed = {**criterion, "source": "Is the answer complete?"}
    response = client.patch(f"/api/eval-sets/{saved.pk}/", {"criteria": [changed]}, format="json")
    assert response.status_code == 200, response.data
    saved.refresh_from_db()
    assert saved.matrix_snapshot()[0]["source"] != frozen[0]["source"]
    assert EvalMatrix.from_snapshot(frozen[0]).judge_options == criterion["options"]
    response = client.patch(
        f"/api/eval-sets/{saved.pk}/",
        {
            "criteria": [
                {
                    **criterion,
                    "options": [{"label": "Yes", "score": 1}, {"label": "Yes", "score": 0}],
                }
            ]
        },
        format="json",
    )
    assert response.status_code == 400
    response = client.post(
        "/api/eval-sets/validate-python/",
        {"source": "def evaluate(span):\n    return span.output == span.expected"},
        format="json",
    )
    assert response.status_code == 200 and response.data["valid"]
    invalid = "import os\ndef evaluate(span):\n    return 1"
    response = client.post("/api/eval-sets/validate-python/", {"source": invalid}, format="json")
    assert response.status_code == 200 and not response.data["valid"]
    response = client.patch(
        f"/api/eval-sets/{saved.pk}/",
        {"criteria": [{"name": "Code", "type": "deterministic", "source": invalid}]},
        format="json",
    )
    assert response.status_code == 400
    saved.refresh_from_db()
    assert saved.matrix_snapshot() == [changed]


def test_decision_options_keep_distinct_scores_for_identical_questions(settings, fake_llm):
    settings.CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": os.environ.get("TEST_PROVIDER_REDIS_URL", "redis://localhost:6379/15"),
        }
    }
    project = Project.objects.create(name="Judge", slug=str(uuid.uuid4()))
    fake_llm.decide = lambda key, question, state: "Relevant"
    source = "Which answer best describes the response?"
    matrix = [
        EvalMatrix.from_snapshot(
            {
                "name": name,
                "type": "llm",
                "source": source,
                "options": [
                    {"label": "Relevant", "score": value},
                    {"label": "Unrelated", "score": 0},
                ],
            }
        )
        for name, value in [("Relevance", 1), ("Partial credit", 0.25)]
    ]
    span = Span(
        project=project,
        span_id="1234567890123456",
        trace_id="a" * 32,
        parent_span_id=None,
        span_type="llm_call",
        name="answer",
        attributes={"input": "Question", "output": "Answer"},
        eval_attributes={},
    )
    async_to_sync(SpanProcessor(str(project.pk)).evaluate)(span, matrix)
    assert span.eval_attributes["score"] == 0.625
