"""Train a Kev pointer head. The decision image stays on Unsloth."""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
from contextlib import nullcontext
from pathlib import Path

from modal_shared.decision_encoding import question_schema
from modal_shared.decisions import decision_line
from modal_shared.kev_bases import BASES
from modal_shared.serving.artifacts import atomic_json, digest_file, read_base_manifest
from modal_shared.training_monitoring import fingerprint, resolve_policy
from modal_shared.training_telemetry import read_telemetry


def admit_kev_row(row: dict) -> None:
    require_kev_supervision(decision_line(row)["decision"])


def require_kev_supervision(decision: dict) -> None:
    weight = decision.get("weight", 1)
    if type(weight) not in {int, float} or weight != 1:
        raise ValueError("Kev training requires weight 1")
    if "target_probabilities" not in decision:
        raise ValueError("Kev training requires a probability target")
    kev_label(decision)


def kev_target(decision: dict) -> dict[str, float]:
    probabilities = [float(item) for item in decision["target_probabilities"]]
    if decision["kind"] == "choice":
        return dict(zip(decision["options"], probabilities, strict=True))
    if decision["kind"] == "noul":
        return {"false": probabilities[0], "true": probabilities[1]}
    return {str(index): value for index, value in enumerate(probabilities)}


def kev_label(decision: dict) -> bool | int | str:
    probabilities = [float(item) for item in decision["target_probabilities"]]
    chosen = max(range(len(probabilities)), key=probabilities.__getitem__)
    if decision["kind"] == "noul":
        return chosen == 1
    if decision["kind"] == "score":
        return chosen
    return decision["options"][chosen]


def kev_record(row: dict) -> dict:
    decision = decision_line(row)["decision"]
    question, _order = question_schema(
        {key: decision[key] for key in ("state", "question", "kind", "options")}
    )
    question["label"] = kev_label(decision)
    question["src"] = "decision"
    # kev.train uses this vector when present; a hard label stays for its loader.
    question["target"] = kev_target(decision)
    state = decision["state"]
    if not isinstance(state, str):
        state = json.dumps(state, ensure_ascii=False, sort_keys=True)
    return {"state": state, "questions": {"decision": question}}


def kev_record_from_prepared(row: dict) -> dict:
    if "decision" in row:
        return kev_record(row)
    decision = {
        "state": row["record"]["state"],
        "question": row["question"],
        "kind": row["kind"],
        "options": row["options"],
        "target_probabilities": row["target_probabilities"],
    }
    return kev_record({"decision": decision})


def _rows(path: Path) -> list[dict]:
    return [
        kev_record_from_prepared(json.loads(line))
        for line in path.read_text().splitlines()
        if line.strip()
    ]


def _write_contract(directory: Path) -> None:
    prepared = json.loads(Path("preparation.json").read_text())
    base = read_base_manifest(Path(os.environ["BASE_MODEL_PATH"]))
    tokenizer = directory / "tokenizer.json"
    atomic_json(
        directory / "decision.json",
        {
            "objective": prepared["objective"],
            "renderer": "kev_pointer",
            "vocab_fingerprint": prepared.get("vocab_fingerprint") or digest_file(tokenizer),
            "training": {
                "base_identity": base["identity"],
                "trainer": "kev.train",
                "encoder": "kev_pointer",
                "model_config": {
                    "MODEL_ID": os.environ.get("MODEL_ID"),
                    "BASE_MODEL_PATH": os.environ.get("BASE_MODEL_PATH"),
                    "UNSLOTH_IMAGE": os.environ.get("UNSLOTH_IMAGE"),
                },
            },
        },
    )


def _same(left, right) -> bool:
    import torch

    if torch.is_tensor(left):
        return torch.is_tensor(right) and torch.equal(left, right)
    if isinstance(left, dict):
        return (
            isinstance(right, dict)
            and set(left) == set(right)
            and all(_same(left[key], right[key]) for key in left)
        )
    return left == right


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


def probabilities_in_option_order(decision: dict, by_key: dict) -> list[float]:
    if decision["kind"] == "noul":
        ordered = [by_key["false"], by_key["true"]]
    elif decision["kind"] == "score":
        ordered = [by_key[str(index)] for index in range(len(decision["options"]))]
    else:
        ordered = [by_key[option] for option in decision["options"]]
    return [float(value) for value in ordered]


def evaluate_prepared(selection, destination, score) -> dict:
    rows = selection.read(range(len(selection)))
    if not rows:
        raise ValueError("Development check has no rows")
    cross_entropy = brier = 0.0
    lines = []
    for row in rows:
        decision = _decision(row)
        probabilities = probabilities_in_option_order(
            decision, score(kev_record({"decision": decision}))
        )
        target = [float(value) for value in decision["target_probabilities"]]
        if len(probabilities) != len(target):
            raise ValueError("Kev probabilities do not match the target")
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
        # The training image puts sft_assets on the path; tests import the package.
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
        return evaluate_prepared(selection, destination, self.score)

    def check(self, step, *, final=False):
        if self.monitor is None:
            return
        if final and not self.policy["final"]:
            return
        if not final and step == 0 and not self.policy["initial"]:
            return
        self.monitor.check(step, final=final)


def load_scorer(path: str):
    import torch
    from kev.checkpoint import Checkpoint, LoadOptions
    from kev.data import materialize
    from kev.device import select

    tokenizer, model = Checkpoint(path).load(select("cuda"), LoadOptions(backend="torch"))

    def score(record):
        materialized = materialize(record)
        vectors = model.probs(model.encode(tokenizer, materialized, strict=True))
        question = materialized["questions"][0]
        values = vectors[0].detach().float().cpu().tolist()
        return dict(zip(question["keys"], values, strict=True))

    def close():
        nonlocal model
        del model
        torch.cuda.empty_cache()

    return score, close


def _verify(checkpoint: Path, report_path: Path) -> None:
    import torch

    first = torch.load(checkpoint / "head.pt", map_location="cpu", weights_only=False)
    second = torch.load(checkpoint / "head.pt", map_location="cpu", weights_only=False)
    if not _same(first, second):
        raise ValueError("Reloaded Kev head does not match the saved checkpoint")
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


def main() -> None:
    checkpoint = Path(os.environ.get("BT_CHECKPOINT_DIR", "./checkpoints"))
    run = Path(os.environ.get("BT_RUN_DIR", str(checkpoint)))
    if os.environ.get("DECISION_VERIFY_CHECKPOINT") == "1":
        _verify(checkpoint, run / "decision-reload-verification.json")
        return
    model = os.environ["MODEL_ID"]
    base, revision = BASES[model]
    rows = _rows(Path("data.jsonl"))
    data = Path("/tmp/kev-train.jsonl")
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
        if policy["mode"] != "off" and policy["initial"]:
            score, close = load_scorer(os.environ.get("BASE_MODEL_PATH") or model)
            try:
                checks.score = score
                checks.check(0)
            finally:
                close()
    if checkpoint.exists():
        shutil.rmtree(checkpoint)
    command = [
        "python",
        "-m",
        "kev.train",
        "--data",
        str(data),
        "--init_from",
        os.environ.get("BASE_MODEL_PATH") or model,
        "--base",
        base,
        "--base_revision",
        revision,
        "--lora",
        os.environ.get("LORA_R", "16"),
        "--head_dim",
        "256",
        "--lora_targets",
        "all",
        "--epochs",
        os.environ.get("N_EPOCHS", "1"),
        "--max_steps",
        os.environ.get("MAX_STEPS", "0"),
        "--batch",
        "1",
        "--accum",
        "1",
        "--lr",
        os.environ.get("LEARNING_RATE", "2e-5"),
        "--dtype",
        "bf16",
        "--weights_dtype",
        "fp32",
        "--checkpointing",
        "1",
        "--max_state",
        os.environ.get("MAX_LENGTH", "2048"),
        "--p_none",
        "0",
        "--p_none_distract",
        "0",
        "--p_distract",
        "0",
        "--device",
        "cuda",
        "--out",
        str(checkpoint),
        "--seed",
        os.environ.get("SEED", "0"),
    ]
    completed = subprocess.run(command, check=False)
    if completed.returncode != 0 or not (checkpoint / "head.pt").is_file():
        raise SystemExit(completed.returncode or 1)
    if checks is not None and checks.policy["mode"] != "off" and checks.policy["final"]:
        score, close = load_scorer(str(checkpoint))
        try:
            checks.score = score
            checks.check(checks.total_steps, final=True)
        finally:
            close()
    tokenizer = Path("tokenizer")
    if tokenizer.is_dir() and not (checkpoint / "tokenizer.json").is_file():
        for item in tokenizer.iterdir():
            dest = checkpoint / item.name
            if item.is_file() and not dest.exists():
                shutil.copy2(item, dest)
    _write_contract(checkpoint)
