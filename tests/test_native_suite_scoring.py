import json

import pytest
from factories import make_member, make_user
from test_experiment_assets import suite
from test_native_evaluation_plan import setup_plan
from test_native_evaluation_recovery import answer, retry_due
from test_native_evaluation_recovery import evaluation as evaluation
from test_research_team import assignment, invoke

from overbae.core.errors import InputValidationError
from overbae.innermind import runs
from overbae.models import PredictionEvaluation, PredictionSet
from overbae.services import (
    experiment_execution,
    experiment_predictions,
    experiment_scoring,
    native_evaluation,
    research,
    research_acceptance,
    research_science,
)

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("state-machines")]


def test_native_provider_normalization_keeps_both_digests_and_final_provenance(decisions):
    decisions.answer = lambda request, trained: [1e-14, 1 - 1e-14]
    plan = setup_plan(pinned_runtime=decisions.release)
    plan.job.status = "succeeded"
    plan.job.result = {"model": "modal/suite-checkpoint/final"}
    plan.job.save()
    for _ in range(30):
        native_evaluation.advance(plan.pk)
        plan.refresh_from_db()
        if plan.state in {"completed", "failed"}:
            break
    assert plan.state == "completed", (plan.error, plan.calls)
    snapshot = native_evaluation.prediction_snapshot(plan, "candidate")
    assert (
        snapshot["origin"]["predictions_sha256"]
        != snapshot["origin"]["receipt"]["predictions_sha256"]
    )
    user = make_user()
    make_member(user, plan.project)
    work, lead = assignment(
        project=plan.project, user=user, context_roots=[f"cell:{plan.final_cell_id}"]
    )
    frozen, _, _ = suite(work)
    node = {
        "operation": {
            "tool": "score",
            "arguments": {
                "operation": "native",
                "participant": "candidate",
            },
        },
    }
    inputs = {"scores": {"evaluation": str(plan.pk)}, "suite": {"asset": str(frozen.pk)}}
    payload = experiment_execution.arguments(node, inputs)
    action = invoke(lead, "score", payload)
    for field in ("evaluation", "suite"):
        conflict = {"operation": {"tool": "score", "arguments": {**payload, field: str(work.pk)}}}
        with pytest.raises(InputValidationError):
            experiment_execution.arguments(conflict, inputs)
    with pytest.raises(InputValidationError):
        experiment_execution.arguments(node, {"suite": inputs["suite"]})
    assert action.result["phase"] == "final"
    assert runs.start(action.result["id"]) == "score"
    assert runs.score(action.result["id"], runs.hand_to_scoring(action.result["id"]))
    action.refresh_from_db()
    observation = experiment_execution.observe(action)
    assert "scores" in observation["outputs"], (action.state, action.result, observation)
    assert observation["outputs"]["scores"]["phase"] == "final"
    facts = research_acceptance.facts(work)
    score = next(item for item in facts["scores"] if item["id"] == action.result["id"])
    assert score["suite_definition"]["definition"]["eval_set"] == frozen.definition["eval_set"]
    assert score["report"]["score"] == 1.0
    assert score["report"]["scored"] == plan.final_cell.rows
    assert score["native_source"]["participant"]["key"] == "candidate"
    assert score["phase"] == "final"
    answer = research_acceptance.answer_evidence(lead, {"started_at": work.created_at}, [])
    assert answer["scores"] == facts["scores"]
    other = research.create(
        plan.project,
        user=user,
        request_key="unrelated-score-owner",
        objective="Inspect unrelated project records",
        task={"deliverable": "Answer"},
        context_roots=[],
        budget={},
    )
    assert research_acceptance.facts(other)["scores"] == []
    with pytest.raises(InputValidationError):
        research_science.development_evidence(work, f"action:{action.pk}")
    provider_file = native_evaluation.directory(plan, "final") / "candidate-provider.jsonl"
    provider_file.write_bytes(provider_file.read_bytes() + b"\n")
    with pytest.raises(InputValidationError):
        native_evaluation.prediction_snapshot(plan, "candidate")


@pytest.mark.parametrize("missing", [False, True])
def test_named_suite_scores_retained_native_outputs_without_new_inference(
    evaluation, scripted, missing
):
    plan = evaluation
    provider = scripted("https://openrouter.ai/api/v1/systemone")
    if missing:
        provider.reply(429)
        for _ in range(3):
            native_evaluation.advance(plan.pk, stage="final_external")
            retry_due(plan)
    else:
        provider.reply(json_body=answer())
        native_evaluation.advance(plan.pk, stage="final_external")
    native_evaluation.advance(plan.pk, stage="score")
    plan.refresh_from_db()
    assert plan.state == "completed", plan.error
    calls = len(provider.calls)
    user = make_user()
    make_member(user, plan.project)
    work, _ = assignment(
        project=plan.project, user=user, context_roots=[f"cell:{plan.final_cell_id}"]
    )
    first, _, metric = suite(
        work,
        source='def evaluate(span):\n    p = json.loads(span.output)["probabilities"]\n    return p[0] > p[1]\n',
        key="benchmark-a",
    )
    metric.name = "Benchmark A decision criterion"
    metric.save(update_fields=["name"])
    second, _, _ = suite(work, source="def evaluate(span):\n    return 0.0\n", key="benchmark-b")
    result = experiment_scoring.score_native(work, plan.pk, "external", first.pk, "native-score")
    assert (
        experiment_scoring.score_native(work, plan.pk, "external", first.pk, "native-score").pk
        == result.pk
    )
    with pytest.raises(InputValidationError):
        experiment_scoring.score_native(work, plan.pk, "external", second.pk, "native-score")
    with pytest.raises(InputValidationError):
        experiment_scoring.score_native(work, plan.pk, "invented", first.pk, "unknown-arm")
    assert PredictionSet.objects.filter(assignment=work).count() == 1
    assert not PredictionEvaluation.objects.filter(suite=second).exists()
    assert runs.start(result.run_id) == "score"
    assert runs.score(result.run_id, runs.hand_to_scoring(result.run_id))
    result.run.refresh_from_db()
    report = experiment_scoring.describe(result)
    assert report["native_source"]["evaluation"] == str(plan.pk)
    assert report["native_source"]["participant"]["key"] == "external"
    assert report["accepted"] is not missing, json.dumps(report)
    if not missing:
        assert report["report"]["score"] == 1.0
    assert len(provider.calls) == calls
    assert result.prediction_set.rows.count() == 2
    assert result.prediction_set.rows.filter(state="failed").count() == (2 if missing else 0)
    with pytest.raises(InputValidationError):
        experiment_predictions.create(
            work, result.prediction_set.candidate_id, plan.final_cell_id, "rerun-native"
        )
    other, _ = assignment()
    with pytest.raises(InputValidationError):
        experiment_scoring.score_native(other, plan.pk, "external", first.pk, "foreign")
    path = native_evaluation.directory(plan, "final") / "external.jsonl"
    path.write_bytes(path.read_bytes() + b"\n")
    with pytest.raises(InputValidationError):
        experiment_scoring.score_native(work, plan.pk, "external", first.pk, "corrupted")
