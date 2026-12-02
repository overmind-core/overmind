"""Your system: the user's own application answers a stage's rows where it runs, and
``overmind run`` sends the outputs back with the code identity that made them."""

import json

from django.db import transaction

from overbae.core.errors import InputValidationError
from overbae.innermind import generation
from overbae.models import Cell, ExperimentStep
from overbae.services.datasets import store, workbench
from overbae.services.datasets.lifecycle import DatasetError
from overbae.services.datasets.rows import frame_path
from overbae.services.experiments import records, runs, stages

DEFAULT_ROWS = 200
REPOSITORY_FIELDS = ("remote", "commit", "dirty")


def _waiting(step: ExperimentStep) -> tuple[dict, Cell]:
    """The stage and the version it sends, while it still waits for outputs."""
    node = next((n for n in step.run.revision.document["nodes"] if n["id"] == step.node), None)
    waiting = step.state == ExperimentStep.State.RUNNING and any(
        receipt.get("kind") == stages.SYSTEM_OUTPUTS for receipt in step.receipts
    )
    if node is None or node["kind"] != "system" or not waiting:
        raise InputValidationError("This stage is not waiting for outputs of your system.")
    value = step.inputs.get("data") or {}
    value = value[0] if isinstance(value, list) else value
    cell = Cell.objects.select_related("dataset").filter(pk=value.get("cell")).first()
    if cell is None:
        raise InputValidationError("The stage's input version no longer exists.")
    return node, cell


def rows(step: ExperimentStep) -> dict:
    """The rows your system answers: each one whole, with ``source_row`` naming it."""
    node, cell = _waiting(step)
    limit = int(node["settings"].get("max_items") or DEFAULT_ROWS)
    found = []
    for index, record in enumerate(store.iter_rows(frame_path(cell))):
        if index >= limit:
            break
        found.append({**record, "source_row": index})
    return {"label": node["settings"].get("label") or "", "rows": found}


def send(step: ExperimentStep, user, outputs: list[dict], repository: dict) -> str:
    """Import each row with your system's ``output`` as a version of the input's dataset;
    the stage then waits on that import. The same outputs again return the same import."""
    node, cell = _waiting(step)
    asked = {row["source_row"]: row for row in rows(step)["rows"]}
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
    identity = {key: repository.get(key) for key in REPOSITORY_FIELDS if key in repository}
    label = node["settings"].get("label") or "Your system"
    try:
        run = workbench.submit(
            cell.dataset,
            user,
            source_cell=cell.pk,
            source_fingerprint=cell.fingerprint,
            request_key=f"system:{step.pk}",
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
