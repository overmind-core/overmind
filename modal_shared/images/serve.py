"""vLLM serving + gateway images."""

from __future__ import annotations

import modal

from modal_shared.images import attach_modelfam
from modal_shared.images.train import TRAIN_IMAGES
from modal_shared.stacks import (
    SERVE_CLEF2,
    SERVE_GAVEL,
    SERVE_QEV,
    SERVE_SGLANG,
    SERVE_SGLANG_INKLING,
    SERVE_SGLANG_KEV,
    SERVE_SGLANG_QWEN4,
    SERVE_VLLM,
    SERVE_VLLM_LFM3,
    SERVE_VLLM_MINICPM,
    TRAIN_CLEF2,
    TRAIN_DECISION,
    TRAIN_QEV,
)

_SERVE_ENV = {
    # Container-local. Serving resolves every model by path — a merged checkpoint, or an adapter
    # plus its .base_models/ base — so nothing here should reach the hub at all.
    "HF_HOME": "/tmp/hf_cache",
    "HF_XET_HIGH_PERFORMANCE": "1",
    "VLLM_LOG_STATS_INTERVAL": "30",
    # Default off; worker sets "1" for non-prod at runtime.
    "VLLM_SERVER_DEV_MODE": "0",
}


def _from_vllm_openai(tag: str, *extra_pip: str, snapshot: bool = False) -> modal.Image:
    """Official ``vllm/vllm-openai`` image. ENTRYPOINT is ``vllm serve`` — must be
    cleared or Modal never runs the worker. Image has python3 only."""
    return attach_modelfam(
        modal.Image.from_registry(
            f"vllm/vllm-openai:{tag}",
            setup_dockerfile_commands=[
                "RUN ln -sf $(command -v python3) /usr/local/bin/python",
            ],
        )
        .entrypoint([])
        .pip_install(
            "httpx>=0.28.0",
            # Concurrent safetensors reads into GPU; vLLM extra `runai`.
            "runai-model-streamer==0.16.1" if snapshot else "runai-model-streamer>=0.15.7",
            *extra_pip,
        )
        .env(
            {
                **_SERVE_ENV,
                **(
                    dict.fromkeys(
                        ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS"), "8"
                    )
                    if snapshot
                    else {}
                ),
            }
        )
    )


# Modal's host driver is 580 / CUDA 13.0. Shared and dedicated pools use this tag.
# A snapshot captured on 0.30.0 does not restore here; the next boot captures a new one.
_VLLM_TAG = "v0.33.0"
vllm_image = _from_vllm_openai(_VLLM_TAG)
_DEDICATED_VLLM_TAG = _VLLM_TAG
dedicated_vllm_image = _from_vllm_openai(_DEDICATED_VLLM_TAG)
# v0.5.23-cu130 lowered Qwen3.5-4B from 443 to 347 tok/s on H100.
_DEDICATED_SGLANG_TAG = "v0.5.22"
dedicated_sglang_image = attach_modelfam(
    modal.Image.from_registry(
        f"lmsysorg/sglang:{_DEDICATED_SGLANG_TAG}",
        setup_dockerfile_commands=["RUN ln -sf $(command -v python3) /usr/local/bin/python"],
    )
    .entrypoint([])
    .pip_install("runai-model-streamer>=0.15.7")
)
dedicated_sglang_kev_image = attach_modelfam(
    modal.Image.from_registry(
        "lmsysorg/sglang:v0.5.23",
        setup_dockerfile_commands=["RUN ln -sf $(command -v python3) /usr/local/bin/python"],
    )
    .entrypoint([])
    .pip_install("runai-model-streamer==0.16.1")
)
# Inkling2Loop is absent from v0.5.22. This tag is the Thinking Machines image.
dedicated_sglang_inkling_image = attach_modelfam(
    modal.Image.from_registry(
        "lmsysorg/sglang:inkling-2-mini",
        setup_dockerfile_commands=["RUN ln -sf $(command -v python3) /usr/local/bin/python"],
    )
    .entrypoint([])
    .pip_install("runai-model-streamer>=0.15.7")
)
# Digest of lmsysorg/sglang:qwen4. v0.5.22 has no qwen4_moe.
dedicated_sglang_qwen4_image = attach_modelfam(
    modal.Image.from_registry(
        "lmsysorg/sglang@sha256:1a2931d9cb1e2815cc08b05b9c92a83a0e319ccf9519514dc31ccb2affc8165f",
        setup_dockerfile_commands=["RUN ln -sf $(command -v python3) /usr/local/bin/python"],
    ).entrypoint([])
)
# v0.33 has no LFM3. This tag loads the architecture and a conv LoRA.
dedicated_vllm_lfm3_image = _from_vllm_openai("v0.34.0")
# v0.33 has no minicpm5_moe. This tag loaded openbmb/MiniCPM5-15B-A2.5B on an L40S.
dedicated_vllm_minicpm_image = _from_vllm_openai("v0.35.0")

SERVE_IMAGES: dict[str, modal.Image] = {
    SERVE_VLLM: vllm_image,
    SERVE_SGLANG: dedicated_sglang_image,
    SERVE_VLLM_LFM3: dedicated_vllm_lfm3_image,
    SERVE_VLLM_MINICPM: dedicated_vllm_minicpm_image,
    SERVE_SGLANG_KEV: dedicated_sglang_kev_image,
    SERVE_SGLANG_INKLING: dedicated_sglang_inkling_image,
    SERVE_SGLANG_QWEN4: dedicated_sglang_qwen4_image,
    SERVE_QEV: TRAIN_IMAGES[TRAIN_QEV],
    SERVE_CLEF2: TRAIN_IMAGES[TRAIN_CLEF2],
    SERVE_GAVEL: TRAIN_IMAGES[TRAIN_DECISION],
}

# The snapshot reader uses a version-specific pinned-buffer allocation site.
# Keep these images separate from the unchanged full-checkpoint stacks.
LORA_SERVE_IMAGES = {
    SERVE_VLLM: _from_vllm_openai(_VLLM_TAG, snapshot=True),
}

# Needs modal_shared too: modal_vllm_worker.py top-level-imports it regardless
# of which class/function (and thus which image) Modal is reconstructing.
api_server_image = attach_modelfam(
    modal.Image.debian_slim(python_version="3.11").pip_install(
        "fastapi[standard]==0.115.12",
        "uvicorn==0.34.0",
        "httpx==0.28.1",
        "modal>=0.73",
    )
)
