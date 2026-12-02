"""Your system: the user's own application answers a stage's rows where it runs, and
``overmind run`` sends the outputs back with the code identity that made them."""

import json
import uuid

from django.db import transaction

from overbae.core.errors import InputValidationError
from overbae.innermind import generation
from overbae.models import Cell, Dataset, DatasetPipelineRun, ExperimentStep
from overbae.services.datasets import partition_plans, store, workbench
from overbae.services.datasets.lifecycle import DatasetError
from overbae.services.datasets.rows import frame_path
from overbae.services.experiments import records, runs, stages

DEFAULT_ROWS = 200
REPOSITORY_FIELDS = ("remote", "commit", "dirty")


NOT_WAITING = "This stage is not waiting for outputs of your system."


def _stage(step: ExperimentStep) -> tuple[dict, Cell]:
    """The Your system stage and the version it sends. No agent and no client reads a
    final holdout's rows."""
    node = next((n for n in step.run.revision.document["nodes"] if n["id"] == step.node), None)
    if node is None or node["kind"] != "system":
        raise InputValidationError(NOT_WAITING)
    value = step.inputs.get("data") or {}
    value = value[0] if isinstance(value, list) else value
    cell = Cell.objects.select_related("dataset").filter(pk=value.get("cell")).first()
    if cell is None:
        raise InputValidationError("The stage's input version no longer exists.")
    partition_plans.refuse_sealed([cell])
    return node, cell


def _waiting(step: ExperimentStep) -> bool:
    return step.state == ExperimentStep.State.RUNNING and any(
        receipt.get("kind") == stages.SYSTEM_OUTPUTS for receipt in step.receipts
    )


def rows(step: ExperimentStep) -> dict:
    """The rows your system answers: each one whole, with ``source_row`` naming it."""
    node, cell = _stage(step)
    if not _waiting(step):
        raise InputValidationError(NOT_WAITING)
    return _rows(node, cell)


def _rows(node: dict, cell: Cell) -> dict:
    limit = int(node["settings"].get("max_items") or DEFAULT_ROWS)
    found = []
    for index, record in enumerate(store.iter_rows(frame_path(cell))):
        if index >= limit:
            break
        found.append({**record, "source_row": index})
    return {"label": node["settings"].get("label") or "", "rows": found}


def _outputs_dataset(step: ExperimentStep, cell: Cell, label: str, user) -> Dataset:
    """The stage's own dataset: the outputs are a new dataset, and the input's active
    version stays as it was."""
    source = cell.dataset
    found, _ = Dataset.objects.get_or_create(
        pk=uuid.uuid5(step.pk, "outputs"),
        defaults={
            "project_id": source.project_id,
            "name": f"{label} outputs"[:255],
            "intent": source.intent,
            "train_format": source.train_format,
            "capability_id": source.capability_id,
            "state": Dataset.State.IDLE,
            "created_by": user,
        },
    )
    return found


def send(step: ExperimentStep, user, outputs: list[dict], repository: dict) -> str:
    """Import each row with your system's ``output`` into the stage's own dataset; the
    stage then waits on that import. The same outputs again return the same import, also
    once the stage has moved on."""
    node, cell = _stage(step)
    label = node["settings"].get("label") or "Your system"
    target = _outputs_dataset(step, cell, label, user)
    key = f"system:{step.pk}"
    if (
        not _waiting(step)
        and not DatasetPipelineRun.objects.filter(dataset=target, request_key=key).exists()
    ):
        raise InputValidationError(NOT_WAITING)
    asked = {row["source_row"]: row for row in _rows(node, cell)["rows"]}
    answered = {}
    for item in outputs:
        index = item.get("source_row")
        if index not in asked or index in answered or "output" not in item:
            raise InputValidationError(
                "Each output names one source_row of the stage's rows and carries output."
            )
        answered[index] = {**asked[index], generation.SYSTEM_OUTPUT: item["output"]}
    if not answered:
        raise InputValidationError("Send at least one output.")
    identity = {field: repository.get(field) for field in REPOSITORY_FIELDS if field in repository}
    try:
        run = workbench.submit(
            target,
            user,
            source_cell=cell.pk,
            source_fingerprint=cell.fingerprint,
            request_key=key,
            imported_rows=[answered[index] for index in sorted(answered)],
            name=f"{label} outputs"[:255],
            provenance=json.dumps(
                {"experiment_step": str(step.pk), "system": label, "repository": identity}
            ),
        )
    except DatasetError as exc:
        raise InputValidationError(exc.detail) from None
    with transaction.atomic():
        held = ExperimentStep.objects.select_for_update().get(pk=step.pk)
        if any(r.get("kind") == stages.SYSTEM_OUTPUTS for r in held.receipts):
            held.receipts = [{"kind": "dataset_pipeline", "id": str(run.pk)}]
            held.save(update_fields=["receipts"])
    records.changed(step.run.experiment_id, "experiment")
    runs.wake(step.run)
    return str(run.pk)
