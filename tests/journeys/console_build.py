"""Build the Console that the journeys drive. Standard library only: CI runs this file while it
still restores the Python environment."""

from __future__ import annotations

import fcntl
import os
import subprocess
import sys
from pathlib import Path

FRONTEND = Path(__file__).resolve().parents[2] / "frontend"
# Vite inlines VITE_API_BASE_URL; each worker swaps it for its own live API after the build.
API_PLACEHOLDER = "http://journey-api.invalid"


def build_console(shared: Path) -> Path:
    dist = shared / "dist"
    shared.mkdir(parents=True, exist_ok=True)
    with (shared / "build.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not (dist / "index.html").exists():
            env = {
                **os.environ,
                "VITE_API_BASE_URL": API_PLACEHOLDER,
                "VITE_OTEL_RPC_URL": "",
                "VITE_SELF_HOSTED": "true",
                "VITE_CLERK_PUBLISHABLE_KEY": "",
                "VITE_PUBLIC_POSTHOG_KEY": "",
                "VITE_FEATURE_SIGNALS": "true",
            }
            subprocess.run(
                ["bun", "run", "build", "--outDir", str(dist), "--emptyOutDir"],
                cwd=FRONTEND,
                env=env,
                check=True,
                capture_output=True,
                timeout=300,
            )
    return dist


if __name__ == "__main__":
    build_console(Path(sys.argv[1]))
