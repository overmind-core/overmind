import fcntl
import functools
import shutil
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
import redis
from django.conf import settings
from django.utils import timezone

from overbae.models import DatasetPipelineRunner
from overbae.services.datasets import store
from overbae.services.isolated_execution import execute_jsonl
from sandbox import packages

QUEUE_SECONDS = 15 * 60
TASK_SECONDS = 1560
# A slot renewed by the run's heartbeat; a dead worker's slot frees within this.
SLOT_SECONDS = 5 * 60
_TAKE_SLOT = """
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', ARGV[1])
if redis.call('ZCARD', KEYS[1]) < tonumber(ARGV[4]) then
  redis.call('ZADD', KEYS[1], ARGV[2], ARGV[3])
  redis.call('EXPIRE', KEYS[1], ARGV[5])
  return 1
end
return 0
"""


@contextmanager
def scratch():
    root = Path(tempfile.gettempdir())
    for stale in root.glob("workshop-*"):
        try:
            if stale.is_symlink() or not stale.is_dir() or time.time() - stale.stat().st_mtime < 60:
                continue
            with (stale / ".lease").open("a") as lease:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                shutil.rmtree(stale)
        except (BlockingIOError, FileNotFoundError):
            continue
    with (
        tempfile.TemporaryDirectory(prefix="workshop-") as directory,
        (Path(directory) / ".lease").open("w") as lease,
    ):
        fcntl.flock(lease, fcntl.LOCK_EX)
        yield Path(directory)


@functools.cache
def _client(url):
    return redis.from_url(url, decode_responses=True, socket_connect_timeout=5, socket_timeout=5)


def take_slot(project_id, owner):
    if settings.CELERY_BROKER_URL == "memory://":
        return True
    now = time.time()
    return bool(
        _client(settings.CELERY_BROKER_URL).eval(
            _TAKE_SLOT,
            1,
            f"workshop:project:{project_id}:slots",
            now,
            now + SLOT_SECONDS,
            owner,
            settings.WORKSHOP_PROJECT_CONCURRENCY,
            TASK_SECONDS + 120,
        )
    )


def renew_slot(project_id, owner):
    if settings.CELERY_BROKER_URL != "memory://":
        _client(settings.CELERY_BROKER_URL).zadd(
            f"workshop:project:{project_id}:slots", {owner: time.time() + SLOT_SECONDS}, xx=True
        )


def release_slot(project_id, owner):
    if settings.CELERY_BROKER_URL != "memory://":
        _client(settings.CELERY_BROKER_URL).zrem(f"workshop:project:{project_id}:slots", owner)


def heartbeat():
    status, images = "unavailable", []
    try:
        response = httpx.get(f"{settings.SANDBOX_URL}/health", timeout=5, follow_redirects=False)
        response.raise_for_status()
        report = response.json()
        if report.get("ok") and report.get("runtime") == packages.runtime_id():
            status, images = "ready", [report["runtime"]]
    except (httpx.HTTPError, ValueError):
        pass
    DatasetPipelineRunner.objects.update_or_create(
        pk="sandbox",
        defaults={"images": images, "heartbeat_at": timezone.now(), "status": status},
    )
    return status


def execute_script(run, index, source, directory, step, files, progress):
    def records():
        for row in store.iter_rows(source):
            for hidden in ("_overmind_parent_rows", "_overmind_provenance", store.EVIDENCE):
                row.pop(hidden, None)
            yield row

    yield from execute_jsonl(
        manifest=run.pipeline.package.manifest,
        records=records(),
        directory=directory,
        entrypoint=step["entrypoint"],
        files=files,
        parameters=run.specification["parameters"],
        receipt=run.result["steps"][index],
        progress=progress,
        io=step.get("io", "jsonl"),
        batch_rows=step.get("batch_rows"),
    )
