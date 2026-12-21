"""Background jobs: rows in Postgres that commit with the work that asks for them.

``@task`` declares how a job runs; ``enqueue`` adds one inside the caller's transaction.
The worker that runs them is ``overbae.worker``.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from uuid import UUID

from asgiref.sync import async_to_sync
from django.conf import settings
from django.core.cache import cache
from django.db import DatabaseError, transaction
from django.db.models import Q
from django.utils import timezone
from procrastinate import RetryStrategy
from procrastinate.contrib.django import app
from procrastinate.contrib.django.models import ProcrastinateJob, ProcrastinateWorker
from procrastinate.exceptions import AlreadyEnqueued, JobAborted
from procrastinate.jobs import Status

from overbae.core import telemetry
from overbae.core.errors import DeadlineExceededError

__all__ = ["DeadlineExceededError", "JobAborted", "cancel", "enqueue", "pending", "task", "until"]

# The wait lane holds jobs whose time goes to another service, one thread each. The compute
# lane holds jobs that work on data in the worker, one process each.
WAIT = {"control": 8, "interactive": 24, "background": 32}
# A person waits on these queues, so a job scheduled a second ahead starts on time.
POLL_SECONDS = {"interactive": 1}
COMPUTE = ("compute-interactive", "compute-batch")


# Three missed heartbeats. A job that loses its worker more often than MAX_LOST stays failed.
LOST_SECONDS = 30
MAX_LOST = 3
KEEP_HOURS = 7 * 24

logger = logging.getLogger(__name__)


class NextLookError(Exception):
    """A follow-up could not save its next look, so this look itself is tried again."""


# A job that comes back by itself is reported once it has failed this often in a row.
FAILED_LOOKS = 5

FIRST_LOOK = RetryStrategy(wait=10, retry_exceptions=[NextLookError])


@dataclass(frozen=True)
class Options:
    deadline: int | None = None
    recheck: int | None = None
    once: bool = False
    alone: bool = False
    about: str | None = None


OPTIONS: dict[str, Options] = {}


def task(
    queue: str,
    *,
    deadline: int | None = None,
    recheck: int | None = None,
    once: bool = False,
    alone: bool = False,
    retry: RetryStrategy | None = None,
    cron: str | None = None,
    about: str | None = None,
) -> Callable:
    """Register a job.

    ``about``: what the first argument identifies, as ``Model.path__to__project``; an alert
    names that project.
    ``deadline``: seconds after which the job is interrupted. A compute job needs one.
    ``alone``: the jobs for the same arguments run one at a time.
    ``once``: ``alone``, and at most one of them waits; the earlier one wins. Two transactions
    that each enqueue the same two ``once`` jobs in opposite order deadlock, so a transaction
    that wakes several items uses ``alone`` jobs.
    ``recheck``: the job follows one item until it settles. It returns the seconds until its
    next look, or None when the item is done. The next look is committed before the work
    starts, ``recheck`` seconds away, so a failure or a killed worker never ends it. It
    implies ``once``.

    A job that loses its worker runs again from the start (``run_lost_again``), so each job
    decides from its row whether its work may be repeated.
    """
    if queue not in WAIT and queue not in COMPUTE:
        raise ValueError(f"Unknown queue {queue!r}")
    if queue in COMPUTE and deadline is None:
        raise ValueError("A compute job needs a deadline")

    def register(function: Callable):
        strategy = retry or (FIRST_LOOK if recheck else False)
        registered = app.task(queue=queue, retry=strategy)(function)
        single = once or recheck is not None
        OPTIONS[registered.name] = Options(deadline, recheck, single, alone or single, about)
        if cron:
            # A tick that finds the last one waiting or running is dropped or waits its turn.
            app.periodic(
                cron=cron, lock=registered.name, queueing_lock=registered.name, lock_mode="mutex"
            )(registered)
        return registered

    return register


def _arguments(job, args, kwargs) -> dict[str, Any]:
    bound = inspect.signature(job.func).bind(*args, **kwargs).arguments
    return {name: str(value) if isinstance(value, UUID) else value for name, value in bound.items()}


def _key(job, arguments) -> str:
    return f"{job.name}:{json.dumps(arguments, sort_keys=True)}"


def enqueue(job, /, *args, delay: float = 0, **kwargs) -> None:
    """Add a job on this thread's database connection: it commits or rolls back with the
    caller's transaction, and starts ``delay`` seconds after the commit at the earliest."""
    arguments = _arguments(job, args, kwargs)
    options = OPTIONS[job.name]
    key = _key(job, arguments)
    due = timezone.now() + timedelta(seconds=delay) if delay else None
    deferrer = job.configure(
        schedule_at=due,
        queueing_lock=key if options.once else None,
        # A mutex lets a job that is only scheduled step aside for one that is due.
        lock=key if options.alone else None,
        lock_mode="mutex",
    )
    if not options.once:
        deferrer.defer(**arguments)
        return
    # A refused duplicate aborts the transaction it happens in, so it gets its own savepoint.
    # The second try drops a later job that another transaction committed during the first.
    with transaction.atomic():
        for _ in range(2):
            _drop_later(key, due or timezone.now())
            with suppress(AlreadyEnqueued), transaction.atomic():
                deferrer.defer(**arguments)
                return


def workers() -> int:
    """How many workers run; one while none has reported yet."""
    alive = timezone.now() - timedelta(seconds=LOST_SECONDS)
    reporting = ProcrastinateWorker.objects.filter(last_heartbeat__gt=alive).count()
    # Each lane and each compute process of a worker reports by itself.
    return max(1, round(reporting / (len(WAIT) + len(settings.WORKER_COMPUTE))))


def until(*moments) -> float:
    """Seconds to the latest of ``moments`` that is set: a job's answer to "when next"."""
    latest = max((moment for moment in moments if moment), default=timezone.now())
    return max(0.0, (latest - timezone.now()).total_seconds())


def _drop_later(key, moment) -> None:
    rows = ProcrastinateJob.objects.filter(
        queueing_lock=key, status="todo", scheduled_at__gt=moment
    )
    # Procrastinate's models are read-only; the raw delete is the one write it has no call for.
    rows._raw_delete(rows.db)


def _held(job, match):
    matching = {
        name: str(value) if isinstance(value, UUID) else value for name, value in match.items()
    }
    return ProcrastinateJob.objects.filter(
        task_name=job.name, args__contains=matching, status__in=["todo", "doing"]
    )


def pending(job, /, **match) -> bool:
    """Whether a job with these arguments, among others, waits or runs."""
    return _held(job, match).exists()


def cancel(job, /, **match) -> None:
    """Drop the waiting jobs with these arguments, among others, and interrupt the running
    ones."""
    for identifier in _held(job, match).values_list("pk", flat=True):
        app.job_manager.cancel_job_by_id(identifier, abort=True)


def still_failing(name: str, every: int) -> bool:
    """Whether ``name``, which runs again after ``every`` seconds, keeps failing."""
    key = f"failed-looks:{hashlib.sha256(name.encode()).hexdigest()}"
    count = cache.get(key, 0) + 1
    cache.set(key, count, timeout=3 * every)
    return count >= FAILED_LOOKS


def _subject(name: str, arguments: dict[str, Any]) -> tuple[str, Any] | None:
    about = OPTIONS[name].about if name in OPTIONS else None
    return (about, next(iter(arguments.values()))) if about and arguments else None


def execute(job, row, run: Callable[[], Any]) -> Any:
    """Run the job of ``row``, with its telemetry and its next look already committed."""
    options, arguments = OPTIONS[job.name], row.task_kwargs
    postponed = None
    subject = _subject(job.name, arguments)
    with telemetry.job(job.name, queue=job.queue, arguments=arguments, subject=subject):
        try:
            return _follow(job, arguments, run) if options.recheck else run()
        except JobAborted:
            raise
        except Exception as error:
            # Raised again below, outside the transaction: a retry is not a failure yet.
            if not job.get_retry_exception(error, row):
                final = not options.recheck or still_failing(_key(job, arguments), options.recheck)
                logger.log(
                    logging.ERROR if final else logging.WARNING,
                    "Job %s failed",
                    job.name,
                    exc_info=True,
                )
                raise
            logger.warning("Job %s will retry: %s", job.name, type(error).__name__)
            postponed = error
    raise postponed


def _follow(job, arguments, run):
    try:
        enqueue(job, delay=OPTIONS[job.name].recheck, **arguments)
    except DatabaseError as error:
        raise NextLookError from error
    following = run()
    if following is None:
        # Only the next look goes: a wake that came in during the run stays.
        _drop_later(_key(job, arguments), timezone.now())
    else:
        enqueue(job, delay=following, **arguments)
    return following


@transaction.atomic
def run_lost_again() -> int:
    """Close the jobs whose worker died, and start again those with no next look waiting."""
    silent = timezone.now() - timedelta(seconds=LOST_SECONDS)
    # Locked, so that a worker that was only slow cannot end its job halfway through this.
    lost = (
        ProcrastinateJob.objects.select_for_update(of=("self",), skip_locked=True)
        .filter(status="doing")
        .filter(Q(worker=None) | Q(worker__last_heartbeat__lt=silent))
    )
    for row in lost:
        options = OPTIONS.get(row.task_name)
        followed = ProcrastinateJob.objects.filter(
            queueing_lock=row.queueing_lock, queueing_lock__isnull=False, status="todo"
        )
        next_look = followed.exists()
        if options is None or row.attempts >= MAX_LOST or next_look:
            if not next_look:
                subject = _subject(row.task_name, row.args)
                logger.error(
                    "Job %s (%s) lost its worker and does not run again",
                    row.task_name,
                    row.pk,
                    extra={"project_id": subject and telemetry.project_of(subject)},
                )
            async_to_sync(app.job_manager.finish_job_by_id_async)(
                row.pk, status=Status.FAILED, delete_job=False
            )
        else:
            logger.warning("Job %s (%s) lost its worker and runs again", row.task_name, row.pk)
            app.job_manager.retry_job_by_id(row.pk, retry_at=timezone.now())
    return len(lost)


def forget_finished() -> None:
    """Delete jobs that ended over a week ago: a worker reads the whole table as it starts."""
    async_to_sync(app.job_manager.delete_old_jobs)(
        nb_hours=KEEP_HOURS, include_failed=True, include_cancelled=True, include_aborted=True
    )
