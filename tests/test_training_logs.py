from types import SimpleNamespace

import modal
import pytest
from asgiref.sync import async_to_sync
from conftest import frozen_dataset
from factories import make_project, make_user
from mcp_fixtures import call_tool
from rest_framework.test import APIClient

from overbae.models import APIToken, FinetuningJob, FinetuningJobEvent
from overbae.services import training_logs
from overbae.services.mcp.context import MCPContext

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("measured-facts")]


@pytest.fixture
def run(fake_modal):
    user = make_user()
    project = make_project(member=user)
    dataset = frozen_dataset(project, contract="train")
    fake_modal.deploy("logs", "train", lambda: None)
    call = modal.Function.from_name("logs", "train").spawn()
    job = FinetuningJob.objects.create(
        project=project,
        dataset=dataset,
        cell=dataset.active_cell,
        base_model="Qwen/Qwen3.5-0.8B",
        provider="modal",
        status="running",
        remote_job_id=f"run:{call.object_id}",
        triggered_by=user,
    )
    FinetuningJobEvent.objects.create(job=job, message="Data uploaded")
    client = APIClient()
    client.force_authenticate(user)
    return job, call, client


def test_execution_log_reads_the_run_output_and_survives_provider_failure(run):
    job, call, client = run
    call.log_entries = [SimpleNamespace(message="\x1b[32mStep 1/100\x1b[0m\n")]
    response = client.get(f"/api/finetuning-jobs/{job.pk}/execution-log/")
    assert response.status_code == 200
    assert "Data uploaded" in response.data["output"]
    assert "\x1b[32mStep 1/100" in response.data["output"]
    assert not response.data["unavailable"]
    context = MCPContext(
        user=job.triggered_by,
        project=job.project,
        token=APIToken(scope={"scope": "project", "permission": ["read"]}),
    )
    result = call_tool(
        "inspect_training_progress", {"job": str(job.pk), "include_logs": True}, context
    )
    assert not result.isError
    assert result.structuredContent["progress"]["execution_log"] == response.data
    call.unreachable = TimeoutError("provider unavailable")
    response = client.get(f"/api/finetuning-jobs/{job.pk}/execution-log/")
    assert response.data["unavailable"] and response.data["output"] == "Data uploaded"


def test_execution_log_is_project_scoped_and_never_takes_a_client_call_id(run):
    job, call, client = run
    call.log_entries = [SimpleNamespace(message="private output")]
    client.force_authenticate(make_user())
    response = client.get(f"/api/finetuning-jobs/{job.pk}/execution-log/?stream=true")
    assert response.status_code == 404


def test_execution_log_bounds_output_and_marks_omitted_entries(run):
    job, call, _ = run
    call.log_entries = [SimpleNamespace(message=f"line {i}\n") for i in range(250)]
    result = async_to_sync(training_logs.snapshot)(training_logs.context(job))
    assert result["truncated"] and "line 0\n" not in result["output"]
    assert "line 249\n" in result["output"]
    call.log_entries = [SimpleNamespace(message="界" * 30000)]
    result = async_to_sync(training_logs.snapshot)(training_logs.context(job))
    assert result["truncated"] and len(result["output"].encode()) <= 65536


def test_execution_log_stream_delivers_terminal_snapshot(run):
    job, call, client = run
    job.status = "succeeded"
    job.save(update_fields=["status"])
    call.log_entries = [SimpleNamespace(message="Saved checkpoint\n")]
    response = client.get(f"/api/finetuning-jobs/{job.pk}/execution-log/?stream=true")

    async def consume():
        return b"".join([chunk async for chunk in response.streaming_content]).decode()

    body = async_to_sync(consume)()
    assert '"type": "log"' in body and "Saved checkpoint" in body
    assert '"status": "succeeded"' in body


def test_live_steps_accept_only_complete_worker_records_and_recheck_access(run):
    job, call, client = run
    call.log_entries = [
        SimpleNamespace(
            message='Step 99/100\n\r 7%|██| 7/100 [00:01, 3.2it/s]BT_PROGRESS {"step":'
        ),
        SimpleNamespace(message='7,"total_steps":100}\nBT_PROGRESS {"step":8,"total_steps":100}\n'),
        SimpleNamespace(message='BT_PROGRESS {"step":101,"total_steps":100}\n'),
        SimpleNamespace(message='BT_PROGRESS {"step":true,"total_steps":100}\n'),
        SimpleNamespace(message="BT_PROGRESS {bad json}\nBT_PROGRESS []\n"),
        SimpleNamespace(message='BT_PROGRESS {"step":9,"total_steps":100}'),
    ]
    response = client.get(f"/api/finetuning-jobs/{job.pk}/live-progress/")

    async def consume():
        return b"".join([chunk async for chunk in response.streaming_content]).decode()

    body = async_to_sync(consume)()
    assert '"step": 7' in body and '"step": 8' in body
    assert '"step": 9' not in body and '"step": 101' not in body
    assert body.count('"type": "step"') == 2
    job.refresh_from_db()
    assert not job.progress

    response = client.get(f"/api/finetuning-jobs/{job.pk}/live-progress/")
    job.status = "cancelled"
    job.save(update_fields=["status"])
    assert '"type": "step"' not in async_to_sync(consume)()

    client.force_authenticate(make_user())
    assert client.get(f"/api/finetuning-jobs/{job.pk}/live-progress/").status_code == 404
