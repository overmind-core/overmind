"""Ordered family resolver. Replaces sft_assets/catalog.family_key and the
six scattered substring classifiers across training / serving / Django.
"""

from __future__ import annotations

from modal_shared.modelfam.families import (
    ANTARES,
    BASELABS,
    BOLT,
    BOLT_E2B,
    CLEF,
    CLEF2,
    D1,
    D3,
    DEFAULT,
    GAVEL,
    GEMMA4,
    GLM,
    GPT_OSS,
    GRANITE42,
    INKLING,
    KEV,
    LFM2,
    LFM3,
    LLAMA,
    MELLUM,
    MINICPM5,
    MINISTRAL,
    MUSE_GLIMMER,
    MUSE_GLIMMER_15,
    NANBEIGE,
    NEMOTRON,
    NEMOTRON35,
    NORTH,
    OLMO,
    PHI4,
    QWEN,
    QWEN3_CODER,
    QWEN4,
    QWEN35,
    QWEN38,
    QWEN_MM,
    SHARED_PRETOK_HEADERS,
)
from modal_shared.modelfam.spec import FamilySpec

# Order is load-bearing — specific before general (qwen35/coder before qwen_mm before qwen).
_FAMILIES: tuple[FamilySpec, ...] = (
    KEV,
    BASELABS,
    CLEF2,
    CLEF,
    GAVEL,
    D3,
    D1,
    GPT_OSS,
    PHI4,
    GEMMA4,
    MUSE_GLIMMER_15,
    MUSE_GLIMMER,
    LFM3,
    LFM2,
    MINISTRAL,
    GRANITE42,
    MINICPM5,
    NORTH,
    MELLUM,
    ANTARES,
    BOLT_E2B,
    BOLT,
    NEMOTRON35,
    NEMOTRON,
    NANBEIGE,
    LLAMA,
    QWEN38,
    QWEN35,
    QWEN3_CODER,
    QWEN_MM,
    QWEN4,
    QWEN,
    OLMO,
    GLM,
    INKLING,
)

_BY_KEY: dict[str, FamilySpec] = {f.key: f for f in _FAMILIES}
_BY_KEY[DEFAULT.key] = DEFAULT

FAMILY_NOTES: dict[str, str] = {f.key: f.notes for f in _FAMILIES if f.notes}


def resolve(model_id: str) -> FamilySpec:
    """Return the FamilySpec for ``model_id``. Never raises — falls back to DEFAULT."""
    mid = (model_id or "").lower()
    for fam in _FAMILIES:
        if any(p in mid for p in fam.patterns):
            return fam
    return DEFAULT


def serve_image_key(*blobs: str) -> str:
    """Shared-pool image for these ids.

    serverless_engine reads the catalog measurement, then this family's serve image.
    One family can contain both SGLang and vLLM winners, so the catalog wins.
    """
    from modal_shared.serving.engine import serverless_engine

    for blob in blobs:
        if not blob:
            continue
        engine = serverless_engine(blob)
        if engine != "vllm":
            return engine
    return "vllm"


def clamp_training_gpus(model_id: str, gpu_type: str, gpu_count: int) -> tuple[str, int]:
    """Honor FamilySpec.max_train_gpus. Gemma4's balanced device_map crashes."""
    spec = resolve(model_id)
    if spec.train_gpu:
        return spec.train_gpu, spec.max_train_gpus or gpu_count
    if spec.max_train_gpus and gpu_count > spec.max_train_gpus:
        return spec.clamped_train_gpu, spec.max_train_gpus
    return gpu_type, gpu_count


def serve_image_from_checkpoint(
    *,
    model_name: str = "",
    base_model: str = "",
    model_type: str = "",
    architectures: list[str] | tuple[str, ...] | None = None,
) -> str:
    """Resolve serve image for a fine-tune whose served name may not contain the family."""
    return serve_image_key(
        model_name,
        base_model,
        model_type,
        " ".join(architectures or ()),
    )


def family_key(model_id: str) -> str:
    """Backward-compat shim for callers that only need the string key."""
    return resolve(model_id).key


def get(key: str) -> FamilySpec:
    return _BY_KEY.get(key, DEFAULT)


def all_families() -> tuple[FamilySpec, ...]:
    return _FAMILIES


def all_pretok_headers() -> tuple[str, ...]:
    """Union of every family's pretok header patterns + shared fallbacks.

    pretok tries all of these against rendered chat text — order doesn't matter
    for correctness as long as every family header is present.
    """
    seen: set[str] = set()
    out: list[str] = []
    for fam in _FAMILIES:
        for pat in fam.pretok_headers:
            if pat not in seen:
                seen.add(pat)
                out.append(pat)
    for pat in SHARED_PRETOK_HEADERS:
        if pat not in seen:
            seen.add(pat)
            out.append(pat)
    return tuple(out)


def all_force_mask_pairs() -> tuple[tuple[str, str], ...]:
    seen: set[tuple[str, str]] = set()
    out: list[tuple[str, str]] = []
    for fam in _FAMILIES:
        for pair in fam.force_mask_pairs:
            if pair not in seen:
                seen.add(pair)
                out.append(pair)
    return tuple(out)


def needs_trust_remote(model_id: str) -> bool:
    mid = (model_id or "").lower()
    if mid.startswith("nvidia/"):
        return True
    return resolve(model_id).trust_remote_code


def is_llama31_family(model_id: str) -> bool:
    """True for Llama-3.1/3.2/3.3 — the models the tool-track hand-rolled
    renderer was written for."""
    mid = (model_id or "").lower()
    fam = resolve(model_id)
    if fam.key != "llama":
        return False
    return any(p in mid for p in fam.llama31_patterns)


def is_natively_multimodal_blob(*parts: str) -> bool:
    """Match normalized model-id blob against any family's multimodal tokens."""
    blob = " ".join(parts).lower().replace("_", "-").replace(".", "-")
    for fam in _FAMILIES:
        if fam.natively_multimodal and any(tok in blob for tok in fam.multimodal_id_tokens):
            return True
    return False


def fixups_for_model_type(model_type: str) -> tuple[str, ...]:
    """Config-rewrite keys for weight_ops.fix_model_type, keyed by HF model_type.

    weight_ops only sees config.json (no catalog model_id), so this maps the
    serialized model_type string onto the same fixup keys FamilySpec carries.
    """
    mtype = (model_type or "").lower()
    if mtype == "qwen3_5_text":
        return ("nest_qwen3_5_text",)
    if mtype == "lfm2" or mtype.startswith("lfm2"):
        return ("lfm_layer_types",)
    if mtype == "nemotron_h":
        return ("nemotron_h",)
    if mtype == "cohere2_moe":
        return ("cohere_channel_tokens",)
    # Granite/Antares only — do NOT catch-all. gpt_oss (and others) use Hub
    # ``full_attention`` which vLLM/HF validate; rewriting to ``attention``
    # crashes serve (StrictDataclassClassValidationError).
    if "granite" in mtype or mtype.startswith("antares"):
        return ("granite_layer_types",)
    return ()
