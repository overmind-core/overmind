from dataclasses import dataclass, field

from pydantic import ValidationError

from overbae.services.experiment_asset_contract import ComponentPorts


@dataclass(frozen=True)
class Component:
    label: str
    group: str
    description: str
    inputs: dict[str, str] = field(default_factory=dict)
    outputs: dict[str, str] = field(default_factory=dict)
    many: tuple[str, ...] = ()
    required: tuple[str, ...] = ()
    operations: tuple[tuple[str, str], ...] = ()

    @property
    def selectable(self):
        return self.group not in {"Control", "Research"} and self.label != "Model"


COMPONENTS = {
    "ingest": Component(
        "Import traces",
        "Data",
        "Import a configured provider into native observability records",
        outputs={"traces": "traces"},
        operations=(("platform", "import_traces"),),
    ),
    "trace_dataset": Component(
        "Build trace dataset",
        "Data",
        "Freeze imported traces into a registered Data Workshop dataset",
        {"traces": "traces"},
        {"data": "data"},
        required=("traces",),
        operations=(("platform", "create_trace_dataset"),),
    ),
    "check_data": Component(
        "Check data",
        "Data",
        "Validate every row against an explicit schema before downstream work",
        {"data": "data"},
        {"data": "data", "report": "artifact"},
        required=("data",),
        operations=(("platform", "check_data"),),
    ),
    "export_data": Component(
        "Export data",
        "Data",
        "Retain exact dataset bytes for downstream execution or download",
        {"data": "data"},
        {"artifact": "artifact"},
        required=("data",),
        operations=(("platform", "export_data"),),
    ),
    "inference": Component(
        "Run inference",
        "Deployment",
        "Submit a native inference request to an exact deployment generation",
        {"deployment": "deployment"},
        {"response": "response"},
        required=("deployment",),
        operations=(("serving", "infer"),),
    ),
    "verify_deployment": Component(
        "Verify deployment",
        "Deployment",
        "Run response-contract checks against the connected deployment",
        {"deployment": "deployment"},
        {"deployment": "deployment"},
        required=("deployment",),
        operations=(("platform", "verify_deployment"),),
    ),
    "performance": Component(
        "Measure serving",
        "Deployment",
        "Measure latency, throughput and cost for qualified decision models",
        {"scores": "scores"},
        {"performance": "performance"},
        required=("scores",),
        operations=(("platform", "measure_serving"),),
    ),
    "stop_deployment": Component(
        "Stop deployment",
        "Deployment",
        "Close the connected deployment after the stages that use it and retain its retirement receipt",
        {"deployment": "deployment"},
        {"receipt": "retirement"},
        required=("deployment",),
        operations=(("serving", "stop"),),
    ),
    "data": Component(
        "Data", "Inputs", "An exact project dataset version", outputs={"data": "data"}
    ),
    "model": Component(
        "Model", "Inputs", "A model and its inference configuration", outputs={"model": "model"}
    ),
    "program": Component(
        "Training program",
        "Inputs",
        "Versioned Python files and their runtime contract",
        outputs={"program": "program"},
    ),
    "transform": Component(
        "Data Workshop",
        "Data",
        "Prepared training data from a transform spec, or a retained transformation package",
        {"data": "data"},
        {"data": "data"},
        required=("data",),
        operations=(
            ("workspace", "python"),
            ("platform", "prepare_dataset"),
            ("platform", "run_dataset_pipeline"),
        ),
    ),
    "split": Component(
        "Partition",
        "Data",
        "Reproducible train, development and sealed final partitions",
        {"data": "data"},
        {"train": "data", "development": "data", "final": "data"},
        required=("data",),
        operations=(("platform", "create_data_partition"),),
    ),
    "train": Component(
        "Train",
        "Models",
        "Training implementation, recipe, checkpoints and monitoring",
        {
            "data": "data",
            "model": "model",
            "development": "data",
            "final": "data",
            "program": "program",
        },
        {"model": "model"},
        required=("data",),
        operations=(
            ("workspace", "python"),
            ("training", "create"),
            ("training", "select"),
        ),
    ),
    "predict": Component(
        "Predict",
        "Evaluation",
        "Run a candidate against exact inputs",
        {"data": "data", "model": "model"},
        {"predictions": "predictions"},
        required=("data", "model"),
        operations=(("workspace", "python"), ("prediction", "run")),
    ),
    "evaluate": Component(
        "Evaluate",
        "Evaluation",
        "Candidates, dataset and benchmark tests",
        {
            "predictions": "predictions",
            "data": "data",
            "model": "model",
            "suite": "suite",
            "scores": "scores",
        },
        {"scores": "scores"},
        operations=(
            ("workspace", "python"),
            ("score", "run"),
            ("score", "native"),
            ("benchmark", "run"),
            ("training", "inspect"),
            ("training", "qualify"),
        ),
    ),
    "compare": Component(
        "Compare",
        "Evaluation",
        "Compare measured reports under one selection policy",
        {"scores": "scores", "baseline": "scores"},
        {"scores": "scores", "model": "model"},
        many=("scores",),
        required=("scores",),
        operations=(("workspace", "python"),),
    ),
    "qualify": Component(
        "Qualify",
        "Evaluation",
        "Frozen candidates and a sealed qualification protocol",
        {"model": "model", "data": "data"},
        {"scores": "scores"},
        required=("model",),
        operations=(("training", "qualify"), ("benchmark", "run")),
    ),
    "publish": Component(
        "Deploy",
        "Deployment",
        "Publish a qualified model with an exact serving allocation and optional verification checks",
        {"model": "model", "scores": "scores"},
        {"deployment": "deployment"},
        required=("model", "scores"),
        operations=(("serving", "deploy"),),
    ),
    "research": Component(
        "Research",
        "Research",
        "Evidence-driven investigation with scoped deliverables",
        {"data": "data", "model": "model", "scores": "scores", "program": "program"},
        {"data": "data", "model": "model", "scores": "scores", "program": "program"},
    ),
    "condition": Component(
        "Condition",
        "Control",
        "Route a measured result using an explicit predicate",
        {"scores": "scores"},
        {"passed": "scores", "otherwise": "scores"},
        required=("scores",),
    ),
    "join": Component(
        "Join",
        "Control",
        "Collect named reports after their dependencies finish",
        {"scores": "scores"},
        {"scores": "scores"},
        many=("scores",),
        required=("scores",),
    ),
    "subflow": Component(
        "Subflow",
        "Control",
        "A pinned reusable flow revision and its declared outputs",
        {"data": "data", "model": "model", "scores": "scores", "program": "program"},
        {"data": "data", "model": "model", "scores": "scores", "program": "program"},
    ),
    "map": Component(
        "Variants",
        "Models",
        "Execute explicit candidates using one shared recipe and pinned inputs",
        {
            "data": "data",
            "development": "data",
            "model": "model",
            "program": "program",
            "suite": "suite",
        },
        {"scores": "scores", "variants": "variants"},
    ),
    "iterate": Component(
        "Iterate",
        "Control",
        "Repeat a subflow with an explicit stop rule and attempt bound",
        {"data": "data", "model": "model", "scores": "scores", "program": "program"},
        {"data": "data", "model": "model", "scores": "scores", "program": "program"},
    ),
    "suite": Component(
        "Benchmark suite",
        "Inputs",
        "Immutable benchmark tests and acceptance policy",
        outputs={"suite": "suite"},
    ),
    "component": Component(
        "Execution component",
        "Execution",
        "Reusable isolated code with named typed ports",
        operations=(("component", "run"),),
    ),
    "validate": Component(
        "Validate",
        "Execution",
        "Check retained inputs against a schema without changing their identity",
        {"artifact": "artifact"},
        {"artifact": "artifact"},
        required=("artifact",),
        operations=(("component", "validate"),),
    ),
}

PORTS = {kind: (component.inputs, component.outputs) for kind, component in COMPONENTS.items()}


def resolved(node):
    if not isinstance(node, dict):
        node = node.model_dump(mode="json")
    if node["kind"] != "component":
        return COMPONENTS[node["kind"]]
    # Asset services also consume the static catalogue while compiling definitions.
    from overbae.core.errors import InputValidationError
    from overbae.models import ExperimentAsset

    if not node["config"].get("asset") and not node.get("operation"):
        try:
            ports = ComponentPorts.model_validate(node["config"].get("ports", {}))
        except ValidationError as exc:
            raise InputValidationError("Declare the draft component's named typed ports") from exc
        return Component(
            node["title"],
            "Execution",
            "Draft execution component",
            ports.inputs,
            ports.outputs,
            required=tuple(ports.inputs),
            operations=(("component", "run"),),
        )
    asset = ExperimentAsset.objects.filter(pk=node["config"].get("asset"), kind="component").first()
    if asset is None or asset.fingerprint != node["config"].get("fingerprint"):
        raise InputValidationError("Pin an available execution component and its fingerprint")
    return Component(
        asset.name,
        "Execution",
        "Retained execution component",
        {name: port["type"] for name, port in asset.definition["inputs"].items()},
        {name: port["type"] for name, port in asset.definition["outputs"].items()},
        required=tuple(asset.definition["inputs"]),
        operations=(("component", "run"),),
    )


def catalogue():
    return [
        {
            "kind": kind,
            "version": 1,
            "label": component.label,
            "group": component.group,
            "description": component.description,
            "operations": [
                {"tool": tool, "operation": operation} for tool, operation in component.operations
            ],
            "inputs": [
                {
                    "name": name,
                    "type": type_,
                    "many": name in component.many,
                    "required": name in component.required,
                }
                for name, type_ in component.inputs.items()
            ],
            "outputs": [{"name": name, "type": type_} for name, type_ in component.outputs.items()],
        }
        for kind, component in COMPONENTS.items()
        if component.selectable
    ]
