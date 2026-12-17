import time
from datetime import timedelta

import pytest
import time_machine
from django.db import close_old_connections, connection
from django.utils import timezone
from factories import make_capability, make_span
from test_research_experiments import setup_experiment, start
from test_research_triggers import occurrence, payload, settings_for, subscription

from collector import store_spans, stored_spans
from overbae.core.errors import InputValidationError
from overbae.models import (
    ResearchAssignment,
    ResearchExperiment,
    ResearchExperimentTrigger,
    ResearchTriggerEvent,
    ResearchTriggerFire,
)
from overbae.services import (
    experiment_checkpoints,
    experiment_engine,
    research_triggers,
)

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.covers("capacity"),
    pytest.mark.load,
]


def failure_subscription(experiment, user):
    capability = make_capability(experiment.project, "Measured failures")
    response = research_triggers.create(
        experiment,
        user,
        request_key="failures",
        **{
            **settings_for(experiment, kind="failing_traces"),
            "capability": str(capability.pk),
            "threshold": 1,
        },
    )
    return ResearchExperimentTrigger.objects.get(pk=response["id"]), capability


def after_window(project, spans):
    """The moment at which the six-hour window starts with the first of these spans."""
    kept = {span.span_id for span in spans}
    first = min(span.received_at for span in stored_spans(project) if span.span_id in kept)
    return time_machine.travel(first + timedelta(hours=6), tick=False)


def scan_to_completion(trigger):
    ResearchExperimentTrigger.objects.filter(pk=trigger.pk).update(
        next_at=timezone.now() - timedelta(seconds=1)
    )
    for _ in range(20):
        research_triggers.match_source(trigger.pk)
        if not trigger.scans.filter(state="building").exists():
            return trigger.fires.order_by("received_at", "pk").last()
    raise AssertionError("The bounded scan did not settle")


@pytest.mark.usefixtures("trace_collector")
def test_large_healthy_source_makes_bounded_progress_without_starving_another_project():
    experiment, user, _ = setup_experiment()
    trigger, capability = failure_subscription(experiment, user)
    store_spans(
        experiment.project,
        *(make_span(experiment.project, capability=capability, status_code=0) for _ in range(601)),
    )
    other, other_user, _ = setup_experiment()
    cold, _ = subscription(other, other_user, kind="api")
    research_triggers.receive(other, other_user, payload("cold-project"))
    assert research_triggers.match_source(trigger.pk) == 0
    scan = trigger.scans.get()
    assert scan.total == 200 and scan.state == "building"
    assert research_triggers.look(ResearchExperiment.objects.filter(pk=experiment.pk)) == 1
    research_triggers.match_events()
    research_triggers.reconcile()
    assert cold.fires.get().assignment_id is not None
    for _ in range(4):
        research_triggers.match_events()
    scan.refresh_from_db()
    assert scan.state == "completed" and scan.total == 601 and scan.failing == 0
    assert not trigger.fires.exists()


def test_finite_burst_over_two_pages_drains_and_does_not_starve_a_cold_project():
    experiment, user, _ = setup_experiment()
    run = start(experiment, user)
    settings = {
        **settings_for(experiment, kind="api", target="wake", assignment=run),
        "max_sends": None,
    }
    result = research_triggers.create(experiment, user, request_key="burst", **settings)
    trigger = ResearchExperimentTrigger.objects.get(pk=result["id"])
    for index in range(450):
        research_triggers.receive(experiment, user, payload(f"burst-{index}"))
    other, other_user, _ = setup_experiment()
    cold, _ = subscription(other, other_user, kind="api")
    research_triggers.receive(other, other_user, payload("cold-project"))
    for _ in range(4):
        research_triggers.match_events()
    assert trigger.fires.count() == 450
    research_triggers.reconcile()
    assert cold.fires.get().assignment_id is not None
    for _ in range(450):
        research_triggers.reconcile()
        if not trigger.fires.filter(state="pending").exists():
            break
    assert trigger.fires.filter(state="completed", assignment=run).count() == 450
    assert run.events.filter(kind="trigger_evidence").count() == 450
    trigger.refresh_from_db()
    assert trigger.sends == 450
    assert (
        ResearchAssignment.objects.filter(execution_mandate__experiment=str(experiment.pk)).count()
        == 1
    )


@pytest.mark.usefixtures("trace_collector")
def test_large_retained_manifest_pages_exact_evidence_and_suppresses_a_subset():
    experiment, user, _ = setup_experiment()
    trigger, capability = failure_subscription(experiment, user)
    failing = [
        make_span(experiment.project, capability=capability, status_code=2) for _ in range(405)
    ]
    old, recent = failing[:205], failing[205:]
    store_spans(experiment.project, *old)
    time.sleep(0.01)
    store_spans(experiment.project, *recent)
    first = scan_to_completion(trigger)
    assert first.evidence["failing"] == 405 and "manifest" not in first.evidence
    cursor, entries = 0, []
    while cursor is not None:
        result = research_triggers.inspect(
            experiment, evidence_fire=first.pk, evidence_cursor=cursor, limit=73
        )["evidence_page"]
        assert len(result["entries"]) <= 73
        entries.extend(result["entries"])
        cursor = result["next_cursor"]
    assert len({entry["span"] for entry in entries}) == 405
    other, _, _ = setup_experiment()
    with pytest.raises(InputValidationError):
        research_triggers.inspect(other, evidence_fire=first.pk)
    with after_window(experiment.project, recent):
        subset = scan_to_completion(trigger)
        assert subset.pk != first.pk and subset.evidence["failing"] == 200
        assert research_triggers.admit(first.pk).state == "admitted"
        assert research_triggers.admit(subset.pk).reason_code == "unchanged_evidence"


@pytest.mark.usefixtures("trace_collector")
def test_corrupt_oldest_manifest_fails_without_blocking_other_projects():
    experiment, user, _ = setup_experiment()
    trigger, capability = failure_subscription(experiment, user)
    store_spans(
        experiment.project, make_span(experiment.project, capability=capability, status_code=2)
    )
    damaged = occurrence(trigger)
    trigger.scans.get().chunks.update(entries={})
    other, other_user, _ = setup_experiment()
    healthy, _ = subscription(other, other_user)
    occurrence(healthy)
    research_triggers.reconcile()
    damaged.refresh_from_db()
    assert damaged.state == "failed" and damaged.reason_code == "input_unavailable"
    assert not damaged.assignment_id
    assert healthy.fires.get().state == "admitted"
    assert ResearchTriggerFire.objects.filter(state="admitted").count() == 1


def fresh_connection(call, *args):
    close_old_connections()
    try:
        return call(*args)
    finally:
        connection.close()


def finish_source_flow(assignment_id):
    experiment_engine.advance(assignment_id)
    run = ResearchAssignment.objects.get(pk=assignment_id)
    assert run.state == "completed", run.result
    return run


@pytest.mark.load
@pytest.mark.covers("capacity")
@pytest.mark.load
@pytest.mark.covers("capacity")
@pytest.mark.usefixtures("trace_collector")
def test_healthy_page_boundaries_do_not_create_another_failure_occurrence():
    experiment, user, _ = setup_experiment()
    trigger, capability = failure_subscription(experiment, user)
    failing_ids = {f"{index:016x}" for index in (1, 402)}
    healthy, failing = [], []
    for index in range(1, 404):
        span_id = f"{index:016x}"
        span = make_span(
            experiment.project,
            span_id=span_id,
            capability=capability,
            status_code=2 if span_id in failing_ids else 0,
        )
        (failing if span_id in failing_ids else healthy).append(span)
    store_spans(experiment.project, *healthy)
    time.sleep(0.01)
    store_spans(experiment.project, *failing)
    first_fire = scan_to_completion(trigger)
    first = trigger.scans.get()
    assert first.total == 403 and first.failing == 2 and first.pages == 3
    assert set(first.chunks.get(ordinal=0).entries) == {f"{1:016x}"}
    assert set(first.chunks.get(ordinal=2).entries) == {f"{402:016x}"}
    with after_window(experiment.project, failing):
        assert scan_to_completion(trigger).pk == first_fire.pk
    second = trigger.scans.exclude(pk=first.pk).get()
    assert second.total == 2 and second.failing == 2 and second.pages == 1
    assert set(second.chunks.get().entries) == failing_ids
    assert second.fingerprint != first.fingerprint
    assert second.measurement_fingerprint == first.measurement_fingerprint
    assert trigger.fires.count() == 1
    assert research_triggers.admit(first_fire.pk).state == "admitted"
    assert research_triggers.admit(first_fire.pk).assignment_id == trigger.fires.get().assignment_id
    trigger.refresh_from_db()
    assert trigger.sends == 1
    failing[1].eval_attributes = {"score": 0.1}
    store_spans(experiment.project, failing[1])
    with after_window(experiment.project, failing):
        changed = scan_to_completion(trigger)
    assert changed.pk != first_fire.pk and trigger.fires.count() == 2
    assert changed.evidence["failing"] == 2
    assert trigger.scans.exclude(pk__in=[first.pk, second.pk]).get().measurement_fingerprint != (
        first.measurement_fingerprint
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.load
@pytest.mark.covers("capacity")
def test_sustained_trigger_arrivals_keep_bounded_sweeps_truthful_backlog_and_cold_progress(
    time_machine, fake_llm
):
    time_machine.move_to(timezone.now(), tick=False)
    hot, hot_user, _ = setup_experiment()
    cold, cold_user, _ = setup_experiment()
    with experiment_checkpoints.store() as checkpointer:
        checkpointer.setup()

    def subscribe(experiment, user):
        values = settings_for(experiment, kind="api", target="run", authority="act")
        values["max_sends"] = None
        values["configuration"]["revision"] = experiment.version
        response = research_triggers.create(
            experiment, user, request_key="continual-publications", **values
        )
        return ResearchExperimentTrigger.objects.get(pk=response["id"])

    hot_trigger, cold_trigger = subscribe(hot, hot_user), subscribe(cold, cold_user)
    scope = ResearchExperiment.objects.filter(pk__in=[hot.pk, cold.pk])
    hot_events, cold_events, admitted_hot = set(), set(), []
    previous_age = None

    for wave in range(6):
        if wave:
            time_machine.shift(30)
        for index in range(8):
            receipt = research_triggers.receive(
                hot, hot_user, payload(f"continual-hot-{wave}-{index}")
            )
            hot_events.add(receipt["event_id"])
        cold_receipt = research_triggers.receive(cold, cold_user, payload(f"continual-cold-{wave}"))
        cold_events.add(cold_receipt["event_id"])

        # Arrival is eight hot runs per wave, while admission permits one per project.
        # Two bounded matching pages suffice for both sources without an unbounded scan.
        for _ in range(2):
            before = hot_trigger.fires.count() + cold_trigger.fires.count()
            matched = research_triggers.match_events(limit=5, experiments=scope)
            after = hot_trigger.fires.count() + cold_trigger.fires.count()
            assert after - before == matched
            assert 0 <= matched <= 5
        assert hot_trigger.fires.count() == 8 * (wave + 1)
        assert cold_trigger.fires.count() == wave + 1
        next_hot = hot_trigger.fires.filter(state="pending").order_by("received_at", "pk").first()

        assert research_triggers.reconcile(limit=2, experiments=scope) == 2
        hot_active = hot_trigger.fires.get(state="admitted")
        cold_active = cold_trigger.fires.get(state="admitted")
        assert hot_active.pk == next_hot.pk
        assert str(cold_active.event_id) == cold_receipt["event_id"]
        assert hot_active.assignment_id != cold_active.assignment_id
        admitted_hot.append(hot_active.pk)
        hot_trigger.refresh_from_db()
        cold_trigger.refresh_from_db()
        assert hot_trigger.sends == cold_trigger.sends == wave + 1

        metrics = research_triggers.inspect(hot)["metrics"]
        pending = hot_trigger.fires.filter(state="pending")
        oldest = pending.order_by("received_at", "pk").first()
        assert metrics["pending_fires"] == pending.count() == 7 * (wave + 1)
        assert metrics["oldest_pending_fire_seconds"] == pytest.approx(
            (timezone.now() - oldest.received_at).total_seconds()
        )
        if previous_age is not None:
            assert metrics["oldest_pending_fire_seconds"] > previous_age
        previous_age = metrics["oldest_pending_fire_seconds"]
        assert research_triggers.inspect(cold)["metrics"]["pending_fires"] == 0
        assert not fake_llm.requests

        for fire in (hot_active, cold_active):
            completed = finish_source_flow(fire.assignment_id)
            assert completed.project_id == fire.trigger.experiment.project_id
            assert (
                completed.events.filter(kind="trigger_evidence", payload__fire=str(fire.pk)).count()
                == 1
            )
        assert not fake_llm.requests

    assert len(set(admitted_hot)) == 6
    assert hot_trigger.fires.filter(state="pending").count() == 42
    assert previous_age == pytest.approx(150)
    assert {
        str(value) for value in hot_trigger.fires.values_list("event_id", flat=True)
    } == hot_events
    assert {
        str(value) for value in cold_trigger.fires.values_list("event_id", flat=True)
    } == cold_events

    # Stop the producer. The finite admitted backlog must now drain without new identities.
    for _ in range(len(hot_events) + len(cold_events) + 2):
        assert research_triggers.reconcile(limit=2, experiments=scope) <= 2
        for trigger in (hot_trigger, cold_trigger):
            active = list(trigger.fires.filter(state="admitted"))
            assert len(active) <= 1
            for fire in active:
                finish_source_flow(fire.assignment_id)
        if (
            not hot_trigger.fires.filter(state__in=["pending", "admitted"]).exists()
            and not cold_trigger.fires.filter(state__in=["pending", "admitted"]).exists()
        ):
            break
    assert hot_trigger.fires.filter(state="completed").count() == len(hot_events) == 48
    assert cold_trigger.fires.filter(state="completed").count() == len(cold_events) == 6
    assert hot_trigger.fires.values("assignment_id").distinct().count() == 48
    assert cold_trigger.fires.values("assignment_id").distinct().count() == 6
    hot_trigger.refresh_from_db()
    cold_trigger.refresh_from_db()
    assert hot_trigger.sends == 48 and cold_trigger.sends == 6
    assert ResearchTriggerEvent.objects.filter(experiment__in=scope).count() == 54
    assert research_triggers.inspect(hot)["metrics"]["pending_fires"] == 0
    assert research_triggers.inspect(hot)["metrics"]["oldest_pending_fire_seconds"] is None
    assert not fake_llm.requests
