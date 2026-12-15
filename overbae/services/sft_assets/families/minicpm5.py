"""MiniCPM5 hooks — TRL chunked CE reads ``num_experts``; this config has ``n_routed_experts``."""

from __future__ import annotations

from typing import Any

from families import DefaultHooks


def _alias_num_experts(cfg: Any) -> None:
    try:
        _ = cfg.num_experts  # transformers PretrainedConfig raises if missing
    except AttributeError:
        routed = int(getattr(cfg, "n_routed_experts", 0) or 0)
        cfg.num_experts = routed


class MiniCPM5Hooks(DefaultHooks):
    def post_load(self, model: Any, tokenizer: Any, *, use_lora: bool) -> None:
        cfg = getattr(model, "config", None)
        if cfg is None:
            return
        _alias_num_experts(cfg)
        text = getattr(cfg, "text_config", None)
        if text is not None and text is not cfg:
            _alias_num_experts(text)
        cfg.output_router_logits = False
        cfg.router_aux_loss_coef = 0.0

    def sft_config_overrides(self, *, use_lora: bool) -> dict[str, Any]:
        # TRL treats a config that defines output_router_logits as MoE and turns
        # the aux loss back on unless this coef is 0. MiniCPM's load-balancing
        # path then reads num_experts, which the config does not declare.
        return {
            "optim": "adamw_8bit",
            "gradient_checkpointing": True,
            "router_aux_loss_coef": 0.0,
        }


hooks = MiniCPM5Hooks()
