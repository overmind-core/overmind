"""Jobs for tests of the worker itself. A worker that knows them: ``jobs_worker.py``."""

import os
import time

from django.db import transaction
from procrastinate import RetryStrategy

from overbae.jobs import DeadlineExceededError, enqueue, task


def note(name, value=""):
    from overbae.models import Activity

    Activity.objects.get_or_create(
        key=f"probe:{name}", defaults={"kind": "probe", "action": str(value)}
    )


@task("interactive")
def record(name):
    note(name)


@task("interactive")
def record_slowly(name):
    note(f"{name}:started")
    time.sleep(2)


@task("interactive")
def defer_then_roll_back(name):
    class UndoneError(Exception):
        pass

    try:
        with transaction.atomic():
            enqueue(record, f"{name}:lost")
            raise UndoneError
    except UndoneError:
        enqueue(record, f"{name}:kept")


@task("interactive", deadline=2)
def wait_past_deadline(name):
    try:
        while True:
            time.sleep(0.1)
    except DeadlineExceededError:
        note(name, "interrupted")


@task("compute-interactive", deadline=2)
def compute_past_deadline(name):
    try:
        time.sleep(60)
    except DeadlineExceededError:
        note(name, "interrupted")


@task("compute-interactive", deadline=60)
def compute_long(name):
    time.sleep(50)


@task("compute-batch", deadline=60)
def die_once(name):
    from overbae.models import Activity

    if not Activity.objects.filter(key=f"probe:{name}:died").exists():
        note(f"{name}:died")
        os._exit(9)
    note(name, "ran again")


@task("compute-interactive", deadline=60)
def outgrow_memory(name):
    from overbae.models import Activity

    if Activity.objects.filter(key=f"probe:{name}:grew").exists():
        note(name, "ran again")
        return
    note(f"{name}:grew")
    held = []
    while True:
        held.append(bytearray(b"x") * 50_000_000)
        time.sleep(0.02)


@task("interactive", recheck=60)
def count_to_three(name):
    from overbae.models import Activity

    count = Activity.objects.filter(key__startswith=f"probe:{name}:").count() + 1
    note(f"{name}:{count}")
    return 0.2 if count < 3 else None


@task("interactive", recheck=1)
def fail_first(name):
    from overbae.models import Activity

    if not Activity.objects.filter(key=f"probe:{name}:failed").exists():
        note(f"{name}:failed")
        raise RuntimeError("first look")
    note(name)


@task("interactive", retry=RetryStrategy(max_attempts=3, wait=1))
def retried(name):
    note(f"{name}:{time.monotonic_ns()}")
    raise RuntimeError("always")
