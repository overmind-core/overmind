"""Experiments: the flow document's rules, a run's lifecycle and the surfaces that drive it."""

import dataclasses
import re
import uuid
from datetime import timedelta

import pytest
from conftest import frozen_dataset
from django.utils import timezone
from factories import make_matrix_row
from mcp_fixtures import call_tool, mcp_context

from overbae.core.errors import InputValidationError
from overbae.models import (
    AssistantInput,
    Cell,
    ConnectorCredential,
    EvalRun,
    EvalRunRow,
    ExperimentRun,
    ExperimentStep,
    ExperimentTrigger,
)
from overbae.services.experiments import (
    describe,
    document,
    failures,
    operator,
    records,
    runs,
    stages,
    triggers,
)

pytestmark = [pytest.mark.django_db, pytest.mark.covers("experiments")]

CELL = str(uuid.uuid4())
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
    data = {"id": "data", "kind": "data", "settings": {"cell": CELL}}
    # A malformed protected mark is dropped, not a server error.
    assert document.normalize({"nodes": [{**data, "protected": 1}]})["nodes"][0]["protected"] == []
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
    step = run.steps.get(node="check")
    assert step.error == "2 of 2 rows break the schema."
    assert step.report["failure"] == {"code": "check_failed", "retryable": False}
    assert step.report["tool"] is None and step.report["duration_seconds"] >= 0
    described = {item["node"]: item for item in describe.run(run)["steps"]}
    assert described["check"]["report"] == step.report
    notice = AssistantInput.objects.get(thread=experiment.assistant_thread, origin="run")
    assert "- check (check_failed, not retryable): 2 of 2 rows" in notice.text

    retried = runs.retry(run, context.user)
    assert retried.state == ExperimentRun.State.UNMET
    assert sorted(run.steps.filter(node="check").values_list("attempt", flat=True)) == [1, 2]


def test_a_failed_job_is_classed_by_the_exception_its_program_raised_last():
    output = "\n".join(
        [
            "Traceback (most recent call last):",
            '  File "step.py", line 3, in <module>',
            "KeyError: 'label'",
            "",
            "During handling of the above exception, another exception occurred:",
            "",
            "Traceback (most recent call last):",
            '  File "step.py", line 5, in <module>',
            "    raise ValueError(f'no label in {row}')",
            "ValueError: no label in {'id': 1}",
        ]
    )
    failed = {"status": "failed", "job_error": output}
    assert failures.failed_job(failed) == {
        "code": "code_error",
        "exception": "ValueError: no label in {'id': 1}",
    }
    assert failures.failed_job({"status": "failed", "job_error": "Quota."}) == {
        "code": "operation_failed"
    }
    assert failures.failed_job({"status": "cancelled"}) == {"code": "stopped"}
    assert failures.failed_job({"status": "submission_unknown"}) == {"code": "outcome_unknown"}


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
    assert stale.structuredContent["error"]["code"] == "invalid_input"
    assert not ExperimentRun.objects.filter(experiment_id=experiment).exists()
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

    version = call_tool("inspect_experiment", {"experiment": experiment}, context)
    version = version.structuredContent["experiment"]["version"]
    renamed = call_tool(
        "revise_experiment",
        {
            "experiment": experiment,
            "expected_version": version,
            "name": "Renamed",
            "request_key": "n",
        },
        context,
    ).structuredContent
    assert renamed["experiment"]["name"] == "Renamed"
    assert renamed["revision"] == renamed["experiment"]["version"] == version
    deleted = call_tool("delete_experiment", {"experiment": experiment}, context)
    assert not deleted.isError, deleted.structuredContent
    gone = call_tool("inspect_experiment", {"experiment": experiment}, context)
    assert gone.structuredContent["error"]["code"] == "resource_not_found"


def test_the_api_keeps_experiments_to_members_and_drives_the_whole_lifecycle(setup):
    from factories import auth_client, make_user

    context, cell = setup
    client = auth_client(context.user)
    project = str(context.project.pk)
    created = client.post(
        "/api/experiments/",
        {
            "project": project,
            "message": "Check the replies",
            "cells": [str(cell.pk)],
            "request_key": "k",
        },
        format="json",
    )
    assert created.status_code == 201, created.data
    experiment = created.data["id"]
    assert created.data["name"] == "Check the replies"
    assert created.data["version"] == 1
    assert created.data["document"]["nodes"][0]["settings"] == {"cell": str(cell.pk)}
    assert created.data["datasets"] == [
        {
            "cell": str(cell.pk),
            "dataset": str(cell.dataset_id),
            "name": cell.dataset.name,
            "rows": cell.rows,
        }
    ]
    thread = experiment_thread(experiment)
    assert [(m.text, m.cells) for m in thread.inputs.all()] == [
        ("Check the replies", [str(cell.pk)])
    ]
    assert auth_client(make_user()).get(f"/api/experiments/{experiment}/").status_code == 404

    stale = client.post(
        f"/api/experiments/{experiment}/revise/",
        {"document": flow(cell.pk), "expected_version": 3, "request_key": "r0"},
        format="json",
    )
    assert stale.status_code == 400
    saved = client.post(
        f"/api/experiments/{experiment}/revise/",
        {"document": flow(cell.pk), "expected_version": 1, "request_key": "r1"},
        format="json",
    )
    assert saved.data["version"] == 2 and saved.data["problems"] == []
    plan = client.post(f"/api/experiments/{experiment}/plan/", {}, format="json").data
    run = client.post(
        f"/api/experiments/{experiment}/run/",
        {"plan": plan["fingerprint"], "request_key": "run"},
        format="json",
    )
    assert run.status_code == 201 and run.data["state"] == "running"
    detail = client.get(f"/api/experiment-runs/{run.data['id']}/").data
    assert detail["state"] == "completed"
    assert {step["node"]: step["state"] for step in detail["steps"]} == {
        "data": "completed",
        "check": "completed",
    }
    runs_listed = client.get("/api/experiment-runs/", {"experiment": experiment}).data
    assert [item["number"] for item in runs_listed] == [1]
    retried = client.post(f"/api/experiment-runs/{run.data['id']}/retry/")
    assert retried.status_code == 400

    trigger = client.post(
        f"/api/experiments/{experiment}/triggers/",
        {"kind": "schedule", "instruction": "Look again.", "hours": 6, "max_sends": 2},
        format="json",
    )
    assert trigger.status_code == 201
    removed = client.delete(f"/api/experiments/{experiment}/triggers/{trigger.data[0]['id']}/")
    assert removed.status_code == 204

    renamed = client.patch(f"/api/experiments/{experiment}/", {"name": "Replies"}, format="json")
    assert renamed.data["name"] == "Replies"
    assert [
        item["name"]
        for item in client.get("/api/experiments/", {"project": project, "search": "repl"}).data
    ] == ["Replies"]
    assert client.delete(f"/api/experiments/{experiment}/").status_code == 204
    assert client.get("/api/experiments/", {"project": project}).data == []
    assert client.get(f"/api/experiments/{experiment}/").status_code == 404


def experiment_thread(experiment_id):
    from overbae.models import AssistantThread

    return AssistantThread.objects.get(experiment_id=experiment_id)


def test_a_condition_skips_the_branch_it_did_not_take_and_join_continues(setup):
    context, cell = setup
    child = records.create(context.project, context.user, name="Scores")
    records.revise(
        child,
        context.user,
        document={
            "parameters": [{"name": "data", "type": "data"}],
            "nodes": [
                {"id": "data", "kind": "data", "settings": {"cell": {"$parameter": "data"}}},
                {
                    "id": "check",
                    "kind": "check_data",
                    "inputs": {"data": ["data.data"]},
                    "settings": {"schema": {"type": "object"}},
                },
            ],
            "outputs": [{"node": "data", "port": "data"}],
        },
        expected_version=0,
    )
    parent = records.create(
        context.project,
        context.user,
        document={
            "nodes": [
                {"id": "data", "kind": "data", "settings": {"cell": str(cell.pk)}},
                {
                    "id": "flow",
                    "kind": "subflow",
                    "inputs": {"data": ["data.data"]},
                    "settings": {"experiment": str(child.pk)},
                },
                {
                    "id": "variants",
                    "kind": "map",
                    "inputs": {"data": ["flow.data"]},
                    "settings": {
                        "experiment": str(child.pk),
                        "concurrency": 1,
                        "candidates": [{"name": "A"}, {"name": "B"}],
                    },
                },
            ],
        },
    )
    run = runs.start(parent, context.user, origin="console")
    run.refresh_from_db()
    assert run.state == ExperimentRun.State.COMPLETED, run.result
    variants = run.steps.get(node="variants")
    assert [item["name"] for item in variants.outputs["variants"]["variants"]] == ["A", "B"]
    assert variants.outputs["variants"]["complete"] is True
    assert run.steps.get(node="flow").outputs["data"]["cell"] == str(cell.pk)
    assert child.runs.filter(origin=ExperimentRun.Origin.STAGE).count() == 3

    scores = {"candidates": [{"label": "a", "metrics": {"accuracy": 0.4}}]}
    routed = stages._condition(
        stages.Stage(
            context.project,
            "s",
            {"id": "c"},
            {"metric": "accuracy", "op": ">=", "value": 0.5},
            {"scores": scores},
            invoke=None,
        )
    )
    assert routed.outputs == {"otherwise": scores}
    gathered = runs._gather(
        {"id": "after", "kind": "join", "inputs": {"scores": ["c.passed", "c.otherwise"]}},
        {"c": ExperimentStep(outputs=routed.outputs)},
        {"c": ExperimentStep.State.COMPLETED},
    )
    assert gathered == {"scores": [scores]}
    skipped = runs._gather(
        {"id": "after", "kind": "compare", "inputs": {"scores": ["c.passed"]}},
        {"c": ExperimentStep(outputs=routed.outputs)},
        {"c": ExperimentStep.State.COMPLETED},
    )
    assert skipped == "skipped"


def test_a_run_past_its_deadline_and_a_deleted_experiment_stop_their_work(setup):
    context, cell = setup
    experiment = records.create(context.project, context.user, document=flow(cell.pk))
    run = runs.start(experiment, context.user, origin="console")
    ExperimentRun.objects.filter(pk=run.pk).update(
        state=ExperimentRun.State.RUNNING,
        ended_at=None,
        deadline=timezone.now() - timedelta(minutes=1),
    )
    runs.advance(run.pk)
    run.refresh_from_db()
    assert run.state == ExperimentRun.State.STOPPED
    assert run.result["reason"].startswith("Reached its time limit")

    ExperimentRun.objects.filter(pk=run.pk).update(state=ExperimentRun.State.RUNNING)
    records.delete(experiment)
    run.refresh_from_db()
    assert run.state == ExperimentRun.State.STOPPED
    # A deleted experiment's agent takes no notice and starts no turn.
    from overbae.services.assistant import threads, turn

    experiment.refresh_from_db()
    thread = experiment.assistant_thread
    late = {"origin": "run", "text": "Run 2 ended.", "request_key": "late"}
    assert operator.notify(experiment, context.user, **late) is None
    threads.send(thread, context.user, request_key="m", text="Go on.")
    assert turn._begin(thread.pk) == (None, False)


def test_the_experiment_agent_edits_and_runs_the_flow_with_the_mcp_tools(setup, fake_llm):
    from fakes.llm import tool_call

    from overbae.services.assistant import threads, turn

    context, cell = setup
    experiment = records.create(context.project, context.user, name="Agent built")
    thread = experiment.assistant_thread
    nodes = flow(cell.pk)["nodes"]
    fake_llm.stream_rounds(
        [
            (
                [
                    tool_call(
                        "revise_experiment",
                        {
                            "summary": "Building the flow",
                            "experiment": str(experiment.pk),
                            "expected_version": 0,
                            "changes": [{"set": node} for node in nodes],
                        },
                    )
                ],
                "",
            ),
            (
                [
                    tool_call(
                        "start_experiment_run",
                        {"summary": "Starting a run", "experiment": str(experiment.pk)},
                    )
                ],
                "",
            ),
            ([], "The run started."),
        ]
    )
    threads.send(
        thread, context.user, request_key="ask", text="Check every row has an input, then run it."
    )
    turn.run(thread.pk)
    experiment.refresh_from_db()
    assert experiment.version == 1
    (run,) = experiment.runs.all()
    assert (run.origin, run.state) == (
        ExperimentRun.Origin.ASSISTANT,
        ExperimentRun.State.COMPLETED,
    )
    first = fake_llm.streamed()[0]
    assert "The conversation is about the experiment 'Agent built'" in first.system
    assert '"problems": [{"node": null, "message": "Add a stage."}]' in first.text
    notice = thread.inputs.get(origin=AssistantInput.Origin.RUN)
    assert notice.text == "Run 1 completed."


def test_a_partition_stage_runs_the_platform_partition_and_seals_the_final_holdout(setup):
    context, _ = setup
    rows = [{"input": f"q{i}", "expected_output": f"a{i}"} for i in range(40)]
    cell = frozen_dataset(context.project, rows, name="many").active_cell
    experiment = records.create(
        context.project,
        context.user,
        document={
            "nodes": [
                {"id": "data", "kind": "data", "settings": {"cell": str(cell.pk)}},
                {
                    "id": "split",
                    "kind": "split",
                    "inputs": {"data": ["data.data"]},
                    "settings": {"train": 0.7, "development": 0.15, "final": 0.15, "seed": 7},
                },
                {
                    "id": "check",
                    "kind": "check_data",
                    "inputs": {"data": ["split.train"]},
                    "settings": {"schema": {"type": "object", "required": ["input"]}},
                },
            ]
        },
    )
    run = runs.start(experiment, context.user, origin="console")
    runs.advance(run.pk)
    run.refresh_from_db()
    split = run.steps.get(node="split")
    assert split.state == ExperimentStep.State.COMPLETED, split.error
    assert set(split.outputs) == {"train", "development", "final"}
    assert split.receipts[0]["kind"] == "data_partition"
    assert [call["tool"] for call in split.calls] == ["create_data_partition"]
    assert run.steps.get(node="check").outputs["report"]["rows"] < 40
    assert run.state == ExperimentRun.State.COMPLETED
    made = records.dataset_links(context.project.pk)[split.outputs["train"]["dataset"]]
    assert made["made_by"]["experiment"] == str(experiment.pk)


def test_an_evaluation_names_why_it_was_refused_or_scored_no_row(setup, monkeypatch):
    from types import SimpleNamespace

    from overbae.tasks.innermind import run_eval_run

    context, cell = setup
    queued = []
    monkeypatch.setattr(
        run_eval_run, "delay", lambda **kwargs: queued.append(kwargs) or SimpleNamespace(id="t")
    )
    experiment = records.create(
        context.project,
        context.user,
        document={
            "nodes": [
                {"id": "data", "kind": "data", "settings": {"cell": str(cell.pk)}},
                {"id": "model", "kind": "model", "settings": {"base_model": "openai/gpt-5-mini"}},
                {
                    "id": "eval",
                    "kind": "evaluate",
                    "inputs": {"data": ["data.data"], "model": ["model.model"]},
                },
            ]
        },
    )
    refused = runs.start(experiment, context.user, origin="console")
    runs.advance(refused.pk)
    assert refused.steps.get(node="eval").error == (
        "The evaluation was refused. No enabled eval matrix rows apply."
    )

    make_matrix_row(context.project)
    run = runs.start(experiment, context.user, origin="console")
    runs.advance(run.pk)
    evaluation = EvalRun.objects.get(pk=queued[0]["eval_run_id"])
    for index in range(2):
        EvalRunRow.objects.create(
            run=evaluation, row_index=index, state="done", error="402 Insufficient credits"
        )
    EvalRun.objects.filter(pk=evaluation.pk).update(
        status="completed", summary={"rows": 2, "scored": 0, "errored": 2, "score": None}
    )
    runs.advance(run.pk)
    run.refresh_from_db()
    step = run.steps.get(node="eval")
    assert step.state == ExperimentStep.State.FAILED
    assert step.error == (
        "No row of openai/gpt-5-mini was scored: 2 of 2 errored. 402 Insufficient credits"
    )
    assert run.state == ExperimentRun.State.UNMET


def test_model_stages_of_one_model_are_evaluated_with_their_own_settings(setup, monkeypatch):
    from types import SimpleNamespace

    from overbae.tasks.innermind import run_eval_run

    context, cell = setup
    monkeypatch.setattr(run_eval_run, "delay", lambda **kwargs: SimpleNamespace(id="t"))
    make_matrix_row(context.project)
    concise = {
        "base_model": "openai/gpt-5-mini",
        "system_prompt": "Answer in one sentence.",
        "generation_strategy": "single_completion",
        "max_steps": 3,
    }
    experiment = records.create(
        context.project,
        context.user,
        document={
            "nodes": [
                {"id": "data", "kind": "data", "settings": {"cell": str(cell.pk)}},
                {"id": "plain", "kind": "model", "settings": {"base_model": "openai/gpt-5-mini"}},
                {"id": "concise", "kind": "model", "title": "Concise", "settings": concise},
                {
                    "id": "eval",
                    "kind": "evaluate",
                    "inputs": {"data": ["data.data"], "model": ["plain.model", "concise.model"]},
                },
            ]
        },
    )
    run = runs.start(experiment, context.user, origin="console")
    runs.advance(run.pk)

    evaluated = {r.label: r.params for r in EvalRun.objects.filter(project=context.project)}
    assert "system_prompt" not in evaluated["openai/gpt-5-mini"]
    assert evaluated["openai/gpt-5-mini · Concise"] == {
        "label": "openai/gpt-5-mini · Concise",
        "system_prompt": "Answer in one sentence.",
        "generation_strategy": "single_completion",
        "max_steps": 3,
    }


def test_a_request_key_returns_its_run_only_for_the_same_request(setup):
    context, cell = setup
    experiment = records.create(context.project, context.user, document=flow(cell.pk))
    first = runs.start(experiment, context.user, origin="console", request_key="k")
    again = runs.start(experiment, context.user, origin="console", request_key="k")
    assert again.pk == first.pk
    with pytest.raises(InputValidationError, match="identifies a different run"):
        runs.start(
            experiment, context.user, origin="console", request_key="k", rerun_from=["check"]
        )


def test_a_stage_whose_worker_was_lost_before_its_receipts_is_dispatched_again(setup):
    context, cell = setup
    experiment = records.create(context.project, context.user, document=flow(cell.pk))
    run = ExperimentRun.objects.create(
        experiment=experiment,
        revision=records.revision(experiment),
        number=1,
        origin="console",
        plan=runs.plan(experiment)["fingerprint"],
        created_by=context.user,
        deadline=timezone.now() + timedelta(hours=1),
    )
    data = {"data": stages.data_value(cell)}
    ExperimentStep.objects.create(
        run=run, node="data", state=ExperimentStep.State.COMPLETED, outputs=data
    )
    ExperimentStep.objects.create(
        run=run, node="check", state=ExperimentStep.State.RUNNING, inputs=data
    )
    runs.advance(run.pk)
    run.refresh_from_db()
    assert run.state == ExperimentRun.State.COMPLETED, run.result
    assert run.steps.get(node="check").outputs["report"]["invalid_rows"] == 0


def test_two_flows_that_run_each_other_stop_at_the_first_repeat(setup):
    context, _ = setup
    first = records.create(context.project, context.user, name="First")
    second = records.create(
        context.project,
        context.user,
        document={
            "nodes": [{"id": "sub", "kind": "subflow", "settings": {"experiment": str(first.pk)}}]
        },
    )
    records.revise(
        first,
        context.user,
        document={
            "nodes": [{"id": "sub", "kind": "subflow", "settings": {"experiment": str(second.pk)}}]
        },
        expected_version=0,
    )
    run = runs.start(first, context.user, origin="console")
    run.refresh_from_db()
    assert run.state == ExperimentRun.State.UNMET
    (child,) = second.runs.all()
    assert "a flow that runs it" in child.steps.get(node="sub").error
    assert first.runs.count() == 1


def test_an_iteration_reads_what_the_previous_one_produced(setup):
    context, cell = setup
    produced = frozen_dataset(context.project, ROWS, name="produced").active_cell
    child = records.create(
        context.project,
        context.user,
        document={
            "parameters": [{"name": "data", "type": "data"}],
            "nodes": [{"id": "data", "kind": "data", "settings": {"cell": str(produced.pk)}}],
            "outputs": [{"node": "data", "port": "data"}],
        },
    )
    parent = records.create(
        context.project,
        context.user,
        document={
            "nodes": [
                {"id": "data", "kind": "data", "settings": {"cell": str(cell.pk)}},
                {
                    "id": "loop",
                    "kind": "iterate",
                    "inputs": {"data": ["data.data"]},
                    "settings": {
                        "experiment": str(child.pk),
                        "max_iterations": 2,
                        "until": {"metric": "accuracy", "op": ">=", "value": 0.9},
                    },
                },
            ]
        },
    )
    run = runs.start(parent, context.user, origin="console")
    run.refresh_from_db()
    assert run.state == ExperimentRun.State.COMPLETED, run.result
    iterations = child.runs.order_by("number")
    assert [item.parameters["data"] for item in iterations] == [str(cell.pk), str(produced.pk)]


def test_an_iteration_with_a_malformed_stop_rule_ends_instead_of_failing_each_advance(setup):
    context, cell = setup
    child = records.create(
        context.project,
        context.user,
        document={
            "parameters": [{"name": "data", "type": "data"}],
            "nodes": [{"id": "data", "kind": "data", "settings": {"cell": str(cell.pk)}}],
            "outputs": [{"node": "data", "port": "data"}],
        },
    )
    parent = records.create(
        context.project,
        context.user,
        # A save refuses such settings; a parameter's value still reaches the stage.
        document={
            "parameters": [
                {"name": "most", "type": "string", "default": "two"},
                {"name": "rule", "type": "string", "default": "accuracy above 0.9"},
            ],
            "nodes": [
                {"id": "data", "kind": "data", "settings": {"cell": str(cell.pk)}},
                {
                    "id": "loop",
                    "kind": "iterate",
                    "inputs": {"data": ["data.data"]},
                    "settings": {
                        "experiment": str(child.pk),
                        "max_iterations": {"$parameter": "most"},
                        "until": {"$parameter": "rule"},
                    },
                },
            ],
        },
    )
    run = runs.start(parent, context.user, origin="console")
    run.refresh_from_db()
    assert run.state == ExperimentRun.State.COMPLETED, run.result
    assert child.runs.count() == 3


def test_flow_and_run_parameters_refuse_what_jsonb_cannot_store():
    data = {"id": "data", "kind": "data", "settings": {"cell": CELL}}
    for unstorable in (
        {"nodes": [{**data, "settings": {"cell": "a\x00b"}}]},
        {"nodes": [{**data, "settings": {"cell": CELL, "limit": float("inf")}}]},
        {"nodes": [{**data, "notes": "a\x00b"}]},
    ):
        with pytest.raises(InputValidationError):
            document.normalize(unstorable)
    declared = document.normalize(
        {"parameters": [{"name": "note", "type": "string"}], "nodes": [data]}
    )
    with pytest.raises(InputValidationError):
        document.run_parameters(declared, {"note": "a\x00b"})


def test_a_halt_after_the_starter_left_names_the_work_it_did_not_stop(setup):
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
    run = ExperimentRun.objects.create(
        experiment=experiment,
        revision=records.revision(experiment),
        number=1,
        origin="console",
        plan=runs.plan(experiment)["fingerprint"],
        created_by=context.user,
        deadline=timezone.now() + timedelta(hours=1),
    )
    ExperimentStep.objects.create(
        run=run,
        node="ingest",
        state=ExperimentStep.State.RUNNING,
        receipts=[{"kind": "connector_sync", "id": str(connector.pk)}],
    )
    context.project.memberships.filter(user=context.user).delete()
    runs.advance(run.pk)
    run.refresh_from_db()
    assert run.state == ExperimentRun.State.STOPPED
    assert f"connector_sync {connector.pk} was not stopped." in run.steps.get().error


def test_a_save_refuses_settings_the_stage_catalogue_does_not_allow():
    data = {"id": "data", "kind": "data", "settings": {"cell": CELL}}

    def train(settings):
        node = {"id": "train", "kind": "train", "inputs": {"data": ["data.data"]}}
        return document.normalize({"nodes": [data, {**node, "settings": settings}]})

    for settings, message in (
        (
            {"hyperparameters": {"training_type": "Lora"}},
            "hyperparameters has no setting training_type",
        ),
        ({"epochs": 2}, "train: Train has no setting epochs."),
        (
            {"hyperparameters": {"epochs": 1.5}},
            "train: hyperparameters.epochs takes a whole number.",
        ),
        ({"hyperparameters": {"lora_r": 4}}, "train: hyperparameters.lora_r is at least 8."),
        ({"name": 3}, "train: name takes text."),
    ):
        with pytest.raises(InputValidationError, match=re.escape(message)):
            train(settings)
    with pytest.raises(InputValidationError, match="intent is one of train, eval, pending"):
        document.normalize(
            {"nodes": [{"id": "t", "kind": "trace_dataset", "settings": {"intent": "x"}}]}
        )
    with pytest.raises(InputValidationError, match="data: cell takes an id."):
        document.normalize({"nodes": [{**data, "settings": {"cell": "refunds.csv"}}]})

    # A parameter, null and blank text are allowed; a draft without required settings saves.
    train({"hyperparameters": {"epochs": {"$parameter": "epochs"}, "lora_r": None}, "name": ""})
    draft = document.normalize({"nodes": [{"id": "data", "kind": "data"}]})
    assert document.problems(draft) == [{"node": "data", "message": "Set Dataset version."}]


def test_flow_refuses_malformed_fields_and_a_second_reader_of_the_final_holdout():
    data = {"id": "data", "kind": "data", "settings": {"cell": CELL}}
    for malformed in (
        {"nodes": 1},
        {"outputs": 1},
        {"nodes": [{"id": "a", "kind": []}]},
        {"nodes": [data], "outputs": [{"node": [], "port": "data"}]},
    ):
        with pytest.raises(InputValidationError):
            document.normalize(malformed)
    split = {"id": "split", "kind": "split", "inputs": {"data": ["data.data"]}}
    readers = [
        {"id": name, "kind": "qualify", "inputs": {"data": ["split.final"]}}
        for name in ("first", "second")
    ]
    with pytest.raises(InputValidationError, match="already reads split's final holdout"):
        document.normalize({"nodes": [data, split, *readers]})

    model = {"id": "model", "kind": "model", "settings": {"base_model": "m"}}
    check = {"id": "check", "kind": "check_data", "inputs": {"data": "data.data"}}
    edited = document.apply(
        document.EMPTY, [{"set": data}, {"set": model}, {"set": check}, {"remove": "model"}]
    )
    assert edited["nodes"][-1]["inputs"] == {"data": ["data.data"]}


def test_a_request_key_replays_only_the_same_create_and_save(setup):
    context, cell = setup
    first = records.create(context.project, context.user, name="A", request_key="k")
    assert records.create(context.project, context.user, name="A", request_key="k") == first
    with pytest.raises(InputValidationError, match="different experiment"):
        records.create(context.project, context.user, name="B", request_key="k")

    def options(value):
        return {"parameters": [{"name": "options", "type": "object", "default": {"strict": value}}]}

    records.revise(first, context.user, document=options(True), expected_version=0, request_key="r")
    with pytest.raises(InputValidationError, match="different save"):
        records.revise(
            first, context.user, document=options(1), expected_version=0, request_key="r"
        )


def test_stages_refuse_remote_schema_references_and_a_trained_base_and_keep_score_sources(setup):
    context, cell = setup

    def stage(settings, inputs):
        return stages.Stage(context.project, "s", {"id": "s"}, settings, inputs, invoke=None)

    data = {"data": stages.data_value(cell)}
    with pytest.raises(stages.StageFailedError, match="outside it"):
        stages._check_data(stage({"schema": {"$ref": "https://example.invalid/row.json"}}, data))
    with pytest.raises(stages.StageFailedError, match="catalogue model"):
        stages._train(stage({}, {**data, "model": {"finetune": "f"}}))

    def scores(name, value):
        return {
            "source": {"kind": "eval_run", "id": name},
            "candidates": [{"label": name, "model": {"base_model": name}, "metrics": {"s": value}}],
        }

    compared = stages._compare(
        stage({"metric": "s"}, {"scores": [scores("a", 0.4), scores("b", 0.9)]})
    )
    assert compared.outputs["scores"]["source"] == {"kind": "eval_run", "id": "b"}
    assert compared.outputs["model"] == {"base_model": "b"}


def test_the_run_end_notice_reports_each_stage_s_newest_attempt(setup):
    context, cell = setup
    experiment = records.create(context.project, context.user, document=flow(cell.pk))
    run = runs.start(experiment, context.user, origin="console")
    check = run.steps.get(node="check")
    ExperimentStep.objects.filter(pk=check.pk).update(attempt=2)
    ExperimentStep.objects.create(
        run=run, node="check", attempt=1, state=ExperimentStep.State.FAILED, error="Timed out."
    )
    ExperimentRun.objects.filter(pk=run.pk).update(ended_at=timezone.now())
    run.refresh_from_db()
    assert run.state == ExperimentRun.State.COMPLETED
    assert operator.run_ended(run).text == "Run 1 completed."


def test_a_trigger_whose_creator_left_ends_without_spending_a_send(setup):
    context, _ = setup
    experiment = records.create(context.project, context.user, name="Watched")
    trigger = triggers.create(
        experiment, context.user, kind="schedule", instruction="Look.", hours=1, max_sends=1
    )
    ExperimentTrigger.objects.filter(pk=trigger.pk).update(next_at=timezone.now())
    context.project.memberships.filter(user=context.user).delete()
    assert triggers.fire_due() == 0
    trigger.refresh_from_db()
    assert (trigger.sends, trigger.deleted_at is not None) == (0, True)
    assert not AssistantInput.objects.filter(thread=experiment.assistant_thread).exists()


def test_mcp_run_control_and_triggers_replay_a_request_key_once(setup):
    context, cell = setup
    experiment = records.create(
        context.project, context.user, document=flow(cell.pk, {"required": ["missing"]})
    )
    run = runs.start(experiment, context.user, origin="console")
    run.refresh_from_db()
    assert run.state == ExperimentRun.State.UNMET
    retry = {"run": str(run.pk), "action": "retry", "request_key": "again"}
    first = call_tool("control_experiment_run", retry, context)
    assert not first.isError, first.structuredContent
    assert not call_tool("control_experiment_run", retry, context).isError
    assert run.steps.filter(node="check").count() == 2
    changed = call_tool("control_experiment_run", {**retry, "action": "stop"}, context)
    assert changed.structuredContent["error"]["code"] == "request_key_conflict"

    trigger = {"experiment": str(experiment.pk), "instruction": "Look.", "request_key": "t"}
    call_tool("configure_experiment_trigger", trigger, context)
    call_tool("configure_experiment_trigger", trigger, context)
    assert experiment.triggers.filter(deleted_at=None).count() == 1


def test_data_dropped_without_a_message_lands_in_an_experiment_that_names_and_keeps_it(setup):
    from factories import auth_client

    from overbae.services.datasets import lifecycle

    context, cell = setup
    client = auth_client(context.user)
    body = {"project": str(context.project.pk), "cells": [str(cell.pk)], "request_key": "drop"}
    created = client.post("/api/experiments/", body, format="json").data
    assert not experiment_thread(created["id"]).inputs.exists()

    shown = client.get(f"/api/datasets/{cell.dataset_id}/").data
    used = {"experiment": created["id"], "name": created["name"]}
    assert (shown["made_by"], shown["used_in"]) == (None, [used])
    with pytest.raises(lifecycle.DatasetError, match=created["name"]):
        lifecycle.delete_dataset(cell.dataset)

    reader = records.create(context.project, context.user, document=flow(cell.pk))
    runs.advance(runs.start(reader, context.user, origin="console").pk)
    listed = client.get(f"/api/datasets/?project={context.project.pk}").data["results"]
    (row,) = [row for row in listed if row["id"] == str(cell.dataset_id)]
    # A Data stage reads a version; only a stage that wrote one made it.
    assert row["made_by"] is None and len(row["used_in"]) == 2


def test_a_setting_a_person_chose_changes_only_when_they_apply_the_agents_proposal(setup):
    from factories import auth_client

    from overbae.services.mcp.context import ASSISTANT

    context, cell = setup
    other = frozen_dataset(context.project, ROWS, name="other").active_cell
    experiment = records.create(context.project, context.user, document=flow(cell.pk))
    agent = dataclasses.replace(context, client_name=ASSISTANT)
    swap = {"set": {"id": "data", "settings": {"cell": str(other.pk)}}}
    edit = {"experiment": str(experiment.pk), "expected_version": 1, "request_key": "swap"}
    refused = call_tool("revise_experiment", {**edit, "changes": [swap]}, agent)
    assert refused.structuredContent["error"]["code"] == "protected_setting"
    experiment.refresh_from_db()
    assert experiment.version == 1
    # Another kind under the same id replaces every setting a person set.
    retyped = {"set": {"id": "data", "kind": "trace_dataset", "settings": {"name": "T"}}}
    kind = call_tool("revise_experiment", {**edit, "request_key": "k", "changes": [retyped]}, agent)
    assert kind.structuredContent["error"]["code"] == "protected_setting", kind.structuredContent

    # Everything else stays the agent's to change.
    title = {"set": {"id": "check", "title": "Rows check"}}
    saved = call_tool("revise_experiment", {**edit, "request_key": "t", "changes": [title]}, agent)
    assert not saved.isError, saved.structuredContent

    client = auth_client(context.user)
    url = f"/api/experiments/{experiment.pk}"
    experiment.refresh_from_db()
    # The agent's later save moved the flow past the first proposal's base.
    assert records.proposals(experiment) == []
    again = call_tool(
        "revise_experiment", {**edit, "expected_version": 2, "changes": [swap]}, agent
    )
    assert again.structuredContent["error"]["code"] == "protected_setting"
    retried = call_tool(
        "revise_experiment", {**edit, "expected_version": 2, "changes": [swap]}, agent
    )
    assert retried.structuredContent["error"]["code"] == "protected_setting"
    (proposal,) = client.get(f"{url}/").data["proposals"]
    assert proposal["changes"][0] == {
        "node": "data",
        "title": "Data",
        "key": "cell",
        "before": str(cell.pk),
        "after": str(other.pk),
        "before_label": cell.dataset.name,
        "after_label": "other",
    }
    applied = client.post(
        f"{url}/proposals/{proposal['sequence']}/", {"apply": True}, format="json"
    )
    assert applied.status_code == 200, applied.data
    assert applied.data["document"]["nodes"][0]["settings"]["cell"] == str(other.pk)
    assert applied.data["proposals"] == []


def test_notes_are_written_with_a_save_and_read_back_with_the_spend(setup):
    context, cell = setup
    experiment = records.create(context.project, context.user, document=flow(cell.pk))
    noted = call_tool(
        "revise_experiment",
        {
            "experiment": str(experiment.pk),
            "expected_version": 1,
            "notes": "Plan: check rows.",
            "request_key": "n",
        },
        context,
    )
    assert not noted.isError, noted.structuredContent
    read = call_tool("inspect_experiment", {"experiment": str(experiment.pk)}, context)
    assert read.structuredContent["notes"] == "Plan: check rows."
    assert read.structuredContent["spend"] == {"spent_credits": 0.0, "not_attributed": []}
    from overbae.services.experiments import describe

    experiment.refresh_from_db()
    assert describe.brief(experiment)["notes"] == "Plan: check rows."


def test_agents_read_no_row_of_a_final_holdout(setup):
    context, _ = setup
    rows = [{"input": f"q{i}", "expected_output": f"a{i}"} for i in range(40)]
    cell = frozen_dataset(context.project, rows, name="many").active_cell
    experiment = records.create(
        context.project,
        context.user,
        document={
            "nodes": [
                {"id": "data", "kind": "data", "settings": {"cell": str(cell.pk)}},
                {
                    "id": "split",
                    "kind": "split",
                    "inputs": {"data": ["data.data"]},
                    "settings": {"train": 0.7, "development": 0.15, "final": 0.15, "seed": 7},
                },
            ]
        },
    )
    run = runs.start(experiment, context.user, origin="console")
    runs.advance(run.pk)
    final = run.steps.get(node="split").outputs["final"]
    query = {"dataset": final["dataset"], "sql": "select count(*) from t"}
    assert call_tool("query_dataset", query, context).structuredContent["error"]["code"] == (
        "holdout_sealed"
    )
    code = {"experiment": str(experiment.pk), "code": "1", "versions": [final["cell"]]}
    assert call_tool("run_python", code, context).structuredContent["error"]["code"] == (
        "holdout_sealed"
    )
    sealed = Cell.objects.get(pk=final["cell"])
    transform = {
        "dataset": final["dataset"],
        "source_cell": final["cell"],
        "source_fingerprint": sealed.fingerprint,
        "pipeline": str(uuid.uuid4()),
        "request_key": "leak",
    }
    refused = call_tool("run_dataset_pipeline", transform, context).structuredContent
    assert refused["error"]["code"] == "holdout_sealed"
    from overbae.services.experiments import describe

    pinned = {"id": "data", "kind": "data", "settings": {"cell": final["cell"]}}
    reading = records.create(context.project, context.user, document={"nodes": [pinned]})
    assert describe.brief(reading)["datasets"] == []

    # A Data stage pinning the final holdout follows the Partition's rule.
    model = {"id": "model", "kind": "model", "settings": {"base_model": "m"}}
    evaluate = {"id": "score", "kind": "evaluate", "inputs": {"data": ["data.data"]}}
    qualify = {
        "id": "qualify",
        "kind": "qualify",
        "inputs": {"data": ["data.data"], "model": ["model.model"]},
    }
    with pytest.raises(InputValidationError, match="only a Qualify stage reads the final"):
        records.create(context.project, context.user, document={"nodes": [pinned, evaluate]})
    again = {**pinned, "id": "again"}
    twice = {**qualify, "id": "twice", "inputs": {**qualify["inputs"], "data": ["again.data"]}}
    with pytest.raises(InputValidationError, match="qualify already reads the final holdout"):
        records.create(
            context.project,
            context.user,
            document={"nodes": [pinned, again, model, qualify, twice]},
        )
    records.create(context.project, context.user, document={"nodes": [pinned, model, qualify]})
    chosen = {**pinned, "settings": {"cell": {"$parameter": "data"}}}
    parameterized = records.create(
        context.project,
        context.user,
        document={"parameters": [{"name": "data", "type": "data"}], "nodes": [chosen, evaluate]},
    )
    with pytest.raises(InputValidationError, match="only a Qualify stage reads the final"):
        runs.plan(parameterized, parameters={"data": final["cell"]})


def test_a_coding_agent_has_its_own_kernel_that_a_delete_forgets(setup, monkeypatch):
    from overbae.services import workspaces
    from overbae.tasks.assistant import forget_workspace_data

    context, cell = setup
    experiment = records.create(context.project, context.user, document=flow(cell.pk))
    cells = {"experiment": str(experiment.pk), "versions": [str(cell.pk)]}
    project = str(context.project.pk)
    try:
        first = call_tool("run_python", {**cells, "code": "x = 41"}, context)
        assert first.structuredContent["ok"], first.structuredContent
        read = call_tool("run_python", {**cells, "code": "x + 1"}, context)
        assert read.structuredContent["output"].strip() == "42"
        forgotten = []
        monkeypatch.setattr(forget_workspace_data, "delay", lambda *a: forgotten.append(a))
        records.delete(experiment)
        (_, _, conversations) = forgotten[0]
        assert len(conversations) == 2 and experiment.assistant_thread.pk.hex in conversations
    finally:
        workspaces.provider().remove(project)


def test_unattended_runs_stop_at_a_triggers_spend_cap_and_a_person_starts_them_again(setup):
    from decimal import Decimal

    from overbae.models import BillingTelemetry
    from overbae.services.assistant import threads

    context, cell = setup
    experiment = records.create(context.project, context.user, document=flow(cell.pk))
    triggers.create(
        experiment,
        context.user,
        kind="schedule",
        instruction="Improve it.",
        hours=24,
        max_sends=4,
        max_spend_credits=Decimal("30"),
    )
    thread = experiment.assistant_thread
    # Exactly the cap, charged to the experiment on the ledger.
    BillingTelemetry.objects.create(
        user=context.user,
        project=context.project,
        experiment=experiment,
        amount="-0.30",
        service="assistant",
    )
    notice = {"request_key": "t", "text": "Improve it.", "origin": AssistantInput.Origin.TRIGGER}
    threads.send(thread, context.user, **notice)
    with pytest.raises(InputValidationError, match="spend cap of 30"):
        runs.start(experiment, context.user, origin=ExperimentRun.Origin.ASSISTANT)
    # Past its cap the trigger sends nothing: a send starts paid agent turns.
    ExperimentTrigger.objects.filter(experiment=experiment).update(next_at=timezone.now())
    assert triggers.fire_due() == 0
    threads.send(thread, context.user, request_key="p", text="Run it.")
    assert runs.start(experiment, context.user, origin=ExperimentRun.Origin.ASSISTANT)


def test_a_deployment_the_agents_run_started_stops_with_the_run(setup, scripted):
    from django.conf import settings

    from overbae.models import DeployedModel

    context, cell = setup
    gateway = scripted(settings.INFERENCE_API_URL).reply(json_body={})
    experiment = records.create(context.project, context.user, document=flow(cell.pk))
    run = runs.start(experiment, context.user, origin=ExperimentRun.Origin.ASSISTANT)
    deployed = DeployedModel.objects.create(
        project=context.project, model_id="ft-eval", status=DeployedModel.Status.READY
    )
    # One that served before the run, as deploying a trained model again returns it, stays.
    served = DeployedModel.objects.create(
        project=context.project, model_id="ft-mine", status=DeployedModel.Status.READY
    )
    DeployedModel.objects.filter(pk=served.pk).update(created_at=run.created_at - timedelta(1))
    # A failed attempt that had served deployments; its retry ends the run again.
    receipts = [{"kind": "deployment", "id": str(d.pk)} for d in (deployed, served)]
    ExperimentStep.objects.filter(run=run, node="check").update(
        state=ExperimentStep.State.FAILED, receipts=receipts
    )
    ExperimentRun.objects.filter(pk=run.pk).update(state=ExperimentRun.State.UNMET)
    run.refresh_from_db()
    runs.retry(run, context.user)
    deployed.refresh_from_db()
    served.refresh_from_db()
    assert deployed.status == DeployedModel.Status.DELETED and gateway.calls
    assert served.status == DeployedModel.Status.READY


def test_your_system_answers_where_it_runs_and_its_outputs_are_scored_as_recorded(
    setup, monkeypatch
):
    from types import SimpleNamespace

    from factories import auth_client

    from overbae.innermind import generation
    from overbae.services.datasets.rows import row_from_record
    from overbae.tasks.innermind import run_eval_run

    context, cell = setup
    make_matrix_row(context.project)
    monkeypatch.setattr(run_eval_run, "delay", lambda **kwargs: SimpleNamespace(id="t"))
    experiment = records.create(
        context.project,
        context.user,
        document={
            "nodes": [
                {"id": "data", "kind": "data", "settings": {"cell": str(cell.pk)}},
                {
                    "id": "mine",
                    "kind": "system",
                    "inputs": {"data": ["data.data"]},
                    "settings": {"label": "main"},
                },
                # A stage that keeps the rows keeps them your system's outputs.
                {
                    "id": "check",
                    "kind": "check_data",
                    "inputs": {"data": ["mine.data"]},
                    "settings": {"schema": {"type": "object", "required": ["input"]}},
                },
                {"id": "eval", "kind": "evaluate", "inputs": {"data": ["check.data"]}},
            ]
        },
    )
    run = runs.start(experiment, context.user, origin="console")
    runs.advance(run.pk)
    step = run.steps.get(node="mine")
    client = auth_client(context.user)
    asked = client.get(f"/api/experiment-steps/{step.pk}/rows/").data
    assert asked["label"] == "main" and [r["source_row"] for r in asked["rows"]] == [0, 1]

    outputs = [{"source_row": r["source_row"], "output": "ciao"} for r in asked["rows"]]
    body = {"outputs": outputs, "repository": {"commit": "abc123", "dirty": False}}
    sent = client.post(f"/api/experiment-steps/{step.pk}/outputs/", body, format="json")
    assert sent.status_code == 201, sent.data
    runs.advance(run.pk)
    step.refresh_from_db()
    assert step.state == ExperimentStep.State.COMPLETED, step.error
    assert step.outputs["data"]["system"] == "main"
    # The outputs are a dataset of their own; the input's active version stays.
    cell.dataset.refresh_from_db()
    assert cell.dataset.active_cell.pk == cell.pk
    assert step.outputs["data"]["dataset"] != str(cell.dataset_id)
    # A retry after a lost response returns the same import.
    again = client.post(f"/api/experiment-steps/{step.pk}/outputs/", body, format="json")
    assert (again.status_code, again.data) == (201, sent.data)
    evaluated = run.steps.get(node="eval")
    (call,) = [c for c in evaluated.calls if c.get("tool") == "run_evaluation"]
    assert call["ok"], call
    assert evaluated.receipts[0]["kind"] == "eval_run"
    # Recorded mode scores the system's answer against the dataset's reference.
    row = {"input": "hi", "expected_output": "hello", "_overmind_output": "ciao"}
    assert generation.recorded_output(row_from_record(0, row)) == "ciao"
    # A dataset's own output column keeps its meaning.
    plain = {"input": "hi", "expected_output": "hello", "output": "ciao"}
    assert generation.recorded_output(row_from_record(0, plain)) == "hello"


def test_version_history_names_each_change_and_restore_saves_an_earlier_flow(setup):
    from factories import auth_client

    context, cell = setup
    experiment = records.create(context.project, context.user, document=flow(cell.pk))
    edit = {"experiment": str(experiment.pk), "expected_version": 1, "request_key": "schema"}
    stricter = {"type": "object", "required": ["input", "expected_output"]}
    saved = call_tool(
        "revise_experiment",
        {
            **edit,
            "note": "Require an expected output",
            "changes": [{"set": {"id": "check", "settings": {"schema": stricter}}}],
        },
        context,
    )
    assert not saved.isError, saved.structuredContent

    client = auth_client(context.user)
    url = f"/api/experiments/{experiment.pk}"
    newest, first = client.get(f"{url}/revisions/").data
    assert (newest["number"], newest["note"]) == (2, "Require an expected output")
    assert newest["changes"] == [{"label": "Check data", "detail": "Updated Settings"}]
    assert {change["detail"] for change in first["changes"]} == {
        "Step added",
        "Connection added (data → data)",
        "Outputs updated",
    }

    # A restore over a newer revision is refused, like any save.
    body = {"revision": 1, "expected_version": 1, "request_key": "back"}
    assert client.post(f"{url}/restore/", body, format="json").status_code == 400
    restored = client.post(f"{url}/restore/", {**body, "expected_version": 2}, format="json")
    assert restored.status_code == 200, restored.data
    assert restored.data["document"] == experiment.revisions.get(number=1).document
    live = client.get(f"{url}/revisions/").data[0]
    assert (live["number"], live["restored_from"], live["note"]) == (3, 1, "Restored version 1")
    again = client.post(
        f"{url}/restore/", {"revision": 3, "expected_version": 3, "request_key": "x"}, format="json"
    )
    assert again.status_code == 400

    # The coding agent reads the same history.
    inspected = call_tool("inspect_experiment", {"experiment": str(experiment.pk)}, context)
    assert [item["number"] for item in inspected.structuredContent["history"]] == [3, 2, 1]
