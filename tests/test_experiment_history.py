from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone
from factories import archive_assignment, make_project
from jsonschema import Draft202012Validator
from test_research_experiments import case, selected_campaign
from test_research_science import final_comparison_request
from test_research_team import assignment

from overbae.core.errors import InputValidationError
from overbae.models import Cell, Dataset, NativeEvaluationPlan, ResearchAction
from overbae.services import (
    context_graph,
    execution_mandates,
    experiment_assets,
    experiment_compiler,
    experiment_engine,
    experiment_execution,
    research,
    research_benchmarks,
    research_experiments,
    research_science,
    research_tools,
)
from overbae.services.datasets import land

pytestmark = [pytest.mark.django_db, pytest.mark.covers("experiments")]


@pytest.mark.parametrize(
    "operation,arguments",
    [
        ("create_trace_dataset", {"sync": str(uuid4()), "name": "Archived", "intent": "train"}),
        (
            "verify_deployment",
            {
                "deployment": str(uuid4()),
                "checks": [
                    {
                        "messages": [{"role": "user", "content": "Ready?"}],
                        "response_schema": {"type": "object"},
                    }
                ],
            },
        ),
        ("measure_serving", {"evaluation": str(uuid4()), "name": "Archived"}),
    ],
)
def test_archived_native_contracts_remain_readable_but_cannot_execute(operation, arguments):
    owner, _ = assignment()
    request = {"name": operation, "arguments": arguments, "describe": False}
    Draft202012Validator(experiment_compiler.operation_schema("platform", operation)).validate(
        request
    )
    action = research.claim(owner.agents.get(parent__isnull=True), "retired", "platform", request)
    with pytest.raises((InputValidationError, ValueError)):
        research_tools.invoke(action)
    assert not Dataset.objects.filter(project=owner.project).exists()
    assert not NativeEvaluationPlan.objects.filter(project=owner.project).exists()


def definition(name, kind, **values):
    return {
        "id": name,
        "kind": kind,
        "title": name,
        "position": {"x": 0, "y": 0},
        "config": {},
        **values,
    }


def retained_scope(nodes, *, edges=(), outputs=None, owner=None):
    owner = owner or assignment()[0]
    execution = archive_assignment(owner)
    document = {"nodes": nodes, "edges": list(edges), "outputs": outputs or {}}
    revision = execution.revision
    revision.document = document
    revision.fingerprint = context_graph.fingerprint(document)
    revision.save(update_fields=["document", "fingerprint"])
    execution.document = document
    execution.fingerprint = context_graph.fingerprint(
        {"document": document, "parameters": execution.parameters}
    )
    execution.save(update_fields=["document", "fingerprint"])
    return owner, execution.scopes.create(document=document, parameters=execution.parameters)


def receipt(scope, name, **values):
    values.setdefault("identity", research_experiments.node_identity(scope.document, name))
    return scope.nodes.create(execution=scope.execution, node=name, **values)


def source_dataset(owner):
    dataset = Dataset.objects.create(project=owner.project, name="Retained source")
    land.land_rows(dataset, [case(index) for index in range(40)])
    dataset.refresh_from_db()
    return dataset


def test_latest_receipts_preserve_superseded_attempts():
    _, scope = retained_scope([definition("inspect", "research")])
    latest = receipt(scope, "inspect", attempt=2, state="completed")
    earlier = receipt(scope, "inspect", attempt=0, state="failed", error="Unavailable")
    assert experiment_engine.latest_nodes(scope)["inspect"].pk == latest.pk
    earlier.refresh_from_db()
    assert earlier.state == "failed" and earlier.error == "Unavailable"
    assert scope.nodes.count() == 2


def test_inline_model_input_preserves_selected_configuration():
    selected = {
        "model": "Cloudflare/clef-flash",
        "name": "Candidate",
        "instructions": "Use retained policy",
    }
    target = definition("train", "train", config={"model": selected})
    _, scope = retained_scope([target])
    assert experiment_engine.inputs_for(scope, target, {}) == {
        "model": {"kind": "model", **selected, "fingerprint": context_graph.fingerprint(selected)}
    }


@pytest.mark.parametrize(
    "kind,state,allowed",
    [
        ("evaluate", "completed", False),
        ("join", "pending", False),
        ("join", "failed", False),
        ("join", "cancelled", False),
        ("join", "completed", True),
        ("join", "skipped", True),
    ],
)
def test_missing_outputs_are_omitted_only_from_settled_join_branches(kind, state, allowed):
    target = definition("target", kind)
    _, scope = retained_scope(
        [definition("source", "evaluate"), target],
        edges=[{"source": "source", "output": "scores", "target": "target", "input": "scores"}],
    )
    receipt(scope, "source", state=state)
    receipts = experiment_engine.latest_nodes(scope)
    if allowed:
        assert experiment_engine.inputs_for(scope, target, receipts) == {}
    else:
        with pytest.raises(InputValidationError, match="upstream output"):
            experiment_engine.inputs_for(scope, target, receipts)


@pytest.mark.parametrize("same_identity", [False, True])
def test_many_inputs_keep_order_when_saved_edges_are_reordered(same_identity):
    target = definition("compare", "compare")
    _, scope = retained_scope(
        [definition("left", "evaluate"), definition("right", "evaluate"), target],
        edges=[
            {"source": name, "output": "scores", "target": "compare", "input": "scores"}
            for name in ("left", "right")
        ],
    )
    left, right = (
        {"kind": "scores", "report": {"score": 0.4}},
        {"kind": "scores", "report": {"score": 0.8}},
    )
    receipt(scope, "left", identity="b" * 64, state="completed", outputs={"scores": left})
    receipt(
        scope,
        "right",
        identity=("b" if same_identity else "a") * 64,
        state="completed",
        outputs={"scores": right},
    )
    receipts = experiment_engine.latest_nodes(scope)
    first = experiment_engine.inputs_for(scope, target, receipts)
    scope.document["edges"].reverse()
    assert experiment_engine.inputs_for(scope, target, receipts) == first
    assert len(first["scores"]) == 2 and left in first["scores"] and right in first["scores"]
    if not same_identity:
        assert first["scores"] == [right, left]


@pytest.mark.parametrize("changed", [None, "fingerprint", "kind", "project"])
def test_model_binding_requires_pinned_candidate_in_its_project(changed):
    owner, _ = assignment()
    asset = experiment_assets.publish(
        owner.project,
        owner.created_by,
        kind="candidate",
        name="Candidate",
        specification={"kind": "catalogue", "model": "openai/gpt-5-mini"},
        request_key="candidate",
    )
    _, scope = retained_scope([definition("model", "model")], owner=owner)
    config = {"asset": str(asset.pk), "fingerprint": asset.fingerprint}
    if changed == "fingerprint":
        config["fingerprint"] = "0" * 64
    elif changed == "kind":
        asset.kind = "suite"
        asset.save(update_fields=["kind"])
    elif changed == "project":
        asset.project = make_project(member=owner.created_by)
        asset.save(update_fields=["project"])
    if changed:
        with pytest.raises(InputValidationError):
            experiment_engine.model_binding(scope.execution, config)
    else:
        assert experiment_engine.model_binding(scope.execution, config) == {
            "model": {"kind": "model", "asset": str(asset.pk), "fingerprint": asset.fingerprint}
        }


@pytest.mark.parametrize("changed", ["deleted", "identity", "verification"])
def test_checkpoint_binding_is_reverified_when_consumed(changed):
    owner, _ = assignment()
    campaign, _ = selected_campaign(owner, owner.created_by, source_dataset(owner))
    job = campaign.selected
    asset = experiment_assets.publish(
        owner.project,
        owner.created_by,
        kind="candidate",
        name="Retained checkpoint",
        specification={"kind": "checkpoint", "job": str(job.pk)},
        request_key="checkpoint",
    )
    _, scope = retained_scope([definition("model", "model")], owner=owner)
    config = {"asset": str(asset.pk), "fingerprint": asset.fingerprint}
    assert experiment_engine.model_binding(scope.execution, config) == {
        "model": {"kind": "model", **asset.definition["checkpoint"]}
    }
    checkpoint = job.retained_checkpoints.get(key="1:20")
    if changed == "deleted":
        checkpoint.state = "deleted"
    elif changed == "identity":
        checkpoint.identity = "e" * 64
    else:
        checkpoint.verification = {"reload_verified": False}
    checkpoint.save(update_fields=["state", "identity", "verification"])
    with pytest.raises(InputValidationError, match="checkpoint"):
        experiment_engine.model_binding(scope.execution, config)


@pytest.mark.parametrize("fault", [None, "missing", "format"])
def test_retained_native_output_must_satisfy_declared_contract(fault):
    producer = definition(
        "partition",
        "split",
        operation={
            "tool": "platform",
            "arguments": {
                "name": "create_data_partition",
                "arguments": {
                    "name": "Partition",
                    "recipe": {"seed": 37, "fractions": {"train": 0.8, "development": 0.2}},
                },
            },
        },
    )
    owner, scope = retained_scope(
        [producer], outputs={"training": {"node": "partition", "port": "train"}}
    )
    dataset = source_dataset(owner)
    data = {
        "kind": "data",
        "dataset": str(dataset.pk),
        "cell": str(dataset.active_cell.pk),
        "fingerprint": dataset.active_cell.fingerprint,
        "sealed": False,
    }
    outputs = {"train": data, "development": data}
    if fault == "missing":
        del outputs["development"]
    elif fault == "format":
        outputs["train"] = {"kind": "model", "model": "Cloudflare/clef-flash"}
    current = receipt(scope, "partition", state="waiting")
    experiment_engine.retain(current, state="completed", outputs=outputs)
    current.refresh_from_db()
    assert current.completed_at is not None
    if fault:
        assert current.state == "failed" and current.outputs == {}
        assert current.report["failure"]["code"] == "output_contract"
    else:
        assert current.state == "completed" and current.outputs == outputs
        assert "failure" not in current.report
    event = owner.events.get(kind="flow_node")
    assert event.payload["receipt"] == str(current.pk) and event.payload["state"] == current.state


def test_stop_settles_only_unfinished_receipts_and_is_idempotent():
    states = ("pending", "running", "waiting", "completed", "skipped", "failed", "cancelled")
    owner, scope = retained_scope([definition(state, "research") for state in states])
    terminal = {"completed", "skipped", "failed", "cancelled"}
    finished_at = timezone.now() - timedelta(seconds=10)
    for state in states:
        receipt(
            scope,
            state,
            state=state,
            outputs={"retained": state},
            error="Retained failure" if state == "failed" else "",
            report={"retained": state},
            completed_at=finished_at if state in terminal else None,
        )
    terminal_scope = scope.execution.scopes.create(document=scope.document, state="completed")
    before = list(scope.nodes.filter(state__in=terminal).order_by("node").values())
    experiment_engine.settle_stop(owner)
    settled = list(scope.nodes.order_by("node").values())
    experiment_engine.settle_stop(owner)
    assert list(scope.nodes.order_by("node").values()) == settled
    assert list(scope.nodes.filter(node__in=terminal).order_by("node").values()) == before
    assert all(
        row["state"] == "cancelled" and row["completed_at"]
        for row in settled
        if row["node"] in {"pending", "running", "waiting"}
    )
    scope.refresh_from_db()
    terminal_scope.refresh_from_db()
    assert scope.state == "cancelled" and terminal_scope.state == "completed"


def test_stop_without_saved_execution_leaves_assignment_unchanged():
    owner, _ = assignment()
    before = owner.state, owner.result
    experiment_engine.settle_stop(owner)
    owner.refresh_from_db()
    assert (owner.state, owner.result) == before


def qualification_history(monkeypatch):
    monkeypatch.setenv("MODAL_ENVIRONMENT", "test")
    owner, lead = assignment()
    _, request = final_comparison_request(owner, owner.created_by, source_dataset(owner))
    descriptor = research_benchmarks.qualification_descriptor(owner, request)
    cell = Cell.objects.select_related("dataset").get(pk=request.cell)
    binding = {
        "kind": "data",
        "dataset": str(cell.dataset_id),
        "cell": str(cell.pk),
        "fingerprint": cell.fingerprint,
        "sealed": True,
    }
    qualifier = definition(
        "qualify",
        "qualify",
        operation={"tool": "benchmark", "arguments": request.model_dump(mode="json")},
    )
    _, scope = retained_scope(
        [definition("data", "data"), qualifier],
        edges=[{"source": "data", "output": "data", "target": "qualify", "input": "data"}],
        owner=owner,
    )
    receipt(scope, "data", state="completed", outputs={"data": binding})
    receipt(scope, "qualify", attempt=0, state="failed", error="Executor unavailable")
    current = receipt(scope, "qualify", attempt=1, state="waiting", inputs={"data": binding})
    arguments = experiment_execution.arguments(qualifier, current.inputs)
    action = ResearchAction.objects.create(
        agent=lead,
        request_key=f"flow:{current.pk}",
        tool="benchmark",
        arguments=arguments,
        fingerprint=context_graph.fingerprint({"tool": "benchmark", "arguments": arguments}),
        experiment_revision=scope.execution.revision,
        experiment_node=current.node,
        experiment_inputs=current.inputs,
        state="pending",
    )
    current.action = action
    current.save(update_fields=["action"])
    return owner, scope, current, action, descriptor


@pytest.mark.parametrize("latest_state", ["waiting", "skipped", "cancelled"])
def test_historical_qualification_reads_latest_attempt_without_admission(monkeypatch, latest_state):
    owner, scope, current, action, descriptor = qualification_history(monkeypatch)
    current.state = latest_state
    current.save(update_fields=["state"])
    before = list(owner.agents.get(parent__isnull=True).actions.order_by("pk").values())
    plans, nodes = (
        NativeEvaluationPlan.objects.count(),
        list(scope.nodes.order_by("node", "attempt").values()),
    )
    expected = {f"node:{current.pk}": descriptor} if latest_state == "waiting" else {}
    assert research_science.qualification_manifest(owner) == expected
    assert list(owner.agents.get(parent__isnull=True).actions.order_by("pk").values()) == before
    assert NativeEvaluationPlan.objects.count() == plans
    assert list(scope.nodes.order_by("node", "attempt").values()) == nodes
    assert not research.authorized(owner)
    if latest_state == "waiting":
        assert experiment_execution.admitted_node(action)["id"] == current.node
        with pytest.raises(InputValidationError):
            execution_mandates.require_action_continuation(action, "evaluate")
        frozen = research_science.freeze(owner, action=action, **descriptor)
        assert frozen["qualifications"] == expected
        assert list(owner.agents.get(parent__isnull=True).actions.order_by("pk").values()) == before
        assert NativeEvaluationPlan.objects.count() == plans
        assert list(scope.nodes.order_by("node", "attempt").values()) == nodes


def test_historical_qualification_rejects_duplicate_sealed_inputs(monkeypatch):
    owner, scope, _, _, _ = qualification_history(monkeypatch)
    sibling = scope.execution.scopes.create(document=scope.document)
    for current in experiment_engine.latest_nodes(scope).values():
        sibling.nodes.create(
            execution=scope.execution,
            node=current.node,
            identity=current.identity,
            state=current.state,
            inputs=current.inputs,
            outputs=current.outputs,
        )
    before = NativeEvaluationPlan.objects.count(), ResearchAction.objects.count()
    with pytest.raises(InputValidationError, match="sealed input"):
        research_science.qualification_manifest(owner)
    assert (NativeEvaluationPlan.objects.count(), ResearchAction.objects.count()) == before


@pytest.mark.parametrize(
    "change", ["arguments", "inputs", "revision", "missing_revision", "detached"]
)
def test_retained_action_binding_rejects_changed_identity(monkeypatch, change):
    _, scope, current, action, _ = qualification_history(monkeypatch)
    assert experiment_execution.retained_node(action)[0].pk == current.pk
    if change == "arguments":
        action.arguments = {**action.arguments, "max_seconds": action.arguments["max_seconds"] + 1}
        action.fingerprint = context_graph.fingerprint(
            {"tool": action.tool, "arguments": action.arguments}
        )
        action.save(update_fields=["arguments", "fingerprint"])
    elif change == "inputs":
        action.experiment_inputs = {}
        action.save(update_fields=["experiment_inputs"])
    elif change in {"revision", "missing_revision"}:
        action.experiment_revision = (
            scope.execution.revision.experiment.revisions.create(
                number=2,
                request_key="archived-revision",
                document=scope.document,
                fingerprint="c" * 64,
            )
            if change == "revision"
            else None
        )
        action.save(update_fields=["experiment_revision"])
    else:
        current.action = None
        current.save(update_fields=["action"])
    with pytest.raises(InputValidationError):
        experiment_execution.retained_node(action)
