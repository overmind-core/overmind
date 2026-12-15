"""Fold one LoRA into base tensors as vLLM reads them.

The delta is applied to each tensor the runai streamer yields. No second
checkpoint is written; another container cannot see this process's memory.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Generator
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import torch

_ENV = "OVERMIND_FOLD_ADAPTER"


def fold_process_env(base: dict | None) -> dict:
    """Env for the vLLM process and the workers it spawns.

    The engine loads weights in a spawned child. A fold installed in the
    launcher does not survive spawn, so the child runs this hook itself.
    """
    env = os.environ.copy() if base is None else dict(base)
    if not env.get(_ENV):
        return env
    hook = Path("/tmp/overmind-fold-hook")
    hook.mkdir(parents=True, exist_ok=True)
    # site.py logs a sitecustomize exception and continues, which would serve the base.
    (hook / "sitecustomize.py").write_text(
        "try:\n"
        "    from modal_shared.serving.merge import install_weight_fold\n"
        "    install_weight_fold()\n"
        "except Exception:\n"
        "    import os\n"
        "    import traceback\n"
        "    traceback.print_exc()\n"
        "    os._exit(1)\n"
    )
    previous = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(hook) if not previous else str(hook) + os.pathsep + previous
    return env


def install_weight_fold(adapter: Path | None = None) -> None:
    path = adapter or os.environ.get(_ENV)
    if not path:
        return
    adapter_dir = Path(path)
    import vllm.model_executor.model_loader.weight_utils as weight_utils

    if getattr(weight_utils, "_overmind_fold", None) == str(adapter_dir):
        return
    scale = _scale(json.loads((adapter_dir / "adapter_config.json").read_text()))
    weights = _load_adapter(adapter_dir / "adapter_model.safetensors")
    consumed: set[str] = set()
    original = weight_utils.runai_safetensors_weights_iterator

    def folded(
        hf_weights_files: list[str],
        use_tqdm_on_load: bool,
        is_distributed: bool = False,
    ) -> Generator[tuple[str, torch.Tensor]]:
        for name, tensor in original(hf_weights_files, use_tqdm_on_load, is_distributed):
            prefix = _pair_prefix(name, weights)
            if prefix is not None:
                delta = weights[f"{prefix}.lora_B.weight"] @ weights[f"{prefix}.lora_A.weight"]
                tensor = tensor + scale * delta.to(device=tensor.device, dtype=tensor.dtype)
                consumed.add(f"{prefix}.lora_A.weight")
                consumed.add(f"{prefix}.lora_B.weight")
            yield name, tensor
        leftover = set(weights) - consumed
        if leftover:
            first = sorted(leftover)[0]
            raise RuntimeError(f"{len(leftover)} adapter keys were not merged; first: {first}")

    weight_utils._overmind_fold = str(adapter_dir)
    weight_utils.runai_safetensors_weights_iterator = folded
    loader = sys.modules.get("vllm.model_executor.model_loader.runai_streamer_loader")
    if loader is not None:
        loader.runai_safetensors_weights_iterator = folded
    print(f"[vLLM] folding {adapter_dir} into weights as they load", flush=True)


def _scale(config: dict) -> float:
    rank = config.get("r")
    alpha = config.get("lora_alpha")
    if not isinstance(rank, int) or rank < 1 or not isinstance(alpha, (int, float)):
        raise ValueError("adapter_config.json needs integer r and lora_alpha")
    divisor = rank**0.5 if config.get("use_rslora") else rank
    return float(alpha) / divisor


def _load_adapter(path: Path) -> dict[str, torch.Tensor]:
    from safetensors import safe_open

    weights: dict[str, torch.Tensor] = {}
    with safe_open(path, framework="torch") as handle:
        for name in handle.keys():  # noqa: SIM118
            key = name.removeprefix("base_model.model.")
            if not (key.endswith(".lora_A.weight") or key.endswith(".lora_B.weight")):
                raise ValueError(f"Unexpected adapter key: {name}")
            weights[key] = handle.get_tensor(name)
    return weights


def _lora_prefix(prefix: str, lora_weights: dict[str, torch.Tensor]) -> str | None:
    if f"{prefix}.lora_A.weight" in lora_weights and f"{prefix}.lora_B.weight" in lora_weights:
        return prefix
    return None


def _pair_prefix(tensor_name: str, lora_weights: dict[str, torch.Tensor]) -> str | None:
    if not tensor_name.endswith(".weight"):
        return None
    prefix = tensor_name.rsplit(".", 1)[0]
    found = _lora_prefix(prefix, lora_weights)
    if found is None and prefix.startswith("language_model.model."):
        rest = prefix[len("language_model.model.") :]
        found = _lora_prefix(f"model.language_model.{rest}", lora_weights)
    elif found is None and prefix.startswith("language_model."):
        rest = prefix[len("language_model.") :]
        found = _lora_prefix(f"model.language_model.{rest}", lora_weights)
    elif found is None and prefix.startswith("model."):
        found = _lora_prefix(prefix.removeprefix("model."), lora_weights)
    elif found is None:
        found = _lora_prefix(f"model.{prefix}", lora_weights)
    if found is not None:
        return found
    if prefix.endswith(".linear"):
        return _lora_prefix(prefix[: -len(".linear")], lora_weights)
    return None


def write_folded_checkpoint(base: Path, adapter: Path, output: Path) -> None:
    """Write a full checkpoint with this adapter folded in.

    SGLang reads safetensors itself, so the vLLM streamer hook cannot fold for it.
    The delta is the same one ``install_weight_fold`` applies.
    """
    import gc
    import shutil

    from safetensors import safe_open
    from safetensors.torch import save_file

    base = base.resolve()
    output = output.resolve()
    if output == base or output.is_relative_to(base):
        raise ValueError(f"refusing to fold onto the base checkpoint: {output}")
    weights = _load_adapter(adapter / "adapter_model.safetensors")
    scale = _scale(json.loads((adapter / "adapter_config.json").read_text()))
    if output.exists():
        shutil.rmtree(output)
    output.mkdir(parents=True)
    for path in base.iterdir():
        if path.suffix == ".safetensors":
            continue
        dest = output / path.name
        if path.is_dir():
            shutil.copytree(path, dest, dirs_exist_ok=True)
        elif path.is_file():
            shutil.copy2(path, dest)
    consumed: set[str] = set()
    shards = sorted(base.glob("*.safetensors"))
    if not shards:
        raise FileNotFoundError(f"No *.safetensors in base checkpoint: {base}")
    for shard in shards:
        tensors: dict[str, torch.Tensor] = {}
        with safe_open(shard, framework="torch") as handle:
            for name in handle.keys():  # noqa: SIM118
                tensor = handle.get_tensor(name)
                prefix = _pair_prefix(name, weights)
                if prefix is not None:
                    delta = weights[f"{prefix}.lora_B.weight"] @ weights[f"{prefix}.lora_A.weight"]
                    tensor = tensor + scale * delta.to(dtype=tensor.dtype)
                    consumed.add(f"{prefix}.lora_A.weight")
                    consumed.add(f"{prefix}.lora_B.weight")
                tensors[name] = tensor
        save_file(tensors, output / shard.name)
        del tensors
        gc.collect()
    leftover = set(weights) - consumed
    if leftover:
        first = sorted(leftover)[0]
        raise RuntimeError(f"{len(leftover)} adapter keys were not merged; first: {first}")
