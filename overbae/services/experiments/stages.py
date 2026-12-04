"""What each stage does when a run reaches it. A platform stage is one call to the same tool
an MCP client or the assistant calls, then the platform record it started, read through
get_job until it ends. Input and control stages are decided here, at once.

Values on ports, by type:
    data         {"cell"}
    model        ({"base_model"} | {"finetune", "model_id"?}) + {"params", "label"}? when the
                 Model stage sets candidate settings
    suite        {"eval_set"}
    traces       {"connector"}
    scores       {"source": {"kind", "id"}, "candidates": [{"label", "model", "metrics"}],
                  "baseline": candidate | None}
    deployment   {"deployment", "model_id"}
    response     {"inference_request", "content"}
    performance  {"decision_performance"}
    report       stage-specific"""

import operator
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from referencing import Registry
from referencing.exceptions import Unresolvable

from overbae.innermind.generation import SYSTEM_OUTPUT
from overbae.models import (
    Cell,
    ConnectorCredential,
    DataPartitionPlan,
    DatasetPipeline,
    DatasetPipelineRun,
    DeployedModel,
    EvalRun,
    EvalRunRow,
    EvalSet,
    FinetuningJob,
    NativeEvaluationPlan,
)
from overbae.services.datasets import rows as row_store
from overbae.services.datasets import store
from overbae.services.experiments.catalog import CANDIDATE

# A check reads every row it vouches for; above this it refuses rather than sample.
CHECK_ROWS = 100_000
# Errors a check report keeps; the counts cover every row.
CHECK_ERRORS = 100
OPERATORS = {
    ">=": operator.ge,
    ">": operator.gt,
    "<=": operator.le,
    "<": operator.lt,
    "==": operator.eq,
}
SUCCEEDED = frozenset({"succeeded", "completed", "complete", "ready"})
# The receipt of a Your-system stage until its outputs arrive.
SYSTEM_OUTPUTS = "system_outputs"


class StageFailedError(Exception):
    """``failure`` classes the refusal (services/experiments/failures.py); None leaves it to
    the caller."""

    def __init__(self, message: str, failure: str | None = None):
        super().__init__(message)
        self.message = message
        self.failure = failure


@dataclass
class Stage:
    project: object
    step_id: str
    node: dict
    settings: dict
    inputs: dict
    # Calls a catalog tool for the run's starter and returns its structured result.
    invoke: Callable[[str, dict], dict]
    calls: list = field(default_factory=list)
    # The name of the records the stage creates: its experiment and its own title.
    label: str = ""

    @property
    def name(self) -> str:
        return (self.label or self.node.get("title", ""))[:255]


@dataclass
class Waiting:
    """Started platform work, read with get_job as {"kind", "id"}."""

    receipts: list[dict]
    note: str = ""


@dataclass
class Done:
    outputs: dict


def data_value(cell: Cell) -> dict:
    """A dataset version as a data port carries it: the version, and what a reader shows."""
    return {
        "cell": str(cell.pk),
        "dataset": str(cell.dataset_id),
        "name": cell.dataset.name,
        "rows": cell.rows,
    }


def _one(value):
    return value[0] if isinstance(value, list) else value


def _cell(stage: Stage, port="data") -> Cell:
    value = _one(stage.inputs.get(port)) or {}
    cell = (
        Cell.objects.select_related("dataset")
        .filter(pk=value.get("cell"), dataset__project=stage.project, state=Cell.State.OK)
        .first()
    )
    if cell is None:
        raise StageFailedError(f"Its {port} input is not a ready dataset version of this project.")
    return cell


def _model(value) -> dict:
    value = value if isinstance(value, dict) else {"base_model": value}
    if not (value.get("base_model") or value.get("finetune")):
        raise StageFailedError("Its model input names no model.")
    return value


def _receipt(content: dict, key="job") -> dict:
    found = content.get(key) or {}
    return {"kind": found.get("kind"), "id": str(found.get("id"))}


# Input stages: they name a record and check it is the project's.


def _data(stage: Stage):
    cell = (
        Cell.objects.select_related("dataset")
        .filter(pk=stage.settings.get("cell"), dataset__project=stage.project, state=Cell.State.OK)
        .first()
    )
    if cell is None:
        raise StageFailedError("The dataset version is not a ready version of this project.")
    return Done({"data": data_value(cell)})


def _model_stage(stage: Stage):
    finetune = stage.settings.get("finetune")
    if finetune:
        job = FinetuningJob.objects.filter(project=stage.project, pk=finetune).first()
        if job is None:
            raise StageFailedError("The trained model is not a training job of this project.")
        model = {"finetune": str(job.pk), **_served(job)}
    else:
        model = _model(stage.settings.get("base_model"))
    params = {key: stage.settings[key] for key in CANDIDATE if stage.settings.get(key) is not None}
    if params:
        # Two Model stages of one model differ by their settings, so each keeps its own title.
        name = model.get("model_id") or model.get("base_model") or "Trained model"
        model |= {"params": params, "label": f"{name} · {stage.node['title']}"}
    return Done({"model": model})


def _served(job: FinetuningJob) -> dict:
    deployed = (
        DeployedModel.objects.filter(finetuning_job=job, status="ready")
        .order_by("-deployed_at")
        .first()
    )
    return {"model_id": deployed.model_id} if deployed else {}


def _suite(stage: Stage):
    found = EvalSet.objects.filter(project=stage.project, pk=stage.settings.get("eval_set"))
    if not found.exists():
        raise StageFailedError("The eval set is not one of this project's.")
    return Done({"suite": {"eval_set": str(stage.settings["eval_set"])}})


# Data stages.


def _ingest(stage: Stage):
    connector = ConnectorCredential.objects.filter(
        project=stage.project, pk=stage.settings.get("connector")
    ).first()
    if connector is None:
        raise StageFailedError("The connector is not one of this project's.")
    stage.invoke("sync_connector", {"connector": str(connector.pk)})
    return Waiting([{"kind": "connector_sync", "id": str(connector.pk)}])


def _trace_dataset(stage: Stage):
    settings = stage.settings
    arguments = {
        key: settings[key]
        for key in ("name", "capability", "search", "limit", "intent")
        if settings.get(key) not in (None, "")
    }
    content = stage.invoke("create_dataset_from_traces", arguments)
    return Waiting([_receipt(content)])


def _check_data(stage: Stage):
    cell = _cell(stage)
    if cell.rows > CHECK_ROWS:
        raise StageFailedError(
            f"Check data reads at most {CHECK_ROWS:,} rows; this version has more."
        )
    try:
        # An empty registry: jsonschema's default fetches a remote $ref from the worker.
        validator = Draft202012Validator(stage.settings.get("schema") or {}, registry=Registry())
        validator.check_schema(validator.schema)
    except SchemaError as exc:
        raise StageFailedError(f"The row schema is not valid JSON Schema: {exc.message}") from None
    invalid, errors = 0, []
    for index, row in enumerate(store.iter_rows(row_store.frame_path(cell))):
        try:
            found = list(validator.iter_errors(row))
        except Unresolvable as exc:
            raise StageFailedError(f"The row schema refers to {exc.ref}, outside it.") from None
        if found:
            invalid += 1
            for error in found[:3]:
                if len(errors) < CHECK_ERRORS:
                    path = "/".join(str(part) for part in error.absolute_path)
                    errors.append({"row": index, "path": path, "message": error.message[:300]})
    report = {"rows": cell.rows, "invalid_rows": invalid, "errors": errors}
    allowed = stage.settings.get("max_invalid") or 0
    if invalid > allowed:
        raise StageFailedError(
            f"{invalid:,} of {cell.rows:,} rows break the schema.", failure="check_failed"
        )
    return Done({"data": data_value(cell), "report": report})


def pipeline(project, named) -> DatasetPipeline | None:
    """The pipeline a Transform names: a family's newest revision, or one revision."""
    try:
        named = uuid.UUID(str(named))
    except ValueError:
        return None
    return (
        DatasetPipeline.objects.filter(project=project, family=named).order_by("-revision").first()
        or DatasetPipeline.objects.filter(project=project, pk=named).first()
    )


def _transform(stage: Stage):
    cell = _cell(stage)
    found = pipeline(stage.project, stage.settings.get("pipeline"))
    if found is None:
        raise StageFailedError("The pipeline is not one of this project's.")
    content = stage.invoke(
        "run_dataset_pipeline",
        {
            "dataset": str(cell.dataset_id),
            "source_cell": str(cell.pk),
            "source_fingerprint": cell.fingerprint,
            "pipeline": str(found.pk),
            "parameters": stage.settings.get("parameters") or {},
            "mode": "publish",
        },
    )
    return Waiting([_receipt(content)])


def _split(stage: Stage):
    cell = _cell(stage)
    fractions = {
        role: stage.settings[role]
        for role in ("train", "development", "final")
        if stage.settings.get(role)
    }
    recipe = {"seed": stage.settings.get("seed", 42), "fractions": fractions}
    if stage.settings.get("group_by"):
        recipe["group_by"] = stage.settings["group_by"]
    if stage.settings.get("stratify_by"):
        recipe["stratify_by"] = stage.settings["stratify_by"]
    content = stage.invoke(
        "create_data_partition",
        {"name": stage.name, "source_cell": str(cell.pk), "recipe": recipe},
    )
    return Waiting([_receipt(content, "workflow") | {"kind": "data_partition"}])


# Training and evaluation stages.


def _train(stage: Stage):
    cell = _cell(stage)
    model = stage.inputs.get("model")
    base = _model(model).get("base_model") if model else stage.settings.get("base_model")
    if not base:
        raise StageFailedError(
            "Train starts from a catalogue model; a trained model cannot be one."
        )
    arguments = {
        "dataset": str(cell.dataset_id),
        "cell": str(cell.pk),
        "base_model": base,
        "name": stage.settings.get("name") or stage.name,
    }
    if stage.inputs.get("development"):
        development = _cell(stage, "development")
        arguments |= {
            "validation_dataset": str(development.dataset_id),
            "validation_cell": str(development.pk),
        }
    hyperparameters = {
        key: value
        for key, value in (stage.settings.get("hyperparameters") or {}).items()
        if value is not None
    }
    if hyperparameters:
        arguments["hyperparameters"] = hyperparameters
    # The training agent runs each run within these limits.
    arguments["execution_limits"] = {
        "max_cost_usd": stage.settings.get("allowance") or 25,
        "max_seconds": round((stage.settings.get("max_hours") or 24) * 3600),
    }
    trials = stage.settings.get("trials") or 1
    if trials > 1:
        content = stage.invoke("start_training_campaign", {"run": arguments, "trials": trials})
        return Waiting([{"kind": "training_campaign", "id": content["campaign"]["id"]}])
    content = stage.invoke("start_finetune", arguments)
    return Waiting([{"kind": "finetune_job", "id": str(content["finetune"]["id"])}])


def _target(model: dict) -> dict:
    model = _model(model)
    if model.get("finetune"):
        if not model.get("model_id"):
            job = FinetuningJob.objects.filter(pk=model["finetune"]).first()
            model = {**model, **(_served(job) if job else {})}
        if not model.get("model_id"):
            raise StageFailedError(
                "A trained model is evaluated once deployed: add a Deploy stage."
            )
    name = model.get("model_id") or model["base_model"]
    return {
        "label": (model.get("label") or name)[:255],
        "model_name": name,
        **({"params": model["params"]} if model.get("params") else {}),
    }


def _evaluate(stage: Stage):
    cell = _cell(stage)
    models = stage.inputs.get("model") or []
    targets = [_target(model) for model in models]
    # Outputs your system returned are scored as they are, after the models' answers.
    system = (_one(stage.inputs.get("data")) or {}).get("system")
    if system is None and any(column.get("name") == SYSTEM_OUTPUT for column in cell.columns or []):
        system = ""
    if system is not None:
        targets.append({"label": (system or "Your system")[:255], "mode": "recorded"})
    if not targets:
        raise StageFailedError("Evaluate scores a model or the outputs of Your system.")
    arguments = {
        "dataset": str(cell.dataset_id),
        "cell": str(cell.pk),
        "name": stage.name,
        "targets": targets,
        "max_items": stage.settings.get("max_items") or 100,
    }
    if stage.inputs.get("suite"):
        arguments["eval_set"] = _one(stage.inputs["suite"])["eval_set"]
    if stage.settings.get("judge_model"):
        arguments["judge_model"] = stage.settings["judge_model"]
    content = stage.invoke("run_evaluation", arguments)
    return Waiting([{"kind": "eval_run", "id": str(run["id"])} for run in content["runs"]])


def _system(stage: Stage):
    """Your system answers the rows where it runs; ``overmind run`` sends the outputs, and
    the import that names this stage ends the wait."""
    _cell(stage)
    return Waiting([{"kind": SYSTEM_OUTPUTS, "id": stage.step_id, "status": "waiting"}])


def _participant(index: int, model: dict) -> dict:
    model = _model(model)
    instructions = (model.get("params") or {}).get("system_prompt", "")
    variant = {"instructions": instructions} if instructions else {}
    if model.get("finetune"):
        return {
            "key": f"candidate-{index}",
            "name": (model.get("label") or f"Trained {index}")[:255],
            "kind": "trained",
            "job": model["finetune"],
            **variant,
        }
    return {
        "key": f"candidate-{index}",
        "name": (model.get("label") or model["base_model"])[:255],
        "kind": "foundation",
        "model": model["base_model"],
        **variant,
    }


def _qualify(stage: Stage):
    cell = _cell(stage)
    participants = [
        _participant(i, model) for i, model in enumerate(stage.inputs.get("model") or [], 1)
    ]
    baseline = stage.settings["baseline"]
    participants.append(
        {"key": "baseline", "name": baseline[:255], "kind": "foundation", "model": baseline}
    )
    created = stage.invoke(
        "create_native_evaluation",
        {
            "name": stage.name,
            "final_cell": str(cell.pk),
            "participants": participants,
            "baseline": "baseline",
            "bootstrap_samples": stage.settings.get("bootstrap_samples") or 1000,
            "purpose": "final",
        },
    )
    evaluation = str(created["workflow"]["id"])
    stage.invoke("launch_native_evaluation", {"evaluation": evaluation})
    return Waiting([{"kind": "native_evaluation", "id": evaluation}])


# Deployment stages.


def _deployment(stage: Stage) -> DeployedModel:
    value = _one(stage.inputs.get("deployment")) or {}
    deployed = DeployedModel.objects.filter(
        project=stage.project, pk=value.get("deployment")
    ).first()
    if deployed is None:
        raise StageFailedError("Its deployment input is not a deployment of this project.")
    if deployed.status in (DeployedModel.Status.DELETING, DeployedModel.Status.DELETED):
        raise StageFailedError(
            "Its deployment was stopped when its run ended. Retry from the Deploy stage."
        )
    return deployed


def _publish(stage: Stage):
    model = _model(stage.inputs.get("model"))
    if not model.get("finetune"):
        raise StageFailedError("Deploy serves a trained model of this project.")
    content = stage.invoke("deploy_finetune", {"finetune": model["finetune"]})
    return Waiting([_receipt(content)])


def _inference(stage: Stage):
    deployed = _deployment(stage)
    arguments = {"deployment": str(deployed.pk), "messages": stage.settings.get("messages")}
    for key in ("max_tokens", "temperature"):
        if stage.settings.get(key) is not None:
            arguments[key] = stage.settings[key]
    content = stage.invoke("run_inference", arguments)
    return Waiting([_receipt(content)])


def _performance(stage: Stage):
    scores = _one(stage.inputs.get("scores")) or {}
    source = scores.get("source") or {}
    if source.get("kind") != "native_evaluation":
        raise StageFailedError("Measure serving reads the scores of a Qualify stage.")
    workload = {
        key: stage.settings.get(key, default)
        for key, default in (
            ("sample_size", 16),
            ("repetitions", 3),
            ("concurrency", 4),
            ("seed", 42),
            ("questions_per_request", 1),
        )
    }
    content = stage.invoke(
        "measure_decision_performance",
        {"evaluation": source["id"], "name": stage.name, "workload": workload},
    )
    return Waiting([_receipt(content, "workflow") | {"kind": "decision_performance"}])


def _stop_deployment(stage: Stage):
    from overbae.services.inference_client import get_inference_client  # lazy: network client

    deployed = _deployment(stage)
    get_inference_client().delete_model(deployed.model_id)
    return Done({"deployment": {"deployment": str(deployed.pk), "model_id": deployed.model_id}})


# Control stages.


def candidates(scores) -> list[dict]:
    values = scores if isinstance(scores, list) else [scores]
    return [candidate for value in values if value for candidate in value.get("candidates", [])]


def metric(candidate: dict, name: str):
    value = (candidate.get("metrics") or {}).get(name)
    return value if isinstance(value, int | float) and not isinstance(value, bool) else None


def holds(candidate: dict, predicate: dict) -> bool | None:
    """Whether a measured value meets the predicate; None when it was not measured or the
    predicate names no metric, comparison and number."""
    if not isinstance(predicate, dict):
        return None
    name, op, target = predicate.get("metric"), predicate.get("op") or ">=", predicate.get("value")
    if not isinstance(name, str) or not isinstance(op, str):
        return None
    if not isinstance(target, int | float) or isinstance(target, bool):
        return None
    value, compare = metric(candidate, name), OPERATORS.get(op)
    if value is None or compare is None:
        return None
    return compare(value, target)


def _condition(stage: Stage):
    scores = _one(stage.inputs["scores"])
    measured = [holds(c, stage.settings) for c in candidates(scores)]
    if not measured or None in measured:
        raise StageFailedError(
            f"{stage.settings.get('metric')} was not measured for every candidate."
        )
    return Done({"passed": scores} if all(measured) else {"otherwise": scores})


def _join(stage: Stage):
    arrived = [value for value in stage.inputs.get("scores") or [] if value]
    return Done({"scores": arrived[0]})


def compare(stage_settings: dict, scores, baseline) -> dict:
    """Pick the best candidate on one metric. The outcome says why when none is picked."""
    name = stage_settings["metric"]
    higher = stage_settings.get("higher_is_better", True)
    delta = stage_settings.get("min_delta") or 0
    pool = [c for c in candidates(scores) if metric(c, name) is not None]
    unmeasured = len(candidates(scores)) - len(pool)
    base = candidates(baseline)[0] if baseline and candidates(baseline) else None
    report = {"metric": name, "measured": len(pool), "unmeasured": unmeasured}
    if not pool:
        return {**report, "outcome": "insufficient_evidence", "selected": None}
    ranked = sorted(pool, key=lambda c: metric(c, name), reverse=higher)
    best = ranked[0]
    if len(ranked) > 1 and metric(ranked[1], name) == metric(best, name):
        return {**report, "outcome": "tie", "selected": None}
    if base is not None:
        base_value = metric(base, name)
        if base_value is None:
            return {**report, "outcome": "insufficient_evidence", "selected": None}
        gain = (metric(best, name) - base_value) * (1 if higher else -1)
        report |= {"baseline": base, "gain": gain}
        if gain <= delta:
            return {**report, "outcome": "baseline", "selected": None}
    return {**report, "outcome": "selected", "selected": best}


def _compare(stage: Stage):
    scores = stage.inputs["scores"]
    report = compare(stage.settings, scores, stage.inputs.get("baseline"))
    if report["selected"] is None:
        raise StageFailedError(
            {
                "insufficient_evidence": "No candidate reports the metric.",
                "tie": "Candidates tied.",
                "baseline": "The baseline remains best.",
            }[report["outcome"]]
        )
    selected = report["selected"]
    # The evaluation that measured the selected candidate, when several are compared.
    origin = next(
        value
        for value in (scores if isinstance(scores, list) else [scores])
        if value and any(candidate is selected for candidate in value.get("candidates", []))
    )
    source = origin.get("source")
    return Done(
        {
            "scores": {"source": source, "candidates": [selected], "comparison": report},
            "model": selected["model"],
        }
    )


START = {
    "data": _data,
    "model": _model_stage,
    "suite": _suite,
    "ingest": _ingest,
    "trace_dataset": _trace_dataset,
    "check_data": _check_data,
    "transform": _transform,
    "split": _split,
    "train": _train,
    "evaluate": _evaluate,
    "qualify": _qualify,
    "system": _system,
    "publish": _publish,
    "verify_deployment": _inference,
    "inference": _inference,
    "performance": _performance,
    "stop_deployment": _stop_deployment,
    "condition": _condition,
    "join": _join,
    "compare": _compare,
}


# Once every record a stage waits on ended well: its outputs, from those records.


def _finished_dataset(stage: Stage, jobs):
    from overbae.models import Dataset  # one model, read once

    dataset = Dataset.objects.filter(project=stage.project, pk=jobs[0]["id"]).first()
    cell = dataset.active_cell if dataset else None
    if cell is None:
        raise StageFailedError("The dataset ended without a ready version.")
    return Done({"data": data_value(cell)})


def _finished_transform(stage: Stage, jobs):
    run = (
        DatasetPipelineRun.objects.filter(pk=jobs[0]["id"])
        .select_related("output__dataset")
        .first()
    )
    if run is None or run.output is None:
        raise StageFailedError("The transformation ended without an output version.")
    return Done({"data": data_value(run.output)})


def _finished_system(stage: Stage, jobs):
    finished = _finished_transform(stage, jobs).outputs["data"]
    return Done({"data": {**finished, "system": stage.settings.get("label") or ""}})


def _finished_split(stage: Stage, jobs):
    plan = DataPartitionPlan.objects.get(pk=jobs[0]["id"])
    return Done(
        {
            member.role: data_value(member.cell)
            for member in plan.members.select_related("cell__dataset")
            if member.role in ("train", "development", "final")
        }
    )


def _finished_train(stage: Stage, jobs):
    found = jobs[0]
    if found["kind"] == "training_campaign":
        # The campaign's model is its selected run's.
        selected = (found.get("details") or {}).get("selected_job")
        if not selected:
            raise StageFailedError(
                found.get("job_error") or "No run of the campaign finished with a development loss."
            )
        found = {"id": selected}
    job = FinetuningJob.objects.get(pk=found["id"])
    return Done({"model": {"finetune": str(job.pk), **_served(job)}})


def _finished_evaluate(stage: Stage, jobs):
    found = []
    for run in EvalRun.objects.filter(pk__in=[job["id"] for job in jobs]).order_by("created_at"):
        summary = run.summary or {}
        if summary.get("errored") and not summary.get("scored"):
            error = (
                EvalRunRow.objects.filter(run=run).exclude(error="").values_list("error", flat=True)
            ).first()
            raise StageFailedError(
                f"No row of {run.label or run.name} was scored: "
                f"{summary['errored']} of {summary.get('rows')} errored. {error or ''}".strip()[
                    :1000
                ]
            )
        metrics = {"score": summary.get("score")}
        metrics |= {
            name: value.get("mean") for name, value in (summary.get("metrics") or {}).items()
        }
        found.append(
            {
                "label": run.label or run.name,
                "model": {"base_model": run.model_name} if run.model_name else {},
                "metrics": metrics,
                "eval_run": str(run.pk),
            }
        )
    models = stage.inputs.get("model") or []
    for candidate, model in zip(found, models, strict=False):
        candidate["model"] = model
    source = {"kind": "eval_run", "id": jobs[0]["id"], "ids": [job["id"] for job in jobs]}
    return Done({"scores": {"source": source, "candidates": found}})


def _finished_qualify(stage: Stage, jobs):
    plan = NativeEvaluationPlan.objects.get(pk=jobs[0]["id"])
    comparisons = (plan.results or {}).get("comparisons") or {}
    found, baseline = [], None
    for index, model in enumerate(stage.inputs.get("model") or [], 1):
        raw = (comparisons.get(f"candidate-{index}") or {}).get("raw") or {}
        found.append(
            {
                "label": f"candidate-{index}",
                "model": model,
                "metrics": _native(raw.get("candidate")),
            }
        )
        if baseline is None and raw.get("baseline"):
            baseline = {"label": "baseline", "metrics": _native(raw["baseline"])}
    source = {"kind": "native_evaluation", "id": str(plan.pk)}
    return Done({"scores": {"source": source, "candidates": found, "baseline": baseline}})


def _native(coverage) -> dict:
    """Each metric's mean over the benchmarks that measured it."""
    totals: dict[str, list[float]] = {}
    for card in ((coverage or {}).get("benchmarks") or {}).values():
        for name, value in (card.get("metrics") or {}).items():
            if isinstance(value, dict) and isinstance(value.get("mean"), int | float):
                totals.setdefault(name, []).append(value["mean"])
    return {name: sum(values) / len(values) for name, values in totals.items()}


def _finished_publish(stage: Stage, jobs):
    deployed = DeployedModel.objects.get(pk=jobs[0]["id"])
    value = {"deployment": str(deployed.pk), "model_id": deployed.model_id}
    model = {"finetune": str(deployed.finetuning_job_id), "model_id": deployed.model_id}
    return Done({"deployment": value, "model": model})


def _finished_inference(stage: Stage, jobs):
    result = (jobs[0].get("details") or {}).get("result") or {}
    content = str(result.get("content") or "")
    if stage.node["kind"] == "verify_deployment":
        expect = stage.settings.get("expect") or ""
        if expect and expect not in content:
            raise StageFailedError(f"The answer does not contain {expect!r}.")
        return Done({"deployment": _one(stage.inputs["deployment"])})
    return Done({"response": {"inference_request": jobs[0]["id"], "content": content[:4000]}})


FINISH = {
    "ingest": lambda stage, jobs: Done({"traces": {"connector": jobs[0]["id"]}}),
    "trace_dataset": _finished_dataset,
    "transform": _finished_transform,
    "system": _finished_system,
    "split": _finished_split,
    "train": _finished_train,
    "evaluate": _finished_evaluate,
    "qualify": _finished_qualify,
    "publish": _finished_publish,
    "verify_deployment": _finished_inference,
    "inference": _finished_inference,
    "performance": lambda stage, jobs: Done(
        {"performance": {"decision_performance": jobs[0]["id"]}}
    ),
}

# How a stop reaches the work a stage started, by the record's kind.
CANCEL = {
    "finetune_job": ("cancel_finetune", "job"),
    "training_campaign": ("cancel_training_campaign", "campaign"),
    "native_evaluation": ("cancel_native_evaluation", "evaluation"),
    "dataset_pipeline": ("cancel_dataset_pipeline_run", "run"),
}
