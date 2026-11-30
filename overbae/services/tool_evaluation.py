import json
import tempfile
from pathlib import Path

from modal_shared.serving.artifacts import atomic_json, digest_file
from modal_shared.tool_evaluation import freeze_case, score_prediction
from modal_shared.training_monitoring import fingerprint, paired_generation_metrics
from overbae.services import generation_evaluation


def write_suite(cell, target):
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as temporary:
        staging = Path(temporary) / "suite"
        staging.mkdir()
        count = 0
        with (
            (staging / "inputs.jsonl").open("w") as inputs,
            (staging / "references.jsonl").open("w") as references,
        ):
            for row in generation_evaluation.examples(cell):
                payload = row.input
                if not isinstance(payload, dict) or not payload.get("messages"):
                    raise ValueError(
                        "Tool qualification requires input messages and declared tools"
                    )
                response = row.expected_output
                if not isinstance(response, dict) or response.get("role") != "assistant":
                    response = {"role": "assistant", "content": response}
                case = freeze_case({**payload, "messages": [*payload["messages"], response]})
                if not case or case["messages"] != payload["messages"]:
                    raise ValueError(
                        "Final tool inputs must end before the first assistant response"
                    )
                request = {"messages": case["messages"], "tools": case["tools"]}
                identity = {"key": str(row.index), "input_sha256": fingerprint(request)}
                inputs.write(json.dumps({**identity, "input": request}) + "\n")
                references.write(
                    json.dumps(
                        {
                            **identity,
                            "benchmark": cell.dataset.name,
                            "group": row.extra.get("group") or identity["input_sha256"],
                            "kind": "tool_calls",
                            "reference": case,
                        }
                    )
                    + "\n"
                )
                count += 1
        (staging / "failures.jsonl").write_text("")
        atomic_json(
            staging / "manifest.json",
            {
                "decisions": count,
                "source_rows": cell.rows,
                "cell": str(cell.pk),
                "fingerprint": cell.fingerprint,
                "files": {
                    name: digest_file(staging / name)
                    for name in ("inputs.jsonl", "references.jsonl", "failures.jsonl")
                },
            },
        )
        staging.rename(target)
    return target / "inputs.jsonl"


def prediction_metrics(prediction, reference):
    measured = score_prediction(prediction["output"], reference)
    stopped = prediction.get("finish_reason") == "stop"
    return {
        "accuracy": float(stopped and measured["passed"]),
        "schema_valid": float(stopped and measured["schema_valid"]),
        "names_correct": float(stopped and measured["names_correct"]),
    }


def compare(source, *, baseline, candidate, seed):
    def records(path):
        with path.open() as stream:
            return [json.loads(line) for line in stream]

    references = records(source / "references.jsonl")
    cards, evidence = {}, {}
    for label, arm in (("baseline", baseline), ("candidate", candidate)):
        raw = records(source / f"{arm}.jsonl")
        predictions = {item["key"]: item for item in raw}
        if len(predictions) != len(raw) or set(predictions) - {row["key"] for row in references}:
            raise ValueError("Prediction keys must be unique members of the sealed suite")
        benchmarks, examples = {}, []
        for reference in references:
            card = benchmarks.setdefault(
                reference["benchmark"],
                {
                    "expected": 0,
                    "scored": 0,
                    "missing_predictions": 0,
                    "invalid_predictions": 0,
                    "incompatible_inputs": 0,
                    "correct": 0,
                    "schema_valid": 0,
                    "names_correct": 0,
                    "slices": {},
                },
            )
            card["expected"] += 1
            prediction = predictions.get(reference["key"])
            if prediction is None:
                card["missing_predictions"] += 1
                continue
            if prediction.get("input_sha256") != reference["input_sha256"]:
                raise ValueError("Prediction input identity differs from the sealed suite")
            try:
                metric = prediction_metrics(prediction, reference["reference"])
            except (KeyError, TypeError, ValueError):
                card["invalid_predictions"] += 1
                continue
            card["scored"] += 1
            card["correct"] += int(metric["accuracy"])
            card["schema_valid"] += int(metric["schema_valid"])
            card["names_correct"] += int(metric["names_correct"])
            kind = "tool_call" if reference["reference"]["expected"] else "no_call"
            section = card["slices"].setdefault(kind, {"correct": 0, "scored": 0})
            section["correct"] += int(metric["accuracy"])
            section["scored"] += 1
            examples.append(
                {
                    "benchmark": reference["benchmark"],
                    "row": reference["key"],
                    "key": reference["input_sha256"],
                    "group": reference["group"],
                    "reference": reference["reference"],
                    "status": "completed",
                    "passed": bool(metric["accuracy"]),
                }
            )
        for card in benchmarks.values():
            card["accuracy"] = card["correct"] / card["scored"] if card["scored"] else None
        for card in benchmarks.values():
            card["metrics"] = {
                name: {
                    "mean": card[key] / card["scored"] if card["scored"] else None,
                    "count": card["scored"],
                }
                for name, key in (
                    ("accuracy", "correct"),
                    ("schema_valid", "schema_valid"),
                    ("names_correct", "names_correct"),
                )
            }
            for section in card["slices"].values():
                section["accuracy"] = section["correct"] / section["scored"]
        cards[label] = {
            "benchmarks": benchmarks,
            "predictions_sha256": digest_file(source / f"{arm}.jsonl"),
            "suite_manifest_sha256": digest_file(source / "manifest.json"),
        }
        evidence[label] = examples
    paired = paired_generation_metrics(evidence["baseline"], evidence["candidate"], seed=seed)
    paired["interpretation"] = (
        "Sealed final paired predictions; one-seed uncertainty, not a repeated-testing guarantee"
    )
    benchmarks = {}
    for name, card in cards["candidate"]["benchmarks"].items():
        left = [item for item in evidence["baseline"] if item["benchmark"] == name]
        right = [item for item in evidence["candidate"] if item["benchmark"] == name]
        matched = paired_generation_metrics(left, right, seed=seed)
        benchmarks[name] = {
            "paired_decisions": len(
                {item["row"] for item in left} & {item["row"] for item in right}
            ),
            "expected": card["expected"],
            "metrics": {
                "accuracy": {
                    "candidate_minus_baseline": matched["delta"],
                    "interval_95": matched["interval_95"],
                }
            },
        }
    return {
        **cards,
        "benchmarks": benchmarks,
        "scorer": "tool_call_exact_v1",
        "paired": paired_generation_metrics(evidence["baseline"], evidence["candidate"], seed=seed),
        "interpretation": "First tool-call prediction; exact ordered names and typed arguments. No external tool execution.",
    }
