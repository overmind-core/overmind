"""Neutral fine-tuning orchestration used by MCP."""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

from django.db import transaction

from overbae.api.serializers import FinetuningJobSerializer
from overbae.models import Capability, Dataset, EvalSet, FinetuningJob
from overbae.services import training_plans


class FineTuneDispatchError(RuntimeError):
    """Raised when the job row exists but its worker could not be queued."""


def launch_finetune(
    *,
    user,
    admit_new_training: Callable[[], None],
    request_key=None,
    accepted_findings=None,
    training_plan=None,
    stage="exploratory",
    project,
    dataset: Dataset,
    capability: Capability | None,
    eval_dataset: Dataset,
    eval_set: EvalSet,
    base_model: str,
    hyperparameters: dict[str, Any],
    name: str,
    use_case: str,
    validation_enabled: bool,
    validation_split_ratio: float,
    validation_dataset: Dataset | None,
    split_method: str,
    group_id: str,
    cell=None,
    validation_cell=None,
    eval_cell=None,
    eval_incumbent_before: bool | None = None,
    eval_incumbent_after: bool = False,
    eval_model_before: bool | None = None,
    eval_model_after: bool = True,
    baseline_model: str | None = None,
    eval_judge_model: str = "",
    decision_job: bool = False,
) -> FinetuningJob:
    payload: dict[str, Any] = {
        "request_key": request_key,
        "accepted_findings": accepted_findings or [],
        "project": str(project.id),
        "dataset": str(dataset.id),
        "capability": str(capability.id) if capability else None,
        "eval_dataset": str(eval_dataset.id) if eval_dataset else None,
        "eval_set": str(eval_set.id) if eval_set else None,
        "eval_judge_model": eval_judge_model,
        "base_model": base_model,
        "name": name,
        "use_case": use_case,
        "hyperparameters": hyperparameters,
        "group_id": group_id,
        "validation_enabled": validation_enabled,
        "validation_split_ratio": validation_split_ratio,
        "split_method": split_method,
        "eval_incumbent_after": eval_incumbent_after,
        "eval_model_after": eval_model_after,
    }
    if eval_incumbent_before is not None:
        payload["eval_incumbent_before"] = eval_incumbent_before
    if baseline_model is not None:
        payload["baseline_model"] = baseline_model
    if eval_model_before is not None:
        payload["eval_model_before"] = eval_model_before
    if cell is not None:
        payload["cell"] = str(cell.id)
    if eval_cell is not None:
        payload["eval_cell"] = str(eval_cell.id)
    if validation_dataset is not None:
        payload["validation_dataset"] = str(validation_dataset.id)
    if validation_cell is not None:
        payload["validation_cell"] = str(validation_cell.id)

    binding = training_plans.bind_recipe(
        project,
        training_plan,
        stage,
        {
            "cell": str(cell.pk) if cell else None,
            "development_cell": str(validation_cell.pk)
            if validation_enabled and validation_cell
            else None,
            "base_model": base_model,
            "hyperparameters": hyperparameters,
        },
    )
    serializer = FinetuningJobSerializer(
        data=payload,
        context={
            "request": SimpleNamespace(user=user),
            "admit_new_training": admit_new_training,
            "create_decision_job": decision_job,
            "training_plan": binding,
        },
    )
    serializer.is_valid(raise_exception=True)
    job = serializer.save(triggered_by=user)
    if getattr(job, "launch_reused", False):
        return job

    from overbae.tasks.finetuning import run_finetuning

    def dispatch():
        try:
            result = run_finetuning.apply_async(kwargs={"job_id": str(job.id)})
        except Exception as exc:  # noqa: BLE001 — preserve the REST failure state safely
            FinetuningJob.objects.filter(pk=job.pk).update(
                status=FinetuningJob.Status.FAILED,
                error_message="Could not queue the job.",
            )
            raise FineTuneDispatchError from exc
        FinetuningJob.objects.filter(pk=job.pk).update(celery_task_id=result.id)

    transaction.on_commit(dispatch)
    job.refresh_from_db()
    return job
