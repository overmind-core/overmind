"""Qwen4 MoE. Attention LoRA only; vision, experts, and the n-gram table stay frozen."""

from __future__ import annotations

from typing import Any

from families import DefaultHooks


class Qwen4Hooks(DefaultHooks):
    def env_overrides(self, *, use_lora: bool) -> dict[str, str]:
        return {"UNSLOTH_ENABLE_FLEX_ATTENTION": "0"}

    def fast_model_cls(self, fast_language_model: Any, fast_model: Any | None) -> Any:
        if fast_model is None:
            raise RuntimeError("Qwen4 training requires Unsloth FastModel")
        return fast_model

    def peft_lora_dropout(self, default: float, *, model_id: str) -> float:
        return 0.0

    def post_load(self, model: Any, tokenizer: Any, *, use_lora: bool) -> None:
        # Qwen4VLProcessor renders chat in Python. A Jinja chat_template, including
        # the hub's tokenizer-compat file, makes apply_chat_template raise.
        del model, tokenizer, use_lora

    def peft_kwargs(self) -> dict[str, Any]:
        # SGLang's Qwen4 module list is qkv_proj and o_proj. Split q/k/v do not load.
        return {
            "target_modules": ["o_proj"],
            "finetune_vision_layers": False,
            "finetune_language_layers": True,
            "finetune_attention_modules": True,
            "finetune_mlp_modules": False,
        }


hooks = Qwen4Hooks()
