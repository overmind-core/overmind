"""Inkling 2 LoRA keeps the released NVFP4 / MXFP8 expert stacks packed."""

from __future__ import annotations

from families import DefaultHooks


class InklingHooks(DefaultHooks):
    def env_overrides(self, *, use_lora: bool) -> dict[str, str]:
        if not use_lora:
            return {}
        return {"UNSLOTH_INKLING2_PACKED_EXPERTS": "1"}


hooks = InklingHooks()
