import hashlib
import json
from pathlib import Path

import modal

from overbae.core.errors import InputValidationError
from workshop_runtime.environment import FILES, PYTHON

SOURCE = Path(__file__).resolve().parents[1]
DOCKERFILE = SOURCE / "docker/workshop/Dockerfile"


def image():
    return modal.Image.from_dockerfile(DOCKERFILE, context_dir=SOURCE)


def recipe_id():
    # A sandbox reuse key, not a claim about the provider's installed interpreter.
    digest = hashlib.sha256()
    for name in (
        *FILES,
        "docker/workshop/Dockerfile",
        "docker/workshop/build.sh",
        "docker/workshop/requirements.txt",
        "docker/workshop/requirements.lock",
    ):
        digest.update(name.encode() + b"\0" + (SOURCE / name).read_bytes() + b"\0")
    return digest.hexdigest()[:12]


def inspect_runtime(sandbox):
    process = sandbox.exec(str(PYTHON), "-m", "workshop_runtime.environment", timeout=60)
    output = process.stdout.read()
    if process.wait() != 0:
        raise InputValidationError("The workspace execution runtime failed verification")
    try:
        report = json.loads(output)
    except (TypeError, ValueError) as exc:
        raise InputValidationError("The workspace execution runtime receipt is invalid") from exc
    if not report.get("ready") or not report.get("identity"):
        raise InputValidationError("The workspace execution runtime differs from its manifest")
    return report["identity"]
