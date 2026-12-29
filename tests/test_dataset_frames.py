"""A version lists immutable files: versions share the equal ones, and nothing a later version
does can change an earlier one."""

import shutil
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from django.db import connection, transaction
from factories import make_project

from overbae.models import (
    Capability,
    Cell,
    CellPart,
    Dataset,
    Project,
    SignalSetting,
    TraceSignal,
)
from overbae.services.datasets import (
    analytics,
    attachments,
    column_profile,
    diff,
    frames,
    land,
    lifecycle,
    lineage,
    measure,
    paths,
    rows,
    store,
)

pytestmark = [pytest.mark.django_db, pytest.mark.covers("lineage")]

FIRST = [{"source_row": i, "text": f"first {i}"} for i in range(3)]
SECOND = [{"source_row": i, "text": f"second {i}"} for i in range(3, 6)]
CHANGED = [dict(SECOND[0], text="changed"), *SECOND[1:]]


@pytest.fixture
def dataset():
    dataset = Dataset.objects.create(project=make_project(), name="Cases")
    land.land_rows(dataset, [{"text": "landed"}])
    dataset.refresh_from_db()
    return dataset


def publish(dataset, directory, *pieces, **options):
    """A version with one part for each list of rows."""
    cell = Cell.objects.create(dataset=dataset, position=dataset.cells.count(), title="Version")
    written = store.write_pieces(directory, pieces)
    return measure.publish(dataset, cell, store.Frame.joined(written), **options)


def files(dataset):
    """The files that hold rows, without the keys and numbers beside them."""
    folder = paths.parts_dir(dataset.pk)
    return {path.name for path in folder.iterdir() if path.suffixes == [".parquet"]}


def test_a_new_version_stores_only_the_parts_that_changed(dataset, tmp_path):
    before = files(dataset)
    first = publish(dataset, tmp_path, FIRST, SECOND)
    assert len(files(dataset) - before) == 2
    second = publish(dataset, tmp_path, FIRST, CHANGED)
    assert len(files(dataset) - before) == 3
    kept, replaced = zip(frames.of(first).parts, frames.of(second).parts, strict=True)
    assert kept[0].path == kept[1].path and replaced[0].path != replaced[1].path
    assert list(store.iter_rows(frames.of(first))) == [*FIRST, *SECOND]
    assert list(store.iter_rows(frames.of(second))) == [*FIRST, *CHANGED]
    assert first.fingerprint != second.fingerprint and first.rows == second.rows == 6
    for cell in (first, second):
        rows.verify(cell)


def test_marks_on_a_page_come_from_the_parts_that_changed(dataset, tmp_path):
    first, second = (
        frames.of(publish(dataset, tmp_path, FIRST, rows)) for rows in (SECOND, CHANGED)
    )
    # A page in a part that both versions list is unchanged, whatever else is on disk.
    for part in (first.parts[1], second.parts[1]):
        part.path.rename(part.path.with_suffix(".away"))
    assert diff.marks(first, second.holding(range(3)), [0, 1, 2]) == {}
    for part in (first.parts[1], second.parts[1]):
        part.path.with_suffix(".away").rename(part.path)
    assert diff.marks(first, second.holding(range(3, 6)), [3, 4, 5]) == {
        3: {"before": {"text": "second 3"}}
    }


def test_equal_rows_with_other_ancestors_are_not_the_same_part(dataset, tmp_path):
    first = publish(dataset, tmp_path, FIRST)
    ancestor = frozenset({("trace_id", '"t1"')})
    derived = publish(dataset, tmp_path, FIRST, inherited=[ancestor] * 3)
    assert first.fingerprint == derived.fingerprint
    assert all(ancestor <= keys for keys in lineage.stream(frames.of(derived)))
    assert not any(ancestor <= keys for keys in lineage.stream(frames.of(first)))


def test_a_publication_that_fails_changes_no_version_and_can_be_repeated(dataset, tmp_path):
    first = publish(dataset, tmp_path, FIRST)
    with pytest.raises(RuntimeError, match="stopped"), transaction.atomic():
        publish(dataset, tmp_path, FIRST, SECOND)
        raise RuntimeError("stopped")
    assert dataset.cells.count() == 2
    rows.verify(first)
    again = publish(dataset, tmp_path, FIRST, SECOND)
    rows.verify(again)
    assert list(store.iter_rows(frames.of(again))) == [*FIRST, *SECOND]


def test_a_damaged_part_is_found_before_a_version_is_used(dataset, tmp_path):
    cell = publish(dataset, tmp_path, FIRST, SECOND)
    with frames.of(cell).parts[1].path.open("ab") as part:
        part.write(b"damage")
    with pytest.raises(rows.RowStoreError, match="has changed"):
        rows.verify(cell)


def appended(dataset, directory, cell, rows):
    grown, inherited = frames.append(directory, frames.of(cell), rows, leave_short=True)
    position = dataset.cells.count()
    return measure.publish(
        dataset,
        Cell.objects.create(dataset=dataset, position=position, title="Grown"),
        grown,
        inherited=inherited,
    )


def test_an_append_writes_the_new_rows_and_reads_none_of_the_old(dataset, tmp_path):
    first = publish(dataset, tmp_path, FIRST)
    [stored] = frames.of(first).parts
    whole = stored.path.read_bytes()
    # The schema at the end of the file stays readable; its rows do not.
    stored.path.write_bytes(whole[:4] + bytes(100) + whole[104:])
    with pytest.raises(OSError, match="page|decompress|ZSTD|Couldn't"):
        list(store.iter_rows(frames.of(first)))
    before = files(dataset)
    grown = appended(dataset, tmp_path, first, iter(SECOND))
    assert len(files(dataset) - before) == 1
    kept, added = frames.of(grown).parts
    assert kept.path == stored.path and added.rows == 3
    stored.path.write_bytes(whole)
    assert grown.rows == 6 and grown.stats["num_examples"] == 6
    assert store.page(frames.of(grown), offset=2, limit=2)["rows"] == [
        {"_index": 2, **FIRST[2]},
        {"_index": 3, **SECOND[0]},
    ]


def test_an_append_that_changes_a_column_keeps_the_lineage_of_every_row(dataset, tmp_path):
    ancestor = frozenset({("trace_id", '"t1"')})
    rows_ = [{"source_row": 0, "n": 1}, {"source_row": 1, "n": 2}]
    first = publish(dataset, tmp_path, rows_, inherited=[ancestor, lineage.NONE])
    grown = appended(dataset, tmp_path, first, [{"source_row": 2, "n": 0.5}])
    assert [row["n"] for row in store.iter_rows(frames.of(grown))] == [1.0, 2.0, 0.5]
    old, new = (list(lineage.stream(frames.of(cell))) for cell in (first, grown))
    assert all(before <= after for before, after in zip(old, new, strict=False))
    assert [ancestor <= keys for keys in new] == [True, False, False]


def test_many_small_appends_leave_few_parts_and_lose_no_row_or_ancestor(dataset, tmp_path):
    ancestor = frozenset({("trace_id", '"t1"')})
    cell = publish(dataset, tmp_path, [{"source_row": 0, "n": 0}], inherited=[ancestor])
    count = 2 * frames.SHORT_PARTS + 3
    for index in range(1, count):
        cell = appended(dataset, tmp_path, cell, [{"source_row": index, "n": index}])
        assert len(frames.of(cell).parts) <= frames.SHORT_PARTS
    grown = frames.of(cell)
    assert [row["n"] for row in store.iter_rows(grown)] == list(range(count))
    assert [ancestor <= keys for keys in lineage.stream(grown)] == [True] + [False] * (count - 1)
    rows.verify(cell)


def mixed(count):
    start = datetime(2026, 1, 1, tzinfo=UTC)
    return [
        {
            "source_row": i,
            "at": start + timedelta(hours=i),
            "n": i if i % 2 else i / 4,
            "tags": {"b": [i, None], "a": f"tag {i}"},
        }
        for i in range(count)
    ]


def test_short_parts_that_become_one_are_the_part_that_their_rows_make(tmp_path):
    rows_ = mixed(frames.SHORT_PARTS + 1)
    grown = store.write_rows(tmp_path, rows_[:1])
    for row in rows_[1:]:
        grown, _ = frames.append(tmp_path, grown, [row], leave_short=True)
    assert len(grown.parts) == 1
    assert grown.fingerprint == store.write_rows(tmp_path, rows_).fingerprint


def test_rows_added_to_a_version_from_before_parts_leave_its_file(tmp_path):
    before, added = mixed(3), mixed(4)[3:]
    [part] = store.write_rows(tmp_path, before).parts
    old = store.Frame((replace(part, kinds=None),))
    grown, _ = frames.append(tmp_path, old, added, leave_short=True)
    assert grown.parts[0].path == part.path
    assert (
        grown.fingerprint
        == store.Frame.joined(store.write_pieces(tmp_path, [before, added])).fingerprint
    )


def as_before(cell):
    """Where the release before looks for the rows and the keys of a version."""
    name = paths.dataset_dir(cell.dataset_id) / "cells" / f"{cell.pk}.parquet"
    return name, paths.keys_path(name)


def test_the_release_before_reads_a_version_of_one_part(dataset, tmp_path):
    one, two = publish(dataset, tmp_path, FIRST), publish(dataset, tmp_path, FIRST, SECOND)
    rows_, keys = as_before(one)
    [part] = frames.of(one).parts
    # It compares the digest of the file with the fingerprint.
    assert store.file_sha256(rows_) == one.fingerprint
    assert rows_.samefile(part.path) and keys.samefile(paths.keys_path(part.path))
    assert not any(path.exists() for path in as_before(two))


def test_a_version_is_published_where_its_file_cannot_have_two_names(dataset, tmp_path):
    folder = paths.dataset_dir(dataset.pk) / "cells"
    shutil.rmtree(folder)
    folder.write_text("no folder")
    cell = publish(dataset, tmp_path, FIRST)
    assert list(store.iter_rows(frames.of(cell))) == FIRST


def test_a_small_dataset_stays_one_part_when_rows_are_attached(dataset, tmp_path):
    # Rows from both sides of a place where a longer version ends a part.
    far = [{"text": f"far {i}", "source_row": store.PART_ROWS - 1 + i} for i in range(3)]
    publish(dataset, tmp_path, far)
    for number in range(3):
        cell = attachments.commit(dataset, land.Landing([{"text": f"more {number}"}]))
        [part] = frames.of(cell).parts
        assert as_before(cell)[0].samefile(part.path)
    texts = [row["text"] for row in store.iter_rows(frames.of(cell))]
    assert texts == ["far 0", "far 1", "far 2", "more 0", "more 1", "more 2"]


def chat(i):
    turns = [{"role": "user", "content": f"Question {i}"}, {"role": "assistant", "content": "Yes"}]
    return {"messages": turns[: 1 + (i != 7)], "tag": None if i % 3 else f"tag {i}"}


def decision(i, families=2):
    options = ["yes", "no"]
    return {
        "decision": {
            "state": f'{{"age": {i % 5}, "field_{i % 3}": "yes"}}',
            "question": f"Question {i * 5 % families}?",
            "kind": "choice",
            "options": options,
            "target_probabilities": [1, 0] if i % 4 else [0, 1],
            "target_semantics": "categorical_gold",
        }
    }


@pytest.mark.parametrize(
    "row",
    [
        chat,
        decision,
        lambda i: decision(i, families=analytics.FAMILY_LIMIT + 5),
        lambda i: {"input": {"q": i}, "expected_output": "a" if i > 11 else None},
        lambda i: {"n": i / 2, "text": ["", "  ", "b", None][i % 4]},
    ],
    ids=["chat", "decisions", "many families", "evaluation", "raw"],
)
def test_a_grown_version_has_the_numbers_of_one_measured_whole(row, tmp_path):
    capability = Capability.objects.create(
        project=make_project(), name="C", slug="c", input_schema={"q": {"required": True}}
    )
    dataset = Dataset.objects.create(
        project=capability.project, name="Cases", capability=capability, intent="eval"
    )
    pieces = [
        [{"source_row": i, **row(i)} for i in part] for part in (range(9), range(9, 14), [14])
    ]
    whole = publish(dataset, tmp_path, *pieces)
    grown = publish(dataset, tmp_path, pieces[0])
    for piece in pieces[1:]:
        grown = appended(dataset, tmp_path, grown, piece)
    assert grown.fingerprint == whole.fingerprint
    for field in ("rows", "columns", "intent_report", "capability_report"):
        assert getattr(grown, field) == getattr(whole, field), field
    # The profile is left to its first reader.
    assert "profile" not in grown.stats
    assert column_profile.of(grown) == whole.stats["profile"]
    for cell in (grown, whole):
        cell.stats["analytics"].pop("measured_at")
    assert grown.stats == whole.stats


def test_rows_that_a_version_shares_with_its_source_are_measured_once(dataset, tmp_path):
    source = frames.of(publish(dataset, tmp_path, FIRST, SECOND))
    ancestors = list(lineage.stream(source))
    other = Dataset.objects.create(project=dataset.project, name="Prepared")

    def measured(*pieces, target=other, inherited=ancestors):
        """The version, and the position of the first row of each part that was measured."""
        starts = []
        frame = store.Frame.joined(store.write_pieces(tmp_path, pieces))
        fields = measure.describe_frame(
            target, frame, source=source, inherited=inherited, on_progress=starts.append
        )
        cell = Cell.objects.create(dataset=target, position=target.cells.count(), **fields)
        frames.save(cell, frame)
        return fields, starts, frames.of(cell)

    fields, starts, frame = measured(FIRST, CHANGED)
    assert starts == [3]
    assert list(store.iter_rows(frame)) == [*FIRST, *CHANGED]
    whole = publish(dataset, tmp_path, FIRST, CHANGED, inherited=ancestors)
    for name in ("rows", "columns", "fingerprint", "intent_report", "capability_report"):
        assert fields[name] == getattr(whole, name), name
    assert list(lineage.read(frame)) == list(lineage.read(frames.of(whole)))
    # The changed part again: the dataset has it by now, with the keys that the step gives it.
    changed_keys = list(lineage.stream(frame))
    assert measured(FIRST, CHANGED, inherited=changed_keys)[1] == []
    # Another ancestor makes other parts of the same rows.
    extra = [keys | {("trace_id", '"t1"')} for keys in ancestors]
    _, starts, derived = measured(FIRST, SECOND, inherited=extra)
    assert starts == [0, 3] and list(lineage.stream(derived)) == extra


def test_the_size_of_a_training_set_is_that_of_all_its_parts(dataset, tmp_path):
    rows_ = [{"source_row": i, "messages": chat(0)["messages"]} for i in range(12)]

    def warnings(*pieces):
        return publish(dataset, tmp_path, *pieces).intent_report["train"]["warnings"]

    assert warnings(rows_[:6], rows_[6:]) == []
    [few] = warnings(rows_[:2], rows_[2:5])
    assert few.startswith("Only 5 example") and warnings(rows_[:5]) == [few]


def test_another_limit_for_long_examples_measures_a_part_again(dataset, tmp_path, settings):
    frame = frames.of(publish(dataset, tmp_path, [{"source_row": 0, **chat(0)}]))
    measured = []
    measure.describe_frame(dataset, frame, on_progress=measured.append)
    assert measured == []
    settings.FINETUNING_BACKEND = None
    measure.describe_frame(dataset, frame, on_progress=measured.append)
    assert measured == [0]


def test_long_unique_texts_are_profiled_inside_the_engines_memory(tmp_path):
    long = "x" * 1_000_000
    frame = store.write_rows(
        tmp_path, ({"source_row": i, "text": f"{i} {long}", "group": i % 2} for i in range(600))
    )
    profile = column_profile.measure(frame, store.read_manifest(frame))
    assert profile["rows"] == 600 and profile["duplicate_rows"] == 0
    text = profile["columns"]["text"]
    assert text["unique"] and text["rows_sharing_a_value"] == 0
    assert len(text["most_common"][0]["value"]) == column_profile.VALUE_CHARS
    assert profile["columns"]["group"]["values"] == [
        {"value": "0", "rows": 300},
        {"value": "1", "rows": 300},
    ]


@pytest.mark.django_db(transaction=True)
def test_the_files_of_a_dataset_go_once_it_is_deleted(dataset, tmp_path):
    cell = publish(dataset, tmp_path, FIRST, SECOND)
    folder = paths.dataset_dir(dataset.pk)
    with pytest.raises(RuntimeError, match="stopped"), transaction.atomic():
        lifecycle.delete_dataset(Dataset.objects.get(pk=dataset.pk))
        raise RuntimeError("stopped")
    rows.verify(cell)
    lifecycle.delete_dataset(dataset)
    assert not folder.exists() and not CellPart.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_the_release_before_deletes_a_project_and_the_rows_it_does_not_know(dataset, tmp_path):
    publish(dataset, tmp_path, FIRST)
    project = Project.objects.create(name="Old", slug="old")
    Dataset.objects.filter(pk=dataset.pk).update(project=project)
    SignalSetting.objects.create(
        project=project, signal_type="error", enabled=True, updated_at_ms=1
    )
    TraceSignal.objects.create(
        project=project, signal_type="error", severity="high", details={}, occurred_at_ms=1
    )
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("UPDATE overbae_dataset SET active_id = NULL")
        for table, column in (("cell", "dataset_id"), ("dataset", "id"), ("project", "id")):
            key = project.pk if table == "project" else dataset.pk
            cursor.execute(f"DELETE FROM overbae_{table} WHERE {column} = %s", [key])
    assert not Project.objects.filter(pk=project.pk).exists()
    # What is left belongs to no version and no project, and no query finds it.
    assert CellPart.objects.exists() and not CellPart.objects.filter(cell__rows__gte=0).exists()


def test_a_second_source_never_replaces_the_first(dataset):
    source = dataset.source
    with pytest.raises(land.LandError, match="has a source already"):
        land.land_rows(dataset, [{"text": "other"}])
    rows.verify(source)
    assert dataset.cells.count() == 1
