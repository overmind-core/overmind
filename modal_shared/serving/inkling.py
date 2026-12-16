"""Inkling's SGLang image rejects /load_lora_adapter unless the process was started with a key."""

from __future__ import annotations

import json
import os
import secrets
from pathlib import Path

from modal_shared.serving.sglang import build_sglang_args


def admin_key() -> str:
    key = os.environ.get("SGLANG_ADMIN_API_KEY", "").strip()
    if not key:
        key = secrets.token_urlsafe(24)
        os.environ["SGLANG_ADMIN_API_KEY"] = key
    return key


def build_args(**kwargs) -> list[str]:
    rank = kwargs.get("max_lora_rank") or 16
    # This image rejects a max rank that is not a power of two and at least 16.
    if int(rank) < 16:
        kwargs = {**kwargs, "max_lora_rank": 16}
    cmd = build_sglang_args(**kwargs)
    if kwargs.get("enable_lora"):
        cmd += ["--max-loras-per-batch", "1", "--admin-api-key", admin_key()]
    return cmd


def process_env() -> dict[str, str]:
    env = os.environ.copy()
    env["SGLANG_ADMIN_API_KEY"] = admin_key()
    return env


def admin_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {admin_key()}"}


def rewrite_fused_expert_adapter(adapter_dir: Path) -> None:
    """Unsloth saves packed expert LoRA as two flat tensors under ``experts``.

    PEFT nests one wrapper per ``target_parameters`` entry. The first,
    ``gate_up_proj``, is ``experts.base_layer``. The second, ``down_proj``, is
    ``experts``. ``rank_major`` lora_B is ``(out, r*E)``, the inverse of
    ``permute(1, 2, 0)`` on ``(E, out, r)``. SGLang loads the 3D names.
    """
    config_path = adapter_dir / "adapter_config.json"
    weight_path = adapter_dir / "adapter_model.safetensors"
    if not config_path.is_file() or not weight_path.is_file():
        return
    config = json.loads(config_path.read_text())
    fused = config.get("unsloth_fused_expert_lora") or {}
    parameters = config.get("target_parameters") or []
    names = [str(item).rsplit(".", 1)[-1] for item in parameters]
    if fused.get("lora_B_layout") != "rank_major" or names != ["gate_up_proj", "down_proj"]:
        return
    experts = int((fused.get("parameters") or {}).get("gate_up_proj", {}).get("num_experts") or 0)
    rank = int(config.get("r") or 0)
    if experts <= 0 or rank <= 0:
        return
    # The API image does not install torch.
    import torch
    from safetensors import safe_open
    from safetensors.torch import save_file

    renamed: dict[str, torch.Tensor] = {}
    with safe_open(weight_path, framework="pt") as handle:
        for key in handle.keys():  # noqa: SIM118
            tensor = handle.get_tensor(key)
            if ".experts.base_layer." in key:
                key = key.replace(".experts.base_layer.", ".experts.gate_up_proj.")
            elif ".experts.lora_" in key and ".experts.gate_up_proj." not in key:
                key = key.replace(".experts.lora_", ".experts.down_proj.lora_")
            else:
                renamed[key] = tensor
                continue
            if tensor.dim() != 2:
                renamed[key] = tensor
                continue
            if "lora_A" in key:
                tensor = tensor.reshape(experts, rank, -1)
            else:
                out, flat = tensor.shape
                tensor = tensor.reshape(out, rank, experts).permute(2, 0, 1).contiguous()
            renamed[key] = tensor
    save_file(renamed, weight_path)
    config["target_modules"] = ["gate_up_proj", "down_proj"]
    config["target_parameters"] = []
    config_path.write_text(json.dumps(config))
