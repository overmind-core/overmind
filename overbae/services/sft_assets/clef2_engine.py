"""LoRA on Clef-2 attention output projections, plus the joint schema head."""

from __future__ import annotations

import json
import math
import os
import time
from pathlib import Path

from modal_shared.serving.artifacts import atomic_json, digest_file, read_base_manifest
from modal_shared.training_telemetry import record_stage


def _rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def require_distribution_rows(rows: list[dict]) -> None:
    if not rows:
        raise ValueError("Clef-2 training data is empty")
    if any("target_probabilities" not in row for row in rows):
        raise ValueError("Clef-2 training requires target_probabilities on every row")


def require_last_checkpoint() -> None:
    from modal_shared.decision_checkpoint_policy import validate_policy

    policy = validate_policy(
        json.loads(
            os.environ.get("DECISION_CHECKPOINT_POLICY", '{"fractions":[1],"selection":"last"}')
        ),
        has_development=Path("val.jsonl").exists(),
    )
    if policy["selection"] != "last" or policy["fractions"] != [1]:
        raise ValueError("Clef-2 keeps the final checkpoint")


def _batch(row: dict, pad_id: int, device):
    from clef2_release import EncodedQuestion, EncodedRecord, collate_records

    stored = row["record"]
    questions = tuple(
        EncodedQuestion(
            question_id=question["question_id"],
            question_type=int(question["question_type"]),
            question_span=tuple(question["question_span"]),
            option_spans=tuple(tuple(span) for span in question["option_spans"]),
            option_ids=tuple(question["option_ids"]),
        )
        for question in stored["questions"]
    )
    encoded = EncodedRecord(
        input_ids=tuple(row["input_ids"]),
        questions=questions,
        record_id=str(stored.get("record_id") or "row"),
    )
    return collate_records([encoded], pad_id, device)


def _progress(run: Path, step: int, total: int, loss: float, tokens: int, started: float) -> None:
    import torch

    record = {
        "step": step,
        "total_steps": total,
        "epoch": round(step / total, 4),
        "epochs": 1,
        "loss": round(loss, 6),
        "lr": float(os.environ.get("LEARNING_RATE", "1e-4")),
        "elapsed_s": round(time.monotonic() - started, 1),
        "eta_s": 0,
        "step_s": 0,
        "num_tokens": tokens,
        "vram_peak_gb": round(torch.cuda.max_memory_allocated() / (1024**3), 2),
    }
    print("BT_PROGRESS " + json.dumps(record), flush=True)
    with (run / "metrics.jsonl").open("a") as handle:
        handle.write(json.dumps({"event": "BT_PROGRESS", **record}) + "\n")


def _write_contract(directory: Path, tokenizer) -> None:
    prepared = json.loads(Path("preparation.json").read_text())
    base = read_base_manifest(Path(os.environ["BASE_MODEL_PATH"]))
    vocab = (
        digest_file(directory / "tokenizer.json")
        if (directory / "tokenizer.json").is_file()
        else ""
    )
    atomic_json(
        directory / "decision.json",
        {
            "objective": prepared["objective"],
            "renderer": "clef2",
            "vocab_fingerprint": prepared.get("vocab_fingerprint") or vocab,
            "training": {
                "base_identity": base["identity"],
                "trainer": "clef2_engine",
                "encoder": "clef2",
                "model_config": {
                    "MODEL_ID": os.environ.get("MODEL_ID"),
                    "BASE_MODEL_PATH": os.environ.get("BASE_MODEL_PATH"),
                    "UNSLOTH_IMAGE": os.environ.get("UNSLOTH_IMAGE"),
                },
            },
        },
    )
    del tokenizer


def _save_tokenizer(tokenizer, directory: Path) -> None:
    tokenizer.save_pretrained(directory)
    if not (directory / "tokenizer.json").is_file():
        atomic_json(directory / "tokenizer.json", tokenizer.get_vocab())


def _verify(checkpoint: Path, report_path: Path) -> None:
    import torch
    from clef2_release import JointSchemaHead
    from safetensors.torch import load_file

    saved = load_file(checkpoint / "joint_head.safetensors")
    config = json.loads(
        (Path(os.environ["BASE_MODEL_PATH"]) / "joint_head_config.json").read_text()
    )
    head = JointSchemaHead(**config)
    head.load_state_dict(saved, strict=True)
    error = 0.0
    for key, tensor in saved.items():
        restored = head.state_dict()[key].detach().cpu().to(dtype=tensor.dtype)
        if tensor.shape != restored.shape or not torch.equal(tensor, restored):
            raise ValueError("Reloaded Clef-2 head does not match the saved checkpoint")
        error = max(error, (tensor.float() - restored.float()).abs().max().item())
    count = sum(1 for line in Path("data.jsonl").read_text().splitlines() if line.strip())
    atomic_json(
        report_path,
        {
            "decisions": count,
            "max_absolute_error": error,
            "tolerance": 1e-6,
            "weight_reload": "exact",
        },
    )


def main() -> None:
    checkpoint = Path(os.environ.get("BT_CHECKPOINT_DIR", "./checkpoints"))
    run = (
        Path(os.environ["BT_RUN_DIR"])
        if os.environ.get("BT_RUN_DIR")
        else checkpoint.parent / (checkpoint.name + "-run")
    )
    run.mkdir(parents=True, exist_ok=True)
    if os.environ.get("DECISION_VERIFY_CHECKPOINT") == "1":
        _verify(checkpoint, run / "decision-reload-verification.json")
        return
    rows = _rows(Path("data.jsonl"))
    require_distribution_rows(rows)
    require_last_checkpoint()
    record_stage(run, "loading_model")
    import torch
    from clef2_release import load_release_model
    from peft import LoraConfig, get_peft_model

    source = os.environ["BASE_MODEL_PATH"]
    model, processor = load_release_model(
        source,
        device="cuda",
        offload_ngram_to_cpu=True,
        local_files_only=True,
    )
    torch.manual_seed(int(os.environ.get("SEED", "42")))
    text = model.language_model.model.language_model
    wrapped = get_peft_model(
        text,
        LoraConfig(
            r=int(os.environ.get("LORA_R", "8")),
            lora_alpha=int(os.environ.get("LORA_ALPHA", "16")),
            lora_dropout=0.0,
            bias="none",
            target_modules=["o_proj"],
        ),
    )
    model.language_model.model.language_model = wrapped
    # Autocast runs the head in bfloat16. Adam has to see float32 or small steps round away.
    model.head.float()
    model.head.requires_grad_(True)
    if hasattr(wrapped, "gradient_checkpointing_enable"):
        wrapped.gradient_checkpointing_enable(
            gradient_checkpointing_kwargs={"use_reentrant": False}
        )
    wrapped.train()
    model.head.train()
    tokenizer = processor.tokenizer
    max_steps = int(os.environ.get("MAX_STEPS") or 0)
    epochs = int(os.environ.get("N_EPOCHS") or 1)
    total = max_steps if max_steps > 0 else max(1, epochs * len(rows))
    accum = max(1, int(os.environ.get("GRAD_ACCUM", "1")))
    params = [p for p in model.parameters() if p.requires_grad]
    optimizer = torch.optim.AdamW(params, lr=float(os.environ.get("LEARNING_RATE", "1e-4")))
    device = next(model.head.parameters()).device
    seen = 0
    started = time.monotonic()
    record_stage(run, "training", completed=0, total=total, unit="steps")
    for step in range(1, total + 1):
        optimizer.zero_grad(set_to_none=True)
        loss_value = 0.0
        for micro in range(accum):
            row = rows[((step - 1) * accum + micro) % len(rows)]
            weight = float(row.get("weight", 1.0))
            if not math.isfinite(weight) or weight <= 0:
                raise ValueError("Clef-2 row weight must be positive")
            batch = _batch(row, tokenizer.pad_token_id, device)
            order = row["option_order"]
            target = [float(row["target_probabilities"][index]) for index in order]
            logits = model(batch)[0][0].float()
            if logits.shape[0] != len(target):
                raise ValueError("Clef-2 logit width differs from the prepared options")
            aligned = torch.tensor(target, device=logits.device)
            loss = -(aligned * logits.log_softmax(-1)).sum() * weight / accum
            loss.backward()
            loss_value += float(loss.detach())
            seen += len(row["input_ids"])
        optimizer.step()
        _progress(run, step, total, loss_value, seen, started)
    record_stage(run, "saving_checkpoint")
    if checkpoint.exists():
        import shutil

        shutil.rmtree(checkpoint)
    checkpoint.mkdir(parents=True, exist_ok=True)
    wrapped.save_pretrained(checkpoint)
    adapter_config = json.loads((checkpoint / "adapter_config.json").read_text())
    adapter_config["base_model_name_or_path"] = os.environ["MODEL_ID"]
    (checkpoint / "adapter_config.json").write_text(json.dumps(adapter_config))
    from safetensors.torch import save_file

    save_file(
        {
            key: value.detach().to(dtype=torch.bfloat16).cpu()
            for key, value in model.head.state_dict().items()
        },
        checkpoint / "joint_head.safetensors",
    )
    _save_tokenizer(tokenizer, checkpoint)
    _write_contract(checkpoint, tokenizer)
