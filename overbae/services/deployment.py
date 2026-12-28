from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import uuid
from datetime import timedelta

import modal
from asgiref.sync import async_to_sync
from django.core.cache import cache
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from modal.call_graph import InputStatus

from modal_shared.decision_artifact import verify_report
from modal_shared.decisions import DECISION_OBJECTIVES
from modal_shared.serving.args import snap_lora_rank
from overbae.core.errors import InputValidationError
from overbae.jobs import enqueue, until
from overbae.modal.gpu_selector import gpu_vram_gb, select_gpu
from overbae.modal.model_registry import get_hf_base, get_model_config_any_backend
from overbae.models import (
    DeployedModel,
    FinetuningJob,
    FinetuningJobEval,
    OperationalEvent,
)
from overbae.services import container_meter, operational_progress, provider_progress, serving_lease
from overbae.services.decision_serving import current_runtime
from overbae.services.finetuning_runner import MAX_ACTIVITY_LINES
from overbae.services.model_catalog import resolve_training_openrouter_slug
from overbae.services.serving_context import job_serving_plan

logger = logging.getLogger(__name__)

POLL_SECONDS = 15
CLAIM_SECONDS = 45
MAX_ATTEMPTS = 3
ACTIVE_STATUSES = ("queued", "quantizing", "deploying", "warming")
RETRYABLE = ("failed", "deleted", "archived")
STAGE_LABELS = {
    "restore": "Restoring checkpoint",
    "base": "Preparing base weights",
    "archive": "Archiving checkpoint",
    "weights": "Preparing checkpoint",
    "register": "Registering model",
    "warm": "Booting and verifying",
    "ready": "Ready",
}


def modal_environment() -> str | None:
    return os.environ.get("MODAL_ENVIRONMENT") or None


def base_model_slug(hf_base: str) -> str:
    return "base--" + hf_base.replace("/", "--").replace(".", "-").replace("_", "-").lower()[:200]


def model_slug(job: FinetuningJob) -> str:
    base = job.base_model.split("/")[-1].lower().replace(".", "-").replace("_", "-")
    return f"ft-{str(job.id)[:8]}-{base}"


def serves_as_adapter(job: FinetuningJob) -> bool:
    if (job.hyperparameters or {}).get("objective") in DECISION_OBJECTIVES:
        return False
    training_type = (job.hyperparameters or {}).get("training_type")
    kind = training_type.get("type") if isinstance(training_type, dict) else "Lora"
    if job.provider != "modal" or (kind or "Lora") != "Lora":
        return False
    config = get_model_config_any_backend(job.base_model) or {}
    return (config.get("inference") or {}).get("lora_supported", not config.get("moe", False))


def deployment_progress(deployed: DeployedModel) -> dict:
    return {
        "stage": deployed.deployment_stage,
        "label": STAGE_LABELS.get(deployed.deployment_stage, deployed.status.title()),
        "attempt": deployed.deployment_attempts,
        "retry_at": (
            deployed.deployment_next_poll_at.isoformat()
            if deployed.error_message
            and deployed.status in ACTIVE_STATUSES
            and not deployed.deployment_call_id
            and deployed.deployment_next_poll_at
            else None
        ),
        "deadline": deployed.deployment_deadline.isoformat()
        if deployed.deployment_deadline
        else None,
        "last_error": deployed.error_message or None,
    }


def serving_gpu(deployed: DeployedModel) -> str:
    """Stored GPU, raised when it sits below the catalog floor.

    A row saved before the floor was measured keeps booting a worker that cannot hold the model.
    """
    stored = deployed.gpu_type or ""
    if deployed.inference_contract == "decision":
        return stored
    cfg = get_model_config_any_backend(deployed.base_model_id) or {}
    minimum = (cfg.get("inference") or {}).get("min_vram_gb") or 0
    if not stored or not minimum or not deployed.max_model_len:
        return stored
    if deployed.is_lora:
        cfg = {**cfg, "fp8_supported": False}
    selected, _ = select_gpu(cfg, deployed.max_model_len)
    if gpu_vram_gb(stored) >= gpu_vram_gb(selected):
        return stored
    DeployedModel.objects.filter(pk=deployed.pk, gpu_type=stored).update(gpu_type=selected)
    deployed.gpu_type = selected
    return selected


def remember_base_identity(deployed: DeployedModel | None, identity: str) -> None:
    if deployed is None or not identity:
        return
    runtime = dict(deployed.serving_runtime or {})
    if runtime.get("base_identity") == identity:
        return
    runtime["base_identity"] = identity
    DeployedModel.objects.filter(pk=deployed.pk).update(serving_runtime=runtime)
    deployed.serving_runtime = runtime


def saved_base_identity(deployed: DeployedModel) -> str:
    """Identity of the warm shared-base engine, saved when it reported ready."""
    runtime = deployed.serving_runtime if isinstance(deployed.serving_runtime, dict) else {}
    saved = runtime.get("base_identity") or ""
    if isinstance(saved, str) and saved:
        return saved
    if not deployed.adapter_path:
        return ""
    event = (
        OperationalEvent.objects.filter(
            operation__collection__deployment_id=str(deployed.pk),
            facts__stage="engine_ready",
        )
        .order_by("-id")
        .values_list("facts", flat=True)
        .first()
    )
    nested = event.get("facts") if isinstance(event, dict) else None
    identity = nested.get("base_identity") if isinstance(nested, dict) else ""
    if isinstance(identity, str) and identity:
        remember_base_identity(deployed, identity)
        return identity
    return ""


def _reset(deployed: DeployedModel, stage: str = "") -> None:
    now = timezone.now()
    deployed.status = DeployedModel.Status.QUEUED
    deployed.status_changed_at = now
    deployed.deployment_generation = uuid.uuid4()
    deployed.deployment_stage = stage or ("weights" if serving_lease.policy(deployed) else "base")
    deployed.deployment_attempts = 1
    deployed.deployment_call_id = ""
    deployed.deployment_dispatching = False
    deployed.deployment_deadline = (
        timezone.datetime.fromisoformat(serving_lease.policy(deployed)["deadline"])
        if serving_lease.policy(deployed)
        else now + timedelta(hours=4)
    )
    deployed.deployment_next_poll_at = now
    deployed.deployment_claim = None
    deployed.deployment_claim_until = None
    deployed.deployment_notify = False
    deployed.error_message = ""
    deployed.save()
    _wake(deployed.pk)


def _wake(deployment_id) -> None:
    from overbae.tasks.model_deployment import advance_model_deployment  # The task runs this.

    enqueue(advance_model_deployment, deployment_id)


def unavailable(deployed: DeployedModel) -> str:
    """Why a model that is not ready does not answer."""
    if deployed.status == DeployedModel.Status.ARCHIVED:
        return f"Model '{deployed.model_id}' is archived. Redeploy it to use it again."
    return f"Model '{deployed.model_id}' is not ready (status: {deployed.status})."


def look_now(deployments) -> None:
    """Advance these deployments at once, in place of at their next look."""
    with transaction.atomic():
        for deployment_id in list(deployments.values_list("pk", flat=True)):
            DeployedModel.objects.filter(pk=deployment_id).update(
                deployment_next_poll_at=timezone.now()
            )
            _wake(deployment_id)


def ensure_training_deployment(job_id: str, *, lease=None) -> DeployedModel | None:
    with transaction.atomic():
        job = (
            FinetuningJob.objects.select_for_update(of=("self",))
            .select_related("project", "triggered_by", "eval_cell", "capability")
            .filter(pk=job_id)
            .first()
        )
        if not job or job.status not in ("succeeded", "deploying") or not job.remote_job_id:
            return None
        deployed = DeployedModel.objects.filter(finetuning_job=job).first()
        if deployed:
            if job.status == "deploying" and deployed.status in ("ready", "failed"):
                rows = DeployedModel.objects.filter(pk=deployed.pk)
                rows.update(deployment_notify=True)
                look_now(rows)
            return deployed
        cfg = get_model_config_any_backend(job.base_model) or {}
        native = (job.hyperparameters or {}).get("objective") in DECISION_OBJECTIVES
        if native:
            try:
                verify_report(job.result.get("reload_verification") or {})
                context = int(job.effective_configuration["parameters"]["MAX_LENGTH"])
                gpu = job.effective_configuration["gpu_type"]
                if (
                    not job.result.get("artifact_identity")
                    or job.effective_configuration["gpu_count"] != 1
                ):
                    raise ValueError
            except (KeyError, TypeError, ValueError) as exc:
                raise InputValidationError(
                    "Decision deployment requires a verified checkpoint and recorded single-GPU runtime."
                ) from exc
            runtime = current_runtime()
            adapter = False
        else:
            context = job_serving_plan(job)["max_model_len"]
            adapter = serves_as_adapter(job)
            gpu, _ = select_gpu({**cfg, "fp8_supported": False} if adapter else cfg, context)
            runtime = {}
        deployed = DeployedModel.objects.create(
            finetuning_job=job,
            project=job.project,
            model_id=model_slug(job),
            base_model_id=job.base_model,
            gpu_type=gpu,
            max_model_len=context,
            is_lora=adapter,
            inference_contract="decision" if native else "chat",
            serving_runtime={**runtime, **({"lease": lease} if lease else {})},
            checkpoint_hash=job.result.get("artifact_identity", "") if native else "",
            quantization="bf16" if native else "fp8",
        )
        _reset(deployed)
        FinetuningJob.objects.filter(pk=job.pk).update(status="deploying", error_message="")
        return deployed


def verify_base_for(job: FinetuningJob, base: DeployedModel) -> None:
    """Boot a shared base model before the job's evaluation relies on it: its weights may have
    left the Volume since it was last ready. A failed boot fetches them again."""
    with transaction.atomic():
        deployed = DeployedModel.objects.select_for_update().get(pk=base.pk)
        deployed.deployment_waiters.add(job)
        if deployed.status == "ready":
            _reset(deployed, stage="warm")


def ensure_baseline_deployment(job_id: str) -> DeployedModel | None:
    # Eval orchestration calls back into deployment initialization.
    from overbae.services.finetuning_eval import (
        baseline_needs_base_deploy,
        job_wants_evals,
        tick_job_evals,
    )

    job = (
        FinetuningJob.objects.select_related("project", "capability", "eval_cell")
        .filter(pk=job_id)
        .first()
    )
    if not job or job.status in ("failed", "cancelled") or not job_wants_evals(job):
        return None
    if not baseline_needs_base_deploy(job):
        tick_job_evals(job)
        return None
    cfg = get_model_config_any_backend(job.base_model) or {}
    context = job_serving_plan(job)["max_model_len"]
    gpu, _ = select_gpu(cfg, context)
    with transaction.atomic():
        deployed, created = DeployedModel.objects.get_or_create(
            model_id=base_model_slug(get_hf_base(job.base_model)),
            defaults={
                "project": job.project,
                "base_model_id": job.base_model,
                "gpu_type": gpu,
                "max_model_len": context,
            },
        )
        deployed = DeployedModel.objects.select_for_update().get(pk=deployed.pk)
        new_waiter = not deployed.deployment_waiters.filter(pk=job.pk).exists()
        can_resize = (
            deployed.status in ("ready", "deleted")
            or (deployed.status == "failed" and new_waiter and bool(deployed.deployment_stage))
        ) and not (deployed.deployment_dispatching or deployed.deployment_cancel_pending)
        if not created and deployed.max_model_len < context and can_resize:
            deployed.max_model_len = context
            deployed.gpu_type = gpu
            _reset(deployed)
        deployed.deployment_waiters.add(job)
        if not created and not deployed.deployment_stage and deployed.status == "failed":
            deployed.deployment_dispatching = True
            deployed.error_message = "Deployment has no saved remote operation. Confirm the previous operation has stopped before retrying."
            deployed.save(update_fields=["deployment_dispatching", "error_message"])
        if created or (
            new_waiter
            and deployed.status == "failed"
            and not deployed.deployment_dispatching
            and not deployed.deployment_cancel_pending
        ):
            _reset(deployed)
        elif deployed.status in ("ready", "failed"):
            deployed.deployment_notify = True
            deployed.deployment_next_poll_at = timezone.now()
            deployed.save(update_fields=["deployment_notify", "deployment_next_poll_at"])
            _wake(deployed.pk)
    _publish_progress(deployed)
    return deployed


def retry_baseline_deployments(job: FinetuningJob) -> None:
    if resolve_training_openrouter_slug(job.base_model):
        job.evaluation_deployments.clear()
        return
    with transaction.atomic():
        rows = list(job.evaluation_deployments.select_for_update().filter(status="failed"))
        if any(row.deployment_dispatching or row.deployment_cancel_pending for row in rows):
            raise InputValidationError(
                "The previous evaluation deployment is unresolved; confirm it has stopped before retrying."
            )
        for row in rows:
            _reset(row)


def stop_for_cancelled_job(job_id) -> None:
    """Stop the deployment and its remote call now, not after a backoff."""
    look_now(DeployedModel.objects.filter(finetuning_job_id=job_id, status__in=ACTIVE_STATUSES))


def retry_deployment(deployment_id, *, lease=None, expected_generation=None) -> DeployedModel:
    """``lease`` bounds a research run's deployment; ``expected_generation`` refuses a retry
    of a deployment that changed since its caller read it."""
    with transaction.atomic():
        job_id = DeployedModel.objects.values_list("finetuning_job_id", flat=True).get(
            pk=deployment_id
        )
        if job_id:
            FinetuningJob.objects.select_for_update().get(pk=job_id)
        deployed = (
            DeployedModel.objects.select_for_update(of=("self",))
            .select_related("finetuning_job")
            .get(pk=deployment_id)
        )
        if (
            expected_generation is not None
            and deployed.deployment_generation != expected_generation
        ):
            raise InputValidationError("The deployment generation changed before retry admission")
        renewing = deployed.status == "ready" and lease and serving_lease.closed(deployed)
        if deployed.status not in RETRYABLE and not renewing:
            raise InputValidationError(
                "Only failed, deleted or archived deployments can be retried."
            )
        if deployed.deployment_cancel_pending or deployed.deployment_dispatching:
            raise InputValidationError(
                "The previous remote operation is unresolved; confirm it has stopped before retrying."
            )
        job = deployed.finetuning_job
        if not job or job.status not in ("succeeded", "deploying") or not job.remote_job_id:
            raise InputValidationError(
                "Training job has no usable checkpoint — retry the training job first."
            )
        if serving_lease.policy(deployed):
            previous = serving_lease.policy(deployed)
            if (
                not lease
                or lease["assignment"] != previous["assignment"]
                or lease["allocation"] == previous["allocation"]
            ):
                raise InputValidationError(
                    "A bounded research deployment needs a new admitted allocation to retry"
                )
        decision = deployed.inference_contract == "decision"
        if lease or decision:
            # A decision deployment is served by the release named in its runtime; the retry
            # starts from the current one, as a first deployment does.
            runtime = current_runtime() if decision else {}
            deployed.serving_runtime = {**runtime, **({"lease": lease} if lease else {})}
        _reset(deployed, stage="restore" if decision else "")
        FinetuningJobEval.objects.filter(
            job=job,
            kind="final",
            status="failed",
            eval_run__isnull=True,
            error_message__startswith="Deployment:",
        ).delete()
        FinetuningJob.objects.filter(pk=job.pk).update(status="deploying", error_message="")
        return deployed


def _launch_archive(deployed: DeployedModel) -> None:
    with transaction.atomic():
        fresh = DeployedModel.objects.select_for_update().get(pk=deployed.pk)
        if fresh.deployment_generation != deployed.deployment_generation:
            return
        runtime = dict(fresh.serving_runtime or {})
        if runtime.get("archive_call_id") or runtime.get("archive_dispatching"):
            return
        job = fresh.finetuning_job
        if not job or job.provider != "modal":
            return
        serving_lease.require_open(fresh)
        runtime["archive_dispatching"] = True
        fresh.serving_runtime = runtime
        fresh.save(update_fields=["serving_runtime"])
        deployed.serving_runtime = runtime
    env = (
        deployed.serving_runtime["environment"]
        if deployed.inference_contract == "decision"
        else modal_environment()
    )
    try:
        function = serving_lease.cpu(
            modal.Function.from_name(
                "overmind-register", "sync_modal_checkpoint_to_s3", environment_name=env
            ),
            deployed,
        )
        serving_lease.require_open(deployed)
        call_id = _bounded(
            function.spawn.aio,
            remote_id=job.remote_job_id,
            user_id=str(job.triggered_by_id) if job.triggered_by_id else "",
            job_id=str(job.id),
            job_result=job.result if isinstance(job.result, dict) else {},
        ).object_id
    except InputValidationError:
        with transaction.atomic():
            fresh = DeployedModel.objects.select_for_update().get(pk=deployed.pk)
            if fresh.deployment_generation == deployed.deployment_generation:
                runtime = dict(fresh.serving_runtime or {})
                if not runtime.get("archive_call_id"):
                    runtime["archive_dispatching"] = False
                    fresh.serving_runtime = runtime
                    fresh.save(update_fields=["serving_runtime"])
                    deployed.serving_runtime = runtime
        raise
    except Exception:
        logger.warning(
            "Checkpoint archive did not start for deployment %s", deployed.pk, exc_info=True
        )
        return
    with transaction.atomic():
        fresh = DeployedModel.objects.select_for_update().get(pk=deployed.pk)
        superseded = fresh.deployment_generation != deployed.deployment_generation
        if not superseded:
            runtime = dict(fresh.serving_runtime or {})
            runtime.update(archive_call_id=call_id, archive_dispatching=False)
            fresh.serving_runtime = runtime
            fresh.save(update_fields=["serving_runtime"])
            deployed.serving_runtime = runtime
    if superseded:
        cancel_operation(call_id)


def _remote_operation(deployed: DeployedModel):
    env = (
        deployed.serving_runtime["environment"]
        if deployed.inference_contract == "decision"
        else modal_environment()
    )
    base = get_hf_base(deployed.base_model_id)
    job = deployed.finetuning_job
    cfg = get_model_config_any_backend(deployed.base_model_id) or {}
    stage = deployed.deployment_stage
    if stage == "base":
        if job is not None:
            container_meter.note_base_fetch(base, f"finetune_job:{job.pk}")
        return modal.Function.from_name(
            "overmind-register", "fetch_base_model", environment_name=env
        ), {"base_model": base}
    if stage == "restore":
        return modal.Function.from_name(
            "overmind-register", "restore_training_checkpoint", environment_name=env
        ), {
            "remote_id": job.remote_job_id,
            "user_id": str(job.triggered_by_id) if job.triggered_by_id else "",
            "job_id": str(job.id),
        }
    if stage == "archive":
        return modal.Function.from_name(
            "overmind-register", "sync_modal_checkpoint_to_s3", environment_name=env
        ), {
            "remote_id": job.remote_job_id,
            "user_id": str(job.triggered_by_id) if job.triggered_by_id else "",
            "job_id": str(job.id),
            "job_result": job.result if isinstance(job.result, dict) else {},
        }
    if stage == "weights":
        if deployed.inference_contract == "decision":
            runtime = deployed.serving_runtime
            return modal.Function.from_name(
                runtime["app"], "publish", environment_name=runtime["environment"]
            ), {
                "remote_id": job.remote_job_id,
                "artifact_identity": deployed.checkpoint_hash,
            }
        if job and serves_as_adapter(job):
            return modal.Function.from_name(
                "overmind-register", "publish_adapter", environment_name=env
            ), {
                "remote_id": job.remote_job_id,
                "cache_key": deployed.model_id,
                "base_model": base,
                "user_id": str(job.triggered_by_id) if job.triggered_by_id else "",
                "job_id": str(job.id),
            }
        server = modal.Cls.from_name(
            "overmind-register", "RegisterAPIServer", environment_name=env
        )()
        if not job:
            return server.register_base, {
                "base_model": base,
                "model_id": deployed.model_id,
                "quantize": cfg.get("fp8_supported", True),
                "params_b": float(cfg.get("total_params_b") or 0),
            }
        return server.register, {
            "remote_job_id": job.remote_job_id,
            "model_id": deployed.model_id,
            "provider": job.provider,
            "user_id": str(job.triggered_by_id) if job.triggered_by_id else "",
            "job_id": str(job.id),
            "quantize": cfg.get("fp8_supported", True),
            "merge_base_model": base,
            "params_b": float(cfg.get("total_params_b") or 0),
        }
    if stage == "register":
        server = modal.Cls.from_name(
            "overmind-inference", "InferenceAPIServer", environment_name=env
        )
        lease = serving_lease.require_open(deployed)
        if lease:
            server = server.with_options(**serving_lease.options(lease))
        return server().register_model, {
            "model_id": deployed.model_id,
            "weights_path": deployed.weights_path,
            "max_model_len": deployed.max_model_len,
            "gpu_type": serving_gpu(deployed),
            "tokenizer_name": base,
        }
    if stage == "warm":
        return verification_operation(deployed)
    raise ValueError("Unknown deployment stage")


def verification_operation(deployed: DeployedModel):
    if serving_lease.policy(deployed) and deployed.status in ACTIVE_STATUSES:
        return serving_lease.operation(
            deployed,
            {
                "decisions": [
                    {
                        "state": "Serving readiness check.",
                        "question": "Select an option.",
                        "kind": "choice",
                        "options": ["A", "B"],
                    }
                ]
            }
            if deployed.inference_contract == "decision"
            else {
                "messages": [{"role": "user", "content": "Reply with the word ready."}],
                "temperature": 0,
                "max_tokens": 16,
            },
        )
    if deployed.inference_contract == "decision":
        runtime = deployed.serving_runtime
        base = get_hf_base(deployed.base_model_id)
        arguments = {
            "weights_path": deployed.weights_path,
            "artifact_identity": deployed.checkpoint_hash,
            "max_model_len": deployed.max_model_len,
            "gpu_type": deployed.gpu_type,
        }
        # Saved Clef apps take the four arguments above. Kev and Base Labs pick another class.
        from modal_shared.serving.decision_http import decision_endpoint_name

        if decision_endpoint_name(base) != "DecisionEndpoint":
            arguments["base_model_id"] = base
        return modal.Function.from_name(
            runtime["app"], "pre_warm", environment_name=runtime["environment"]
        ), arguments
    return modal.Function.from_name(
        "overmind-inference", "pre_warm", environment_name=modal_environment()
    ), {
        "model_id": deployed.model_id,
        "base_model_id": get_hf_base(deployed.base_model_id),
        "weights_path": deployed.weights_path,
        "gpu_type": serving_gpu(deployed),
        "max_model_len": deployed.max_model_len,
        "adapter": (deployed.model_id, deployed.adapter_path.removeprefix("/weights/"))
        if deployed.adapter_path
        else None,
        "lora_rank": deployed.lora_rank if deployed.adapter_path else 0,
    }


def spawn_verification(deployed: DeployedModel) -> str:
    fn, kwargs = verification_operation(deployed)
    return _bounded(fn.spawn.aio, **kwargs).object_id


def spawn_operation(deployed: DeployedModel) -> str:
    fn, kwargs = _remote_operation(deployed)
    if deployed.deployment_stage not in {"warm", "base", "register"}:
        fn = serving_lease.cpu(fn, deployed)
    serving_lease.require_open(deployed)
    return _bounded(fn.spawn.aio, **kwargs).object_id


def _bounded(operation, *args, **kwargs):
    async def invoke():
        return await asyncio.wait_for(operation(*args, **kwargs), timeout=10)

    return async_to_sync(invoke)()


def poll_operation(call_id: str) -> tuple[str, object]:
    call = modal.FunctionCall.from_id(call_id)
    try:
        return "complete", _bounded(call.get.aio, timeout=0)
    except Exception as exc:
        # A transport failure is not proof the remote operation failed. Reconnect to
        # this handle until the provider confirms a terminal result or the deadline.
        graph = _bounded(call.get_call_graph.aio)
        nodes = list(_call_tree(graph))
        cache.set(
            "operation-graph:" + call_id,
            {
                "observed_at": timezone.now().isoformat(),
                "total": len(nodes),
                "truncated": len(nodes) > 200,
                "calls": [
                    {
                        "provider_call_id": node.function_call_id,
                        "provider_input_id": getattr(node, "input_id", None),
                        "worker_id": getattr(node, "task_id", None),
                        "status": node.status.name,
                        "function": getattr(node, "function_name", None),
                    }
                    for node in nodes[:200]
                ],
            },
            timeout=60,
        )
        terminal = {
            InputStatus.FAILURE,
            InputStatus.INIT_FAILURE,
            InputStatus.TERMINATED,
            InputStatus.TIMEOUT,
        }
        if any(node.function_call_id == call_id and node.status in terminal for node in graph):
            if any(node.status == InputStatus.PENDING for node in _call_tree(graph)):
                return "pending", None
            logger.warning("Deployment remote operation %s failed", call_id, exc_info=True)
            detail = str(exc).lower()
            timed_out = any(
                node.function_call_id == call_id and node.status == InputStatus.TIMEOUT
                for node in graph
            )
            if "manifest" in detail:
                reason = "Base-weight manifest missing or invalid."
            elif "out of memory" in detail:
                reason = "GPU ran out of memory."
            elif timed_out:
                reason = "Remote operation timed out."
            else:
                reason = "Remote operation failed."
            return "failed", reason
        if isinstance(exc, TimeoutError):
            return "pending", None
        raise


def _call_tree(nodes):
    for node in nodes:
        yield node
        yield from _call_tree(node.children)


def cancel_operation(call_id: str) -> bool:
    call = modal.FunctionCall.from_id(call_id)
    try:
        graph = _bounded(call.get_call_graph.aio)
        call_ids = {call_id} | {
            node.function_call_id
            for node in _call_tree(graph)
            if node.status == InputStatus.PENDING
        }

        async def cancel_one(handle):
            with contextlib.suppress(modal.exception.NotFoundError):
                await modal.FunctionCall.from_id(handle).cancel.aio()

        async def cancel_calls():
            await asyncio.gather(*(cancel_one(handle) for handle in call_ids))

        _bounded(cancel_calls)
        graph = _bounded(call.get_call_graph.aio)
    except modal.exception.NotFoundError:
        return True
    return bool(graph) and all(node.status != InputStatus.PENDING for node in _call_tree(graph))


def _claim(deployment_id) -> DeployedModel | None:
    now = timezone.now()
    with transaction.atomic():
        deployed = (
            DeployedModel.objects.select_for_update(skip_locked=True, of=("self",))
            .select_related("finetuning_job")
            .filter(pk=deployment_id)
            .first()
        )
        if not deployed or (
            deployed.deployment_claim_until and deployed.deployment_claim_until > now
        ):
            return None
        if deployed.status not in ACTIVE_STATUSES and not (
            deployed.deployment_cancel_pending or deployed.deployment_notify
        ):
            return None
        if deployed.deployment_next_poll_at and deployed.deployment_next_poll_at > now:
            return None
        deployed.deployment_claim = uuid.uuid4()
        deployed.deployment_claim_until = now + timedelta(seconds=CLAIM_SECONDS)
        deployed.save(update_fields=["deployment_claim", "deployment_claim_until"])
        return deployed


def _owned(deployed: DeployedModel):
    return DeployedModel.objects.filter(
        pk=deployed.pk,
        deployment_generation=deployed.deployment_generation,
        deployment_claim=deployed.deployment_claim,
        status=deployed.status,
    )


def _save(deployed: DeployedModel, **values) -> bool:
    updated = bool(_owned(deployed).update(**values))
    if updated:
        for key, value in values.items():
            setattr(deployed, key, value)
    return updated


def _finish(deployed: DeployedModel, *, error: str = "") -> None:
    now = timezone.now()
    status = "failed" if error else "ready"
    with transaction.atomic():
        if deployed.finetuning_job_id:
            job = FinetuningJob.objects.select_for_update().get(pk=deployed.finetuning_job_id)
            if job.status in ("failed", "cancelled"):
                error = "Deployment stopped: training job is " + job.status + "."
                status = job.status
        leased = {}
        if not error and serving_lease.policy(deployed):
            # A stop may have closed the lease since this row was read.
            runtime = DeployedModel.objects.select_for_update().get(pk=deployed.pk).serving_runtime
            leased = {
                "serving_runtime": {
                    **runtime,
                    "lease": serving_lease.started(runtime["lease"], now),
                }
            }
        _save(
            deployed,
            status=status,
            status_changed_at=now,
            error_message=error,
            deployment_dispatching=deployed.deployment_dispatching or not deployed.deployment_stage,
            deployment_notify=True,
            deployment_cancel_pending=bool(error and deployed.deployment_call_id),
            deployed_at=deployed.deployed_at if error else now,
            deployment_stage=deployed.deployment_stage if error else "ready",
            **leased,
        )


def _publish_progress(deployed: DeployedModel) -> None:
    operation = operational_progress.deployment(deployed)
    if deployed.deployment_call_id:
        provider_progress.collect(
            operation,
            environment=deployed.serving_runtime["environment"]
            if deployed.inference_contract == "decision"
            else modal_environment(),
            call_id=deployed.deployment_call_id,
            deployed=deployed,
        )
    job_ids = (
        [deployed.finetuning_job_id]
        if deployed.finetuning_job_id
        else list(deployed.deployment_waiters.values_list("pk", flat=True))
    )
    key = "deployment" if deployed.finetuning_job_id else "baseline_deployment"
    for job_id in job_ids:
        with transaction.atomic():
            job = FinetuningJob.objects.select_for_update().get(pk=job_id)
            if job.status in ("failed", "cancelled"):
                continue
            deployed.refresh_from_db()
            progress = dict(job.progress or {})
            state = deployment_progress(deployed)
            if progress.get(key) == state:
                continue
            progress[key] = state
            message = state["label"]
            if state["retry_at"]:
                seconds = max(
                    0, round((deployed.deployment_next_poll_at - timezone.now()).total_seconds())
                )
                message = f"{message} — retrying in {seconds}s"
            elif deployed.status == "failed":
                message = deployed.error_message
            if not deployed.finetuning_job_id:
                message = "Baseline evaluation: " + message
            activity = list(progress.get("activity") or [])
            activity.append({"ts": int(timezone.now().timestamp() * 1000), "message": message})
            progress["activity"] = activity[-MAX_ACTIVITY_LINES:]
            FinetuningJob.objects.filter(pk=job.pk).update(progress=progress)


def _notify(deployed: DeployedModel) -> None:
    # Eval scheduling resolves deployments, so importing it at module scope cycles.
    from overbae.services.finetuning_eval import (
        baseline_needs_base_deploy,
        resolve_baseline_model,
        tick_job_evals,
    )

    with transaction.atomic():
        if deployed.finetuning_job_id:
            FinetuningJob.objects.select_for_update().get(pk=deployed.finetuning_job_id)
        current = DeployedModel.objects.select_for_update().get(pk=deployed.pk)
        if (
            current.deployment_generation != deployed.deployment_generation
            or current.deployment_claim != deployed.deployment_claim
            or current.status != deployed.status
        ):
            return
        job_ids = list(deployed.deployment_waiters.values_list("pk", flat=True))
        if deployed.finetuning_job_id:
            job_ids.append(deployed.finetuning_job_id)
            FinetuningJob.objects.filter(pk=deployed.finetuning_job_id, status="deploying").update(
                status="succeeded",
                completed_at=timezone.now(),
                error_message=deployed.error_message,
            )
            operational_progress.training(FinetuningJob.objects.get(pk=deployed.finetuning_job_id))
        jobs = list(
            FinetuningJob.objects.select_related("capability__benchmark_model", "eval_cell")
            .filter(pk__in=job_ids)
            .exclude(status__in=("failed", "cancelled"))
        )
        # A larger workload can attach while the shared deployment is booting.
        # Finish that remote operation before resizing, then notify all waiters.
        if not deployed.finetuning_job_id and deployed.status == "ready":
            requirements = [
                (job_serving_plan(job)["max_model_len"], job)
                for job in jobs
                if baseline_needs_base_deploy(job)
            ]
            if requirements:
                context, largest = max(requirements, key=lambda requirement: requirement[0])
                if context > deployed.max_model_len:
                    resized = ensure_baseline_deployment(str(largest.pk))
                    if resized and resized.deployment_generation != deployed.deployment_generation:
                        return
        for job in jobs:
            if deployed.status == "failed" and job.eval_set_id and job.eval_dataset_id:
                kinds = []
                if deployed.finetuning_job_id and job.eval_model_after:
                    kinds.append("final")
                elif not deployed.finetuning_job_id:
                    if job.eval_model_before:
                        kinds.append("model_before")
                    if job.eval_incumbent_before and not resolve_baseline_model(job):
                        kinds.append("baseline")
                for kind in kinds:
                    FinetuningJobEval.objects.get_or_create(
                        job=job,
                        kind=kind,
                        defaults={
                            "status": "failed",
                            "model_id": deployed.model_id,
                            "error_message": "Deployment: " + deployed.error_message,
                        },
                    )
            tick_job_evals(job)
    _save(deployed, deployment_notify=False)


def _complete_stage(deployed: DeployedModel, result) -> None:
    values = {"deployment_call_id": "", "deployment_dispatching": False, "error_message": ""}
    stage = deployed.deployment_stage
    if stage == "restore":
        # A leased deployment found its base on the Volume when it was admitted.
        values["deployment_stage"] = "weights" if serving_lease.policy(deployed) else "base"
    elif stage == "base":
        # The zip is the download and rebuild copy. Serving reads final/ on the
        # training volume, so the archive runs beside the rest of the deploy.
        if deployed.finetuning_job and deployed.finetuning_job.provider == "modal":
            _launch_archive(deployed)
        values["deployment_stage"] = "weights"
    elif stage == "archive":
        values["deployment_stage"] = "weights"
    elif stage == "weights":
        if deployed.inference_contract == "decision":
            if result["artifact_identity"] != deployed.checkpoint_hash:
                raise ValueError("Serving artifact identity differs")
            values.update(
                weights_path=result["weights_path"],
                inference_url=f"/api/deployed-models/{deployed.pk}/inference/",
                deployment_stage="warm",
                status="warming",
                status_changed_at=timezone.now(),
            )
            _save(deployed, **values)
            return
        if deployed.finetuning_job and serves_as_adapter(deployed.finetuning_job):
            values.update(
                weights_path="/weights/" + result["base_path"].removeprefix("/weights/"),
                adapter_path="/weights/.adapters/" + deployed.model_id,
                lora_rank=snap_lora_rank(int(result.get("lora_rank") or 16)),
                is_lora=True,
                quantization="bf16",
            )
        else:
            values.update(
                weights_path=result["weights_path"],
                adapter_path="",
                is_lora=False,
                quantization="bf16"
                if result.get("quantization") in ("none", "bf16", "")
                else "fp8",
                num_parameters=result.get("num_parameters", 0),
            )
        values["deployment_stage"] = "register"
    elif stage == "register":
        if not isinstance(result, str) or not result:
            raise ValueError("Registration returned no serving endpoint")
        values.update(
            inference_url=result,
            deployment_stage="warm",
            status="warming",
            status_changed_at=timezone.now(),
        )
    elif stage == "warm":
        if serving_lease.policy(deployed):
            serving_lease.completion(result, deployed)
        elif deployed.inference_contract == "decision" and (
            not isinstance(result, dict)
            or result.get("verified") is not True
            or result.get("artifact_identity") != deployed.checkpoint_hash
        ):
            raise ValueError("Decision serving verification is missing")
        # pre_warm completes only after a successful inference request, including the adapter.
        if _save(deployed, **values):
            deployed.deployment_call_id = ""
            _finish(deployed)
        return
    _save(deployed, **values)


def advance_deployment(deployment_id) -> None:
    deployed = _claim(deployment_id)
    if not deployed:
        return
    next_poll = timezone.now() + timedelta(seconds=POLL_SECONDS)
    try:
        # Surface failure to dependants even while remote cancellation is unresolved.
        if deployed.deployment_notify:
            _notify(deployed)
            if not deployed.deployment_cancel_pending:
                return
        if deployed.deployment_cancel_pending:
            if cancel_operation(deployed.deployment_call_id):
                _save(
                    deployed,
                    deployment_cancel_pending=False,
                    deployment_call_id="",
                    deployment_dispatching=False,
                )
            return
        job = deployed.finetuning_job
        if job and job.status in ("cancelled", "failed"):
            _finish(deployed, error="Deployment stopped: training job is " + job.status + ".")
            return
        if (
            not job
            and not deployed.deployment_waiters.exclude(status__in=("failed", "cancelled")).exists()
        ):
            _finish(deployed, error="Deployment stopped: no evaluation is waiting for this model.")
            return
        if not deployed.deployment_stage:
            # Existing long-running calls have no recoverable handle. Never duplicate them.
            _save(deployed, deployment_dispatching=True)
            _finish(
                deployed,
                error="Deployment has no saved remote operation. Confirm the previous operation has stopped before retrying.",
            )
            return
        if deployed.deployment_deadline and timezone.now() >= deployed.deployment_deadline:
            logger.error("Deployment %s passed its deadline", deployed.pk)
            _finish(deployed, error="Deployment deadline exceeded. Checkpoint preserved.")
            return
        if deployed.deployment_call_id:
            operation = operational_progress.deployment(deployed)
            provider_progress.collect(
                operation,
                environment=deployed.serving_runtime["environment"]
                if deployed.inference_contract == "decision"
                else modal_environment(),
                call_id=deployed.deployment_call_id,
                deployed=deployed,
            )
            state, result = poll_operation(deployed.deployment_call_id)
            if state == "complete":
                try:
                    _complete_stage(deployed, result)
                except (KeyError, TypeError, ValueError):
                    logger.warning("Invalid result for deployment %s", deployed.pk, exc_info=True)
                    state = "failed"
                    result = "Remote operation returned an invalid result."
                else:
                    deployed.refresh_from_db()
            if state == "failed":
                message = f"{STAGE_LABELS[deployed.deployment_stage]} failed."
                if isinstance(result, str):
                    message += " " + result
                _save(deployed, deployment_call_id="", deployment_dispatching=False)
                deployed.deployment_call_id = ""
                if deployed.deployment_stage == "archive":
                    _save(
                        deployed,
                        deployment_stage="weights",
                        error_message="",
                    )
                elif deployed.deployment_attempts >= (
                    1 if serving_lease.policy(deployed) else MAX_ATTEMPTS
                ):
                    logger.error("Deployment %s failed for good: %s", deployed.pk, message)
                    _finish(deployed, error=message + " Retry limit reached. Checkpoint preserved.")
                else:
                    next_poll = timezone.now() + timedelta(
                        seconds=30 * 2 ** (deployed.deployment_attempts - 1)
                    )
                    # Revalidate the canonical base before retrying a failed boot.
                    _save(
                        deployed,
                        deployment_attempts=deployed.deployment_attempts + 1,
                        deployment_stage="base"
                        if deployed.deployment_stage == "warm"
                        else deployed.deployment_stage,
                        error_message=message,
                        deployment_next_poll_at=next_poll,
                    )
                return
            if state != "complete" or deployed.status not in ACTIVE_STATUSES:
                return
        if deployed.deployment_dispatching:
            _finish(
                deployed,
                error="Remote submission acknowledgement lost. No duplicate operation was launched; confirm remote state before retrying.",
            )
            return
        try:
            serving_lease.require_open(deployed)
            if serving_lease.policy(deployed) and deployed.deployment_stage == "weights":
                _launch_archive(deployed)
        except InputValidationError as exc:
            _finish(deployed, error=str(exc))
            return
        if not _save(
            deployed,
            deployment_dispatching=True,
            status="warming" if deployed.deployment_stage == "warm" else "deploying",
            status_changed_at=timezone.now(),
        ):
            return
        try:
            call_id = spawn_operation(deployed)
        except InputValidationError as exc:
            # Authority failed before spawn; there is no uncertain provider acknowledgement.
            _save(deployed, deployment_dispatching=False)
            _finish(deployed, error=str(exc))
            return
        except modal.exception.NotFoundError:
            # Lookup fails before a call exists, so a later retry is not a second launch.
            logger.exception("Deployment function missing for %s", deployed.pk)
            deployed.deployment_dispatching = False
            _finish(deployed, error="Serving app for this training release is not deployed.")
            return
        except Exception:
            logger.exception("Deployment submission unresolved for %s", deployed.pk)
            _finish(
                deployed,
                error="Remote submission could not be confirmed. Confirm remote state before retrying.",
            )
            return
        # Even a late acknowledgement can be attached after a claim expires, as long
        # as this generation still owns the submission. A retry cannot erase ambiguity.
        DeployedModel.objects.filter(
            pk=deployed.pk,
            deployment_generation=deployed.deployment_generation,
            deployment_dispatching=True,
            deployment_call_id="",
        ).update(
            deployment_call_id=call_id,
            deployment_dispatching=False,
            deployment_cancel_pending=Q(status__in=("failed", "cancelled", "deleting", "deleted")),
        )
    except Exception:
        logger.warning(
            "Deployment observation failed for %s; retaining remote handle",
            deployed.pk,
            exc_info=True,
        )
    finally:
        if _save(
            deployed,
            deployment_next_poll_at=next_poll,
            deployment_claim=None,
            deployment_claim_until=None,
        ):
            deployed.refresh_from_db()
            _publish_progress(deployed)


def next_look(deployment_id) -> float | None:
    deployed = DeployedModel.objects.filter(
        Q(status__in=ACTIVE_STATUSES)
        | Q(deployment_cancel_pending=True)
        | Q(deployment_notify=True),
        pk=deployment_id,
    ).first()
    return deployed and until(deployed.deployment_next_poll_at, deployed.deployment_claim_until)
