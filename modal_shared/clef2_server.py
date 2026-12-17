"""Serve Cloudflare/clef-2 with the checkpoint's own systemone call.

The pinned Qwen4 SGLang image loads the weights and then rejects /v1/systemone:
the Qwen4 tokenizer does not round-trip the labels that server writes into chat text.
"""

from __future__ import annotations

import argparse
import json
import secrets
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from modal_shared.serving.decision_http import DecisionInputError

# The decision API admits 256 KB of request JSON. systemone_body expands that
# before this port sees it, so the DoS cap sits above the public limit.
MAX_BODY_BYTES = 1_048_576


class RequestTooLargeError(ValueError):
    pass


def content_length(header: str | None) -> int:
    if header is None or not header.isascii() or not header.isdigit():
        raise ValueError("Content-Length must be an integer")
    length = int(header)
    if length > MAX_BODY_BYTES:
        raise RequestTooLargeError("request body exceeds the limit")
    return length


def bearer_ok(header: str | None, api_key: str) -> bool:
    if not api_key:
        return True
    scheme, _, token = (header or "").partition(" ")
    # compare_digest rejects non-ASCII str and would skip the 401.
    return scheme.lower() == "bearer" and secrets.compare_digest(
        token.encode("utf-8"), api_key.encode("utf-8")
    )


def status_for(exc: BaseException) -> tuple[int, str]:
    if isinstance(exc, RequestTooLargeError):
        return 413, str(exc)
    if isinstance(exc, DecisionInputError):
        return 400, str(exc)
    if isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError)):
        return 400, "request body must be JSON"
    return 500, "inference failed"


def local_weights_dir(model_path: str | Path, *, local_files_only: bool) -> Path | None:
    path = Path(model_path)
    if path.is_dir():
        return path
    if local_files_only:
        raise FileNotFoundError(f"Clef-2 weights are not local: {model_path}")
    return None


def _batched_experts_on_b300() -> None:
    # grouped_mm launch-fails on SM103. The same module's batched_mm path runs.
    import torch

    if not torch.cuda.is_available() or torch.cuda.get_device_capability() < (10, 3):
        return
    from transformers.integrations import moe

    batched = moe.batched_mm_experts_forward
    moe.grouped_mm_experts_forward = batched
    mapping = getattr(getattr(moe, "ExpertsInterface", None), "_global_mapping", None)
    if isinstance(mapping, dict):
        mapping["grouped_mm"] = batched
        mapping["auto"] = batched


def _load(model_path: str, adapter_path: str):
    sys.path.insert(0, "/root/sft_assets")
    import torch
    from clef2_release import load_release_model
    from peft import PeftModel
    from safetensors.torch import load_file

    _batched_experts_on_b300()

    model, processor = load_release_model(
        model_path,
        device="cuda",
        offload_ngram_to_cpu=True,
        local_files_only=True,
    )
    if adapter_path:
        adapter = Path(adapter_path)
        text = model.language_model.model.language_model
        model.language_model.model.language_model = PeftModel.from_pretrained(text, adapter)
        head = adapter / "joint_head.safetensors"
        if not head.is_file():
            raise ValueError("Clef-2 adapter is missing joint_head.safetensors")
        model.head.load_state_dict(load_file(head), strict=True)
        model.head.to(device=torch.device("cuda"), dtype=torch.bfloat16)
    model.eval()
    return model, processor


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", required=True)
    parser.add_argument("--adapter", default="")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--max-length", type=int, default=16384)
    # Dedicated launch appends this. Health checks do not send it.
    parser.add_argument("--api-key", default="")
    args = parser.parse_args()
    model, processor = _load(args.model, args.adapter)
    from clef2_release import systemone

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path.split("?", 1)[0] != "/health":
                self.send_error(404)
                return
            body = b"ok"
            self.send_response(200)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, payload: dict) -> None:
            raw = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):  # noqa: N802
            if self.path.split("?", 1)[0] != "/v1/systemone":
                self.send_error(404)
                return
            if not bearer_ok(self.headers.get("authorization"), args.api_key):
                self._json(401, {"error": "unauthorized"})
                return
            try:
                length = content_length(self.headers.get("content-length"))
                payload = json.loads(self.rfile.read(length))
                result = systemone(model, processor, payload, max_length=args.max_length)
            except Exception as exc:
                status, detail = status_for(exc)
                if status == 500:
                    traceback.print_exc()
                self._json(status, {"error": detail})
                return
            self._json(200, result)

        def log_message(self, fmt, *log_args):
            return

    ThreadingHTTPServer(("0.0.0.0", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
