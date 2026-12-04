import json
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from asgiref.sync import async_to_sync
from django.utils import timezone
from factories import make_user
from fakes.modal import FakeCall
from test_training_execution import execution_setup

from modal_shared.modelfam import serve_image_key
from overbae.core.errors import InputValidationError
from overbae.models import APIToken, DeployedModel, FinetuningJob, TrainingCheckpoint
from overbae.services import (
    deployment,
    inference_requests,
    serving_lease,
    training_execution,
    training_supervisor,
)
from overbae.services.mcp.context import MCPContext, bind_context
from overbae.services.mcp.resources import read_resource
from overbae.tasks.inference_controller import reconcile_deployments

pytestmark = [pytest.mark.django_db, pytest.mark.covers("work-once")]


@pytest.fixture
def deployed(serving):
    job, values = execution_setup()
    DeployedModel.objects.filter(finetuning_job=job).delete()
    execution = training_execution.begin(job, **values)
    execution.state = "succeeded"
    execution.monitoring = {
        "final_assessment": {"state": "completed", "result": {"outcome": "improved"}}
    }
    execution.save(update_fields=["state", "monitoring"])
    checkpoint = TrainingCheckpoint.objects.create(
        job=job,
        key="1:10",
        attempt=1,
        step=10,
        state="available",
        identity="a" * 64,
        verification={"reload_verified": True},
        selected=True,
    )
    job.base_model = "Qwen/Qwen3-8B"
    job.provider = "modal"
    job.status = "deploying"
    job.remote_job_id = "run:call"
    job.result = {"checkpoint": "preserved", "checkpoint_selection": checkpoint.key}
    job.save()
    return deployment.ensure_training_deployment(str(job.pk))


def test_deployment_creation_and_retry_wait_for_terminal_monitor_assessment(deployed):
    execution = deployed.finetuning_job.executions.get()
    execution.monitoring = {"final_assessment": {"state": "queued"}}
    execution.save(update_fields=["monitoring"])
    deployed.status = "failed"
    deployed.save(update_fields=["status"])
    assert deployment.ensure_training_deployment(str(execution.job_id)) is None
    with pytest.raises(InputValidationError, match="assessment_pending"):
        deployment.retry_deployment(deployed.pk)
    deployed.refresh_from_db()
    assert deployed.status == "failed"
    execution.monitoring = {
        "final_assessment": {"state": "completed", "result": {"outcome": "inconclusive"}}
    }
    execution.save(update_fields=["monitoring"])
    assert deployment.ensure_training_deployment(str(execution.job_id)).pk == deployed.pk
    assert DeployedModel.objects.filter(finetuning_job_id=execution.job_id).count() == 1


@pytest.mark.parametrize("checkpoint_available", [True, False])
def test_unavailable_assessment_settles_without_deploying(
    deployed, fake_modal, checkpoint_available
):
    job = deployed.finetuning_job
    deployed.delete()
    execution = job.executions.get()
    execution.monitoring = {}
    execution.limits["max_reviews"] = 0
    execution.save(update_fields=["monitoring", "limits"])
    if not checkpoint_available:
        TrainingCheckpoint.objects.filter(job=job).delete()
    retained = dict(job.result)
    assert training_supervisor.inspect(execution) is None
    execution.refresh_from_db()
    assert execution.monitoring["final_assessment"]["state"] == "blocked"

    reconcile_deployments()
    job.refresh_from_db()
    assert job.status == ("succeeded" if checkpoint_available else "failed")
    assert job.completed_at is not None
    assert all(job.result[key] == value for key, value in retained.items())
    handoff = job.result["model_handoff"]
    assert handoff["state"] == "unavailable"
    assert handoff["reason"] == (
        "assessment_unavailable" if checkpoint_available else "checkpoint_unverified"
    )
    assert not DeployedModel.objects.filter(finetuning_job=job).exists()
    assert fake_modal.spawns() == []
    settled_at, settled_result = job.completed_at, job.result
    reconcile_deployments()
    job.refresh_from_db()
    assert (job.completed_at, job.result) == (settled_at, settled_result)


@pytest.mark.parametrize("assessment", ["queued", "blocked"])
def test_unfinished_handoff_preserves_active_deployment(deployed, assessment):
    execution = deployed.finetuning_job.executions.get()
    execution.monitoring = {"final_assessment": {"state": assessment}}
    execution.save(update_fields=["monitoring"])
    assert deployment.ensure_training_deployment(str(execution.job_id)) is None
    deployed.refresh_from_db()
    deployed.finetuning_job.refresh_from_db()
    assert deployed.status == "queued"
    assert deployed.finetuning_job.status == "deploying"
    assert deployed.finetuning_job.completed_at is None


def advance(row):
    DeployedModel.objects.filter(pk=row.pk).update(deployment_next_poll_at=timezone.now())
    deployment.advance_deployment(row.pk)
    row.refresh_from_db()


def warming(row, fake_modal, **call):
    DeployedModel.objects.filter(pk=row.pk).update(
        deployment_stage="warm",
        status="warming",
        deployment_call_id="fc-warm",
        weights_path="/weights/base",
        adapter_path="/weights/.adapters/ft-test",
        lora_rank=32,
        inference_url="https://inference.test",
    )
    row.refresh_from_db()
    return fake_modal.adopt("fc-warm", "pre_warm", **call)


def at_stage(row, fake_modal, stage: str, **call):
    DeployedModel.objects.filter(pk=row.pk).update(
        deployment_stage=stage, deployment_call_id=f"fc-{stage}"
    )
    return fake_modal.adopt(f"fc-{stage}", stage, **call)


def test_replacement_worker_reconnects_to_boot_without_launching_gpu_work(deployed, fake_modal):
    original = dict(deployed.finetuning_job.result)
    boot = warming(deployed, fake_modal)
    DeployedModel.objects.filter(pk=deployed.pk).update(
        deployment_claim=uuid.uuid4(),
        deployment_claim_until=timezone.now() - timedelta(seconds=1),
    )
    advance(deployed)
    assert deployed.deployment_call_id == "fc-warm"
    boot.state = "done"
    advance(deployed)

    assert deployed.status == "ready"
    assert fake_modal.spawns() == []
    assert deployed.finetuning_job.result == original
    assert deployed.adapter_path == "/weights/.adapters/ft-test"


def test_one_claim_launches_one_operation(deployed, fake_modal):
    def reenter(**_):
        deployment.advance_deployment(deployed.pk)
        return {}

    fake_modal.deploy("overmind-register", "fetch_base_model", reenter, held=True)
    advance(deployed)

    assert fake_modal.spawns() == ["fetch_base_model"]
    [launched] = fake_modal.calls.values()
    launched.run()
    assert deployed.deployment_call_id == launched.object_id
    assert deployed.deployment_claim is None


def test_missing_serving_app_leaves_a_retryable_failure(deployed, monkeypatch):
    from modal.exception import NotFoundError

    def missing(_deployed):
        raise NotFoundError("app not found")

    monkeypatch.setattr(deployment, "spawn_operation", missing)
    advance(deployed)
    assert deployed.status == "failed"
    assert deployed.deployment_dispatching is False
    assert deployed.deployment_call_id == ""
    assert deployed.error_message == "Serving app for this training release is not deployed."
    deployment.retry_deployment(deployed.pk)
    deployed.refresh_from_db()
    assert deployed.status == "queued"
    assert deployed.error_message == ""


def test_unacknowledged_submission_never_blindly_relaunches(deployed, fake_modal):
    DeployedModel.objects.filter(pk=deployed.pk).update(deployment_dispatching=True)
    advance(deployed)
    advance(deployed)
    assert deployed.status == "failed"
    assert fake_modal.spawns() == []
    with pytest.raises(ValueError, match="unresolved"):
        deployment.retry_deployment(deployed.pk)


def test_late_acknowledgement_is_retained_for_cancellation(deployed, fake_modal):
    def fail_meanwhile(**_):
        DeployedModel.objects.filter(pk=deployed.pk).update(
            status="failed", deployment_claim=None, deployment_claim_until=None
        )
        return {}

    fake_modal.deploy("overmind-register", "fetch_base_model", fail_meanwhile)
    advance(deployed)

    [launched] = fake_modal.calls
    assert deployed.deployment_call_id == launched
    assert deployed.deployment_cancel_pending


def test_superseded_generation_cannot_publish_ready(deployed, fake_modal):
    def supersede():
        DeployedModel.objects.filter(pk=deployed.pk).update(
            deployment_generation=uuid.uuid4(), status="deleted"
        )

    warming(deployed, fake_modal, state="done", on_get=supersede)
    advance(deployed)
    assert deployed.status == "deleted"
    assert deployed.deployed_at is None


def test_cancellation_during_poll_cannot_publish_ready(deployed, fake_modal):
    def cancel_job():
        FinetuningJob.objects.filter(pk=deployed.finetuning_job_id).update(status="cancelled")

    warming(deployed, fake_modal, state="done", on_get=cancel_job)
    advance(deployed)
    assert deployed.status == "cancelled"
    assert deployed.deployed_at is None
    deployed.finetuning_job.refresh_from_db()
    assert deployed.finetuning_job.status == "cancelled"


def test_confirmed_failures_have_a_durable_retry_budget(deployed, fake_modal):
    deadline = deployed.deployment_deadline
    for _ in range(deployment.MAX_ATTEMPTS):
        at_stage(deployed, fake_modal, "base", state="failed", error=RuntimeError("OOM"))
        DeployedModel.objects.filter(pk=deployed.pk).update(deployment_call_id="fc-base")
        advance(deployed)
        assert deployed.deployment_deadline == deadline
    assert deployed.status == "failed"
    assert "Retry limit" in deployed.error_message
    for _ in range(3):
        advance(deployed)
    assert fake_modal.spawns() == []
    deployed.finetuning_job.refresh_from_db()
    assert deployed.finetuning_job.status == "succeeded"


def test_warm_failure_revalidates_base_before_retry(deployed, fake_modal):
    warming(deployed, fake_modal, state="failed", error=RuntimeError("boot failed"))
    advance(deployed)
    assert deployed.deployment_stage == "base"
    assert deployed.deployment_attempts == 2
    assert 25 < (deployed.deployment_next_poll_at - timezone.now()).total_seconds() <= 30
    assert deployed.adapter_path
    assert deployed.weights_path


def test_an_unreachable_provider_keeps_the_handle_and_the_budget(deployed, fake_modal):
    warming(deployed, fake_modal, unreachable=ConnectionError("offline"))
    advance(deployed)
    assert deployed.deployment_call_id == "fc-warm"
    assert deployed.deployment_attempts == 1
    assert deployed.status == "warming"


def test_deadline_stops_remote_operation_without_losing_weights(deployed, fake_modal):
    warming(deployed, fake_modal)
    DeployedModel.objects.filter(pk=deployed.pk).update(
        deployment_deadline=timezone.now() - timedelta(seconds=1)
    )
    advance(deployed)
    assert deployed.status == "failed"
    assert deployed.deployment_cancel_pending

    advance(deployed)
    assert [call for call, _ in fake_modal.cancelled] == ["fc-warm"]
    assert not deployed.deployment_cancel_pending
    assert deployed.weights_path == "/weights/base"


def test_complete_adapter_pipeline_persists_every_stage(deployed, fake_modal):
    with patch("overbae.services.finetuning_eval.tick_job_evals") as tick:
        seen = []
        for _ in range(8):
            if deployed.status == "ready":
                break
            seen.append(deployed.deployment_stage)
            advance(deployed)
        assert deployed.status == "ready"
        advance(deployed)

    assert seen == ["base", "base", "weights", "register", "warm"]
    assert fake_modal.spawns() == [
        "fetch_base_model",
        "sync_modal_checkpoint_to_s3",
        "publish_adapter",
        "InferenceAPIServer.register_model",
        "pre_warm",
    ]
    assert deployed.quantization == "bf16"
    assert deployed.adapter_path == "/weights/.adapters/" + deployed.model_id
    assert deployed.lora_rank == 16
    tick.assert_called_once()


def test_decision_checkpoint_deploys_and_verifies_without_chat_registration(
    deployed, fake_modal, monkeypatch
):
    job = deployed.finetuning_job
    deployed.delete()
    job.status = "deploying"
    job.hyperparameters = {"objective": "decision_cross_entropy"}
    job.result = {
        **job.result,
        "artifact_identity": "a" * 64,
        "reload_verification": {
            "decisions": 32,
            "max_absolute_error": 0,
            "tolerance": 0.0001,
            "weight_reload": "exact",
        },
    }
    job.effective_configuration = {
        "parameters": {"MAX_LENGTH": "4096"},
        "gpu_type": "H100",
        "gpu_count": 1,
    }
    job.save()
    monkeypatch.setenv("MODAL_ENVIRONMENT", "test")
    row = deployment.ensure_training_deployment(str(job.pk))
    assert deployment.ensure_training_deployment(str(job.pk)).pk == row.pk
    assert row.inference_contract == "decision"
    assert row.checkpoint_hash == "a" * 64
    runtime = row.serving_runtime["app"]
    fake_modal.deploy(
        runtime,
        "publish",
        lambda **_: {
            "weights_path": "/weights/.decisions/" + "a" * 64,
            "artifact_identity": "a" * 64,
        },
    )
    fake_modal.deploy(
        runtime, "pre_warm", lambda **_: {"verified": True, "artifact_identity": "a" * 64}
    )
    seen = []
    for _ in range(8):
        if row.status == "ready":
            break
        seen.append(row.deployment_stage)
        advance(row)
    assert seen == ["base", "base", "weights", "warm"]
    assert row.status == "ready"
    assert row.quantization == "bf16"
    assert row.gpu_type == "H100"
    assert row.adapter_path == ""
    assert row.inference_url == f"/api/deployed-models/{row.pk}/inference/"
    assert fake_modal.spawns() == [
        "fetch_base_model",
        "sync_modal_checkpoint_to_s3",
        "publish",
        "pre_warm",
    ]
    advance(row)
    job.refresh_from_db()
    assert job.status == "succeeded"
    assert job.result["artifact_identity"] == "a" * 64


def test_decision_deployment_does_not_accept_unverified_serving_result(deployed, fake_modal):
    DeployedModel.objects.filter(pk=deployed.pk).update(
        inference_contract="decision",
        checkpoint_hash="a" * 64,
        serving_runtime={"app": "decision-serving-test", "environment": "overmind-dev"},
    )
    at_stage(deployed, fake_modal, "warm", state="done", result={"verified": False})
    advance(deployed)
    assert deployed.status != "ready"
    assert deployed.deployed_at is None
    assert "invalid result" in deployed.error_message


@pytest.mark.parametrize("adapter", [False, True])
def test_boot_always_verifies_persisted_adapter(deployed, fake_modal, adapter):
    warming(deployed, fake_modal)
    if not adapter:
        DeployedModel.objects.filter(pk=deployed.pk).update(adapter_path="")
    DeployedModel.objects.filter(pk=deployed.pk).update(deployment_call_id="")
    advance(deployed)

    [(_, name, _, kwargs)] = [entry for entry in fake_modal.log if entry[0] == "spawn"]
    assert name == "pre_warm"
    assert kwargs["adapter"] == ((deployed.model_id, ".adapters/ft-test") if adapter else None)
    assert kwargs["lora_rank"] == (32 if adapter else 0)


@pytest.mark.parametrize("remote_failed", [False, True])
def test_provider_must_confirm_failure_before_new_attempt(fake_modal, remote_failed):
    secret = RuntimeError("secret provider details")
    if remote_failed:
        fake_modal.adopt("fc-x", state="failed", error=secret)
        assert deployment.poll_operation("fc-x") == ("failed", "Remote operation failed.")
    else:
        fake_modal.adopt("fc-x", unreachable=secret)
        with pytest.raises(RuntimeError):
            deployment.poll_operation("fc-x")


def test_controller_recovers_training_and_baseline_on_same_tick(deployed):
    baseline = DeployedModel.objects.create(
        project=deployed.project, model_id="base--qwen", status="warming"
    )
    with patch("overbae.tasks.model_deployment.advance_model_deployment.delay") as enqueue:
        assert reconcile_deployments() == 2
    assert {call.kwargs["deployment_id"] for call in enqueue.call_args_list} == {
        str(deployed.pk),
        str(baseline.pk),
    }


def test_retry_resets_generation_only_on_explicit_request(deployed):
    old_generation = deployed.deployment_generation
    DeployedModel.objects.filter(pk=deployed.pk).update(status="failed", deployment_attempts=3)
    deployment.ensure_training_deployment(str(deployed.finetuning_job_id))
    deployed.refresh_from_db()
    assert deployed.status == "failed"
    retried = deployment.retry_deployment(deployed.pk)
    assert retried.deployment_generation != old_generation
    assert retried.deployment_attempts == 1
    assert retried.status == "queued"
    DeployedModel.objects.filter(pk=deployed.pk).update(status="failed")
    with pytest.raises(InputValidationError):
        deployment.retry_deployment(deployed.pk, expected_generation=old_generation)
    deployed.refresh_from_db()
    assert deployed.status == "failed"
    assert deployed.deployment_generation == retried.deployment_generation


def test_retry_of_a_leased_decision_deployment_keeps_where_it_is_served(deployed, monkeypatch):
    monkeypatch.setenv("MODAL_ENVIRONMENT", "serving-test")
    lease = {
        "assignment": str(uuid.uuid4()),
        "allocation": "first",
        "deadline": (timezone.now() + timedelta(hours=1)).isoformat(),
    }
    DeployedModel.objects.filter(pk=deployed.pk).update(
        status="failed",
        inference_contract="decision",
        serving_runtime={
            "environment": "serving-test",
            "archive_call_id": "fc-old",
            "lease": lease,
        },
    )
    retried = deployment.retry_deployment(deployed.pk, lease={**lease, "allocation": "second"})
    # Every later step names this environment; the previous attempt's calls are gone.
    assert retried.serving_runtime["environment"] == "serving-test"
    assert retried.serving_runtime["lease"]["allocation"] == "second"
    assert "archive_call_id" not in retried.serving_runtime


def test_a_serving_lease_counts_its_duration_from_when_the_deployment_is_ready(
    deployed, fake_modal
):
    boot = warming(deployed, fake_modal)
    admitted = timezone.now()
    lease = {
        "assignment": str(uuid.uuid4()),
        "allocation": "first",
        **serving_lease.admitted(180, admitted, admitted + timedelta(hours=4)),
    }
    # Three minutes of serving do not have to cover the minutes a deployment takes to start.
    assert timezone.datetime.fromisoformat(lease["deadline"]) - admitted > timedelta(minutes=30)
    DeployedModel.objects.filter(pk=deployed.pk).update(serving_runtime={"lease": lease})
    boot.result = {
        "status": 200,
        "body": json.dumps(
            {"choices": [{"message": {"content": "ready"}, "finish_reason": "stop"}]}
        ),
    }
    boot.state = "done"
    advance(deployed)
    assert deployed.status == "ready"
    serves = timezone.datetime.fromisoformat(deployed.serving_runtime["lease"]["deadline"])
    assert timedelta(seconds=170) < serves - timezone.now() <= timedelta(seconds=180)


def test_baseline_notifies_all_waiting_jobs_without_training_link(deployed):
    job = deployed.finetuning_job
    baseline = DeployedModel.objects.create(
        project=deployed.project,
        model_id="base--test",
        status="ready",
        deployment_stage="ready",
        deployment_notify=True,
    )
    baseline.deployment_waiters.add(job)
    with patch("overbae.services.finetuning_eval.tick_job_evals") as tick:
        advance(baseline)
    tick.assert_called_once()
    assert tick.call_args.args[0].pk == job.pk
    assert not baseline.deployment_notify


def test_notification_is_retried_after_worker_failure(deployed):
    DeployedModel.objects.filter(pk=deployed.pk).update(status="ready", deployment_notify=True)
    with patch(
        "overbae.services.finetuning_eval.tick_job_evals",
        side_effect=[RuntimeError("broker down"), []],
    ) as tick:
        advance(deployed)
        assert deployed.deployment_notify
        advance(deployed)
    assert tick.call_count == 2
    assert not deployed.deployment_notify


def test_merged_weights_and_baseline_preserve_actual_quantization(deployed, fake_modal):
    FinetuningJob.objects.filter(pk=deployed.finetuning_job_id).update(provider="nebius")
    at_stage(
        deployed,
        fake_modal,
        "weights",
        state="done",
        result={"weights_path": "/weights/private", "quantization": "bf16", "num_parameters": 100},
    )
    advance(deployed)
    assert deployed.deployment_stage == "register"
    assert deployed.quantization == "bf16"
    assert not deployed.is_lora
    assert deployed.adapter_path == ""


def test_failed_baseline_does_not_reset_budget_for_same_waiter(deployed):
    job = deployed.finetuning_job
    baseline = DeployedModel.objects.create(
        project=job.project,
        model_id=deployment.base_model_slug(deployment.get_hf_base(job.base_model)),
        status="failed",
        deployment_stage="warm",
        deployment_attempts=3,
    )
    baseline.deployment_waiters.add(job)
    with (
        patch("overbae.services.finetuning_eval.job_wants_evals", return_value=True),
        patch("overbae.services.finetuning_eval.baseline_needs_base_deploy", return_value=True),
    ):
        for _ in range(3):
            deployment.ensure_baseline_deployment(str(job.pk))
    baseline.refresh_from_db()
    assert baseline.status == "failed"
    assert baseline.deployment_attempts == 3


@pytest.mark.parametrize("status", ["ready", "warming"])
def test_shared_baseline_resizes_after_the_existing_operation_finishes(deployed, status):
    job = deployed.finetuning_job
    baseline = DeployedModel.objects.create(
        project=job.project,
        model_id=deployment.base_model_slug(deployment.get_hf_base(job.base_model)),
        status=status,
        deployment_stage="ready" if status == "ready" else "warm",
        max_model_len=4096,
        inference_url="https://inference.test",
    )
    generation = baseline.deployment_generation
    with (
        patch("overbae.services.finetuning_eval.job_wants_evals", return_value=True),
        patch("overbae.services.finetuning_eval.baseline_needs_base_deploy", return_value=True),
        patch("overbae.services.finetuning_eval.tick_job_evals") as tick,
    ):
        deployment.ensure_baseline_deployment(str(job.pk))
        baseline.refresh_from_db()
        if status == "warming":
            assert baseline.status == "warming"
            assert baseline.max_model_len == 4096
            assert baseline.deployment_generation == generation
            DeployedModel.objects.filter(pk=baseline.pk).update(
                status="ready", deployment_stage="ready", deployment_notify=True
            )
            advance(baseline)
    baseline.refresh_from_db()
    assert baseline.status == "queued"
    assert baseline.max_model_len == deployed.max_model_len
    assert baseline.deployment_generation != generation
    tick.assert_not_called()


def test_cancellation_acknowledgement_must_be_terminal_before_retry(deployed, fake_modal):
    boot = warming(deployed, fake_modal)
    boot.children.append(FakeCall(fake_modal, "gpu", lambda: None, (), {}, True))
    DeployedModel.objects.filter(pk=deployed.pk).update(
        status="failed", deployment_cancel_pending=True
    )
    advance(deployed)
    assert deployed.deployment_cancel_pending
    with pytest.raises(ValueError, match="unresolved"):
        deployment.retry_deployment(deployed.pk)


def test_stage_progress_preserves_training_metrics_without_duplicate_activity(deployed, fake_modal):
    job = deployed.finetuning_job
    FinetuningJob.objects.filter(pk=job.pk).update(progress={"train_loss": 0.4})
    warming(deployed, fake_modal)
    advance(deployed)
    advance(deployed)
    job.refresh_from_db()
    assert job.progress["train_loss"] == 0.4
    assert job.progress["deployment"]["label"] == "Booting and verifying"
    assert len(job.progress["activity"]) == 1


def test_baseline_progress_reaches_waiters_without_changing_training_deployment(
    deployed, fake_modal
):
    job = deployed.finetuning_job
    FinetuningJob.objects.filter(pk=job.pk).update(status="running", progress={"train_loss": 0.4})
    baseline = DeployedModel.objects.create(
        project=job.project,
        model_id="base--progress",
        deployment_stage="warm",
        deployment_call_id="fc-baseline",
        status="warming",
    )
    fake_modal.adopt("fc-baseline", "pre_warm")
    baseline.deployment_waiters.add(job)
    advance(baseline)
    advance(baseline)
    job.refresh_from_db()
    assert job.progress["train_loss"] == 0.4
    assert "deployment" not in job.progress
    assert job.progress["baseline_deployment"]["label"] == "Booting and verifying"
    assert len(job.progress["activity"]) == 1
    assert job.progress["activity"][0]["message"] == ("Baseline evaluation: Booting and verifying")
    assert "fc-baseline" not in str(job.progress)

    FinetuningJob.objects.filter(pk=job.pk).update(status="cancelled")
    saved = job.progress
    advance(baseline)
    job.refresh_from_db()
    assert job.progress == saved


def test_confirmed_stopped_baseline_can_start_fresh_for_a_new_job(deployed, fake_modal):
    job = deployed.finetuning_job
    baseline = DeployedModel.objects.create(
        project=job.project,
        model_id=deployment.base_model_slug(deployment.get_hf_base(job.base_model)),
        status="failed",
        deployment_stage="base",
        deployment_attempts=3,
        weights_path="/weights/preserved",
    )
    previous_generation = baseline.deployment_generation
    with (
        patch("overbae.services.finetuning_eval.job_wants_evals", return_value=True),
        patch("overbae.services.finetuning_eval.baseline_needs_base_deploy", return_value=True),
    ):
        deployment.ensure_baseline_deployment(str(job.pk))
    baseline.refresh_from_db()
    assert baseline.status == "queued"
    assert baseline.deployment_stage == "base"
    assert baseline.deployment_attempts == 1
    assert baseline.deployment_generation != previous_generation
    assert baseline.weights_path == "/weights/preserved"
    assert fake_modal.spawns() == []


@pytest.mark.django_db
def test_api_and_mcp_share_progress_without_remote_credentials(deployed, fake_modal):
    from overbae.api.serializers import DeployedModelSerializer

    warming(deployed, fake_modal)
    context = MCPContext(
        user=make_user(),
        token=APIToken(scope={"scope": "project", "permission": ["read"]}),
        project=deployed.project,
    )

    async def read():
        with bind_context(context):
            return list(await read_resource(f"overmind://deployments/{deployed.pk}"))

    [content] = async_to_sync(read)()
    rest = DeployedModelSerializer(deployed).data["deployment_progress"]
    assert rest == json.loads(content.content)["progress"]
    assert rest["label"] == "Booting and verifying"
    assert "fc-warm" not in str(rest)


def test_superseded_notification_cannot_finish_new_attempt(deployed):
    DeployedModel.objects.filter(pk=deployed.pk).update(status="failed", deployment_notify=True)
    claimed = deployment._claim(deployed.pk)
    deployment.retry_deployment(deployed.pk)
    with patch("overbae.services.finetuning_eval.tick_job_evals") as tick:
        deployment._notify(claimed)
    tick.assert_not_called()
    deployed.finetuning_job.refresh_from_db()
    assert deployed.finetuning_job.status == "deploying"


def test_invalid_remote_result_never_leaks_provider_data(deployed, fake_modal):
    at_stage(deployed, fake_modal, "weights", state="done", result="secret-provider-token")
    advance(deployed)
    assert "invalid result" in deployed.error_message
    assert "secret-provider-token" not in deployed.error_message


def test_failed_parent_waits_for_child_gpu_work_before_retry(fake_modal):
    child = fake_modal.adopt("fc-gpu", "gpu")
    fake_modal.adopt(
        "fc-parent", state="timeout", error=TimeoutError("remote timeout"), children=[child]
    )
    assert deployment.poll_operation("fc-parent") == ("pending", None)
    child.state = "cancelled"
    assert deployment.poll_operation("fc-parent") == ("failed", "Remote operation timed out.")


def test_decision_verification_names_the_base_only_for_kev(monkeypatch):
    monkeypatch.setattr("modal.Function.from_name", lambda *_args, **_kwargs: None)

    def deployed(base_model_id):
        return SimpleNamespace(
            inference_contract="decision",
            serving_runtime={"app": "overmind-decision-serve-old", "environment": "overmind-dev"},
            weights_path="/weights/.decisions/abc",
            checkpoint_hash="abc",
            max_model_len=2048,
            gpu_type="H100",
            base_model_id=base_model_id,
        )

    _, clef = deployment.verification_operation(deployed("Cloudflare/clef-flash"))
    _, kev = deployment.verification_operation(deployed("jaredpalmer/kev-0.8b"))
    assert "base_model_id" not in clef
    assert kev["base_model_id"] == "jaredpalmer/kev-0.8b"


def test_lfm3_warm_and_inference_carry_the_base_id(deployed, fake_modal):
    DeployedModel.objects.filter(pk=deployed.pk).update(
        model_id="ft-292bb9da-lfm3-1-7b",
        base_model_id="LiquidAI/LFM3-1.7B",
        status="ready",
        weights_path="/weights/.base_models/LiquidAI--LFM3-1.7B",
        gpu_type="L4",
        max_model_len=8192,
    )
    deployed.refresh_from_db()
    _, kwargs = deployment.verification_operation(deployed)
    assert serve_image_key(kwargs["model_id"]) == "sglang_lfm3"
    assert serve_image_key(kwargs["base_model_id"], kwargs["model_id"]) == "sglang_lfm3"
    request = inference_requests.submit(
        deployed,
        None,
        "lfm3-warm",
        {"messages": [{"role": "user", "content": "ping"}], "max_tokens": 1},
    )
    assert (
        serve_image_key(request.payload["base_model_id"], request.payload["model_id"])
        == "sglang_lfm3"
    )


def test_cancellation_covers_child_calls_without_terminating_shared_containers(fake_modal):
    child = fake_modal.adopt("fc-gpu", "gpu")
    fake_modal.adopt("fc-parent", state="cancelled", children=[child])

    assert deployment.cancel_operation("fc-parent")
    assert {call for call, _ in fake_modal.cancelled} == {"fc-parent", "fc-gpu"}
    assert all(kwargs == {} for _, kwargs in fake_modal.cancelled)
