"""A binding on a trace selection adds the traces that came since its last look."""

import json
import time
import uuid
from datetime import UTC, datetime
from functools import partial

import pytest
import time_machine
from django.test import override_settings
from factories import make_capability

from overbae.core.errors import DatasetError
from overbae.models import Dataset, TelemetryInbox
from overbae.services.datasets import (
    frames,
    land,
    lifecycle,
    live_traces,
    pipeline_bindings,
    pipeline_run,
    store,
    use,
)
from tests.test_pipeline_part_reuse import Flow, counts
from tests.test_reusable_workshop_journey import call, workspace
from tests.workshop_script_fixtures import execute_fixture, retained_package, select_script

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("data-logic")]

COLLECTOR = "http://collector.test"
START_NS = 1_700_000_000_000_000_000
SELECTION = {"filters": {"service_name": "incoming"}}
A, B, C, D, E = (letter * 32 for letter in "abcde")


class Collector:
    """Answers with the traces it was sent, by the time their last span arrived."""

    def __init__(self, scripted):
        self.traces, self.read, self.away = {}, [], False
        # The capability that a trace invokes, more than once.
        self.invoked = {}
        scripted(COLLECTOR).then(self.answer)

    def send(self, trace, duration_ms, at=None, service="incoming"):
        self.traces[trace] = (int((at or time.time()) * 1000), duration_ms, service)

    def answer(self, call):
        asked = call.json
        if self.away:
            return 503, {"content-type": "application/json"}, b'{"message": "Try again."}'
        if call.path.endswith("ReadSpans"):
            self.read += asked["traceIds"]
            spans = [span for trace in asked["traceIds"] for span in self.spans(trace)]
            body = {"spans": spans, "idsRead": len(asked["traceIds"])}
        else:
            first = int(asked.get("lastReceivedMsGte", 0))
            last = int(asked.get("lastReceivedMsLt", time.time() * 1000 + 1))
            found = [
                trace
                for trace, (at, _, service) in self.traces.items()
                if first <= at < last and service in asked.get("serviceNames", [service])
            ]
            body = {"traceIds": found[: asked["pageSize"]], "traceCount": str(len(found))}
        return 200, {"content-type": "application/json"}, json.dumps(body).encode()

    def spans(self, trace):
        invoked = self.invoked.get(trace)
        return [
            {
                "spanId": f"{trace[:15]}{number}",
                "traceId": trace,
                "name": "run",
                "startTimeNs": str(START_NS),
                "endTimeNs": str(START_NS + self.traces[trace][1] * 1_000_000),
                "spanType": "entry_point",
                "attributes": {"overmind.capability.id": invoked} if invoked else {},
            }
            for number in range(2 if invoked else 1)
        ]


def held(cell):
    return sorted(
        (row["source_row"], row["trace_id"][0], row["duration_ms"])
        for row in store.iter_rows(frames.of(cell))
    )


@override_settings(OTEL_URL=COLLECTOR)
def test_a_pipeline_reads_the_traces_that_came_or_changed(scripted):
    collector, flow = Collector(scripted), Flow(1)
    recipe = call(
        flow.context,
        "save_dataset_pipeline",
        name="Projection",
        request_key="recipe",
        package=retained_package(
            flow.project,
            flow.context.user,
            [select_script(["trace_id", "duration_ms"], batch_rows=10)],
        ),
    )["pipeline"]
    binding = call(
        flow.context,
        "save_dataset_pipeline_binding",
        dataset=str(flow.prepared.pk),
        pipeline=recipe["id"],
        trace_source=SELECTION,
        request_key="binding",
    )["binding"]

    def look():
        run = pipeline_bindings.advance(flow.project, binding["id"], manual=True)
        if run:
            pipeline_run.execute(run.pk, script_executor=execute_fixture)
            run.refresh_from_db()
        return run

    with time_machine.travel(datetime.now(UTC), tick=False) as clock:
        collector.send(A, 1)
        collector.send(B, 2)
        assert look() is None
        clock.shift(61)
        first = look()
        assert counts(first) == [(2, 0)] and held(first.source) == [(0, "a", 1), (1, "b", 2)]
        collector.send(C, 3)
        collector.send(A, 11)
        clock.shift(61)
        collector.read.clear()
        second = look()
        assert sorted(collector.read) == [A, C]
        assert held(second.source) == [(1, "b", 2), (2, "a", 11), (3, "c", 3)]
        assert second.source.note == "2 rows added, 1 removed"
        assert look() is None
        collector.send(B, 2, service="elsewhere")
        clock.shift(61)
        assert held(look().source) == [(2, "a", 11), (3, "c", 3)]
        # More traces than one slice, and more than that in one millisecond.
        together, count = live_traces.SLICE + 100, 2 * live_traces.SLICE + 300
        for index in range(count):
            later = 0 if index < together else index / 1000
            collector.send(uuid.uuid4().hex, 7, at=time.time() + later)
        clock.shift(90)
        last = look().source
        assert last.rows == 2 + count
        assert len({row for row, *_ in held(last)}) == last.rows


@override_settings(OTEL_URL=COLLECTOR)
def test_a_trace_dataset_takes_the_new_traces_of_its_own_selection(scripted):
    collector = Collector(scripted)
    project, client, context = workspace()
    dataset = Dataset.objects.create(project=project, name="Live")

    def look():
        dataset.pipeline_bindings.update(next_check_at=None)
        pipeline_bindings.follow(binding["id"])
        dataset.refresh_from_db()
        return dataset.active_cell

    with time_machine.travel(datetime.now(UTC), tick=False) as clock:
        collector.send(A, 1)
        clock.shift(120)
        Dataset.objects.filter(pk=dataset.pk).update(created_at=datetime.now(UTC))
        dataset.refresh_from_db()
        land.land_traces(dataset, SELECTION, user=context.user)
        binding = call(
            context,
            "save_dataset_pipeline_binding",
            dataset=str(dataset.pk),
            trigger="scheduled",
            request_key="live",
        )["binding"]
        call(
            context,
            "set_dataset_pipeline_binding_state",
            binding=binding["id"],
            expected_version=1,
            enabled=True,
        )
        collector.read.clear()
        landed = look()
        assert landed.position == 0 and not collector.read
        collector.send(B, 2)
        clock.shift(61)
        used = look()
        assert held(used) == [(0, "a", 1), (1, "b", 2)] and collector.read == [B]
        shown = client.get(f"/api/datasets/{dataset.pk}/").json()
        assert shown["active"] == str(used.pk)
        assert client.get(f"/api/datasets/{dataset.pk}/preparation/").status_code == 200
        use.freeze(used)
        clock.shift(4000)
        collector.send(C, 3)
        clock.shift(61)
        unused = look()
        clock.shift(1)
        collector.away = True
        with pytest.raises(DatasetError):
            look()
        collector.away = False
        assert dataset.pipeline_bindings.filter(enabled=True, error="").exists()

        # An export that came before D is not stored yet, so nothing after it is taken.
        waiting = TelemetryInbox.objects.create(
            project_id=project.pk,
            kind=TelemetryInbox.Kind.TRACES,
            payload=b"",
            bytes=0,
            received_at_ms=int(time.time() * 1000),
        )
        clock.shift(1)
        collector.send(D, 4)
        clock.shift(4000)
        assert look() == unused
        waiting.delete()
        latest = look()
        assert [trace for _, trace, _ in held(latest)] == ["a", "b", "c", "d"]
        # It had no newer one beside it until now, so whoever reads it still finds it.
        assert dataset.cells.filter(pk=unused.pk).exists()

        # A trace is deleted, and another one matches by now. No span of them came since.
        del collector.traces[B]
        collector.send(E, 5, at=time.time() - 5000)
        clock.shift(4000)
        assert look() == latest
        live_traces.read_again(project.pk)
        assert sorted(trace for _, trace, _ in held(look())) == ["a", "c", "d", "e"]
        positions = list(dataset.cells.values_list("position", flat=True))
        assert positions == [0, used.position, latest.position, dataset.active_cell.position]

        lifecycle.set_active(dataset, landed)
        look()
        stopped = dataset.pipeline_bindings.get()
        assert not stopped.enabled and "was not made by adding traces" in stopped.error


@override_settings(OTEL_URL=COLLECTOR)
def test_a_trace_that_no_row_can_show_does_not_stop_the_others(scripted):
    collector = Collector(scripted)
    project, _, context = workspace()
    capability = str(make_capability(project).pk)
    dataset = Dataset.objects.create(project=project, name="Live")
    selection = {**SELECTION, "preferred_capability_id": capability}
    with time_machine.travel(datetime.now(UTC), tick=False) as clock:
        collector.send(A, 1)
        clock.shift(120)
        land.land_traces(dataset, selection, user=context.user)
        binding = pipeline_bindings.save(
            project, context.user, dataset=dataset.pk, request_key="live"
        )
        collector.send(B, 2)
        collector.invoked[B] = capability
        collector.send(C, 3)
        clock.shift(61)
        version = pipeline_bindings.advance(project, binding.pk, manual=True)
        assert held(version) == [(0, "a", 1), (1, "c", 3)]
        assert version.note == "1 rows added, 0 removed, 1 traces unreadable"
        assert pipeline_bindings.advance(project, binding.pk, manual=True) is None


def test_a_dataset_that_holds_a_part_of_what_matches_does_not_grow():
    project, _, context = workspace()
    traces = Dataset.SourceKind.TRACES
    for name, kind, spec in (
        ("uploaded", Dataset.SourceKind.FILE, {}),
        ("some traces", traces, {"trace_ids": [A]}),
        ("the newest", traces, {**SELECTION, "limit": 5}),
        ("half of a split", traces, {**SELECTION, "split": {"role": "train"}}),
    ):
        dataset = Dataset.objects.create(
            project=project, name=name, source_kind=kind, source_spec=spec
        )
        with pytest.raises(DatasetError, match="Only a dataset made from filters or a search"):
            pipeline_bindings.save(project, context.user, dataset=dataset.pk, request_key=name)
    for source in ({"trace_ids": [A]}, {**SELECTION, "limit": 5}):
        with pytest.raises(DatasetError, match="Give filters or a search"):
            live_traces.follow(source)


def test_a_binding_that_moves_to_another_dataset_starts_again():
    flow = Flow(1)
    recipe = flow.save(select_script(["value"], batch_rows=10))
    fields = {"pipeline": recipe["id"], "trace_source": SELECTION, "request_key": "binding"}
    save = partial(pipeline_bindings.save, flow.project, flow.context.user, **fields)
    binding = save(dataset=flow.prepared.pk)
    binding.taken_until = 5
    binding.save(update_fields=["taken_until"])
    again = save(
        dataset=flow.prepared.pk, interval_seconds=90, binding=binding.pk, expected_version=1
    )
    assert again.taken_until == 5
    moved = save(dataset=flow.dataset(0).pk, binding=binding.pk, expected_version=2)
    assert moved.taken_until == 0
