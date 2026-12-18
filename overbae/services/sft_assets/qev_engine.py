"""LoRA-continue a Base Labs decision checkpoint on OneJev's train.sft."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from modal_shared.decisions import decision_line
from modal_shared.serving.artifacts import atomic_json, digest_file, read_base_manifest
from modal_shared.training_monitoring import resolve_policy

_OVERRIDE_KEYS = ("modeling_overrides", "baseten_modeling_overrides")
# OneJev records noncausal full attention as this mask. readout.json uses the names.
_FULL_ATTENTION = {"causal": "causal", "block_bidirectional": "noncausal"}
_SYSTEM = (
    "Apply the question to the state. Choose exactly one of the listed options. "
    "Respond with only its uppercase letter, with no explanation or reasoning."
)
_LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
# OneJev qev-labels-v2. Two-letter labels that are not a single token are skipped.
_NOT_ONE_TOKEN = {
    "BQ",
    "BZ",
    "CJ",
    "CQ",
    "CZ",
    "DQ",
    "DZ",
    "EJ",
    "EY",
    "FJ",
    "FQ",
    "FV",
    "FZ",
    "GJ",
    "GK",
    "GQ",
    "GZ",
    "HJ",
    "IY",
    "JF",
    "JG",
    "JH",
    "JL",
    "JN",
    "JQ",
}
_SLOT_LABELS = tuple(
    list(_LETTERS)
    + [a + b for a in _LETTERS for b in _LETTERS if a + b not in _NOT_ONE_TOKEN][
        : 256 - len(_LETTERS)
    ]
)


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


def _entry(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return json.dumps(value, ensure_ascii=False, indent=2)


def _options(names: list, descriptions: list) -> str:
    if len(names) > len(_SLOT_LABELS):
        raise ValueError(f"{len(names)} options exceed {len(_SLOT_LABELS)} slots")
    lines = []
    for letter, name, desc in zip(_SLOT_LABELS, names, descriptions, strict=False):
        text = _entry(desc)
        lines.append(f"{letter}. {name}: {text}" if text else f"{letter}. {name}")
    return "\n".join(lines)


def question_suffix(question: dict) -> str:
    kind = question["type"]
    instructions = _entry(question.get("instructions"))
    criteria = question["criteria"]
    if kind == "noul":
        header = "Question:"
        instructions = (
            instructions or "Is the statement true, or is the answer to the question yes?"
        )
        names = ["yes", "no"]
        descs = [
            _entry(criteria.get("true")) or "the statement is true / the answer is yes",
            _entry(criteria.get("false")) or "the statement is false / the answer is no",
        ]
    elif kind == "choice":
        header = "Question:"
        instructions = instructions or "Which option applies to the state?"
        names = list(criteria)
        # question_schema stores None descriptions. train.sft repeats the option text.
        descs = [criteria[name] or name for name in names]
    elif kind == "score":
        header = "Rate the state:"
        instructions = instructions or "Which level describes the state?"
        names = [f"level {i}" for i in range(len(criteria))]
        descs = list(criteria)
    else:
        raise ValueError("Unsupported decision kind")
    letters = ", ".join(_SLOT_LABELS[: len(names)])
    answer = "Answer with one letter" if len(names) <= len(_LETTERS) else "Answer with one label"
    return f"{header} {instructions}\n\nOptions:\n{_options(names, descs)}\n\n{answer}: {letters}."


def prompt_token_ids(tokenizer, record: dict) -> list[int]:
    question = next(iter(record["questions"].values()))
    state = record["state"]
    if not isinstance(state, str):
        state = json.dumps(state, ensure_ascii=False, indent=2)
    kwargs = {}
    if "enable_thinking" in (getattr(tokenizer, "chat_template", None) or ""):
        kwargs["enable_thinking"] = False
    user = f"<state>\n{state}\n</state>\n\n{question_suffix(question)}"
    text = tokenizer.apply_chat_template(
        [
            {"role": "system", "content": _SYSTEM},
            {"role": "user", "content": user},
        ],
        tokenize=False,
        add_generation_prompt=True,
        **kwargs,
    )
    return list(tokenizer(text, add_special_tokens=False)["input_ids"])


def checkpoint_attention(base: Path) -> str:
    config_path = base / "config.json"
    config = json.loads(config_path.read_text()) if config_path.is_file() else {}
    overrides = None
    for key in _OVERRIDE_KEYS:
        found = config.get(key)
        if isinstance(found, dict) and found:
            overrides = found
            break
    mask = ((overrides or {}).get("attention") or {}).get("full_attention")
    if mask is None:
        readout = base / "readout.json"
        if readout.is_file():
            named = json.loads(readout.read_text()).get("attention")
            if named in _FULL_ATTENTION.values():
                return named
        return "causal"
    attention = _FULL_ATTENTION.get(mask)
    if attention is None:
        raise ValueError(f"unsupported full_attention mask {mask}")
    return attention


def require_publishable_policy(policy: dict) -> None:
    if (
        policy["mode"] == "off"
        and policy["selection"] == "last"
        and not policy["early_stopping"]
        and not policy["generation"]
    ):
        return
    raise ValueError(
        "Base Labs training publishes the last checkpoint and does not run "
        "baseline, periodic, or development-loss checks"
    )


def _fla_trains() -> bool:
    # fla 0.5.2 aborts the H100 and H200 backward on Triton older than 3.7.1.
    try:
        import triton
    except ImportError:
        return False
    parts: list[int] = []
    for piece in triton.__version__.split(".")[:3]:
        if not piece.isdigit():
            break
        parts.append(int(piece))
    return tuple(parts + [0, 0, 0])[:3] >= (3, 7, 1)


def onejev_command(base: Path, data: Path, train_root: Path, merged: Path) -> list[str]:
    per_device = int(os.environ.get("PER_DEVICE_BATCH", "1"))
    grad_accum = max(1, int(os.environ.get("GRAD_ACCUM", "1")))
    rank = int(os.environ.get("LORA_R", "16"))
    context = int(os.environ.get("MAX_LENGTH", "4096"))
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
        str(context),
        "--epochs",
        os.environ.get("N_EPOCHS", "1"),
        "--max-steps",
        os.environ.get("MAX_STEPS", "0"),
        "--lora-r",
        str(rank),
        "--lora-alpha",
        os.environ.get("LORA_ALPHA", str(rank * 2)),
        "--lora-dropout",
        os.environ.get("LORA_DROPOUT", "0.0"),
        "--lr",
        os.environ.get("LEARNING_RATE", "2e-5"),
        "--warmup-frac",
        os.environ.get("WARMUP_RATIO", "0.05"),
        "--weight-decay",
        os.environ.get("WEIGHT_DECAY", "0.01"),
        "--max-grad-norm",
        os.environ.get("MAX_GRAD_NORM", "1.0"),
        "--max-rows",
        str(per_device),
        "--batch-tokens",
        os.environ.get("PADDED_TOKEN_BUDGET", str(context * per_device)),
        "--accum-rows",
        str(per_device * grad_accum),
        "--attention",
        checkpoint_attention(base),
        "--no-augment",
        "--merge",
        "--device",
        "cuda:0",
        "--seed",
        os.environ.get("SEED", "0"),
    ]
    if not _fla_trains():
        command.insert(command.index("--merge"), "--disable-fla-kernels")
    targets = os.environ.get("LORA_TARGET_MODULES", "")
    if targets and targets != "all-linear":
        command.extend(["--target-modules", targets])
    return command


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


def _prediction_error(first: list[list[float]], second: list[list[float]]) -> float:
    error = 0.0
    for before, after in zip(first, second, strict=True):
        for left, right in zip(before, after, strict=True):
            error = max(error, abs(left - right))
    return error


def _verify(checkpoint: Path, report_path: Path) -> None:
    from safetensors.torch import load_file

    weights = checkpoint / "adapter_model.safetensors"
    first = load_file(weights)
    second = load_file(weights)
    if set(first) != set(second) or any(not first[key].equal(second[key]) for key in first):
        raise ValueError("Reloaded adapter does not match the saved checkpoint")
    decisions = [
        _decision(json.loads(line))
        for line in Path("data.jsonl").read_text().splitlines()
        if line.strip()
    ]
    if not decisions:
        raise ValueError("Decision artifact requires nonempty reload verification")
    merged = Path(os.environ.get("BT_RUN_DIR", str(checkpoint))) / "merged"
    scored = []
    for _ in range(2):
        score, close = load_scorer(str(merged))
        try:
            scored.append([score(decision) for decision in decisions])
        finally:
            close()
    error = _prediction_error(scored[0], scored[1])
    atomic_json(
        report_path,
        {
            "decisions": len(decisions),
            "max_absolute_error": error,
            "tolerance": 1e-6,
            "weight_reload": "exact",
        },
    )
    if error > 1e-6:
        raise ValueError("Reloaded serving checkpoint does not match its first scores")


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


def main() -> None:
    checkpoint = Path(os.environ.get("BT_CHECKPOINT_DIR", "./checkpoints"))
    run = Path(os.environ.get("BT_RUN_DIR", str(checkpoint)))
    if os.environ.get("DECISION_VERIFY_CHECKPOINT") == "1":
        _verify(checkpoint, run / "decision-reload-verification.json")
        return
    rows = _rows(Path("data.jsonl"))
    data = Path("/tmp/qev-train.jsonl")
    data.write_text("".join(json.dumps(row) + "\n" for row in rows))
    if Path("val.jsonl").exists() and os.environ.get("TRAINING_MONITORING"):
        require_publishable_policy(
            resolve_policy(
                json.loads(os.environ["TRAINING_MONITORING"]),
                has_development=True,
                provider="modal",
            )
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
    command = onejev_command(base, data, train_root, merged)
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
    _write_contract(checkpoint)
