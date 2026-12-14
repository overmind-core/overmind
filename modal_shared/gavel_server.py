"""Serve a Gavel checkpoint. Flash is pplx_decider; Nano is the d3 runtime."""

from __future__ import annotations

import argparse
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def _kind(path: Path) -> str:
    if (path / "d3_runtime.py").is_file():
        return "d3"
    if (path / "source" / "src" / "pplx_decider").is_dir():
        return "pplx"
    raise ValueError("Checkpoint is not a Gavel Flash or Nano runtime")


def _apply_adapter(backbone, readout, adapter: Path):
    from peft import PeftModel
    from safetensors.torch import load_file

    wrapped = PeftModel.from_pretrained(backbone, str(adapter))
    weight = load_file(str(adapter / "readout.safetensors"))["weight"]
    target = readout.weight if hasattr(readout, "weight") else readout
    target.copy_(weight.to(device=target.device, dtype=target.dtype))
    return wrapped


class _Runtime:
    def __init__(self, model: Path, adapter: str, max_length: int) -> None:
        self.max_length = max_length
        self.kind = _kind(model)
        if self.kind == "d3":
            sys.path.insert(0, str(model))
            from d3_runtime import D3

            self.runtime = D3.from_pretrained(str(model), verify="fast")
            self.runtime.fast = None
            if adapter:
                self.runtime.backbone = _apply_adapter(
                    self.runtime.backbone, self.runtime.readout, Path(adapter)
                )
            return
        sys.path.insert(0, str(model / "source" / "src"))
        from pplx_decider import Decider

        self.judge = Decider.from_pretrained(model, device="cuda", locate=False)
        if adapter:
            self.judge.backbone = _apply_adapter(
                self.judge.backbone, self.judge.readout, Path(adapter)
            )

    def answer(self, state: str, questions: dict) -> dict:
        if self.kind == "d3":
            return self.runtime.system_one(state=state, questions=questions)
        return self.judge.decide({"state": state, "questions": questions})


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", required=True)
    parser.add_argument("--adapter", default="")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--max-length", type=int, default=32768)
    args = parser.parse_args()
    runtime = _Runtime(Path(args.model), args.adapter, args.max_length)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path != "/health":
                self.send_error(404)
                return
            body = b'{"status":"ok"}'
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            if self.path != "/v1/systemone":
                self.send_error(404)
                return
            length = int(self.headers.get("content-length") or 0)
            try:
                payload = json.loads(self.rfile.read(length))
                result = runtime.answer(payload["state"], payload["questions"])
            except (KeyError, TypeError, ValueError) as exc:
                message = json.dumps({"error": str(exc)}).encode()
                self.send_response(400)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(message)))
                self.end_headers()
                self.wfile.write(message)
                return
            body = json.dumps(
                {"answers": result["answers"], "usage": result.get("usage") or {}}
            ).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *log_args) -> None:
            sys.stderr.write("%s\n" % (fmt % log_args))

    ThreadingHTTPServer(("0.0.0.0", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
