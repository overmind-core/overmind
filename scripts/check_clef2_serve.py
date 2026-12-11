"""Report when SGLang or vLLM can score Cloudflare/clef-2's joint head.

A chat /v1/systemone that reads Qwen4's next token does not count. The head
has to load for Qwen4MoeForConditionalGeneration.
"""

from __future__ import annotations

import json
import urllib.request

SGLANG_CONFIG = (
    "https://raw.githubusercontent.com/sgl-project/sglang/main/"
    "python/sglang/srt/configs/model_config.py"
)
VLLM_REGISTRY = (
    "https://raw.githubusercontent.com/vllm-project/vllm/main/"
    "vllm/model_executor/models/registry.py"
)
QWEN4_ARCH = "Qwen4MoeForConditionalGeneration"


def fetch(url: str) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": "overmind-clef2-watch"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read().decode()


def sglang_loads_joint_head(source: str) -> bool:
    """The loader assigns joint_head_config only inside one architecture check."""
    marker = "self.joint_head_config = load_joint_head_config"
    start = source.rfind("if ", 0, source.find(marker))
    window = source[start : source.find(marker)]
    return QWEN4_ARCH in window or "Qwen4ExpForConditionalGeneration" in window


def vllm_registers_qwen4_joint_head(source: str) -> bool:
    for line in source.splitlines():
        if "JointSchema" not in line:
            continue
        if "Qwen4" in line or "Clef2" in line or "clef_2" in line or "clef2" in line:
            return True
    return False


def main() -> None:
    sglang = fetch(SGLANG_CONFIG)
    vllm = fetch(VLLM_REGISTRY)
    report = {
        "sglang": sglang_loads_joint_head(sglang),
        "vllm": vllm_registers_qwen4_joint_head(vllm),
    }
    report["replace"] = report["sglang"] or report["vllm"]
    print(json.dumps(report))


if __name__ == "__main__":
    main()
