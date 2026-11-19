from django.db import transaction

from overbae.core.errors import InputValidationError
from overbae.innermind import runs
from overbae.models import EvalRun, PredictionEvaluation
from overbae.services import context_graph, experiment_assets, experiment_predictions
from overbae.services.datasets import rows


def describe(evaluation):
    run = evaluation.run
    summary = {**(run.summary or {})}
    threshold = evaluation.suite.definition["minimum_score"]
    trusted = summary.get("trust", {}).get("trusted", False)
    summary["completion"] = {
        "status": "complete" if run.status == "completed" and trusted else "incomplete"
    }
    accepted = (
        run.status == "completed"
        and trusted
        and (
            threshold is None or summary.get("score") is not None and summary["score"] >= threshold
        )
    )
    return {
        "id": str(run.pk),
        "state": run.status,
        "error": run.error,
        "suite": str(evaluation.suite_id),
        "prediction_set": str(evaluation.prediction_set_id),
        "fingerprint": evaluation.fingerprint,
        "report": summary,
        "accepted": accepted,
    }


def get(project, identifier):
    found = (
        PredictionEvaluation.objects.select_related(
            "run", "suite", "prediction_set__candidate", "prediction_set__cell"
        )
        .filter(run_id=identifier, run__project=project)
        .first()
    )
    if found is None:
        raise InputValidationError("Select an evaluation of retained predictions in this project")
    return found


@transaction.atomic
def create(assignment, prediction_set, suite_id, request_key):
    assignment.refresh_from_db()
    if not experiment_predictions.authorized(assignment):
        raise InputValidationError("This assignment no longer has scoring authority")
    predictions = experiment_predictions.get(assignment.project, prediction_set)
    suite = experiment_assets.get(assignment.project, suite_id, "suite")
    type(predictions).objects.select_for_update().get(pk=predictions.pk)
    identity = context_graph.fingerprint(
        {"predictions": predictions.fingerprint, "suite": suite.fingerprint}
    )
    existing = (
        PredictionEvaluation.objects.filter(prediction_set=predictions, request_key=request_key)
        .select_related("run", "suite")
        .first()
    )
    if existing:
        if existing.suite_id != suite.pk or existing.assignment_id != assignment.pk:
            raise InputValidationError("This request key identifies another benchmark evaluation")
        return existing
    if predictions.state not in {"completed", "failed"}:
        raise InputValidationError("Wait for prediction attempts to settle before scoring")
    if suite.definition["runtime"] != experiment_assets.scoring_identity():
        raise InputValidationError(
            "The pinned scoring implementation is unavailable; publish a new suite revision"
        )
    rows.verify(predictions.cell)
    for row in predictions.rows.iterator():
        experiment_assets.check_schema(
            suite.definition["input_schema"], row.input["value"], validate=True
        )
        if row.state == "completed":
            experiment_assets.check_schema(
                suite.definition["output_schema"], row.output, validate=True
            )
    capability = predictions.cell.dataset.capability
    context = {
        "capability": str(capability.pk) if capability else None,
        "fallback_intent": capability.description if capability else "",
        "suite": str(suite.pk),
        "runtime": suite.definition["runtime"],
        "decision_model": suite.definition["decision_model"],
        "explanation_models": suite.definition["explanation_models"],
    }
    run = runs.create_run(
        cell=predictions.cell,
        mode=EvalRun.Mode.PROVIDED,
        matrix=suite.definition["matrix"],
        name=suite.name,
        judge_model=suite.definition["judge_model"],
        triggered_by=assignment.created_by,
        evaluation_context=context,
        model_name=predictions.candidate.name,
    )
    runs.provide_outputs(
        run,
        {
            row.index: (row.output if row.state == "completed" else None, "")
            for row in predictions.rows.all()
        },
    )
    evaluation = PredictionEvaluation.objects.create(
        assignment=assignment,
        prediction_set=predictions,
        suite=suite,
        run=run,
        request_key=request_key,
        fingerprint=context_graph.fingerprint(
            {
                "protocol": identity,
                "context": context,
                "rows": list(
                    predictions.rows.order_by("index").values(
                        "index", "input_digest", "state", "output", "error"
                    )
                ),
            }
        ),
    )
    runs.launch(run)
    return evaluation


def reconcile(assignment):
    from overbae.tasks.innermind import hand_to_scoring  # Tasks call scoring services.

    for evaluation in PredictionEvaluation.objects.filter(
        assignment=assignment, run__status__in=["pending", "running"]
    ).select_related("run"):
        if not experiment_predictions.authorized(assignment):
            runs.cancel(evaluation.run)
            continue
        if evaluation.run.status == "pending":
            runs.start(evaluation.run_id)
        hand_to_scoring(str(evaluation.run_id))


def observations(assignment):
    return [
        describe(item)
        for item in PredictionEvaluation.objects.filter(assignment=assignment)
        .select_related("run", "suite")
        .order_by("pk")
    ]
