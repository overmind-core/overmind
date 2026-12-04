"""Qwen4-35B-A3B on Modal dev: context sweep, then base and LoRA completions.

  PYTHONPATH=. uv run modal run --env overmind-dev experiments/qwen4/probe.py

Weights land on the overmind-dev weights volume. The LoRA completion loads that
adapter through the same /load_lora_adapter and lora_path path as the product.
"""

from __future__ import annotations

import json
from pathlib import Path

import modal

from modal_shared.images.serve import dedicated_sglang_qwen4_image
from modal_shared.images.train import TRAIN_IMAGES
from modal_shared.stacks import TRAIN_QWEN4

ENV = "overmind-dev"
REPO = "Qwen/Qwen4-35B-A3B"
BASE = Path("/weights/.base_models/Qwen--Qwen4-35B-A3B")
READY = BASE / ".complete"
ADAPTER = Path("/weights/.adapters/qwen4-35b-a3b-probe")
LENGTHS = (4096, 8192, 16384, 32768, 65536)
# This SGLang build fuses QKV and only accepts qkv_proj and o_proj.
# The Unsloth adapter's split q/k/v projections are not those names. o_proj is.
LORA_TARGETS = "o_proj"
STAGE = Path("/ephemeral/qwen4")

app = modal.App("overmind-qwen4-probe")
weights = modal.Volume.from_name("overmind-weights", environment_name=ENV)
secret = modal.Secret.from_name("overmind-inference", environment_name=ENV)

# Mounts declared on images in other modules are not visible to this app.
# Current huggingface_hub ignores hf_transfer and uses Xet. Xet writes into the
# weights volume stayed near 50 MB/s. Staging onto container disk holds ~140 MB/s,
# then one sequential copy lands on the volume.
fetch_image = (
    modal.Image.debian_slim(python_version="3.11")
    .pip_install("huggingface_hub>=1.0", "hf_xet")
    .env({"HF_XET_HIGH_PERFORMANCE": "1"})
    .add_local_python_source("modal_shared")
)
train_image = TRAIN_IMAGES[TRAIN_QWEN4].add_local_python_source("modal_shared")
serve_image = dedicated_sglang_qwen4_image.add_local_python_source("modal_shared")


def _wait_for(path: Path, *, minutes: int) -> None:
    import time

    deadline = time.monotonic() + minutes * 60
    while time.monotonic() < deadline:
        weights.reload()
        if path.is_file():
            return
        time.sleep(20)
    raise TimeoutError(f"missing {path}")


def _snapshot_ready(base: Path) -> bool:
    index = base / "model.safetensors.index.json"
    if not (base / "config.json").is_file() or not index.is_file():
        return False
    if any(base.rglob("*.incomplete")):
        return False
    try:
        shards = set(json.loads(index.read_text()).get("weight_map", {}).values())
    except (json.JSONDecodeError, OSError):
        return False
    return bool(shards) and all(
        (base / name).is_file() and (base / name).stat().st_size > 0 for name in shards
    )


@app.function(
    image=fetch_image,
    timeout=3 * 60 * 60,
    ephemeral_disk=524288,
    cpu=16,
    memory=65536,
    volumes={"/weights": weights},
    secrets=[secret],
)
def fetch() -> str:
    import shutil
    import subprocess
    import time

    weights.reload()
    if READY.is_file() and _snapshot_ready(BASE):
        return f"exists {BASE}"
    STAGE.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()

    def _report() -> None:
        import threading

        last = 0

        def loop() -> None:
            nonlocal last
            while True:
                time.sleep(20)
                total = sum(p.stat().st_size for p in STAGE.rglob("*") if p.is_file())
                rate = (total - last) / 20 / 1e6
                print(f"stage_gib={total / 1024**3:.2f} rate_mb_s={rate:.0f}", flush=True)
                last = total

        threading.Thread(target=loop, daemon=True).start()

    _report()
    from huggingface_hub import snapshot_download

    snapshot_download(
        REPO,
        local_dir=str(STAGE),
        max_workers=16,
        ignore_patterns=["*.bin", "original/*", "*.pt", "*.gguf"],
    )
    if not _snapshot_ready(STAGE):
        raise RuntimeError(f"incomplete snapshot at {STAGE}")
    downloaded = time.monotonic() - started
    if BASE.exists():
        shutil.rmtree(BASE)
    BASE.parent.mkdir(parents=True, exist_ok=True)
    subprocess.check_call(["cp", "-a", str(STAGE), str(BASE)])
    READY.write_text("ok\n")
    weights.commit()
    gib = sum(p.stat().st_size for p in BASE.rglob("*") if p.is_file()) / (1024**3)
    return f"fetched {BASE} gib={gib:.1f} download_s={downloaded:.0f} total_s={time.monotonic() - started:.0f}"


@app.function(
    image=train_image,
    timeout=6 * 60 * 60,
    ephemeral_disk=524288,
    cpu=8,
    memory=196608,
    volumes={"/weights": weights},
    secrets=[secret],
    gpu="H200",
)
def train(lengths: list[int], fill: bool = False) -> list[dict]:
    import gc
    import os
    import sys

    _wait_for(READY, minutes=180)
    os.environ["UNSLOTH_ENABLE_FLEX_ATTENTION"] = "0"
    os.environ["TRL_SRC"] = "/opt/trl_src"
    os.environ["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"
    sys.path.insert(0, "/root/sft_assets")

    import torch
    from datasets import Dataset
    from families.qwen4 import hooks
    from pretok import pretok_row
    from trl import SFTConfig, SFTTrainer
    from unsloth import FastModel

    results: list[dict] = []
    saved = False
    for length in lengths:
        try:
            model, tokenizer = FastModel.from_pretrained(
                str(BASE),
                max_seq_length=length,
                dtype=None,
                load_in_4bit=False,
                full_finetuning=False,
                trust_remote_code=True,
            )
            hooks.post_load(model, tokenizer, use_lora=True)
            inner = getattr(tokenizer, "tokenizer", tokenizer)
            user = "alpha beta gamma delta. "
            assistant = "The overmind probe token is kestrel-qwen4."
            row = None
            for _ in range(16):
                row = pretok_row(
                    inner,
                    REPO,
                    [
                        {"role": "user", "content": user},
                        {"role": "assistant", "content": assistant},
                    ],
                )
                if not fill or len(row["input_ids"]) >= length:
                    break
                user += user
            ids = row["input_ids"][:length] if fill else row["input_ids"]
            labels = list(row["labels"][:length] if fill else row["labels"])
            if fill and len(ids) < length:
                raise RuntimeError(f"row is {len(ids)} tokens, wanted {length}")
            if fill and not any(label != -100 for label in labels):
                labels[-8:] = ids[-8:]
            steps = 1 if fill else (20 if length == lengths[0] else 1)
            model = FastModel.get_peft_model(
                model,
                r=16,
                lora_alpha=32,
                lora_dropout=0,
                bias="none",
                use_gradient_checkpointing="unsloth",
                random_state=3407,
                **hooks.peft_kwargs(),
            )
            torch.cuda.reset_peak_memory_stats()
            trainer = SFTTrainer(
                model=model,
                processing_class=inner,
                train_dataset=Dataset.from_list([{"input_ids": ids, "labels": labels}]),
                args=SFTConfig(
                    output_dir=f"/tmp/qwen4-{length}",
                    max_steps=steps,
                    per_device_train_batch_size=1,
                    gradient_accumulation_steps=1,
                    learning_rate=2e-4,
                    logging_steps=1,
                    save_strategy="no",
                    bf16=True,
                    report_to="none",
                    max_length=length,
                    dataset_num_proc=1,
                    packing=False,
                ),
            )
            trainer.train()
            loss = next(
                (
                    item.get("loss")
                    for item in reversed(trainer.state.log_history)
                    if "loss" in item
                ),
                None,
            )
            peak = torch.cuda.max_memory_allocated() / (1024**3)
            result = {
                "length": length,
                "ok": loss is not None,
                "loss": loss,
                "peak_gb": round(peak, 2),
                "pretok_path": row["path"],
                "steps": steps,
                "tokens": len(ids),
            }
            if result["ok"] and not saved and not fill:
                ADAPTER.parent.mkdir(parents=True, exist_ok=True)
                model.save_pretrained(str(ADAPTER))
                inner.save_pretrained(str(ADAPTER))
                weights.commit()
                saved = True
                result["adapter"] = str(ADAPTER)
            results.append(result)
        except Exception as exc:
            peak = 0.0
            if torch.cuda.is_available():
                peak = torch.cuda.max_memory_allocated() / (1024**3)
            results.append(
                {
                    "length": length,
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}"[:800],
                    "peak_gb": round(peak, 2),
                }
            )
            break
        finally:
            model = tokenizer = trainer = None
            gc.collect()
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        if not results[-1]["ok"]:
            break
    return results


@app.function(
    image=serve_image,
    timeout=3 * 60 * 60,
    ephemeral_disk=524288,
    cpu=8,
    memory=196608,
    volumes={"/weights": weights},
    gpu="H200",
)
def serve(mode: str) -> dict:
    import time
    import urllib.error
    import urllib.request

    _wait_for(READY, minutes=180)
    if mode == "lora":
        _wait_for(ADAPTER / "adapter_config.json", minutes=180)
    from modal_shared.serving.qwen4 import admin_headers, build_args, process_env
    from modal_shared.serving.sglang import normalize_sglang_adapter, select_sglang_adapter

    port = 8000
    cmd = build_args(
        model_path=str(BASE),
        served_name=REPO,
        port=port,
        enable_lora=mode == "lora",
        max_lora_rank=16,
        lora_target_modules=LORA_TARGETS if mode == "lora" else "",
        tool_call_parser="qwen4",
        reasoning_parser="qwen4",
        max_model_len=8192,
        mtp=(3, 1, 4),
    )
    import subprocess

    log = Path("/tmp/sglang.log").open("w")  # noqa: SIM115 — the server process owns this handle
    proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, env=process_env())
    deadline = time.monotonic() + 90 * 60
    health = f"http://127.0.0.1:{port}/health"
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            log.flush()
            tail = Path("/tmp/sglang.log").read_text(errors="replace")[-1500:]
            return {"mode": mode, "ok": False, "error": f"exited {proc.returncode}", "log": tail}
        try:
            urllib.request.urlopen(health, timeout=5)
            break
        except Exception:
            time.sleep(5)
    else:
        proc.terminate()
        return {"mode": mode, "ok": False, "error": "health timeout"}

    loaded = None
    adapter_dir = ADAPTER
    if mode == "lora":
        import shutil

        adapter_dir = Path("/tmp/probe-adapter")
        if adapter_dir.exists():
            shutil.rmtree(adapter_dir)
        shutil.copytree(ADAPTER, adapter_dir)
        normalize_sglang_adapter(adapter_dir, keep_targets=LORA_TARGETS)
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/load_lora_adapter",
            data=json.dumps({"lora_name": "probe", "lora_path": str(adapter_dir)}).encode(),
            headers={"content-type": "application/json", **admin_headers()},
        )
        try:
            load_resp = urllib.request.urlopen(req, timeout=300)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode(errors="replace")[:500]
            return {"mode": mode, "ok": False, "error": f"load {exc.code}", "body": body}
        with load_resp as resp:
            loaded = {"status": resp.status, "body": resp.read().decode()[:300]}

    prompt = {
        "model": REPO,
        "messages": [{"role": "user", "content": "What is the overmind probe token?"}],
        "max_tokens": 64,
        "temperature": 0.7,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    body = json.dumps(prompt).encode()
    if mode == "lora":
        body = select_sglang_adapter(body, "probe")
    started = time.monotonic()
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/v1/chat/completions",
        data=body,
        headers={"content-type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            payload = json.loads(resp.read().decode())
    except Exception as exc:
        log.flush()
        tail = Path("/tmp/sglang.log").read_text(errors="replace")[-2000:]
        proc.terminate()
        return {
            "mode": mode,
            "ok": False,
            "loaded": loaded,
            "error": repr(exc)[:300],
            "log": tail,
        }
    elapsed = time.monotonic() - started
    message = payload["choices"][0]["message"]
    usage = payload.get("usage") or {}
    out = usage.get("completion_tokens") or 0
    proc.terminate()
    return {
        "mode": mode,
        "ok": True,
        "loaded": loaded,
        "content": message.get("content"),
        "reasoning": message.get("reasoning_content") or message.get("reasoning"),
        "elapsed_s": round(elapsed, 2),
        "completion_tokens": out,
        "tokens_per_s": round(out / elapsed, 2) if elapsed and out else None,
        "lora_requested": mode == "lora",
    }


@app.function(
    image=train_image,
    timeout=30 * 60,
    volumes={"/weights": weights},
    cpu=2,
    memory=8192,
)
def inspect() -> dict:
    import json
    from collections import Counter

    from safetensors import safe_open

    cfg = json.loads((ADAPTER / "adapter_config.json").read_text())
    counts: Counter[str] = Counter()
    with safe_open(str(ADAPTER / "adapter_model.safetensors"), framework="pt") as handle:
        for key in handle:
            shape = tuple(handle.get_slice(key).get_shape())
            leaf = key.split(".lora_")[0].rsplit(".", 1)[-1]
            counts[f"{leaf} {shape}"] += 1
    return {"targets": cfg.get("target_modules"), "tensors": counts.most_common(40)}


@app.local_entrypoint()
def main(only: str = "") -> None:
    out = Path("experiments/qwen4/results.jsonl")
    out.parent.mkdir(parents=True, exist_ok=True)
    if only == "lora":
        result = serve.remote("lora")
        line = json.dumps({"job": "lora", "result": result})
        with out.open("a") as handle:
            handle.write(line + "\n")
        print(line, flush=True)
        return
    if only == "inspect":
        print(json.dumps(inspect.remote()), flush=True)
        return
    if only == "context":
        result = train.remote([131072], True)
        line = json.dumps({"job": "context", "result": result})
        with out.open("a") as handle:
            handle.write(line + "\n")
        print(line, flush=True)
        return
    fetch_call = fetch.spawn()
    print(f"queued fetch={fetch_call.object_id}", flush=True)
    fetch_result = fetch_call.get()
    line = json.dumps({"job": "fetch", "result": fetch_result})
    with out.open("a") as handle:
        handle.write(line + "\n")
    print(line, flush=True)
    lora_call = serve.spawn("lora")
    train_call = train.spawn(list(LENGTHS), True)
    print(f"queued lora={lora_call.object_id} context={train_call.object_id}", flush=True)
    for name, call in (("lora", lora_call), ("context", train_call)):
        try:
            result = call.get()
        except Exception as exc:
            result = {"ok": False, "error": repr(exc)[:800]}
        line = json.dumps({"job": name, "result": result})
        with out.open("a") as handle:
            handle.write(line + "\n")
        print(line, flush=True)
