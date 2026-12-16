"""One event loop per worker process for the async work of its jobs.

`async_to_sync` on a worker thread builds a fresh event loop, a one-shot thread and a fresh
``to_thread`` executor for every call, so N concurrent jobs mean N loops and N executors:
module-level ``asyncio`` primitives bind to the first loop and raise on the rest, and nothing
bounds judge threads or memory across the process. Running every job's coroutine on one
shared loop fixes both.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from collections.abc import Coroutine
from concurrent.futures import ThreadPoolExecutor

from asgiref.sync import sync_to_async
from django.db import close_old_connections

from overbae.core.errors import INTERRUPTIONS

logger = logging.getLogger(__name__)

# The shared ``to_thread`` pool serves the blocking Jev and explanation calls; it is the
# true ceiling on judges in flight, so it tracks ``evals.MAX_CONCURRENT_JUDGES``.
_EXECUTOR_WORKERS = int(os.environ.get("ASYNC_LOOP_EXECUTOR_WORKERS", "32"))

_lock = threading.Lock()
_loop: asyncio.AbstractEventLoop | None = None
_loop_pid: int | None = None


def _ensure_loop() -> asyncio.AbstractEventLoop:
    """The current process's loop, started once on a daemon thread. Recreated after a fork
    (a child process inherits no loop thread)."""
    global _loop, _loop_pid
    pid = os.getpid()
    if _loop is not None and _loop_pid == pid and not _loop.is_closed():
        return _loop
    with _lock:
        if _loop is None or _loop_pid != pid or _loop.is_closed():
            loop = asyncio.new_event_loop()
            loop.set_default_executor(ThreadPoolExecutor(max_workers=_EXECUTOR_WORKERS))
            threading.Thread(target=loop.run_forever, name="async-loop", daemon=True).start()
            _loop = loop
            _loop_pid = pid
    return _loop


async def _guarded[T](coro: Coroutine[object, object, T]) -> T:
    # The loop's executor thread keeps its connection between jobs, so a stale one is closed
    # here, as the worker does for the job's own thread.
    await sync_to_async(close_old_connections)()
    try:
        return await coro
    finally:
        await sync_to_async(close_old_connections)()


def run[T](coro: Coroutine[object, object, T]) -> T:
    """Runs ``coro`` on the worker's shared loop and blocks for its result. Waits in steps: an
    interruption of the job reaches a thread only between two of them."""
    future = asyncio.run_coroutine_threadsafe(_guarded(coro), _ensure_loop())
    try:
        while True:
            try:
                return future.result(timeout=1)
            except TimeoutError:
                if future.done():
                    raise
    except INTERRUPTIONS:
        future.cancel()
        raise
