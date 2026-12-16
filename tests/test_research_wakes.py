from copy import deepcopy

import pytest
from factories import make_project, make_user
from job_queue import queued

from overbae.models import ResearchAssignment
from overbae.services import (
    research,
    research_agent,
    research_workspace,
)
from overbae.tasks.research import advance, follow_run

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


def woken(run, *, distinct=True):
    """The run's agents that a queued job will wake."""
    own = set(map(str, run.agents.values_list("pk", flat=True)))
    sent = [job["agent_id"] for job in queued(advance) if job["agent_id"] in own]
    return set(sent) if distinct else sent


@pytest.mark.covers("recovery")
def test_a_cleaned_up_run_is_left_alone_until_it_is_resumed():
    run = assignment()
    research.stop(run)
    research_agent.reconcile(run)
    run.refresh_from_db()
    assert run.state == "cancelled" and run.cleanup_completed_at is not None
    completed = run.cleanup_completed_at
    research_agent.reconcile(run)
    run.refresh_from_db()
    assert run.cleanup_completed_at == completed

    resumed = research.resume(run, request_key="continue-cleaned-run", instructions="Continue")
    assert resumed.state == "running" and resumed.cleanup_completed_at is None
    assert {"assignment_id": str(run.pk)} in queued(follow_run)
    assert follow_run(str(run.pk)) == 15 and woken(run)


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


def test_evidence_wakes_every_agent_of_its_run():
    run = assignment()
    queued_before = len(queued(advance))
    research.event(run, "measurement", {"step": 1})
    assert len(queued(advance)) == queued_before + run.agents.count()
    assert woken(run) == set(map(str, run.agents.values_list("pk", flat=True)))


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
    ResearchAssignment.objects.filter(pk=child.pk).update(state="completed")
    child.refresh_from_db()
    before = [len(woken(run, distinct=False)) for run in (parent, child)]
    research.event(child, "completed", {})
    after = [len(woken(run, distinct=False)) for run in (parent, child)]
    assert after[0] > before[0] and after[1] == before[1]


@pytest.mark.covers("recovery")
def test_a_stop_is_tried_again_until_the_provider_confirms_it(fake_modal, caplog):
    stopped = assignment()
    lead = stopped.agents.get(parent__isnull=True)
    fake_modal.sandbox_create_error = TimeoutError("Creation acknowledgement lost")
    with pytest.raises(TimeoutError):
        research_workspace.attach(lead)
    lead.refresh_from_db()
    original = deepcopy(lead.workspace)
    assert original["creation_started"] and not original.get("sandbox")
    sandbox = next(iter(fake_modal.sandboxes.values()))
    assert sandbox.options["name"] == original["name"]
    fake_modal.sandbox_create_error = None
    fake_modal.sandbox_lookup_error = TimeoutError("Provider lookup unavailable")
    research.stop(stopped)

    for _ in range(2):
        assert follow_run(str(stopped.pk)) == 2
        stopped.refresh_from_db()
        lead.refresh_from_db()
        assert stopped.state == "stopping" and stopped.cleanup_completed_at is None
        assert lead.workspace == original
        assert len(fake_modal.sandboxes) == 1 and sandbox.exit_code is None
    failures = [record for record in caplog.records if record.name == "overbae.tasks.research"]
    assert len(failures) == 2

    fake_modal.sandbox_lookup_error = None
    assert follow_run(str(stopped.pk)) is None
    stopped.refresh_from_db()
    lead.refresh_from_db()
    assert stopped.state == "cancelled" and stopped.cleanup_completed_at is not None
    assert lead.workspace["sandbox"] == sandbox.object_id
    assert lead.workspace["stopped_at"] and sandbox.exit_code == 137
    assert {key: lead.workspace[key] for key in ("name", "environment", "lease", "generation")} == {
        key: original[key] for key in ("name", "environment", "lease", "generation")
    }
    assert len(fake_modal.sandboxes) == 1


@pytest.mark.covers("recovery")
def test_a_look_wakes_an_agent_whose_worker_never_saw_its_evidence():
    run = assignment()
    waiting = research_agent.lease(run.agents.get(parent__isnull=True).pk)
    research_agent.yield_turn(waiting, "Waiting for source evidence")
    waiting.refresh_from_db()
    assert waiting.state == "waiting" and not research_agent.wake_needed(waiting)
    research.event(run, "trigger_evidence", {"result": "A new retained measurement"})
    follow_run(str(run.pk))
    assert {"agent_id": str(waiting.pk), "wake": True} in queued(advance)
