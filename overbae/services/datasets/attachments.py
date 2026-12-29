from __future__ import annotations

import shutil
from typing import TYPE_CHECKING

from django.utils import timezone

from overbae.core.errors import DatasetError
from overbae.models import Cell, Dataset
from overbae.services.datasets import frames, measure, operations, paths, store

if TYPE_CHECKING:
    from overbae.services.datasets.land import Landing


def commit(dataset: Dataset, landing: Landing, *, user=None) -> Cell:
    # The landing worker holds the dataset row lock through this entire commit.
    chain = dataset.chain
    previous = next((cell for cell in reversed(chain) if cell.ran), None)
    if previous is None:
        raise DatasetError("No readable source is available. Upload a new dataset.")
    next_row = frames.next_source_row(dataset)

    def rows():
        for offset, original in enumerate(landing.rows):
            if offset % 1000 == 0:
                operations.check_cancelled(dataset.id)
            row = dict(original)
            row[store.SOURCE_ROW] = next_row + offset
            yield row

    sources = {item["id"]: item for item in dataset.source_spec.get("sources", [])}
    for artifact in landing.spec.get("sources", []):
        destination = paths.source_path(dataset.id, artifact["id"])
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(artifact["staged_path"], destination)
        sources[artifact["id"]] = {k: v for k, v in artifact.items() if k != "staged_path"}
    filenames = [item["filename"] for item in landing.spec.get("sources", [])]
    before = frames.of(previous)
    cell = Cell.objects.create(
        dataset=dataset,
        position=chain[-1].position + 1,
        title="Added files" if filenames else "Added data",
        note=(", ".join(filenames) or "Attached rows")[:512],
        script="",
        state=Cell.State.QUEUED,
        created_by=user if getattr(user, "pk", None) else None,
    )
    spec = {**dataset.source_spec, "sources": list(sources.values())}
    spec.pop("attachment_request", None)
    spec.pop("landing_progress", None)
    Dataset.objects.filter(pk=dataset.pk).update(
        source_spec=spec,
        active=cell,
        state=Dataset.State.IDLE,
        error="",
        updated_at=timezone.now(),
    )
    dataset.refresh_from_db()
    with frames.staging(dataset.id) as directory:
        frame, inherited = frames.append(directory, before, rows())
        operations.check_cancelled(dataset.id)
        return measure.publish(
            dataset,
            cell,
            frame,
            inherited=inherited,
            review={
                "kind": "attachment",
                "added_rows": frame.rows - before.rows,
                "sources": [item["id"] for item in landing.spec.get("sources", [])],
            },
            input_fingerprint=previous.fingerprint,
            seconds=0.0,
        )
