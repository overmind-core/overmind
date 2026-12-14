"""Serve a Gavel checkpoint. Flash is pplx_decider; Nano is the d3 runtime."""

from __future__ import annotations

import argparse
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from modal_shared.clef2_server import RequestTooLargeError, bearer_ok, content_length


def _kind(path: Path) -> str:
    if (path / "d3_runtime.py").is_file():
        return "d3"
    if (path / "source" / "src" / "pplx_decider").is_dir():
        return "pplx"
    raise ValueError("Checkpoint is not a Gavel Flash or Nano runtime")


def _apply_adapter(backbone, readout, adapter: Path):
    # The serving image has peft. The API test process imports this module and does not.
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

            self.runtime = D3.from_pretrained(str(model), verify="fast", max_length=max_length)
            self.runtime.fast = None
            if adapter:
                self.runtime.backbone = _apply_adapter(
                    self.runtime.backbone, self.runtime.readout, Path(adapter)
                )
            return
        sys.path.insert(0, str(model / "source" / "src"))
        from pplx_decider import Decider

        self.judge = Decider.from_pretrained(
            model, device="cuda", locate=False, max_length=max_length
        )
        if adapter:
            self.judge.backbone = _apply_adapter(
                self.judge.backbone, self.judge.readout, Path(adapter)
            )

    def answer(self, state: str, questions: dict) -> dict:
        if self.kind == "d3":
            return self.runtime.system_one(state=state, questions=questions)
        return self.judge.decide({"state": state, "questions": questions})


def argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", required=True)
    parser.add_argument("--adapter", default="")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--max-length", type=int, default=32768)
    # Dedicated launch appends this. Health checks do not send it.
    parser.add_argument("--api-key", default="")
    return parser


def main() -> None:
    args = argument_parser().parse_args()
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

        def _json(self, status: int, payload: dict) -> None:
            raw = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:
            if self.path.split("?", 1)[0] != "/v1/systemone":
                self.send_error(404)
                return
            if not bearer_ok(self.headers.get("authorization"), args.api_key):
                self._json(401, {"error": "unauthorized"})
                return
            try:
                length = content_length(self.headers.get("content-length"))
                payload = json.loads(self.rfile.read(length))
                result = runtime.answer(payload["state"], payload["questions"])
            except RequestTooLargeError as exc:
                self._json(413, {"error": str(exc)})
                return
            except (KeyError, TypeError, ValueError) as exc:
                self._json(400, {"error": str(exc)})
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
