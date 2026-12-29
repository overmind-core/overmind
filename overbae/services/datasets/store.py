"""Parquet row store with DuckDB queries.

A frame is an ordered list of immutable part files, all with one column manifest
``[{name, type}]`` where ``type`` is one of
``string | integer | number | boolean | datetime | json``. Nested values
and heterogeneous scalar values are stored as JSON text without coercion; readers
decode them back to Python objects. Sandboxed SQL views restore their declared JSON type.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import itertools
import json
import math
import pickle
import re
import tempfile
import threading
import uuid
from bisect import bisect_right
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, NamedTuple

import duckdb
import orjson
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
from django.conf import settings

from overbae.services.datasets import statistics

SOURCE_ROW = "source_row"
# Pipeline steps number the rows that they add from here, each step in a range of this size: a
# source that grows takes none of their numbers and changes none.
ADDED_ROWS = 10**12
# Where a document row came from (file, page, element) and how its text was read.
EVIDENCE = "_overmind_evidence"
ROW_GROUP_SIZE = 10_000
ROW_GROUP_BYTES = 16 * 1024 * 1024
PART_ROWS = 100_000
PART_BYTES = 64 * 1024 * 1024
_MANIFEST_KEY = b"overmind.columns"
_ARROW_TYPES = {
    "string": pa.string(),
    "integer": pa.int64(),
    "number": pa.float64(),
    "boolean": pa.bool_(),
    "datetime": pa.timestamp("us", tz="UTC"),
    "json": pa.string(),
}
_FILTER_OPS = (
    "contains",
    "not_contains",
    "equals",
    "not_equals",
    "empty",
    "not_empty",
    "gt",
    "gte",
    "lt",
    "lte",
)


class StoreError(ValueError):
    """A read or write the caller can act on (bad column, bad filter, missing file)."""


class QueryTimeoutError(StoreError):
    pass


class QuerySizeError(StoreError):
    pass


@dataclass(frozen=True)
class Part:
    """One immutable Parquet file of a frame."""

    path: Path
    rows: int
    # The size of its values as text; None for a file from before parts were counted.
    bytes: int | None
    # SHA-256 of the file.
    digest: str
    # [[column, [the kinds its values have]]]; None when only the rows can tell.
    kinds: list | None = None
    # What the rows were computed from, for a step that may take them again.
    origin: str = ""
    # A version lists the file already.
    kept: bool = False


@dataclass(frozen=True)
class Frame:
    parts: tuple[Part, ...]

    @classmethod
    def joined(cls, frames: Iterable[Frame]) -> Frame:
        return cls(tuple(part for frame in frames for part in frame.parts))

    @property
    def rows(self) -> int:
        return sum(part.rows for part in self.parts)

    @property
    def fingerprint(self) -> str:
        """A frame of one part is that file, so it keeps the file's own digest."""
        if len(self.parts) == 1:
            return self.parts[0].digest
        return hashlib.sha256("".join(part.digest for part in self.parts).encode()).hexdigest()

    @property
    def starts(self) -> list[int]:
        """The position of each part's first row."""
        return list(itertools.accumulate((part.rows for part in self.parts[:-1]), initial=0))

    def holding(self, positions: Iterable[int]) -> Frame:
        """The parts that hold the rows at ``positions``."""
        starts = self.starts
        held = sorted({bisect_right(starts, position) - 1 for position in positions})
        return Frame(tuple(self.parts[part] for part in held))


def _is_missing(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, float) and math.isnan(value):
        return True
    return value is pd.NaT


def json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str, sort_keys=True)


_LONG_DIGITS = re.compile(r"\d{19}")


def json_loads(text: str) -> Any:
    """orjson for speed. The standard library decodes what orjson refuses (NaN, Infinity)
    and any text with a 19-digit run, since orjson turns integers beyond 64 bits into floats."""
    if _LONG_DIGITS.search(text):
        return json.loads(text)
    try:
        return orjson.loads(text)
    except orjson.JSONDecodeError:
        return json.loads(text)


def json_loads_finite(text: str | bytes) -> Any:
    """``json_loads`` that refuses NaN and Infinity."""
    if isinstance(text, bytes):
        text = text.decode()
    if _LONG_DIGITS.search(text):
        return json.loads(text, parse_constant=_refuse_constant, parse_float=_finite_float)
    return orjson.loads(text)


def _refuse_constant(name):
    raise ValueError(f"{name} is not a finite JSON value.")


def _finite_float(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"{text} is not a finite JSON value.")
    return value


def finite(value: Any) -> bool:
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, dict):
        return all(finite(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return all(finite(item) for item in value)
    return True


class _Json(str):
    """A nested value already encoded by ``json_dumps`` while a row was buffered."""


def _coerce(value: Any, kind: str) -> Any:
    if _is_missing(value):
        return None
    if kind == "json":
        if isinstance(value, _Json):
            return str(value)
        if hasattr(value, "tolist"):
            value = value.tolist()
        return json_dumps(value)
    if kind == "string":
        if isinstance(value, _Json):
            return str(value)
        if isinstance(value, (dict, list)):
            return json_dumps(value)
        if isinstance(value, bytes):
            return value.decode("utf-8", "replace")
        return str(value)
    if kind == "integer":
        try:
            return int(value)
        except (TypeError, ValueError):
            return None
    if kind == "number":
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
    if kind == "boolean":
        if isinstance(value, str):
            return value.strip().lower() in ("true", "1", "yes")
        return bool(value)
    if kind == "datetime":
        if isinstance(value, dt.datetime):
            return value if value.tzinfo else value.replace(tzinfo=dt.UTC)
        if isinstance(value, pd.Timestamp):
            ts = value.to_pydatetime()
            return ts if ts.tzinfo else ts.replace(tzinfo=dt.UTC)
        try:
            return pd.Timestamp(value).to_pydatetime().replace(tzinfo=dt.UTC)
        except (TypeError, ValueError):
            return None
    return value


class ManifestBuilder:
    def __init__(self):
        self.kinds = {}

    def add(self, row):
        for name, value in row.items():
            name = str(name)
            kinds = self.kinds.setdefault(name, set())
            if _is_missing(value):
                continue
            if isinstance(value, (dict, list, tuple, _Json)):
                kinds.add("json")
            elif isinstance(value, bool):
                kinds.add("boolean")
            elif isinstance(value, int):
                if not -(2**63) <= value < 2**63:
                    kinds.add("json")
                else:
                    kinds.add("integer")
                    if int(float(value)) != value:
                        kinds.add("inexact")
            elif isinstance(value, float):
                kinds.add("number")
            elif isinstance(value, (dt.datetime, pd.Timestamp)):
                kinds.add("datetime")
            else:
                kinds.add("string")

    def found(self):
        return [[name, sorted(kinds)] for name, kinds in self.kinds.items()]

    def merge(self, found):
        for name, kinds in found:
            self.kinds.setdefault(name, set()).update(kinds)

    def manifest(self):
        result = []
        for name, found in self.kinds.items():
            kinds = found - {"inexact"}
            if "json" in kinds or ("number" in kinds and "inexact" in found):
                kind = "json"
            elif kinds and kinds <= {"integer", "number"}:
                kind = "number" if "number" in kinds else "integer"
            else:
                kind = next(iter(kinds)) if len(kinds) == 1 else "json" if kinds else "string"
            result.append({"name": name, "type": kind})
        return result


def _table_from_columns(columns: dict[str, list[Any]], manifest: list[dict[str, str]]) -> pa.Table:
    arrays = []
    fields = []
    for spec in manifest:
        name, kind = spec["name"], spec["type"]
        values = [_coerce(v, kind) for v in columns.get(name, [])]
        arrays.append(pa.array(values, type=_ARROW_TYPES[kind]))
        fields.append(pa.field(name, _ARROW_TYPES[kind]))
    schema = pa.schema(fields, metadata={_MANIFEST_KEY: json_dumps(manifest).encode()})
    return pa.Table.from_arrays(arrays, schema=schema)


class _End(NamedTuple):
    """Ends a part in a stream of row groups."""

    kinds: list
    rows: int
    bytes: int


def fit_in_one(parts: Iterable[Part | _End]) -> bool:
    """Whether the rows of ``parts`` are few enough for one part."""
    parts = list(parts)
    size = sum(part.bytes or 0 for part in parts)
    return sum(part.rows for part in parts) <= PART_ROWS and size <= PART_BYTES


def _ends(held: int, weight: int, last: int, place: int) -> bool:
    """Whether a part of an ordered frame ends before the row ``place``: where
    ``source_row // step`` changes. The step is a small share of the part's rows once it has
    PART_BYTES. So a row that is dropped or changed alters its own part and, but for a rare
    one near its end, none after it."""
    step = PART_ROWS
    if weight >= PART_BYTES:
        step = 1 << (held // 16).bit_length() if weight < 2 * PART_BYTES else 1
    return place // step != last // step


def _groups(rows) -> Iterator[list | _End]:
    """The row groups of each part, and an ``_End`` after a part's last one.
    Nested values are encoded once here, which is also how their size is known.

    The first row out of order, or added between the rows of a source, ends the rule of
    ``_ends``: the rest is cut by count."""
    batch, size, held, weight = [], 0, 0, 0
    builder = ManifestBuilder()
    ordered, last = True, None
    for row in rows:
        record, added = {}, 0
        for name, value in row.items():
            if isinstance(value, (dict, list, tuple)):
                value = _Json(json_dumps(value))
            record[str(name)] = value
            added += len(value) if isinstance(value, (str, bytes)) else 8
        place = record.get(SOURCE_ROW)
        ordered = (
            ordered
            and isinstance(place, int)
            and (last is None or last < place and last // ADDED_ROWS == place // ADDED_ROWS)
        )
        if held and (
            _ends(held, weight, last, place)
            if ordered
            else held >= PART_ROWS or weight >= PART_BYTES
        ):
            if batch:
                yield batch
            yield _End(builder.found(), held, weight)
            batch, size, held, weight, builder = [], 0, 0, 0, ManifestBuilder()
        last = place
        batch.append(record)
        builder.add(record)
        held, size, weight = held + 1, size + added, weight + added
        if len(batch) >= ROW_GROUP_SIZE or size >= ROW_GROUP_BYTES:
            yield batch
            batch, size = [], 0
    if batch:
        yield batch
    if held:
        yield _End(builder.found(), held, weight)


def write_rows(
    directory: Path, rows: Iterable[dict[str, Any]], manifest: list[dict[str, str]] | None = None
) -> Frame:
    """The rows as new part files in ``directory``, under ``manifest`` or the one they give."""
    return write_pieces(directory, [rows], manifest)[0]


def write_pieces(
    directory: Path,
    pieces: Iterable[Frame | Iterable[dict[str, Any]]],
    manifest: list[dict[str, str]] | None = None,
    *,
    empty: list[dict[str, str]] | None = None,
) -> list[Frame]:
    """One frame for each piece, all under one manifest: ``manifest``, or the one that every
    row gives together, or ``empty`` when there is no row. A piece is rows to write, or a
    frame, which comes back with the same parts unless the manifest differs from its own; then
    its rows are written again.

    Without ``manifest``, row groups wait in a private spool until the last row fixes each
    column's kind. Rows that fit in one part are one part then, wherever ``_ends`` cut them."""
    directory.mkdir(parents=True, exist_ok=True)
    streams = (piece if isinstance(piece, Frame) else _groups(piece) for piece in pieces)
    if manifest is not None:
        return [_written(directory, stream, manifest) for stream in streams]
    with tempfile.TemporaryFile() as spool:

        def spooled(ends):
            one = len(ends) > 1 and fit_in_one(ends)
            while (item := pickle.load(spool)) is not None:  # noqa: S301 — private spool written below
                if not (one and isinstance(item, _End)):
                    yield item
            if one:
                found = ManifestBuilder()
                for end in ends:
                    found.merge(end.kinds)
                rows, size = (sum(end[field] for end in ends) for field in (1, 2))
                yield _End(found.found(), rows, size)

        builder, waiting = ManifestBuilder(), []
        for stream in streams:
            if isinstance(stream, Frame):
                stream = Frame(tuple(_with_kinds(part) for part in stream.parts))
                for part in stream.parts:
                    builder.merge(part.kinds)
                waiting.append(stream)
                continue
            ends = []
            for item in stream:
                if isinstance(item, _End):
                    builder.merge(item.kinds)
                    ends.append(item)
                pickle.dump(item, spool, protocol=pickle.HIGHEST_PROTOCOL)
            pickle.dump(None, spool)
            waiting.append(spooled(ends))
        manifest = builder.manifest() or empty or []
        spool.seek(0)
        return [_written(directory, stream, manifest) for stream in waiting]


def _with_kinds(part: Part) -> Part:
    """The part with the kinds of its columns, read from its rows when nothing recorded them."""
    if part.kinds is not None:
        return part
    builder = ManifestBuilder()
    for row in iter_rows(Frame((part,)), to_write=True):
        builder.add(row)
    return replace(part, kinds=builder.found())


def _written(directory: Path, source, manifest) -> Frame:
    if isinstance(source, Frame):
        if read_manifest(source) == manifest:
            return source
        parts = []
        for part in source.parts:
            rows = iter_rows(Frame((part,)), to_write=True)
            rewritten = _written(directory, _groups(rows), manifest)
            # Values read back have the kind they were stored as, not the one they came with.
            parts += [
                replace(new, kinds=part.kinds or new.kinds, origin=part.origin)
                for new in rewritten.parts
            ]
        return Frame(tuple(parts))
    schema = _table_from_columns({c["name"]: [] for c in manifest}, manifest).schema
    parts, writer = [], None
    try:
        for item in source:
            if writer is None:
                path, rows = directory / f"{uuid.uuid4().hex}.parquet", 0
                writer = pq.ParquetWriter(path, schema, compression="zstd")
            if isinstance(item, _End):
                writer.close()
                writer = None
                parts.append(Part(path, rows, item.bytes, file_sha256(path), item.kinds))
                continue
            columns = {c["name"]: [r.get(c["name"]) for r in item] for c in manifest}
            writer.write_table(_table_from_columns(columns, manifest))
            rows += len(item)
            del item, columns
    finally:
        if writer is not None:
            writer.close()
    if not parts:
        path = directory / f"{uuid.uuid4().hex}.parquet"
        pq.ParquetWriter(path, schema, compression="zstd").close()
        parts.append(Part(path, 0, 0, file_sha256(path), []))
    return Frame(tuple(parts))


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def stored(frame: Frame) -> Frame:
    """The frame with the digests its files have now."""
    return Frame(tuple(replace(part, digest=file_sha256(part.path)) for part in frame.parts))


def read_manifest(frame: Frame) -> list[dict[str, str]]:
    return _manifest(pq.read_schema(frame.parts[0].path))


def _manifest(schema: pa.Schema) -> list[dict[str, str]]:
    raw = (schema.metadata or {}).get(_MANIFEST_KEY)
    if raw:
        return json.loads(raw)
    return [{"name": field.name, "type": _kind_of_arrow(field.type)} for field in schema]


def _kind_of_arrow(arrow_type: pa.DataType) -> str:
    if pa.types.is_boolean(arrow_type):
        return "boolean"
    if pa.types.is_integer(arrow_type):
        return "integer"
    if pa.types.is_floating(arrow_type):
        return "number"
    if pa.types.is_timestamp(arrow_type):
        return "datetime"
    return "string"


def _records(cur: Any) -> list[dict[str, Any]]:
    """Rows as dicts via Arrow: DuckDB's Python fetch needs pytz for tz-aware
    timestamps, Arrow's does not."""
    return cur.to_arrow_table().to_pylist()


def _decode(value: Any, kind: str) -> Any:
    if _is_missing(value):
        return None
    if kind == "json":
        try:
            return json_loads(value)
        except (TypeError, ValueError):
            return value
    if kind == "datetime":
        return value.isoformat() if hasattr(value, "isoformat") else value
    return value


def decode(value: Any, kind: str) -> Any:
    return _decode(value, kind)


def read_frame(frame: Frame) -> pd.DataFrame:
    """Pandas frame with JSON columns decoded to Python objects."""
    df = pa.concat_tables(pq.read_table(part.path) for part in frame.parts).to_pandas(
        integer_object_nulls=True
    )
    for spec in read_manifest(frame):
        if spec["type"] == "json" and spec["name"] in df.columns:
            df[spec["name"]] = pd.Series(
                [_decode(v, "json") for v in df[spec["name"]]], dtype=object
            )
    return df


def _as_stored(value: Any, kind: str) -> Any:
    return _Json(value) if kind == "json" and value is not None else value


def _decoded(
    table: pa.Table | pa.RecordBatch, manifest, decode=_decode
) -> Iterator[dict[str, Any]]:
    kinds = {spec["name"]: spec["type"] for spec in manifest}
    names = table.schema.names
    if not names:
        yield from ({} for _ in range(table.num_rows))
        return
    columns = [
        [decode(v, kinds.get(name, "string")) for v in table.column(name).to_pylist()]
        for name in names
    ]
    for values in zip(*columns, strict=True):
        yield dict(zip(names, values, strict=True))


def iter_rows(
    frame: Frame,
    batch_size: int = 1024,
    columns: list[str] | None = None,
    *,
    to_write: bool = False,
) -> Iterator[dict[str, Any]]:
    """Dict rows, streaming by row group; only ``columns`` when given. Values are decoded, or
    ``to_write`` them again as they are stored: a date as a date, a nested value as its text."""
    for part in frame.parts:
        parquet = pq.ParquetFile(part.path)
        stored = parquet.schema_arrow
        wanted = None if columns is None else [name for name in columns if name in stored.names]
        for batch in parquet.iter_batches(batch_size=batch_size, columns=wanted):
            yield from _decoded(batch, _manifest(stored), _as_stored if to_write else _decode)


def iter_groups(frame: Frame) -> Iterator[list[dict[str, Any]]]:
    """The decoded rows of one stored row group at a time, which the writer bounds by rows
    and by bytes."""
    for part in frame.parts:
        parquet = pq.ParquetFile(part.path)
        for group in range(parquet.num_row_groups):
            yield list(_decoded(parquet.read_row_group(group), _manifest(parquet.schema_arrow)))


def dataframe(rows, manifest) -> pd.DataFrame:
    """Decoded rows as a DataFrame that keeps JSON values and nullable integers as objects."""
    columns = {}
    for spec in manifest:
        values = [row.get(spec["name"]) for row in rows]
        preserve_scalars = spec["type"] == "json" or (
            spec["type"] == "integer" and any(value is None for value in values)
        )
        columns[spec["name"]] = pd.Series(values, dtype=object if preserve_scalars else None)
    return pd.DataFrame(columns)


def iter_frames(frame: Frame) -> Iterator[pd.DataFrame]:
    manifest = read_manifest(frame)
    return (dataframe(rows, manifest) for rows in iter_groups(frame) if rows)


def read_rows(frame: Frame, indices: list[int]) -> list[dict[str, Any]]:
    """Rows by position; the store has no other row identity. Only the parts that hold them
    are opened."""
    starts, total = frame.starts, frame.rows
    held: dict[int, list[int]] = {}
    for index in {i for i in indices if 0 <= i < total}:
        held.setdefault(bisect_right(starts, index) - 1, []).append(index)
    picked = {}
    for position, wanted in held.items():
        parquet = pq.ParquetFile(frame.parts[position].path)
        offset = starts[position]
        for group in range(parquet.num_row_groups):
            count = parquet.metadata.row_group(group).num_rows
            selected = sorted(i for i in wanted if offset <= i < offset + count)
            if selected:
                table = parquet.read_row_group(group).take(
                    pa.array([i - offset for i in selected], type=pa.int64())
                )
                rows = _decoded(table, _manifest(parquet.schema_arrow))
                picked.update(zip(selected, rows, strict=True))
            offset += count
    return [picked[i] for i in indices if i in picked]


def read_row(frame: Frame, index: int) -> dict[str, Any] | None:
    rows = read_rows(frame, [index])
    return rows[0] if rows else None


def head(frame: Frame, n: int) -> list[dict[str, Any]]:
    return list(itertools.islice(iter_rows(frame, batch_size=min(max(n, 1), ROW_GROUP_SIZE)), n))


def last_source_row(files: Iterable[Path]) -> int | None:
    """The highest row identity in ``files``, from their footers alone."""
    with connect() as con:
        return con.execute(
            "SELECT max(CAST(stats_max_value AS BIGINT)) FROM parquet_metadata(?) "
            "WHERE path_in_schema = ?",
            [list(map(str, files)), SOURCE_ROW],
        ).fetchone()[0]


def repeats_source_row(frame: Frame) -> bool:
    """Whether two rows have one identity, or a row has none."""
    with connect() as con:
        return con.execute(
            f"SELECT count(*) > count(DISTINCT {SOURCE_ROW}) FROM {scan(frame)}"
        ).fetchone()[0]


def write_file(path: Path, frame: Frame, *, without: Iterable[str] = ()) -> None:
    """All of the frame's rows as one Parquet file, copied a stored row group at a time."""
    stored = pq.read_schema(frame.parts[0].path)
    names = [name for name in stored.names if name not in without]
    schema = pa.schema([stored.field(name) for name in names], metadata=stored.metadata)
    with pq.ParquetWriter(path, schema, compression="zstd") as writer:
        for part in frame.parts:
            parquet = pq.ParquetFile(part.path)
            for group in range(parquet.num_row_groups):
                writer.write_table(parquet.read_row_group(group, columns=names))


@contextmanager
def as_file(frame: Frame) -> Iterator[Path]:
    """The frame as one Parquet file, for a reader outside the platform."""
    if len(frame.parts) == 1:
        yield frame.parts[0].path
        return
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "frame.parquet"
        write_file(path, frame)
        yield path


def scan(frame: Frame) -> str:
    """The frame's rows as a DuckDB table expression."""
    files = ", ".join("'" + str(part.path).replace("'", "''") + "'" for part in frame.parts)
    return f"read_parquet([{files}])"


def connect(**tables: Frame) -> duckdb.DuckDBPyConnection:
    """An in-memory connection with each ``name=frame`` registered as a view."""
    con = duckdb.connect(config={"memory_limit": "512MB", "threads": 2})
    for name, frame in tables.items():
        con.execute(f'CREATE VIEW "{name}" AS SELECT * FROM {scan(frame)}')
    return con


def null_counts(frame: Frame) -> dict[str, int]:
    """How many rows have no value, or an empty text, in each column."""
    names = [column["name"] for column in read_manifest(frame)]
    if not names:
        return {}
    empty = [
        f"count(*) FILTER (WHERE {column} IS NULL OR CAST({column} AS VARCHAR) = '')"
        for column in map(quote_identifier, names)
    ]
    with connect(t=frame) as con:
        counts = con.execute(f"SELECT {', '.join(empty)} FROM t").fetchone()
    return dict(zip(names, counts, strict=True))


def quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _filter_sql(filters: list[dict[str, Any]], names: set[str]) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    for flt in filters or []:
        if not isinstance(flt, dict):
            raise StoreError("Each filter is an object with field, op and value.")
        field = str(flt.get("field") or "")
        op = str(flt.get("op") or "contains")
        value = flt.get("value")
        if field not in names:
            raise StoreError(f"Unknown column {field!r}.")
        if op not in _FILTER_OPS:
            raise StoreError(f"Unknown filter {op!r}.")
        col = quote_identifier(field)
        text = f"CAST({col} AS VARCHAR)"
        if op == "contains":
            clauses.append(f"{text} ILIKE ?")
            params.append(f"%{value}%")
        elif op == "not_contains":
            clauses.append(f"({col} IS NULL OR {text} NOT ILIKE ?)")
            params.append(f"%{value}%")
        elif op == "equals":
            clauses.append(f"{text} = ?")
            params.append(str(value))
        elif op == "not_equals":
            clauses.append(f"({col} IS NULL OR {text} <> ?)")
            params.append(str(value))
        elif op == "empty":
            clauses.append(f"({col} IS NULL OR {text} = '' OR {text} = '[]' OR {text} = '{{}}')")
        elif op == "not_empty":
            clauses.append(
                f"({col} IS NOT NULL AND {text} <> '' AND {text} <> '[]' AND {text} <> '{{}}')"
            )
        else:
            symbol = {"gt": ">", "gte": ">=", "lt": "<", "lte": "<="}[op]
            try:
                number = float(value)
            except (TypeError, ValueError, OverflowError):
                raise StoreError(f"Filter {op!r} compares with a number.") from None
            clauses.append(f"TRY_CAST({col} AS DOUBLE) {symbol} ?")
            params.append(number)
    return (" AND ".join(clauses) if clauses else "TRUE"), params


def page(
    frame: Frame,
    *,
    offset: int = 0,
    limit: int = 50,
    sort: str | None = None,
    direction: str = "asc",
    filters: list[dict[str, Any]] | None = None,
    search: str = "",
) -> dict[str, Any]:
    """A page of decoded rows plus the matching total. ``_index`` is the row's
    position in the frame — the identity consumers pin."""
    if not filters and not search and (not sort or sort == "_index"):
        total = frame.rows
        positions = range(int(offset), min(int(offset) + int(limit), total))
        indices = (
            [total - 1 - i for i in positions] if sort and direction == "desc" else list(positions)
        )
        rows = [
            {"_index": index, **row}
            for index, row in zip(indices, read_rows(frame, indices), strict=True)
        ]
        # The part that holds the page names the columns too, so no other part is opened.
        columns = read_manifest(frame.holding(indices[:1]) if indices else frame)
        return {"rows": rows, "total": total, "columns": columns}
    manifest = read_manifest(frame)
    kinds = {spec["name"]: spec["type"] for spec in manifest}
    names = set(kinds)
    where, params = _filter_sql(filters or [], names)
    if search and kinds:
        anywhere = " OR ".join(f"CAST({quote_identifier(n)} AS VARCHAR) ILIKE ?" for n in kinds)
        where = f"({where}) AND ({anywhere})"
        params.extend([f"%{search}%"] * len(kinds))
    order = '"_index" ASC'
    if sort:
        if sort not in names and sort != "_index":
            raise StoreError(f"Unknown column {sort!r}.")
        way = "DESC" if direction == "desc" else "ASC"
        if sort == "_index":
            order = f'"_index" {way}'
        elif kinds[sort] in ("integer", "number"):
            order = f"{quote_identifier(sort)} {way} NULLS LAST"
        else:
            order = f"CAST({quote_identifier(sort)} AS VARCHAR) {way} NULLS LAST"
    con = connect()
    try:
        # The files' own row numbers keep the scan parallel; a window function serialises it.
        # A column of the same name, which a dataset may have, hides them.
        if {"file_index", "file_row_number"} & {name.lower() for name in kinds}:
            position = "(row_number() OVER ()) - 1"
        else:
            position = f"{frame.starts}[CAST(file_index AS BIGINT) + 1] + file_row_number"
        numbered = f'SELECT {position} AS "_index", * FROM {scan(frame)}'
        con.execute(f'CREATE VIEW "t" AS {numbered}')
        cur = con.execute(
            f'SELECT * FROM "t" WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?',
            [*params, int(limit), int(offset)],
        )
        rows = [
            {
                k: _decode(v, kinds.get(k, "integer" if k == "_index" else "string"))
                for k, v in row.items()
            }
            for row in _records(cur)
        ]
        if len(rows) < limit and (rows or not offset):
            total = offset + len(rows)
        else:
            total = con.execute(f'SELECT count(*) FROM "t" WHERE {where}', params).fetchone()[0]
    finally:
        con.close()
    return {"rows": rows, "total": int(total), "columns": manifest}


def column_stats(frame: Frame, *, top: int = 5) -> list[dict[str, Any]]:
    try:
        return statistics.columns(frame, read_manifest(frame), top=top)
    except (statistics.StatisticsUnavailableError, OSError) as exc:
        raise StoreError(str(exc)) from exc


def connect_sandboxed(**tables: Frame) -> duckdb.DuckDBPyConnection:
    # DuckDB compares a path with the allowed ones after it follows links.
    tables = {
        name: Frame(tuple(replace(part, path=part.path.resolve()) for part in frame.parts))
        for name, frame in tables.items()
    }
    con = duckdb.connect(
        config={
            "memory_limit": "512MB",
            "threads": 2,
            "autoinstall_known_extensions": False,
            "autoload_known_extensions": False,
            "allow_community_extensions": False,
        }
    )
    files = [str(part.path) for frame in tables.values() for part in frame.parts]
    con.execute("SET allowed_paths = ?", [files])
    con.execute("SET enable_external_access = false")
    con.execute("SET lock_configuration = true")
    for name, frame in tables.items():
        nested = [column["name"] for column in read_manifest(frame) if column["type"] == "json"]
        projection = "*"
        if nested:
            replacements = ", ".join(
                f"CAST({quote_identifier(column)} AS JSON) AS {quote_identifier(column)}"
                for column in nested
            )
            projection += f" REPLACE ({replacements})"
        con.execute(
            f"CREATE VIEW {quote_identifier(name)} AS SELECT {projection} FROM {scan(frame)}"
        )
    return con


def query(
    sql: str,
    *,
    limit: int | None = 200,
    max_bytes: int | None = None,
    max_columns: int | None = None,
    execution_check=None,
    **tables: Frame,
) -> dict[str, Any]:
    """Read-only SQL over registered tables. Returns decoded rows and columns."""
    con = connect_sandboxed(**tables)
    sql = sql.strip().rstrip(";").strip()
    expired = threading.Event()

    def interrupt():
        expired.set()
        con.interrupt()

    timeout = settings.DATASET_QUERY_TIMEOUT_SECONDS
    timer = threading.Timer(timeout, interrupt)
    timer.daemon = True
    timer.start()
    try:
        if execution_check is not None:
            execution_check()
        statements = con.extract_statements(sql)
        if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT:
            raise StoreError("Only one read-only SELECT query is allowed.")
        cur = con.execute(f"SELECT * FROM ({sql}) LIMIT {int(limit)}" if limit else sql)
        cols = [d[0] for d in cur.description]
        if max_columns is not None and len(cols) > max_columns:
            raise QuerySizeError(
                "The query exceeds its column budget. Select fewer columns or export the cell."
            )
        json_columns = {d[0] for d in cur.description if str(d[1]) == "JSON"}
        rows, size = [], 0
        for batch in cur.to_arrow_reader(batch_size=1):
            if expired.is_set():
                raise QueryTimeoutError(
                    f"The query exceeded {timeout:g} seconds. Narrow the query or export the cell."
                )
            for value in batch.to_pylist():
                row = _json_safe(
                    {
                        key: _decode(value, "json") if key in json_columns else value
                        for key, value in value.items()
                    }
                )
                size += len(json.dumps(row, default=str, ensure_ascii=False).encode())
                if max_bytes is not None and size > max_bytes:
                    raise QuerySizeError(
                        "The query exceeds its byte budget. Select fewer columns, aggregate or export the cell."
                    )
                rows.append(row)
        if execution_check is not None:
            execution_check()
        if expired.is_set():
            raise QueryTimeoutError(
                f"The query exceeded {timeout:g} seconds. Narrow the query or export the cell."
            )
    except duckdb.InterruptException as exc:
        if execution_check is not None:
            execution_check()
        raise QueryTimeoutError(
            f"The query exceeded {timeout:g} seconds. Narrow the query or export the cell."
        ) from exc
    finally:
        timer.cancel()
        timer.join()
        con.close()
    return {"rows": rows, "columns": cols}


def _json_safe(row: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for k, v in row.items():
        if hasattr(v, "isoformat"):
            v = v.isoformat()
        elif isinstance(v, (bytes, bytearray)):
            v = v.decode("utf-8", "replace")
        elif isinstance(v, float) and math.isnan(v):
            v = None
        out[k] = v
    return out
