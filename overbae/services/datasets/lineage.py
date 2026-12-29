"""Row lineage keys. Beside each part of a frame, a key file holds every row's ``source_row``
and its contamination keys: the row's own and those of the rows it came from. Leakage
counts, partitions and validation splits compare these keys across versions."""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Iterator
from itertools import islice
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from overbae.services.datasets import store
from overbae.services.datasets.partition import IDENTITY_COLUMNS, contamination_keys, group_keys
from overbae.services.datasets.paths import keys_path

Keys = frozenset[tuple[str, str]]
NONE: Keys = frozenset()
# Kinds and canonical JSON values never hold a raw tab.
_SEP = "\t"
_SCHEMA = pa.schema([("source_row", pa.int64()), ("keys", pa.list_(pa.string()))])


def own_keys(row: dict) -> Keys:
    return frozenset(contamination_keys(row))


class Writer:
    """A part's key file, written as rows arrive: a measured frame holds no key set in
    memory, so a million rows leave nothing for the garbage collector to walk."""

    def __init__(self, part: Path):
        self.destination = keys_path(part)
        # Its own name: two readers that derive one legacy key file never share it.
        self.temporary = self.destination.with_suffix(f".{uuid.uuid4().hex}.tmp")
        self.writer = pq.ParquetWriter(self.temporary, _SCHEMA, compression="zstd")
        self.batch = []

    def add(self, source_row: int, keys: Keys) -> None:
        self.batch.append((source_row, sorted(f"{kind}{_SEP}{value}" for kind, value in keys)))
        if len(self.batch) == store.ROW_GROUP_SIZE:
            self.writer.write_table(_table(self.batch))
            self.batch = []

    def __enter__(self) -> Writer:
        return self

    def __exit__(self, failed, *_) -> None:
        try:
            if self.batch and not failed:
                self.writer.write_table(_table(self.batch))
            self.writer.close()
            if not failed:
                self.temporary.replace(self.destination)
        finally:
            self.temporary.unlink(missing_ok=True)


def write(frame: store.Frame, rows: Iterable[tuple[int, Keys]]) -> None:
    """``rows`` in frame order: each row's ``source_row`` and its full key set."""
    rows = iter(rows)
    for part in frame.parts:
        with Writer(part.path) as writer:
            for source_row, keys in islice(rows, part.rows):
                writer.add(source_row, keys)


def _table(batch) -> pa.Table:
    return pa.Table.from_arrays(
        [
            pa.array([row for row, _ in batch], pa.int64()),
            pa.array([keys for _, keys in batch], pa.list_(pa.string())),
        ],
        schema=_SCHEMA,
    )


def key_file(part: store.Part) -> Path:
    """The part's key file. A frame written before key files carries its lineage in
    ``_overmind_provenance``; its key file is derived from that once."""
    path = keys_path(part.path)
    if not path.exists():
        frame = store.Frame((part,))
        write(
            frame,
            ((row.get(store.SOURCE_ROW), own_keys(row)) for row in store.iter_rows(frame)),
        )
    return path


def read(frame: store.Frame) -> Iterator[tuple[int, Keys]]:
    """Each row's ``source_row`` and keys in frame order, one row group at a time."""
    for part in frame.parts:
        for batch in pq.ParquetFile(key_file(part)).iter_batches():
            for source_row, keys in zip(
                batch.column(0).to_pylist(), batch.column(1).to_pylist(), strict=True
            ):
                yield source_row, frozenset(tuple(key.split(_SEP, 1)) for key in keys)


def stream(frame: store.Frame) -> Iterator[Keys]:
    return (keys for _, keys in read(frame))


def with_groups(frame: store.Frame, group_by) -> Iterator[tuple[int, Keys]]:
    """``read`` plus the keys of declared group columns outside the fixed identity set."""
    extra = set(group_by) - set(IDENTITY_COLUMNS)
    if not extra:
        yield from read(frame)
        return
    columns = sorted({*extra, *(column.split(".", 1)[0] for column in extra)})
    for (source_row, keys), row in zip(
        read(frame), store.iter_rows(frame, columns=columns), strict=True
    ):
        yield source_row, keys | group_keys(row, extra)
