"""Pick a readable version and freeze it; quality findings do not prevent use."""

from __future__ import annotations

import logging
from collections import Counter
from typing import Any

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from modal_shared.decisions import decision_line
from overbae.core.errors import DatasetError
from overbae.models import Cell, DataPartitionMember, Dataset, DatasetPipelineRun
from overbae.services.datasets import contract, rows, store

logger = logging.getLogger(__name__)


def check(
    dataset: Dataset, consumer: str, *, cell: Cell | None = None, verify: bool = True
) -> Cell:
    if cell is not None and cell.dataset_id != dataset.id:
        raise DatasetError("That version belongs to another dataset.", code="cell_mismatch")
    if cell is None:
        cell = dataset.active_cell
    else:
        cell.refresh_from_db()
    if cell is None:
        if dataset.state == Dataset.State.ERROR:
            raise DatasetError(
                f"The last run of {dataset.name} failed. Run it again in the data workshop.",
                code="run_failed",
            )
        if dataset.state == Dataset.State.RUNNING:
            raise DatasetError(f"{dataset.name} is running. Wait for it to finish.", code="running")
        raise DatasetError(f"{dataset.name} has no version that ran.", code="no_version")
    intent = {"development": "train", "recorded_eval": "eval"}.get(consumer, consumer)
    if consumer in {"train", "development"}:
        require_training_partition(cell, development=consumer == "development")
    ok, reason = cell.fits(intent)
    try:
        if consumer == "criteria_eval" and cell.ran:
            reason = contract.criteria_evaluation_error(rows.iter_rows(cell))
            ok = not reason
        elif not ok and consumer == "recorded_eval" and cell.ran:
            reason = contract.recorded_evaluation_error(rows.iter_rows(cell))
            ok = not reason
        if ok and verify:
            rows.verify(cell)
    except (ValueError, rows.RowStoreError) as exc:
        logger.exception("Could not verify dataset cell %s", cell.pk)
        raise DatasetError(
            f"{dataset.name}: this version is unreadable or has changed. Run it again in the data workshop.",
            code="workshop_validation",
        ) from exc
    if not ok:
        raise DatasetError(f"{dataset.name} · {label(dataset, cell)}: {reason}", code="contract")
    return cell


def partition_versions(cell):
    return (
        Cell.objects.filter(
            dataset__project_id=cell.dataset.project_id, fingerprint=cell.fingerprint
        )
        if cell.fingerprint
        else Cell.objects.filter(pk=cell.pk)
    )


def train_instead(cell):
    member = (
        training_members(cell)
        .exclude(cell_id=cell.pk)
        .select_related("cell")
        .order_by("plan_id")
        .first()
    )
    return None if member is None else member.cell


def held_out_message(cell):
    message = "Select the training partition. This version includes reserved evaluation data."
    target = train_instead(cell)
    if target is None:
        return message
    return f"{message} Train on cell {target.pk} fingerprint {target.fingerprint}."


def training_members(cell):
    versions = partition_versions(cell)
    return DataPartitionMember.objects.filter(
        Q(plan__source_cell__in=versions) | Q(plan__members__cell__in=versions),
        plan__project_id=cell.dataset.project_id,
        plan__state="completed",
        role="train",
    ).distinct()


def require_training_partition(cell, *, development=False):
    project = cell.dataset.project_id
    pending = {cell.pk}
    checked = set()
    permitted = ("train", "development") if development else ("train",)
    reserved = DataPartitionMember.objects.filter(plan__project_id=project).exclude(
        role__in=permitted
    )
    publications = DatasetPipelineRun.objects.filter(
        dataset__project_id=project, state="completed", mode="publish"
    )
    while pending:
        # Relanding identical bytes or transforming a reserved version preserves its restriction.
        same_bytes = (
            Cell.objects.filter(pk__in=pending).exclude(fingerprint="").values("fingerprint")
        )
        versions = (
            set(
                Cell.objects.filter(
                    Q(pk__in=pending) | Q(fingerprint__in=same_bytes), dataset__project_id=project
                ).values_list("pk", flat=True)
            )
            - checked
        )
        if reserved.filter(Q(cell_id__in=versions) | Q(plan__source_cell_id__in=versions)).exists():
            raise DatasetError(held_out_message(cell), code="held_out")
        checked.update(versions)
        pending = {
            pk
            for inputs in publications.filter(output_id__in=versions).values_list(
                "source_id", "artifact_id"
            )
            for pk in inputs
            if pk and pk not in checked
        }


def decision_supervision(cell):
    if "decision" not in {column["name"] for column in cell.columns}:
        return None
    counts = Counter()
    missing = invalid = soft = means = source_claims = 0
    semantics = Counter()
    for row in store.iter_rows(rows.frame_path(cell), columns=["decision"]):
        decision = row.get("decision")
        if not isinstance(decision, dict) or not {
            "target_mean",
            "target_probabilities",
        }.intersection(decision):
            missing += 1
            continue
        try:
            decision_line({"decision": decision})
        except (ValueError, TypeError):
            invalid += 1
            continue
        semantics[decision.get("target_semantics") or "unspecified"] += 1
        source_claims += bool(decision.get("target_provenance"))
        if "target_mean" in decision:
            means += 1
            continue
        options = decision.get("options")
        probabilities = decision.get("target_probabilities")
        if (
            not isinstance(options, list)
            or not isinstance(probabilities, list)
            or len(options) != len(probabilities)
            or not options
        ):
            missing += 1
            continue
        if probabilities.count(1) != 1 or any(value not in (0, 1) for value in probabilities):
            soft += 1
            continue
        label = options[probabilities.index(1)]
        if isinstance(label, str):
            counts[label] += 1
        else:
            missing += 1
    total = counts.total()
    common = counts.most_common(20)
    return {
        "hard_labels": total,
        "label_counts": dict(common),
        "other_labels": total - sum(n for _, n in common),
        "soft_targets": soft,
        "ordinal_means": means,
        "invalid_targets": invalid,
        "target_semantics": dict(semantics),
        "missing_targets": missing,
        "rows_declaring_target_provenance": source_claims,
        "majority_baseline_on_hard_labels": common[0][1] / total if total else None,
        "basis": "Observed labels in this version. Declared target provenance requires independent source verification.",
    }


def generation_readiness(cell):
    ok, reason = cell.fits("eval")
    if ok:
        reason = contract.evaluation_generation_error(cell.intent_report or {})
    if not ok or reason:
        return {"ok": False, "reason": reason}
    return {"ok": True, "evaluate": {"cell": str(cell.pk), "grading_reference": "expected_output"}}


def rubric_readiness(cell):
    try:
        check(cell.dataset, "criteria_eval", cell=cell)
    except DatasetError as exc:
        return {"ok": False, "reason": str(exc)}
    return {
        "ok": True,
        "evaluate": {
            "cell": str(cell.pk),
            "grading_reference": "criteria_only",
            "generation_strategy": "single_completion",
        },
        "requires": ["name", "models", "eval_set", "max_items"],
    }


@transaction.atomic
def use(dataset: Dataset, consumer: str, *, cell: Cell | None = None, verify: bool = True) -> Cell:
    """``check``, then set ``used_at`` the first time, which freezes the cell
    and every cell it reads and starts a new major version."""
    # Share generation's lock so a consumed version cannot change between batches.
    dataset = (
        Dataset.objects.select_for_update(of=("self",))
        .select_related("capability")
        .get(pk=dataset.pk)
    )
    cell = check(dataset, consumer, cell=cell, verify=verify)
    freeze(cell)
    return cell


def freeze(*cells: Cell | None) -> None:
    for cell in cells:
        if cell is not None and cell.used_at is None:
            Cell.objects.filter(pk=cell.pk, used_at__isnull=True).update(used_at=timezone.now())
            cell.refresh_from_db()


def label(dataset: Dataset, cell: Cell) -> str:
    return dataset.versions().get(cell.id, cell.title)


def describe(cell: Cell | None, *, chain: list[Cell] | None = None) -> dict[str, Any] | None:
    if cell is None:
        return None
    return {
        "id": str(cell.id),
        "version": cell.dataset.versions(chain=chain).get(cell.id, ""),
        "title": cell.title,
        "rows": cell.rows,
        "fingerprint": cell.fingerprint,
        "dataset_id": str(cell.dataset_id),
    }


def check_held_out(train: Cell, final: Cell) -> None:
    """A model's final evaluation says nothing once it has trained on the rows it is
    evaluated on. Rows match on their content and on every row they were derived from."""
    overlap = rows.contamination(train, final)["overlap_count"]
    if overlap:
        raise DatasetError(
            f"{overlap} of {train.rows} rows of {train.dataset.name} are also in "
            f"{final.dataset.name}, the data held out for final evaluation.",
            code="held_out",
        )
