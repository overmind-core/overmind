import hashlib
import json
import logging
import math

from django.db import transaction
from django.utils import timezone

from modal_shared.decisions import DECISION_OBJECTIVES
from overbae.core.errors import InputValidationError
from overbae.models import (
    Cell,
    FinetuningJob,
    NativeEvaluationPlan,
    TrainingExperiment,
)
from overbae.services.training_record import run_record
from overbae.tasks.finetuning import run_finetuning

logger = logging.getLogger(__name__)


def candidate_payload(project, variant, *, group_id=None, index=0):
    cell = (
        Cell.objects.select_related("dataset")
        .filter(pk=variant["cell"], dataset__project=project)
        .first()
    )
    development = (
        Cell.objects.select_related("dataset")
        .filter(pk=variant.get("development_cell"), dataset__project=project)
        .first()
    )
    if cell is None or (variant.get("development_cell") and development is None):
        raise InputValidationError("Select candidate data versions in this project")
    return {
        "project": str(project.pk),
        "name": variant["name"],
        "dataset": str(cell.dataset_id),
        "cell": str(cell.pk),
        "base_model": variant["base_model"],
        "hyperparameters": variant["hyperparameters"],
        "validation_enabled": development is not None,
        "validation_dataset": str(development.dataset_id) if development else None,
        "validation_cell": str(development.pk) if development else None,
        "eval_model_before": False,
        "eval_model_after": False,
        "group_id": str(group_id) if group_id else None,
        "request_key": f"experiment:{group_id}:{index}" if group_id else None,
    }


@transaction.atomic
def create(
    project,
    *,
    user,
    name,
    purpose,
    request_key,
    variants,
    evaluation=None,
    constraints=None,
    reuse_existing_predictions=False,
    training_plan=None,
    stage="exploratory",
):
    raise InputValidationError("Training experiments have been retired")


def dispatch(job):
    if job.status == "queued" and not job.celery_task_id:
        result = run_finetuning.apply_async(kwargs={"job_id": str(job.pk)})
        FinetuningJob.objects.filter(pk=job.pk).update(celery_task_id=result.id)


@transaction.atomic
def launch(experiment, *, user, quote_id=None):
    raise InputValidationError("Training experiments have been retired")


def configuration_identity(experiment):
    fields = {
        "variants": experiment.variants,
        **{
            key: experiment.protocol.get(key)
            for key in (
                "fingerprints",
                "runtime",
                "constraints",
                "source_evaluation",
                "evaluation",
                "reuse_existing_predictions",
            )
        },
        **{
            key: experiment.protocol[key]
            for key in ("training_plan", "stage")
            if key in experiment.protocol
        },
    }
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def create_profile(project, *, user, name, request_key, variant, max_steps, max_seconds):
    raise InputValidationError("Training experiments have been retired")


@transaction.atomic
def request_preparation(experiment):
    raise InputValidationError("Training experiments have been retired")


def prepare(experiment):
    raise InputValidationError("Training experiments have been retired")


def verified_output(job):
    if job.hyperparameters.get("objective") not in DECISION_OBJECTIVES:
        return True
    result = job.result or {}
    check = result.get("reload_verification") or {}
    error, tolerance = check.get("max_absolute_error"), check.get("tolerance")
    return bool(
        result.get("artifact_identity")
        and check.get("decisions", 0) > 0
        and type(error) in {int, float}
        and type(tolerance) in {int, float}
        and math.isfinite(error)
        and 0 <= error <= tolerance <= 1e-4
    )


def reconcile(experiment):
    if experiment.state not in {"launched", "training", "evaluating", "incomplete"}:
        return
    statuses = list(
        FinetuningJob.objects.filter(
            project=experiment.project, group_id=experiment.pk
        ).values_list("status", flat=True)
    )
    if len(statuses) != len(experiment.variants):
        state = "incomplete"
    elif any(s not in {"succeeded", "failed", "cancelled"} for s in statuses):
        state = "training"
    elif any(s != "succeeded" for s in statuses):
        state = "failed"
    elif any(
        not verified_output(job)
        for job in FinetuningJob.objects.filter(project=experiment.project, group_id=experiment.pk)
    ):
        state = "incomplete"
    elif experiment.evaluation_id:
        result = NativeEvaluationPlan.objects.get(
            pk=experiment.evaluation_id, project=experiment.project
        )
        state = (
            "completed"
            if result.state == "completed"
            else "failed"
            if result.state in {"failed", "submission_unknown"}
            else "evaluating"
        )
    else:
        state = "completed"
    TrainingExperiment.objects.filter(pk=experiment.pk, state=experiment.state).update(
        state=state, updated_at=timezone.now()
    )


def flatten(value, prefix=""):
    result = {}
    for key, item in value.items():
        name = f"{prefix}.{key}" if prefix else key
        if isinstance(item, dict):
            result.update(flatten(item, name))
        else:
            result[name] = item
    return result


def describe(experiment):
    experiment.refresh_from_db()
    variants = [flatten(v) for v in experiment.variants]
    fields = {key for variant in variants for key in variant} - {"name"}
    varying = sorted(
        key for key in fields if any(v.get(key) != variants[0].get(key) for v in variants[1:])
    )
    jobs = FinetuningJob.objects.filter(
        project=experiment.project, group_id=experiment.pk
    ).select_related("cell__dataset", "native_evaluation")
    return {
        "id": str(experiment.pk),
        "name": experiment.name,
        "purpose": experiment.purpose,
        "next_actions": ["get_job"],
        "state": experiment.state,
        "variants": experiment.variants,
        "protocol": experiment.protocol,
        "varying_fields": varying,
        "seed_variation": "separate_from_evaluation_group_uncertainty",
        "jobs": [run_record(job) for job in jobs],
        "evaluation": str(experiment.evaluation_id) if experiment.evaluation_id else None,
    }
