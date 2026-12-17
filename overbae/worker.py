"""The process that runs background jobs: ``python -m overbae.worker``.

A supervisor loads the platform once and forks one ``wait`` process, whose threads each hold
a job that waits on another service, and the ``compute`` processes, each of which runs one
job at a time. It kills a compute process whose job passes its deadline or its memory cap
and starts a new one; the ``jobs_tick`` clock job then starts the lost job again.

Jobs run on Django's own connections. Procrastinate's stock Django worker swaps the app's
connector, which would take a job deferred inside a job out of its transaction.
"""

from __future__ import annotations

import asyncio
import contextvars
import ctypes
import logging
import multiprocessing
import os
import queue
import signal
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager, suppress
from pathlib import Path

import django

logger = logging.getLogger(__name__)

HEALTH_FILE = Path(os.environ.get("TMPDIR", "/tmp")) / "overbae-worker-alive"  # noqa: S108
# ECS kills the task 120 s after it asks it to stop. A job cut off here runs again elsewhere.
STOP_SECONDS = 100
# How long past its deadline a compute job has to clean up before its process is killed.
GRACE_SECONDS = 60
MEMORY_BYTES = int(os.environ.get("WORKER_COMPUTE_MEMORY_MB", "2048")) * 1024 * 1024


class Interrupts:
    """Raises an exception inside a running job at its deadline or when it is cancelled."""

    def __init__(self, throw):
        self.throw, self.lock, self.running = throw, threading.Lock(), {}
        threading.Thread(target=self._watch, name="job interrupts", daemon=True).start()

    @contextmanager
    def guard(self, context, deadline):
        thread = threading.get_ident()
        entry = [context, time.monotonic() + deadline if deadline else None]
        with self.lock:
            self.running[thread] = entry
        try:
            yield
        finally:
            with self.lock:
                self.running.pop(thread, None)

    def _watch(self):
        from procrastinate.job_context import AbortReason

        from overbae.jobs import DeadlineExceededError, JobAborted

        while True:
            time.sleep(1)
            with self.lock:
                for thread, entry in self.running.items():
                    context, deadline = entry
                    # A worker that stops does not interrupt its jobs: one that outlasts it
                    # is lost and runs again, where an interrupted one would record a failure.
                    if context and context.abort_reason() is AbortReason.USER_REQUEST:
                        entry[:] = None, None
                        self.throw(thread, JobAborted)
                    elif deadline is not None and time.monotonic() >= deadline:
                        entry[1] = None
                        self.throw(thread, DeadlineExceededError)


def throw_in_thread(thread, exception):
    # The thread raises at its next bytecode, so code that blocks in C must wait in steps
    # (innermind/dataset.score_rows) or bound its own wait, as every outside call does.
    ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(thread), ctypes.py_object(exception))


def _run(call_next, context, interrupts):
    from django.db import close_old_connections

    from overbae import jobs

    close_old_connections()
    try:
        with interrupts.guard(context, jobs.OPTIONS[context.task.name].deadline):
            return jobs.execute(context.task, context.job, call_next)
    finally:
        close_old_connections()


def _connector():
    from django.conf import settings
    from procrastinate.contrib.django.utils import connector_params
    from procrastinate.psycopg_connector import PsycopgConnector

    params = {**connector_params(), "host": settings.POSTGRES_LISTEN_HOST}
    return PsycopgConnector(kwargs=params, min_size=1, max_size=10)


async def _serve(workers, middleware, stop, threads=None):
    """Run one Procrastinate worker for each ``(queue names, concurrency)`` until ``stop``
    is given the call that ends them."""
    from procrastinate.contrib.django import app

    from overbae.jobs import POLL_SECONDS

    loop, serving = asyncio.get_running_loop(), asyncio.current_task()
    stopping = False

    def end():
        nonlocal stopping
        stopping = True
        serving.cancel()

    async def lane(source, queues, concurrency):
        await source.run_worker_async(
            queues=queues,
            concurrency=concurrency,
            name="+".join(queues),
            fetch_job_polling_interval=min(POLL_SECONDS.get(q, 5) for q in queues),
            task_middleware=[middleware],
            shutdown_graceful_timeout=STOP_SECONDS - 10,
            install_signal_handlers=False,
        )
        if not stopping:
            # It lost its database connection. The supervisor starts the process again.
            logger.error("The lane for %s stopped by itself", "+".join(queues))
            os._exit(1)

    if threads:
        loop.set_default_executor(ThreadPoolExecutor(threads, thread_name_prefix="job"))
    stop(lambda: loop.call_soon_threadsafe(end))
    with suppress(asyncio.CancelledError):
        async with app.with_connector(_connector()).open_async() as source:
            # Unlike gather, a group keeps the connection open until every lane has ended.
            async with asyncio.TaskGroup() as lanes:
                for each in workers:
                    lanes.create_task(lane(source, *each))


def _on_sigterm(call):
    signal.signal(signal.SIGTERM, lambda *_: call())


def wait_process(lanes=None, on_stop=_on_sigterm):
    """``lanes``: the queue names and the threads of each lane."""
    from overbae.jobs import WAIT

    lanes = lanes or [([name], slots) for name, slots in WAIT.items()]
    interrupts = Interrupts(throw_in_thread)

    def middleware(call_next, context, worker):
        return _run(call_next, context, interrupts)

    threads = sum(slots for _, slots in lanes) + 8
    asyncio.run(_serve(lanes, middleware, on_stop, threads=threads))


def compute_process(queues, started, limit):
    """Jobs run on the main thread, where a signal interrupts any wait."""
    from overbae.jobs import OPTIONS

    inbox: queue.SimpleQueue = queue.SimpleQueue()
    pending = []

    def interrupted(*_):
        if pending:
            raise pending.pop()

    def throw(_thread, exception):
        pending.append(exception)
        signal.pthread_kill(threading.main_thread().ident, signal.SIGUSR1)

    signal.signal(signal.SIGUSR1, interrupted)
    interrupts = Interrupts(throw)
    stops: queue.SimpleQueue = queue.SimpleQueue()

    def middleware(call_next, context, worker):
        done: Future = Future()
        inbox.put((done, context, contextvars.copy_context(), call_next))
        return done.result()

    def serve():
        try:
            asyncio.run(_serve([(queues, 1)], middleware, stops.put))
        finally:
            inbox.put(None)

    threading.Thread(target=serve, name="jobs", daemon=True).start()
    _on_sigterm(stops.get())
    while (item := inbox.get()) is not None:
        done, context, variables, call_next = item
        limit.value = OPTIONS[context.task.name].deadline + GRACE_SECONDS
        started.value = time.monotonic()
        try:
            result = variables.run(_run, call_next, context, interrupts)
        except BaseException as error:  # noqa: BLE001 - Procrastinate records how the job ended
            done.set_exception(error)
        else:
            done.set_result(result)
        finally:
            started.value = 0
            pending.clear()


def _end_with_supervisor(target, *args):
    """A child's whole life. It dies with a supervisor that is killed, and sends what the
    analytics clients still hold when it ends by itself: a forked process runs no atexit."""
    if sys.platform == "linux":
        ctypes.CDLL(None).prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG
    from overbae.services import research_telemetry, training_experience

    try:
        target(*args)
    finally:
        research_telemetry.flush()
        training_experience.flush()


class Child:
    """One forked process. A compute child shares when its job started and its hard limit."""

    fork = multiprocessing.get_context("fork")

    def __init__(self, name, target, *args, compute=False):
        self.name, self.target, self.args = name, target, args
        self.started = self.fork.Value("d", 0) if compute else None
        self.limit = self.fork.Value("d", 0) if compute else None
        self.start()

    def start(self):
        shared = () if self.started is None else (self.started, self.limit)
        self.process = self.fork.Process(
            target=_end_with_supervisor, args=(self.target, *self.args, *shared), name=self.name
        )
        self.process.start()

    def memory(self):
        try:
            pages = int(Path(f"/proc/{self.process.pid}/statm").read_text().split()[1])
        except (FileNotFoundError, IndexError):
            return 0
        return pages * os.sysconf("SC_PAGE_SIZE")

    def enforce(self):
        """Kill a compute process whose job broke a limit; retire an idle one that kept
        most of its memory."""
        from overbae.core import telemetry

        if self.started is None:
            return
        memory, started = self.memory(), self.started.value
        if started and time.monotonic() - started > self.limit.value:
            telemetry.report_failure("A job passed its hard time limit", process=self.name)
        elif started and memory > MEMORY_BYTES:
            telemetry.report_failure("A job passed its memory limit", process=self.name)
        else:
            if not started and memory > MEMORY_BYTES / 2:
                self.process.terminate()
            return
        self.process.kill()
        self.process.join()
        self.started.value = 0


def main():
    django.setup()
    from django.conf import settings
    from django.db import connections

    connections.close_all()
    stopping = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    signal.signal(signal.SIGINT, lambda *_: stopping.set())
    children = [Child("wait", wait_process)]
    for index, queues in enumerate(settings.WORKER_COMPUTE):
        children.append(Child(f"compute-{index}", compute_process, queues, compute=True))
    while not stopping.wait(1):
        alive = True
        for child in children:
            child.enforce()
            if not child.process.is_alive():
                alive = False
                if child.process.exitcode:
                    logger.error("Worker process %s stopped; starting it again", child.name)
                child.start()
        if alive:
            HEALTH_FILE.touch()
    deadline = time.monotonic() + STOP_SECONDS
    for child in children:
        child.process.terminate()
    for child in children:
        child.process.join(max(0, deadline - time.monotonic()))
        if child.process.is_alive():
            child.process.kill()


if __name__ == "__main__":
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "overbae.settings")
    main()
