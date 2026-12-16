"""Durable imports must survive queue delay, delivery duplication and worker loss.

Concrete regressions: queue age was mistaken for worker execution age, broker
publication could strand an unbound source, a late message reported 'landed'
without importing, and cleanup could delete the only source after a failure.
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pandas as pd
import pytest
from django.db import close_old_connections, connection
from django.utils import timezone

from overbae.core.errors import DatasetError
from overbae.models import (
    Cell,
    Dataset,
    DatasetImport,
    DatasetLandingWork,
    DatasetPipelineRun,
    Project,
)
from overbae.services.datasets import admission, dispatch, files, imports, workbench
from overbae.tasks import datasets as dataset_tasks
from overbae.tasks.cleanup_tmp import cleanup_uploads

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("work-once")]


@pytest.fixture
def imported_source(tmp_path, settings, monkeypatch):
    settings.MEDIA_ROOT = tmp_path
    project = Project.objects.create(name="Queued imports", slug=f"imports-{uuid.uuid4().hex[:10]}")
    upload_id, filename = files.begin_upload("passengers.csv")
    files.append_chunk(upload_id, 0, b"passenger_id,survived\n1,0\n2,1\n")
    files.inspect_upload(upload_id, size=files.upload_received(upload_id))
    deliveries = []
    monkeypatch.setattr(
        dataset_tasks.land, "apply_async", lambda **kwargs: deliveries.append(kwargs)
    )
    return project, upload_id, filename, deliveries


def create_import(imported_source):
    project, upload_id, _filename, _deliveries = imported_source
    dataset = dispatch.create_dataset(
        project=project,
        user=None,
        name="Passengers",
        source={"uploads": [upload_id]},
    )
    run = DatasetImport.objects.get(dataset=dataset)
    return dataset, run


def test_source_and_task_receipt_exist_before_broker_publication(imported_source, monkeypatch):
    project, upload_id, _filename, deliveries = imported_source

    def publish(**delivery):
        dataset = Dataset.objects.get(pk=delivery["kwargs"]["dataset_id"])
        run = DatasetImport.objects.get(pk=delivery["task_id"], dataset=dataset)
        assert run.state == "queued"
        assert run.inputs["source"] == {"uploads": [upload_id]}
        assert run.dataset_id == dataset.pk and run.queued_at is not None
        deliveries.append(delivery)

    monkeypatch.setattr(dataset_tasks.land, "apply_async", publish)
    dataset = dispatch.create_dataset(
        project=project, user=None, name="Passengers", source={"uploads": [upload_id]}
    )
    assert dataset.state == "landing" and len(deliveries) == 1


def test_broker_failure_keeps_recoverable_source_and_same_task_identity(
    imported_source, monkeypatch
):
    from overbae.services.datasets import imports

    def unavailable(**kwargs):
        raise ConnectionError("offline test broker")

    monkeypatch.setattr(dataset_tasks.land, "apply_async", unavailable)
    dataset, run = create_import(imported_source)
    assert dataset.state == "landing"
    assert run.state == "queued" and run.failure_code == "dispatch_failed"
    assert files.upload_data_path(imported_source[1]).exists()

    deliveries = []
    monkeypatch.setattr(
        dataset_tasks.land, "apply_async", lambda **kwargs: deliveries.append(kwargs)
    )
    DatasetImport.objects.filter(pk=run.pk).update(
        next_publish_at=timezone.now() - timedelta(seconds=1)
    )
    imports.publish(run.pk)
    run.refresh_from_db()
    assert deliveries[0]["task_id"] == str(run.pk)
    assert deliveries[0]["kwargs"] == run.inputs


def test_queue_age_does_not_count_as_execution_age(imported_source, settings):
    settings.DATASET_IMPORT_MAX_QUEUE_SECONDS = 90 * 60
    dataset, run = create_import(imported_source)
    old = timezone.now() - timedelta(minutes=66)
    Dataset.objects.filter(pk=dataset.pk).update(updated_at=old)
    DatasetImport.objects.filter(pk=run.pk).update(
        created_at=old,
        updated_at=old,
        queued_at=old,
    )
    dataset_tasks.reap_stuck_runs()
    dataset.refresh_from_db()
    run.refresh_from_db()
    assert dataset.state == "landing" and dataset.error == ""
    assert run.state == "queued"


def test_duplicate_delivery_cannot_claim_an_owned_import(imported_source):
    from overbae.services.datasets import imports

    dataset, run = create_import(imported_source)
    claim = imports.claim(run.pk)
    assert claim is not None
    assert imports.claim(run.pk) is None
    run.refresh_from_db()
    assert run.state == "running" and run.owner == claim.owner
    assert run.started_at is not None
    assert run.inputs["source"] == {"uploads": [imported_source[1]]}


def test_claim_starts_a_new_execution_clock_after_long_queue_wait(imported_source):
    from overbae.services.datasets import imports

    dataset, run = create_import(imported_source)
    old = timezone.now() - timedelta(minutes=66)
    Dataset.objects.filter(pk=dataset.pk).update(updated_at=old)
    assert imports.claim(run.pk) is not None
    dataset_tasks.reap_stuck_runs()
    dataset.refresh_from_db()
    assert dataset.state == "landing"
    assert dataset.updated_at > old


def test_an_import_whose_worker_died_is_requeued_and_its_old_owner_fenced(imported_source):
    from overbae.services.datasets import imports

    dataset, run = create_import(imported_source)
    deliveries = imported_source[3]
    dead = imports.claim(run.pk)
    assert dead is not None
    lapsed = timezone.now() - timedelta(seconds=1)
    DatasetImport.objects.filter(pk=run.pk).update(lease_until=lapsed)
    published = len(deliveries)
    imports.reconcile()
    run.refresh_from_db()
    dataset.refresh_from_db()
    assert (run.state, dataset.state) == ("queued", "landing")
    assert len(deliveries) == published + 1
    with pytest.raises(DatasetError) as caught, imports.publication(dead):
        pass
    assert caught.value.code == "ownership_lost"
    assert imports.claim(run.pk) is not None


def test_an_import_that_keeps_losing_its_worker_is_blocked_with_its_source(
    imported_source, monkeypatch
):
    from overbae.services.datasets import imports

    dataset, run = create_import(imported_source)
    for _ in range(imports.MAX_ATTEMPTS):
        assert imports.claim(run.pk) is not None
        DatasetImport.objects.filter(pk=run.pk).update(
            lease_until=timezone.now() - timedelta(seconds=1)
        )
        imports.reconcile()
    run.refresh_from_db()
    dataset.refresh_from_db()
    assert run.state == "blocked" and run.failure_code == "worker_timeout"
    assert dataset.state == "error"
    assert files.upload_data_path(imported_source[1]).exists()


def test_stale_import_cannot_write_or_publish_landing_progress(imported_source, monkeypatch):
    from overbae.services.datasets import imports

    dataset, run = create_import(imported_source)
    assert imports.claim(run.pk) is not None
    stale = DatasetImport.objects.get(pk=run.pk)
    original_spec = dataset.source_spec
    DatasetImport.objects.filter(pk=run.pk).update(owner=uuid.uuid4())
    published = []
    monkeypatch.setattr(imports.events, "publish", lambda *args: published.append(args))
    imports._read_parts(stale, [dataset], imports._landing_progress(stale, [dataset]))
    dataset.refresh_from_db()
    assert dataset.source_spec == original_spec
    assert published == []

    run.refresh_from_db()
    imports._read_parts(run, [dataset], imports._landing_progress(run, [dataset]))
    dataset.refresh_from_db()
    assert dataset.source_spec["landing_progress"]["completed"] == 1
    assert published


def test_a_live_import_renews_its_lease_only_up_to_the_execution_limit(imported_source):
    from overbae.services.datasets import imports

    _dataset, run = create_import(imported_source)
    live = imports.claim(run.pk)
    imports.renew(live)
    run.refresh_from_db()
    assert run.lease_until > timezone.now() + timedelta(seconds=imports.LEASE_SECONDS - 5)
    started = timezone.now() - timedelta(seconds=imports.EXECUTION_SECONDS)
    DatasetImport.objects.filter(pk=run.pk).update(started_at=started)
    imports.renew(live)
    run.refresh_from_db()
    assert run.lease_until <= started + timedelta(
        seconds=imports.EXECUTION_SECONDS + imports.LEASE_GRACE_SECONDS
    )


def test_old_owner_cannot_publish_after_import_is_resumed(imported_source):
    from overbae.services.datasets import imports

    dataset, run = create_import(imported_source)
    old_claim = imports.claim(run.pk)
    imports.fail(old_claim, "The first attempt stopped.")
    imports.resume(run.pk)
    new_claim = imports.claim(run.pk)
    assert new_claim is not None and new_claim.owner != old_claim.owner
    with pytest.raises(DatasetError) as caught, imports.publication(old_claim):
        Dataset.objects.filter(pk=dataset.pk).update(name="Stale owner published")
    assert caught.value.code == "ownership_lost"
    dataset.refresh_from_db()
    assert dataset.name == "Passengers"
    run.refresh_from_db()
    assert run.owner == new_claim.owner


def test_failed_import_source_survives_upload_cleanup(imported_source):
    from overbae.services.datasets import imports

    dataset, run = create_import(imported_source)
    claim = imports.claim(run.pk)
    imports.fail(claim, "The parser stopped before publication.")
    upload = files.upload_dir(imported_source[1])
    old = (timezone.now() - timedelta(hours=25)).timestamp()
    os.utime(upload / "data", (old, old))
    os.utime(upload, (old, old))
    cleanup_uploads()
    assert (upload / "data").exists()
    run.refresh_from_db()
    assert run.state == "blocked"
    assert run.inputs["source"]["uploads"] == [imported_source[1]]


def test_queue_budget_blocks_visibly_and_resume_keeps_exact_source(imported_source, settings):
    from overbae.services.datasets import imports

    settings.DATASET_IMPORT_MAX_QUEUE_SECONDS = 60
    dataset, run = create_import(imported_source)
    old = timezone.now() - timedelta(minutes=2)
    DatasetImport.objects.filter(pk=run.pk).update(
        created_at=old,
        updated_at=old,
        queued_at=old,
    )
    imports.reconcile()
    run.refresh_from_db()
    dataset.refresh_from_db()
    assert run.state == "blocked" and run.failure_code == "queue_timeout"
    assert dataset.state == "error"
    assert imports.claim(run.pk) is None
    assert files.upload_data_path(imported_source[1]).exists()
    imports.resume(run.pk)
    run.refresh_from_db()
    assert run.state == "queued"
    assert run.inputs["source"] == {"uploads": [imported_source[1]]}
    assert imports.claim(run.pk) is not None


def test_pasted_rows_are_spooled_instead_of_stored_in_database_json(imported_source):
    project, _upload_id, _filename, _deliveries = imported_source
    rows = [{"question": "one", "answer": "a"}, {"question": "two", "answer": "b"}]
    dataset = dispatch.create_dataset(
        project=project, user=None, name="Pasted", source={"rows": rows}
    )
    run = DatasetImport.objects.get(dataset=dataset)
    source = run.inputs["source"]
    assert "rows" not in source
    assert len(source["uploads"]) == 1
    path = files.upload_data_path(source["uploads"][0])
    assert [json.loads(line) for line in path.read_text().splitlines()] == rows


def test_split_outputs_share_one_durable_import(imported_source):
    project, upload_id, _filename, deliveries = imported_source
    train, evaluation = dispatch.create_split(
        project=project,
        user=None,
        name="Passengers",
        source={"uploads": [upload_id]},
        eval_percent=50,
        position="head",
    )
    run = DatasetImport.objects.get(dataset=train)
    train.refresh_from_db()
    evaluation.refresh_from_db()
    assert run.evaluation_id == evaluation.pk
    assert run.inputs["split"]["eval_dataset_id"] == str(evaluation.pk)
    assert len(deliveries) == 1


def test_real_csv_lands_once_and_retains_original_without_automatic_preparation(
    imported_source, monkeypatch
):
    from overbae.services.datasets import imports, paths, store

    dataset, run = create_import(imported_source)
    result = imports.execute(str(run.pk), run.inputs)
    assert result == {"status": "ok", "rows": 2}
    dataset.refresh_from_db()
    run.refresh_from_db()
    assert dataset.state == "idle" and run.state == "complete"
    assert dataset.cells.count() == 1
    frame = store.read_frame(paths.cell_path(dataset.pk, dataset.source.pk))
    assert frame["passenger_id"].tolist() == [1, 2]
    assert frame["survived"].tolist() == [0, 1]
    assert not files.upload_data_path(imported_source[1]).exists()
    retained = dataset.source_spec["sources"][0]
    assert (
        paths.source_path(dataset.pk, retained["id"]).read_bytes()
        == b"passenger_id,survived\n1,0\n2,1\n"
    )
    assert imports.execute(str(run.pk), run.inputs) == {"status": "complete"}
    assert dataset.cells.count() == 1


def test_existing_run_action_resumes_blocked_source_import(imported_source, monkeypatch):
    from overbae.services.datasets import imports

    dataset, run = create_import(imported_source)
    claim = imports.claim(run.pk)
    imports.fail(claim, "The worker stopped before publication.")
    dataset.refresh_from_db()
    assert dataset.state == "error" and dataset.source is None
    dataset = imports.resume_dataset(dataset)
    run.refresh_from_db()
    assert dataset.state == "landing" and run.state == "queued"
    assert imports.execute(str(run.pk), run.inputs) == {"status": "ok", "rows": 2}


@pytest.mark.parametrize("expired", [False, True])
def test_resume_recovers_a_dead_worker_only_after_its_lease_lapses(imported_source, expired):
    dataset, run = create_import(imported_source)
    old_claim = imports.claim(run.pk)
    DatasetLandingWork.objects.create(
        id=run.pk, project=dataset.project, dataset=dataset, inputs=run.inputs, state="failed"
    )
    if not expired:
        assert imports.status(dataset)["can_resume"] is False
        with pytest.raises(DatasetError, match="No stopped source import"):
            imports.resume_dataset(dataset)
        run.refresh_from_db()
        assert run.state == "running" and run.owner == old_claim.owner
        return
    DatasetImport.objects.filter(pk=run.pk).update(
        lease_until=timezone.now() - timedelta(seconds=1)
    )
    assert imports.status(dataset)["can_resume"] is True
    imports.resume_dataset(dataset)
    new_claim = imports.claim(run.pk)
    imports.fail(old_claim, "Late interruption", code="worker_timeout")
    run.refresh_from_db()
    assert run.state == "running" and run.owner == new_claim.owner
    assert files.upload_data_path(imported_source[1]).exists()
    assert not dataset.cells.exists()


def test_a_worker_stopped_mid_import_records_worker_timeout(imported_source, monkeypatch):
    dataset, run = create_import(imported_source)

    def stop(*args, **kwargs):
        raise SystemExit

    monkeypatch.setattr(pd.DataFrame, "from_records", stop)
    with pytest.raises(SystemExit):
        imports.execute(str(run.pk), run.inputs)
    run.refresh_from_db()
    assert (run.state, run.failure_code) == ("blocked", "worker_timeout")
    assert imports.status(dataset)["can_resume"] is True


def test_adopting_an_existing_message_does_not_publish_again(imported_source):
    from overbae.services.datasets import imports

    project, upload_id, _filename, deliveries = imported_source
    dataset = Dataset.objects.create(
        project=project,
        name="Legacy",
        state="error",
        error="The worker stopped before this finished.",
    )
    inputs = {
        "dataset_id": str(dataset.pk),
        "source": {"uploads": [upload_id]},
        "user_id": None,
        "infer_capability": True,
    }
    run = imports.queue_landing_receipt(dataset, uuid.uuid4(), inputs, published=True)
    imports.reconcile()
    dataset.refresh_from_db()
    assert dataset.state == "landing" and run.published_at is not None
    assert run.inputs == inputs and not deliveries


def test_legacy_error_delivery_preserves_source_without_restarting(imported_source):
    from overbae.services.datasets import imports

    project, upload_id, _filename, deliveries = imported_source
    dataset = Dataset.objects.create(
        project=project,
        name="Legacy",
        state="error",
        error="The worker stopped before this finished.",
    )
    task_id = str(uuid.uuid4())
    inputs = {
        "dataset_id": str(dataset.pk),
        "source": {"uploads": [upload_id]},
        "user_id": None,
        "infer_capability": True,
    }
    assert imports.execute(task_id, inputs) == {"status": "blocked"}
    dataset.refresh_from_db()
    run = DatasetImport.objects.get(pk=task_id)
    assert dataset.state == "error" and dataset.source is None
    assert run.failure_code == "legacy_interrupted"
    assert files.upload_data_path(upload_id).exists() and not deliveries


def test_receipt_adoption_cannot_be_overwritten_by_a_stale_reaper(imported_source):
    import queue
    import time
    from concurrent.futures import ThreadPoolExecutor

    from django.db import connection, transaction

    from overbae.services.datasets import imports

    project, upload_id, _filename, _deliveries = imported_source
    dataset = Dataset.objects.create(project=project, name="Legacy queued")
    Dataset.objects.filter(pk=dataset.pk).update(updated_at=timezone.now() - timedelta(minutes=66))
    backend_ids = queue.Queue()

    def reap_on_another_connection():
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                backend_ids.put(cursor.fetchone()[0])
            return dataset_tasks.reap_stuck_runs()
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=1) as executor:
        with transaction.atomic():
            Dataset.objects.select_for_update().get(pk=dataset.pk)
            future = executor.submit(reap_on_another_connection)
            backend_id = backend_ids.get(timeout=5)
            deadline = time.monotonic() + 5
            while not future.done():
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_blocking_pids(%s)", [backend_id])
                    if cursor.fetchone()[0]:
                        break
                assert time.monotonic() < deadline, (
                    "The watchdog neither finished nor reached the held row"
                )
                time.sleep(0.01)
            inputs = {
                "dataset_id": str(dataset.pk),
                "source": {"uploads": [upload_id]},
                "user_id": None,
                "infer_capability": True,
            }
            imports.queue_landing_receipt(dataset, uuid.uuid4(), inputs, published=True)
        future.result(timeout=5)
    dataset.refresh_from_db()
    assert dataset.state == "landing" and dataset.error == ""


def test_late_broker_ack_cannot_acknowledge_a_resumed_import(imported_source, monkeypatch):
    from overbae.services.datasets import imports

    project, upload_id, _filename, deliveries = imported_source

    def publish(**kwargs):
        deliveries.append(kwargs)
        if len(deliveries) == 2:
            raise ConnectionError("resumed import was not acknowledged")
        run = DatasetImport.objects.get(pk=kwargs["task_id"])
        claim = imports.claim(run.pk)
        imports.fail(claim, "The delivered worker stopped.")
        imports.resume(run.pk)
        # The first message's acknowledgment arrives after the resumed publish failed.

    monkeypatch.setattr(dataset_tasks.land, "apply_async", publish)
    dataset = dispatch.create_dataset(
        project=project, user=None, name="Delayed ack", source={"uploads": [upload_id]}
    )
    run = DatasetImport.objects.get(dataset=dataset)
    assert len(deliveries) == 2
    assert run.state == "queued" and run.published_at is None
    assert run.failure_code == "dispatch_failed"


def test_fair_queue_wait_is_not_a_worker_failure_without_an_explicit_wait_budget(imported_source):
    from overbae.models import DatasetLandingWork
    from overbae.services.datasets import admission, imports

    dataset, run = create_import(imported_source)
    work = admission.enqueue(run.inputs, run.pk)
    old = timezone.now() - timedelta(hours=4)
    DatasetImport.objects.filter(pk=run.pk).update(queued_at=old)
    DatasetLandingWork.objects.filter(pk=work.pk).update(queued_at=old)
    assert imports.reconcile() == {"processed": 0}
    messages = []
    admission.reconcile(lambda **message: messages.append(message))
    result = dataset_tasks.land.apply(
        kwargs=messages[0]["kwargs"], task_id=messages[0]["task_id"], headers=messages[0]["headers"]
    ).get()
    assert result == {"status": "ok", "rows": 2}
    dataset.refresh_from_db()
    work.refresh_from_db()
    assert dataset.state == "idle" and dataset.source.rows == 2
    assert work.state == "finished"
    assert admission.status(dataset)["queue_seconds"] >= 4 * 60 * 60


def test_failed_fair_import_retains_source_and_never_reports_finished(imported_source):
    from overbae.services.datasets import admission

    dataset, run = create_import(imported_source)
    work = admission.enqueue(run.inputs, run.pk)
    messages = []
    admission.dispatch(lambda **message: messages.append(message))
    files.upload_data_path(imported_source[1]).write_bytes(b"source changed")
    result = dataset_tasks.land.apply(
        kwargs=messages[0]["kwargs"], task_id=messages[0]["task_id"], headers=messages[0]["headers"]
    ).get()
    work.refresh_from_db()
    dataset.refresh_from_db()
    assert result["status"] == "failed"
    assert work.state == "failed" and work.error
    assert dataset.operation["state"] == "failed"
    assert dataset.state == "error" and not dataset.cells.exists()
    assert files.upload_data_path(imported_source[1]).exists()


def test_cancelled_fair_import_is_cancelled_in_its_execution_receipt(imported_source):
    from overbae.services.datasets import admission, operations

    dataset, run = create_import(imported_source)
    work = admission.enqueue(run.inputs, run.pk)
    admission.dispatch(lambda **message: None)
    work.refresh_from_db()
    assert admission.claim(work.pk, work.owner)
    operations.cancel(dataset.pk)
    admission.finish(
        work.pk, work.owner, {"status": "failed", "error": "Source import was cancelled."}
    )
    work.refresh_from_db()
    dataset.refresh_from_db()
    assert work.state == "cancelled" and not work.error
    assert dataset.operation["state"] == "cancelled"
    assert not dataset.cells.exists()


def test_recovery_repairs_a_missing_execution_finish_after_actual_publication(imported_source):
    from overbae.models import DatasetLandingWork
    from overbae.services.datasets import admission

    dataset, run = create_import(imported_source)
    work = admission.enqueue(run.inputs, run.pk)
    messages = []
    admission.dispatch(lambda **message: messages.append(message))
    dataset_tasks.land.apply(
        kwargs=messages[0]["kwargs"], task_id=messages[0]["task_id"], headers=messages[0]["headers"]
    ).get()
    DatasetLandingWork.objects.filter(pk=work.pk).update(
        state="running", lease_until=timezone.now() - timedelta(seconds=1), finished_at=None
    )
    admission.reconcile(lambda **message: pytest.fail("Replayed a published source"))
    work.refresh_from_db()
    dataset.refresh_from_db()
    assert work.state == "finished" and not work.error
    assert dataset.state == "idle" and dataset.operation["state"] == "completed"
    assert dataset.cells.count() == 1 and dataset.source.rows == 2


def test_rolling_deploy_accepts_dataset_inserts_without_ocr_language_field(imported_source):
    from django.db import connection

    dataset, _ = create_import(imported_source)
    legacy_id = uuid.uuid4()
    columns = [
        field.column
        for field in Dataset._meta.local_concrete_fields
        if field.name not in {"id", "ocr_languages"}
    ]
    names = ", ".join(connection.ops.quote_name(name) for name in columns)
    table = connection.ops.quote_name(Dataset._meta.db_table)
    with connection.cursor() as cursor:
        cursor.execute(
            f'INSERT INTO {table} ("id", {names}) SELECT %s, {names} FROM {table} WHERE "id" = %s',
            [legacy_id, dataset.pk],
        )
    assert Dataset.objects.get(pk=legacy_id).ocr_languages == []


def test_cancellation_and_import_claim_use_the_same_lock_order(imported_source):
    dataset, run = create_import(imported_source)
    receipt_locked, cancellation_entered = threading.Event(), threading.Event()

    def claim():
        def observe(execute, sql, params, many, context):
            result = execute(sql, params, many, context)
            if '"overbae_datasetimport"' in sql and "FOR UPDATE" in sql:
                receipt_locked.set()
                assert cancellation_entered.wait(5)
            return result

        try:
            with connection.execute_wrapper(observe):
                return imports.claim(run.pk)
        finally:
            close_old_connections()

    def cancel():
        def observe(execute, sql, params, many, context):
            if '"overbae_datasetimport"' in sql and "FOR UPDATE" in sql:
                cancellation_entered.set()
            return execute(sql, params, many, context)

        try:
            with connection.execute_wrapper(observe):
                return workbench.cancel(dataset)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        publisher = executor.submit(claim)
        assert receipt_locked.wait(5)
        canceller = executor.submit(cancel)
        publisher.result(timeout=10)
        canceller.result(timeout=10)
    run.refresh_from_db()
    dataset.refresh_from_db()
    assert run.state == "cancelled"
    assert dataset.state == "idle"


def test_cancelling_a_landing_dataset_cancels_its_pipeline_runs(imported_source):
    dataset, run = create_import(imported_source)
    cell = Cell.objects.create(dataset=dataset, position=0)
    pipeline_run = DatasetPipelineRun.objects.create(dataset=dataset, source=cell, request_key="k")
    assert workbench.cancel(dataset) == 1
    run.refresh_from_db()
    pipeline_run.refresh_from_db()
    assert (run.state, pipeline_run.state) == ("cancelled", "cancelled")


@pytest.mark.parametrize("recovers", [True, False])
@pytest.mark.parametrize("worker_lost", [True, False])
def test_landing_failure_before_import_claim_has_bounded_recovery(
    imported_source, recovers, worker_lost
):
    dataset, run = create_import(imported_source)
    work = admission.enqueue(run.inputs, run.pk)
    messages = []
    admission.dispatch(lambda **message: messages.append(message))
    for _ in range(1 if recovers else imports.MAX_ATTEMPTS):
        work.refresh_from_db()
        assert work.finished_at is None
        assert admission.claim(work.pk, work.owner)
        if worker_lost:
            DatasetLandingWork.objects.filter(pk=work.pk).update(
                lease_until=timezone.now() - timedelta(seconds=1)
            )
        else:
            admission.finish(work.pk, work.owner)
        messages.clear()
        admission.reconcile(lambda **message: messages.append(message))
    if recovers:
        assert len(messages) == 1 and messages[0]["task_id"] == str(run.pk)
        result = dataset_tasks.land.apply(
            kwargs=messages[0]["kwargs"],
            task_id=messages[0]["task_id"],
            headers=messages[0]["headers"],
        ).get()
        assert result == {"status": "ok", "rows": 2}
        assert dataset.cells.count() == 1
    else:
        assert not messages
        run.refresh_from_db()
        assert run.state == "blocked" and run.failure_code == "attempts_exhausted"
        assert not dataset.cells.exists()
