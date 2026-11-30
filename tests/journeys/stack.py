from __future__ import annotations

import asyncio
import faulthandler
import json
import os
import socket
import subprocess
import sys
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import uvicorn
from celery.contrib.testing.worker import start_worker
from celery.signals import before_task_publish, task_postrun
from celery.worker.state import revoked
from django.conf import settings
from django.db import connection
from temporalio.api.enums.v1 import EventType

from agent_runtime.research_workflow import TASK_QUEUE, ResearchAgentWorkflow, workflow_id
from overbae.celery import app
from overbae.models import ResearchAction
from overbae.services import research_orchestration, research_questions, research_sdk
from tests.load.processes import ProcessWorker

RUNS = Path(__file__).parent / ".runs" / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


class LiveAPI:
    def __init__(self) -> None:
        from overbae.asgi import application

        self._socket = socket.socket()
        self._socket.bind(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self._socket.getsockname()[1]}"
        self._server = uvicorn.Server(
            uvicorn.Config(
                application,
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
    queues: frozenset[str] | None = None
    published: dict[str, str] = field(default_factory=dict)
    finished: dict[str, str] = field(default_factory=dict)
    scheduled: dict[str, str] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def on_publish(self, headers=None, routing_key=None, **_) -> None:
        if not headers or self.queues is not None and routing_key not in self.queues:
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

    queues = worker_queues()
    ledger = TaskLedger(queues=frozenset(queues))
    before_task_publish.connect(ledger.on_publish, weak=False)
    task_postrun.connect(ledger.on_finish, weak=False)
    try:
        with start_worker(
            app,
            pool="threads",
            concurrency=4,
            queues=queues,
            perform_ping_check=False,
            shutdown_timeout=30,
        ):
            try:
                yield ledger
            finally:
                RUNS.mkdir(parents=True, exist_ok=True)
                with (RUNS / "worker-before-shutdown.log").open("w") as log:
                    log.write(f"Pending: {ledger.pending()}\nScheduled: {ledger.scheduled}\n")
                    log.flush()
                    faulthandler.dump_traceback(file=log, all_threads=True)
    except RuntimeError:
        RUNS.mkdir(parents=True, exist_ok=True)
        with (RUNS / "worker-shutdown-failure.log").open("w") as log:
            log.write(f"Pending: {ledger.pending()}\nScheduled: {ledger.scheduled}\n")
            log.flush()
            faulthandler.dump_traceback(file=log, all_threads=True)
        raise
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
    """Drain, then run scoring admission while live scoring work waits. A dispatch that
    finds another one admitting admits nothing and leaves the work to the periodic tick,
    which no beat runs in journeys."""
    from overbae.celery import app
    from overbae.models import LiveScoringWork

    drain(ledger, timeout)
    for _ in range(10):
        if not LiveScoringWork.objects.filter(state="waiting").exists():
            return
        app.send_task("overbae.tasks.innermind.dispatch_live_scoring")
        drain(ledger, timeout)
    raise TimeoutError("Live scoring work still waits after 10 admissions")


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


@contextmanager
def recovery_worker(settings, directory, provider_url):
    queue = f"recovery-{uuid.uuid4().hex}"
    previous = app.conf.task_routes
    previous_database = os.environ.get("OVERMIND_LOAD_TEST_DATABASE")
    os.environ["OVERMIND_LOAD_TEST_DATABASE"] = connection.settings_dict["NAME"]
    app.conf.CELERY_TASK_ROUTES = {name: {"queue": queue} for name in previous}
    app.amqp.flush_routes()
    app.amqp.router = app.amqp.Router()
    worker = ProcessWorker(settings, directory, queue=queue, concurrency=1, startup_timeout=60)
    worker.queue = queue
    worker.env.update(
        OVERMIND_TEST_PROVIDER_URL=provider_url,
        OVERMIND_TEST_RECOVERY_ROUTES=json.dumps({"*": {"queue": queue}}),
        OVERMIND_TEST_RECOVERY_DEFAULT_QUEUE=queue,
    )
    marker = worker.command.index("-m")
    worker.command[marker : marker + 4] = ["-m", "tests.fakes.process_worker"]
    if worker.container:
        image = worker.command.index(worker.image)
        worker.command[image:image] = [
            "-e",
            "OVERMIND_TEST_PROVIDER_URL="
            + provider_url.replace("127.0.0.1", "host.docker.internal"),
            "-e",
            "OVERMIND_TEST_RECOVERY_ROUTES=" + json.dumps({"*": {"queue": queue}}),
            "-e",
            "OVERMIND_TEST_RECOVERY_DEFAULT_QUEUE=" + queue,
        ]
    try:
        with worker:
            yield worker
    finally:
        app.conf.CELERY_TASK_ROUTES = previous
        app.amqp.flush_routes()
        app.amqp.router = app.amqp.Router()
        if previous_database is None:
            os.environ.pop("OVERMIND_LOAD_TEST_DATABASE", None)
        else:
            os.environ["OVERMIND_LOAD_TEST_DATABASE"] = previous_database


class ResearchProcess:
    def __init__(self, directory, *, provider_url, temporal_address, namespace):
        self.log_path = Path(directory) / f"research-{uuid.uuid4().hex}.log"
        database = connection.settings_dict["NAME"]
        self.env = {
            **os.environ,
            "DJANGO_SETTINGS_MODULE": "tests.load.settings",
            "OVERMIND_LOAD_TEST_DATABASE": database,
            "OVERMIND_LOAD_WORKER_DATABASE": database,
            "OVERMIND_LOAD_MEDIA_ROOT": str(settings.MEDIA_ROOT),
            "MEDIA_ROOT": str(settings.MEDIA_ROOT),
            "TEST_POSTGRES_HOST": str(connection.settings_dict["HOST"]),
            "TEST_POSTGRES_PORT": str(connection.settings_dict["PORT"]),
            "OVERMIND_TEST_HTTP_PROXY": provider_url,
            "TEMPORAL_ADDRESS": temporal_address,
            "TEMPORAL_NAMESPACE": namespace,
            "PYTHONUNBUFFERED": "1",
        }
        self.process = None

    def __enter__(self):
        self.log = self.log_path.open("w")
        self.process = subprocess.Popen(
            [sys.executable, "-m", "django", "research_agent_worker"],
            env=self.env,
            stdout=self.log,
            stderr=subprocess.STDOUT,
        )
        return self

    def kill(self):
        if self.process is not None and self.process.poll() is None:
            self.process.kill()
            self.process.wait(timeout=10)

    def __exit__(self, *_):
        self.kill()
        self.log.close()


@contextmanager
def independent_campaign_workers(settings, directory, provider_url):
    prefix = "independent-" + uuid.uuid4().hex
    names = {route["queue"] for route in settings.CELERY_TASK_ROUTES.values()}
    names.add(settings.CELERY_TASK_DEFAULT_QUEUE)
    queues = {name: f"{prefix}-{name}" for name in names}
    routes = {
        name: {**route, "queue": queues[route["queue"]]}
        for name, route in settings.CELERY_TASK_ROUTES.items()
    }
    original_routes, original_default = app.conf.task_routes, app.conf.task_default_queue
    previous_database = os.environ.get("OVERMIND_LOAD_TEST_DATABASE")
    os.environ["OVERMIND_LOAD_TEST_DATABASE"] = connection.settings_dict["NAME"]
    app.conf.CELERY_TASK_ROUTES = routes
    app.conf.CELERY_TASK_DEFAULT_QUEUE = queues[settings.CELERY_TASK_DEFAULT_QUEUE]
    app.amqp.flush_routes()
    app.amqp.router = app.amqp.Router()
    workers = {}
    try:
        with ExitStack() as stack:
            for role in ("interactive", "io"):
                process = ProcessWorker(
                    settings, directory, queue=queues[role], concurrency=1, startup_timeout=60
                )
                process.queue = queues[role]
                values = {
                    "OVERMIND_TEST_PROVIDER_URL": provider_url,
                    "OVERMIND_TEST_RECOVERY_ROUTES": json.dumps(routes),
                    "OVERMIND_TEST_RECOVERY_DEFAULT_QUEUE": queues[
                        settings.CELERY_TASK_DEFAULT_QUEUE
                    ],
                }
                process.env.update(values)
                marker = process.command.index("-m")
                process.command[marker : marker + 4] = ["-m", "tests.fakes.process_worker"]
                if process.container:
                    image = process.command.index(process.image)
                    arguments = []
                    for name, value in values.items():
                        if name == "OVERMIND_TEST_PROVIDER_URL":
                            value = value.replace("127.0.0.1", "host.docker.internal")
                        arguments.extend(["-e", f"{name}={value}"])
                    process.command[image:image] = arguments
                workers[role] = stack.enter_context(process)
            yield workers, queues
    finally:
        app.conf.CELERY_TASK_ROUTES, app.conf.CELERY_TASK_DEFAULT_QUEUE = (
            original_routes,
            original_default,
        )
        app.amqp.flush_routes()
        app.amqp.router = app.amqp.Router()
        if previous_database is None:
            os.environ.pop("OVERMIND_LOAD_TEST_DATABASE", None)
        else:
            os.environ["OVERMIND_LOAD_TEST_DATABASE"] = previous_database


async def restart_waiting_question(env, provider_url, tmp_path, human, lead, question):
    def waiting_session():
        lead.refresh_from_db()
        assert research_sdk.waiting(lead)
        assert not lead.checkpoint_manifest.get("launch")
        return lead.execution_epoch

    epoch = await asyncio.to_thread(research_orchestration.in_thread, waiting_session)
    options = {
        "provider_url": provider_url,
        "temporal_address": env.client.service_client.config.target_host,
        "namespace": env.client.namespace,
    }
    with ResearchProcess(tmp_path, **options) as first:
        handle = await env.client.start_workflow(
            ResearchAgentWorkflow.run, str(lead.pk), id=workflow_id(lead.pk), task_queue=TASK_QUEUE
        )

        async def timer():
            while True:
                events = (await handle.fetch_history()).events
                if any(event.event_type == EventType.EVENT_TYPE_TIMER_STARTED for event in events):
                    return events[-1].event_id
                await asyncio.sleep(0.02)

        boundary = await asyncio.wait_for(timer(), 20)
        before = await handle.describe()
        first.kill()

    with ResearchProcess(tmp_path, **options) as replacement:
        await handle.signal(ResearchAgentWorkflow.wake)

        async def resumed():
            while True:
                events = (await handle.fetch_history()).events
                if any(
                    event.event_id > boundary
                    and event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED
                    for event in events
                ):
                    return
                await asyncio.sleep(0.02)

        try:
            await asyncio.wait_for(resumed(), 40)
        except TimeoutError:
            history = await handle.fetch_history()
            (Path(tmp_path) / "restart-history.json").write_text(history.to_json())
            raise AssertionError(replacement.log_path.read_text()[-8000:]) from None
        assert (await handle.describe()).run_id == before.run_id

        def retained_question():
            lead.refresh_from_db()
            assert lead.execution_epoch == epoch
            assert not lead.checkpoint_manifest.get("launch")
            assert research_questions.pending(human).payload["question"] == str(question.pk)
            assert not human.events.filter(kind="question_answered").exists()
            assert not ResearchAction.objects.filter(agent=lead, tool="model").exists()

        await asyncio.to_thread(research_orchestration.in_thread, retained_question)
