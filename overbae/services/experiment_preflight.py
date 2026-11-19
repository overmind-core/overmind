from django.conf import settings
from pydantic import ValidationError

from overbae.core.errors import DatasetError, InputValidationError
from overbae.models import Cell
from overbae.services import (
    experiment_assets,
    experiment_execution,
    experiment_interfaces,
    native_evaluation,
    training_monitoring,
)
from overbae.services.datasets import workbench
from overbae.services.decision_providers import qualify_participants
from overbae.services.experiment_compiler import compile_document, references
from overbae.services.experiment_settings import CONTROL_SETTINGS, benchmark_participants
from overbae.services.research_contract import Benchmark
from overbae.services.training_campaign_contract import TrainingRecipe
from overbae.services.training_contract import dataset_objective
from sandbox import packages


def validate(project, document):
    problems = issues(project, document)
    if problems:
        raise InputValidationError("Complete the flow configuration:\n" + "\n".join(problems))


def readiness(project, document):
    problems = []
    try:
        document, _ = compile_document(document, {})
    except InputValidationError as exc:
        problems.append(str(exc.detail))
    problems.extend(issues(project, document))
    return {"ready": not problems, "errors": problems}


def issues(project, document):
    nodes = {node["id"]: node for node in document["nodes"]}
    problems = []
    for node in nodes.values():
        try:
            validate_node(project, document, nodes, node)
        except InputValidationError as exc:
            problems.append(f"{node['id']}: {exc.detail}")
        except ValidationError as exc:
            details = "; ".join(
                f"{'.'.join(map(str, item['loc']))}: {item['msg']}"
                for item in exc.errors(include_input=False, include_url=False)[:6]
            )
            problems.append(f"{node['id']}: {details}")
        except ValueError as exc:
            problems.append(f"{node['id']}: {exc}")
    return problems


def validate_node(project, document, nodes, node):
    operation = node.get("operation") or {}
    if list(references(operation)):
        return
    connected = {
        edge["input"]: nodes[edge["source"]]
        for edge in document["edges"]
        if edge["target"] == node["id"]
    }
    if isinstance(node["config"].get("model"), dict):
        connected["model"] = {"kind": "model", "config": node["config"]["model"]}
    validate_operation(project, node, connected)


def validate_resolved(project, node, inputs):
    experiment_interfaces.validate_inputs(node, inputs)
    connected = {}
    for port, value in inputs.items():
        bindings = value if isinstance(value, list) else [value]
        for binding in bindings:
            if binding.get("cell") and binding.get("kind") == "data":
                cell = (
                    Cell.objects.select_related("dataset")
                    .filter(pk=binding["cell"], dataset__project=project)
                    .first()
                )
                if cell is None or not cell.ran:
                    raise InputValidationError(f"{port}: the connected dataset cell is unavailable")
                if binding.get("fingerprint") != cell.fingerprint:
                    raise InputValidationError(f"{port}: the connected dataset fingerprint changed")
                if binding.get("dataset") != str(cell.dataset_id):
                    raise InputValidationError(f"{port}: the connected dataset identity changed")
        if isinstance(value, dict):
            config = {"_checkpoint": value} if value.get("job") else value
            connected[port] = {"id": port, "kind": value.get("kind"), "config": config}
    try:
        validate_operation(project, node, connected)
    except ValueError as exc:
        raise InputValidationError(f"{node['id']}: {exc}") from exc


def validate_operation(project, node, connected):
    operation = node.get("operation") or {}
    if operation.get("tool") == "platform":
        name = operation["arguments"].get("name")
        arguments = operation["arguments"].get("arguments", {})
        if name == "import_traces":
            from overbae.services.connectors.imports import connector

            connector(project, arguments.get("connector"))
        if name == "measure_serving" and connected.get("scores", {}).get("operation"):
            source_operation = connected["scores"]["operation"]
            if source_operation["tool"] not in {"benchmark", "training"} or source_operation[
                "arguments"
            ].get("generation"):
                raise InputValidationError(
                    "Serving performance requires a native decision evaluation"
                )
    if (
        operation.get("tool") == "platform"
        and operation["arguments"].get("name") == "run_dataset_pipeline"
    ):
        arguments = operation["arguments"].get("arguments", {})
        if arguments.get("pipeline"):
            try:
                workbench.resolve_pipeline(
                    project, arguments["pipeline"], parameters=arguments.get("parameters", {})
                )
            except (DatasetError, OSError) as exc:
                raise InputValidationError(f"{node['id']}: {exc}") from exc
    source = connected.get("data")
    source_known = source and not list(references(source["config"]))
    if (
        operation.get("tool") == "training"
        and operation["arguments"].get("operation") == "create"
        and source_known
        and source["kind"] == "data"
    ):
        cell = Cell.objects.select_related("dataset").get(
            pk=source["config"]["cell"], dataset__project=project
        )
        recipe = TrainingRecipe.resolve(
            operation["arguments"].get("arguments", {}).get("defaults", {}),
            node["config"].get("trial", {}).get("hyperparameters", {}),
        )
        training_monitoring.resolve(
            {**recipe, "objective": dataset_objective(cell)},
            has_development="development" in connected,
            provider=settings.FINETUNING_BACKEND,
        )
    if operation.get("tool") == "platform" and source_known and source["kind"] == "data":
        experiment_execution.arguments(node, {"data": source["config"]})
    if node["kind"] == "component":
        asset = experiment_assets.get(project, node["config"].get("asset"), "component")
        if asset.definition["runtime"] != packages.runtime_id():
            raise InputValidationError(f"{node['id']}: The pinned component runtime is unavailable")
        experiment_assets.check_schema(
            asset.definition["parameters"],
            operation.get("arguments", {}).get("parameters", {}),
            validate=True,
        )
    if operation.get("tool") == "prediction":
        candidate_node = connected.get("model")
        if (
            candidate_node
            and candidate_node["kind"] == "model"
            and candidate_node["config"].get("asset")
        ):
            candidate = experiment_assets.get(
                project, candidate_node["config"]["asset"], "candidate"
            )
            if candidate.definition["kind"] == "checkpoint":
                raise InputValidationError(
                    f"{node['id']}: Checkpoint candidates require the native benchmark adapter; they do not support catalogue Predict"
                )
            expected_runtime = (
                packages.runtime_id()
                if candidate.definition["kind"] == "component"
                else experiment_assets.runtime_identity()
            )
            if candidate.definition["runtime"] != expected_runtime:
                raise InputValidationError(
                    f"{node['id']}: The pinned candidate runtime is unavailable"
                )
    if operation.get("tool") == "score":
        suite_node = connected.get("suite")
        if suite_node and suite_node["kind"] == "suite":
            suite = experiment_assets.get(project, suite_node["config"].get("asset"), "suite")
            if suite.definition["runtime"] != experiment_assets.scoring_identity():
                raise InputValidationError(
                    f"{node['id']}: The pinned scoring runtime is unavailable"
                )
    if operation.get("tool") != "benchmark":
        return
    arguments = operation["arguments"]
    if source is None:
        raise InputValidationError(f"Connect evaluation data to {node['title']}")
    if source_known and source["kind"] == "data":
        cell = Cell.objects.select_related("dataset").get(
            pk=source["config"]["cell"], dataset__project=project
        )
        try:
            native_evaluation.validate_suite(
                project,
                cell,
                purpose=arguments.get("phase", "development"),
                generation=arguments.get("generation"),
            )
        except InputValidationError as exc:
            raise InputValidationError(
                f"Data input {source['id']} (cell {cell.pk}): {exc.detail}. "
                "Connect a compatible evaluation cell or transform its rows before this benchmark."
            ) from exc
    participants = arguments.get("participants", [])
    model = connected.get("model")
    model_known = model and not list(references(model["config"]))
    bound = (
        (model["config"].get("_checkpoint") or model["config"])
        if model_known and model["kind"] == "model"
        else None
    )
    participants = benchmark_participants(participants, bound, connected=model is not None)
    pending = [p for p in participants if p.get("kind") == "trained" and not p.get("job")]
    if participants:
        Benchmark.model_validate(
            {
                **arguments,
                "participants": participants,
                "baseline": arguments.get("baseline", "")
                if arguments.get("participants")
                else "candidate",
            }
        )
        known = [p for p in participants if p not in pending]
        if known:
            qualify_participants(project, known, tool_calls=arguments.get("generation") is not None)
        if model_known and model["kind"] == "model":
            experiment_execution.validate_native_bindings(
                None,
                "benchmark",
                {**arguments, "participants": participants},
                {"model": model["config"].get("_checkpoint") or model["config"]},
                project=project,
            )
    elif model is None:
        raise InputValidationError(f"Select a model for {node['title']}")


def expansion(document):
    count = len(document["nodes"])
    for node in document["nodes"]:
        if node["kind"] in CONTROL_SETTINGS:
            config = node["config"]
            repeats = (
                len(config["bindings"])
                if node["kind"] == "map"
                else config.get("max_iterations", 1)
            )
            count += repeats * expansion(config["_definition"])
    if count > 1000:
        raise InputValidationError("A run may expand to at most 1,000 node attempts")
    return count
