import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import requests
from django.db import connection


class ProcessAPI:
    def __init__(self, settings, directory, workers=2):
        # Match the hosted API's two workers without sharing the load generator's interpreter.
        self.workers = workers
        self.log_path = Path(directory) / "api-processes.log"
        self.env = {
            **os.environ,
            "DJANGO_SETTINGS_MODULE": "tests.load.settings",
            "OVERMIND_LOAD_WORKER_DATABASE": connection.settings_dict["NAME"],
            "OVERMIND_LOAD_MEDIA_ROOT": str(settings.MEDIA_ROOT),
            "SANDBOX_URL": settings.SANDBOX_URL,
            "SANDBOX_TOKEN": settings.SANDBOX_TOKEN,
            "DATASET_QUERY_TIMEOUT_SECONDS": str(settings.DATASET_QUERY_TIMEOUT_SECONDS),
            "DATASET_QUERY_MAX_IN_FLIGHT": str(settings.DATASET_QUERY_MAX_IN_FLIGHT),
            "DATASET_QUERY_PROJECT_CONCURRENCY": str(settings.DATASET_QUERY_PROJECT_CONCURRENCY),
        }

    def __enter__(self):
        self.log = self.log_path.open("w")
        # The API inherits a socket this process already listens on, so no other process
        # can take its port between choosing it and binding it.
        with socket.create_server(("127.0.0.1", 0)) as listener:
            self.url = f"http://127.0.0.1:{listener.getsockname()[1]}"
            self.process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "overbae.asgi:application",
                    "--fd",
                    str(listener.fileno()),
                    "--workers",
                    str(self.workers),
                    "--log-level",
                    "warning",
                    "--no-access-log",
                ],
                env=self.env,
                stdout=self.log,
                stderr=subprocess.STDOUT,
                pass_fds=[listener.fileno()],
            )
        deadline = time.monotonic() + 30
        while self.process.poll() is None and time.monotonic() < deadline:
            try:
                if requests.get(self.url + "/health", timeout=1).status_code == 200:
                    return self
            except requests.RequestException:
                pass
            time.sleep(0.1)
        self.__exit__(None, None, None)
        raise AssertionError(f"Separate API did not start: {self.log_path.read_text()[-4000:]}")

    def __exit__(self, *_):
        self.process.terminate()
        try:
            self.process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=5)
        self.log.close()


class ProcessWorker:
    """The real worker in its own processes, with two processes for landings."""

    def __init__(self, settings, directory):
        self.log_path = Path(directory) / "worker.log"
        self.env = {
            **os.environ,
            "DJANGO_SETTINGS_MODULE": "tests.load.settings",
            "OVERMIND_LOAD_WORKER_DATABASE": connection.settings_dict["NAME"],
            "OVERMIND_LOAD_MEDIA_ROOT": str(settings.MEDIA_ROOT),
            "SANDBOX_URL": settings.SANDBOX_URL,
            "SANDBOX_TOKEN": settings.SANDBOX_TOKEN,
            "WORKER_COMPUTE": "interactive,interactive",
            "TMPDIR": str(directory),
        }

    def __enter__(self):
        self.log = self.log_path.open("w")
        self.process = subprocess.Popen(
            [sys.executable, "-m", "overbae.worker"],
            env=self.env,
            stdout=self.log,
            stderr=subprocess.STDOUT,
        )
        return self

    def __exit__(self, *_):
        self.process.terminate()
        try:
            self.process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=5)
        self.log.close()
