from unittest.mock import patch

import pytest
from django.db import transaction
from factories import make_project, make_user
from test_training_execution import event
from test_training_live_campaign import active_campaign

from overbae.models import ResearchAgent, ResearchWake
from overbae.services import research, research_agent, research_wakes, training_execution
from overbae.tasks.research import reconcile

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


def assignment():
    user = make_user()
    return research.create(
        make_project(member=user),
        user=user,
        request_key="wake",
        objective="Inspect retained experiment evidence",
        task={"deliverable": "A retained report"},
        budget={},
    )


def test_benchmark_progress_waits_for_a_result_or_failure():
    benchmark = {
        "id": "retained",
        "state": "preparing",
        "stages": {"prepare": {"state": "running"}},
        "costs": {},
    }
    before = research_agent.evidence_identity({"benchmarks": [benchmark]})
    benchmark.update(
        state="predicting",
        stages={"prepare": {"state": "completed"}, "predict": {"state": "running"}},
        costs={"estimated_usd": 0.2},
    )
    assert research_agent.evidence_identity({"benchmarks": [benchmark]}) == before
    benchmark["stages"]["predict"]["error"] = "Worker failed"
    assert research_agent.evidence_identity({"benchmarks": [benchmark]}) != before
    benchmark.update(state="completed", stages={}, results={"completion": {"status": "complete"}})
    assert research_agent.evidence_identity({"benchmarks": [benchmark]}) != before


def test_notifications_coalesce_and_a_later_event_is_delivered():
    run = assignment()
    expected = {str(value) for value in run.agents.values_list("pk", flat=True)}
    with patch("overbae.tasks.research.advance.delay") as sent:
        research.event(run, "measurement", {"step": 1})
        research.event(run, "measurement", {"step": 2})
        research_wakes.deliver()
        assert {call.args[0] for call in sent.call_args_list} == expected
        assert sent.call_count == len(expected)
        research_wakes.deliver()
        assert sent.call_count == len(expected)
        research.event(run, "measurement", {"step": 3})
        research_wakes.deliver()
        assert sent.call_count == 2 * len(expected)


def test_broker_failure_leaves_a_durable_pending_wake():
    run = assignment()
    with (
        patch("overbae.tasks.research.advance.delay", side_effect=ConnectionError("broker")),
        pytest.raises(ConnectionError),
    ):
        research_wakes.deliver()
    wake = ResearchWake.objects.get(assignment=run)
    assert wake.generation > wake.delivered_generation
    with patch("overbae.tasks.research.advance.delay") as sent:
        research_wakes.deliver()
        assert sent.called
    wake.refresh_from_db()
    assert wake.generation == wake.delivered_generation


def test_rolled_back_evidence_cannot_publish_a_wake():
    run = assignment()
    generation = ResearchWake.objects.get(assignment=run).generation
    with pytest.raises(ValueError), transaction.atomic():
        research.event(run, "measurement", {"step": 99})
        raise ValueError("reject evidence")
    assert ResearchWake.objects.get(assignment=run).generation == generation
    assert not run.events.filter(payload__step=99).exists()


def test_completed_child_wakes_its_controller_without_restarting_the_child():
    parent = assignment()
    child = research.create(
        parent.project,
        user=parent.created_by,
        request_key="child",
        objective="Inspect data",
        task={"controller_assignment": str(parent.pk)},
        budget={},
    )
    with patch("overbae.tasks.research.advance.delay"):
        research_wakes.deliver()
    child.state = "completed"
    child.save(update_fields=["state"])
    research.event(child, "completed", {})
    with patch("overbae.tasks.research.advance.delay") as sent:
        research_wakes.deliver()
        assert {call.args[0] for call in sent.call_args_list} == {
            str(value) for value in parent.agents.values_list("pk", flat=True)
        }


def test_recovery_scan_does_not_starve_owners_after_the_first_batch():
    run = assignment()
    ResearchAgent.objects.bulk_create(
        [
            ResearchAgent(
                assignment=run,
                request_key=f"recovery-{index}",
                fingerprint=str(index).zfill(64),
                task="Wait for retained evidence",
                state="waiting",
            )
            for index in range(105)
        ]
    )
    ResearchWake.objects.all().delete()
    with patch("overbae.tasks.research.advance.delay") as sent:
        reconcile()
    assert {call.args[0] for call in sent.call_args_list} == {
        str(value) for value in run.agents.values_list("pk", flat=True)
    }


def test_live_fault_wakes_once_and_survives_reloading_without_heartbeat_noise(settings, tmp_path):
    campaign, execution = active_campaign(settings, tmp_path)
    run = research.create(
        campaign.project,
        user=campaign.created_by,
        request_key="active-observer",
        objective="Investigate execution faults while training continues",
        task={"deliverable": "Retained remediation evidence"},
        budget={},
    )
    campaign.research_assignment = run
    campaign.save(update_fields=["research_assignment"])
    before = research_agent.training_evidence(campaign)
    wake = ResearchWake.objects.get(assignment=run)
    generation = wake.generation
    healthy = event(2, "health", {"code": "healthy"})
    training_execution.observe(execution, generation=1, events=[healthy])
    wake.refresh_from_db()
    assert wake.generation == generation
    assert research_agent.training_evidence(campaign) == before
    failure = event(
        3, "health", {"code": "checkpoint_write_failed", "message": "Storage unavailable"}
    )
    training_execution.observe(execution, generation=1, events=[failure])
    wake.refresh_from_db()
    assert wake.generation == generation + 1
    campaign.refresh_from_db()
    changed = research_agent.training_evidence(campaign)
    assert changed != before
    training_execution.observe(execution, generation=1, events=[failure])
    training_execution.observe(
        execution,
        generation=1,
        events=[event(4, "health", failure["payload"]), event(5, "heartbeat", {})],
    )
    wake.refresh_from_db()
    assert wake.generation == generation + 1
    assert research_agent.training_evidence(campaign) == changed
    training_execution.observe(
        execution,
        generation=1,
        events=[
            event(6, "health", {"code": "healthy"}),
            event(7, "health", failure["payload"]),
        ],
    )
    wake.refresh_from_db()
    assert wake.generation == generation + 2
    assert research_agent.training_evidence(campaign) != changed
    training_execution.observe(
        execution, generation=1, events=[event(8, "health", {"code": "healthy"})]
    )
    recovered = research_agent.training_evidence(campaign)
    training_execution.observe(
        execution,
        generation=1,
        events=[event(9, "health", failure["payload"]), event(10, "health", {"code": "healthy"})],
    )
    wake.refresh_from_db()
    assert wake.generation == generation + 4
    assert research_agent.training_evidence(campaign) != recovered
    execution.refresh_from_db()
    assert execution.state == "running"
