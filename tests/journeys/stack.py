from __future__ import annotations

import socket
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import httpx
import uvicorn
from celery.contrib.testing.worker import start_worker
from celery.signals import before_task_publish, task_postrun
from celery.worker.state import revoked
from django.conf import settings

RUNS = Path(__file__).parent / ".runs" / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


class CollectorEdge:
    def __init__(self, application):
        self.application = application

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if scope["type"] != "http" or not (
            path.startswith("/api.v1.") or path in ("/api/v1/traces", "/v1/traces")
        ):
            return await self.application(scope, receive, send)
        body = bytearray()
        while True:
            message = await receive()
            body.extend(message.get("body", b""))
            if not message.get("more_body"):
                break
        headers = [(key, value) for key, value in scope["headers"] if key != b"host"]
        async with httpx.AsyncClient() as client:
            response = await client.request(
                scope["method"],
                settings.OTEL_URL + path,
                headers=headers,
                content=bytes(body),
                timeout=60,
            )
        await send(
            {
                "type": "http.response.start",
                "status": response.status_code,
                "headers": [
                    (
                        b"content-type",
                        response.headers.get("content-type", "application/json").encode(),
                    )
                ],
            }
        )
        await send({"type": "http.response.body", "body": response.content})


class LiveAPI:
    def __init__(self) -> None:
        from overbae.asgi import application

        self._socket = socket.socket()
        self._socket.bind(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self._socket.getsockname()[1]}"
        self._server = uvicorn.Server(
            uvicorn.Config(
                CollectorEdge(application),
                lifespan="on",
                log_level="warning",
                access_log=False,
                timeout_keep_alive=75,
            )
        )
        self._thread = threading.Thread(
            target=self._server.run, kwargs={"sockets": [self._socket]}, daemon=True
        )

    def start(self) -> LiveAPI:
        self._thread.start()
        deadline = time.monotonic() + 30
        while not self._server.started:
            if not self._thread.is_alive() or time.monotonic() > deadline:
                raise RuntimeError("The live API did not start.")
            time.sleep(0.02)
        return self

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=10)


def worker_queues() -> list[str]:
    routed = {route["queue"] for route in settings.CELERY_TASK_ROUTES.values()}
    return sorted(routed | {settings.CELERY_TASK_DEFAULT_QUEUE})


@dataclass
class TaskLedger:
    published: dict[str, str] = field(default_factory=dict)
    finished: dict[str, str] = field(default_factory=dict)
    scheduled: dict[str, str] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def on_publish(self, headers=None, **_) -> None:
        if not headers:
            return
        task_id = headers["id"]
        with self._lock:
            self.finished.pop(task_id, None)
            if headers.get("eta"):
                self.published.pop(task_id, None)
                self.scheduled[task_id] = headers["task"]
            else:
                self.published[task_id] = headers["task"]

    def on_finish(self, task_id=None, state=None, **_) -> None:
        if state == "RETRY":
            return
        with self._lock:
            self.finished[task_id] = state

    def pending(self) -> dict[str, str]:
        with self._lock:
            return {k: v for k, v in self.published.items() if k not in self.finished}

    def unfinished(self, name_suffix: str) -> bool:
        with self._lock:
            known = {**self.scheduled, **self.published}
            return any(
                task_id not in self.finished and name.endswith(name_suffix)
                for task_id, name in known.items()
            )

    def failed(self) -> dict[str, str]:
        with self._lock:
            known = {**self.scheduled, **self.published}
            return {
                task_id: known.get(task_id, "")
                for task_id, state in self.finished.items()
                if state not in ("SUCCESS", "IGNORED")
            }

    def revoke_scheduled(self) -> None:
        # A countdown task outlives its test and would run against the next test's rows.
        with self._lock:
            waiting = [task_id for task_id in self.scheduled if task_id not in self.finished]
            for task_id in waiting:
                del self.scheduled[task_id]
        revoked.update(waiting)


@contextmanager
def celery_worker():
    from overbae.celery import app

    ledger = TaskLedger()
    before_task_publish.connect(ledger.on_publish, weak=False)
    task_postrun.connect(ledger.on_finish, weak=False)
    try:
        with start_worker(
            app,
            pool="threads",
            concurrency=4,
            queues=worker_queues(),
            perform_ping_check=False,
            shutdown_timeout=30,
        ):
            yield ledger
    finally:
        before_task_publish.disconnect(ledger.on_publish)
        task_postrun.disconnect(ledger.on_finish)


def drain(ledger: TaskLedger, timeout: float = 120) -> None:
    deadline = time.monotonic() + timeout
    while ledger.pending():
        if time.monotonic() > deadline:
            raise TimeoutError(f"Tasks still running after {timeout}s: {ledger.pending()}")
        time.sleep(0.05)


def drain_scoring(ledger: TaskLedger, timeout: float = 120) -> None:
    from overbae.models import Project
    from overbae.services import otel_collector

    def scored():
        for project in Project.objects.all():
            spans = list(otel_collector.iter_spans(project.pk))
            traces = otel_collector.fetch_traces(project.pk, {span.trace_id for span in spans})
            for items in traces.values():
                for span in items:
                    if not (span.eval_attributes or {}).get("metrics"):
                        return False
                    if span.parent_span_id is None and not span.eval_attributes.get("trajectory"):
                        return False
        return True

    settle(ledger, scored, timeout=timeout)


def settle(ledger: TaskLedger, condition, timeout: float = 60):
    """Drain until ``condition()`` holds. A browser action returns before its request
    commits, so the work it publishes may not exist yet when a single drain runs."""
    deadline = time.monotonic() + timeout
    while True:
        drain(ledger, timeout=max(1.0, deadline - time.monotonic()))
        if result := condition():
            return result
        if time.monotonic() > deadline:
            raise TimeoutError(f"{condition.__name__} not met after {timeout}s")
        time.sleep(0.1)
