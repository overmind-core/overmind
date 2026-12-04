from contextlib import nullcontext
from copy import deepcopy

import pytest
from test_research_experiments import setup_experiment, split_document

from overbae.core.errors import InputValidationError
from overbae.models import ResearchAssignment
from overbae.services import (
    experiment_compiler,
    experiment_engine,
    experiment_stages,
    research_experiments,
)
from overbae.services.datasets import land
from overbae.services.experiment_interfaces import validate_availability

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


@pytest.mark.parametrize("explicit", [False, True])
def test_inferred_outputs_do_not_require_a_deployment_on_the_rejected_branch(explicit):
    name = "required_deployment" if explicit else "publish_deployment"
    document = {
        "nodes": [
            {"id": "measure", "kind": "evaluate"},
            {"id": "gate", "kind": "condition"},
            {
                "id": "publish",
                "kind": "publish",
                "config": {},
                "operation": {"tool": "serving", "arguments": {"operation": "deploy"}},
            },
            {
                "id": "stop",
                "kind": "stop_deployment",
                "config": {},
                "operation": {"tool": "serving", "arguments": {"operation": "stop"}},
            },
            {"id": "outcome", "kind": "join"},
        ],
        "edges": [
            {"source": "measure", "output": "scores", "target": "gate", "input": "scores"},
            {"source": "gate", "output": "passed", "target": "publish", "input": "scores"},
            {"source": "publish", "output": "deployment", "target": "stop", "input": "deployment"},
            {"source": "gate", "output": "passed", "target": "outcome", "input": "scores"},
            {"source": "gate", "output": "otherwise", "target": "outcome", "input": "scores"},
        ],
        "outputs": {name: {"node": "publish", "port": "deployment"}},
    }
    experiment_stages.declare(document)
    assert document["outputs"]["outcome_scores"] == {"node": "outcome", "port": "scores"}
    assert "stop_receipt" not in document["outputs"]
    if explicit:
        assert name in document["outputs"]
        with pytest.raises(InputValidationError, match="conditional branch"):
            validate_availability(document)
    else:
        assert name not in document["outputs"]
        validate_availability(document)


def python_transform():
    return {
        "id": "transform",
        "kind": "transform",
        "title": "Authored data",
        "position": {"x": 300, "y": 0},
        "config": {"outputs": {"data": {"path": "data.json", "kind": "data"}}},
        "operation": {"tool": "workspace", "arguments": {"operation": "python", "code": "pass"}},
    }


@pytest.mark.parametrize("output", ["passed", "otherwise"])
def test_required_output_cannot_depend_on_only_one_conditional_branch(output):
    experiment, user, _ = setup_experiment()
    document = deepcopy(experiment.revisions.get(number=1).document)
    document["nodes"] += [
        {
            "id": "measure",
            "kind": "evaluate",
            "title": "Measure",
            "position": {"x": 0, "y": 0},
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
            "position": {"x": 0, "y": 0},
            "config": {"predicate": {"path": "report.accuracy", "operator": "gte", "value": 0.8}},
        },
        {"id": "result", "kind": "join", "title": "Result", "position": {"x": 0, "y": 0}},
    ]
    document["edges"] = [
        {"source": "data_0", "target": "measure", "output": "data", "input": "data"},
        {"source": "measure", "target": "route", "output": "scores", "input": "scores"},
        {"source": "route", "target": "result", "output": output, "input": "scores"},
    ]
    document["outputs"] = {"decision": {"node": "result", "port": "scores"}}
    research_experiments.revise(
        experiment, expected_version=1, document=document, request_key="branch-only"
    )
    with pytest.raises(InputValidationError, match="conditional|branch"):
        experiment_engine.start(experiment, user, revision=2, request_key="branch-only", budget={})
    assert not ResearchAssignment.objects.exists()


def test_contradictory_inputs_are_rejected_even_without_declared_flow_outputs():
    document = {
        "nodes": [
            {
                "id": "measure",
                "kind": "evaluate",
                "title": "Measure",
                "position": {"x": 0, "y": 0},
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
                "position": {"x": 0, "y": 0},
                "config": {
                    "predicate": {"path": "report.accuracy", "operator": "gte", "value": 0.8}
                },
            },
            {
                "id": "compare",
                "kind": "compare",
                "title": "Compare",
                "position": {"x": 0, "y": 0},
                "config": {
                    "outputs": {"scores": {"path": "comparison.json", "kind": "evaluation"}}
                },
                "operation": {
                    "tool": "workspace",
                    "arguments": {"operation": "python", "code": "pass"},
                },
            },
        ],
        "edges": [
            {"source": "measure", "target": "route", "output": "scores", "input": "scores"},
            {"source": "route", "target": "compare", "output": "passed", "input": "scores"},
            {"source": "route", "target": "compare", "output": "otherwise", "input": "baseline"},
        ],
    }
    with pytest.raises(InputValidationError, match="mutually exclusive"):
        experiment_compiler.compile_document(document, {})


@pytest.mark.parametrize("nested", [False, True])
def test_large_conditional_merges_cover_every_path_without_enumerating_combinations(nested):
    document = {"nodes": [{"id": "source", "kind": "evaluate"}], "edges": []}
    if nested:
        document["nodes"].append({"id": "result", "kind": "join"})
    previous, output = "source", "scores"
    for index in range(30):
        route, merge = f"route{index}", f"merge{index}"
        document["nodes"].append({"id": route, "kind": "condition"})
        if not nested:
            document["nodes"].append({"id": merge, "kind": "join"})
        document["edges"] += [
            {"source": previous, "output": output, "target": route, "input": "scores"},
            {
                "source": route,
                "output": "otherwise",
                "target": "result" if nested else merge,
                "input": "scores",
            },
        ]
        if nested:
            previous, output = route, "passed"
        else:
            document["edges"].append(
                {"source": route, "output": "passed", "target": merge, "input": "scores"}
            )
            previous, output = merge, "scores"
    if nested:
        document["edges"].append(
            {"source": previous, "output": output, "target": "result", "input": "scores"}
        )
        previous, output = "result", "scores"
    document["outputs"] = {"merged": {"node": previous, "port": output}}
    validate_availability(document)


@pytest.mark.parametrize("difference", [None, "source", "predicate"])
def test_identical_conditions_share_outcomes_only_for_the_same_input_and_predicate(difference):
    document = {
        "nodes": [
            {"id": "source", "kind": "evaluate"},
            {"id": "other", "kind": "evaluate"},
            {"id": "merged", "kind": "join"},
        ],
        "edges": [],
        "outputs": {"merged": {"node": "merged", "port": "scores"}},
    }
    for key, output in (("first", "passed"), ("second", "otherwise")):
        document["nodes"].append(
            {
                "id": key,
                "kind": "condition",
                "config": {
                    "predicate": {
                        "path": "report.accuracy",
                        "operator": "gte",
                        "value": 0.7 if difference == "predicate" and key == "second" else 0.8,
                    }
                },
            }
        )
        document["edges"] += [
            {
                "source": "other" if difference == "source" and key == "second" else "source",
                "output": "scores",
                "target": key,
                "input": "scores",
            },
            {"source": key, "output": output, "target": "merged", "input": "scores"},
        ]
    with pytest.raises(InputValidationError, match="unavailable") if difference else nullcontext():
        validate_availability(document)


def test_file_output_cannot_be_admitted_as_a_native_dataset():
    experiment, user, _ = setup_experiment()
    document = split_document(experiment)
    document["nodes"].append(python_transform())
    document["edges"] = [
        {"source": "data_0", "target": "transform", "output": "data", "input": "data"},
        {"source": "transform", "target": "split", "output": "data", "input": "data"},
    ]
    research_experiments.revise(
        experiment, expected_version=1, document=document, request_key="authored-data"
    )
    with pytest.raises(InputValidationError, match="artifact.file.*dataset.cell"):
        experiment_engine.start(experiment, user, revision=2, request_key="incompatible", budget={})
    assert not ResearchAssignment.objects.exists()


@pytest.mark.parametrize("operation", ["inspect", "qualify"])
def test_foundation_model_cannot_claim_native_checkpoint_evidence(operation):
    experiment, _, _ = setup_experiment()
    document = deepcopy(experiment.revisions.get(number=1).document)
    document["nodes"] += [
        {
            "id": "model",
            "kind": "model",
            "title": "Base",
            "position": {"x": 0, "y": 0},
            "config": {"model": "Qwen/Qwen3-0.6B"},
        },
        {
            "id": "measure",
            "kind": "evaluate",
            "title": "Measure",
            "position": {"x": 0, "y": 0},
            "operation": {"tool": "training", "arguments": {"operation": operation}},
        },
    ]
    document["edges"] = [
        {"source": "model", "target": "measure", "output": "model", "input": "model"}
    ]
    with pytest.raises(InputValidationError, match="model.catalogue.*model.checkpoint"):
        experiment_compiler.compile_document(document, {})
    document["nodes"][-1]["operation"] = {"tool": "benchmark", "arguments": {"operation": "run"}}
    document["edges"].append(
        {"source": "data_0", "target": "measure", "output": "data", "input": "data"}
    )
    with pytest.raises(InputValidationError, match="model.catalogue.*model.checkpoint"):
        experiment_compiler.compile_document(document, {})


def test_missing_partition_output_is_rejected_before_launch():
    experiment, _, _ = setup_experiment()
    document = split_document(experiment)
    document["nodes"].append(python_transform())
    document["edges"].append(
        {"source": "split", "target": "transform", "output": "final", "input": "data"}
    )
    with pytest.raises(InputValidationError, match="split.final.*no output"):
        experiment_compiler.compile_document(document, {})
    document["edges"][-1]["output"] = "development"
    experiment_compiler.compile_document(document, {})


@pytest.mark.parametrize("producer", ["split", "transform"])
def test_declared_flow_output_must_be_produced_by_the_configured_operation(producer):
    experiment, user, _ = setup_experiment()
    document = split_document(experiment)
    if producer == "transform":
        node = python_transform()
        node["config"]["outputs"] = {}
        document["nodes"].append(node)
        document["edges"].append(
            {"source": "split", "target": "transform", "output": "train", "input": "data"}
        )
    port = "final" if producer == "split" else "data"
    document["outputs"] = {"deliverable": {"node": producer, "port": port}}
    research_experiments.revise(
        experiment, expected_version=1, document=document, request_key="unavailable-output"
    )
    with pytest.raises(InputValidationError, match=f"{producer}.{port}|output"):
        experiment_engine.start(
            experiment,
            user,
            revision=2,
            request_key="unavailable-output",
            budget={},
        )
    assert not ResearchAssignment.objects.exists()


@pytest.mark.parametrize(
    "fault", ["baseline", "inference", "connected_model", "checkpoint", "connected_default"]
)
def test_benchmark_contract_is_validated_before_graph_admission(fault):
    experiment, user, dataset = setup_experiment()
    land.land_rows(
        dataset,
        [
            {
                "input": {
                    "decision": {
                        "state": "Example",
                        "question": "Class?",
                        "kind": "choice",
                        "options": ["yes", "no"],
                    }
                },
                "expected_output": {"probabilities": [1, 0]},
            }
        ],
    )
    dataset.refresh_from_db()
    document = deepcopy(experiment.revisions.get(number=1).document)
    document["nodes"][0]["config"] = {
        "cell": str(dataset.active_cell.pk),
        "fingerprint": dataset.active_cell.fingerprint,
    }
    arguments = {
        "operation": "run",
        "baseline": "candidate",
        "participants": [
            {
                "key": "candidate",
                "name": "Candidate",
                "kind": "foundation",
                "model": "Qwen/Qwen3-0.6B",
            }
        ],
    }
    if fault == "baseline":
        arguments.pop("baseline")
    elif fault == "inference":
        arguments["inference"] = {"concurrency": 0}
    elif fault == "connected_model":
        arguments["participants"][0]["model"] = "Qwen/Qwen3-1.7B"
    elif fault == "connected_default":
        arguments.pop("participants")
        arguments["baseline"] = ""
    document["nodes"] += [
        {
            "id": "model",
            "kind": "model",
            "title": "Model",
            "position": {"x": 0, "y": 200},
            "config": {"model": "Qwen/Qwen3-0.6B"},
        },
        {
            "id": "benchmark",
            "kind": "evaluate",
            "title": "Benchmark",
            "position": {"x": 500, "y": 0},
            "operation": {"tool": "benchmark", "arguments": arguments},
        },
    ]
    document["edges"] = [
        {"source": "data_0", "target": "benchmark", "output": "data", "input": "data"},
        {"source": "model", "target": "benchmark", "output": "model", "input": "model"},
    ]
    document["outputs"] = {"measurement": {"node": "benchmark", "port": "scores"}}
    if fault == "checkpoint":
        document["nodes"].append(
            {
                "id": "select",
                "kind": "compare",
                "title": "Select",
                "position": {"x": 900, "y": 0},
                "config": {"metric": "/report/accuracy", "direction": "maximize"},
            }
        )
        document["edges"].append(
            {"source": "benchmark", "target": "select", "output": "scores", "input": "scores"}
        )
        document["outputs"] = {"model": {"node": "select", "port": "model"}}
    with pytest.raises(
        InputValidationError,
        match="baseline|concurrency|connected model|select.model|participant keys|model.catalogue",
    ):
        research_experiments.revise(
            experiment, expected_version=1, document=document, request_key=fault
        )
        experiment_engine.start(experiment, user, revision=2, request_key=fault, budget={})
    assert not ResearchAssignment.objects.exists()
