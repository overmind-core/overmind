"""Read and run the jobs a test deferred, on the test's own connection."""

import threading
from contextlib import contextmanager

from django.db import connection
from django.db.models import Q
from django.utils import timezone
from procrastinate.contrib.django import app
from procrastinate.contrib.django.models import ProcrastinateJob

from overbae import jobs
from overbae.tasks import datasets


def queued(job) -> list[dict]:
    """The arguments of each waiting ``job``, oldest first."""
    rows = ProcrastinateJob.objects.filter(task_name=job.name, status="todo").order_by("pk")
    return [row.args for row in rows]


def run_jobs(*only, limit=200) -> int:
    """Run the jobs that are due, with those they defer, until none is left. ``only`` names
    the jobs to run; the others stay waiting. A job's error reaches the test."""
    names = [job.name for job in only]
    for done in range(limit):
        due = ProcrastinateJob.objects.filter(status="todo").filter(
            Q(scheduled_at=None) | Q(scheduled_at__lte=timezone.now())
        )
        if names:
            due = due.filter(task_name__in=names)
        row = due.order_by("-priority", "pk").first()
        if row is None:
            return done
        _mark(row, "doing")
        job = app.tasks[row.task_name]
        try:
            jobs.execute(job, row.procrastinate_job, lambda job=job, row=row: job(**row.args))
        except BaseException:
            _mark(row, "failed")
            raise
        _mark(row, "succeeded")
    raise AssertionError(f"Jobs still defer each other after {limit} runs.")


@contextmanager
def working(*only):
    """Run ``only`` on another thread as they are deferred, for code that waits for a job it
    enqueued. The test needs ``transaction=True``."""
    stopped, failures = threading.Event(), []

    def work():
        try:
            while not stopped.wait(0.05):
                run_jobs(*only)
        except BaseException as error:
            failures.append(error)
        finally:
            connection.close()

    thread = threading.Thread(target=work)
    thread.start()
    try:
        yield
    finally:
        stopped.set()
        thread.join()
    if failures:
        raise failures[0]


def land_sources() -> None:
    """Run the dataset landings that wait."""
    run_jobs(datasets.follow_landing, datasets.dispatch_landings, datasets.land)


def _mark(row, status):
    # Procrastinate's models refuse writes.
    with connection.cursor() as cursor:
        cursor.execute("UPDATE procrastinate_jobs SET status = %s WHERE id = %s", [status, row.pk])
