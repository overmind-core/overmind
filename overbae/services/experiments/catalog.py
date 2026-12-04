"""The stages an experiment is made of: what each takes and gives, and the settings it reads.

A port has a type; an input binds to an upstream output of the same type. Settings are a JSON
Schema object; any value may instead be ``{"$parameter": name}``, filled from the run's
parameters."""

from dataclasses import dataclass, field

PORT_TYPES = (
    "data",
    "model",
    "suite",
    "traces",
    "scores",
    "deployment",
    "response",
    "performance",
    "report",
)
# A parameter may carry a scalar, or a value of the types an input stage reads.
PARAMETER_TYPES = ("string", "number", "integer", "boolean", "object", "array", "data", "model")


@dataclass(frozen=True)
class Port:
    name: str
    type: str
    required: bool = False
    many: bool = False


@dataclass(frozen=True)
class Kind:
    name: str
    label: str
    group: str
    description: str
    inputs: tuple[Port, ...] = ()
    outputs: tuple[Port, ...] = ()
    settings: dict = field(default_factory=dict)
    required: tuple[str, ...] = ()
    # The platform tool the stage calls, or None for a stage the engine decides itself.
    tool: str | None = None

    def port(self, side: str, name: str) -> Port | None:
        return next((p for p in getattr(self, side) if p.name == name), None)


def _uuid(title, description=""):
    return {"type": "string", "format": "uuid", "title": title, "description": description}


def _number(title, default=None, minimum=None, maximum=None, kind="number", description=""):
    schema = {"type": kind, "title": title, "description": description}
    for key, value in (("default", default), ("minimum", minimum), ("maximum", maximum)):
        if value is not None:
            schema[key] = value
    return schema


def _text(title, default=None, description="", enum=None):
    schema = {"type": "string", "title": title, "description": description}
    if default is not None:
        schema["default"] = default
    if enum:
        schema["enum"] = list(enum)
    return schema


# How a model answers when Evaluate generates with it; Qualify reads only the system prompt.
CANDIDATE = {
    "system_prompt": _text(
        "System prompt",
        description="Evaluate replaces the dataset's system prompt with it; Qualify puts it "
        "before each decision question.",
    ),
    "generation_strategy": _text(
        "Generation",
        enum=("replay", "single_completion"),
        description="Replay runs the recorded tool loop; single completion answers once.",
    ),
    "max_steps": _number("Steps, at most", None, 1, 100, "integer"),
    "reasoning_effort": _text("Reasoning effort", enum=("low", "medium", "high")),
}

PREDICATE = {
    "metric": _text("Metric", description="A metric the scores report, such as accuracy."),
    "op": _text("Comparison", ">=", enum=(">=", ">", "<=", "<", "==")),
    "value": _number("Value"),
}
FLOW = {
    "experiment": _uuid("Experiment", "The saved experiment this stage runs."),
    "revision": _number(
        "Revision", kind="integer", minimum=1, description="Blank runs the newest."
    ),
}
MESSAGES = {
    "type": "array",
    "title": "Messages",
    "description": "Chat messages, as role and content.",
    "items": {"type": "object"},
}

KINDS = {
    kind.name: kind
    for kind in (
        Kind(
            "data",
            "Data",
            "Inputs",
            "An exact project dataset version",
            outputs=(Port("data", "data"),),
            settings={"cell": _uuid("Dataset version")},
            required=("cell",),
        ),
        Kind(
            "model",
            "Model",
            "Inputs",
            "A catalogue model or a trained model of this project",
            outputs=(Port("model", "model"),),
            settings={
                "base_model": _text("Base model", description="A training catalogue model id."),
                "finetune": _uuid("Trained model", "A training job of this project."),
                **CANDIDATE,
            },
        ),
        Kind(
            "suite",
            "Benchmark suite",
            "Inputs",
            "An eval set whose criteria score model outputs",
            outputs=(Port("suite", "suite"),),
            settings={"eval_set": _uuid("Eval set")},
            required=("eval_set",),
        ),
        Kind(
            "ingest",
            "Import traces",
            "Data",
            "Import a configured provider into native observability records",
            outputs=(Port("traces", "traces"),),
            settings={"connector": _uuid("Connector")},
            required=("connector",),
            tool="sync_connector",
        ),
        Kind(
            "trace_dataset",
            "Build trace dataset",
            "Data",
            "Build a dataset from the project's traces",
            inputs=(Port("traces", "traces"),),
            outputs=(Port("data", "data"),),
            settings={
                "name": _text("Dataset name"),
                "capability": _uuid("Capability"),
                "search": _text("Search", description="Only traces that match this text."),
                "limit": _number("Traces, at most", 1000, 1, 100_000, "integer"),
                "intent": _text("Intent", "pending", enum=("train", "eval", "pending")),
            },
            required=("name",),
            tool="create_dataset_from_traces",
        ),
        Kind(
            "check_data",
            "Check data",
            "Data",
            "Validate every row against an explicit schema before downstream work",
            inputs=(Port("data", "data", required=True),),
            outputs=(Port("data", "data"), Port("report", "report")),
            settings={
                "schema": {"type": "object", "title": "Row schema", "description": "JSON Schema."},
                "max_invalid": _number("Invalid rows allowed", 0, 0, kind="integer"),
            },
            required=("schema",),
        ),
        Kind(
            "transform",
            "Data Workshop",
            "Data",
            "Run a saved Data Workshop pipeline on a dataset version",
            inputs=(Port("data", "data", required=True),),
            outputs=(Port("data", "data"),),
            settings={
                "pipeline": _uuid("Pipeline"),
                "parameters": {"type": "object", "title": "Pipeline parameters"},
            },
            required=("pipeline",),
            tool="run_dataset_pipeline",
        ),
        Kind(
            "split",
            "Partition",
            "Data",
            "Split a dataset version into training, development and final holdout partitions",
            inputs=(Port("data", "data", required=True),),
            outputs=(Port("train", "data"), Port("development", "data"), Port("final", "data")),
            settings={
                "train": _number("Training share", 0.7, 0, 1),
                "development": _number("Development share", 0.15, 0, 1),
                "final": _number("Final holdout share", 0.15, 0, 1),
                "seed": _number("Seed", 42, 0, 4294967295, "integer"),
                "group_by": {
                    "type": "array",
                    "title": "Keep together by",
                    "items": {"type": "string"},
                },
                "stratify_by": _text("Stratify by"),
            },
            tool="create_data_partition",
        ),
        Kind(
            "train",
            "Train",
            "Models",
            "Fine-tune a model on a dataset version",
            inputs=(
                Port("data", "data", required=True),
                Port("model", "model"),
                Port("development", "data"),
            ),
            outputs=(Port("model", "model"),),
            settings={
                "base_model": _text("Base model", description="Used when no model is bound."),
                "name": _text("Training run name"),
                "trials": _number("Trials", 1, 1, 5, "integer"),
                "allowance": _number("Execution allowance per model ($)", 25, 1, 1000000),
                "max_hours": _number("Maximum duration (hours)", 24, 0.05, 24),
                "hyperparameters": {
                    "type": "object",
                    "title": "Recipe overrides",
                    "properties": {
                        "epochs": _number("Epochs", minimum=1, kind="integer"),
                        "learning_rate": _number("Learning rate", minimum=0),
                        "batch_size": _number("Batch size", minimum=1, kind="integer"),
                        "lora_r": _number("LoRA rank", minimum=8, kind="integer"),
                    },
                },
            },
            tool="start_finetune",
        ),
        Kind(
            "map",
            "Variants",
            "Models",
            "Run another experiment once per candidate and report each one's scores",
            inputs=(
                Port("data", "data"),
                Port("development", "data"),
                Port("model", "model"),
                Port("suite", "suite"),
            ),
            outputs=(Port("scores", "scores"), Port("variants", "report")),
            settings={
                **FLOW,
                "candidates": {
                    "type": "array",
                    "title": "Candidates",
                    "maxItems": 32,
                    "items": {"type": "object"},
                },
                "concurrency": _number("Concurrent jobs", 2, 1, 4, "integer"),
            },
            required=("experiment", "candidates"),
        ),
        Kind(
            "system",
            "Your system",
            "Evaluation",
            "Your own application answers each row where it runs; `overmind run` sends its outputs",
            inputs=(Port("data", "data", required=True),),
            outputs=(Port("data", "data"),),
            settings={
                "label": _text("Label", description="What the outputs are from, such as a branch."),
                "max_items": _number("Rows, at most", 200, 1, 2000, "integer"),
            },
        ),
        Kind(
            "evaluate",
            "Evaluate",
            "Evaluation",
            "Score models, and outputs of your system, on a dataset version with benchmark criteria",
            inputs=(
                Port("data", "data", required=True),
                Port("model", "model", many=True),
                Port("suite", "suite"),
            ),
            outputs=(Port("scores", "scores"),),
            settings={
                "judge_model": _text("Judge model", description="Blank uses the default."),
                "max_items": _number("Rows, at most", 100, 1, 100_000, "integer"),
            },
            tool="run_evaluation",
        ),
        Kind(
            "qualify",
            "Qualify",
            "Evaluation",
            "Measure decision models once on the sealed final holdout",
            inputs=(
                Port("data", "data", required=True),
                Port("model", "model", required=True, many=True),
            ),
            outputs=(Port("scores", "scores"),),
            settings={
                "baseline": _text("Baseline model", description="A catalogue model id."),
                "bootstrap_samples": _number("Bootstrap samples", 1000, 2, 10_000, "integer"),
            },
            required=("baseline",),
            tool="create_native_evaluation",
        ),
        Kind(
            "compare",
            "Compare",
            "Evaluation",
            "Compare measured reports under one selection policy",
            inputs=(Port("scores", "scores", required=True, many=True), Port("baseline", "scores")),
            outputs=(Port("scores", "scores"), Port("model", "model")),
            settings={
                "metric": PREDICATE["metric"],
                "higher_is_better": {
                    "type": "boolean",
                    "title": "Higher is better",
                    "default": True,
                },
                "min_delta": _number("Smallest gain over the baseline", 0, 0),
            },
            required=("metric",),
        ),
        Kind(
            "condition",
            "Condition",
            "Control",
            "Route a measured result using an explicit predicate",
            inputs=(Port("scores", "scores", required=True),),
            outputs=(Port("passed", "scores"), Port("otherwise", "scores")),
            settings=PREDICATE,
            required=("metric", "value"),
        ),
        Kind(
            "join",
            "Join",
            "Control",
            "Continue with whichever branch produced scores",
            inputs=(Port("scores", "scores", required=True, many=True),),
            outputs=(Port("scores", "scores"),),
        ),
        Kind(
            "subflow",
            "Subflow",
            "Control",
            "Run another saved experiment as one stage",
            inputs=(Port("data", "data"), Port("model", "model")),
            outputs=(Port("data", "data"), Port("model", "model"), Port("scores", "scores")),
            settings={**FLOW, "parameters": {"type": "object", "title": "Parameters"}},
            required=("experiment",),
        ),
        Kind(
            "iterate",
            "Iterate",
            "Control",
            "Run another experiment again until its scores meet a target",
            inputs=(Port("data", "data"), Port("model", "model")),
            outputs=(Port("data", "data"), Port("model", "model"), Port("scores", "scores")),
            settings={
                **FLOW,
                "max_iterations": _number("Iterations, at most", 3, 1, 20, "integer"),
                "until": {"type": "object", "title": "Stop when", "properties": PREDICATE},
            },
            required=("experiment", "until"),
        ),
        Kind(
            "publish",
            "Deploy",
            "Deployment",
            "Deploy a trained model for inference; its model output is the served model",
            inputs=(Port("model", "model", required=True),),
            outputs=(Port("deployment", "deployment"), Port("model", "model")),
            tool="deploy_finetune",
        ),
        Kind(
            "verify_deployment",
            "Verify deployment",
            "Deployment",
            "Send a request to a deployment and check its answer",
            inputs=(Port("deployment", "deployment", required=True),),
            outputs=(Port("deployment", "deployment"),),
            settings={
                "messages": MESSAGES,
                "expect": _text("Answer contains", description="Blank accepts any answer."),
            },
            required=("messages",),
            tool="run_inference",
        ),
        Kind(
            "inference",
            "Run inference",
            "Deployment",
            "Submit a native inference request to a deployment",
            inputs=(Port("deployment", "deployment", required=True),),
            outputs=(Port("response", "response"),),
            settings={
                "messages": MESSAGES,
                "max_tokens": _number("Output tokens, at most", minimum=1, kind="integer"),
                "temperature": _number("Temperature", minimum=0, maximum=2),
            },
            required=("messages",),
            tool="run_inference",
        ),
        Kind(
            "performance",
            "Measure serving",
            "Deployment",
            "Measure the latency and cost of serving a qualified decision model",
            inputs=(Port("scores", "scores", required=True),),
            outputs=(Port("performance", "performance"),),
            settings={
                "sample_size": _number("Sample rows", 16, 1, 64, "integer"),
                "repetitions": _number("Repetitions", 3, 1, 10, "integer"),
                "concurrency": _number("Concurrency", 4, 1, 16, "integer"),
                "seed": _number("Seed", 42, 0, 4294967295, "integer"),
                "questions_per_request": _number("Questions per request", 1, 1, 16, "integer"),
            },
            tool="measure_decision_performance",
        ),
        Kind(
            "stop_deployment",
            "Stop deployment",
            "Deployment",
            "Stop a deployment this flow started",
            inputs=(Port("deployment", "deployment", required=True),),
            outputs=(Port("deployment", "deployment"),),
        ),
    )
}

# Stages that train or select on what they read: none may follow a reader of the final holdout.
SELECTING = frozenset({"train", "map", "evaluate", "qualify", "compare", "condition", "iterate"})
FLOWS = frozenset({"map", "subflow", "iterate"})


def describe() -> list[dict]:
    """The catalogue as the Console and agents read it."""
    return [
        {
            "kind": kind.name,
            "label": kind.label,
            "group": kind.group,
            "description": kind.description,
            "inputs": [vars(port) for port in kind.inputs],
            "outputs": [vars(port) for port in kind.outputs],
            "settings": {"type": "object", "properties": kind.settings},
            "required": list(kind.required),
            "tool": kind.tool,
        }
        for kind in KINDS.values()
    ]
