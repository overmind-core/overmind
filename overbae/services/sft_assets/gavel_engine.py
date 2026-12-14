"""LoRA plus the readout for Gavel Flash (pplx) and Gavel Nano (d3).

Unsloth's Clef loader does not read these heads. Flash stays uniform and Nano
is refused, so this trainer loads the checkpoint's own runtime.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from modal_shared.decision_encoding import question_schema
from modal_shared.decisions import decision_line
from modal_shared.serving.artifacts import atomic_json, read_base_manifest
from modal_shared.training_telemetry import record_stage

TARGETS = (
    "q_proj",
    "k_proj",
    "v_proj",
    "o_proj",
    "gate_proj",
    "up_proj",
    "down_proj",
    "in_proj_qkv",
    "in_proj_a",
    "in_proj_b",
    "in_proj_z",
    "out_proj",
)


def admit_gavel_row(row: dict) -> None:
    decision = decision_line(row)["decision"]
    if "target_probabilities" not in decision:
        raise ValueError("Gavel training requires target_probabilities")


def native_question(decision: dict) -> dict:
    question, _order = question_schema(
        {key: decision[key] for key in ("state", "question", "kind", "options")}
    )
    return question


def prepared_example(row: dict) -> tuple[dict, list[float], float]:
    if "decision" in row:
        decision = decision_line(row)["decision"]
    else:
        decision = {
            "state": row["record"]["state"],
            "question": row["question"],
            "kind": row["kind"],
            "options": row["options"],
            "target_probabilities": row["target_probabilities"],
            **({"weight": row["weight"]} if "weight" in row else {}),
        }
        decision_line({"decision": decision})
    return (
        {
            "state": decision["state"],
            "questions": {"q": native_question(decision)},
        },
        [float(value) for value in decision["target_probabilities"]],
        float(decision.get("weight", 1.0)),
    )


def optimizer_windows(
    row_count: int, *, epochs: int, micro: int, max_steps: int
) -> list[list[int]]:
    """One optimizer step per window. An epoch does not wrap; a step cap may."""
    if row_count < 1:
        raise ValueError("Gavel training data is empty")
    micro = max(1, micro)
    if max_steps > 0:
        indexes = [index % row_count for index in range(max_steps * micro)]
        return [indexes[start : start + micro] for start in range(0, len(indexes), micro)]
    windows: list[list[int]] = []
    for _ in range(max(1, epochs)):
        windows.extend(
            list(range(start, min(start + micro, row_count)))
            for start in range(0, row_count, micro)
        )
    return windows


def runtime_kind(path: Path) -> str:
    if (path / "d3_runtime.py").is_file():
        return "d3"
    if (path / "source" / "src" / "pplx_decider").is_dir():
        return "pplx"
    raise ValueError("Checkpoint is not a Gavel Flash or Nano runtime")


def _rows(path: Path) -> list[tuple[dict, list[float], float]]:
    rows = [
        prepared_example(json.loads(line)) for line in path.read_text().splitlines() if line.strip()
    ]
    if not rows:
        raise ValueError("Gavel training data is empty")
    return rows


def _require_supported_policy() -> None:
    raw = os.environ.get("DECISION_CHECKPOINT_POLICY")
    if raw:
        policy = json.loads(raw)
        if policy.get("selection", "last") != "last":
            raise ValueError("Gavel keeps the final checkpoint")
    monitoring = os.environ.get("TRAINING_MONITORING")
    if monitoring and json.loads(monitoring).get("mode", "off") != "off":
        raise ValueError("Gavel training does not run adaptive monitoring")


def gavel_loss(logits, target):
    import torch

    log_p = torch.log_softmax(logits.float(), dim=-1)
    gold = torch.tensor(target, device=logits.device, dtype=log_p.dtype)
    if gold.shape != log_p.shape:
        raise ValueError("Gavel target does not match the readout")
    smooth = 0.05
    smoothed = (1.0 - smooth) * gold + smooth / gold.numel()
    ce = -(smoothed * log_p).sum()
    brier = (log_p.exp() - gold).square().sum()
    return ce + 0.5 * brier


def _progress(run: Path, step: int, total: int, loss: float, started: float) -> None:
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
        "num_tokens": 0,
        "rows": step,
        "vram_peak_gb": round(torch.cuda.max_memory_allocated() / (1024**3), 2)
        if torch.cuda.is_available()
        else 0,
    }
    print("BT_PROGRESS " + json.dumps(record), flush=True)
    with (run / "metrics.jsonl").open("a") as handle:
        handle.write(json.dumps({"event": "BT_PROGRESS", **record}) + "\n")


def _write_contract(directory: Path) -> None:
    prepared = json.loads(Path("preparation.json").read_text())
    base = read_base_manifest(Path(os.environ["BASE_MODEL_PATH"]))
    atomic_json(
        directory / "decision.json",
        {
            "objective": prepared["objective"],
            "renderer": "gavel",
            "vocab_fingerprint": prepared.get("vocab_fingerprint") or "",
            "training": {
                "base_identity": base["identity"],
                "trainer": "gavel_engine",
                "encoder": runtime_kind(Path(os.environ["BASE_MODEL_PATH"])),
                "model_config": {
                    "MODEL_ID": os.environ.get("MODEL_ID"),
                    "BASE_MODEL_PATH": os.environ.get("BASE_MODEL_PATH"),
                    "UNSLOTH_IMAGE": os.environ.get("UNSLOTH_IMAGE"),
                },
            },
        },
    )


def _attach(module):
    from peft import LoraConfig, get_peft_model

    rank = int(os.environ.get("LORA_R", "16"))
    wrapped = get_peft_model(
        module,
        LoraConfig(
            r=rank,
            lora_alpha=int(os.environ.get("LORA_ALPHA", str(2 * rank))),
            lora_dropout=0.0,
            bias="none",
            target_modules=list(TARGETS),
        ),
    )
    for name, param in wrapped.named_parameters():
        if "visual" in name:
            param.requires_grad_(False)
    trainable = [param for param in wrapped.parameters() if param.requires_grad]
    return wrapped, trainable


def _load(path: Path):
    kind = runtime_kind(path)
    if kind == "d3":
        sys.path.insert(0, str(path))
        from d3_runtime import D3, sdpa_backends

        runtime = D3.from_pretrained(str(path), verify="fast")
        runtime.fast = None
        wrapped, trainable = _attach(runtime.backbone)
        runtime.backbone = wrapped
        import torch

        head = torch.nn.Parameter(runtime.readout.detach().float().clone(), requires_grad=True)

        def forward(request, wrapped=wrapped, head=head):
            prepared = runtime.prepare(request["state"], request["questions"])
            sequence = next(iter(prepared.sequences.values()))
            device = head.device
            ids = torch.tensor(sequence, dtype=torch.long, device=device).unsqueeze(0)
            with sdpa_backends(device):
                hidden = wrapped(
                    input_ids=ids, attention_mask=torch.ones_like(ids), use_cache=False
                ).last_hidden_state[:, -1]
            width = len(next(iter(prepared.questions.values())).keys)
            return (hidden.float() @ head.T)[0, :width]

        return forward, wrapped, head, trainable, 2e-5
    sys.path.insert(0, str(path / "source" / "src"))
    from pplx_decider import Decider

    judge = Decider.from_pretrained(path, device="cuda", locate=False)
    wrapped, trainable = _attach(judge.backbone)
    judge.backbone = wrapped
    judge.readout.weight.requires_grad_(True)

    def forward(request, judge=judge, wrapped=wrapped):
        import torch

        encoded = judge.encoder.plan(
            request, max_length=int(os.environ.get("MAX_LENGTH", "32768"))
        )[0]
        ids = encoded.input_ids.to(judge.readout.weight.device).unsqueeze(0)
        hidden = wrapped(
            input_ids=ids, attention_mask=torch.ones_like(ids), use_cache=False
        ).last_hidden_state
        pos = int(encoded.markers.view(-1)[0])
        return judge.readout(hidden[0, pos])[: int(encoded.counts[0])]

    return forward, wrapped, judge.readout.weight, trainable, 1e-4


def _verify(checkpoint: Path, report_path: Path) -> None:
    import torch

    reference = json.loads((report_path.parent / "gavel-reference.json").read_text())
    forward = _restore(Path(os.environ["BASE_MODEL_PATH"]), checkpoint)
    with torch.inference_mode():
        restored = forward(reference["request"]).detach().float().cpu()
    expected = torch.tensor(reference["logits"])
    error = float((restored - expected).abs().max())
    count = sum(1 for line in Path("data.jsonl").read_text().splitlines() if line.strip())
    atomic_json(
        report_path,
        {
            "decisions": count,
            "max_absolute_error": error,
            "tolerance": 1e-4,
            "weight_reload": "reloaded_forward",
        },
    )


def _restore(base: Path, checkpoint: Path):
    """Load the saved adapter and readout. A fresh LoRA is not this checkpoint."""
    from peft import PeftModel
    from safetensors.torch import load_file

    kind = runtime_kind(base)
    weight = load_file(str(checkpoint / "readout.safetensors"))["weight"]
    if kind == "d3":
        sys.path.insert(0, str(base))
        import torch
        from d3_runtime import D3, sdpa_backends

        runtime = D3.from_pretrained(str(base), verify="fast")
        runtime.fast = None
        runtime.backbone = PeftModel.from_pretrained(runtime.backbone, str(checkpoint))
        runtime.readout = weight.to(device=runtime.readout.device, dtype=runtime.readout.dtype)

        def forward(request, runtime=runtime):
            prepared = runtime.prepare(request["state"], request["questions"])
            sequence = next(iter(prepared.sequences.values()))
            device = runtime.readout.device
            ids = torch.tensor(sequence, dtype=torch.long, device=device).unsqueeze(0)
            with sdpa_backends(device):
                hidden = runtime.backbone(
                    input_ids=ids, attention_mask=torch.ones_like(ids), use_cache=False
                ).last_hidden_state[:, -1]
            width = len(next(iter(prepared.questions.values())).keys)
            return (hidden.float() @ runtime.readout.float().T)[0, :width]

        return forward
    sys.path.insert(0, str(base / "source" / "src"))
    import torch
    from pplx_decider import Decider

    judge = Decider.from_pretrained(base, device="cuda", locate=False)
    judge.backbone = PeftModel.from_pretrained(judge.backbone, str(checkpoint))
    judge.readout.weight.copy_(
        weight.to(device=judge.readout.weight.device, dtype=judge.readout.weight.dtype)
    )

    def forward(request, judge=judge):
        encoded = judge.encoder.plan(
            request, max_length=int(os.environ.get("MAX_LENGTH", "32768"))
        )[0]
        ids = encoded.input_ids.to(judge.readout.weight.device).unsqueeze(0)
        hidden = judge.backbone(
            input_ids=ids, attention_mask=torch.ones_like(ids), use_cache=False
        ).last_hidden_state
        pos = int(encoded.markers.view(-1)[0])
        return judge.readout(hidden[0, pos])[: int(encoded.counts[0])]

    return forward


def _save(directory: Path, wrapped, head) -> None:
    from safetensors.torch import save_file

    directory.mkdir(parents=True, exist_ok=True)
    wrapped.save_pretrained(directory)
    weight = head.detach().float().cpu()
    save_file({"weight": weight}, directory / "readout.safetensors")
    _write_contract(directory)


def main() -> None:
    import torch

    checkpoint = Path(os.environ.get("BT_CHECKPOINT_DIR", "./checkpoints"))
    run = Path(os.environ.get("BT_RUN_DIR", str(checkpoint)))
    run.mkdir(parents=True, exist_ok=True)
    if os.environ.get("DECISION_VERIFY_CHECKPOINT") == "1":
        _verify(checkpoint, run / "decision-reload-verification.json")
        return
    rows = _rows(Path("data.jsonl"))
    _require_supported_policy()
    record_stage(run, "loading_model")
    forward, wrapped, head, trainable, readout_lr = _load(Path(os.environ["BASE_MODEL_PATH"]))
    micro = max(1, int(os.environ.get("PER_DEVICE_BATCH", "1"))) * max(
        1, int(os.environ.get("GRAD_ACCUM", "1"))
    )
    max_steps = int(os.environ.get("MAX_STEPS", "0"))
    epochs = max(1, int(os.environ.get("N_EPOCHS", "1")))
    windows = optimizer_windows(len(rows), epochs=epochs, micro=micro, max_steps=max_steps)
    opt = torch.optim.AdamW(
        [
            {
                "params": trainable,
                "lr": float(os.environ.get("LEARNING_RATE", "1e-4")),
                "weight_decay": 0.01,
            },
            {"params": [head], "lr": readout_lr, "weight_decay": 0.0},
        ]
    )
    wrapped.train()
    started = time.monotonic()
    record_stage(run, "training")
    for step, window in enumerate(windows, start=1):
        opt.zero_grad(set_to_none=True)
        weight_sum = sum(rows[index][2] for index in window)
        total = 0.0
        for index in window:
            request, target, weight = rows[index]
            loss = gavel_loss(forward(request), target) * weight / weight_sum
            loss.backward()
            total += float(loss.detach())
        torch.nn.utils.clip_grad_norm_(trainable + [head], 1.0)
        opt.step()
        _progress(run, step, len(windows), total, started)
    wrapped.eval()
    with torch.inference_mode():
        reference = forward(rows[0][0]).detach().float().cpu().tolist()
    atomic_json(run / "gavel-reference.json", {"request": rows[0][0], "logits": reference})
    _save(checkpoint, wrapped, head)
