"""New traces for a dataset that follows a trace selection.

A trace is taken once no span of it has arrived for a minute. One that changes later is taken
again in place of its earlier row, or leaves when it matches no more."""

from __future__ import annotations

import time
from collections.abc import Collection, Mapping
from dataclasses import dataclass, replace
from itertools import count
from pathlib import Path
from typing import Any

from overbae.core.errors import DatasetError
from overbae.models import Dataset, DatasetPipelineBinding
from overbae.services import otel_collector
from overbae.services.datasets import frames, land, selection, store

# Traces read together. Reading stops between two of these, so wide traces, which take long, go in
# small slices.
SLICE = 2_000
FIRST_SLICE = 200
QUICK_SECONDS = 5
_ARRIVED = ("last_received_ms__gte", "last_received_ms__lt")


def follow(payload: Mapping[str, Any]) -> selection.TraceSource:
    """A selection that new traces can match."""
    try:
        source = selection.TraceSource.parse(payload)
    except selection.TraceSourceError as exc:
        raise DatasetError(str(exc), code="binding_source") from exc
    if source.trace_ids or source.limit or source.filters.keys() & set(_ARRIVED):
        raise DatasetError(
            "A binding takes every new trace that matches. Give filters or a search, without "
            "trace_ids, limit or last_received_ms.",
            code="binding_source",
        )
    return source


def own_selection(dataset: Dataset) -> dict[str, Any] | None:
    """What new traces must match to belong in a dataset made from a trace selection. None for
    one that holds a part of what matches."""
    part_of = {"split", "partition_plan", "combined_from"}
    if dataset.source_kind != Dataset.SourceKind.TRACES or part_of & dataset.source_spec.keys():
        return None
    try:
        source = selection.TraceSource.parse(dataset.source_spec)
    except selection.TraceSourceError:
        return None
    return None if source.trace_ids or source.limit else source.spec()


def landed_until(dataset: Dataset) -> int:
    """The Unix time in ms up to which the landing of the dataset saw what had arrived. One from
    before landings noted it may have missed what waited to be stored then."""
    noted = dataset.source_spec.get("taken_until")
    return noted or int(dataset.created_at.timestamp() * 1000) - 60 * land.SETTLE_MS


def read_again(project_id: Any) -> None:
    """Have every binding on the project's traces look at all of them again: they changed in a
    way that no new span shows."""
    bindings = DatasetPipelineBinding.objects.filter(project_id=project_id)
    bindings.exclude(trace_source={}).update(taken_until=0)


@dataclass
class Take:
    frame: store.Frame
    # The frame has each matching trace whose last span arrived before this Unix time in ms.
    until: int
    added: int = 0
    removed: int = 0
    unread: int = 0
    # More traces wait.
    behind: bool = False

    def __str__(self) -> str:
        said = f"{self.added:,} rows added, {self.removed:,} removed"
        return f"{said}, {self.unread:,} traces unreadable" if self.unread else said


def take(
    project_id: Any,
    source: selection.TraceSource,
    frame: store.Frame,
    since: int,
    directory: Path,
    *,
    most: int,
    seconds: float,
) -> Take:
    """``frame`` with the traces that came or changed since ``since``. It holds at most ``most``
    rows, and reads for about ``seconds``."""
    try:
        return _take(project_id, source, frame, since, directory, most, seconds)
    except (selection.TraceSourceError, land.LandError) as exc:
        away = isinstance(exc.__cause__, otel_collector.CollectorError)
        code = "collector_unavailable" if away else "binding_source"
        raise DatasetError(str(exc), code=code) from exc


def _take(project_id, source, frame, since, directory, most, seconds):
    # An export that waits to be stored would stay unseen once the time it arrived is past.
    quiet = int(time.time() * 1000) - land.SETTLE_MS
    end = min(quiet, otel_collector.stored_until(project_id))
    took, stop = Take(frame, since), time.monotonic() + seconds
    if since >= end:
        return took
    _bound(_window(source, since, end).count(project_id), most)
    if frame.rows and not since:
        _keep_matching(took, project_id, source, directory)
        frame = took.frame
    # Only a frame with rows has some to replace: then every trace that changed is looked at.
    watched = selection.TraceSource() if frame.rows else source
    last = store.last_source_row(part.path for part in frame.parts) if frame.parts else None
    numbers = count(0 if last is None else last + 1)
    width, size = end - since, FIRST_SLICE
    while took.until < end and time.monotonic() < stop:
        began = time.monotonic()
        width = min(width, end - took.until)
        window = took.until, took.until + width
        # Traces that arrived in one millisecond cannot be told apart, so they stay together.
        limit = size + 1 if width > 1 else None
        changed = list(_window(watched, *window, limit).iter_trace_ids(project_id))
        if limit and len(changed) == limit:
            width //= 2
            continue
        if changed:
            matching = (
                changed
                if watched is source
                else list(_window(source, *window).iter_trace_ids(project_id))
            )
            _replace(took, project_id, source, changed, matching, numbers, directory)
            _bound(took.frame.rows, most)
        took.until, width = window[1], 2 * width
        quick = time.monotonic() - began < QUICK_SECONDS
        size = min(2 * size, SLICE) if quick else FIRST_SLICE
    took.behind = took.until < end
    return took


def _window(source, since: int, until: int, limit: int | None = None) -> selection.TraceSource:
    """The matching traces whose last span arrived from ``since`` up to ``until``, oldest
    first."""
    arrived = dict(zip(_ARRIVED, (str(since), str(until)), strict=True))
    filters = {**source.filters, **arrived}
    return replace(source, ordering="start_time_ns", filters=filters, limit=limit)


def _bound(rows: int, most: int) -> None:
    if rows > most:
        raise DatasetError(
            "The traces exceed the binding's row limit; no rows were dropped.",
            code="binding_limit",
        )


def _replace(took: Take, project_id, source, changed, matching, numbers, directory) -> None:
    """Take the rows of the ``changed`` traces out, and add those of the ``matching`` ones."""
    kept = _without(took.frame, changed, directory)
    rows = land.iter_trace_rows(
        project_id,
        matching,
        preferred_capability_id=source.preferred_capability_id,
        skip_ambiguous=True,
    )
    numbered = (
        {**row, store.SOURCE_ROW: number} for row, number in zip(rows, numbers, strict=False)
    )
    grown = kept
    if matching or not kept.parts:
        grown, _ = frames.append(directory, kept, numbered, _manifest(took.frame), leave_short=True)
    added = grown.rows - kept.rows
    took.removed += took.frame.rows - kept.rows
    took.added += added
    took.unread += len(matching) - added
    took.frame = grown


def _keep_matching(took: Take, project_id, source, directory: Path) -> None:
    """Take out the rows of traces that are gone, or that match no more."""
    ever = _window(source, 0, 2**62)
    matching = list(ever.iter_trace_ids(project_id))
    with store.connect() as con:
        gone = con.execute(
            f"SELECT DISTINCT trace_id FROM {store.scan(took.frame)} "
            "WHERE trace_id NOT IN (SELECT unnest(?::VARCHAR[]))",
            [matching],
        ).fetchall()
    kept = _without(took.frame, [trace_id for (trace_id,) in gone], directory)
    took.removed += took.frame.rows - kept.rows
    took.frame = kept


def _without(frame: store.Frame, trace_ids: Collection[str], directory: Path) -> store.Frame:
    """The frame without the rows of ``trace_ids``: only the parts that hold one are written
    again."""
    if not frame.rows:
        return store.Frame(())
    with store.connect() as con:
        found = con.execute(
            f"SELECT DISTINCT CAST(file_index AS BIGINT) FROM {store.scan(frame)} "
            "WHERE trace_id IN (SELECT unnest(?::VARCHAR[]))",
            [list(trace_ids)],
        ).fetchall()
    held, gone = {index for (index,) in found}, set(trace_ids)
    if not held:
        return frame
    pieces = [
        (row for row in store.iter_rows(part, to_write=True) if row["trace_id"] not in gone)
        if index in held
        else part
        for index, part in enumerate(store.Frame((part,)) for part in frame.parts)
    ]
    written = store.write_pieces(directory, pieces, _manifest(frame))
    return store.Frame(tuple(part for piece in written for part in piece.parts if part.rows))


def _manifest(frame: store.Frame) -> list[dict[str, str]]:
    """The frame's columns, and those of a trace that it lacks."""
    own = store.read_manifest(frame) if frame.parts else []
    names = {column["name"] for column in own}
    return own + [column for column in land.TRACE_MANIFEST if column["name"] not in names]
