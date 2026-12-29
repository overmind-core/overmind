"""A source reaches its dataset once, whatever its worker, its queue or its user does."""

from __future__ import annotations

import json
import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

import pandas as pd
import pytest
from django.db import close_old_connections, connection
from django.utils import timezone
from job_queue import land_sources, queued

from overbae.core.errors import DatasetError
from overbae.models import Cell, Dataset, DatasetImport, DatasetPipelineRun, Project
from overbae.services.datasets import (
    admission,
    dispatch,
    files,
    frames,
    imports,
    paths,
    store,
    workbench,
)
from overbae.tasks.cleanup_tmp import cleanup_uploads
from overbae.tasks.datasets import follow_landing, land

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("work-once")]

ROWS = b"passenger_id,survived\n1,0\n2,1\n"


@pytest.fixture
def project(tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path
    return Project.objects.create(name="Queued imports", slug=f"imports-{uuid.uuid4().hex[:10]}")


def upload(content=ROWS, filename="passengers.csv"):
    upload_id, _ = files.begin_upload(filename)
    files.append_chunk(upload_id, 0, content)
    files.inspect_upload(upload_id, size=files.upload_received(upload_id))
    return upload_id


def create_import(project, upload_id=None):
    dataset = dispatch.create_dataset(
        project=project,
        user=None,
        name="Passengers",
        source={"uploads": [upload_id or upload()]},
        intent="train",
    )
    return dataset, dataset.imports.get()


def started(run):
    """The import as the worker that took it holds it."""
    admission.dispatch()
    return imports.claim(run.pk, queued(land)[-1]["owner"])


def lapse(run):
    """The worker dies, its lease runs out, and admission looks again."""
    DatasetImport.objects.filter(pk=run.pk).update(
        lease_until=timezone.now() - timedelta(seconds=1)
    )
    admission.reconcile()


def refresh(*records):
    for record in records:
        record.refresh_from_db()


def test_a_source_commits_with_its_import_and_lands_once_with_its_original(project):
    upload_id = upload()
    dataset, run = create_import(project, upload_id)
    assert (dataset.state, run.state) == ("landing", "queued")
    assert queued(follow_landing) == [{"task_id": str(run.pk)}]
    land_sources()
    admission.dispatch()
    refresh(dataset, run)
    assert (dataset.state, run.state, run.owner) == ("idle", "complete", None)
    assert run.result == {"rows": 2, "cells": {str(dataset.pk): str(dataset.source.pk)}}
    assert dataset.operation["state"] == "completed"
    frame = store.read_frame(frames.of(dataset.source))
    assert frame["passenger_id"].tolist() == [1, 2] and frame["survived"].tolist() == [0, 1]
    assert not files.upload_data_path(upload_id).exists()
    [retained] = dataset.source_spec["sources"]
    assert paths.source_path(dataset.pk, retained["id"]).read_bytes() == ROWS


def test_pasted_rows_are_spooled_instead_of_stored_in_database_json(project):
    rows = [{"question": "one", "answer": "a"}, {"question": "two", "answer": "b"}]
    dataset = dispatch.create_dataset(
        project=project, user=None, name="Pasted", source={"rows": rows}
    )
    source = dataset.imports.get().inputs["source"]
    assert "rows" not in source
    [upload_id] = source["uploads"]
    lines = files.upload_data_path(upload_id).read_text().splitlines()
    assert [json.loads(line) for line in lines] == rows


def test_a_long_wait_is_not_a_failure_unless_a_limit_is_set(project, settings):
    dataset, run = create_import(project)
    limited, late = create_import(project)
    for waits, hours in ((run, 5), (late, 4)):
        old = timezone.now() - timedelta(hours=hours)
        DatasetImport.objects.filter(pk=waits.pk).update(queued_at=old)
    started(run)
    dataset.refresh_from_db()
    assert admission.status(dataset)["queue_seconds"] >= 5 * 60 * 60
    settings.DATASET_IMPORT_MAX_QUEUE_SECONDS = 60
    admission.reconcile()
    refresh(run, late, limited)
    assert run.state == "running"
    assert (late.state, late.failure_code, limited.state) == ("blocked", "queue_timeout", "error")
    settings.DATASET_IMPORT_MAX_QUEUE_SECONDS = 0
    imports.resume_dataset(limited)
    late.refresh_from_db()
    assert late.state == "queued" and late.source_manifest


def test_a_lost_import_runs_again_until_its_limit_and_its_old_owner_changes_nothing(project):
    upload_id = upload()
    dataset, run = create_import(project, upload_id)
    first = started(run)
    assert imports.claim(run.pk, first.owner) is None
    lapse(run)
    second = started(run)
    assert second.owner != first.owner
    imports.renew(first)
    imports.fail(first, "worker_timeout", "Late interruption")
    with pytest.raises(DatasetError) as caught, imports.publication(first):
        Dataset.objects.filter(pk=dataset.pk).update(name="Stale owner published")
    assert caught.value.code == "ownership_lost"
    refresh(dataset, run)
    assert (run.state, run.owner, run.lease_until) == ("running", second.owner, second.lease_until)
    assert (dataset.state, dataset.name) == ("landing", "Passengers")
    lapse(run)
    assert started(run).attempts == imports.MAX_ATTEMPTS
    lapse(run)
    refresh(dataset, run)
    assert (run.state, run.failure_code) == ("blocked", "attempts_exhausted")
    assert (dataset.state, dataset.operation["state"]) == ("error", "failed")
    assert files.upload_data_path(upload_id).exists() and not dataset.cells.exists()


def test_recovery_waits_for_a_publication_and_then_stops_both_halves_of_a_split(project):
    train, evaluation = dispatch.create_split(
        project=project,
        user=None,
        name="Passengers",
        source={"uploads": [upload()]},
        eval_percent=50,
        position="head",
    )
    run = train.imports.get()
    DatasetImport.objects.filter(pk=run.pk).update(attempts=imports.MAX_ATTEMPTS - 1)
    held = started(run)

    def recover():
        try:
            lapse(run)
        finally:
            connection.close()

    with (
        ThreadPoolExecutor(max_workers=1) as pool,
        pytest.raises(DatasetError, match="ownership changed"),
        imports.publication(held),
    ):
        pool.submit(recover).result(timeout=10)
        run.refresh_from_db()
        assert run.state == "running"
    admission.reconcile()
    refresh(run, train, evaluation)
    assert run.state == "blocked"
    assert train.state == evaluation.state == "error"
    assert train.operation["state"] == evaluation.operation["state"] == "failed"


def test_a_publishing_import_keeps_its_heartbeat_up_to_the_execution_limit(project):
    _dataset, run = create_import(project)
    held = started(run)
    rows = DatasetImport.objects.filter(pk=run.pk)

    def heartbeat():
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '500ms'")
            imports.renew(held)
        finally:
            connection.close()

    def lease_after_beat(**fields):
        rows.update(**fields)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(heartbeat).result(timeout=5)
        return rows.get().lease_until

    lapsed = timezone.now() - timedelta(seconds=1)
    soon = timezone.now() + timedelta(seconds=30)
    start = timezone.now() - timedelta(seconds=imports.EXECUTION_SECONDS - 60)
    assert lease_after_beat(started_at=start, lease_until=soon) == start + timedelta(
        seconds=imports.EXECUTION_SECONDS
    )
    rows.update(started_at=timezone.now(), lease_until=soon)
    with imports.publication(held):
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(heartbeat).result(timeout=5)
        assert rows.get().lease_until > soon + timedelta(minutes=4)
    rows.update(state="running", owner=held.owner)
    assert lease_after_beat(lease_until=lapsed) == lapsed


def test_a_blocked_import_keeps_its_source_and_resumes_from_it(project):
    upload_id = upload()
    folder = files.upload_dir(upload_id)
    old = (timezone.now() - timedelta(hours=25)).timestamp()
    os.utime(folder / "data", (old, old))
    files.inspect_upload(upload_id, size=len(ROWS))
    dataset, run = create_import(project, upload_id)
    imports.fail(started(run), "import_failed", "The parser stopped before publication.")
    os.utime(folder, (old, old))
    cleanup_uploads()
    dataset.refresh_from_db()
    assert dataset.state == "error" and imports.status(dataset)["can_resume"] is True
    assert imports.resume_dataset(dataset).state == "landing"
    with pytest.raises(DatasetError, match="No stopped source import"):
        imports.resume_dataset(dataset)
    land_sources()
    assert dataset.cells.get().rows == 2


def test_a_source_that_changed_after_it_was_queued_does_not_land(project):
    upload_id = upload()
    dataset, run = create_import(project, upload_id)
    files.upload_data_path(upload_id).write_bytes(b"source changed")
    land_sources()
    refresh(run, dataset)
    assert (run.state, run.failure_code) == ("blocked", "source_changed")
    assert admission.status(dataset)["state"] == "failed"
    assert dataset.state == "error" and not dataset.cells.exists()
    assert files.upload_data_path(upload_id).exists()


def test_a_worker_stopped_mid_import_records_worker_timeout(project, monkeypatch):
    dataset, run = create_import(project)

    def stop(*args, **kwargs):
        raise SystemExit

    monkeypatch.setattr(pd.DataFrame, "from_records", stop)
    with pytest.raises(SystemExit):
        land_sources()
    run.refresh_from_db()
    assert (run.state, run.failure_code) == ("blocked", "worker_timeout")
    assert imports.status(dataset)["can_resume"] is True


def test_a_document_read_cut_by_a_sandbox_restart_is_retried(project, settings):
    settings.SANDBOX_URL = "http://127.0.0.1:9"
    scanned = (Path(__file__).parent / "fixtures/documents/scanned.pdf").read_bytes()
    dataset, run = create_import(project, upload(scanned, "scanned.pdf"))
    land_sources()
    refresh(run, dataset)
    assert (run.state, dataset.state) == ("running", "landing")
    lapse(run)
    run.refresh_from_db()
    assert run.state == "admitted" and len(queued(land)) == 1


def test_an_attachment_whose_worker_died_stops_and_a_new_one_lands(project):
    dataset, _ = create_import(project)
    land_sources()
    dispatch.attach_source(dataset, None, {"uploads": [upload()]})
    run = dataset.imports.get(attachment=True)
    assert started(run) is not None
    lapse(run)
    refresh(run, dataset)
    assert (run.state, run.failure_code) == ("blocked", "worker_timeout")
    assert dataset.state == "error" and dataset.active_cell.rows == 2
    with pytest.raises(DatasetError, match="No stopped source import"):
        imports.resume_dataset(dataset)
    dispatch.attach_source(dataset, None, {"rows": [{"passenger_id": 3, "survived": 1}]})
    land_sources()
    dataset.refresh_from_db()
    assert dataset.state == "idle" and dataset.active_cell.rows == 3


@pytest.mark.parametrize("appended", [False, True])
def test_a_cancelled_import_publishes_nothing_and_frees_its_dataset(project, appended):
    dataset, run = create_import(project)
    if appended:
        land_sources()
        dispatch.attach_source(dataset, None, {"uploads": [upload()]})
        run = dataset.imports.get(attachment=True)
    held = started(run)
    workbench.cancel(dataset)
    with pytest.raises(DatasetError, match="ownership changed"), imports.publication(held):
        pass
    imports.fail(held, "cancelled", "Source import was cancelled.")
    refresh(run, dataset)
    assert (run.state, run.error) == ("cancelled", "")
    assert (dataset.state, dataset.operation["state"]) == ("idle", "cancelled")
    assert dataset.cells.count() == appended


def test_cancellation_and_import_claim_use_the_same_lock_order(project):
    dataset, run = create_import(project)
    admission.dispatch()
    [message] = queued(land)
    datasets_locked, cancellation_entered = threading.Event(), threading.Event()

    def claim():
        def observe(execute, sql, params, many, context):
            result = execute(sql, params, many, context)
            if 'FROM "overbae_dataset"' in sql and "FOR UPDATE" in sql:
                datasets_locked.set()
                assert cancellation_entered.wait(5)
            return result

        try:
            with connection.execute_wrapper(observe):
                return imports.claim(run.pk, message["owner"])
        finally:
            close_old_connections()

    def cancel():
        def observe(execute, sql, params, many, context):
            if 'FROM "overbae_dataset"' in sql and "FOR UPDATE" in sql:
                cancellation_entered.set()
            return execute(sql, params, many, context)

        try:
            with connection.execute_wrapper(observe):
                return workbench.cancel(dataset)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        publisher = executor.submit(claim)
        assert datasets_locked.wait(5)
        canceller = executor.submit(cancel)
        publisher.result(timeout=10)
        canceller.result(timeout=10)
    run.refresh_from_db()
    dataset.refresh_from_db()
    assert run.state == "cancelled"
    assert dataset.state == "idle"


def test_cancelling_a_landing_dataset_cancels_its_pipeline_runs(project):
    dataset, run = create_import(project)
    cell = Cell.objects.create(dataset=dataset, position=0)
    pipeline_run = DatasetPipelineRun.objects.create(dataset=dataset, source=cell, request_key="k")
    assert workbench.cancel(dataset) == 1
    run.refresh_from_db()
    pipeline_run.refresh_from_db()
    assert (run.state, pipeline_run.state) == ("cancelled", "cancelled")
