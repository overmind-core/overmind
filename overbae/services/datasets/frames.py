"""Which part files hold a version's rows, in order.

A part file is named by its content and never changes, so the versions of a dataset list the
same file for the rows they share. A file that no version lists stays until the dataset is
deleted with its folder."""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import replace
from itertools import chain, repeat
from pathlib import Path

from overbae.models import Cell, CellPart, Dataset
from overbae.services.datasets import lineage, paths, store

# Once this many parts at the end of a frame fit in one, the next append makes them one. So a
# dataset that grows by a few rows at a time lists at most this many times the parts it needs.
SHORT_PARTS = 32


class RowStoreError(RuntimeError):
    """The frame is missing or no longer matches the cell's fingerprint."""


def of(cell: Cell) -> store.Frame:
    """The version's frame. Only its first file is looked for, so a list of a hundred parts
    costs no more to open than one."""
    parts = tuple(map(_part, cell.parts.all()))
    if not cell.fingerprint or not parts or not parts[0].path.exists():
        raise RowStoreError(f"{cell.title} has no frame on disk.")
    return store.Frame(parts)


def _part(part: CellPart) -> store.Part:
    path = paths.media_root() / part.path
    return store.Part(path, part.rows, part.bytes, part.digest, part.kinds, part.origin, kept=True)


@contextmanager
def staging(dataset_id) -> Iterator[Path]:
    """A folder for new parts on the disk that will keep them, so that saving renames them."""
    folder = paths.dataset_dir(dataset_id)
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="new-", dir=folder) as directory:
        yield Path(directory)


def identity(part: store.Part) -> str:
    """The name of a part's file, from its rows and from the lineage keys beside it."""
    return part.path.stem if part.kept else _name(part)


def _name(part: store.Part) -> str:
    keys = store.file_sha256(paths.keys_path(part.path))
    return hashlib.sha256(f"{part.digest}{keys}".encode()).hexdigest()


def _whole(part: store.Part) -> bool:
    """Whether the files of a part in the dataset's folder are the ones it was named by."""
    try:
        [stored] = store.stored(store.Frame((part,))).parts
        return stored == part and _name(part) == part.path.stem
    except FileNotFoundError:
        return False


def save(cell: Cell, frame: store.Frame) -> None:
    """List ``frame`` as the rows of ``cell``, moving its new parts into the dataset's folder."""
    folder = paths.parts_dir(cell.dataset_id)
    folder.mkdir(parents=True, exist_ok=True)
    listed = []
    for position, part in enumerate(frame.parts):
        path = part.path
        if not part.kept:
            path = folder / f"{identity(part)}.parquet"
            _place(paths.keys_path(part.path), paths.keys_path(path))
            _place(paths.numbers_path(part.path), paths.numbers_path(path))
            _place(part.path, path)
        listed.append(
            CellPart(
                cell=cell,
                position=position,
                path=str(path.relative_to(paths.media_root())),
                rows=part.rows,
                bytes=part.bytes,
                digest=part.digest,
                kinds=part.kinds,
                origin=part.origin,
            )
        )
    CellPart.objects.bulk_create(listed)
    if len(listed) == 1:
        _name_as_before(cell, path)


def _name_as_before(cell: Cell, part: Path) -> None:
    """Also give the one part of ``cell`` the name under which the release before looks for its
    rows, so that it reads the version during a rollout and after a rollback. The next release
    drops this."""
    name = paths.dataset_dir(cell.dataset_id) / "cells" / f"{cell.pk}.parquet"
    # A disk without hard links has the version under its new name alone.
    with suppress(OSError):
        name.parent.mkdir(exist_ok=True)
        os.link(paths.keys_path(part), paths.keys_path(name))
        os.link(part, name)


def _place(source: Path, destination: Path) -> None:
    # A file with this name is the same one, unless it was damaged since.
    if destination.exists() and store.file_sha256(destination) == store.file_sha256(source):
        return
    temporary = destination.with_name(f"{uuid.uuid4().hex}.tmp")
    shutil.move(source, temporary)
    temporary.replace(destination)


def append(
    directory: Path,
    frame: store.Frame,
    rows: Iterable[dict],
    manifest: list | None = None,
    *,
    leave_short: bool = False,
) -> tuple[store.Frame, Iterator[lineage.Keys]]:
    """``frame`` with ``rows`` after its own, and the lineage keys that the rows of its new
    parts inherit. The parts of ``frame`` stay unless ``rows`` change a column's type.

    A frame that fits in one part becomes one with ``rows``, which the release before can read.
    ``leave_short`` is for rows that come every minute: those wait until SHORT_PARTS do."""
    start = len(frame.parts) - _short(frame)
    if not leave_short and store.fit_in_one(frame.parts):
        start = 0
    # Rows may join a part of what a step computed, so only the version that the step gave
    # stands for all of it.
    kept = tuple(replace(part, origin="") for part in frame.parts[:start])
    whole, tail = store.Frame(kept), store.Frame(frame.parts[start:])
    pieces = [whole] if whole.parts else []
    pieces.append(chain(store.iter_rows(tail, to_write=True), rows))
    grown = store.Frame.joined(store.write_pieces(directory, pieces, manifest))
    again = store.Frame(frame.parts[sum(part.kept for part in grown.parts) :])
    return grown, chain(lineage.stream(again), repeat(lineage.NONE))


def _short(frame: store.Frame) -> int:
    """How many parts at the end of ``frame`` become one with the next rows."""
    count = rows = size = 0
    for part in reversed(frame.parts):
        if part.bytes is None:
            break
        rows, size = rows + part.rows, size + part.bytes
        if rows > store.PART_ROWS or size > store.PART_BYTES:
            break
        count += 1
    return count if count >= SHORT_PARTS else 0


def next_source_row(dataset: Dataset) -> int:
    """The first row identity that no version of the dataset has used."""
    listed = CellPart.objects.filter(cell__dataset=dataset).order_by()
    last = store.last_source_row(
        paths.media_root() / path for path in listed.values_list("path", flat=True).distinct()
    )
    return 0 if last is None else last + 1


def alike(dataset: Dataset, frame: store.Frame, source: store.Frame) -> dict[str, list[store.Part]]:
    """By digest, the parts that hold the same rows as a new part of ``frame``: those of
    ``source`` and those that a version of the dataset lists."""
    new = {part.digest for part in frame.parts if not part.kept}
    listed = CellPart.objects.filter(cell__dataset=dataset, digest__in=new)
    found: dict[str, list[store.Part]] = {}
    for part in (*source.parts, *map(_part, listed.order_by("path").distinct("path"))):
        if part.digest in new:
            found.setdefault(part.digest, []).append(part)
    return found


def computed(dataset: Dataset, origins: Iterable[str]) -> dict[str, store.Frame]:
    """For each origin that a version of the dataset holds rows of, those rows as its latest
    such version lists them, unless a file of them is lost or damaged."""
    listed = CellPart.objects.filter(cell__dataset=dataset, origin__in=set(origins) - {""})
    latest = dict(
        listed.order_by("origin", "-cell__position")
        .distinct("origin")
        .values_list("origin", "cell")
    )
    found: dict[str, list[store.Part]] = {}
    for part in listed.filter(cell__in=set(latest.values())):
        if latest[part.origin] == part.cell_id:
            found.setdefault(part.origin, []).append(_part(part))
    return {
        origin: store.Frame(tuple(parts))
        for origin, parts in found.items()
        if all(map(_whole, parts))
    }
