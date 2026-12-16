import json
from copy import deepcopy
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import close_old_connections, connection
from django.utils import timezone
from factories import archive_assignment, make_project, make_user
from test_research_experiments import case, continuation
from test_research_team import assignment as independent_assignment
from test_research_team import invoke

from overbae.core.errors import InputValidationError
from overbae.models import (
    Dataset,
    ExperimentNodeExecution,
    ProjectMembership,
    ResearchAction,
    ResearchAssignment,
)
from overbae.services import (
    experiment_dispatch,
    experiment_engine,
    experiment_research,
    research,
    research_agent,
    research_experiments,
)
from overbae.services.datasets import land
from overbae.tasks.research import advance_flow

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("experiments")]


def flow():
    user = make_user()
    project = make_project(member=user)
    dataset = Dataset.objects.create(
        project=project,
        name="Cases",
    )
    land.land_rows(dataset, [case(i, str(i % 2)) for i in range(40)])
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


def admit_node(experiment, user, *, revision, node, request_key="admitted-node"):
    run = experiment_engine.start(
        experiment, user, revision=revision, request_key=request_key, budget={}
    )
    scope = run.execution.scopes.get(parent__isnull=True)
    receipt = scope.nodes.get(node=node)
    for _ in range(scope.nodes.count() + 1):
        ready = experiment_engine.inspect_scope(scope)
        assert ready, list(scope.nodes.values("node", "state", "error"))
        experiment_engine.execute({"execution": str(run.pk), "ready": ready})
        receipt.refresh_from_db()
        if receipt.action_id:
            assert receipt.state == "waiting", receipt.error
            assert receipt.action.state == "completed", receipt.action.result
            return run, receipt
    raise AssertionError("The requested native node was not admitted")


@pytest.fixture(autouse=True)
def openrouter(fake_llm):
    # A benchmark compares OpenRouter models that report token probabilities.
    fake_llm.catalog_payload = [
        {
            "id": "openai/gpt-4o",
            "name": "GPT-4o",
            "supported_parameters": ["logprobs", "top_logprobs"],
            "pricing": {"prompt": "0.000001", "completion": "0.000002"},
            "architecture": {"modality": "text->text"},
        }
    ]
    return fake_llm


def measured_flow():
    user = make_user()
    project = make_project(member=user)
    dataset = Dataset.objects.create(
        project=project,
        name="Development",
    )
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
            "id": "evaluate",
            "kind": "evaluate",
            "title": "Development",
            "position": {"x": 500, "y": 0},
            "operation": {
                "tool": "benchmark",
                "arguments": {
                    "operation": "run",
                    "phase": "development",
                    "baseline": "reference",
                    "participants": [
                        {
                            "key": "reference",
                            "name": "Reference",
                            "kind": "external",
                            "model": "openai/gpt-4o",
                        }
                    ],
                },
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
                "sample_manifest": "frozen-sample",
                "data": str(dataset.active_cell.pk),
                "report": {"completion": {"status": "complete"}, "accuracy": 0.8},
            }
        },
    )
    experiment_engine.advance(run.pk)
    run.refresh_from_db()
    assert run.state == "completed", run.result
    experiment.refresh_from_db()
    return experiment, user, run


@pytest.mark.parametrize("state", ["running", "completed", "cancelled", "blocked"])
def test_delayed_delivery_and_retry_preserve_archived_receipts(state):
    assignment, _ = independent_assignment()
    user, project = assignment.created_by, assignment.project
    execution = archive_assignment(assignment)
    assignment.state = state
    assignment.result = {"record": "original"}
    assignment.save(update_fields=["state", "result"])
    scope = execution.scopes.create(document=execution.document)
    receipt = execution.nodes.create(
        scope=scope, node="inspect", identity="c" * 64, state="failed", error="Source unavailable"
    )
    archived = execution.revision.experiment
    original = research_experiments.describe(archived)
    for _ in range(2):
        advance_flow(str(execution.pk))
    with pytest.raises(InputValidationError, match="retired"):
        experiment_engine.retry(assignment, request_key="retry")
    with pytest.raises(InputValidationError, match="retired"):
        experiment_engine.start(
            archived, user, revision=1, request_key="reuse", reuse_run=assignment.pk, budget={}
        )
    with pytest.raises(InputValidationError, match="retired"):
        research_experiments.revise(
            archived, expected_version=1, document={"nodes": [], "edges": []}, request_key="edit"
        )
    assert research_experiments.describe(archived) == original
    assert original["runs"][0]["result"] == {"record": "original"}
    assert execution.nodes.get().pk == receipt.pk and not ResearchAction.objects.exists()
    assert ResearchAssignment.objects.filter(project=project).count() == 1


def staged_scope(run, stages, edges=()):
    """A started run's flow replaced by stages in given states: name -> (kind, state).
    Each edge is (source, port, target)."""
    scope = run.execution.scopes.get()
    scope.document = {
        **scope.document,
        "nodes": [
            {"id": name, "kind": kind, "title": name, "position": {"x": 0, "y": 0}, "config": {}}
            for name, (kind, _) in stages.items()
        ],
        "edges": [
            {"source": source, "output": port, "target": target, "input": port}
            for source, port, target in edges
        ],
        "outputs": {},
    }
    scope.save(update_fields=["document"])
    scope.nodes.all().delete()
    for name, (_, state) in stages.items():
        ExperimentNodeExecution.objects.create(
            execution=run.execution,
            scope=scope,
            node=name,
            identity=name,
            state=state,
            outputs={port: {"kind": port} for source, port, _ in edges if source == name},
        )
    return scope


def ready(scope):
    waiting = {str(node.pk): node.node for node in scope.nodes.all()}
    return [waiting[identifier] for identifier in experiment_engine.inspect_scope(scope)]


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


def investigating(experiment, user):
    """A started flow whose one stage is an adaptive investigation: the run, the stage's
    receipt and the investigation it started."""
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
    return run, receipt, experiment_research.assignment_for(receipt)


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


def connected(function):
    close_old_connections()
    try:
        return function()
    finally:
        connection.close()


def observe_lock_attempt(function, model, entered):
    def observed(execute, sql, params, many, context):
        if "FOR UPDATE" in sql.upper() and model._meta.db_table in sql:
            entered.set()
        return execute(sql, params, many, context)

    with connection.execute_wrapper(observed):
        return function()


def selected_child_with_queued_followup():
    experiment, user, baseline = measured_flow()
    parent = research_experiments.start(
        experiment, user, revision=experiment.version, request_key="parent-selection", budget={}
    )
    admission = continuation(parent, baseline)
    launched = invoke(
        parent.agents.get(parent__isnull=True),
        "experiment",
        {
            "operation": "run",
            "revision": 2,
            "reuse_run": str(baseline.pk),
            "rerun_from": ["select"],
            "admission": admission,
        },
        key="select-again",
    )
    child = ResearchAssignment.objects.get(pk=launched.result["run"])
    assert child.execution.nodes.get(node="select").state == "pending"
    experiment_engine.advance(child.pk)
    child.refresh_from_db()
    assert child.state == "completed"
    assert child.result["outputs"]["selection"]["selected"]["input"]["report"]["accuracy"] == 0.8
    followup = research.claim(
        parent.agents.get(parent__isnull=True),
        "queued-followup",
        "experiment",
        {"operation": "run", "revision": 2, "admission": continuation(parent, child)},
    )
    return experiment, parent, child, followup


def controlled_partition_check():
    experiment, user = flow()
    document = deepcopy(experiment.revisions.get(number=2).document)
    document["nodes"].append(
        {
            "id": "check",
            "kind": "check_data",
            "title": "Check the partition",
            "position": {"x": 800, "y": 0},
            "config": {},
            "operation": {
                "tool": "platform",
                "arguments": {
                    "name": "check_data",
                    "arguments": {"row_schema": {"type": "object", "required": ["input"]}},
                },
            },
        }
    )
    document["edges"].append(
        {"source": "partition", "target": "check", "output": "train", "input": "data"}
    )
    document["outputs"] = {"checked": {"node": "check", "port": "data"}}
    research_experiments.revise(
        experiment, expected_version=2, document=document, request_key="check-partition"
    )
    controller = research_experiments.start(
        experiment, user, revision=3, request_key="controller", budget={}
    )
    with patch("overbae.tasks.research.advance_flow.delay"):
        action = invoke(
            controller.agents.get(parent__isnull=True),
            "experiment",
            {"operation": "run", "revision": 3, "max_seconds": 600},
        )
    run = ResearchAssignment.objects.get(pk=action.result["run"])
    with patch("overbae.tasks.data_partitions.build_plan.delay"):
        experiment_engine.advance(run.pk)
    partition = run.execution.nodes.select_related("action").get(node="partition")
    assert partition.state == "waiting"
    assert run.execution.nodes.get(node="check").action_id is None
    return controller, run, partition


def exhaust_controller(controller):
    lead = controller.agents.get(parent__isnull=True)
    lead.state, lead.result = "exhausted", {"reason": "model_call_limit"}
    lead.save(update_fields=["state", "result"])
    research_agent.exhaust(lead)
    controller.refresh_from_db()
    assert controller.state == "exhausted"


@pytest.mark.covers("recovery")
@pytest.mark.parametrize("disposition", ["model_call_limit", "stopped", "revoked", "deadline"])
def test_terminal_flow_receipt_settles_after_controller_authority_ends(disposition):
    parent, lead = independent_assignment()
    user = parent.created_by
    action = ResearchAction.objects.create(
        agent=lead,
        request_key="saved-dispatch",
        fingerprint="d" * 64,
        tool="experiment",
        arguments={"operation": "run", "revision": 1},
        state="completed",
        cost_usd=0,
    )
    child = ResearchAssignment.objects.create(
        project=parent.project,
        created_by=user,
        context=parent.context,
        request_key="saved-child",
        fingerprint="e" * 64,
        specification={
            **parent.specification,
            "task": {"controller_assignment": str(parent.pk), "controller_action": str(action.pk)},
        },
        deadline=parent.deadline,
        state="completed",
        result={"outputs": {}},
        completed_at=timezone.now(),
    )
    execution = archive_assignment(child)
    child.specification["task"].update(
        experiment=str(execution.revision.experiment_id), revision=execution.revision.number
    )
    child.save(update_fields=["specification"])
    allocation = ResearchAction.objects.create(
        agent=lead,
        request_key=f"flow-allocation:{action.pk}",
        fingerprint="f" * 64,
        tool="flow_allocation",
        arguments=action.arguments,
        result={"run": str(child.pk)},
        state="running",
    )
    lead = parent.agents.get(parent__isnull=True)
    assert allocation.state == "running"
    record = experiment_dispatch.receipt_record(child)
    with pytest.raises(InputValidationError):
        research.claim(
            lead,
            "forged-receipt",
            "flow_receipt",
            {**record, "state": "cancelled"},
            effect=child.execution,
        )
    for tool in ("model", "artifact"):
        with pytest.raises(InputValidationError):
            research.claim(lead, f"forged-{tool}", tool, record, effect=child.execution)
    assert not parent.artifacts.filter(metadata__flow_run=str(child.pk)).exists()
    if disposition == "model_call_limit":
        parent.specification["budget"]["max_model_calls"] = 1
        parent.save(update_fields=["specification"])
        last = research.claim(lead, "last-model", "model", {})
        research.complete(last, {}, cost=0)
        research_agent.think(research_agent.lease(lead.pk), 1)
        parent.refresh_from_db()
        assert parent.state == "exhausted"
    elif disposition == "stopped":
        with patch("overbae.tasks.research.settle_stop.delay"):
            research.stop(parent)
    elif disposition == "revoked":
        ProjectMembership.objects.filter(project=parent.project, user=user).delete()
    else:
        ResearchAssignment.objects.filter(pk=parent.pk).update(
            deadline=timezone.now() - timedelta(seconds=1)
        )
    assert experiment_dispatch.reconcile(parent)
    assert experiment_dispatch.reconcile(parent)
    allocation.refresh_from_db()
    assert allocation.state == "completed" and allocation.result["run"] == str(child.pk)
    artifact = parent.artifacts.get(metadata__flow_run=str(child.pk))
    assert allocation.result["artifact"] == str(artifact.pk)
    assert artifact.action.tool == "flow_receipt" and artifact.action.state == "completed"
    observed = json.loads(research.artifact_bytes(artifact, limit=100000))
    assert observed["run"] == str(child.pk) and observed["state"] == "completed"
    assert observed["definition"] == child.execution.fingerprint
    assert parent.artifacts.filter(metadata__flow_run=str(child.pk)).count() == 1
    assert lead.actions.filter(tool="flow_receipt").count() == 1
    assert research.claim(lead, "new-flow", "experiment", {"operation": "run"}).state == "denied"
    assert ResearchAssignment.objects.filter(project=parent.project).count() == 2
