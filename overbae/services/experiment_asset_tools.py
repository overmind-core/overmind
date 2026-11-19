from overbae.core.errors import InputValidationError
from overbae.innermind import runs
from overbae.models import ExperimentAsset
from overbae.services import (
    experiment_assets,
    experiment_components,
    experiment_predictions,
    experiment_scoring,
)


def invoke(action, request):
    assignment = action.agent.assignment
    project = assignment.project
    key = f"research:{action.pk}"
    if action.tool == "asset":
        if request.operation == "publish":
            return experiment_assets.describe(
                experiment_assets.publish(
                    project,
                    assignment.created_by,
                    kind=request.kind,
                    name=request.name,
                    specification=request.definition,
                    parent=request.parent,
                    request_key=key,
                )
            )
        if request.operation == "inspect":
            return experiment_assets.describe(
                experiment_assets.get(project, request.asset, request.kind)
            )
        assets = ExperimentAsset.objects.filter(project=project)
        if request.kind:
            assets = assets.filter(kind=request.kind)
        page = list(
            assets.order_by("-created_at", "-pk")[
                request.offset : request.offset + request.limit + 1
            ]
        )
        return {
            "assets": [
                {"id": str(a.pk), "name": a.name, "kind": a.kind, "fingerprint": a.fingerprint}
                for a in page[: request.limit]
            ],
            "next_offset": request.offset + request.limit if len(page) > request.limit else None,
        }
    if action.tool == "component":
        return experiment_components.invoke(action, request)
    if action.tool == "prediction":
        if request.operation == "run":
            if request.candidate is None or request.cell is None:
                raise InputValidationError("Connect a candidate and exact data version")
            return experiment_predictions.describe(
                experiment_predictions.create(assignment, request.candidate, request.cell, key)
            )
        predictions = experiment_predictions.get(project, request.prediction_set)
        if request.operation != "inspect" and predictions.assignment_id != assignment.pk:
            raise InputValidationError("Only the owning assignment controls prediction execution")
        if request.operation == "resume":
            return experiment_predictions.resume(predictions)
        if request.operation == "cancel":
            return experiment_predictions.cancel(predictions)
        return experiment_predictions.describe(predictions)
    if request.operation == "run":
        if request.prediction_set is None or request.suite is None:
            raise InputValidationError("Connect retained predictions and a benchmark suite")
        return experiment_scoring.describe(
            experiment_scoring.create(assignment, request.prediction_set, request.suite, key)
        )
    evaluation = experiment_scoring.get(project, request.evaluation)
    if request.operation == "cancel":
        if evaluation.assignment_id != assignment.pk:
            raise InputValidationError("Only the owning assignment controls scoring")
        runs.cancel(evaluation.run)
        evaluation.run.refresh_from_db()
    return experiment_scoring.describe(evaluation)
