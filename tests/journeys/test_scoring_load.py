import json
import os
import signal
import subprocess
import sys
import time
import uuid
from contextlib import suppress
from pathlib import Path

import pytest

from overbae.tasks.training_experiments import reconcile

from .conftest import RUNS

pytestmark = [pytest.mark.load, pytest.mark.covers("capacity")]

ROOT = Path(__file__).resolve().parents[2]


def _run(args, env, log_name, timeout):
    # The nested pytest must not inherit this worker's xdist id, or journey_xdist
    # rewrites its broker away from the load databases.
    isolated = {
        key: value
        for key, value in env.items()
        if key not in {"PYTEST_XDIST_WORKER", "PYTEST_XDIST_WORKER_COUNT", "OVERMIND_JOURNEY_XDIST"}
    }
    run_id = uuid.uuid4().hex
    isolated["OVERMIND_LOAD_RUN_ID"] = run_id
    RUNS.mkdir(parents=True, exist_ok=True)
    log_path = RUNS / log_name
    with log_path.open("w") as log:
        process = subprocess.Popen(
            args,
            cwd=ROOT,
            env=isolated,
            stdout=log,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
        try:
            process.wait(timeout=timeout)
        except (subprocess.TimeoutExpired, KeyboardInterrupt) as error:
            cleanup_load_process(process, run_id, error)
            error.add_note(f"Partial load output: {log_path}")
            raise
    text = log_path.read_text()
    if process.returncode != 0:
        failure = AssertionError(failure_output(text))
        cleanup_load_process(process, run_id, failure)
        raise failure
    return text


def cleanup_load_process(process, run_id, failure):
    for signum in (signal.SIGTERM, signal.SIGKILL):
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signum)
        if signum == signal.SIGTERM:
            with suppress(subprocess.TimeoutExpired):
                process.wait(timeout=5)
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired as error:
        failure.add_note(f"Failed to reap load process: {error}")
    for resource in ("container", "network"):
        try:
            found = subprocess.run(
                [
                    "docker",
                    resource,
                    "ls",
                    "-q",
                    "--filter",
                    f"label=overmind.load_run={run_id}",
                    *(["-a"] if resource == "container" else []),
                ],
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            )
            identifiers = found.stdout.split()
            if identifiers:
                subprocess.run(
                    [
                        "docker",
                        resource,
                        "rm",
                        *(["-f"] if resource == "container" else []),
                        *identifiers,
                    ],
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=20,
                )
        except (subprocess.SubprocessError, OSError) as error:
            failure.add_note(f"Load {resource} cleanup: {type(error).__name__}: {str(error)[:500]}")


@pytest.mark.parametrize("ending", ["timeout", "error_exit"])
def test_load_failure_cleans_only_its_processes_and_docker_resources(tmp_path, ending):
    name = f"load-timeout-{uuid.uuid4().hex[:12]}"
    unrelated = f"{name}-unrelated"
    manifest = tmp_path / "started.json"
    script = tmp_path / "hang.py"
    script.write_text(
        """import json, os, signal, subprocess, sys, time
from pathlib import Path
name, manifest, ending = sys.argv[1:]
label = 'overmind.load_run=' + os.environ['OVERMIND_LOAD_RUN_ID']
subprocess.run(['docker', 'network', 'create', '--label', label, name], check=True)
subprocess.run(['docker', 'run', '-d', '--name', name, '--label', label,
    '--network', name, '--entrypoint', 'python', os.environ['SANDBOX_TEST_IMAGE'],
    '-c', 'import time; time.sleep(300)'], check=True)
child = subprocess.Popen([sys.executable, '-c',
    'import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); time.sleep(300)'])
Path(manifest).write_text(json.dumps({'pid': child.pid}))
print('owned resources ready', flush=True)
if ending == 'error_exit':
    raise SystemExit(2)
time.sleep(300)
"""
    )
    subprocess.run(["docker", "network", "create", unrelated], check=True, capture_output=True)
    try:
        with pytest.raises(
            subprocess.TimeoutExpired if ending == "timeout" else AssertionError
        ) as failed:
            _run(
                [sys.executable, str(script), name, str(manifest), ending],
                os.environ,
                f"{name}.log",
                30,
            )
        assert manifest.exists(), (RUNS / f"{name}.log").read_text()
        assert "owned resources ready" in (RUNS / f"{name}.log").read_text()
        if ending == "timeout":
            assert any("Partial load output" in note for note in failed.value.__notes__)
        pid = json.loads(manifest.read_text())["pid"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            state = subprocess.run(
                ["ps", "-o", "stat=", "-p", str(pid)],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if state.returncode == 1 or state.stdout.strip().startswith("Z"):
                break
            time.sleep(0.05)
        else:
            pytest.fail("Timed-out native child survived process-group cleanup")
        for resource in ("container", "network"):
            assert (
                subprocess.run(
                    ["docker", resource, "inspect", name], capture_output=True, timeout=5
                ).returncode
                != 0
            )
        subprocess.run(
            ["docker", "network", "inspect", unrelated], check=True, capture_output=True, timeout=5
        )
    finally:
        failure = sys.exception()
        errors = []
        for command in (
            ["docker", "rm", "-f", name],
            ["docker", "network", "rm", name, unrelated],
        ):
            try:
                subprocess.run(command, capture_output=True, timeout=10)
            except (subprocess.SubprocessError, OSError) as error:
                errors.append(error)
        if errors:
            if failure is None:
                raise ExceptionGroup("Timeout regression cleanup failed", errors)
            for error in errors:
                failure.add_note(f"Regression cleanup: {type(error).__name__}: {str(error)[:500]}")


def nested_load_broker():
    nested = os.environ["TEST_REDIS_URL"].rsplit("/", 1)[0] + "/12"
    assert nested != os.environ["TEST_REDIS_URL"], (
        "Redis database 12 belongs to nested load workers; run the outer journey on database 15"
    )
    return nested


def test_read_load_in_isolated_process(worker):
    env = {
        **os.environ,
        "OVERMIND_LOAD_TEST_DATABASE": f"test_overmind_load_{uuid.uuid4().hex[:8]}",
        "TEST_REDIS_URL": nested_load_broker(),
    }
    # Celery's test-worker teardown sets process-wide stop flags.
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
    task = reconcile.delay()
    deadline = time.monotonic() + 10
    while task.id not in worker.finished and time.monotonic() < deadline:
        time.sleep(0.02)
    assert worker.finished.get(task.id) == "SUCCESS", "load test stopped the main journey worker"


def test_mixed_capacity_and_recovery_in_isolated_process(worker):
    env = {
        **os.environ,
        "OVERMIND_LOAD_TEST_DATABASE": f"test_overmind_capacity_{uuid.uuid4().hex[:8]}",
        "TEST_REDIS_URL": nested_load_broker(),
        "OVERMIND_SOAK_SECONDS": "30",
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
            "tests/load/recovery.py",
            "tests/load/transfers.py",
            "tests/load/landing.py",
            "tests/load/landing_burst.py",
            "tests/load/query_capacity.py",
            "--ds=tests.load.settings",
            "-x",
            "-q",
        ],
        env,
        "mixed-capacity.log",
        420,
    )
    task = reconcile.delay()
    deadline = time.monotonic() + 10
    while task.id not in worker.finished and time.monotonic() < deadline:
        time.sleep(0.02)
    assert worker.finished.get(task.id) == "SUCCESS", "capacity test stopped the journey worker"


def failure_output(text):
    lines = text.splitlines()
    return "\n".join(line for line in lines if not line.startswith('{"levelname":'))[-20000:]
