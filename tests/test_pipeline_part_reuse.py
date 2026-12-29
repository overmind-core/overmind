"""A step that treats each row alone computes each part of its source once."""

from itertools import count

import pytest

from overbae.models import Cell, DatasetPipelineRun
from overbae.services.datasets import (
    frames,
    lineage,
    measure,
    paths,
    pipeline_run,
    pipeline_runner,
    store,
)
from tests.test_dataset_frames import appended
from tests.test_reusable_workshop_journey import call, source, workspace
from tests.workshop_script_fixtures import execute_fixture, retained_package, script_step

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("data-logic")]


def step(body, **settings):
    code = f"def transform(rows, parameters):\n    for row in rows:\n        {body}\n"
    return script_step(code, columns=["value"], **{"batch_rows": 10, **settings})


KEEP = step("yield row")
DOUBLE = step("yield {**row, 'value': row['value'] * 2}")
TWICE = step("yield from (dict(row), dict(row))")


class Flow:
    """A dataset that grows, and another that its versions are prepared in."""

    def __init__(self, *values):
        self.keys = map("request-{}".format, count())
        self.project, self.client, self.context = workspace()
        self.incoming = self.dataset(*values)
        self.prepared = self.dataset(0)

    def dataset(self, *values):
        rows = [{"value": value} for value in values]
        return source(self.client, self.project, next(self.keys), rows)

    def grow(self, *values, dataset=None):
        """The next version, with the values in a part of their own."""
        dataset = dataset or self.incoming
        first = frames.next_source_row(dataset)
        rows = [{"value": value, "source_row": first + i} for i, value in enumerate(values)]
        with frames.staging(dataset.pk) as directory:
            return appended(dataset, directory, dataset.chain[-1], rows)

    def save(self, *steps, **settings):
        return call(
            self.context,
            "save_dataset_pipeline",
            name="Recipe",
            request_key=next(self.keys),
            package=retained_package(self.project, self.context.user, steps, **settings),
        )["pipeline"]

    def run(self, recipe, cell, dataset=None, executor=execute_fixture, **settings):
        """The run on ``cell``, and the values that each execution of a script read."""
        started = call(
            self.context,
            "run_dataset_pipeline",
            dataset=str((dataset or self.prepared).pk),
            pipeline=recipe["id"],
            source_cell=str(cell.pk),
            source_fingerprint=cell.fingerprint,
            request_key=next(self.keys),
            **settings,
        )
        read = []

        def script(run, index, frame, *rest):
            read.append([row["value"] for row in store.iter_rows(frame)])
            return executor(run, index, frame, *rest)

        pipeline_run.execute(started["run"]["id"], script_executor=script)
        return DatasetPipelineRun.objects.get(pk=started["run"]["id"]), read

    def clean(self, recipe, cell, **settings):
        """The version that a dataset without an earlier run gets."""
        return self.run(recipe, cell, self.dataset(0), **settings)[0].output


def counts(run):
    assert run.state == "completed", run.error
    return [(step["rows_computed"], step["rows_reused"]) for step in run.result["steps"]]


def content(cell):
    frame = frames.of(cell)
    return list(store.iter_rows(frame)), list(lineage.read(frame))


@pytest.mark.parametrize("steps", [[DOUBLE, DOUBLE], [TWICE, TWICE]], ids=["map", "add rows"])
def test_only_the_rows_that_a_source_gained_are_computed(steps):
    flow = Flow(1, 2)
    recipe = flow.save(*steps)
    first, read = flow.run(recipe, flow.incoming.active_cell)
    assert len(read) == 2 and counts(first) == [(2, 0), (len(read[1]), 0)]
    grown = flow.grow(3)
    second, read = flow.run(recipe, grown)
    assert read[0] == [3] and set(read[1]).isdisjoint({1, 2})
    assert counts(second) == [(1, 2), (len(read[1]), 2 * len(read[1]))]
    kept, added = frames.of(second.output).parts
    assert kept.path == frames.of(first.output).parts[0].path
    clean = flow.clean(recipe, grown)
    assert second.output.fingerprint == clean.fingerprint
    assert content(second.output) == content(clean)
    # The same source again: a version like the last one, and no script is executed.
    third, read = flow.run(recipe, grown)
    assert read == [] and [computed for computed, _ in counts(third)] == [0, 0]
    assert third.output_id != second.output_id
    assert third.output.fingerprint == clean.fingerprint


@pytest.mark.parametrize(
    ("before", "after", "computed"),
    [
        ([KEEP, DOUBLE], [KEEP, TWICE], [0, 3]),
        ([KEEP, DOUBLE], [DOUBLE, DOUBLE], [3, 3]),
        ([KEEP], [KEEP | {"batch_rows": 9}], [3]),
        ([KEEP], [KEEP | {"batch_rows": None}], [3]),
    ],
    ids=["a later script", "an earlier script", "the batches", "no batches"],
)
def test_a_step_that_changed_computes_every_row(before, after, computed):
    flow = Flow(1, 2)
    grown = flow.grow(3)
    flow.run(flow.save(*before), grown)
    after = [{key: value for key, value in step.items() if value is not None} for step in after]
    recipe = flow.save(*after)
    run, _ = flow.run(recipe, grown)
    assert [count for count, _ in counts(run)] == computed
    assert content(run.output) == content(flow.clean(recipe, grown))


def test_other_parameters_and_the_code_that_a_step_names_compute_every_row():
    flow = Flow(1, 2)
    source_cell = flow.incoming.active_cell
    times = step("yield {**row, 'value': row['value'] * parameters['times']}")
    recipe = flow.save(times, parameters={"times": "integer"})
    for factor, expected in ((2, (2, 0)), (3, (2, 0)), (2, (0, 2))):
        run, _ = flow.run(recipe, source_cell, parameters={"times": factor})
        assert counts(run) == [expected]
        assert [row["value"] for row in content(run.output)[0]] == [factor, 2 * factor]
    # The first step names the file of the second one.
    named = step("yield row  # as step_1 does")
    flow.run(flow.save(named, KEEP), source_cell)
    run, _ = flow.run(flow.save(named, DOUBLE), source_cell)
    assert counts(run) == [(2, 0), (2, 0)]


def test_a_step_over_the_whole_population_reads_every_row_each_time():
    flow = Flow(2, 1)
    ranked = script_step(
        "def transform(rows, parameters):\n    yield from sorted(rows, key=lambda row: row['value'])\n",
        columns=["value"],
    )
    recipe = flow.save(KEEP, ranked)
    flow.run(recipe, flow.incoming.active_cell)
    run, read = flow.run(recipe, flow.grow(0))
    assert read == [[0], [2, 1, 0]] and counts(run) == [(1, 2), (3, 0)]
    assert [row["value"] for row in content(run.output)[0]] == [0, 1, 2]


def test_rows_that_a_filter_dropped_are_not_read_again():
    flow = Flow(1, 3)
    recipe = flow.save(step("if row['value'] % 2 == 0: yield row"))
    first, _ = flow.run(recipe, flow.incoming.active_cell)
    assert first.output.rows == 0
    flow.run(recipe, flow.grow(5))
    grown = flow.grow(7)
    run, read = flow.run(recipe, grown)
    assert read == [[7]] and counts(run) == [(1, 3)] and run.output.rows == 0
    grown = flow.grow(8)
    run, _ = flow.run(recipe, grown)
    assert [row["value"] for row in content(run.output)[0]] == [8]
    assert run.output.fingerprint == flow.clean(recipe, grown).fingerprint


def test_a_value_that_changes_the_type_of_a_column_computes_every_row():
    flow = Flow(1, 2)
    recipe = flow.save(step("yield {**row, 'share': 1 if row['value'] == 1 else row['value'] / 4}"))
    flow.run(recipe, flow.incoming.active_cell)
    text = flow.save(
        step(
            "yield {**row, 'share': 'none' if row['value'] == 3 else 1 if row['value'] == 1 else 0.5}"
        )
    )
    flow.run(text, flow.incoming.active_cell)
    grown = flow.grow(3)
    run, _ = flow.run(text, grown)
    # The first version stores 1 as 1.0, and a column of numbers and texts tells them apart.
    assert [row["share"] for row in content(run.output)[0]] == [1, 0.5, "none"]
    assert counts(run) == [(3, 0)]
    assert run.output.fingerprint == flow.clean(text, grown).fingerprint


def test_two_versions_that_gave_one_number_to_their_added_rows_are_not_joined():
    flow = Flow(1)
    recipe = flow.save(TWICE)
    first, grown = flow.incoming.active_cell, flow.grow(5)
    last = Cell.objects.create(dataset=flow.incoming, position=grown.position + 1, title="Last")
    measure.publish(flow.incoming, last, store.Frame(frames.of(grown).parts[1:]))
    added = [content(flow.run(recipe, cell)[0].output)[0][1] for cell in (first, last)]
    assert added[0]["source_row"] == added[1]["source_row"]
    run, _ = flow.run(recipe, grown)
    assert counts(run) == [(2, 0)]
    assert run.output.fingerprint == flow.clean(recipe, grown).fingerprint


def test_an_output_that_was_lost_is_computed_and_a_damaged_source_is_refused():
    flow = Flow(1, 2)
    recipe = flow.save(DOUBLE)
    grown = flow.grow(3)
    first, _ = flow.run(recipe, grown)
    _, computed = frames.of(first.output).parts
    whole = computed.path.read_bytes()
    keys = paths.keys_path(computed.path)
    for damage in (
        computed.path.unlink,
        lambda: computed.path.write_bytes(bytes(reversed(whole))),
        keys.unlink,
        lambda: keys.write_bytes(b"damage"),
    ):
        damage()
        again, read = flow.run(recipe, grown)
        assert read == [[3]] and counts(again) == [(1, 2)]
        # The damaged file is whole again, for each version that lists it.
        assert computed.path.read_bytes() == whole
        assert content(again.output) == content(first.output)
        assert counts(flow.run(recipe, grown)[0]) == [(0, 3)]
    source_part = frames.of(grown).parts[1].path
    source_part.write_bytes(source_part.read_bytes() + b"damage")
    refused, read = flow.run(flow.save(KEEP), grown)
    assert refused.state == "failed" and "have changed" in refused.error
    assert read == [] and refused.output is None


def test_only_the_version_of_a_run_stands_for_what_its_step_computed():
    flow = Flow(1, 2)
    recipe = flow.save(DOUBLE)
    first, _ = flow.run(recipe, flow.incoming.active_cell)
    flow.prepared.refresh_from_db()
    grown = flow.grow(9, dataset=flow.prepared)
    kept, _ = frames.of(grown).parts
    [computed] = frames.of(first.output).parts
    assert kept.path == computed.path and computed.origin and not kept.origin
    second, _ = flow.run(recipe, flow.incoming.active_cell)
    assert counts(second) == [(0, 2)] and content(second.output) == content(first.output)


def test_the_sandbox_runs_once_for_each_part_and_the_receipt_adds_them_up():
    flow = Flow(1, 2, 3)
    recipe = flow.save(DOUBLE | {"batch_rows": 2})
    run, _ = flow.run(recipe, flow.grow(4), executor=pipeline_runner.execute_script)
    assert [row["value"] for row in content(run.output)[0]] == [2, 4, 6, 8]
    [receipt] = run.result["steps"]
    assert receipt["batches"] == {"completed": 3, "total": 3} and receipt["exit_code"] == 0
    runtime = receipt["runtime"]
    assert runtime["seconds"] >= sum(runtime["stage_seconds"].values()) - 0.01
