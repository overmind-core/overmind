import math
import operator
from typing import Any, Literal
from uuid import UUID

from pydantic import Field

from agent_runtime.contracts import Contract
from overbae.core.errors import InputValidationError
from overbae.services import context_graph


class Predicate(Contract):
    path: str = Field(min_length=1)
    operator: Literal["gt", "gte", "lt", "lte", "eq", "ne"]
    value: Any


class Condition(Contract):
    predicate: Predicate


class Comparison(Contract):
    metric: str = Field(
        min_length=1,
        description="JSON Pointer in each measured score binding: /report/eval_loss for training checks; /report/metrics/rougeL/mean for native ROUGE benchmarks. Benchmark collections expand to one report per participant and benchmark. Compare only complete measurements with the same dataset, phase and protocol.",
    )
    direction: Literal["minimize", "maximize"]
    minimum: float | None = None
    maximum: float | None = None


class Investigation(Contract):
    objective: str = Field(min_length=1, max_length=12000)
    acceptance: dict = Field(default_factory=dict)
    outputs: list[Literal["data", "model", "scores", "program"]] = Field(min_length=1, max_length=4)
    max_seconds: int = Field(default=3600, ge=60, le=86400)
    max_model_calls: int = Field(default=40, ge=1, le=200)


class ServingCheck(Contract):
    messages: list[dict] = Field(default_factory=list, max_length=20)
    decisions: list[dict] = Field(default_factory=list, max_length=16)
    max_tokens: int = Field(default=256, ge=1, le=4096)
    response_schema: dict = Field(min_length=1)


class Publication(Contract):
    checks: list[ServingCheck] = Field(default_factory=list, max_length=10)


class Subflow(Contract):
    experiment: UUID
    revision: int = Field(ge=1)
    parameters: dict = Field(default_factory=dict)
    inputs: dict[str, str] = Field(default_factory=dict)
    outputs: dict[str, str] = Field(min_length=1)
    definition: dict | None = Field(default=None, alias="_definition")


class Mapping(Subflow):
    bindings: list[dict] = Field(min_length=1, max_length=32)
    concurrency: int = Field(default=2, ge=1, le=4)


class Iteration(Subflow):
    max_iterations: int = Field(ge=1, le=16)
    until: Predicate
    feedback: dict[str, str] = Field(default_factory=dict)


CONTROL_SETTINGS = {"subflow": Subflow, "map": Mapping, "iterate": Iteration}


def model_participant(model):
    return {
        "key": "candidate",
        "name": str(model.get("name") or model.get("model") or model.get("job"))[:255],
        "kind": "trained" if model.get("job") else "foundation",
        "job" if model.get("job") else "model": model.get("job") or model["model"],
        **({"instructions": model["instructions"]} if model.get("instructions") else {}),
    }


def benchmark_participants(selected, model=None, *, connected=False):
    participants = [dict(item) for item in selected]
    pending = [p for p in participants if p.get("kind") == "trained" and not p.get("job")]
    if len(pending) > 1 or pending and not (connected or model):
        raise InputValidationError(
            "A benchmark may bind one unnamed training job from its connected model output"
        )
    candidate = (
        model_participant(model)
        if model
        else {"key": "candidate", "name": "Connected model", "kind": "trained"}
    )
    if not model:
        if connected and not pending:
            participants.append(candidate)
    elif pending:
        if candidate["kind"] != "trained":
            raise InputValidationError("A trained participant requires a checkpoint model input")
        pending[0]["job"] = candidate["job"]
    elif not any(
        p.get("kind") == candidate["kind"]
        and (
            str(p.get("job")) == str(candidate["job"])
            if candidate["kind"] == "trained"
            else p.get("model") == candidate["model"]
        )
        for p in participants
    ):
        participants.append(candidate)
    keys = [p["key"] for p in participants]
    if len(set(keys)) != len(keys):
        raise InputValidationError(
            "Benchmark participant keys must be distinct, including candidate"
        )
    return participants


def lookup(value, path):
    keys = path[1:].split("/") if path.startswith("/") else path.split(".")
    try:
        for key in keys:
            key = key.replace("~1", "/").replace("~0", "~")
            value = value[int(key)] if isinstance(value, list) and key.isdecimal() else value[key]
    except (KeyError, TypeError, IndexError) as exc:
        raise InputValidationError(f"The required measurement {path} is unavailable") from exc
    return value


def matches(value, predicate):
    rule = Predicate.model_validate(predicate)
    operations = {
        "gt": operator.gt,
        "gte": operator.ge,
        "lt": operator.lt,
        "lte": operator.le,
        "eq": operator.eq,
        "ne": operator.ne,
    }
    try:
        return operations[rule.operator](lookup(value, rule.path), rule.value)
    except TypeError as exc:
        raise InputValidationError("The measurement and predicate have incompatible types") from exc


def compare(inputs, settings):
    policy = Comparison.model_validate(settings)
    reports = []
    pending = list(inputs["scores"]) + ([inputs["baseline"]] if inputs.get("baseline") else [])
    while pending:
        report = pending.pop(0)
        if "reports" in report and "selected" not in report:
            pending[0:0] = report["reports"]
        else:
            reports.append(report)
    datasets = {report.get("data") for report in reports}
    phases = {report.get("phase") for report in reports}
    if len(datasets) != 1 or None in datasets or len(phases) != 1 or None in phases:
        raise InputValidationError(
            "Compare measurements from the same dataset and evaluation phase"
        )
    protocols = {report.get("protocol") for report in reports}
    if len(protocols) != 1 or None in protocols:
        raise InputValidationError("Compare measurements produced by the same evaluation protocol")
    values = []
    for report in reports:
        if report.get("report", {}).get("completion", {}).get("status") != "complete":
            raise InputValidationError("Comparison requires complete evaluation coverage")
        value = lookup(report, policy.metric)
        if (
            isinstance(value, bool)
            or not isinstance(value, (float, int))
            or not math.isfinite(value)
        ):
            raise InputValidationError("Comparison requires finite measured values")
        values.append({"input": report, "value": value})
    eligible = [
        item
        for item in values
        if (policy.minimum is None or item["value"] >= policy.minimum)
        and (policy.maximum is None or item["value"] <= policy.maximum)
    ]
    if not eligible:
        raise InputValidationError("No measured candidate meets the declared comparison criteria")
    select = min if policy.direction == "minimize" else max
    selected = select(eligible, key=lambda item: item["value"])
    result = {
        "kind": "scores",
        "data": next(iter(datasets)),
        "phase": next(iter(phases)),
        "protocol": next(iter(protocols)),
        "report": selected["input"]["report"],
        "metric": policy.metric,
        "direction": policy.direction,
        "selected": selected,
        "reports": values,
    }
    outputs = {"scores": {**result, "fingerprint": context_graph.fingerprint(result)}}
    candidate = selected["input"]
    while candidate.get("selected"):
        candidate = candidate["selected"]["input"]
    if candidate.get("model", {}).get("job") or candidate.get("model", {}).get("asset"):
        outputs["model"] = candidate["model"]
    return outputs
