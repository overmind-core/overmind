import json
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from copy import deepcopy
from datetime import timedelta
from threading import Event
from unittest.mock import patch
from uuid import UUID

import pytest
from django.db import close_old_connections, transaction
from django.utils import timezone
from factories import make_project, make_user
from rest_framework.test import APIClient
from test_research_team import invoke, review

from overbae.core.errors import InputValidationError
from overbae.models import (
    Cell,
    DataPartitionPlan,
    Dataset,
    ExperimentExecution,
    ResearchAction,
    ResearchAssignment,
)
from overbae.services import (
    experiment_checkpoints,
    experiment_dispatch,
    experiment_engine,
    experiment_execution,
    experiment_research,
    research,
    research_acceptance,
    research_agent,
    research_experiments,
    research_team,
    research_tools,
)
from overbae.services.datasets import land, partition_plans, rows
from overbae.services.research_contract import Artifact, Explore, Finish

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("state-machines")]


@pytest.fixture(autouse=True)
def checkpoint_schema():
    with experiment_checkpoints.store() as store:
        store.setup()


def flow():
    user = make_user()
    project = make_project(member=user)
    dataset = Dataset.objects.create(project=project, name="Cases", intent="train")
    land.land_rows(
        dataset, [{"input": f"case {i}", "expected_output": str(i % 2)} for i in range(40)]
    )
    dataset.refresh_from_db()
    experiment = research_experiments.create(
        project,
        user,
        name="Reusable partition",
        objective="Retain reproducible partitions",
        cells=[dataset.active_cell.pk],
        request_key="source",
    )
    document = deepcopy(experiment.revisions.get(number=1).document)
    document["parameters"] = {"seed": {"type": "integer", "default": 37}}
    document["nodes"].append(
        {
            "id": "partition",
            "kind": "split",
            "title": "Partition",
            "position": {"x": 500, "y": 0},
            "config": {},
            "operation": {
                "tool": "platform",
                "arguments": {
                    "name": "create_data_partition",
                    "arguments": {
                        "name": "Partition",
                        "recipe": {
                            "seed": {"$parameter": "seed"},
                            "fractions": {"train": 0.8, "development": 0.2},
                        },
                    },
                },
            },
        }
    )
    document["edges"] = [
        {"source": "data_0", "target": "partition", "output": "data", "input": "data"}
    ]
    document["outputs"] = {
        "training": {"node": "partition", "port": "train"},
        "development": {"node": "partition", "port": "development"},
    }
    research_experiments.revise(
        experiment, expected_version=1, document=document, request_key="partition"
    )
    return experiment, user


def test_saved_flow_replays_and_resumes_without_a_model_call():
    experiment, user = flow()
    run = experiment_engine.start(
        experiment,
        user,
        revision=2,
        request_key="first",
        budget={},
        parameters={"seed": 11},
    )
    experiment_engine.advance(run.pk)
    execution = run.execution
    assert execution.nodes.get(node="partition").state == "waiting"
    with experiment_checkpoints.store() as store:
        checkpoint = experiment_engine.graph(store).get_state(
            {"configurable": {"thread_id": f"flow:{run.pk}"}}
        )
        assert checkpoint.interrupts
    experiment_engine.advance(run.pk)
    assert DataPartitionPlan.objects.count() == 1
    partition_plans.build(DataPartitionPlan.objects.get().pk)
    experiment_engine.advance(run.pk)
    run.refresh_from_db()
    assert run.state == "completed"
    assert run.result["outputs"]["training"]["fingerprint"]
    assert not ResearchAction.objects.filter(tool="model").exists()
    repeat = experiment_engine.start(
        experiment,
        user,
        revision=2,
        request_key="first",
        budget={},
        parameters={"seed": 11},
    )
    assert repeat.pk == run.pk
    with pytest.raises(InputValidationError, match="different"):
        experiment_engine.start(
            experiment,
            user,
            revision=2,
            request_key="first",
            budget={},
            parameters={"seed": 12},
        )
    second = experiment_engine.start(
        experiment,
        user,
        revision=2,
        request_key="second",
        budget={},
        parameters={"seed": 12},
    )
    experiment_engine.advance(second.pk)
    assert DataPartitionPlan.objects.count() == 2
    assert (
        execution.document["nodes"][1]["operation"]["arguments"]["arguments"]["recipe"]["seed"]
        == 11
    )
    assert (
        second.execution.document["nodes"][1]["operation"]["arguments"]["arguments"]["recipe"][
            "seed"
        ]
        == 12
    )


def measured_flow():
    user = make_user()
    project = make_project(member=user)
    dataset = Dataset.objects.create(project=project, name="Development", intent="eval")
    land.land_rows(
        dataset,
        [
            {
                "input": {
                    "decision": {
                        "state": "A review",
                        "question": "Sentiment?",
                        "kind": "choice",
                        "options": ["positive", "negative"],
                    }
                },
                "expected_output": {"probabilities": [1, 0]},
            }
        ],
    )
    dataset.refresh_from_db()
    experiment = research_experiments.create(
        project,
        user,
        name="Measured comparison",
        objective="Compare recorded results",
        cells=[dataset.active_cell.pk],
        request_key="measured",
    )
    document = deepcopy(experiment.revisions.get(number=1).document)
    document["nodes"] += [
        {
            "id": "model",
            "kind": "model",
            "title": "Model",
            "position": {"x": 0, "y": 300},
            "config": {"model": "Qwen/Qwen3-0.6B"},
        },
        {
            "id": "evaluate",
            "kind": "evaluate",
            "title": "Development",
            "position": {"x": 500, "y": 0},
            "operation": {
                "tool": "benchmark",
                "arguments": {"operation": "run", "phase": "development"},
            },
        },
        {
            "id": "select",
            "kind": "compare",
            "title": "Select",
            "position": {"x": 900, "y": 0},
            "config": {"metric": "report.accuracy", "direction": "maximize"},
        },
    ]
    document["edges"] = [
        {"source": "data_0", "target": "evaluate", "output": "data", "input": "data"},
        {"source": "model", "target": "evaluate", "output": "model", "input": "model"},
        {"source": "evaluate", "target": "select", "output": "scores", "input": "scores"},
    ]
    document["outputs"] = {"selection": {"node": "select", "port": "scores"}}
    research_experiments.revise(
        experiment, expected_version=1, document=document, request_key="compare"
    )
    run = experiment_engine.start(experiment, user, revision=2, request_key="measured", budget={})
    # A settled native receipt is the boundary this replay test consumes.
    run.execution.nodes.filter(node="evaluate").update(
        state="completed",
        outputs={
            "scores": {
                "kind": "scores",
                "phase": "development",
                "protocol": "decision-v1",
                "data": str(dataset.active_cell.pk),
                "report": {"completion": {"status": "complete"}, "accuracy": 0.8},
            }
        },
    )
    experiment_engine.advance(run.pk)
    run.refresh_from_db()
    assert run.state == "completed", run.result
    return experiment, user, run


def test_reuse_recomputes_changed_comparison_and_retains_exact_measurement_provenance():
    experiment, user, original = measured_flow()
    document = deepcopy(experiment.revisions.get(number=2).document)
    document["nodes"][-1]["config"]["minimum"] = 0.7
    research_experiments.revise(
        experiment, expected_version=2, document=document, request_key="threshold"
    )
    client = APIClient()
    client.force_authenticate(user)
    request = {
        "revision": 3,
        "request_key": "reuse",
        "reuse_run": str(original.pk),
        "budget": {},
    }
    response = client.post(
        f"/api/research-experiments/{experiment.pk}/run/", request, format="json"
    )
    assert response.status_code == 200, response.data
    run = experiment.revisions.get(number=3).runs.get()
    reused = run.execution.nodes.get(node="evaluate")
    assert reused.reused_from_id == original.execution.nodes.get(node="evaluate").pk
    assert reused.action_id is None
    assert run.execution.nodes.get(node="select").state == "pending"
    experiment_engine.advance(run.pk)
    run.refresh_from_db()
    assert run.state == "completed"
    assert run.result["outputs"]["selection"]["selected"]["input"]["report"]["accuracy"] == 0.8
    assert not ResearchAction.objects.filter(agent__assignment=run, tool="benchmark").exists()
    repeated = client.post(
        f"/api/research-experiments/{experiment.pk}/run/", request, format="json"
    )
    assert repeated.status_code == 200, repeated.data
    assert experiment.revisions.get(number=3).runs.count() == 1


def test_tied_identical_branches_select_the_same_receipt_after_edge_reordering():
    experiment, user, measured = measured_flow()
    document = deepcopy(experiment.revisions.get(number=2).document)
    twin = deepcopy(next(node for node in document["nodes"] if node["id"] == "evaluate"))
    twin["id"] = "repeat"
    document["nodes"].append(twin)
    document["edges"] += [
        {"source": "data_0", "target": "repeat", "output": "data", "input": "data"},
        {"source": "repeat", "target": "select", "output": "scores", "input": "scores"},
    ]
    research_experiments.revise(
        experiment, expected_version=2, document=document, request_key="repeat"
    )
    original = experiment_engine.start(
        experiment, user, revision=3, request_key="repeat", budget={}
    )
    measured_output = measured.execution.nodes.get(node="evaluate").outputs
    for node in ("evaluate", "repeat"):
        output = deepcopy(measured_output)
        output["scores"]["report"]["measurement"] = node
        original.execution.nodes.filter(node=node).update(state="completed", outputs=output)
    assert (
        original.execution.nodes.get(node="evaluate").identity
        == original.execution.nodes.get(node="repeat").identity
    )
    experiment_engine.advance(original.pk)
    original.refresh_from_db()
    assert original.state == "completed"
    document["edges"].reverse()
    research_experiments.revise(
        experiment, expected_version=3, document=document, request_key="reorder"
    )
    selections = []
    for rerun in ([], ["select"]):
        run = experiment_engine.start(
            experiment,
            user,
            revision=4,
            request_key=f"reorder-{bool(rerun)}",
            budget={},
            reuse_run=original.pk,
            rerun_from=rerun,
        )
        experiment_engine.advance(run.pk)
        run.refresh_from_db()
        assert run.state == "completed", run.result
        selections.append(run.result["outputs"]["selection"]["selected"])
    assert selections[0] == selections[1]


def test_comparison_output_can_feed_another_comparison_without_losing_measurement_identity():
    experiment, user, original = measured_flow()
    document = deepcopy(experiment.revisions.get(number=2).document)
    document["nodes"].append(
        {
            "id": "accept",
            "kind": "compare",
            "title": "Accept measured candidate",
            "position": {"x": 1200, "y": 0},
            "config": {"metric": "report.accuracy", "direction": "maximize", "minimum": 0.7},
        }
    )
    document["edges"].append(
        {"source": "select", "target": "accept", "output": "scores", "input": "scores"}
    )
    document["outputs"] = {"accepted": {"node": "accept", "port": "scores"}}
    research_experiments.revise(
        experiment, expected_version=2, document=document, request_key="accept"
    )
    run = experiment_engine.start(
        experiment,
        user,
        revision=3,
        request_key="accept",
        reuse_run=original.pk,
        budget={},
    )
    experiment_engine.advance(run.pk)
    run.refresh_from_db()
    assert run.state == "completed", run.result
    chosen = run.result["outputs"]["accepted"]["selected"]
    measured = original.execution.nodes.get(node="evaluate").outputs["scores"]
    assert chosen["value"] == 0.8
    assert chosen["input"]["selected"]["input"] == measured
    assert chosen["input"]["protocol"] == measured["protocol"]
    assert chosen["input"]["data"] == measured["data"]
    assert not ResearchAction.objects.filter(agent__assignment=run, tool="benchmark").exists()


@pytest.mark.parametrize("change", ["model", "forced", "incomplete", "final", "unknown"])
def test_reuse_never_skips_changed_or_unsettled_measurements(change):
    experiment, user, original = measured_flow()
    document = deepcopy(experiment.revisions.get(number=2).document)
    if change == "model":
        document["nodes"][1]["config"]["model"] = {"model": "Qwen/Qwen3-1.7B"}
    elif change in {"incomplete", "final"}:
        receipt = original.execution.nodes.get(node="evaluate")
        if change == "incomplete":
            receipt.outputs["scores"]["report"]["completion"]["status"] = "partial"
        else:
            receipt.outputs["scores"]["phase"] = "final"
        receipt.save(update_fields=["outputs"])
    elif change == "unknown":
        action = research.claim(
            original.agents.get(parent__isnull=True), "unknown", "benchmark", {}
        )
        action.state = "unknown"
        action.save(update_fields=["state"])
        original.execution.nodes.filter(node="evaluate").update(action=action)
    research_experiments.revise(
        experiment, expected_version=2, document=document, request_key="change"
    )
    kwargs = dict(
        revision=3,
        request_key="replay",
        reuse_run=original.pk,
        budget={},
        rerun_from=["evaluate"] if change == "forced" else [],
    )
    if change == "unknown":
        with pytest.raises(InputValidationError, match="acknowledgements"):
            experiment_engine.start(experiment, user, **kwargs)
        return
    run = experiment_engine.start(experiment, user, **kwargs)
    assert run.execution.nodes.get(node="evaluate").state == "pending"
    assert run.execution.nodes.get(node="select").state == "pending"


def test_reuse_rejects_cross_project_runs_before_admission():
    experiment, user, _ = measured_flow()
    _, _, foreign = measured_flow()
    with pytest.raises(InputValidationError, match="in this project"):
        experiment_engine.start(
            experiment,
            user,
            revision=2,
            request_key="foreign",
            reuse_run=foreign.pk,
            budget={},
        )
    assert experiment.revisions.get(number=2).runs.count() == 1


def test_agent_can_plan_from_sealed_source_metadata_without_reading_held_out_rows():
    experiment, user = flow()
    document = deepcopy(experiment.revisions.get(number=2).document)
    document["nodes"][1]["operation"]["arguments"]["arguments"]["recipe"]["fractions"] = {
        "train": 0.6,
        "development": 0.2,
        "final": 0.2,
    }
    research_experiments.revise(
        experiment, expected_version=2, document=document, request_key="sealed"
    )
    original = experiment_engine.start(
        experiment, user, revision=3, request_key="partition", budget={}
    )
    experiment_engine.advance(original.pk)
    plan = DataPartitionPlan.objects.get()
    partition_plans.build(plan.pk)
    experiment_engine.advance(original.pk)
    run = research_experiments.start(
        experiment, user, revision=3, request_key="research", budget={}
    )
    training = plan.members.get(role="train").cell
    final = plan.members.get(role="final").cell
    assert research_tools.source_cell(run, training.pk).pk == training.pk
    for cell in [plan.source_cell, final]:
        with pytest.raises(InputValidationError, match="Sealed"):
            research_tools.source_cell(run, cell.pk)
    context = research_tools.visible_context(
        run, Explore(operation="read", reference=f"cell:{plan.source_cell_id}")
    )
    assert json.loads(context["content"]) == {"access": "metadata_only"}
    partition = research_tools.visible_context(run, Explore(operation="partitions"))[
        "input_partitions"
    ][0]
    assert partition["source"]["cell"] == str(plan.source_cell_id)
    assert partition["recipe"] == plan.recipe
    assert next(m for m in partition["members"] if m["role"] == "train")["access"] == "readable"
    assert next(m for m in partition["members"] if m["role"] == "final")["access"] == "sealed"
    unrelated = Dataset.objects.create(project=experiment.project, name="Unrelated", intent="train")
    land.land_rows(unrelated, [{"input": "different", "expected_output": "no"}])
    unrelated.refresh_from_db()
    with pytest.raises(InputValidationError, match="approved"):
        research_tools.source_cell(run, unrelated.active_cell.pk)
    sealed_experiment = research_experiments.create(
        experiment.project,
        user,
        name="Sealed input",
        objective="Inspect source",
        cells=[final.pk],
        request_key="final-input",
    )
    with pytest.raises(InputValidationError, match="Sealed qualification"):
        research_experiments.start(
            sealed_experiment, user, revision=1, request_key="no-read", budget={}
        )


def test_agent_can_rebind_a_sealed_prepared_descendant_to_its_exact_partition():
    experiment, user = flow()
    first = experiment_engine.start(experiment, user, revision=2, request_key="initial", budget={})
    experiment_engine.advance(first.pk)
    original = DataPartitionPlan.objects.get()
    partition_plans.build(original.pk)
    experiment_engine.advance(first.pk)
    prepared = original.members.get(role="train").cell
    recipe = {"seed": 91, "fractions": {"train": 0.6, "development": 0.2, "final": 0.2}}
    retained = partition_plans.request_plan(
        experiment.project,
        name="Prepared split",
        request_key="prepared",
        source_cell=prepared,
        recipe=recipe,
    )
    partition_plans.build(retained.pk)
    retained.refresh_from_db()
    parent = research_experiments.start(
        experiment, user, revision=2, request_key="research", budget={}
    )
    document = deepcopy(experiment.revisions.get(number=2).document)
    document["nodes"][0]["config"].update(
        cell=str(prepared.pk),
        dataset=str(prepared.dataset_id),
        fingerprint=prepared.fingerprint,
    )
    document["nodes"][1]["operation"]["arguments"]["arguments"]["recipe"] = retained.recipe
    action = research.claim(
        parent.agents.get(parent__isnull=True),
        "bind-prepared",
        "experiment",
        {"operation": "revise", "revision": 2, "document": document},
    )
    revision = research_tools.invoke(action)["revision"]
    with pytest.raises(InputValidationError, match="Sealed"):
        research_tools.source_cell(parent, prepared.pk)
    replay = experiment_engine.start(
        experiment,
        user,
        revision=revision,
        request_key="reuse-prepared",
        budget={},
    )
    experiment_engine.advance(replay.pk)
    replay.refresh_from_db()
    assert replay.state == "completed"
    assert replay.result["outputs"]["training"]["cell"] == str(
        retained.members.get(role="train").cell_id
    )
    assert DataPartitionPlan.objects.count() == 2


def test_incomplete_flow_reports_all_unconfigured_nodes_before_starting_work():
    experiment, user = flow()
    document = deepcopy(experiment.revisions.get(number=2).document)
    del document["nodes"][1]["operation"]
    document["nodes"].append(
        {
            "id": "predict",
            "kind": "predict",
            "title": "Candidate predictions",
            "position": {"x": 500, "y": 300},
            "config": {"model": {}},
        }
    )
    research_experiments.revise(
        experiment, expected_version=2, document=document, request_key="incomplete"
    )
    with pytest.raises(InputValidationError) as error:
        experiment_engine.start(experiment, user, revision=3, request_key="no-work", budget={})
    assert "partition" in str(error.value).lower()
    assert "model" in str(error.value).lower()
    assert not ResearchAssignment.objects.exists()
    assert not DataPartitionPlan.objects.exists()


@pytest.mark.parametrize("fault", ["recipe", "schema_only"])
def test_native_operation_contract_rejects_invalid_work_before_run_admission(fault):
    experiment, user = flow()
    document = deepcopy(experiment.revisions.get(number=2).document)
    arguments = document["nodes"][1]["operation"]["arguments"]
    if fault == "recipe":
        arguments["arguments"]["recipe"]["seed"] = -1
    else:
        arguments["describe"] = True
    research_experiments.revise(
        experiment, expected_version=2, document=document, request_key=fault
    )
    with pytest.raises(InputValidationError, match="seed|describe"):
        experiment_engine.start(experiment, user, revision=3, request_key=fault, budget={})
    assert not ResearchAssignment.objects.exists()
    assert not DataPartitionPlan.objects.exists()


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("training", {"operation": "create"}),
        ("training", {"operation": "propose"}),
        ("benchmark", {"operation": "run"}),
        ("serving", {"operation": "deploy"}),
        ("platform", {"name": "create_data_partition"}),
        ("platform", {"name": "run_dataset_pipeline"}),
    ],
)
def test_experiment_agent_cannot_bypass_the_flow_executor(tool, arguments):
    experiment, user = flow()
    parent = research_experiments.start(
        experiment, user, revision=2, request_key="research", budget={}
    )
    action = research.claim(parent.agents.get(parent__isnull=True), "bypass", tool, arguments)
    with pytest.raises(InputValidationError, match="experiment.run"):
        research_tools.invoke(action)
    assert not parent.campaigns.exists()
    assert not DataPartitionPlan.objects.exists()


def test_live_edits_leave_the_running_definition_and_receipts_unchanged():
    experiment, user = flow()
    run = experiment_engine.start(experiment, user, revision=2, request_key="pinned", budget={})
    original = deepcopy(run.execution.document)
    changed = deepcopy(experiment.revisions.get(number=2).document)
    changed["nodes"][1]["operation"]["arguments"]["arguments"]["recipe"]["fractions"] = {
        "train": 0.6,
        "development": 0.4,
    }
    revision = research_experiments.revise(
        experiment, expected_version=2, document=changed, request_key="edit-during-run"
    )
    experiment_engine.advance(run.pk)
    assert DataPartitionPlan.objects.get().recipe["fractions"] == {"train": 0.8, "development": 0.2}
    run.execution.refresh_from_db()
    assert run.execution.document == original
    assert revision.number == 3


@pytest.mark.parametrize("failure_when", ["admission", "execution"])
def test_failed_native_operation_keeps_failure_and_never_claims_success(failure_when):
    experiment, user = flow()
    run = experiment_engine.start(
        experiment,
        user,
        revision=2,
        request_key="bad",
        budget={},
    )
    if failure_when == "execution":
        experiment_engine.advance(run.pk)
    rows.frame_path(Dataset.objects.get().active_cell).write_bytes(b"corrupted retained input")
    if failure_when == "execution":
        partition_plans.build(DataPartitionPlan.objects.get().pk)
    experiment_engine.advance(run.pk)
    run.refresh_from_db()
    assert run.state == "unmet"
    assert run.result["failed_nodes"] == ["partition"]
    failed = run.execution.nodes.get(node="partition")
    assert failed.error and failed.error != "The native operation failed"
    observed = next(
        node
        for node in research_experiments.run_record(run)["nodes"]
        if node["node"] == "partition"
    )
    assert observed["result"]["error"] == failed.error
    if failure_when == "admission":
        assert failed.action.state == "failed"
        assert not DataPartitionPlan.objects.exists()
    else:
        assert DataPartitionPlan.objects.get().state == "failed"


@pytest.mark.parametrize("score", [0.2, 0.9])
def test_join_waits_for_all_branches_and_collects_only_the_selected_path(score):
    experiment, user = flow()
    document = deepcopy(experiment.revisions.get(number=2).document)
    document["nodes"] = [document["nodes"][0]] + [
        {
            "id": "measure",
            "kind": "evaluate",
            "title": "Measure",
            "position": {"x": 300, "y": 0},
            "config": {"outputs": {"scores": {"path": "scores.json", "kind": "evaluation"}}},
            "operation": {
                "tool": "workspace",
                "arguments": {"operation": "python", "code": "pass"},
            },
        },
        {
            "id": "route",
            "kind": "condition",
            "title": "Route",
            "position": {"x": 600, "y": 0},
            "config": {"predicate": {"path": "report.accuracy", "operator": "gte", "value": 0.8}},
        },
        *[
            {
                "id": name,
                "kind": "join",
                "title": name,
                "position": {"x": 900, "y": y},
                "config": {},
            }
            for name, y in [("good", 0), ("poor", 300), ("merged", 600)]
        ],
    ]
    document["edges"] = [
        {"source": "data_0", "target": "measure", "input": "data", "output": "data"},
        {"source": "measure", "target": "route", "input": "scores", "output": "scores"},
        {"source": "route", "target": "good", "input": "scores", "output": "passed"},
        {"source": "route", "target": "poor", "input": "scores", "output": "otherwise"},
        *[
            {"source": name, "target": "merged", "input": "scores", "output": "scores"}
            for name in ["good", "poor"]
        ],
    ]
    document["outputs"] = {"result": {"node": "merged", "port": "scores"}}
    research_experiments.revise(
        experiment, expected_version=2, document=document, request_key="branching"
    )
    run = experiment_engine.start(experiment, user, revision=3, request_key="join", budget={})
    # Resume from a retained measurement, with no repeated provider execution.
    run.execution.nodes.filter(node="measure").update(
        state="completed", outputs={"scores": {"kind": "scores", "report": {"accuracy": score}}}
    )
    experiment_engine.advance(run.pk)
    run.refresh_from_db()
    assert run.state == "completed"
    assert run.execution.nodes.get(node="good" if score >= 0.8 else "poor").state == "completed"
    assert run.execution.nodes.get(node="poor" if score >= 0.8 else "good").state == "skipped"
    assert (
        run.result["outputs"]["result"]["reports"][0]["reports"][0]["report"]["accuracy"] == score
    )
    assert not ResearchAction.objects.filter(tool="model").exists()


def test_parameters_and_missing_implementations_reject_before_admission():
    experiment, user = flow()
    with pytest.raises(InputValidationError, match="type"):
        experiment_engine.start(
            experiment,
            user,
            revision=2,
            request_key="bad-type",
            budget={},
            parameters={"seed": "11"},
        )
    assert not experiment.revisions.get(number=2).runs.exists()


def parent_flow(child, user, kind="subflow", extra=None):
    cell = child.revisions.get(number=2).document["nodes"][0]["config"]["cell"]
    parent = research_experiments.create(
        child.project,
        user,
        name="Reusable parent",
        objective="Execute the retained child revision",
        cells=[cell],
        request_key=f"parent-{kind}",
    )
    document = deepcopy(parent.revisions.get(number=1).document)
    document["nodes"].append(
        {
            "id": "reuse",
            "kind": kind,
            "title": "Partition recipe",
            "position": {"x": 500, "y": 0},
            "config": {
                "experiment": str(child.pk),
                "revision": 2,
                "parameters": {"seed": 123},
                "outputs": {"data": "training"},
                **(extra or {}),
            },
        }
    )
    port = next(iter(document["nodes"][-1]["config"]["outputs"]))
    document["outputs"] = {"training": {"node": "reuse", "port": port}}
    research_experiments.revise(
        parent, expected_version=1, document=document, request_key="child-reference"
    )
    return parent


@pytest.mark.parametrize("fault", ["connected_input", "mapped_input", "mapped_connected_input"])
def test_nested_static_errors_reject_before_any_flow_is_admitted(fault):
    child, user = flow()
    document = deepcopy(child.revisions.get(number=2).document)
    if fault in {"connected_input", "mapped_connected_input"}:
        document["nodes"][1]["operation"]["arguments"]["arguments"]["source_cell"] = (
            "00000000-0000-0000-0000-000000000001"
        )
    else:
        document["nodes"][1]["operation"]["arguments"]["arguments"]["recipe"]["seed"] = -1
    if fault != "connected_input":
        document["parameters"]["upstream"] = {"type": "object"}
    research_experiments.revise(child, expected_version=2, document=document, request_key=fault)
    parent = parent_flow(child, user, extra={"revision": 3})
    if fault != "connected_input":
        document = deepcopy(parent.revisions.get(number=2).document)
        document["nodes"][-1]["config"]["inputs"] = {"upstream": "data"}
        document["edges"] = [
            {"source": "data_0", "target": "reuse", "output": "data", "input": "data"}
        ]
        research_experiments.revise(
            parent, expected_version=2, document=document, request_key="mapped"
        )
    parent.refresh_from_db()
    with pytest.raises(InputValidationError, match="source_cell|seed"):
        experiment_engine.start(parent, user, revision=parent.version, request_key=fault, budget={})
    assert not ResearchAssignment.objects.exists()
    assert not DataPartitionPlan.objects.exists()


@pytest.mark.parametrize("persisted_state", ["running", "unknown"])
def test_partition_admission_recovers_after_crash_before_domain_record_exists(persisted_state):
    experiment, user = flow()
    run = experiment_engine.start(
        experiment, user, revision=2, request_key="interrupted", budget={}
    )
    receipt = run.execution.nodes.get(node="partition")
    principal = run.agents.get(parent__isnull=True)
    source = experiment_execution.cell_output(
        Cell.objects.get(pk=run.execution.document["nodes"][0]["config"]["cell"])
    )
    node = run.execution.document["nodes"][1]
    action = research.claim(
        principal,
        f"flow:{receipt.pk}",
        "platform",
        {
            **node["operation"]["arguments"],
            "arguments": {
                **node["operation"]["arguments"]["arguments"],
                "source_cell": source["cell"],
            },
        },
    )
    action.state = persisted_state
    action.experiment_revision = run.execution.revision
    action.experiment_node = "partition"
    action.experiment_inputs = {"data": source}
    action.started_at = timezone.now()
    action.save()
    assert not DataPartitionPlan.objects.exists()
    experiment_engine.advance(run.pk)
    experiment_engine.advance(run.pk)
    plan = DataPartitionPlan.objects.get()
    partition_plans.build(plan.pk)
    experiment_engine.advance(run.pk)
    run.refresh_from_db()
    assert run.state == "completed"
    assert DataPartitionPlan.objects.count() == 1
    assert principal.actions.filter(tool="platform").count() == 1


def test_subflow_pins_revision_and_shares_execution_authority():
    child, user = flow()
    parent = parent_flow(child, user)
    run = experiment_engine.start(parent, user, revision=2, request_key="nested", budget={})
    changed = deepcopy(child.revisions.get(number=2).document)
    changed["nodes"][1]["operation"]["arguments"]["arguments"]["recipe"]["fractions"] = {
        "train": 0.6,
        "development": 0.4,
    }
    research_experiments.revise(
        child, expected_version=2, document=changed, request_key="later-recipe"
    )
    experiment_engine.advance(run.pk)
    plan = DataPartitionPlan.objects.get()
    assert plan.recipe["fractions"] == {"train": 0.8, "development": 0.2}
    assert plan.recipe["seed"] == 123
    partition_plans.build(plan.pk)
    experiment_engine.advance(run.pk)
    run.refresh_from_db()
    assert run.state == "completed"
    assert run.result["outputs"]["training"]["cell"] == str(plan.members.get(role="train").cell_id)
    assert run.execution.scopes.count() == 2
    assert not ResearchAction.objects.exclude(agent__assignment=run).exists()
    assert not ResearchAction.objects.filter(tool="model").exists()


@pytest.mark.parametrize("concurrency", [1, 2])
def test_map_validates_every_known_binding_before_admitting_the_run(concurrency):
    child, user = flow()
    document = deepcopy(child.revisions.get(number=2).document)
    document["nodes"].append(
        {
            "id": "measure",
            "kind": "evaluate",
            "title": "Measure partition",
            "position": {"x": 1000, "y": 0},
            "config": {"outputs": {"scores": {"path": "scores.json", "kind": "evaluation"}}},
            "operation": {
                "tool": "workspace",
                "arguments": {"operation": "python", "code": "pass"},
            },
        }
    )
    document["outputs"] = {"measurements": {"node": "measure", "port": "scores"}}
    research_experiments.revise(child, expected_version=2, document=document, request_key="measure")
    parent = parent_flow(
        child,
        user,
        "map",
        {
            "revision": 3,
            "outputs": {"scores": "measurements"},
            "bindings": [{"seed": 1}, {"seed": "invalid"}],
            "concurrency": concurrency,
        },
    )
    document = deepcopy(parent.revisions.get(number=2).document)
    document["outputs"] = {"measurements": {"node": "reuse", "port": "scores"}}
    research_experiments.revise(
        parent, expected_version=2, document=document, request_key="map-output"
    )
    with pytest.raises(InputValidationError, match="declared type"):
        experiment_engine.start(parent, user, revision=3, request_key="invalid-batch", budget={})
    assert not parent.revisions.get(number=3).runs.exists()
    assert not DataPartitionPlan.objects.exists()
    assert not ResearchAction.objects.filter(tool="workspace").exists()


def test_bounded_iteration_keeps_each_attempt_and_does_not_relax_stop_criterion():
    child, user = flow()
    parent = parent_flow(
        child,
        user,
        "iterate",
        {
            "max_iterations": 2,
            "until": {"path": "training.kind", "operator": "eq", "value": "model"},
        },
    )
    run = experiment_engine.start(parent, user, revision=2, request_key="bounded", budget={})
    experiment_engine.advance(run.pk)
    first = DataPartitionPlan.objects.get()
    partition_plans.build(first.pk)
    experiment_engine.advance(run.pk)
    second = DataPartitionPlan.objects.exclude(pk=first.pk).get()
    partition_plans.build(second.pk)
    experiment_engine.advance(run.pk)
    run.refresh_from_db()
    assert run.state == "unmet"
    assert (
        run.execution.nodes.get(scope__parent__isnull=True, node="reuse").error
        == "Iteration limit reached without meeting the declared stop criterion"
    )
    assert run.execution.scopes.filter(parent__isnull=False, state="completed").count() == 2
    assert DataPartitionPlan.objects.count() == 2
    experiment_engine.advance(run.pk)
    assert DataPartitionPlan.objects.count() == 2


def test_definition_creation_does_not_start_an_agent_and_replays_exact_revision():
    experiment, user = flow()
    document = experiment.revisions.get(number=2).document
    client = APIClient()
    client.force_authenticate(user)
    body = {
        "project": str(experiment.project_id),
        "name": "Saved definition",
        "objective": "Retain reusable partitions",
        "cells": [document["nodes"][0]["config"]["cell"]],
        "document": document,
        "request_key": "definition",
    }
    first = client.post("/api/research-experiments/", body, format="json")
    assert first.status_code == 201, first.data
    assert first.data["version"] == 2
    assert first.data["record"]["document"]["outputs"] == document["outputs"]
    assert first.data["record"]["runs"] == []
    repeated = client.post("/api/research-experiments/", body, format="json")
    assert repeated.status_code == 201, repeated.data
    assert repeated.data["id"] == first.data["id"]
    body["document"]["nodes"][1]["title"] = "Changed definition"
    assert client.post("/api/research-experiments/", body, format="json").status_code == 400


def test_incompatible_evaluation_data_is_rejected_before_execution_admission():
    experiment, user = flow()
    document = deepcopy(experiment.revisions.get(number=2).document)
    document["nodes"] = document["nodes"][:1] + [
        {
            "id": "evaluate",
            "kind": "evaluate",
            "title": "Benchmark",
            "position": {"x": 500, "y": 0},
            "operation": {"tool": "benchmark", "arguments": {"operation": "run"}},
        }
    ]
    document["edges"] = [
        {"source": "data_0", "target": "evaluate", "input": "data", "output": "data"}
    ]
    document["outputs"] = {"scores": {"node": "evaluate", "port": "scores"}}
    research_experiments.revise(
        experiment, expected_version=2, document=document, request_key="invalid-eval"
    )
    with pytest.raises(InputValidationError, match="native decision"):
        experiment_engine.start(experiment, user, revision=3, request_key="invalid-eval", budget={})
    assert not experiment.revisions.get(number=3).runs.exists()
    assert not ResearchAction.objects.exists()


def test_stopping_a_flow_settles_its_nodes_and_native_partition():
    experiment, user = flow()
    run = experiment_engine.start(experiment, user, revision=2, request_key="stop", budget={})
    experiment_engine.advance(run.pk)
    research.stop(run)
    run.refresh_from_db()
    research_agent.reconcile(run)
    run.refresh_from_db()
    assert run.state == "cancelled"
    assert run.execution.nodes.get(node="partition").state == "cancelled"
    assert run.execution.nodes.get(node="data_0").state == "completed"
    assert DataPartitionPlan.objects.get().state == "cancelled"
    experiment_engine.advance(run.pk)
    assert DataPartitionPlan.objects.count() == 1


def test_retry_keeps_completed_inputs_and_failed_attempts_without_duplicate_dispatch():
    experiment, user = flow()
    run = experiment_engine.start(experiment, user, revision=2, request_key="retry", budget={})
    experiment_engine.advance(run.pk)
    first = DataPartitionPlan.objects.get()
    partition_plans.cancel(first)
    experiment_engine.advance(run.pk)
    run.refresh_from_db()
    assert run.state == "unmet"
    source_receipt = run.execution.nodes.get(node="data_0")
    research_agent.reconcile(run)
    experiment_engine.retry(run, request_key="retry-partition")
    experiment_engine.retry(run, request_key="retry-partition")
    experiment_engine.advance(run.pk)
    second = DataPartitionPlan.objects.exclude(pk=first.pk).get()
    partition_plans.build(second.pk)
    experiment_engine.advance(run.pk)
    run.refresh_from_db()
    assert run.state == "completed"
    assert run.execution.nodes.get(node="data_0").pk == source_receipt.pk
    assert list(
        run.execution.nodes.filter(node="partition")
        .order_by("attempt")
        .values_list("state", flat=True)
    ) == ["failed", "completed"]
    history = research_experiments.run_record(run)["nodes"]
    assert len([node for node in history if node["node"] == "partition" and node["current"]]) == 1
    assert DataPartitionPlan.objects.count() == 2
    assert not ResearchAction.objects.filter(tool="model").exists()


@pytest.mark.parametrize("unknown_charge", [0, 0.5])
def test_controller_flow_retry_retains_a_new_immutable_terminal_receipt(unknown_charge):
    experiment, user = flow()
    parent, action = agent_flow(experiment, user)
    research.complete(action, research_tools.invoke(action), cost=0)
    child = experiment_dispatch.owned(parent).get()
    if unknown_charge:
        lease = research.claim(
            child.agents.get(parent__isnull=True),
            "incurred-workspace",
            "workspace_lease",
            {},
            unknown_charge,
        )
        research.complete(lease, {"lease": "ended-without-invoice"})
    experiment_engine.advance(child.pk)
    failed = DataPartitionPlan.objects.get()
    partition_plans.cancel(failed)
    experiment_engine.advance(child.pk)
    experiment_dispatch.reconcile(parent)
    allocation = parent.agents.get(parent__isnull=True).actions.get(tool="flow_allocation")
    assert float(allocation.reservation_usd) == unknown_charge
    assert float(research.allowance(parent)["committed_usd"]) == unknown_charge
    previous = parent.artifacts.get(metadata__flow_run=str(child.pk))
    previous_bytes = research.artifact_bytes(previous, limit=100000)
    assert json.loads(previous_bytes)["state"] == "unmet"
    child.refresh_from_db()
    stale_observation = deepcopy(child)
    experiment_engine.retry(child, request_key="recovery")
    experiment_engine.retry(child, request_key="recovery")
    assert not experiment_dispatch.reconcile_run(parent, stale_observation)
    allocation = parent.agents.get(parent__isnull=True).actions.get(tool="flow_allocation")
    assert allocation.state == "running"
    assert allocation.cost_usd is None
    assert float(allocation.reservation_usd) == unknown_charge
    experiment_engine.advance(child.pk)
    partition_plans.build(DataPartitionPlan.objects.exclude(pk=failed.pk).get().pk)
    experiment_engine.advance(child.pk)
    experiment_dispatch.reconcile(parent)
    experiment_dispatch.reconcile(parent)
    allocation.refresh_from_db()
    current = parent.artifacts.get(pk=allocation.result["artifact"])
    assert current.pk != previous.pk
    assert json.loads(research.artifact_bytes(current, limit=100000))["state"] == "completed"
    assert research.artifact_bytes(previous, limit=100000) == previous_bytes
    assert parent.artifacts.filter(metadata__flow_run=str(child.pk)).count() == 2
    assert float(allocation.reservation_usd) == unknown_charge
    assert research_experiments.require_outputs(parent).pk == child.pk
    if unknown_charge:
        research.complete(lease, {"lease": "settled"}, cost=0.2)
        experiment_dispatch.reconcile(parent)
        allocation.refresh_from_db()
        assert float(allocation.reservation_usd) == 0.2
        assert float(research.allowance(parent)["committed_usd"]) == 0.2
        assert parent.artifacts.filter(metadata__flow_run=str(child.pk)).count() == 2


def test_stale_settlement_waits_for_retry_commit_without_releasing_its_reservation():
    experiment, user = flow()
    parent, action = agent_flow(experiment, user)
    research.complete(action, research_tools.invoke(action), cost=0)
    child = experiment_dispatch.owned(parent).get()
    source = Dataset.objects.get().active_cell
    path = rows.frame_path(source)
    original = path.read_bytes()
    path.write_bytes(b"unreadable source")
    experiment_engine.advance(child.pk)
    experiment_dispatch.reconcile(parent)
    allocation = parent.agents.get(parent__isnull=True).actions.get(tool="flow_allocation")
    assert allocation.cost_usd == 0
    child.refresh_from_db()
    assert child.state == "unmet"
    stale = deepcopy(child)
    path.write_bytes(original)
    started = Event()

    def settle_stale():
        close_old_connections()
        try:
            started.set()
            return experiment_dispatch.reconcile_run(parent, stale)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            ExperimentExecution.objects.select_for_update().get(pk=child.pk)
            experiment_engine.retry(child, request_key="concurrent-retry")
            future = pool.submit(settle_stale)
            assert started.wait(2)
            with pytest.raises(TimeoutError):
                future.result(timeout=0.1)
        assert future.result(timeout=5) is False
    allocation.refresh_from_db()
    assert allocation.state == "running"
    assert allocation.cost_usd is None
    assert allocation.reservation_usd == 0
    experiment_engine.advance(child.pk)
    partition_plans.build(DataPartitionPlan.objects.get().pk)
    experiment_engine.advance(child.pk)
    experiment_dispatch.reconcile(parent)
    allocation.refresh_from_db()
    receipt = parent.artifacts.get(pk=allocation.result["artifact"])
    assert json.loads(research.artifact_bytes(receipt, limit=100000))["state"] == "completed"


@pytest.mark.parametrize("path", ["/absolute.json", "result.json"])
def test_mapped_config_does_not_hide_known_python_output_constraints(path):
    child, user = flow()
    document = deepcopy(child.revisions.get(number=2).document)
    document["parameters"]["upstream"] = {"type": "object"}
    node = document["nodes"][1]
    node["kind"] = "transform"
    node["config"] = {
        "context": {"$parameter": "upstream"},
        "outputs": {"data": {"path": path, "kind": "data"}},
    }
    node["operation"] = {"tool": "workspace", "arguments": {"operation": "python", "code": "pass"}}
    document["outputs"] = {"training": {"node": "partition", "port": "data"}}
    research_experiments.revise(
        child, expected_version=2, document=document, request_key="deferred"
    )
    parent = parent_flow(child, user, extra={"revision": 3, "inputs": {"upstream": "data"}})
    document = deepcopy(parent.revisions.get(number=2).document)
    document["edges"] = [{"source": "data_0", "target": "reuse", "input": "data", "output": "data"}]
    research_experiments.revise(
        parent, expected_version=2, document=document, request_key="connect"
    )
    if path.startswith("/"):
        with pytest.raises(InputValidationError, match="Output files must be relative"):
            experiment_engine.start(parent, user, revision=3, request_key="deferred", budget={})
        assert not ResearchAssignment.objects.exists()
    else:
        run = experiment_engine.start(parent, user, revision=3, request_key="deferred", budget={})
        assert run.state == "running"


def test_replay_reuses_sealed_partition_without_reopening_source_or_changing_membership():
    experiment, user = flow()
    document = deepcopy(experiment.revisions.get(number=2).document)
    document["nodes"][1]["operation"]["arguments"]["arguments"]["recipe"]["fractions"] = {
        "train": 0.6,
        "development": 0.2,
        "final": 0.2,
    }
    research_experiments.revise(
        experiment, expected_version=2, document=document, request_key="sealed"
    )
    first = experiment_engine.start(
        experiment, user, revision=3, request_key="first-sealed", budget={}
    )
    experiment_engine.advance(first.pk)
    plan = DataPartitionPlan.objects.get()
    partition_plans.build(plan.pk)
    experiment_engine.advance(first.pk)
    second = experiment_engine.start(
        experiment, user, revision=3, request_key="replay-sealed", budget={}
    )
    experiment_engine.advance(second.pk)
    second.refresh_from_db()
    assert second.state == "completed"
    assert second.execution.nodes.get(node="partition").outputs["final"]["sealed"]
    assert second.result["outputs"]["training"]["cell"] == str(
        plan.members.get(role="train").cell_id
    )
    assert DataPartitionPlan.objects.count() == 1
    with pytest.raises(InputValidationError, match="Sealed qualification"):
        research_tools.source_cell(second, document["nodes"][0]["config"]["cell"])
    with pytest.raises(InputValidationError, match="original partition policy"):
        experiment_engine.start(
            experiment,
            user,
            revision=3,
            request_key="changed-split",
            parameters={"seed": 99},
            budget={},
        )
    assert experiment.revisions.get(number=3).runs.count() == 2


def test_research_is_explicit_bounded_and_does_not_repeat_on_flow_wakes():
    experiment, user = flow()
    document = deepcopy(experiment.revisions.get(number=2).document)
    document["nodes"] = [
        document["nodes"][0],
        {
            "id": "investigation",
            "kind": "research",
            "title": "Investigate data",
            "position": {"x": 500, "y": 0},
            "config": {
                "objective": "Inspect the source and retain a verified data artifact",
                "outputs": ["data"],
            },
        },
    ]
    document["edges"] = [
        {"source": "data_0", "output": "data", "target": "investigation", "input": "data"}
    ]
    document["outputs"] = {"data": {"node": "investigation", "port": "data"}}
    research_experiments.revise(
        experiment, expected_version=2, document=document, request_key="research"
    )
    run = experiment_engine.start(experiment, user, revision=3, request_key="research", budget={})
    experiment_engine.advance(run.pk)
    receipt = run.execution.nodes.get(node="investigation")
    child = experiment_research.assignment_for(receipt)
    assert "max_cost_usd" not in child.specification["budget"]
    assert child.specification["task"]["inputs"]["data"]["fingerprint"]
    assert child.agents.filter(role="evaluation").exists()
    experiment_engine.advance(run.pk)
    assert experiment_research.assignment_for(receipt).pk == child.pk
    assert run.agents.get(parent__isnull=True).actions.count() == 1
    child.state = "blocked"
    child.result = {
        "reason": "model_provider_unavailable",
        "retry_at": (timezone.now() + timedelta(minutes=1)).isoformat(),
    }
    child.save(update_fields=["state", "result"])
    experiment_engine.advance(run.pk)
    receipt.refresh_from_db()
    run.refresh_from_db()
    assert receipt.state == "waiting"
    assert run.state == "running"
    research.stop(run)
    run.refresh_from_db()
    research_agent.reconcile(run)
    child.refresh_from_db()
    assert child.state == "stopping"
    research_agent.reconcile(child)
    research_agent.reconcile(run)
    run.refresh_from_db()
    assert run.state == "cancelled"
    assert not ResearchAction.objects.filter(tool="model").exists()


def agent_flow(experiment, user, *, seed=12):
    parent = research_experiments.start(
        experiment, user, revision=2, request_key="agent", budget={}
    )
    action = research.claim(
        parent.agents.get(parent__isnull=True),
        "run-saved-flow",
        "experiment",
        {
            "operation": "run",
            "revision": 2,
            "parameters": {"seed": seed},
        },
    )
    return parent, action


def test_agent_dispatch_resumes_the_same_flow_and_requires_independent_output_review(fake_llm):
    experiment, user = flow()
    parent, action = agent_flow(experiment, user)
    with patch("overbae.tasks.research.advance_flow.delay") as dispatch:
        result = research_tools.invoke(action)
        repeat = research_tools.invoke(action)
    assert result["run"] == repeat["run"]
    assert dispatch.call_count == 1
    child = experiment_dispatch.owned(parent).get()
    assert child.execution.parameters == {"seed": 12}
    assert research_tools.pending_work(parent)
    action.state = "unknown"
    action.save(update_fields=["state"])
    experiment_dispatch.reconcile(parent)
    action.refresh_from_db()
    assert action.state == "completed"
    assert action.result["run"] == str(child.pk)
    experiment_engine.advance(child.pk)
    partition_plans.build(DataPartitionPlan.objects.get().pk)
    experiment_engine.advance(child.pk)
    experiment_dispatch.reconcile(parent)
    experiment_dispatch.reconcile(parent)
    assert not research_tools.pending_work(parent)
    research_experiments.require_outputs(parent)
    artifact = parent.artifacts.get(metadata__flow_run=str(child.pk))
    assert artifact.kind == "report"
    observation = experiment_dispatch.observations(parent)[0]
    assert observation["receipt"] == str(artifact.pk)
    assert observation["verification_subjects"] == [
        {"id": str(artifact.pk), "sha256": artifact.sha256, "role": "execution_receipt"}
    ]
    with pytest.raises(InputValidationError, match=str(artifact.pk)):
        research_team.require_verification(parent, [artifact])
    assert not ResearchAction.objects.filter(tool="model").exists()
    lead = parent.agents.get(parent__isnull=True)
    evaluator = parent.agents.get(role="evaluation")
    check = invoke(evaluator, "inspect_action", {"action": str(artifact.action_id)})
    handoff = invoke(
        evaluator,
        "finish",
        {
            "outcome": "completed",
            "summary": "Verified the current execution",
            "reviewed_artifacts": [str(artifact.pk)],
            "verification_verdict": "passed",
            "deliverables": [
                {
                    "name": "verification",
                    "findings": [
                        {
                            "kind": "observation",
                            "statement": "The exact current receipt contains completed partition outputs",
                            "evidence": [
                                {"kind": "action", "id": str(check.pk)},
                                {"kind": "artifact", "id": str(artifact.pk)},
                            ],
                        }
                    ],
                }
            ],
        },
    )
    review(lead, evaluator, handoff)
    retention = research.claim(lead, "report", "retain_artifact", {})
    report = research.retain(
        retention,
        Artifact(path="report.md", title="Results", kind="report"),
        b"The reproducible partitions were retained.",
    )
    research.complete(retention, research.artifact_record(report), cost=0)
    research_team.require_verification(parent, [artifact, report])

    def assess(request):
        payload = json.loads(request.messages[-1]["content"])
        assert payload["evidence"]["reports"] == [
            {
                "artifact": str(report.pk),
                "sha256": report.sha256,
                "text": "The reproducible partitions were retained.",
            }
        ]
        assert str(child.pk) in json.dumps(payload["evidence"]["verified_records"])
        return json.dumps(
            {
                "answers": {
                    key: {"choice": "pass", "reasoning": "Checked against the retained execution"}
                    for key in payload["questions"]
                }
            }
        )

    fake_llm.on(lambda request: bool(request.schema), assess)
    completed = invoke(
        lead,
        "finish",
        {
            "outcome": "completed",
            "summary": "Retained the reproducible partitions",
            "artifacts": [str(artifact.pk), str(report.pk)],
        },
    )
    assert completed.result["outcome"] == "completed"
    assert lead.actions.filter(tool="review_model").count() == 1
    report.sha256 = "0" * 64
    with pytest.raises(InputValidationError, match="Report bytes"):
        research_acceptance.check_completion(
            lead, [artifact, report], Finish(outcome="completed", summary="Changed report")
        )


@pytest.mark.parametrize("substitute", ["earlier_execution", "authored_metadata", "latest_failed"])
def test_completion_requires_the_native_receipt_of_the_latest_execution(substitute):
    experiment, user = flow()
    parent, first = agent_flow(experiment, user)
    research.complete(first, research_tools.invoke(first), cost=0)
    old = experiment_dispatch.owned(parent).get()
    experiment_engine.advance(old.pk)
    partition_plans.build(DataPartitionPlan.objects.get().pk)
    experiment_engine.advance(old.pk)
    experiment_dispatch.reconcile(parent)
    candidate = parent.artifacts.get(metadata__flow_run=str(old.pk))
    lead = parent.agents.get(parent__isnull=True)
    next_action = invoke(
        lead,
        "experiment",
        {"operation": "run", "revision": 2, "parameters": {"seed": 99}},
    )
    current = experiment_dispatch.owned(parent).get(pk=next_action.result["run"])
    experiment_engine.advance(current.pk)
    partition = DataPartitionPlan.objects.exclude(state="completed").get()
    if substitute == "latest_failed":
        partition_plans.cancel(partition)
    else:
        partition_plans.build(partition.pk)
    experiment_engine.advance(current.pk)
    experiment_dispatch.reconcile(parent)
    if substitute == "latest_failed":
        with pytest.raises(InputValidationError, match="Execute the current saved flow"):
            research_experiments.require_outputs(parent)
        return
    if substitute == "authored_metadata":
        retention = research.claim(lead, "authored-receipt", "retain_artifact", {})
        candidate = research.retain(
            retention,
            Artifact(
                path="report.json",
                title="Report",
                kind="report",
                metadata={"flow_run": str(current.pk)},
            ),
            b"An authored report is not the native execution receipt",
        )
        # Make metadata-only .first() resolution deterministically choose the substitute.
        type(candidate).objects.filter(pk=candidate.pk).update(id=UUID(int=1))
        candidate.pk = UUID(int=1)
        research.complete(retention, research.artifact_record(candidate), cost=0)
    evaluator = parent.agents.get(role="evaluation")
    check = invoke(evaluator, "inspect_action", {"action": str(candidate.action_id)})
    handoff = invoke(
        evaluator,
        "finish",
        {
            "outcome": "completed",
            "summary": "Reviewed the supplied artifact",
            "reviewed_artifacts": [str(candidate.pk)],
            "verification_verdict": "passed",
            "deliverables": [
                {
                    "name": "verification",
                    "findings": [
                        {
                            "kind": "observation",
                            "statement": "Inspected the supplied artifact identity",
                            "evidence": [
                                {"kind": "action", "id": str(check.pk)},
                                {"kind": "artifact", "id": str(candidate.pk)},
                            ],
                        }
                    ],
                }
            ],
        },
    )
    review(lead, evaluator, handoff)
    with pytest.raises(InputValidationError, match="independent evaluation"):
        research_team.require_verification(parent, [candidate])


def test_agent_flow_admission_does_not_allocate_a_money_ceiling():
    experiment, user = flow()
    parent, action = agent_flow(experiment, user)
    result = research_tools.invoke(action)
    child = experiment_dispatch.owned(parent).get()
    assert result["run"] == str(child.pk)
    assert "max_cost_usd" not in child.specification["budget"]
    assert "available_usd" not in research.allowance(parent)


def test_failure_before_native_submission_releases_the_unused_flow_reservation():
    experiment, user = flow()
    parent, action = agent_flow(experiment, user)
    with patch("overbae.tasks.research.advance_flow.delay"):
        research_tools.invoke(action)
    child = experiment_dispatch.owned(parent).get()
    rows.frame_path(Dataset.objects.get().active_cell).write_bytes(b"corrupted retained input")
    experiment_engine.advance(child.pk)
    experiment_dispatch.reconcile(parent)
    assert parent.agents.get(parent__isnull=True).actions.get(tool="flow_allocation").cost_usd == 0
    assert research.number(research.allowance(parent)["committed_usd"]) == 0


def test_stopping_the_lead_stops_its_flow_and_native_work():
    experiment, user = flow()
    parent, action = agent_flow(experiment, user)
    with patch("overbae.tasks.research.advance_flow.delay"):
        research_tools.invoke(action)
    child = experiment_dispatch.owned(parent).get()
    experiment_engine.advance(child.pk)
    research.stop(parent)
    parent.refresh_from_db()
    research_agent.reconcile(parent)
    child.refresh_from_db()
    assert child.state == "stopping"
    research_agent.reconcile(child)
    research_agent.reconcile(parent)
    parent.refresh_from_db()
    assert parent.state == "cancelled"
    assert DataPartitionPlan.objects.get().state == "cancelled"


def test_research_handoff_rejects_changed_artifact_bytes_before_admitting_outputs():
    experiment, user = flow()
    document = deepcopy(experiment.revisions.get(number=2).document)
    document["nodes"][1] = {
        "id": "audit",
        "kind": "research",
        "title": "Audit",
        "position": {"x": 500, "y": 0},
        "config": {"objective": "Audit source quality", "outputs": ["scores"]},
    }
    document["edges"] = [{"source": "data_0", "output": "data", "target": "audit", "input": "data"}]
    document["outputs"] = {"scores": {"node": "audit", "port": "scores"}}
    research_experiments.revise(
        experiment, expected_version=2, document=document, request_key="audit"
    )
    run = experiment_engine.start(experiment, user, revision=3, request_key="audit", budget={})
    experiment_engine.advance(run.pk)
    receipt = run.execution.nodes.get(node="audit")
    child = experiment_research.assignment_for(receipt)
    action = research.claim(child.agents.get(parent__isnull=True), "report", "artifact", {})
    artifact = research.retain(
        action, Artifact(path="report.json", title="Audit", kind="evaluation"), b'{"score":0.4}'
    )
    child.state = "completed"
    child.result = {
        "artifacts": [str(artifact.pk)],
        "deliverables": [{"name": "scores", "artifacts": [str(artifact.pk)]}],
    }
    child.save(update_fields=["state", "result"])
    with artifact.file.open("wb") as file:
        file.write(b'{"score":1.0}')
    experiment_engine.advance(run.pk)
    receipt.refresh_from_db()
    run.refresh_from_db()
    assert run.state == "unmet"
    assert receipt.outputs == {}
    assert "no longer matches" in receipt.error


def test_historical_training_allocations_do_not_block_flow_admission():
    experiment, user = flow()
    document = deepcopy(experiment.revisions.get(number=2).document)
    document["nodes"].extend(
        [
            {
                "id": "model",
                "kind": "model",
                "title": "Model",
                "position": {"x": 0, "y": 200},
                "config": {"model": "Cloudflare/clef-flash"},
            },
            {
                "id": "train",
                "kind": "train",
                "title": "Train",
                "position": {"x": 900, "y": 0},
                "config": {
                    "trial": {
                        "name": "Candidate",
                        "hyperparameters": {},
                        "rationale": "Train the declared candidate",
                        "allocation_usd": 12,
                        "max_seconds": 600,
                    }
                },
                "operation": {
                    "tool": "training",
                    "arguments": {
                        "operation": "create",
                        "arguments": {
                            "task": "Classify the cases",
                            "metric": "/eval_loss",
                            "direction": "minimize",
                            "budget": {
                                "max_cost_usd": 12,
                                "max_seconds": 1800,
                                "max_trials": 1,
                                "max_decisions": 1,
                                "evaluation_reserve_usd": 2,
                            },
                        },
                    },
                },
            },
        ]
    )
    document["edges"].extend(
        [
            {"source": "partition", "output": "train", "target": "train", "input": "data"},
            {
                "source": "partition",
                "output": "development",
                "target": "train",
                "input": "development",
            },
            {"source": "model", "output": "model", "target": "train", "input": "model"},
        ]
    )
    document["outputs"] = {"model": {"node": "train", "port": "model"}}
    research_experiments.revise(
        experiment, expected_version=2, document=document, request_key="training"
    )
    admitted = experiment_engine.start(
        experiment, user, revision=3, request_key="native-training", budget={}
    )
    assert not DataPartitionPlan.objects.exists()
    assert admitted.state == "running"
    assert not admitted.campaigns.exists()


@pytest.mark.parametrize("missing", ["development", "all"])
def test_missing_native_output_fails_its_producer_before_downstream_execution(missing):
    experiment, user = flow()
    run = experiment_engine.start(
        experiment, user, revision=2, request_key="missing-output", budget={}
    )
    experiment_engine.advance(run.pk)
    plan = DataPartitionPlan.objects.get()
    partition_plans.build(plan.pk)
    (plan.members.all() if missing == "all" else plan.members.filter(role=missing)).delete()
    experiment_engine.advance(run.pk)
    producer = run.execution.nodes.get(node="partition")
    assert producer.state == "failed"
    assert "development" in producer.error
    assert not producer.outputs


def test_resolved_dataset_identity_is_checked_before_native_submission():
    experiment, user = flow()
    run = experiment_engine.start(
        experiment, user, revision=2, request_key="stale-input", budget={}
    )
    source = run.execution.nodes.get(node="data_0")
    experiment_engine.execute({"execution": str(run.execution.pk), "ready": [str(source.pk)]})
    source.refresh_from_db()
    source.outputs["data"]["fingerprint"] = "changed"
    source.save(update_fields=["outputs"])
    experiment_engine.advance(run.pk)
    producer = run.execution.nodes.get(node="partition")
    assert producer.state == "failed"
    assert "fingerprint" in producer.error.lower()
    assert not DataPartitionPlan.objects.exists()
    assert not ResearchAction.objects.filter(experiment_node="partition").exists()


def test_admitted_node_retry_reuses_receipt_without_rechecking_mutable_readiness():
    experiment, user = flow()
    run = experiment_engine.start(
        experiment, user, revision=2, request_key="retry-receipt", budget={}
    )
    experiment_engine.advance(run.pk)
    receipt = run.execution.nodes.select_related("action__agent", "execution__revision").get(
        node="partition"
    )
    node = next(item for item in run.execution.document["nodes"] if item["id"] == "partition")
    plan = DataPartitionPlan.objects.get()
    Cell.objects.filter(pk=receipt.inputs["data"]["cell"]).update(state="error")
    repeated = experiment_execution.submit(
        receipt.action.agent,
        run.execution.revision,
        node,
        receipt.inputs,
        key=receipt.action.request_key,
    )
    assert repeated.pk == receipt.action_id
    assert DataPartitionPlan.objects.get().pk == plan.pk
    with pytest.raises(InputValidationError, match="unavailable"):
        experiment_execution.submit(
            receipt.action.agent,
            run.execution.revision,
            node,
            receipt.inputs,
            key="new-admission",
        )
    changed = deepcopy(receipt.inputs)
    changed["data"]["fingerprint"] = "changed"
    with pytest.raises(InputValidationError, match="different"):
        experiment_execution.submit(
            receipt.action.agent,
            run.execution.revision,
            node,
            changed,
            key=receipt.action.request_key,
        )
