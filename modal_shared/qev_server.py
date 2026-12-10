"""Serve a Base Labs checkpoint with the patched OneJev text engine.

`qev serve` switches to the multimodal engine whenever config.json has a vision
block. These checkpoints are scored text-only through DecisionEngine.
"""

from __future__ import annotations

import argparse


def _guard(app, api_key: str):
    if not api_key:
        return app
    expected = f"Bearer {api_key}".encode()

    class Guard:
        async def __call__(self, scope, receive, send):
            if scope.get("type") != "http" or scope.get("path") == "/health":
                await app(scope, receive, send)
                return
            headers = {name.lower(): value for name, value in scope.get("headers") or []}
            if headers.get(b"authorization") != expected:
                await send(
                    {
                        "type": "http.response.start",
                        "status": 401,
                        "headers": [(b"content-type", b"text/plain")],
                    }
                )
                await send({"type": "http.response.body", "body": b"unauthorized"})
                return
            await app(scope, receive, send)

    return Guard()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--max-branch-tokens", type=int, required=True)
    parser.add_argument("--max-request-tokens", type=int, required=True)
    # Dedicated appends this so the public tunnel is not open. /health stays
    # open: the worker's readiness loop does not send the key.
    parser.add_argument("--api-key", default="")
    args = parser.parse_args()

    import uvicorn
    from qev.engine import DecisionEngine
    from qev.server import create_app

    engine = DecisionEngine(
        args.model,
        device="cuda:0",
        dtype="bfloat16",
        head_dtype="float32",
        max_branch_tokens=args.max_branch_tokens,
        max_request_tokens=args.max_request_tokens,
    )
    uvicorn.run(
        _guard(create_app(engine, model_name=args.name), args.api_key),
        host="0.0.0.0",
        port=args.port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
