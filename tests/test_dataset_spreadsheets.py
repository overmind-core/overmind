"""A workbook lands sheet by sheet, values as stored, or is refused with a message."""

from __future__ import annotations

import datetime as dt
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from openpyxl import Workbook

from overbae.services.datasets import files, spreadsheets

pytestmark = pytest.mark.covers("data-logic")


def _save(tmp_path, *sheets, name="book.xlsx"):
    workbook = Workbook()
    workbook.remove(workbook.active)
    for title, rows in sheets:
        sheet = workbook.create_sheet(title)
        for row in rows:
            sheet.append(row)
    path = tmp_path / name
    workbook.save(path)
    return path


def test_each_sheet_reads_its_values_as_stored(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path / "media"
    path = _save(
        tmp_path,
        (
            "orders",
            [
                ["id", "amount", "paid", "placed", "took", "double", None],
                [
                    "007",
                    1.5,
                    False,
                    dt.datetime(2024, 2, 3, 4, 5),
                    dt.timedelta(minutes=2),
                    "=B2*2",
                ],
                [],
                ["008", None, True, dt.date(2024, 2, 4), None, "#N/A"],
            ],
        ),
        ("empty", []),
        ("notes", [["note"], ["first"]]),
    )
    assert spreadsheets.sheets(path) == ["orders", "notes"]
    upload_id, _ = files.begin_upload(path.name)
    payload = path.read_bytes()
    files.append_chunk(upload_id, 0, payload)
    assert files.inspect_upload(upload_id, size=len(payload))["rows"] == 3

    rows = list(files.FileRows(path, filename=path.name, sheet="orders"))
    assert rows[0] == {
        "id": "007",
        "amount": 1.5,
        "paid": False,
        "placed": "2024-02-03T04:05:00",
        "took": 120.0,
        "double": "=B2*2",
        "_overmind_evidence": {
            "sheet": "orders",
            "row": 2,
            "cells": {"placed": "datetime", "took": "duration_seconds", "double": "formula"},
        },
    }
    assert rows[1]["_overmind_evidence"] == {
        "sheet": "orders",
        "row": 4,
        "cells": {"placed": "datetime", "double": "error"},
    }
    assert rows[1]["placed"] == "2024-02-04T00:00:00" and rows[1]["amount"] is None
    assert list(files.FileRows(path, filename=path.name, sheet="notes"))[0]["note"] == "first"


@pytest.mark.parametrize(
    ("rows", "message"),
    [
        ([["a", "A"], [1, 2]], "appears twice"),
        ([["a", "_overmind_evidence"], [1, 2]], "Rename it"),
        ([["a", "=1+1"], [1, 2]], "formula or error in its header"),
        ([["a"], [1, None, 3]], "row 2 has a value right of its last header cell"),
    ],
)
def test_ambiguous_sheets_are_refused(tmp_path, rows, message):
    path = _save(tmp_path, ("data", rows))
    with pytest.raises(files.FileError, match=message):
        list(files.FileRows(path, filename=path.name, sheet="data"))


def test_unreadable_or_oversized_workbooks_are_refused(tmp_path):
    broken = tmp_path / "broken.xlsx"
    source = _save(tmp_path, ("data", [["a"], [1]]))
    with ZipFile(source) as original, ZipFile(broken, "w") as rewritten:
        for member in original.infolist():
            body = original.read(member)
            rewritten.writestr(
                member, b"<broken>" if member.filename == "xl/workbook.xml" else body
            )
    with pytest.raises(spreadsheets.SpreadsheetError, match="not a readable XLSX"):
        spreadsheets.sheets(broken)

    bomb = tmp_path / "bomb.xlsx"
    with ZipFile(bomb, "w", ZIP_DEFLATED) as archive, archive.open("filler", "w") as filler:
        block = bytes(16 * 1024**2)
        for _ in range(spreadsheets.MAX_EXPANDED_BYTES // len(block) + 1):
            filler.write(block)
    with pytest.raises(spreadsheets.SpreadsheetError, match="expands to more than"):
        spreadsheets.sheets(bomb)
