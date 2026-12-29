from __future__ import annotations

import queue
import socket
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx
import uvicorn
from django.conf import settings
from django.db import connection
from django.db.models import Q
from django.utils import timezone
from procrastinate.contrib.django import app
from procrastinate.contrib.django.models import ProcrastinateJob

from overbae import jobs
from overbae.models import TelemetryInbox, TraceWork
from overbae.worker import wait_process

RUNS = Path(__file__).parent / ".runs" / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


QUEUES = [*jobs.WAIT, *jobs.COMPUTE]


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


class Worker:
    """The worker's threads, inside the test process: the fakes a journey installs answer its
    jobs. Compute jobs run on threads too, so that they reach the same fakes."""

    def __init__(self):
        self._stop = queue.SimpleQueue()
        self._thread = threading.Thread(
            target=wait_process,
            args=([(QUEUES, 8)], self._stop.put),
            daemon=True,
        )

    def start(self) -> Worker:
        jobs.POLL_SECONDS.update(dict.fromkeys(QUEUES, 0.2))
        # A journey moves the clock itself: no job starts because time passed.
        app.periodic_registry.periodic_tasks.clear()
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.get()()
        self._thread.join(timeout=30)

    def make_due(self) -> None:
        # Postgres keeps its own clock, so a moved test clock does not reach a job's schedule.
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE procrastinate_jobs SET scheduled_at = NULL"
                " WHERE status = 'todo' AND scheduled_at <= %s",
                [timezone.now()],
            )

    def pending(self) -> list[str]:
        """The jobs that run, or are due."""
        self.make_due()
        waiting = Q(status="doing") | Q(status="todo", scheduled_at=None)
        return list(ProcrastinateJob.objects.filter(waiting).values_list("task_name", flat=True))

    def scheduled(self) -> list[str]:
        waiting = ProcrastinateJob.objects.filter(status="todo", scheduled_at__isnull=False)
        return list(waiting.values_list("task_name", flat=True))

    def failed(self) -> list[str]:
        failed = ProcrastinateJob.objects.filter(status__in=["failed", "aborted"])
        return list(failed.values_list("task_name", flat=True))

    def clear(self) -> None:
        """Drop what still waits: it would run against the next test's rows."""
        deadline = time.monotonic() + 30
        while True:
            with connection.cursor() as cursor:
                cursor.execute("DELETE FROM procrastinate_jobs WHERE status = 'todo'")
            if not (running := self.pending()):
                return
            if time.monotonic() > deadline:
                raise TimeoutError(f"Jobs still running: {running}")
            time.sleep(0.05)


def drain(worker: Worker, timeout: float = 120) -> None:
    """Wait until every job has ended and the collector has stored what it received."""
    received = TelemetryInbox.objects.filter(error="")
    deadline = time.monotonic() + timeout
    while (pending := worker.pending()) or received.exists():
        if time.monotonic() > deadline:
            raise TimeoutError(f"Jobs still running after {timeout}s: {pending or 'the collector'}")
        time.sleep(0.05)


def drain_scoring(worker: Worker, timeout: float = 120) -> None:
    """Wait until every received span and trace has its scores, and skip the pauses: for a trace
    that may grow, and for a judge that did not answer."""
    # Its spans are scored. The trace is looked at again when the root comes, or much later.
    rootless = {"unanswered": {"spans": {}, "trace": None}}

    def scored():
        left = TraceWork.objects.filter(kind=TraceWork.Kind.SCORE).exclude(
            state=rootless, held=False, changed_at=None
        )
        left.filter(held=False).update(due_at=timezone.now())
        return not left.exists()

    settle(worker, scored, timeout=timeout)


def settle(worker: Worker, condition, timeout: float = 60):
    """Drain until ``condition()`` holds. A browser action returns before its request
    commits, so the work it publishes may not exist yet when a single drain runs."""
    deadline = time.monotonic() + timeout
    while True:
        drain(worker, timeout=max(1.0, deadline - time.monotonic()))
        if result := condition():
            return result
        if time.monotonic() > deadline:
            raise TimeoutError(f"{condition.__name__} not met after {timeout}s")
        time.sleep(0.1)
