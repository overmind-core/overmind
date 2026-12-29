from __future__ import annotations

import datetime as dt
import io
import pathlib

import pyarrow.parquet as pq
import pytest

from overbae.services.datasets import files, store

pytestmark = pytest.mark.covers("lineage")

ROWS = [
    {
        "source_row": 0,
        "input": {"q": "hi"},
        "expected_output": "hello",
        "score": 0.9,
        "ok": True,
        "when": dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
        "messages": [{"role": "user", "content": "hi"}],
    },
    {"source_row": 1, "input": {"q": "bye"}, "expected_output": None, "score": None, "ok": False},
    {"source_row": 2, "input": "plain", "expected_output": "x", "score": 3, "ok": None},
]


@pytest.fixture
def table(tmp_path: pathlib.Path) -> store.Frame:
    return store.write_rows(tmp_path, ROWS)


def parted(tmp_path, *pieces) -> store.Frame:
    """A frame with one part for each list of rows."""
    return store.Frame.joined(store.write_pieces(tmp_path, pieces))


def test_manifest_infers_column_kinds(table):
    kinds = {c["name"]: c["type"] for c in store.read_manifest(table)}
    assert kinds == {
        "source_row": "integer",
        "input": "json",
        "expected_output": "string",
        "score": "number",
        "ok": "boolean",
        "when": "datetime",
        "messages": "json",
    }


def test_values_a_typed_column_cannot_hold_are_kept_as_json(tmp_path):
    columns = {
        "huge": [2**63, -(2**63) - 1, 3],
        "mixed": [1, "a", True],
        "wide": [2**53 + 1, 0.5, None],
        "near": [2**53, 0.5, 1],
    }
    rows = [{name: values[i] for name, values in columns.items()} for i in range(3)]
    frame = store.write_rows(tmp_path, rows)
    kinds = {column["name"]: column["type"] for column in store.read_manifest(frame)}
    assert kinds == {"huge": "json", "mixed": "json", "wide": "json", "near": "number"}
    retained = list(store.iter_rows(frame))
    for name, values in columns.items():
        assert [row[name] for row in retained] == values


def test_a_dropped_or_changed_row_alters_its_own_part_and_no_other(tmp_path):
    rows = [{"source_row": i, "text": f"case {i}"} for i in range(3 * store.PART_ROWS + 7)]
    whole = store.write_rows(tmp_path, rows)
    assert [part.rows for part in whole.parts] == [store.PART_ROWS] * 3 + [7]
    assert whole.rows == len(rows) and whole.fingerprint != whole.parts[0].digest

    dropped = store.write_rows(tmp_path, [row for row in rows if row["source_row"] != 5])
    changed = dict(rows[store.PART_ROWS + 1], text="other")
    edited = store.write_rows(
        tmp_path, [changed if row["source_row"] == changed["source_row"] else row for row in rows]
    )
    for frame, altered in ((dropped, 0), (edited, 1)):
        assert [
            position
            for position, (a, b) in enumerate(zip(whole.parts, frame.parts, strict=True))
            if a.digest != b.digest
        ] == [altered]


def test_a_long_row_that_is_dropped_leaves_the_later_parts(tmp_path):
    long = "x" * (store.PART_BYTES // 1000)
    rows = [{"source_row": i, "text": long} for i in range(4000)]
    whole, fewer = (store.write_rows(tmp_path, kept) for kept in (rows, rows[:500] + rows[501:]))
    assert len(whole.parts) > 3 and max(part.bytes for part in whole.parts) < 1.2 * store.PART_BYTES
    assert [part.digest for part in fewer.parts[1:]] == [part.digest for part in whole.parts[1:]]


def test_rows_added_between_the_rows_of_a_source_start_no_part(tmp_path):
    rows = [
        {"source_row": number}
        for i in range(store.PART_ROWS // 2 + 1)
        for number in (i, store.ADDED_ROWS + i)
    ]
    frame = store.write_rows(tmp_path, rows)
    assert [part.rows for part in frame.parts] == [store.PART_ROWS, 2]


def test_rows_out_of_order_are_cut_by_count_and_long_rows_by_size(tmp_path):
    count = 2 * store.PART_ROWS + 1
    frame = store.write_rows(tmp_path, ({"source_row": count - i, "n": i} for i in range(count)))
    assert [part.rows for part in frame.parts] == [store.PART_ROWS, store.PART_ROWS, 1]
    assert [row["n"] for row in store.iter_rows(frame, columns=["n"])] == list(range(count))

    long = "x" * (store.PART_BYTES // 4)
    frame = store.write_rows(tmp_path, ({"source_row": i, "text": long} for i in range(6)))
    assert [part.rows for part in frame.parts] == [4, 2]


def test_a_frame_of_one_part_has_the_fingerprint_of_its_file(table, tmp_path):
    assert table.fingerprint == store.file_sha256(table.parts[0].path)
    again = store.write_rows(tmp_path, ROWS)
    assert again.fingerprint == table.fingerprint


def test_a_page_opens_only_the_part_that_holds_its_rows(tmp_path):
    frame = parted(
        tmp_path, *([{"source_row": 3 * p + i, "n": i} for i in range(3)] for p in (0, 1, 2))
    )
    for part in (frame.parts[0], frame.parts[2]):
        part.path.unlink()
    page = store.page(frame, offset=3, limit=3)
    assert [row["source_row"] for row in page["rows"]] == [3, 4, 5]
    assert page["total"] == 9 and [c["name"] for c in page["columns"]] == ["source_row", "n"]
    assert store.read_row(frame, 5)["source_row"] == 5


def test_every_read_sees_the_parts_as_one_table(tmp_path):
    frame = parted(
        tmp_path,
        [{"source_row": 0, "n": 5, "text": "a"}, {"source_row": 1, "n": 1, "text": "match"}],
        [{"source_row": 2, "n": 4, "text": "match"}],
        [{"source_row": 3, "n": 2, "text": "b"}, {"source_row": 4, "n": 3, "text": "match"}],
    )
    assert len(frame.parts) == 3
    page = store.page(frame, sort="n", direction="desc", search="match", limit=2)
    assert [(row["_index"], row["n"]) for row in page["rows"]] == [(2, 4), (4, 3)]
    assert page["total"] == 3
    assert [r["n"] for r in store.read_rows(frame, [4, 0, 2])] == [3, 5, 4]
    assert [r["_index"] for r in store.page(frame, sort="_index", direction="desc")["rows"]] == [
        4,
        3,
        2,
        1,
        0,
    ]
    assert store.query("SELECT sum(n) AS n, count(*) AS rows FROM t", t=frame)["rows"] == [
        {"n": 15, "rows": 5}
    ]
    assert {c["name"]: c["total_rows"] for c in store.column_stats(frame)} == {
        "source_row": 5,
        "n": 5,
        "text": 5,
    }
    with store.as_file(frame) as path:
        assert pq.read_table(path).column("n").to_pylist() == [5, 1, 4, 2, 3]


def test_a_kept_frame_is_written_again_only_when_new_rows_change_a_column(tmp_path):
    kept = store.write_rows(tmp_path, [{"source_row": 0, "n": 1, "late": None}])
    same, added = store.write_pieces(tmp_path, [kept, [{"source_row": 1, "n": 2}]])
    assert same == kept and store.read_manifest(added) == store.read_manifest(kept)

    widened, _ = store.write_pieces(tmp_path, [kept, [{"source_row": 1, "n": 0.5, "late": 7}]])
    assert widened != kept
    # The version is what it would be had every row been written at once.
    whole = store.write_rows(
        tmp_path, [{"source_row": 0, "n": 1, "late": None}, {"source_row": 1, "n": 0.5, "late": 7}]
    )
    assert store.read_manifest(widened) == store.read_manifest(whole)
    # A type returns to what the rows need once the row that widened it is gone.
    narrowed, _ = store.write_pieces(tmp_path, [widened, [{"source_row": 1, "n": 2}]])
    assert narrowed.fingerprint == kept.fingerprint


def test_frames_decode_json_columns(table):
    frame = store.read_frame(table)
    assert list(frame["input"]) == [{"q": "hi"}, {"q": "bye"}, "plain"]
    messages = list(frame["messages"])
    assert messages[0] == [{"content": "hi", "role": "user"}]
    assert messages[1] is None


def test_page_sorts_filters_and_indexes(table):
    page = store.page(
        table,
        limit=2,
        sort="score",
        direction="desc",
        filters=[{"field": "expected_output", "op": "not_empty"}],
    )
    assert page["total"] == 2
    assert [(r["_index"], r["score"]) for r in page["rows"]] == [(2, 3.0), (0, 0.9)]
    assert store.page(table, search="bye")["total"] == 1
    with pytest.raises(store.StoreError):
        store.page(table, sort="nope")
    with pytest.raises(store.StoreError):
        store.page(table, filters=[{"field": "score", "op": "regex", "value": "x"}])
    for refused in (
        ["score"],
        [{"field": "score", "op": "gt", "value": "high"}],
        [{"field": "score", "op": "gt", "value": 10**309}],
    ):
        with pytest.raises(store.StoreError):
            store.page(table, filters=refused)


def test_a_searched_page_keeps_file_positions_and_the_whole_total(tmp_path):
    frame = store.write_rows(
        tmp_path, [{"text": "match" if i % 3 == 0 else "other", "n": i} for i in range(10)]
    )
    pages = [store.page(frame, search="MATCH", limit=2, offset=offset) for offset in (0, 2, 9)]
    assert [page["total"] for page in pages] == [4, 4, 4]
    assert [[row["_index"] for row in page["rows"]] for page in pages] == [[0, 3], [6, 9], []]
    assert (
        store.page(frame, search="MATCH", sort="n", direction="desc", limit=1)["rows"][0]["n"] == 9
    )

    for name in ("File_Row_Number", "file_index"):
        named = store.write_rows(tmp_path, [{name: i, "text": "match"} for i in range(3)])
        assert [row["_index"] for row in store.page(named, search="match")["rows"]] == [0, 1, 2]


def test_column_stats_and_rows_by_index(table):
    stats = {c["name"]: c for c in store.column_stats(table)}
    assert stats["expected_output"]["null_rate"] == pytest.approx(1 / 3)
    assert stats["score"]["max"] == 3.0
    assert store.read_row(table, 2)["input"] == "plain"
    assert store.read_row(table, 9) is None
    assert [r["source_row"] for r in store.read_rows(table, [2, 0])] == [2, 0]


def test_query_is_sandboxed(table):
    result = store.query("select source_row, json_extract_string(input, '$.q') q from t", t=table)
    assert result["rows"][0] == {"source_row": 0, "q": "hi"}
    result = store.query("select input, input -> '$.q' AS q, expected_output from t", t=table)
    assert result["rows"][0] == {"input": {"q": "hi"}, "q": "hi", "expected_output": "hello"}
    assert result["rows"][2]["input"] == "plain"
    for sql in (
        "select * from read_csv('/etc/passwd')",
        "copy (select 1) to '/tmp/out.csv'",
        "attach '/tmp/other.db'",
        "install httpfs",
    ):
        with pytest.raises(Exception, match="Permission|Only one read-only SELECT"):
            store.query(sql, limit=None, t=table)
    with pytest.raises(Exception, match="configuration|Only one read-only SELECT"):
        store.query("set enable_external_access = true", limit=None, t=table)


def test_csv_numbers_become_numeric(tmp_path):
    path = tmp_path / "rows.csv"
    path.write_text("name,count,score,note\nA,1,1.5,x\nB,2,2.5,\n", encoding="utf-8")
    rows = list(files.FileRows(path, filename="rows.csv"))
    assert rows == [
        {"name": "A", "count": 1, "score": 1.5, "note": "x"},
        {"name": "B", "count": 2, "score": 2.5, "note": ""},
    ]


def test_jsonl_and_json_wrappers(tmp_path):
    path = tmp_path / "rows.jsonl"
    path.write_text('{"a": 1}\n\n{"a": {"b": 2}}\n', encoding="utf-8")
    assert list(files.FileRows(path, filename="rows.jsonl")) == [{"a": 1}, {"a": {"b": 2}}]
    path = tmp_path / "rows.json"
    path.write_text('{"data": [{"a": 1}, 2]}', encoding="utf-8")
    assert list(files.FileRows(path, filename="rows.json")) == [{"a": 1}, {"value": 2}]
    bad = tmp_path / "bad.jsonl"
    bad.write_text("{not json}\n", encoding="utf-8")
    with pytest.raises(files.FileError, match="Line 1"):
        files.FileRows(bad, filename="bad.jsonl")


def test_paste_detects_shape():
    assert files.parse_text('{"a": 1}\n{"a": 2}') == [{"a": 1}, {"a": 2}]
    assert files.parse_text("a,b\n1,x") == [{"a": 1, "b": "x"}]
    assert files.parse_text('[{"a": 1}]') == [{"a": 1}]
    with pytest.raises(files.FileError):
        files.parse_text("   ")


def test_stream_rows_rejects_unknown_extension():
    with pytest.raises(files.FileError, match="Use a CSV"):
        list(files.iter_stream_rows(io.StringIO("x"), filename="rows.exe"))


def test_query_exposes_declared_nested_columns_as_json(tmp_path):
    frame = store.write_rows(
        tmp_path,
        [
            {
                "source_row": 0,
                "decision": {"kind": "choice", "target": [0.25, 0.75]},
                "literal": '{"kind":"text"}',
            },
            {
                "source_row": 1,
                "decision": {"kind": "score", "target": [1.0, 0.0]},
                "literal": "plain",
            },
        ],
    )
    result = store.query(
        "SELECT json_extract_string(decision.kind, '$') AS kind, "
        "CAST(decision.target AS DOUBLE[]) AS probabilities, typeof(literal) AS literal_type "
        "FROM t ORDER BY source_row",
        t=frame,
    )
    assert result["rows"] == [
        {"kind": "choice", "probabilities": [0.25, 0.75], "literal_type": "VARCHAR"},
        {"kind": "score", "probabilities": [1.0, 0.0], "literal_type": "VARCHAR"},
    ]
