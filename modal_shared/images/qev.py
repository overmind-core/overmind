"""OneJev image for Base Labs decision checkpoints.

The serve patch is the Groundhog patch: it loads both the Qwen3.5 slot readout
and Gemma 4. Gemma checkpoints store that mask under baseten_modeling_overrides,
so the second patch teaches the readout loader that key.
"""

from __future__ import annotations

import modal

from modal_shared.qev_patches import PATCHES
from modal_shared.stacks import QEV_REV


def _install() -> str:
    steps = [
        "git clone -q https://github.com/OmniJev/OneJev.git /opt/OneJev",
        f"git -C /opt/OneJev checkout -q -f {QEV_REV}",
    ]
    for name in ("baselabs.patch", "gemma_override.patch"):
        encoded = PATCHES[name]
        steps.append(
            "python -c \"import base64,pathlib; pathlib.Path('/tmp/"
            + name
            + "').write_bytes(base64.b64decode('"
            + encoded
            + "'))\""
        )
        steps.append(
            f"git -C /opt/OneJev apply --check /tmp/{name} && git -C /opt/OneJev apply /tmp/{name}"
        )
    steps.append('pip install -q -e "/opt/OneJev[train]"')
    return " && ".join(steps)


def build(
    base: modal.Image,
    *,
    torch: str = "2.10.0",
    vision: str = "0.25.0",
    cuda: str = "cu128",
    host_compiler: bool = False,
) -> modal.Image:
    image = base.pip_install(
        f"torch=={torch}",
        f"torchvision=={vision}",
        index_url=f"https://download.pytorch.org/whl/{cuda}",
    ).pip_install(
        "transformers==5.19.0",
        "peft==0.21.2",
        "accelerate==1.15.0",
        "safetensors==0.8.0",
        "sentencepiece==0.2.3",
        "protobuf==7.36.2",
        "pydantic==2.14.1",
        "fastapi==0.143.1",
        "uvicorn==0.54.0",
        "pillow==11.0.0",
        "pyyaml==6.0.2",
        "pyarrow==26.0.0",
        "einops==0.8.2",
        "numpy==2.4.6",
    )
    if host_compiler:
        image = image.apt_install("build-essential").env(
            {"CC": "gcc", "CXX": "g++", "CUDAHOSTCXX": "g++"}
        )
    return image.pip_install(
        "causal-conv1d==1.7.0",
        "flash-linear-attention==0.5.2",
        extra_options="--no-build-isolation",
    ).run_commands(_install())
