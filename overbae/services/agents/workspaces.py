import hashlib
import json
import os
from contextlib import suppress
from uuid import uuid4

import modal

from overbae.core.errors import InputValidationError
from workshop_runtime.environment import PYTHON
from workshop_runtime.image import recipe_id

ROOT = "/workspace"
MAX_INPUT = 256 * 1024 * 1024


def environment():
    return os.environ.get("MODAL_ENVIRONMENT", "main")


def require_runtime(saved):
    if saved.get("runtime_recipe") != recipe_id():
        raise InputValidationError("The retained workspace execution runtime is unavailable")


def terminate(sandbox):
    code = sandbox.poll()
    if code is None:
        with suppress(modal.exception.SandboxTimeoutError):
            sandbox.terminate(wait=True)
        code = sandbox.poll()
    return code


def rpc(sandbox, payload=None, *, operation="request"):
    process = sandbox.exec(
        str(PYTHON), "-m", "agent_runtime.session", "--root", ROOT, operation, timeout=60
    )
    data = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else b""
    for offset in range(0, len(data), 1024 * 1024):
        process.stdin.write(data[offset : offset + 1024 * 1024])
        process.stdin.drain()
    process.stdin.write_eof()
    process.stdin.drain()
    output = process.stdout.read()
    error = process.stderr.read()
    if process.wait() != 0:
        raise InputValidationError("Workspace request failed: " + error[-1000:])
    return json.loads(output)


def stage(sandbox, path, data):
    if len(data) > MAX_INPUT:
        raise InputValidationError("Workspace input exceeds the transfer limit")
    digest = hashlib.sha256(data).hexdigest()
    transfer = str(uuid4())
    sandbox.filesystem.write_bytes(data, ROOT + "/.session/transfer-" + transfer)
    result = rpc(
        sandbox,
        {"path": path, "sha256": digest, "bytes": len(data), "transfer": transfer},
        operation="stage",
    )
    return {**result, "path": f"{ROOT}/inputs/{result['path']}"}
