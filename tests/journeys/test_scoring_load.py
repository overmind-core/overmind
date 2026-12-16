import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from .conftest import RUNS

pytestmark = [pytest.mark.load, pytest.mark.covers("capacity")]

ROOT = Path(__file__).resolve().parents[2]


def _run(args, env, log_name, timeout):
    # The nested pytest must not inherit this worker's xdist id, or it would take the
    # journeys' Redis database in place of its own.
    isolated = {
        key: value
        for key, value in env.items()
        if key not in {"PYTEST_XDIST_WORKER", "PYTEST_XDIST_WORKER_COUNT", "OVERMIND_JOURNEY_XDIST"}
    }
    RUNS.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        args,
        cwd=ROOT,
        env=isolated,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    text = result.stdout + result.stderr
    (RUNS / log_name).write_text(text)
    assert result.returncode == 0, failure_output(text)
    return text


def test_read_load_in_isolated_process():
    env = {
        **os.environ,
        "OVERMIND_LOAD_TEST_DATABASE": f"test_overmind_load_{uuid.uuid4().hex[:8]}",
        "TEST_REDIS_URL": os.environ["TEST_REDIS_URL"].rsplit("/", 1)[0] + "/12",
    }
    text = _run(
        [sys.executable, "-m", "pytest", "tests/load/reads.py", "--ds=tests.load.settings", "-q"],
        env,
        "read-load.log",
        240,
    )
    for line in text.splitlines():
        line = line.lstrip(".")
        if line.startswith(("LATENCY_REPORT=", "READ_LOAD_REPORT=")):
            print(line)


def test_mixed_capacity_in_isolated_process():
    env = {
        **os.environ,
        "OVERMIND_LOAD_TEST_DATABASE": f"test_overmind_capacity_{uuid.uuid4().hex[:8]}",
        "TEST_REDIS_URL": os.environ["TEST_REDIS_URL"].rsplit("/", 1)[0] + "/12",
        "OVERMIND_SOAK_SECONDS": "60",
        "OVERMIND_SOAK_CLIENTS": "8",
        "OVERMIND_SOAK_ROWS": "8192",
        "OVERMIND_SOAK_REPORT": str(RUNS / "mixed-capacity.json"),
    }
    _run(
        [
            sys.executable,
            "-m",
            "pytest",
            "tests/load/mixed.py",
            "tests/load/isolation.py",
            "tests/load/transfers.py",
            "tests/load/landing.py",
            "tests/load/landing_burst.py",
            "tests/load/query_capacity.py",
            "--ds=tests.load.settings",
            "-q",
        ],
        env,
        "mixed-capacity.log",
        420,
    )


def failure_output(text):
    lines = text.splitlines()
    return "\n".join(line for line in lines if not line.startswith('{"levelname":'))[-20000:]
