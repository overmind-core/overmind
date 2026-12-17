"""A run scores with the judges and intent pinned when it was created, also after a relaunch."""

import pytest
from conftest import frozen_dataset
from factories import make_capability, make_matrix_row

from collector import make_project
from overbae.innermind import generation, runs
from overbae.models import BillingTelemetry, EvalRun

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("metrics-math")]


def test_relaunched_run_scores_with_the_judges_and_intent_it_was_created_with(scripted, settings):
    project = make_project()
    capability = make_capability(project, description="Answer billing questions.")
    dataset = frozen_dataset(
        project, [{"input": "q", "expected_output": "a"}], capability=capability
    )
    run = runs.create_run(
        project=project,
        name="pinned",
        cell=dataset.active_cell,
        mode=EvalRun.Mode.RECORDED,
        matrix=[make_matrix_row(project).snapshot()],
        judge_model="claude-haiku-4-5",
    )
    # A registry change after creation: the run keeps the models it pinned.
    EvalRun.objects.filter(pk=run.pk).update(
        judge_context={**run.judge_context, "decision_model": "typesafe/jev-1.14"},
        status=EvalRun.Status.COMPLETED,
    )
    capability.description = "Something else entirely."
    capability.save()
    settings.OTEL_URL = "http://collector.test"
    collector = scripted(settings.OTEL_URL)
    tone = {"name": "Tone", "type": "llm", "score": 0.0, "verdict": "no", "reason": "Rude."}
    charge = {"generationId": "gen-1", "model": "typesafe/jev-1.14", "usd": 0.01}
    collector.reply(json_body={"score": 0.0, "criteria": [tone], "charges": [charge]})

    assert runs.relaunch(run)
    assert runs.start(run.pk) == "score"
    published = []
    generation.dispatch(lambda *_: None, lambda run_id, token: published.append(token))
    assert runs.score(run.pk, published[-1])

    (call,) = collector.calls
    assert call.path == "/api.v1.EvalService/ScoreOutput"
    assert call.json["decisionModel"] == "typesafe/jev-1.14"
    assert "haiku" in call.json["explanationModels"][0]
    assert call.json["intent"] == "Answer billing questions."
    # The recorded answer is the row's reference, so it is not judged against itself.
    assert (call.json["output"], call.json["expected"]) == ("a", "")
    assert run.scores.get().metrics["Tone"]["reason"] == "Rude."
    charged = BillingTelemetry.objects.get(provider_ref="gen-1")
    assert (charged.cause_kind, charged.cause_id) == ("eval_run", str(run.pk))
