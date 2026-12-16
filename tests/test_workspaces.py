import io
import os
import sys
import threading
import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from conftest import frozen_dataset
from django.utils import timezone
from factories import make_project, make_user
from starlette.testclient import TestClient

from overbae.models import AssistantThread, BillingService, BillingTelemetry, WorkspaceSandbox
from overbae.services.assistant import threads
from overbae.services.workspaces import WorkspaceUnavailableError, conformance
from overbae.services.workspaces.modal_sandbox import ModalProvider
from overbae.services.workspaces.native import NativeProvider
from overbae.tasks import assistant as assistant_tasks
from sandbox import server

pytestmark = pytest.mark.covers("workspaces")

CONTAINED = sys.platform == "darwin" or os.environ.get("SANDBOX_CONTAINER_TESTS", "1") == "1"
contained = pytest.mark.skipif(
    not CONTAINED, reason="Requires the root sandbox container on an internal network"
)


@pytest.fixture(scope="module")
def provider(sandbox_server):
    return NativeProvider(*sandbox_server)


@pytest.mark.parametrize("check", conformance.CHECKS, ids=lambda check: check.__name__)
def test_native_provider_meets_the_contract(provider, check):
    check(provider)


@contained
@pytest.mark.parametrize("check", conformance.ISOLATED_CHECKS, ids=lambda check: check.__name__)
def test_native_provider_is_isolated(provider, check):
    check(provider)


@contained
def test_a_native_kernel_is_unprivileged_and_cannot_change_its_data(provider):
    provider.put_data("p1", "source.csv", io.BytesIO(b"a,b\n1,2\n"))
    try:
        result = provider.run(
            "p1",
            "c1",
            "import os\n"
            "assert os.getuid() >= 20000\n"
            "for attempt in (lambda: open('data/source.csv', 'a'),\n"
            "                lambda: open('data/new', 'w'),\n"
            "                lambda: os.listdir('../..')):\n"
            "    try:\n"
            "        attempt()\n"
            "    except OSError:\n"
            "        continue\n"
            "    raise AssertionError('allowed')\n"
            "open('data/source.csv').read()",
            20,
        )
        assert result.ok and result.output == "'a,b\\n1,2\\n'\n", result
    finally:
        provider.stop("p1", "c1")


def test_a_sandbox_without_workspaces_answers_reads_without_creating_them(tmp_path, monkeypatch):
    blocked = tmp_path / "file"
    blocked.write_text("")
    monkeypatch.setenv("SANDBOX_WORKSPACES", str(blocked / "workspaces"))
    monkeypatch.setenv("SANDBOX_TOKEN", "t")
    client = TestClient(server.app, headers={"Authorization": "Bearer t"})
    assert client.head("/v1/workspaces/p1/data/source.csv").status_code == 404
    assert client.get("/v1/workspaces/p1/kernels/c1/files/out.csv").status_code == 404
    assert client.delete("/v1/workspaces/p1").status_code == 204


@pytest.fixture
def modal_workspaces(db, settings, fake_modal):
    settings.MODAL_WORKSPACE_REGION = "eu"
    ModalProvider._sandboxes.clear()
    yield ModalProvider()
    ModalProvider._sandboxes.clear()


def started(provider, fake_modal, project):
    """The project's sandbox, started by copying a version in."""
    provider.put_data(project, f"{uuid.uuid4().hex}.parquet", io.BytesIO(b"rows"))
    (sandbox,) = fake_modal.running(f"overmind-ws-{uuid.UUID(project).hex}")
    return sandbox


def test_a_read_forget_or_stop_creates_no_modal_workspace(modal_workspaces, fake_modal):
    project = str(uuid.uuid4())
    assert not modal_workspaces.has_data(project, "a.parquet")
    modal_workspaces.forget(project, ["a.parquet"], ["c1"])
    modal_workspaces.stop(project, "c1")
    with pytest.raises(FileNotFoundError):
        modal_workspaces.read_file(project, "c1", "chart.png")
    assert fake_modal.sandboxes == {} and fake_modal.volumes == {}


# The workers' threads hold their own connections: their rows commit.
@pytest.mark.django_db(transaction=True)
def test_workers_that_start_a_project_together_share_one_modal_sandbox(
    modal_workspaces, fake_modal
):
    project = str(uuid.uuid4())
    workers = [
        threading.Thread(
            target=ModalProvider().put_data,
            args=(project, f"{n}.parquet", io.BytesIO(b"rows")),
        )
        for n in range(4)
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    (sandbox,) = fake_modal.running(f"overmind-ws-{uuid.UUID(project).hex}")
    assert all(modal_workspaces.has_data(project, f"{n}.parquet") for n in range(4))
    assert WorkspaceSandbox.objects.get().sandbox_id == sandbox.object_id


def test_a_modal_sandbox_starts_anywhere_when_the_region_has_no_room(modal_workspaces, fake_modal):
    fake_modal.full_regions.add("eu")
    project = str(uuid.uuid4())
    used = started(modal_workspaces, fake_modal, project)
    (tried,) = [s for s in fake_modal.sandboxes.values() if s is not used]
    assert tried.region == ["eu"] and tried.ended_at is not None and used.region is None
    assert WorkspaceSandbox.objects.get().sandbox_id == used.object_id


def test_a_modal_workspace_with_invalid_profile_cannot_serve_cells(modal_workspaces, fake_modal):
    fake_modal.runtime_ready = False
    project = str(uuid.uuid4())
    with pytest.raises(WorkspaceUnavailableError, match="manifest"):
        modal_workspaces.run(project, "cell", "open('output.txt', 'w').write('executed')", 20)
    assert not fake_modal.running(f"overmind-ws-{uuid.UUID(project).hex}")
    assert all(not sandbox.tags.get("runtime") for sandbox in fake_modal.sandboxes.values())


def test_a_modal_sandbox_of_an_earlier_release_is_replaced_with_its_files(
    modal_workspaces, fake_modal
):
    project = str(uuid.uuid4())
    old = started(modal_workspaces, fake_modal, project)
    old.tags["image"] = "earlier"
    ModalProvider._sandboxes.clear()
    new = started(modal_workspaces, fake_modal, project)
    assert new is not old and old.ended_at is not None
    assert new.mounts == old.mounts


def test_a_modal_copy_that_breaks_off_is_not_taken_as_copied(modal_workspaces, fake_modal):
    project = str(uuid.uuid4())
    fake_modal.copy_fails = True
    with pytest.raises(WorkspaceUnavailableError):
        modal_workspaces.put_data(project, "a.parquet", io.BytesIO(b"rows"))
    assert not modal_workspaces.has_data(project, "a.parquet")
    fake_modal.copy_fails = False
    modal_workspaces.put_data(project, "a.parquet", io.BytesIO(b"rows"))
    assert modal_workspaces.has_data(project, "a.parquet")


def test_a_modal_workspace_that_outlasts_its_removal_is_reported(modal_workspaces, fake_modal):
    project = str(uuid.uuid4())
    sandbox = started(modal_workspaces, fake_modal, project)
    sandbox.terminate = lambda **_: None
    with pytest.raises(WorkspaceUnavailableError):
        modal_workspaces.remove(project)
    del sandbox.terminate
    modal_workspaces.remove(project)
    assert fake_modal.volumes == {} and modal_workspaces.projects() == []


def test_a_modal_sandbox_that_cannot_be_prepared_serves_no_cell(modal_workspaces, fake_modal):
    project = str(uuid.uuid4())
    fake_modal.exec_answer = (1, "", "denied")
    with pytest.raises(WorkspaceUnavailableError):
        modal_workspaces.put_data(project, "a.parquet", io.BytesIO(b"rows"))
    (sandbox,) = fake_modal.sandboxes.values()
    assert sandbox.ended_at is not None
    assert WorkspaceSandbox.objects.get().sandbox_id == sandbox.object_id


@pytest.mark.covers("ledger")
def test_a_window_another_run_charged_meanwhile_is_not_charged_again(modal_workspaces, fake_modal):
    owner = make_user()
    sandbox = started(modal_workspaces, fake_modal, str(make_project(member=owner).pk))
    start = WorkspaceSandbox.objects.get().billed_until - timedelta(hours=1)
    sandbox.created_at = start
    WorkspaceSandbox.objects.update(billed_until=start)
    measure = sandbox._experimental_stats

    def measured_while_another_run_charges(*, since, until):
        WorkspaceSandbox.objects.update(billed_until=until)
        return measure(since=since, until=until)

    sandbox._experimental_stats = measured_while_another_run_charges
    assert modal_workspaces.bill() == 0
    assert not BillingTelemetry.objects.filter(service=BillingService.WORKSPACE).exists()


@pytest.mark.covers("ledger")
def test_a_modal_sandbox_is_charged_to_its_owner_once_for_each_window(modal_workspaces, fake_modal):
    owner = make_user()
    project = make_project(member=owner)
    sandbox = started(modal_workspaces, fake_modal, str(project.pk))
    start = WorkspaceSandbox.objects.get().billed_until - timedelta(hours=1)
    sandbox.created_at = start
    WorkspaceSandbox.objects.update(billed_until=start)

    fake_modal.unmeasured.add(sandbox.object_id)
    assert modal_workspaces.bill() == 0
    fake_modal.unmeasured.clear()
    assert modal_workspaces.bill() == 1
    assert modal_workspaces.bill() == 0
    (charge,) = BillingTelemetry.objects.filter(service=BillingService.WORKSPACE)
    seconds = int((WorkspaceSandbox.objects.get().billed_until - start).total_seconds())
    assert charge.user == owner and charge.project_id == project.pk
    assert -charge.amount == Decimal("0.0001") * seconds

    # It ended 20 minutes ago; usage arrives 10 minutes late.
    sandbox.terminate()
    sandbox.ended_at -= timedelta(minutes=20)
    WorkspaceSandbox.objects.update(billed_until=sandbox.ended_at - timedelta(minutes=30))
    assert modal_workspaces.bill() == 1
    assert not WorkspaceSandbox.objects.get().finished
    assert modal_workspaces.bill() == 0
    assert WorkspaceSandbox.objects.get().finished


@pytest.mark.covers("ledger")
def test_a_modal_sandbox_of_no_project_is_never_charged(modal_workspaces, fake_modal):
    sandbox = started(modal_workspaces, fake_modal, str(uuid.uuid4()))
    sandbox.created_at -= timedelta(hours=1)
    sandbox.terminate()
    sandbox.ended_at -= timedelta(minutes=30)
    WorkspaceSandbox.objects.update(billed_until=sandbox.created_at)
    modal_workspaces.bill()
    modal_workspaces.bill()
    assert WorkspaceSandbox.objects.get().finished and not BillingTelemetry.objects.exists()


def test_a_workspace_its_project_has_not_used_for_a_week_is_removed(db, provider):
    user = make_user()
    recent, old = (
        threads.open_thread(frozen_dataset(make_project(member=user), user=user)) for _ in range(2)
    )
    AssistantThread.objects.filter(pk=old.pk).update(updated_at=timezone.now() - timedelta(days=8))
    unused = str(uuid.uuid4())
    held = [str(recent.project_id), str(old.project_id), unused]
    try:
        for project in held:
            provider.put_data(project, "a.parquet", io.BytesIO(b"rows"))
        assert set(held) <= set(provider.projects())
        assistant_tasks.sweep_idle_workspaces()
        kept = set(provider.projects())
        assert str(recent.project_id) in kept
        assert str(old.project_id) not in kept and unused not in kept
    finally:
        for project in held:
            provider.remove(project)
