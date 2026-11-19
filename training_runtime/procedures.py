import argparse
import copy
import hashlib
import importlib
import inspect
import json
import math
import os
import runpy
import sys
from pathlib import Path

from modal_shared.decisions import DECISION_OBJECTIVES
from training_runtime import Session


def resolve_procedure(program, specification):
    filename, separator, name = specification.rpartition(":")
    if not separator or not filename or not name.isidentifier():
        raise ValueError(
            "Training procedure must name a retained Python file and callable: fit.py:fit"
        )
    root = Path(program).resolve()
    path = (root / filename).resolve()
    if not path.is_relative_to(root) or path.suffix != ".py" or not path.is_file():
        raise ValueError("Training procedure must be a retained Python file")
    return path, name


def load_procedure(path, name):
    namespace = runpy.run_path(str(path), run_name="__training_procedure__")
    procedure = namespace.get(name)
    if not callable(procedure):
        raise ValueError(
            f"Training procedure {name!r} is missing or not callable in {Path(path).name}"
        )
    if inspect.iscoroutinefunction(procedure) or inspect.isgeneratorfunction(procedure):
        raise ValueError("Training procedure must execute synchronously")
    try:
        inspect.signature(procedure).bind(object(), object())
    except (TypeError, ValueError) as exc:
        raise ValueError("Training procedure must accept model and tokenizer") from exc
    return procedure


def validate_training_metadata(directory, *, expected=None):
    contract = json.loads((Path(directory) / "decision.json").read_text())
    required = {
        "runtime_fingerprint",
        "base_identity",
        "train_sha256",
        "validation_sha256",
        "preparation_sha256",
        "global_batch",
        "microbatch",
        "padded_token_budget",
        "epochs",
        "total_steps",
        "seed",
        "pre_training_baseline",
        "model_config",
        "trainer",
        "encoder",
        "attention_implementation",
        "head_config",
        "head_initialization_seed",
        "learning_rate",
        "head_learning_rate",
        "weight_decay",
        "warmup_ratio",
        "checkpoint_policy",
        "monitoring",
    }
    training = contract.get("training")
    if not isinstance(training, dict):
        raise ValueError("Authored checkpoint requires training identity metadata")
    missing = sorted(required - training.keys())
    if missing:
        raise ValueError("Authored training metadata is incomplete: " + ", ".join(missing))
    for name in ("model_config", "head_config", "monitoring", "checkpoint_policy"):
        if not isinstance(training[name], dict) or not training[name]:
            raise ValueError(f"Authored training metadata requires a nonempty {name}")
    different = sorted(
        name for name, value in (expected or {}).items() if training.get(name) != value
    )
    if different:
        raise ValueError(
            "Authored training identity differs from the frozen runtime: " + ", ".join(different)
        )
    if training["monitoring"].get("mode") != "off":
        step = training.get("selected_checkpoint_step")
        if type(step) is not int or step < 0:
            raise ValueError("Authored training metadata requires a selected checkpoint step")


def expected_metadata(engine):
    paths = {name: Path(name) for name in ("data.jsonl", "val.jsonl", "preparation.json")}
    hashes = {
        name: hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None
        for name, path in paths.items()
    }
    with paths["data.jsonl"].open() as source:
        rows = sum(1 for _ in source)
    batch = engine.PER_DEVICE_BATCH * engine.GRAD_ACCUM
    steps = math.ceil(rows / batch) * engine.N_EPOCHS
    return {
        **(
            {"initialization": json.loads(os.environ["TRAINING_INITIALIZATION"])}
            if os.environ.get("TRAINING_INITIALIZATION")
            else {}
        ),
        "runtime_fingerprint": engine.training_fingerprint(Path(engine.__file__).parent),
        "base_identity": engine.read_base_manifest(Path(os.environ["BASE_MODEL_PATH"]))["identity"],
        "train_sha256": hashes["data.jsonl"],
        "validation_sha256": hashes["val.jsonl"],
        "preparation_sha256": hashes["preparation.json"],
        "global_batch": batch,
        "microbatch": engine.PER_DEVICE_BATCH,
        "padded_token_budget": engine.PADDED_TOKEN_BUDGET,
        "epochs": engine.N_EPOCHS,
        "total_steps": min(steps, engine.MAX_STEPS) if engine.MAX_STEPS else steps,
        "seed": engine.SEED,
        "head_initialization_seed": engine.SEED,
        "encoder": engine.RENDERER,
        "attention_implementation": engine.ATTENTION_IMPLEMENTATION,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("path", type=Path)
    parser.add_argument("name")
    args = parser.parse_args()
    # Initialize the pinned engine before authored imports so Unsloth patches apply first.
    decision = os.environ.get("TRAINING_OBJECTIVE") in DECISION_OBJECTIVES
    engine = importlib.import_module("decision_engine" if decision else "engine_unsloth")
    expected = expected_metadata(engine) if decision else None
    sys.path.append(str(args.path.parent))
    procedure = load_procedure(args.path, args.name)

    def execute(model, tokenizer):
        if decision:
            expected["head_config"] = copy.deepcopy(model.head.config)
        procedure(model, tokenizer)

    engine.main(train_function=execute)
    if decision and Session().journal.fact("stopped") is not True:
        validate_training_metadata(engine.CHECKPOINT_DIR, expected=expected)


if __name__ == "__main__":
    main()
