from __future__ import annotations

import json
from pathlib import Path

import pytest

from modal_shared.modelfam import resolve
from modal_shared.modelfam.registry import all_families
from modal_shared.stacks import (
    GPU_CLASS_MAP,
    GPU_TIER,
    SERVE_CLASS_MAP,
    SERVE_STACKS,
    TRAIN_CANARIES,
    TRAIN_STACKS,
    WORKER_CLS,
    normalize_train_stack,
    train_function_name,
    worker_cls_name,
)

pytestmark = pytest.mark.covers("model-runtime")

_MODELS_JSON = Path(__file__).resolve().parents[1] / "overbae" / "modal" / "models.json"


def test_normalize_train_stack_aliases() -> None:
    assert normalize_train_stack("default") == "u2026_8_18"
    assert normalize_train_stack("gemma4") == "u2026_11_9"
    assert normalize_train_stack("nemotron35") == "u2026_8_tf510"
    assert normalize_train_stack("muse") == "u2026_8_tf515"
    assert normalize_train_stack("gpt_oss") == "u2026_8_gptoss"
    assert normalize_train_stack("u2026_8_tf510") == "u2026_8_tf510"
    assert train_function_name("gemma4") == "sft_u2026_11_9"
    assert train_function_name("nemotron35") == "sft_u2026_8_tf510"


def test_every_family_train_image_is_a_known_stack() -> None:
    for fam in (*all_families(), resolve("totally/unknown-model")):
        assert fam.train_image in TRAIN_STACKS, fam.key
        assert fam.serve_image in SERVE_STACKS, fam.key


def test_qwen35_lora_canary_loads_the_unsloth_checkpoint() -> None:
    lora = [
        c
        for c in TRAIN_CANARIES
        if c.stack == "gdn_2026_12_11" and c.training_type == "Lora" and c.gate == "pr"
    ]
    assert [c.hf_model_id for c in lora] == ["unsloth/Qwen3.5-0.8B"]
    assert resolve("unsloth/Qwen3.5-0.8B").train_image == "gdn_2026_12_11"


def test_canaries_cover_unsloth_stacks() -> None:
    from modal_shared.stacks import TRAIN_STACK_PINS

    covered = {c.stack for c in TRAIN_CANARIES}
    unsloth = {stack for stack, pin in TRAIN_STACK_PINS.items() if "unsloth" in pin}
    missing = unsloth - covered
    assert not missing, f"unsloth stacks with no canary: {missing}"


def test_catalog_engines_are_known_stacks() -> None:
    from modal_shared.images import CATALOG_REMOTE
    from modal_shared.serving.engine import _CATALOG_CANDIDATES

    assert Path(CATALOG_REMOTE) in _CATALOG_CANDIDATES
    data = json.loads(_MODELS_JSON.read_text())
    bad = []
    for entry in data["models"]:
        inference = entry.get("inference") or {}
        for key in ("dedicated_engine", "serverless_engine"):
            engine = inference.get(key)
            if engine and engine not in SERVE_STACKS:
                bad.append((entry["id"], key, engine))
    assert not bad, bad


def test_catalog_unsloth_image_matches_family() -> None:
    data = json.loads(_MODELS_JSON.read_text())
    mismatches = []
    for entry in data["models"]:
        raw = (entry.get("finetuning") or {}).get("unsloth_image")
        if not raw:
            continue
        mid = entry.get("hf_model_id") or entry["id"]
        want = resolve(mid).train_image
        if normalize_train_stack(raw) != want:
            mismatches.append((entry["id"], raw, want))
    assert not mismatches, mismatches


def test_worker_cls_table() -> None:
    assert GPU_CLASS_MAP["L4"] == "L4_vllm"
    assert SERVE_CLASS_MAP[("L4", "sglang")] == "L4_sglang"
    assert SERVE_CLASS_MAP[("L4", "vllm_lfm3")] == "L4_vllm_lfm3"
    assert ("L4", "vllm") not in SERVE_CLASS_MAP
    assert worker_cls_name("H200") == "H200_vllm"
    shared = {gpu for gpu, image in WORKER_CLS if image == "vllm"}
    assert set(GPU_TIER) - shared == {"H100"}
    for gpu, image in WORKER_CLS:
        assert gpu in GPU_TIER
        assert image in SERVE_STACKS


def test_image_tables_match_stack_ids() -> None:
    from modal_shared.images.serve import SERVE_IMAGES
    from modal_shared.images.train import TRAIN_IMAGES

    assert set(TRAIN_IMAGES) == set(TRAIN_STACKS)
    assert set(SERVE_IMAGES) == set(SERVE_STACKS)
