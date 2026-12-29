"""Everything a cell records about its rows. A part is read once, in one pass, and its numbers
are kept beside it: a version that lists the part again takes them from there."""

from __future__ import annotations

import hashlib
import itertools
import json
import shutil
from collections.abc import Callable, Iterable
from contextlib import nullcontext
from pathlib import Path

from django.utils import timezone

from modal_shared import decisions
from modal_shared.serving.artifacts import atomic_json
from overbae.models import Cell, Dataset
from overbae.services import finetuning_tool_validation, finetuning_validator
from overbae.services.datasets import (
    alignment,
    column_profile,
    contract,
    examples,
    frames,
    lineage,
    paths,
    store,
    text,
)
from overbae.services.datasets.analytics import Analytics

EXAMPLES = 2
EXAMPLE_CHARS = 200
# Rows between progress reports while a frame is measured.
PROGRESS_ROWS = 10_000
# The code that decides a part's numbers: a change to it measures every part again.
_CODE = [
    store.file_sha256(Path(file))
    for file in (
        __file__,
        alignment.__file__,
        contract.__file__,
        decisions.__file__,
        examples.__file__,
        finetuning_tool_validation.__file__,
        finetuning_validator.__file__,
        text.__file__,
    )
]


def describe_frame(
    dataset: Dataset,
    frame: store.Frame,
    *,
    source: store.Frame = store.Frame(()),
    inherited: Iterable[lineage.Keys] | None = None,
    on_progress: Callable[[int], None] | None = None,
) -> dict:
    """The cell fields for ``frame``. Writes the key file of each new part: every row's own
    keys and those of the rows it came from. ``inherited`` gives the latter, one set for each
    row of the new parts in frame order. A new part that is the same as one of ``source``,
    which the rows were made from, or as one that the dataset has, takes its numbers.
    ``on_progress`` receives the rows measured so far."""
    manifest = store.read_manifest(frame)
    names = [column["name"] for column in manifest]
    inherited = iter(inherited) if inherited is not None else itertools.repeat(lineage.NONE)
    rules = _rules(dataset)
    alike = frames.alike(dataset, frame, source)
    analytics = Analytics()
    known, measured = False, []
    for part, start in zip(frame.parts, frame.starts, strict=True):
        ancestors = [] if part.kept else list(itertools.islice(inherited, part.rows))
        numbers = _known(part, rules) or _same(part, ancestors, alike.get(part.digest, ()), rules)
        known = known or numbers is not None
        measured.append(
            numbers
            or _measure(
                dataset,
                part,
                manifest,
                rules,
                inherited=iter(ancestors),
                analytics=analytics,
                on_progress=on_progress and (lambda done, start=start: on_progress(start + done)),
            )
        )
    if known:
        # The analytics keep the first families and input fields up to a limit, which only a
        # pass over every decision in order can tell.
        analytics = Analytics()
        analytics.rows = frame.rows
        if any(numbers["decisions"] for numbers in measured):
            analytics.rows = 0
            for row in store.iter_rows(frame, columns=examples.DECISION_COLUMNS):
                decision, problem = _decision(row)
                analytics.observe(decision, valid=problem is None)
    statistics = contract.RowStatistics(set(names))
    found = {name: [] for name in names if not name.startswith("_overmind_")}
    for numbers in measured:
        statistics.add(numbers["statistics"])
        for name, values in numbers["examples"].items():
            new = [value for value in values if value not in found[name]]
            found[name] += new[: EXAMPLES - len(found[name])]
    report = contract.merged(itertools.chain(*(n["contract"] for n in measured)), names)
    nulls = {name: sum(numbers["nulls"][name] for numbers in measured) for name in names}
    fingerprint = frame.fingerprint
    stats = {
        **statistics.result(),
        "analytics": {**analytics.report(), "fingerprint": fingerprint},
    }
    if not known:
        # A version that grew leaves its profile to its first reader: ``column_profile.of``.
        stats["profile"] = column_profile.measure(frame, manifest)
    return dict(
        state=Cell.State.OK,
        error="",
        rows=frame.rows,
        columns=[
            {
                **c,
                "null_rate": nulls[c["name"]] / frame.rows if frame.rows else 0.0,
                "examples": found.get(c["name"], []),
            }
            for c in manifest
        ],
        fingerprint=fingerprint,
        intent_report={"train": report["train"], "eval": report["eval"]},
        capability_report=_merged([c for numbers in measured for c in numbers["capability"]]),
        stats=stats,
        updated_at=timezone.now(),
    )


def _rules(dataset: Dataset) -> str:
    """What a part's numbers depend on beside its rows."""
    declared = (
        [dataset.intent, *alignment.declared(dataset.capability)] if dataset.capability_id else []
    )
    # The model catalog sets from how many tokens on an example counts as long.
    rules = [_CODE, finetuning_validator.long_row_warning_threshold(), declared]
    return hashlib.sha256(store.json_dumps(rules).encode()).hexdigest()


def _known(part: store.Part, rules: str) -> dict | None:
    try:
        numbers = json.loads(paths.numbers_path(part.path).read_text())
    except FileNotFoundError:
        return None
    return numbers if numbers["rules"] == rules else None


def _same(part: store.Part, ancestors: list[lineage.Keys], alike, rules: str) -> dict | None:
    """The numbers of a part with the same rows, put beside this one, when its rows also have
    the keys that ``ancestors`` give these: among them is each key that a row has by itself."""
    if not alike:
        return None
    alone = store.Frame((part,))
    numbered = store.iter_rows(alone, columns=[store.SOURCE_ROW])
    places = (row[store.SOURCE_ROW] for row in numbered)
    lineage.write(alone, zip(places, ancestors, strict=True))
    keys = store.file_sha256(paths.keys_path(part.path))
    for other in alike:
        numbers = _known(other, rules)
        if numbers and store.file_sha256(lineage.key_file(other)) == keys:
            shutil.copyfile(paths.numbers_path(other.path), paths.numbers_path(part.path))
            return numbers
    return None


def _measure(
    dataset: Dataset, part: store.Part, manifest, rules, *, inherited, analytics, on_progress
) -> dict:
    """The numbers of one part, kept beside it as they are read back."""
    names = [column["name"] for column in manifest]
    statistics = contract.RowStatistics(set(names))
    found = {name: [] for name in names if not name.startswith("_overmind_")}
    reports, capability, decided = [], [], 0
    counter = itertools.count()
    keys = nullcontext() if part.kept else lineage.Writer(part.path)
    with keys:
        # One frame per stored row group: the store bounds those by rows and by bytes, so
        # wide rows never build a gigabyte-scale frame.
        for rows in store.iter_groups(store.Frame((part,))):
            problems, exact = [], True
            for row, count in zip(rows, counter, strict=False):
                if on_progress and count % PROGRESS_ROWS == 0:
                    on_progress(count)
                statistics.observe(row)
                decision, problem = _decision(row)
                analytics.observe(decision, valid=problem is None)
                decided += isinstance(decision, dict)
                problems.append(problem)
                exact = exact and decision is row.get("decision")
                if not part.kept:
                    keys.add(row.get(store.SOURCE_ROW), lineage.own_keys(row) | next(inherited))
                for name, values in found.items():
                    if len(values) < EXAMPLES and not examples.missing(value := row.get(name)):
                        shown = value if isinstance(value, str) else store.json_dumps(value)
                        # PostgreSQL JSON cannot hold NUL.
                        shown = shown.replace("\x00", "\\u0000")[:EXAMPLE_CHARS]
                        if shown and shown not in values:
                            values.append(shown)
            df = store.dataframe(rows, manifest)
            # The contract takes these problems over when they are of the very values in the
            # decision column.
            checked = exact and "decision" in df.columns
            reports.append(contract.measure(df, problems if checked else None))
            if dataset.capability_id is not None:
                capability.append(
                    alignment.capability_contract(dataset.capability, df, dataset.intent)
                )
    path = paths.numbers_path(part.path)
    atomic_json(
        path,
        {
            "rules": rules,
            "statistics": statistics.counts(),
            "examples": found,
            "contract": reports,
            "capability": capability,
            "decisions": decided,
            "nulls": store.null_counts(store.Frame((part,))),
        },
    )
    return json.loads(path.read_text())


def _decision(row) -> tuple[dict | None, str | None]:
    """The row's decision, and why it is not a valid decision line or None when it is."""
    decision = examples.native_decision(row)
    if not isinstance(decision, dict):
        return decision, "decision must be an object"
    try:
        decisions.decision_line({"decision": decision})
    except (ValueError, TypeError, AttributeError) as exc:
        return decision, str(exc)
    return decision, None


def _merged(parts: list[dict]) -> dict:
    report = {}
    for part in parts:
        if not report:
            report = part
            continue
        report["rows"] += part.get("rows", 0)
        report["rows_ok"] += part.get("rows_ok", 0)
        report["ok"] = report["ok"] and part.get("ok", False)
        if not report["ok"]:
            report["reason"] = (
                f"{report['rows'] - report['rows_ok']} of {report['rows']} rows "
                "do not match the capability."
            )
    return report


def publish(
    dataset: Dataset,
    cell: Cell,
    frame: store.Frame,
    *,
    inherited: Iterable[lineage.Keys] | None = None,
    **fields,
) -> Cell:
    """Measure ``frame`` and keep it as the rows of ``cell``. The caller holds the dataset's
    lock until its transaction ends."""
    Cell.objects.filter(pk=cell.pk).update(
        **{
            **describe_frame(dataset, frame, inherited=inherited),
            "published_at": timezone.now(),
            **fields,
        }
    )
    frames.save(cell, frame)
    cell.refresh_from_db()
    return cell


def capability_only(dataset: Dataset) -> None:
    """Re-measure the capability contract on every cell that ran, after the
    capability or the intent changed."""
    measured = {}
    for cell in dataset.cells.filter(state=Cell.State.OK):
        try:
            frame = frames.of(cell)
        except frames.RowStoreError:
            continue
        report = {}
        if dataset.capability_id is not None:
            for part in frame.parts:
                # Versions share parts, and each is read once.
                if part.path not in measured:
                    measured[part.path] = [
                        alignment.capability_contract(dataset.capability, df, dataset.intent)
                        for df in store.iter_frames(store.Frame((part,)))
                    ]
            report = _merged([dict(r) for part in frame.parts for r in measured[part.path]])
        Cell.objects.filter(pk=cell.pk).update(capability_report=report)
