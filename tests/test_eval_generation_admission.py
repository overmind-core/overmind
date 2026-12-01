import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import timedelta

import pytest
from conftest import EVAL_ROWS, frozen_dataset
from django.db import close_old_connections, connection, transaction
from django.utils import timezone
from fakes.llm import tool_call

from overbae.innermind import generation, runs
from overbae.models import EvalGenerationScheduler, EvalRun, EvalRunRow, Project
from overbae.tasks.innermind import record_row_error

pytestmark = [pytest.mark.django_db, pytest.mark.covers("capacity")]


@pytest.mark.django_db(transaction=True)
def test_overlapping_dispatch_does_not_block_control_capacity():
    EvalGenerationScheduler.objects.get_or_create(pk=1)
    held, release = threading.Event(), threading.Event()

    def owner():
        close_old_connections()
        try:
            with transaction.atomic():
                EvalGenerationScheduler.objects.select_for_update().get(pk=1)
                held.set()
                assert release.wait(5)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(owner)
        try:
            assert held.wait(5)
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '500ms'")
                started = time.monotonic()
                result = Published().tick()
                assert time.monotonic() - started < 0.5
                assert result == {"admitted": 0, "scoring": 0, "expired": 0, "busy": True}
        finally:
            release.set()
        pending.result(timeout=5)


def make_run(count=8, project=None):
    project = project or Project.objects.create(name="admission", slug=uuid.uuid4().hex)
    run = EvalRun.objects.create(
        project=project,
        name="run",
        status=EvalRun.Status.RUNNING,
        mode=EvalRun.Mode.GENERATE,
        model_name="openai/gpt-5-mini",
    )
    EvalRunRow.objects.bulk_create([EvalRunRow(run=run, row_index=i) for i in range(count)])
    return run


class Published:
    def __init__(self):
        self.rows: list[tuple[str, str]] = []
        self.scoring: list[tuple[str, str]] = []

    def tick(self):
        return generation.dispatch(
            lambda row_id, task_id: self.rows.append((row_id, task_id)),
            lambda run_id, task_id: self.scoring.append((run_id, task_id)),
        )


@pytest.fixture
def limits(settings):
    settings.EVAL_MAX_IN_FLIGHT = 3
    settings.EVAL_MAX_IN_FLIGHT_PER_RUN = 2


def test_admission_is_bounded_globally_and_per_run(limits):
    first, second = make_run(), make_run()
    published = Published()

    assert published.tick()["admitted"] == 3
    in_flight = EvalRunRow.objects.filter(state=EvalRunRow.State.QUEUED)
    assert in_flight.count() == 3
    assert max(in_flight.filter(run=r).count() for r in (first, second)) == 2
    assert published.tick()["admitted"] == 0


def test_one_project_with_many_runs_does_not_starve_another(limits):
    busy = Project.objects.create(name="busy", slug=uuid.uuid4().hex)
    for _ in range(3):
        make_run(project=busy)
    quiet = make_run()

    Published().tick()

    assert EvalRunRow.objects.filter(run=quiet, state=EvalRunRow.State.QUEUED).exists()


def test_terminal_run_is_not_admitted_and_its_queued_rows_are_cancelled(limits):
    run = make_run(count=2)
    Published().tick()
    EvalRun.objects.filter(pk=run.pk).update(status=EvalRun.Status.CANCELLED)
    stale = EvalRunRow.objects.filter(run=run, state=EvalRunRow.State.QUEUED).first()
    EvalRunRow.objects.filter(run=run).exclude(pk=stale.pk).update(state=EvalRunRow.State.WAITING)

    assert Published().tick()["admitted"] == 0
    assert set(EvalRunRow.objects.filter(run=run).values_list("state", flat=True)) == {
        EvalRunRow.State.CANCELLED
    }
    assert generation.claim(stale.pk, stale.task_id) is False


def test_a_stale_task_id_cannot_claim_the_row(limits):
    make_run(count=1)
    published = Published()
    published.tick()
    row_id, task_id = published.rows[0]

    assert generation.claim(row_id, str(uuid.uuid4())) is False
    assert generation.claim(row_id, task_id) is True
    assert generation.claim(row_id, task_id) is False


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("loss", ["expired", "replaced", "cancelled", "deadline"])
@pytest.mark.parametrize("strategy", ["single_completion", "replay"])
def test_generation_cannot_publish_or_continue_after_losing_its_attempt(fake_llm, loss, strategy):
    run = make_run(count=1)
    dataset = frozen_dataset(run.project, EVAL_ROWS, contract="eval")
    run.dataset, run.cell = dataset, dataset.active_cell
    run.params = {"generation_strategy": strategy}
    run.save(update_fields=["dataset", "cell", "params"])
    published = Published()
    published.tick()
    row_id, task_id = published.rows[0]
    assert generation.claim(row_id, task_id)
    row = EvalRunRow.objects.select_related("run__cell").get(pk=row_id)

    def lose_ownership():
        close_old_connections()
        try:
            if loss == "cancelled":
                EvalRun.objects.filter(pk=run.pk).update(status=EvalRun.Status.CANCELLED)
            elif loss == "deadline":
                EvalRunRow.objects.filter(pk=row_id).update(
                    expires_at=timezone.now() - timedelta(seconds=1)
                )
            else:
                EvalRunRow.objects.filter(pk=row_id).update(
                    state=EvalRunRow.State.UNKNOWN
                    if loss == "expired"
                    else EvalRunRow.State.RUNNING,
                    task_id=task_id if loss == "expired" else str(uuid.uuid4()),
                    error="original attempt outcome unknown",
                )
        finally:
            close_old_connections()

    def response(_):
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(lose_ownership).result(timeout=5)
        return {"tool_calls": [tool_call("lookup", {})]} if strategy == "replay" else "late answer"

    fake_llm.on(lambda _: True, response)
    with (
        pytest.raises(generation.GenerationStoppedError) if strategy == "replay" else nullcontext()
    ):
        generation.generate(row, task_id)
    generation.finish(row_id, task_id)
    row.refresh_from_db()
    assert row.output is None
    assert row.metadata == {}
    assert row.state != EvalRunRow.State.DONE
    assert len(fake_llm.requests) == 1


def test_worker_cannot_adopt_a_replacement_attempt_from_its_reloaded_row(fake_llm):
    run = make_run(count=1)
    published = Published()
    published.tick()
    row_id, stale_token = published.rows[0]
    assert generation.claim(row_id, stale_token)
    replacement = str(uuid.uuid4())
    run.rows.update(task_id=replacement, output="retained replacement", error="replacement error")
    row = EvalRunRow.objects.select_related("run").get(pk=row_id)
    with pytest.raises(generation.GenerationStoppedError):
        generation.generate(row, stale_token)
    record_row_error(row_id, stale_token, "late old-worker exception")
    assert generation.finish(row_id, stale_token) == 0
    row.refresh_from_db()
    assert (row.output, row.error, row.task_id) == (
        "retained replacement",
        "replacement error",
        replacement,
    )
    assert not fake_llm.requests


def test_lost_running_work_runs_once_more_under_a_new_token_then_is_unknown(limits):
    make_run(count=1)
    published = Published()
    published.tick()
    for _ in range(generation.GENERATION_ATTEMPTS):
        row_id, task_id = published.rows[-1]
        assert generation.claim(row_id, task_id)
        EvalRunRow.objects.filter(pk=row_id).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        assert published.tick()["expired"] == 1
        assert not generation.claim(row_id, task_id)
    row = EvalRunRow.objects.get(pk=row_id)
    assert row.state == EvalRunRow.State.UNKNOWN
    assert row.attempts == generation.GENERATION_ATTEMPTS
    assert "unknown" in row.error
    assert len(published.rows) == generation.GENERATION_ATTEMPTS


def test_a_message_lost_before_its_claim_waits_again_without_an_attempt(limits):
    make_run(count=1)
    published = Published()
    published.tick()
    row_id, task_id = published.rows[0]
    EvalRunRow.objects.filter(pk=row_id).update(expires_at=timezone.now() - timedelta(seconds=1))
    published.tick()
    row = EvalRunRow.objects.get(pk=row_id)
    assert (row.state, row.attempts, row.error) == (EvalRunRow.State.QUEUED, 0, "")
    assert not generation.claim(row_id, task_id)
    assert generation.claim(*published.rows[-1])


def test_a_saved_result_survives_worker_loss_without_replay(limits):
    make_run(count=1)
    published = Published()
    published.tick()
    row_id, task_id = published.rows[0]
    generation.claim(row_id, task_id)
    EvalRunRow.objects.filter(pk=row_id).update(
        output="answer", expires_at=timezone.now() - timedelta(seconds=1)
    )

    published.tick()

    row = EvalRunRow.objects.get(pk=row_id)
    assert (row.state, row.output, row.error) == (EvalRunRow.State.DONE, "answer", "")
    assert len(published.rows) == 1


@pytest.mark.django_db(transaction=True)
def test_reaper_classifies_the_committed_result_after_waiting_for_publication():
    make_run(count=1)
    published = Published()
    published.tick()
    row_id, task_id = published.rows[0]
    assert generation.claim(row_id, task_id)
    EvalRunRow.objects.filter(pk=row_id).update(expires_at=timezone.now() - timedelta(seconds=1))
    started, backend = threading.Event(), []

    def reap():
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                backend.append(cursor.fetchone()[0])
            started.set()
            return published.tick()
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            EvalRunRow.objects.select_for_update().get(pk=row_id)
            future = pool.submit(reap)
            assert started.wait(5)
            deadline = time.monotonic() + 5
            while True:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", backend)
                    if cursor.fetchone()[0]:
                        break
                assert time.monotonic() < deadline, "reaper never reached the publishing row"
                time.sleep(0.01)
            EvalRunRow.objects.filter(pk=row_id).update(output="retained answer")
        assert future.result(timeout=5)["expired"] == 1
    row = EvalRunRow.objects.get(pk=row_id)
    assert (row.state, row.output, row.error) == (EvalRunRow.State.DONE, "retained answer", "")
    assert len(published.rows) == 1


def test_last_completion_hands_the_run_to_scoring_exactly_once(limits):
    run = make_run(count=1)
    published = Published()
    published.tick()
    row_id, task_id = published.rows[0]
    generation.claim(row_id, task_id)
    generation.finish(row_id, task_id)

    published.tick()
    published.tick()

    assert len(published.scoring) == 1
    run_id, scoring_id = published.scoring[0]
    assert run_id == str(run.pk)
    assert generation.begin_scoring(run_id, scoring_id) is True
    assert generation.begin_scoring(run_id, scoring_id) is False


def test_many_runs_cannot_bypass_the_project_budget(settings):
    settings.EVAL_MAX_IN_FLIGHT = 12
    settings.EVAL_MAX_IN_FLIGHT_PER_PROJECT = 3
    settings.EVAL_MAX_IN_FLIGHT_PER_RUN = 2
    busy = Project.objects.create(name="flood", slug=uuid.uuid4().hex)
    for _ in range(30):
        make_run(count=10, project=busy)
    published = Published()
    assert published.tick()["admitted"] == 3
    quiet = make_run(count=2)
    assert published.tick()["admitted"] == 2
    assert EvalRunRow.objects.filter(run__project=busy, state__in=generation.IN_FLIGHT).count() == 3
    assert EvalRunRow.objects.filter(run=quiet, state__in=generation.IN_FLIGHT).count() == 2


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("mode", [EvalRun.Mode.RECORDED, EvalRun.Mode.GENERATE])
def test_dispatch_waits_for_all_source_rows_to_be_seeded(mode):
    project = Project.objects.create(name="starting", slug=uuid.uuid4().hex)
    dataset = frozen_dataset(project, EVAL_ROWS, contract="eval")
    run = EvalRun.objects.create(
        project=project,
        dataset=dataset,
        cell=dataset.active_cell,
        mode=mode,
        model_name="openai/gpt-5-mini",
    )
    started = threading.Event()
    backend = []

    def start():
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                backend.append(cursor.fetchone()[0])
            started.set()
            return runs.start(run.pk)
        finally:
            close_old_connections()

    published = Published()
    with ThreadPoolExecutor(max_workers=1) as executor:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("LOCK TABLE overbae_evalrunrow IN SHARE MODE")
            startup = executor.submit(start)
            assert started.wait(5)
            deadline = time.monotonic() + 5
            while True:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", backend)
                    if cursor.fetchone()[0]:
                        break
                assert time.monotonic() < deadline, "startup never reached row creation"
                time.sleep(0.01)
            published.tick()
            assert not published.rows and not published.scoring, (
                "dispatcher admitted an incompletely seeded run",
                published.rows,
                published.scoring,
            )
        assert startup.result(timeout=5) == ("generate" if mode == "generate" else "score")
    assert run.rows.count() == len(EVAL_ROWS)
    published.tick()
    if mode == EvalRun.Mode.GENERATE:
        assert len(published.rows) == len(EVAL_ROWS)
        assert not published.scoring
    else:
        assert len(published.scoring) == 1
        assert not published.rows
