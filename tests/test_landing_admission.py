import uuid
from datetime import timedelta

import pytest
from django.utils import timezone
from factories import make_project
from job_queue import queued

from overbae.core.errors import DatasetError
from overbae.models import Dataset, DatasetLandingWork
from overbae.services.datasets import admission
from overbae.tasks.datasets import land

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("capacity")]


def queue(project):
    dataset = Dataset.objects.create(project=project, name="pending", state="landing")
    inputs = {"dataset_id": str(dataset.pk), "source": {"rows": [{"value": 1}]}}
    return admission.enqueue(inputs, uuid.uuid4())


def test_lost_started_import_is_fenced_without_replay_and_other_projects_keep_capacity(settings):
    settings.DATASET_LANDING_MAX_IN_FLIGHT = 2
    noisy, quiet = make_project(), make_project()
    first, later, other = queue(noisy), queue(noisy), queue(quiet)
    admission.dispatch()
    messages = queued(land)
    assert {x["task_id"] for x in messages} == {str(first.pk), str(other.pk)}
    first.refresh_from_db()
    other.refresh_from_db()
    assert admission.claim(first.pk, first.owner)
    assert not admission.claim(first.pk, first.owner)
    assert admission.claim(other.pk, other.owner)
    DatasetLandingWork.objects.filter(pk=first.pk).update(
        lease_until=timezone.now() - timedelta(seconds=1)
    )
    admission.reconcile()
    first.refresh_from_db()
    other.refresh_from_db()
    later.refresh_from_db()
    assert first.state == "failed" and other.state == "running"
    assert later.state == "admitted" and queued(land)[-1]["task_id"] == str(later.pk)
    land(str(first.pk), str(first.owner))
    assert not first.dataset.cells.exists()


def test_an_admission_that_waited_too_long_is_given_a_new_owner():
    work = queue(make_project())
    admission.dispatch()
    DatasetLandingWork.objects.filter(pk=work.pk).update(
        lease_until=timezone.now() - timedelta(seconds=1)
    )
    admission.reconcile()
    old, new = queued(land)
    assert not admission.claim(work.pk, old["owner"])
    assert admission.claim(work.pk, new["owner"])
    admission.finish(work.pk, old["owner"])
    work.refresh_from_db()
    assert work.state == "running"


def test_repeated_task_identity_preserves_its_receipt_and_rejects_changed_inputs():
    work = queue(make_project())
    assert admission.enqueue(work.inputs, work.pk).pk == work.pk
    with pytest.raises(DatasetError, match="changed"):
        admission.enqueue({**work.inputs, "source": {"rows": [{"value": 2}]}}, work.pk)
    assert DatasetLandingWork.objects.count() == 1


def test_admission_fills_the_compute_processes_up_to_the_configured_ceiling(settings):
    settings.DATASET_LANDING_MAX_IN_FLIGHT = 4
    interactive = ["compute-interactive"]
    settings.WORKER_COMPUTE = [interactive] * 6
    for _ in range(6):
        queue(make_project())
    assert admission.dispatch()["admitted"] == 4
    settings.WORKER_COMPUTE = [interactive, interactive, ["compute-batch"]]
    assert admission.dispatch()["admitted"] == 0
    assert DatasetLandingWork.objects.filter(state="waiting").count() == 2


def test_only_an_explicit_resumed_source_receipt_can_requeue_terminal_admission():
    from overbae.models import DatasetImport

    work = queue(make_project())
    DatasetLandingWork.objects.filter(pk=work.pk).update(state="failed", owner=uuid.uuid4())
    work.refresh_from_db()
    old_owner = work.owner
    assert admission.enqueue(work.inputs, work.pk).state == "failed"
    DatasetImport.objects.create(
        pk=work.pk,
        dataset=work.dataset,
        inputs=work.inputs,
        state="queued",
        queued_at=timezone.now(),
    )
    resumed = admission.enqueue(work.inputs, work.pk)
    assert resumed.state == "waiting" and resumed.owner is None
    admission.dispatch()
    messages = queued(land)
    assert messages[0]["task_id"] == str(work.pk)
    assert not admission.claim(work.pk, old_owner)
    assert admission.claim(work.pk, messages[0]["owner"])


def test_split_recovery_skips_publishing_rows_then_stops_both_members_without_replay():
    import threading

    from django.db import close_old_connections, transaction

    project = make_project()
    primary = Dataset.objects.create(project=project, name="train", state="landing")
    evaluation = Dataset.objects.create(project=project, name="eval", state="landing")
    work = admission.enqueue(
        {
            "dataset_id": str(primary.pk),
            "source": {"rows": [{"value": 1}]},
            "split": {"eval_dataset_id": str(evaluation.pk)},
        },
        uuid.uuid4(),
    )
    admission.dispatch()
    work.refresh_from_db()
    assert admission.claim(work.pk, work.owner)
    DatasetLandingWork.objects.filter(pk=work.pk).update(
        lease_until=timezone.now() - timedelta(seconds=1)
    )
    locked, release = threading.Event(), threading.Event()

    def publication():
        close_old_connections()
        try:
            with transaction.atomic():
                Dataset.objects.select_for_update().get(pk=primary.pk)
                locked.set()
                assert release.wait(10)
        finally:
            close_old_connections()

    thread = threading.Thread(target=publication)
    thread.start()
    assert locked.wait(5)
    try:
        admission.reconcile()
        work.refresh_from_db()
        assert work.state == "running"
    finally:
        release.set()
        thread.join(timeout=5)
    assert not thread.is_alive()
    admission.reconcile()
    work.refresh_from_db()
    primary.refresh_from_db()
    evaluation.refresh_from_db()
    assert work.state == "failed"
    assert primary.state == evaluation.state == "error"
    assert primary.operation["state"] == evaluation.operation["state"] == "failed"
    assert len(queued(land)) == 1
    assert not primary.cells.exists() and not evaluation.cells.exists()


def test_publication_allows_its_independent_heartbeat_and_still_rejects_expired_ownership():
    from concurrent.futures import ThreadPoolExecutor

    from django.db import close_old_connections, connection, transaction

    work = queue(make_project())
    admission.dispatch()
    work.refresh_from_db()
    assert admission.claim(work.pk, work.owner)
    deadline = timezone.now() + timedelta(seconds=60)
    DatasetLandingWork.objects.filter(pk=work.pk).update(lease_until=deadline)

    def heartbeat():
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '500ms'")
            admission.renew(work.pk, work.owner)
        finally:
            connection.close()

    with (
        ThreadPoolExecutor(max_workers=1) as pool,
        admission.owned(work.pk, work.owner),
        transaction.atomic(),
    ):
        Dataset.objects.select_for_update().get(pk=work.dataset_id)
        admission.check_current()
        pool.submit(heartbeat).result(timeout=5)
        work.refresh_from_db()
        assert work.lease_until > deadline
        admission.check_current()
        DatasetLandingWork.objects.filter(pk=work.pk).update(
            lease_until=timezone.now() - timedelta(seconds=1)
        )
        with pytest.raises(DatasetError, match="ownership expired"):
            admission.check_current()


def admitted_upload(filename, content):
    from overbae.models import DatasetImport
    from overbae.services.datasets import dispatch, files

    upload_id, _ = files.begin_upload(filename)
    files.append_chunk(upload_id, 0, content)
    files.inspect_upload(upload_id, size=files.upload_received(upload_id))
    dataset = dispatch.create_dataset(
        project=make_project(), user=None, name="P", source={"uploads": [upload_id]}, intent="train"
    )
    return dataset, DatasetImport.objects.get(dataset=dataset), upload_id


def lapse(run):
    from overbae.models import DatasetImport

    lapsed = timezone.now() - timedelta(seconds=1)
    DatasetLandingWork.objects.filter(pk=run.pk).update(lease_until=lapsed)
    DatasetImport.objects.filter(pk=run.pk).update(lease_until=lapsed)


def test_a_lost_upload_retries_under_a_new_owner_until_its_attempt_limit():
    from overbae.services.datasets import files, imports

    dataset, run, upload_id = admitted_upload(
        "passengers.csv", b"passenger_id,survived\n1,0\n2,1\n"
    )
    admission.dispatch()
    messages = queued(land)
    for attempt in range(1, imports.MAX_ATTEMPTS + 1):
        owner = queued(land)[-1]["owner"]
        assert admission.claim(run.pk, owner)
        assert imports.claim(run.pk) is not None
        lapse(run)
        admission.reconcile()
        run.refresh_from_db()
        dataset.refresh_from_db()
        if attempt < imports.MAX_ATTEMPTS:
            assert (run.state, dataset.state) == ("queued", "landing")
            assert len(queued(land)) == attempt + 1
    assert run.state == "blocked" and run.failure_code == "attempts_exhausted"
    assert dataset.state == "error"
    assert DatasetLandingWork.objects.get(pk=run.pk).state == "failed"
    assert files.upload_data_path(upload_id).exists()
    land(**messages[0])
    assert not dataset.cells.exists()


def test_a_document_read_cut_by_a_sandbox_restart_is_retried(settings):
    from pathlib import Path

    settings.SANDBOX_URL = "http://127.0.0.1:9"
    scanned = (Path(__file__).parent / "fixtures/documents/scanned.pdf").read_bytes()
    dataset, run, _ = admitted_upload("scanned.pdf", scanned)
    admission.dispatch()
    messages = queued(land)
    [message] = messages
    land(**message)
    run.refresh_from_db()
    dataset.refresh_from_db()
    assert (run.state, dataset.state) == ("running", "landing")
    lapse(run)
    admission.reconcile()
    run.refresh_from_db()
    assert run.state == "queued" and len(queued(land)) == 2
