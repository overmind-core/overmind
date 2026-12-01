"""Experiments: the flow document's rules, a run's lifecycle and the surfaces that drive it."""

from datetime import timedelta

import pytest
from conftest import frozen_dataset
from django.utils import timezone
from mcp_fixtures import call_tool, mcp_context

from overbae.core.errors import InputValidationError
from overbae.models import (
    AssistantInput,
    ConnectorCredential,
    ExperimentRun,
    ExperimentStep,
    ExperimentTrigger,
)
from overbae.services.experiments import document, records, runs, stages, triggers

pytestmark = [pytest.mark.django_db, pytest.mark.covers("experiments")]

ROWS = [{"input": "hi", "expected_output": "hello"}, {"input": "bye", "expected_output": "ciao"}]


def flow(cell, schema=None):
    return {
        "nodes": [
            {"id": "data", "kind": "data", "settings": {"cell": str(cell)}},
            {
                "id": "check",
                "kind": "check_data",
                "inputs": {"data": ["data.data"]},
                "settings": {"schema": schema or {"type": "object", "required": ["input"]}},
            },
        ],
        "outputs": [{"node": "check", "port": "report"}],
    }


@pytest.fixture
def setup(eager, monkeypatch):
    # The experiment's agent is woken, not run: its turn has its own tests.
    from overbae.tasks.assistant import run_turn

    monkeypatch.setattr(run_turn, "delay", lambda *args: None)
    context = mcp_context(["read", "write"])
    dataset = frozen_dataset(context.project, ROWS)
    return context, dataset.active_cell


def test_flow_refuses_type_mismatches_loops_and_early_holdout_reads():
    split = {"id": "split", "kind": "split", "inputs": {"data": ["data.data"]}}
    data = {"id": "data", "kind": "data", "settings": {"cell": "x"}}
    with pytest.raises(InputValidationError, match="takes data, not model"):
        document.normalize(
            {
                "nodes": [
                    {"id": "model", "kind": "model"},
                    {"id": "check", "kind": "check_data", "inputs": {"data": ["model.model"]}},
                ]
            }
        )
    with pytest.raises(InputValidationError, match="loops"):
        document.normalize(
            {
                "nodes": [
                    {"id": "a", "kind": "join", "inputs": {"scores": ["b.scores"]}},
                    {"id": "b", "kind": "join", "inputs": {"scores": ["a.scores"]}},
                ]
            }
        )
    with pytest.raises(InputValidationError, match="only a Qualify stage"):
        document.normalize(
            {
                "nodes": [
                    data,
                    split,
                    {"id": "t", "kind": "train", "inputs": {"data": ["split.final"]}},
                ]
            }
        )
    with pytest.raises(InputValidationError, match="no stage trains or selects after"):
        document.normalize(
            {
                "nodes": [
                    data,
                    split,
                    {"id": "q", "kind": "qualify", "inputs": {"data": ["split.final"]}},
                    {"id": "c", "kind": "compare", "inputs": {"scores": ["q.scores"]}},
                ]
            }
        )
    saved = document.normalize({"nodes": [data, split]})
    edited = document.apply(saved, [{"remove": "data"}])
    assert edited["nodes"][0]["inputs"] == {}
    assert document.problems(edited) == [{"node": "split", "message": "Connect its data input."}]


def test_a_save_over_a_newer_revision_is_refused_and_a_retry_returns_the_first(setup):
    context, cell = setup
    experiment = records.create(context.project, context.user, objective="Clean replies\nmore")
    assert experiment.name == "Clean replies"
    first = records.revise(
        experiment, context.user, document=flow(cell.pk), expected_version=0, request_key="a"
    )
    again = records.revise(
        experiment, context.user, document=flow(cell.pk), expected_version=0, request_key="a"
    )
    assert again.pk == first.pk
    with pytest.raises(InputValidationError, match="Revision 1 was saved after revision 0"):
        records.revise(experiment, context.user, document=flow(cell.pk), expected_version=0)


def test_a_run_executes_reuses_and_tells_the_agent_how_it_ended(setup):
    context, cell = setup
    experiment = records.create(context.project, context.user, document=flow(cell.pk))
    first = runs.start(experiment, context.user, origin="console")
    first.refresh_from_db()
    assert first.state == ExperimentRun.State.COMPLETED
    report = first.result["outputs"][0]["value"]
    assert report == {"rows": 2, "invalid_rows": 0, "errors": []}

    plan = runs.plan(experiment, reuse_run=first.pk)
    assert [entry["action"] for entry in plan["entries"]] == ["reference", "reuse"]
    second = runs.start(
        experiment,
        context.user,
        origin="console",
        reuse_run=first.pk,
        plan_fingerprint=plan["fingerprint"],
    )
    assert second.steps.get(node="check").reused_from.run_id == first.pk

    notices = AssistantInput.objects.filter(
        thread=experiment.assistant_thread, origin=AssistantInput.Origin.RUN
    )
    assert [notice.text for notice in notices] == ["Run 1 completed.", "Run 2 completed."]


def test_a_failed_stage_ends_the_run_incomplete_and_a_retry_runs_it_again(setup):
    context, cell = setup
    experiment = records.create(
        context.project,
        context.user,
        document=flow(cell.pk, {"type": "object", "required": ["missing"]}),
    )
    run = runs.start(experiment, context.user, origin="mcp")
    run.refresh_from_db()
    assert run.state == ExperimentRun.State.UNMET
    assert run.steps.get(node="check").error == "2 of 2 rows break the schema."

    retried = runs.retry(run, context.user)
    assert retried.state == ExperimentRun.State.UNMET
    assert sorted(run.steps.filter(node="check").values_list("attempt", flat=True)) == [1, 2]


def test_a_stop_ends_the_run_and_names_work_it_could_not_stop(setup):
    context, _ = setup
    connector = ConnectorCredential.objects.create(
        project=context.project, name="Langfuse", connector_type="langfuse"
    )
    experiment = records.create(
        context.project,
        context.user,
        document={
            "nodes": [
                {"id": "ingest", "kind": "ingest", "settings": {"connector": str(connector.pk)}}
            ]
        },
    )
    run = runs.plan(experiment)  # the flow is complete
    run = ExperimentRun.objects.create(
        experiment=experiment,
        revision=records.revision(experiment),
        number=1,
        origin="console",
        plan=run["fingerprint"],
        created_by=context.user,
        deadline=timezone.now() + timedelta(hours=1),
    )
    ExperimentStep.objects.create(
        run=run,
        node="ingest",
        state=ExperimentStep.State.RUNNING,
        receipts=[{"kind": "connector_sync", "id": str(connector.pk)}],
    )
    runs.stop(run)
    run.refresh_from_db()
    step = run.steps.get()
    assert run.state == ExperimentRun.State.STOPPED
    assert step.state == ExperimentStep.State.CANCELLED
    assert "cannot be stopped and continues" in step.error


def test_comparison_says_why_no_candidate_was_picked():
    scores = {
        "candidates": [
            {"label": "a", "model": {"base_model": "a"}, "metrics": {"accuracy": 0.7}},
            {"label": "b", "model": {"base_model": "b"}, "metrics": {"accuracy": 0.6}},
        ]
    }
    baseline = {"candidates": [{"label": "base", "metrics": {"accuracy": 0.69}}]}
    settings = {"metric": "accuracy", "min_delta": 0.05}
    assert stages.compare(settings, scores, baseline)["outcome"] == "baseline"
    assert stages.compare({"metric": "accuracy"}, scores, baseline)["selected"]["label"] == "a"
    assert stages.compare({"metric": "loss"}, scores, None)["outcome"] == "insufficient_evidence"
    assert stages.holds(scores["candidates"][0], {"metric": "accuracy", "op": ">=", "value": 0.7})


def test_the_agent_starts_three_runs_before_a_person_asks_again(setup):
    context, cell = setup
    experiment = records.create(context.project, context.user, document=flow(cell.pk))
    for _ in range(runs.AGENT_RUNS):
        runs.start(experiment, context.user, origin="assistant")
    with pytest.raises(InputValidationError, match="ask the user"):
        runs.start(experiment, context.user, origin="assistant")
    runs.start(experiment, context.user, origin="console")
    runs.start(experiment, context.user, origin="assistant")


def test_a_trigger_sends_its_instruction_until_its_sends_run_out(setup):
    context, _ = setup
    experiment = records.create(context.project, context.user)
    trigger = triggers.create(
        experiment,
        context.user,
        kind="schedule",
        instruction="Retrain if worse.",
        hours=1,
        max_sends=1,
    )
    ExperimentTrigger.objects.filter(pk=trigger.pk).update(next_at=timezone.now())
    assert triggers.fire_due() == 1
    ExperimentTrigger.objects.filter(pk=trigger.pk).update(next_at=timezone.now())
    assert triggers.fire_due() == 0
    sent = AssistantInput.objects.get(thread=experiment.assistant_thread)
    assert (sent.origin, sent.text) == (AssistantInput.Origin.TRIGGER, "Retrain if worse.")


def test_mcp_creates_edits_plans_runs_and_reads_an_experiment(setup):
    context, cell = setup
    created = call_tool("create_experiment", {"name": "Replies", "request_key": "create"}, context)
    experiment = created.structuredContent["experiment"]["id"]
    revised = call_tool(
        "revise_experiment",
        {
            "experiment": experiment,
            "expected_version": 0,
            "changes": [{"set": node} for node in flow(cell.pk)["nodes"]],
            "request_key": "revise",
        },
        context,
    )
    assert revised.structuredContent["revision"] == 1
    planned = call_tool("plan_experiment_run", {"experiment": experiment}, context)
    stale = call_tool(
        "start_experiment_run",
        {"experiment": experiment, "plan": "0" * 64, "request_key": "stale"},
        context,
    )
    assert stale.isError
    started = call_tool(
        "start_experiment_run",
        {
            "experiment": experiment,
            "plan": planned.structuredContent["plan"]["fingerprint"],
            "request_key": "start",
        },
        context,
    )
    receipt = started.structuredContent["job"]
    job = call_tool("get_job", {"kind": receipt["kind"], "id": receipt["id"]}, context)
    assert job.structuredContent["status"] == "completed"
    listed = call_tool("list_objects", {"kinds": ["experiment", "experiment_run"]}, context)
    assert {item["kind"] for item in listed.structuredContent["items"]} == {
        "experiment",
        "experiment_run",
    }
