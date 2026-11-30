import math
import re
from pathlib import PurePosixPath

from modal_shared.training_monitoring import fingerprint

OPERATIONS = frozenset(
    {"set_learning_rate", "set_clip_norm", "checkpoint", "evaluate", "finish", "stop"}
)
DEVELOPMENT_METRICS = {
    "eval_loss": "minimize",
    "cross_entropy": "minimize",
    "brier": "minimize",
    "accuracy": "maximize",
    "hard_label_accuracy": "maximize",
    "macro_f1": "maximize",
    "pass_rate": "maximize",
    "generation/pass_rate": "maximize",
    "generation/accuracy": "maximize",
}
TERMINAL = frozenset({"succeeded", "failed", "stopped"})
ACTIVE = frozenset(
    {"qualified", "qualifying", "submitting", "submission_unknown", "running", "stopping"}
)


def finite(value, name, *, low=0, high=math.inf):
    if type(value) not in {int, float} or not math.isfinite(value) or not low <= value <= high:
        raise ValueError(f"{name} must be a finite number between {low} and {high}")
    return value


def default_limits():
    return {
        "max_seconds": 86400,
        "max_cost_usd": 25,
        "max_reviews": 12,
        "max_interventions": 4,
        "learning_rate": [1e-7, 0.01],
        "clip_norm": [0.1, 2],
    }


def limits(value):
    fields = {
        "max_seconds",
        "max_cost_usd",
        "max_reviews",
        "max_interventions",
        "learning_rate",
        "clip_norm",
    }
    if not isinstance(value, dict) or set(value) != fields:
        raise ValueError("Supply the complete execution resource and intervention limits")
    for name, maximum in (("max_seconds", 86400), ("max_reviews", 100), ("max_interventions", 100)):
        if type(value[name]) is not int or not 1 <= value[name] <= maximum:
            raise ValueError(f"{name} must be an integer between 1 and {maximum}")
    if value["max_cost_usd"] is not None:
        finite(value["max_cost_usd"], "max_cost_usd", low=0.000001, high=1000000)
    for name, high in (("learning_rate", 1), ("clip_norm", 100)):
        bounds = value[name]
        if not isinstance(bounds, list) or len(bounds) != 2:
            raise ValueError(f"{name} requires lower and upper bounds")
        finite(bounds[0], name, low=0.0000000001, high=high)
        finite(bounds[1], name, low=bounds[0], high=high)
    return value


def command(operation, arguments, policy):
    if operation not in OPERATIONS or not isinstance(arguments, dict):
        raise ValueError("Unknown training control")
    field = {"set_learning_rate": "learning_rate", "set_clip_norm": "clip_norm"}.get(operation)
    if field:
        if set(arguments) != {"value"}:
            raise ValueError("A parameter control requires one absolute value")
        finite(arguments["value"], field, low=policy[field][0], high=policy[field][1])
    elif arguments:
        raise ValueError("This training control takes no arguments")
    return {"operation": operation, "arguments": arguments}


def apply_configuration(configuration, operation, arguments):
    key = {"set_learning_rate": "learning_rate", "set_clip_norm": "max_grad_norm"}.get(operation)
    updated = {**configuration, **({key: arguments["value"]} if key else {})}
    if operation == "set_learning_rate" and "head_learning_rate" in configuration:
        updated["head_learning_rate"] = arguments["value"]
    return updated


def artifact_manifest(value):
    if (
        not isinstance(value, dict)
        or not isinstance(value.get("files"), dict)
        or not 1 <= len(value["files"]) <= 4096
    ):
        raise ValueError("Supply a bounded artifact file manifest")
    for name, metadata in value["files"].items():
        if not isinstance(name, str) or not name or "\\" in name:
            raise ValueError("Invalid artifact path")
        path = PurePosixPath(name)
        if path.is_absolute() or ".." in path.parts or str(path) != name or name == ".":
            raise ValueError("Artifact paths must stay within their package")
        if (
            not isinstance(metadata, dict)
            or type(metadata.get("bytes")) is not int
            or metadata["bytes"] < 0
            or not isinstance(metadata.get("sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", metadata["sha256"])
        ):
            raise ValueError("Artifact files require measured sizes and SHA-256 digests")
    return value


def observation(value):
    required = {"sequence", "kind", "step", "observed_at", "payload"}
    if not isinstance(value, dict) or set(value) != required:
        raise ValueError("A training event requires sequence, kind, step, observed_at and payload")
    if type(value["sequence"]) is not int or value["sequence"] < 1:
        raise ValueError("Event sequence must be a positive integer")
    if value["step"] is not None and (type(value["step"]) is not int or value["step"] < 0):
        raise ValueError("Event step must be null or a nonnegative integer")
    if value["kind"] not in {
        "metrics",
        "validation",
        "health",
        "command",
        "checkpoint",
        "state",
        "usage",
        "heartbeat",
        "qualification",
    }:
        raise ValueError("Unknown training event kind")
    payload = value["payload"]
    if not isinstance(payload, dict):
        raise ValueError("Event payload must be an object")
    if value["kind"] == "state" and payload.get("state") == "succeeded":
        artifact_manifest(payload.get("artifact"))
        if payload.get("identity") != fingerprint(payload["artifact"]):
            raise ValueError("Success must identify the exact retained artifact")
    if value["kind"] == "checkpoint":
        artifact_manifest(payload.get("manifest"))
        if (
            not isinstance(payload.get("path"), str)
            or type(value["step"]) is not int
            or type(payload.get("total_steps")) is not int
            or payload["total_steps"] < value["step"]
        ):
            raise ValueError("Checkpoint requires its retained path and training extent")
    if value["kind"] == "metrics":
        if len(payload) > 100:
            raise ValueError("A metric event supports at most 100 measurements")
        for key, item in payload.items():
            if item is not None:
                finite(item, key, low=-math.inf)
    if value["kind"] == "usage":
        if set(payload) != {"cost_usd"}:
            raise ValueError("Usage requires measured cumulative cost_usd")
        finite(payload["cost_usd"], "cost_usd")
    if value["kind"] == "validation":
        if (
            not isinstance(payload.get("sample_fingerprint"), str)
            or len(payload["sample_fingerprint"]) != 64
        ):
            raise ValueError("Validation requires an exact sample fingerprint")
        if (
            type(payload.get("configuration_revision")) is not int
            or payload["configuration_revision"] < 0
        ):
            raise ValueError("Validation requires its effective configuration revision")
        metrics, coverage = payload.get("metrics"), payload.get("coverage")
        if not isinstance(metrics, dict) or not isinstance(coverage, dict):
            raise ValueError("Validation requires metrics and measured coverage")
        for name in ("expected", "evaluated"):
            if type(coverage.get(name)) is not int or coverage[name] < 0:
                raise ValueError("Validation coverage requires expected and evaluated counts")
        if (
            coverage["evaluated"] > coverage["expected"]
            or type(coverage.get("complete")) is not bool
            or (
                coverage["complete"]
                and (coverage["expected"] == 0 or coverage["evaluated"] != coverage["expected"])
            )
        ):
            raise ValueError("Validation coverage is inconsistent")
        for name, metric in metrics.items():
            if metric is not None:
                finite(metric, name, low=-math.inf)
    return value
