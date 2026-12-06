"""Qwen4 MoE. Attention LoRA only; vision, experts, and the n-gram table stay frozen."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from families import DefaultHooks

_COMPAT = Path("tokenizer-compat") / "chat_template.jinja"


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
        # The reference tokenizer ships no jinja. The compat template is the one
        # with {% generation %} markers, so pretok can mask the assistant span.
        del model, use_lora
        targets = [tokenizer]
        inner = getattr(tokenizer, "tokenizer", None)
        if inner is not None and inner is not tokenizer:
            targets.append(inner)
        if any(getattr(tok, "chat_template", None) for tok in targets):
            return
        root = next(
            (
                Path(name)
                for tok in targets
                if (name := getattr(tok, "name_or_path", "") or "")
                and (Path(name) / _COMPAT).is_file()
            ),
            None,
        )
        if root is None:
            raise RuntimeError("Qwen4 tokenizer-compat/chat_template.jinja is missing")
        text = (root / _COMPAT).read_text(encoding="utf-8")
        for tok in targets:
            tok.chat_template = text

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
