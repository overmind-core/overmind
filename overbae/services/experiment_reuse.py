from copy import deepcopy

from django.utils import timezone

from overbae.core.errors import InputValidationError
from overbae.models import (
    Cell,
    DatasetPipelineRun,
    ExperimentAsset,
    ExperimentExecution,
    NativeEvaluationPlan,
    PredictionEvaluation,
    PredictionSet,
)
from overbae.services import context_graph, experiment_execution, research_evidence
from overbae.services.datasets import workbench
from overbae.services.experiment_interfaces import operation_key


def reusable_operation(node):
    if node["kind"] in {"data", "model", "program", "suite", "compare", "join", "condition"}:
        return True
    if operation_key(node) in {("prediction", "run"), ("score", "run")}:
        return True
    if node["kind"] in {"subflow", "map", "iterate"}:
        return all(reusable_operation(child) for child in node["config"]["_definition"]["nodes"])
    operation = node.get("operation") or {}
    return (
        node["kind"] == "train"
        and operation.get("tool") == "training"
        or node["kind"] in {"transform", "split"}
        and operation.get("tool") == "platform"
        or node["kind"] == "evaluate"
        and (
            operation.get("tool") == "benchmark"
            and operation.get("arguments", {}).get("phase", "development") == "development"
            or operation.get("tool") == "training"
            and operation.get("arguments", {}).get("operation") == "inspect"
        )
    )


def measured(binding):
    if binding.get("kind") != "scores":
        return False
    if binding.get("report"):
        return (
            binding.get("phase") == "development"
            and binding["report"].get("completion", {}).get("status") == "complete"
        )
    if binding.get("selected"):
        return measured(binding["selected"]["input"])
    reports = binding.get("reports")
    return bool(reports) and all(measured(report) for report in reports)


def retained(project, binding):
    if binding.get("asset"):
        return ExperimentAsset.objects.filter(
            project=project, pk=binding["asset"], fingerprint=binding.get("fingerprint")
        ).exists()
    if binding.get("prediction_set"):
        return PredictionSet.objects.filter(
            project=project,
            pk=binding["prediction_set"],
            state="completed",
            fingerprint=binding.get("fingerprint"),
        ).exists()
    if binding.get("evaluation"):
        if PredictionEvaluation.objects.filter(
            run__project=project,
            run_id=binding["evaluation"],
            run__status="completed",
            fingerprint=binding.get("fingerprint"),
        ).exists():
            return True
        native = NativeEvaluationPlan.objects.filter(
            project=project, pk=binding["evaluation"], state="completed"
        ).first()
        return bool(
            native
            and measured(binding)
            and binding.get("data") == str(native.final_cell_id)
            and native.config.get("purpose") == "development"
            and binding.get("fingerprint")
            == context_graph.fingerprint({"config": native.config, "results": native.results})
        )
    if binding.get("kind") == "model":
        return not binding.get("job") or research_evidence.verified_model(project, binding)
    if binding.get("kind") == "data":
        return Cell.objects.filter(
            dataset__project=project,
            pk=binding.get("cell"),
            fingerprint=binding.get("fingerprint"),
            state="ok",
        ).exists()
    if binding.get("kind") == "program":
        return True
    return measured(binding)


def retained_implementation(project, node, previous):
    visited = set()
    while previous.reused_from_id:
        if previous.pk in visited or previous.identity != previous.reused_from.identity:
            return False
        visited.add(previous.pk)
        previous = previous.reused_from
    if node["kind"] in {"subflow", "map", "iterate"}:
        scopes = list(previous.scopes.prefetch_related("nodes"))
        if not scopes or any(scope.state != "completed" for scope in scopes):
            return False
        for scope in scopes:
            latest = {
                item.node: item for item in sorted(scope.nodes.all(), key=lambda item: item.attempt)
            }
            for child in scope.document["nodes"]:
                receipt = latest.get(child["id"])
                if receipt is None or receipt.state not in {"completed", "skipped"}:
                    return False
                if receipt.state == "completed" and not retained_implementation(
                    project, child, receipt
                ):
                    return False
        return True
    if operation_key(node) != ("platform", "run_dataset_pipeline"):
        return True
    arguments = node["operation"]["arguments"]["arguments"]
    if not arguments.get("pipeline") or previous.action_id is None:
        return False
    recipe = workbench.resolve_pipeline(
        project, arguments["pipeline"], parameters=arguments.get("parameters", {})
    )
    receipt = DatasetPipelineRun.objects.filter(
        dataset__project=project,
        request_key=f"research:{previous.action_id}",
        pipeline=recipe,
        state="completed",
    ).first()
    return receipt is not None and receipt.result.get(
        "definition"
    ) == workbench.execution_definition(recipe)


def candidates(project, document, identifier, rerun_from):
    # The document service imports the executor; resolve its identity helper after loading.
    from overbae.services.research_experiments import node_identity

    nodes = {node["id"]: node for node in document["nodes"]}
    if set(rerun_from) - nodes.keys():
        raise InputValidationError("Select existing nodes to rerun")
    if not identifier:
        if rerun_from:
            raise InputValidationError("Select a previous run when reusing upstream results")
        return {}
    source = ExperimentExecution.objects.filter(
        pk=identifier, assignment__project=project, assignment__state__in=["completed", "unmet"]
    ).first()
    if source is None or source.engine_version != 1:
        raise InputValidationError("Select a settled compatible flow run in this project")
    if (
        experiment_execution.has_unconfirmed_work(source.assignment)
        or source.nodes.filter(action__state__in=["unknown", "running", "pending"]).exists()
    ):
        raise InputValidationError("Settle provider acknowledgements before reusing this run")
    prior = {
        item.node: item
        for item in source.nodes.filter(scope__parent__isnull=True).order_by("attempt")
    }
    parents = {
        key: [edge["source"] for edge in document["edges"] if edge["target"] == key]
        for key in nodes
    }
    stable = {}

    def unchanged(key):
        if key not in stable:
            previous = prior.get(key)
            stable[key] = bool(
                key not in rerun_from
                and previous
                and previous.state == "completed"
                and previous.identity == node_identity(document, key)
                and reusable_operation(nodes[key])
                and retained_implementation(project, nodes[key], previous)
                and all(retained(project, value) for value in previous.outputs.values())
                and all(unchanged(parent) for parent in parents[key])
            )
        return stable[key]

    return {
        key: prior[key]
        for key in nodes
        if unchanged(key)
        and prior[key].outputs
        and all(retained(project, value) for value in prior[key].outputs.values())
    }


def apply(scope, candidates):
    for node in scope.nodes.filter(node__in=candidates):
        previous = candidates[node.node]
        node.reused_from = previous
        node.inputs = deepcopy(previous.inputs)
        node.outputs = deepcopy(previous.outputs)
        node.state = "completed"
        node.started_at = node.completed_at = timezone.now()
        node.save(
            update_fields=[
                "reused_from",
                "inputs",
                "outputs",
                "state",
                "started_at",
                "completed_at",
            ]
        )
