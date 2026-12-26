"""Jobs commit with their work, and the worker keeps every promise a job declares."""

import logging
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.conf import settings
from django.db import OperationalError, connections, transaction
from factories import make_connector, make_project, make_user
from fakes import jobs_probe
from procrastinate.contrib.django.models import ProcrastinateJob
from procrastinate.job_context import AbortReason

from overbae.core import telemetry
from overbae.jobs import (
    FAILED_LOOKS,
    JobAborted,
    NextLookError,
    cancel,
    enqueue,
    execute,
    failure_level,
    recovered,
    run_lost_again,
)
from overbae.models import Activity
from overbae.tasks.connector_sync import import_connector_run
from overbae.worker import Interrupts, wait_process

ROOT = Path(__file__).resolve().parents[1]
pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("topology")]


def waiting(name):
    return ProcrastinateJob.objects.filter(args={"name": name}, status="todo")


def seen(key, seconds=20):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if found := Activity.objects.filter(key=f"probe:{key}").first():
            return found
        time.sleep(0.05)
    raise AssertionError(f"No job recorded {key}")


def settled(name, status, seconds=20):
    deadline = time.monotonic() + seconds
    rows = ProcrastinateJob.objects.filter(args={"name": name})
    while time.monotonic() < deadline:
        if set(rows.values_list("status", flat=True)) == {status}:
            return
        time.sleep(0.05)
    raise AssertionError(list(rows.values("task_name", "status", "attempts")))


@pytest.fixture(scope="module")
def _worker(django_db_setup, tmp_path_factory):
    env = {
        **os.environ,
        "DJANGO_SETTINGS_MODULE": "tests.settings",
        "PYTHONPATH": f"{ROOT}{os.pathsep}{ROOT / 'tests'}",
        "POSTGRES_DB": settings.DATABASES["default"]["NAME"],
        "TMPDIR": str(tmp_path_factory.mktemp("worker")),
        "WORKER_COMPUTE": "interactive,batch",
        "WORKER_COMPUTE_MEMORY_MB": "1500",
    }
    process = subprocess.Popen([sys.executable, "-m", "fakes.jobs_worker"], cwd=ROOT, env=env)
    yield process
    process.send_signal(signal.SIGTERM)
    try:
        process.wait(timeout=30)
    finally:
        process.kill()


@pytest.fixture
def worker(transactional_db, _worker):
    return _worker


def test_a_job_exists_only_if_its_transaction_commits():
    with pytest.raises(RuntimeError), transaction.atomic():
        enqueue(jobs_probe.record, "undone")
        raise RuntimeError
    assert not waiting("undone").exists()
    enqueue(jobs_probe.record, "done")
    assert waiting("done").count() == 1


def test_one_waiting_look_per_item_and_the_sooner_one_wins():
    with transaction.atomic():
        enqueue(jobs_probe.count_to_three, "item", delay=600)
        enqueue(jobs_probe.count_to_three, "item", delay=5)
        enqueue(jobs_probe.count_to_three, "item", delay=600)
        # The refused duplicate left the caller's transaction usable.
        assert Activity.objects.count() == 0
    (job,) = waiting("item")
    first = job.scheduled_at
    enqueue(jobs_probe.count_to_three, "item")
    (job,) = waiting("item")
    assert job.scheduled_at is None and first is not None
    enqueue(jobs_probe.count_to_three, "another item")
    assert waiting("another item").count() == 1


def test_cancel_drops_waiting_jobs():
    enqueue(jobs_probe.record, "never")
    cancel(jobs_probe.record, name="never")
    assert not waiting("never").exists()


def test_the_worker_runs_jobs_and_keeps_their_transactions(worker):
    enqueue(jobs_probe.defer_then_roll_back, "nested")
    seen("nested:kept")
    time.sleep(0.5)
    assert not Activity.objects.filter(key="probe:nested:lost").exists()


def test_a_followed_item_is_looked_at_until_it_settles(worker):
    enqueue(jobs_probe.count_to_three, "followed")
    seen("followed:3")
    settled("followed", "succeeded")
    enqueue(jobs_probe.fail_first, "unlucky")
    seen("unlucky")


@pytest.mark.parametrize("job", [jobs_probe.wait_past_deadline, jobs_probe.compute_past_deadline])
def test_a_job_is_interrupted_at_its_deadline(worker, job):
    enqueue(job, "slow")
    assert seen("slow").action == "interrupted"
    settled("slow", "succeeded")


def test_cancel_interrupts_a_running_job(worker):
    enqueue(jobs_probe.compute_long, "running")
    deadline = time.monotonic() + 20
    while not ProcrastinateJob.objects.filter(args={"name": "running"}, status="doing").exists():
        assert time.monotonic() < deadline
        time.sleep(0.02)
    cancel(jobs_probe.compute_long, name="running")
    settled("running", "aborted")


@pytest.mark.parametrize(
    ("job", "sign"), [(jobs_probe.die_once, "died"), (jobs_probe.outgrow_memory, "grew")]
)
def test_a_job_whose_process_was_killed_runs_again(worker, job, sign):
    enqueue(job, "victim")
    seen(f"victim:{sign}")
    with connections["default"].cursor() as cursor:
        # Live processes renew this within 10 s; the dead one never does.
        cursor.execute("UPDATE procrastinate_workers SET last_heartbeat = now() - interval '1 h'")
    deadline = time.monotonic() + 40
    while not Activity.objects.filter(key="probe:victim").exists():
        assert time.monotonic() < deadline
        run_lost_again()
        time.sleep(1)
    assert Activity.objects.get(key="probe:victim").action == "ran again"


def test_a_failing_job_retries_then_stays_failed(worker):
    enqueue(jobs_probe.retried, "flaky")
    deadline = time.monotonic() + 30
    while not ProcrastinateJob.objects.filter(args={"name": "flaky"}, status="failed").exists():
        assert time.monotonic() < deadline
        time.sleep(0.1)
    assert Activity.objects.filter(key__startswith="probe:flaky:").count() == 4


def test_concurrent_wakes_of_different_items_do_not_block_each_other():
    ready, release = threading.Event(), threading.Event()

    def hold():
        with transaction.atomic():
            enqueue(jobs_probe.count_to_three, "held")
            ready.set()
            release.wait(10)
        connections.close_all()

    thread = threading.Thread(target=hold)
    thread.start()
    ready.wait(10)
    started = time.monotonic()
    enqueue(jobs_probe.count_to_three, "free")
    assert time.monotonic() - started < 1
    release.set()
    thread.join()


@pytest.mark.parametrize(
    ("reason", "raised"), [(AbortReason.USER_REQUEST, [JobAborted]), (AbortReason.SHUTDOWN, [])]
)
def test_only_a_cancel_interrupts_a_job_and_never_a_worker_that_stops(reason, raised):
    """A job that a stopping worker interrupts would record a failure instead of running again."""
    thrown = []
    interrupts = Interrupts(lambda thread, exception: thrown.append(exception))
    with interrupts.guard(SimpleNamespace(abort_reason=lambda: reason), None):
        time.sleep(2.5)
    assert thrown == raised


def test_a_worker_that_stops_saves_how_its_last_jobs_ended():
    stop = queue.SimpleQueue()
    # Queues that only this worker serves. The second one has nothing to finish.
    lanes = [(["stopping"], 1), (["idle"], 1)]
    thread = threading.Thread(target=wait_process, args=(lanes, stop.put))
    thread.start()
    end = stop.get(timeout=20)
    try:
        jobs_probe.record_slowly.configure(queue="stopping").defer(name="last")
        seen("last:started")
    finally:
        end()
        thread.join(timeout=30)
    assert not thread.is_alive()
    settled("last", "succeeded", seconds=1)


def doing(job, *args):
    """A queued job as its worker left it when it was killed."""
    enqueue(job, *args)
    with connections["default"].cursor() as cursor:
        cursor.execute("UPDATE procrastinate_jobs SET status = 'doing' WHERE status = 'todo'")
    return ProcrastinateJob.objects.get(status="doing")


def errors(caplog):
    return [record.getMessage() for record in caplog.records if record.levelname == "ERROR"]


def test_a_follower_killed_before_it_saved_its_next_look_is_looked_at_again(caplog):
    lost = doing(jobs_probe.count_to_three, "item")
    run_lost_again()
    assert ProcrastinateJob.objects.get(pk=lost.pk).status == "todo"
    assert errors(caplog) == []


def test_a_job_that_keeps_losing_its_worker_stays_failed_and_is_reported(caplog):
    lost = doing(jobs_probe.count_to_three, "item")
    with connections["default"].cursor() as cursor:
        cursor.execute("UPDATE procrastinate_jobs SET attempts = 3 WHERE id = %s", [lost.pk])
    run_lost_again()
    assert ProcrastinateJob.objects.get(pk=lost.pk).status == "failed"
    assert errors(caplog) == [
        f"Job {lost.task_name} ({lost.pk}) lost its worker and does not run again"
    ]


def test_a_job_that_loses_every_worker_is_reported_though_it_is_looked_at_again(caplog):
    levels = []
    for _ in range(FAILED_LOOKS):
        caplog.clear()
        ProcrastinateJob.objects.filter(status="todo")._raw_delete("default")
        doing(jobs_probe.count_to_three, "item")
        enqueue(jobs_probe.count_to_three, "item", delay=60)
        run_lost_again()
        levels += [r.levelname for r in caplog.records if "lost its worker" in r.getMessage()]
    assert levels == ["WARNING"] * (FAILED_LOOKS - 1) + ["ERROR"]


def test_a_job_names_its_project_whatever_order_postgres_returns_its_arguments():
    project = make_project("Support Copilot", member=make_user())
    credential = make_connector("langfuse", project=project)
    enqueue(import_connector_run, credential.pk, "run")
    row = ProcrastinateJob.objects.get(task_name=import_connector_run.name).procrastinate_job
    assert next(iter(row.task_kwargs)) != "credential_id"
    assert f"Support Copilot ({project.pk})" in execute(
        import_connector_run, row, telemetry.affected
    )


def test_a_lost_job_is_closed_even_when_its_project_cannot_be_read():
    enqueue(import_connector_run, "not-a-connector", "run")
    with connections["default"].cursor() as cursor:
        cursor.execute("UPDATE procrastinate_jobs SET status = 'doing', attempts = 3")
    run_lost_again()
    lost = ProcrastinateJob.objects.get(task_name=import_connector_run.name)
    assert lost.status == "failed"


def test_a_failure_without_the_cache_is_reported_at_once(settings):
    settings.CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": "redis://127.0.0.1:1/0",
        }
    }
    assert failure_level("step", 60) == logging.ERROR
    recovered("step")


def test_a_lost_follower_leaves_the_item_to_its_next_look():
    lost = doing(jobs_probe.count_to_three, "item")
    enqueue(jobs_probe.count_to_three, "item", delay=60)
    run_lost_again()
    assert ProcrastinateJob.objects.get(pk=lost.pk).status == "failed"
    assert waiting("item").count() == 1


def test_a_job_that_comes_back_is_reported_once_it_keeps_failing(caplog):
    def broken():
        raise RuntimeError("still broken")

    levels = []
    for _ in range(FAILED_LOOKS):
        caplog.clear()
        enqueue(jobs_probe.count_to_three, "item")
        row = waiting("item").get().procrastinate_job
        with pytest.raises(RuntimeError):
            execute(jobs_probe.count_to_three, row, broken)
        levels += [r.levelname for r in caplog.records if "failed" in r.getMessage()]
    assert levels == ["WARNING"] * (FAILED_LOOKS - 1) + ["ERROR"]


def test_a_look_that_works_starts_the_count_again():
    levels = [failure_level("item", 60) for _ in range(FAILED_LOOKS - 1)]
    recovered("item")
    assert {*levels, failure_level("item", 60)} == {logging.WARNING}


def test_a_job_that_does_not_come_back_is_reported_at_once(caplog):
    def broken():
        raise RuntimeError("broken")

    enqueue(jobs_probe.record, "once")
    row = waiting("once").get().procrastinate_job
    with pytest.raises(RuntimeError):
        execute(jobs_probe.record, row, broken)
    assert errors(caplog) == [f"Job {jobs_probe.record.name} failed"]


def test_a_follower_that_cannot_save_its_next_look_is_tried_again():
    enqueue(jobs_probe.count_to_three, "item")
    row = waiting("item").get().procrastinate_job

    def refuse(execute, sql, params, many, context):
        if "procrastinate_defer" in sql:
            raise OperationalError("the proxy is away")
        return execute(sql, params, many, context)

    with connections["default"].execute_wrapper(refuse), pytest.raises(NextLookError) as lost:
        execute(
            jobs_probe.count_to_three, row, lambda: pytest.fail("It looked without a next look")
        )
    assert jobs_probe.count_to_three.get_retry_exception(lost.value, row)
