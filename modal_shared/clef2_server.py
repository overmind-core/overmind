"""Serve Cloudflare/clef-2 with the checkpoint's own systemone call.

The pinned Qwen4 SGLang image loads the weights and then rejects /v1/systemone:
the Qwen4 tokenizer does not round-trip the labels that server writes into chat text.
"""

from __future__ import annotations

import argparse
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def _load(model_path: str, adapter_path: str):
    sys.path.insert(0, "/root/sft_assets")
    import torch
    from clef2_release import load_release_model
    from peft import PeftModel
    from safetensors.torch import load_file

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

        def do_POST(self):  # noqa: N802
            if self.path.split("?", 1)[0] != "/v1/systemone":
                self.send_error(404)
                return
            length = int(self.headers.get("content-length", "0"))
            try:
                payload = json.loads(self.rfile.read(length))
                result = systemone(model, processor, payload, max_length=args.max_length)
                raw = json.dumps(result).encode()
                status = 200
            except Exception as exc:
                raw = json.dumps({"error": f"{type(exc).__name__}: {exc}"}).encode()
                status = 400
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, fmt, *log_args):
            return

    ThreadingHTTPServer(("0.0.0.0", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
