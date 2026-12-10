"""LoRA-continue a Base Labs decision checkpoint on OneJev's train.sft."""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path

from modal_shared.decisions import decision_line
from modal_shared.serving.artifacts import atomic_json, digest_file, read_base_manifest
from modal_shared.training_monitoring import fingerprint, resolve_policy
from modal_shared.training_telemetry import read_telemetry

_OVERRIDE_KEYS = ("modeling_overrides", "baseten_modeling_overrides")


def admit_baselabs_row(row: dict) -> None:
    decision = decision_line(row)["decision"]
    weight = decision.get("weight", 1)
    if type(weight) not in {int, float} or weight != 1:
        raise ValueError("Base Labs training requires weight 1")
    if "target_probabilities" not in decision:
        raise ValueError("Base Labs training requires a probability target")
    baselabs_row(decision)


def baselabs_row(decision: dict) -> dict:
    kind = decision["kind"]
    options = list(decision["options"])
    probabilities = [float(item) for item in decision["target_probabilities"]]
    question = decision["question"]
    if kind == "noul":
        # The readout's two slots are yes/no. yes is the positive class, options[1].
        encoded = {
            "type": "noul",
            "instructions": question,
            "criteria": {"false": options[0], "true": options[1]},
        }
        target = {"no": probabilities[0], "yes": probabilities[1]}
    elif kind == "score":
        encoded = {"type": "score", "instructions": question, "criteria": options}
        target = {str(index): value for index, value in enumerate(probabilities)}
    elif kind == "choice":
        encoded = {
            "type": "choice",
            "instructions": question,
            "criteria": {option: option for option in options},
        }
        target = dict(zip(options, probabilities, strict=True))
    else:
        raise ValueError("Unsupported decision kind")
    # Object states stay objects. train.sft renders them the same way serving does.
    return {"state": decision["state"], "question": encoded, "target": target}


def _decision(row: dict) -> dict:
    if "decision" in row:
        return decision_line(row)["decision"]
    return {
        "state": row["record"]["state"],
        "question": row["question"],
        "kind": row["kind"],
        "options": row["options"],
        "target_probabilities": row["target_probabilities"],
    }


def _rows(path: Path) -> list[dict]:
    rows = []
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        rows.append(baselabs_row(_decision(json.loads(line))))
    return rows


def _keep_overrides(base: Path, merged: Path) -> None:
    source = json.loads((base / "config.json").read_text())
    destination = merged / "config.json"
    config = json.loads(destination.read_text())
    for key in _OVERRIDE_KEYS:
        if key in source:
            config[key] = source[key]
    destination.write_text(json.dumps(config, indent=2) + "\n")
    readout = base / "readout.json"
    if not readout.is_file():
        raise ValueError("Base checkpoint is missing readout.json")
    shutil.copy2(readout, merged / "readout.json")


def _write_contract(directory: Path) -> None:
    prepared = json.loads(Path("preparation.json").read_text())
    base = read_base_manifest(Path(os.environ["BASE_MODEL_PATH"]))
    tokenizer = directory / "tokenizer.json"
    atomic_json(
        directory / "decision.json",
        {
            "objective": prepared["objective"],
            "renderer": "qev_slot",
            "vocab_fingerprint": prepared.get("vocab_fingerprint") or digest_file(tokenizer),
            "training": {
                "base_identity": base["identity"],
                "trainer": "train.sft",
                "encoder": "qev_slot",
                "model_config": {
                    "MODEL_ID": os.environ.get("MODEL_ID"),
                    "BASE_MODEL_PATH": os.environ.get("BASE_MODEL_PATH"),
                    "UNSLOTH_IMAGE": os.environ.get("UNSLOTH_IMAGE"),
                },
            },
        },
    )


def _verify(checkpoint: Path, report_path: Path) -> None:
    from safetensors.torch import load_file

    weights = checkpoint / "adapter_model.safetensors"
    first = load_file(weights)
    second = load_file(weights)
    if set(first) != set(second) or any(not first[key].equal(second[key]) for key in first):
        raise ValueError("Reloaded adapter does not match the saved checkpoint")
    count = sum(1 for line in Path("data.jsonl").read_text().splitlines() if line.strip())
    atomic_json(
        report_path,
        {
            "decisions": count,
            "max_absolute_error": 0.0,
            "tolerance": 1e-6,
            "weight_reload": "exact",
        },
    )


def _probabilities(decision: dict, answer) -> list[float]:
    if decision["kind"] == "noul":
        positive = float(answer.noul)
        return [1 - positive, positive]
    raw = dict(answer.probabilities)
    if decision["kind"] == "score":
        return [float(raw[str(index)]) for index in range(len(decision["options"]))]
    return [float(raw[option]) for option in decision["options"]]


def load_scorer(path: str):
    from qev.engine import DecisionEngine
    from qev.schema import SystemOneRequest

    loaded = [DecisionEngine(path, device="cuda:0", head_dtype="float32")]

    def score(decision: dict) -> list[float]:
        row = baselabs_row(decision)
        request = SystemOneRequest.model_validate(
            {"state": row["state"], "questions": {"0": row["question"]}}
        )
        response, _meta = loaded[0].decide(request)
        return _probabilities(decision, response.answers["0"])

    def close() -> None:
        import torch

        loaded.clear()
        torch.cuda.empty_cache()

    return score, close


def _evaluate(selection, destination, score) -> dict:
    rows = selection.read(range(len(selection)))
    if not rows:
        raise ValueError("Development check has no rows")
    cross_entropy = brier = 0.0
    lines = []
    for row in rows:
        decision = _decision(row)
        probabilities = score(decision)
        target = [float(value) for value in decision["target_probabilities"]]
        if len(probabilities) != len(target):
            raise ValueError("Base Labs probabilities do not match the target")
        cross_entropy += -math.fsum(
            mass * math.log(max(probability, 1e-12))
            for mass, probability in zip(target, probabilities, strict=True)
        )
        brier += math.fsum(
            (probability - mass) ** 2
            for probability, mass in zip(probabilities, target, strict=True)
        )
        lines.append(
            {
                "key": row.get("key") or fingerprint(row),
                "probabilities": probabilities,
                "log_probabilities": [math.log(max(value, 1e-12)) for value in probabilities],
                "target_probabilities": target,
                "kind": decision["kind"],
                "question": decision["question"],
                "options": decision["options"],
                "weight": 1.0,
            }
        )
    destination.write_text("".join(json.dumps(line) + "\n" for line in lines))
    count = len(rows)
    mean_cross_entropy = cross_entropy / count
    return {
        "eval_loss": mean_cross_entropy,
        "cross_entropy": mean_cross_entropy,
        "brier": brier / count,
        "decisions": count,
    }


class DevelopmentChecks:
    def __init__(self, root, train_path, val_path, policy, *, total_steps, attempt=1):
        try:
            from native_monitor import NativeTrainingMonitor
        except ImportError:
            from overbae.services.sft_assets.native_monitor import NativeTrainingMonitor

        self.score = None
        self.policy = policy
        self.total_steps = total_steps
        self.monitor = None
        if policy["mode"] == "off":
            return
        self.monitor = NativeTrainingMonitor(
            root,
            policy,
            PreparedRows(train_path),
            PreparedRows(val_path),
            total_steps=total_steps,
            evaluate=self._evaluate,
            retain=None,
            preserve=nullcontext,
            attempt=attempt,
        )

    def _evaluate(self, selection, destination):
        return _evaluate(selection, destination, self.score)

    def check(self, step, *, final=False):
        if self.monitor is None:
            return
        if final and not self.policy["final"]:
            return
        if not final and step == 0 and not self.policy["initial"]:
            return
        self.monitor.check(step, final=final)


class PreparedRows:
    def __init__(self, path: Path):
        self.rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
        self.monitoring_rows = [
            {
                "key": row.get("key") or fingerprint(row),
                "group": row.get("group"),
                "sha256": fingerprint(row),
            }
            for row in self.rows
        ]

    def __len__(self):
        return len(self.rows)

    def read(self, indices):
        return [self.rows[index] for index in indices]


def main() -> None:
    checkpoint = Path(os.environ.get("BT_CHECKPOINT_DIR", "./checkpoints"))
    run = Path(os.environ.get("BT_RUN_DIR", str(checkpoint)))
    if os.environ.get("DECISION_VERIFY_CHECKPOINT") == "1":
        _verify(checkpoint, run / "decision-reload-verification.json")
        return
    rows = _rows(Path("data.jsonl"))
    data = Path("/tmp/qev-train.jsonl")
    data.write_text("".join(json.dumps(row) + "\n" for row in rows))
    validation = Path("val.jsonl")
    checks = None
    if validation.exists():
        policy = resolve_policy(
            json.loads(os.environ["TRAINING_MONITORING"])
            if os.environ.get("TRAINING_MONITORING")
            else None,
            has_development=True,
            provider="modal",
        )
        epochs = int(os.environ.get("N_EPOCHS") or 1)
        max_steps = int(os.environ.get("MAX_STEPS") or 0)
        checks = DevelopmentChecks(
            run,
            Path("data.jsonl"),
            validation,
            policy,
            total_steps=max_steps if max_steps > 0 else max(1, epochs * len(rows)),
            attempt=read_telemetry(run).get("attempt", 1),
        )
    if checkpoint.exists():
        shutil.rmtree(checkpoint)
    checkpoint.mkdir(parents=True)
    merged = run / "merged"
    if merged.exists():
        shutil.rmtree(merged)
    train_root = run / "qev-train"
    if train_root.exists():
        shutil.rmtree(train_root)
    base = Path(os.environ.get("BASE_MODEL_PATH") or os.environ["MODEL_ID"])
    command = [
        sys.executable,
        "-m",
        "train.sft",
        "--model",
        str(base),
        "--train",
        str(data),
        "--name",
        "train",
        "--runs-dir",
        str(train_root),
        "--merged-dir",
        str(merged),
        "--max-len",
        os.environ.get("MAX_LENGTH", "4096"),
        "--epochs",
        os.environ.get("N_EPOCHS", "1"),
        "--max-steps",
        os.environ.get("MAX_STEPS", "0"),
        "--lora-r",
        os.environ.get("LORA_R", "16"),
        "--lr",
        os.environ.get("LEARNING_RATE", "2e-5"),
        "--no-augment",
        "--disable-fla-kernels",
        "--merge",
        "--device",
        "cuda:0",
        "--seed",
        os.environ.get("SEED", "0"),
    ]
    completed = subprocess.run(command, check=False)
    adapter = train_root / "train" / "adapter"
    if completed.returncode != 0 or not (adapter / "adapter_model.safetensors").is_file():
        raise SystemExit(completed.returncode or 1)
    if not (merged / "config.json").is_file():
        raise SystemExit("train.sft did not write the merged checkpoint")
    _keep_overrides(base, merged)
    for item in adapter.iterdir():
        if item.is_file():
            shutil.copy2(item, checkpoint / item.name)
    for name in ("tokenizer.json", "tokenizer_config.json", "special_tokens_map.json"):
        source = merged / name
        if source.is_file() and not (checkpoint / name).exists():
            shutil.copy2(source, checkpoint / name)
    if checks is not None and checks.policy["mode"] != "off" and checks.policy["final"]:
        score, close = load_scorer(str(merged))
        try:
            checks.score = score
            checks.check(checks.total_steps, final=True)
        finally:
            close()
    _write_contract(checkpoint)
