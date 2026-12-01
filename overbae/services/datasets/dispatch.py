from __future__ import annotations

import uuid

from django.db import transaction
from django.utils import timezone

from overbae.models import Dataset, DatasetImport
from overbae.services.datasets import files, imports, selection, use
from overbae.services.datasets.land import SPLIT_POSITIONS
from overbae.services.datasets.lifecycle import (
    DatasetError,
    refuse_deleted_capability,
)

_SOURCE_KEYS = ("traces", "rows", "upload_id", "uploads", "llm_calls")
_BUSY = (Dataset.State.LANDING, Dataset.State.RUNNING)


def _user_id(user) -> str | None:
    pk = getattr(user, "pk", None)
    return str(pk) if pk else None


def _check_source(source: dict, *, combine: bool = False) -> None:
    """Exactly one source. A new dataset also combines datasets, alone or beside uploads."""
    keys = {k for k in _SOURCE_KEYS if source.get(k) not in (None, "", [])}
    if source.get("datasets"):
        if not combine or keys - {"uploads"}:
            raise DatasetError(
                "Datasets combine only with uploads in a new dataset.", code="source"
            )
        return
    if len(keys) != 1:
        raise DatasetError(
            "Give exactly one source: traces, rows, upload_id, uploads or llm_calls.",
            code="source",
        )


def _pin_datasets(project, source: dict) -> dict:
    """The selected datasets as the exact versions the landing reads."""
    if not source.get("datasets"):
        return source
    found = {
        str(dataset.pk): dataset
        for dataset in Dataset.objects.select_for_update()
        .filter(pk__in=source["datasets"], project=project)
        .prefetch_related("cells")
    }
    pinned = []
    for identifier in source["datasets"]:
        dataset = found.get(str(identifier))
        if dataset is None:
            raise DatasetError("Selected dataset not found in this project.", code="source")
        cell = dataset.active_cell
        if cell is None or not cell.ran:
            raise DatasetError(
                "Selected datasets must have a readable published version.", code="source"
            )
        use.freeze(cell)
        pinned.append(
            {"dataset": str(dataset.pk), "cell": str(cell.pk), "fingerprint": cell.fingerprint}
        )
    return {**source, "datasets": pinned}


def _trace_preference(source: dict, capability_id) -> dict:
    if source.get("traces") is None or not capability_id:
        return source
    traces = source["traces"]
    if traces.get("preferred_capability_id") or (traces.get("filters") or {}).get("capability"):
        return source
    return {
        **source,
        "traces": {**source["traces"], "preferred_capability_id": str(capability_id)},
    }


def stage_dataset(
    project, user, name: str, source: dict, intent: str | None, capability, brief=""
) -> Dataset:
    refuse_deleted_capability(capability)
    dataset = Dataset.objects.create(
        project=project,
        capability=capability,
        name=(name or "").strip(),
        brief=brief.strip(),
        intent=intent or Dataset.Intent.PENDING,
        source_kind=(
            Dataset.SourceKind.LLM_CALLS
            if source.get("llm_calls") is not None
            else Dataset.SourceKind.TRACES
            if source.get("traces") is not None
            else Dataset.SourceKind.FILE
            if source
            else Dataset.SourceKind.PENDING
        ),
        state=Dataset.State.LANDING if source else Dataset.State.IDLE,
        created_by=user if getattr(user, "pk", None) else None,
    )
    dataset.refresh_from_db()
    return dataset


@transaction.atomic
def create_dataset(
    *,
    project,
    user,
    name: str,
    source: dict | None = None,
    brief: str = "",
    intent: str | None = None,
    capability=None,
    infer_capability: bool = True,
) -> Dataset:
    """Land one trace selection, row collection, upload, ordered upload collection or selection
    of uploads and datasets. A selection whose columns differ lands its other sources as
    datasets of their own, listed in ``source_spec.separate_sources``."""
    source = source or {}
    source = _trace_preference(source, getattr(capability, "pk", None))
    if not source and not brief.strip():
        raise DatasetError("Describe what you want to do or add source data.", code="source")
    if source:
        _check_source(source, combine=True)
        source = _pin_datasets(project, source)
    if source.get("llm_calls") is not None and intent not in (
        Dataset.Intent.TRAIN,
        Dataset.Intent.EVAL,
    ):
        raise DatasetError("Choose train or eval.", code="intent")
    dataset = stage_dataset(project, user, name, source, intent, capability, brief)
    if not source:
        return dataset
    imports.enqueue(
        dataset,
        {
            "dataset_id": str(dataset.id),
            "source": source,
            "user_id": _user_id(user),
            "infer_capability": infer_capability,
        },
    )
    return dataset


def stage_attachment(dataset, source: dict) -> str:
    _check_source(source)
    with transaction.atomic():
        locked = Dataset.objects.select_for_update().get(pk=dataset.pk)
        if locked.state in _BUSY:
            raise DatasetError("The dataset is busy. Wait for it.", code=locked.state)
        request_id = str(uuid.uuid4())
        source_spec = {**locked.source_spec, "attachment_request": request_id}
        source_spec.pop("landing_progress", None)
        Dataset.objects.filter(pk=locked.pk).update(
            state=Dataset.State.LANDING,
            operation={},
            error="",
            source_spec=source_spec,
            updated_at=timezone.now(),
        )
    return request_id


def attach_source(dataset, user, source: dict) -> Dataset:
    source = _trace_preference(source, dataset.capability_id)
    with transaction.atomic():
        request_id = stage_attachment(dataset, source)
        dataset.refresh_from_db(fields=["ocr_languages"])
        if dataset.ocr_languages:
            source = {**source, "ocr_languages": dataset.ocr_languages}
        from overbae.tasks.datasets import land

        if (
            not dataset.cells.exists()
            and not DatasetImport.objects.filter(dataset=dataset).exists()
        ):
            imports.enqueue(
                dataset,
                {
                    "dataset_id": str(dataset.pk),
                    "source": source,
                    "user_id": _user_id(user),
                    "infer_capability": False,
                    "attachment_request": request_id,
                },
            )
            dataset.refresh_from_db()
            return dataset
        transaction.on_commit(
            lambda: land.apply_async(
                kwargs={
                    "dataset_id": str(dataset.pk),
                    "source": source,
                    "user_id": _user_id(user),
                    "infer_capability": False,
                    "attachment_request": request_id,
                }
            )
        )
    dataset.refresh_from_db()
    return dataset


@transaction.atomic
def create_split(
    *,
    project,
    user,
    name: str,
    source: dict,
    eval_percent: int,
    position: str,
    group_by=(),
    stratify_by=None,
    deduplicate=True,
    capability=None,
    infer_capability: bool = True,
    brief: str = "",
) -> tuple[Dataset, Dataset]:
    """One source, read once, landed as a train dataset and an eval dataset."""
    _check_source(source)
    source = _trace_preference(source, getattr(capability, "pk", None))
    if not 1 <= int(eval_percent) <= 99:
        raise DatasetError("eval_percent must be between 1 and 99.", code="split")
    from overbae.services.datasets.llm_calls import HASH_POSITION, Selection, SelectionError

    if source.get("llm_calls") is not None:
        if position != HASH_POSITION:
            raise DatasetError("LLM call splits use position hash.", code="split")
        try:
            matched = Selection.parse(source["llm_calls"]).count(project.id)
        except SelectionError as exc:
            raise DatasetError(str(exc), code="source") from exc
        if matched < 2:
            raise DatasetError("Two LLM calls are needed to split.", code="split")
    elif position not in SPLIT_POSITIONS:
        raise DatasetError(f"position must be one of {', '.join(SPLIT_POSITIONS)}.", code="split")
    if source.get("rows") is not None:
        known = len(source["rows"])
    elif source.get("traces") is not None:
        known = selection.TraceSource.parse(source["traces"]).count(project.id)
    elif source.get("llm_calls") is None:
        inspected = [files.inspection(i) for i in source.get("uploads") or [source["upload_id"]]]
        known = (
            None
            if any(record is None or record["rows"] is None for record in inspected)
            else sum(record["rows"] for record in inspected)
        )
    else:
        known = None
    if known is not None and known < 2:
        raise DatasetError("Two rows are needed to split.", code="split")
    name = (name or "").strip()
    if len(name) > 249:
        raise DatasetError("Split names must be at most 249 characters.", code="split")
    with transaction.atomic():
        train = stage_dataset(
            project, user, f"{name} train", source, Dataset.Intent.TRAIN, capability, brief
        )
        evaluation = stage_dataset(
            project, user, f"{name} eval", source, Dataset.Intent.EVAL, capability, brief
        )
    imports.enqueue(
        train,
        {
            "dataset_id": str(train.id),
            "source": source,
            "user_id": _user_id(user),
            "infer_capability": infer_capability,
            "split": {
                "eval_dataset_id": str(evaluation.id),
                "eval_percent": int(eval_percent),
                "position": position,
                "group_by": list(group_by),
                "stratify_by": stratify_by,
                "deduplicate": deduplicate,
            },
        },
    )
    return train, evaluation
