import io
import json
import math
import re
from datetime import timedelta
from pathlib import PurePosixPath

import modal
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from modal_shared.stacks import train_function_name
from modal_shared.training_control import TERMINAL
from modal_shared.training_monitoring import fingerprint
from overbae.core.errors import InputValidationError
from overbae.models import TrainingExecution
from overbae.services import provider_pricing, training_execution, training_supervisor


def compute_allowance(limits, *, gpu_type, gpu_count, cpu_count=8, memory_gib=32):
    card = provider_pricing.current_rates()
    gpu = provider_pricing.gpu_rate(card, gpu_type)
    cpu, memory = (
        card["rates"].get(key) for key in ("cpu_hour_cost_sandbox", "mem_gib_hour_cost_sandbox")
    )
    if any(
        type(rate) not in {float, int} or not math.isfinite(rate) or rate <= 0
        for rate in (gpu, cpu, memory)
    ):
        raise InputValidationError(
            "Current GPU, CPU and memory rates are required before Training admission"
        )
    # Reserve 20% for authoring/reviews and unmetered provider overhead; this is not an actual bill.
    per_second = gpu * gpu_count + (cpu_count * cpu + memory_gib * memory) / 3600
    duration = limits["max_seconds"]
    if limits.get("max_cost_usd") is not None:
        duration = min(duration, int(limits["max_cost_usd"] * 0.8 / per_second))
    if duration < 60:
        raise InputValidationError("The execution budget does not cover a one-minute compute lease")
    return {
        "seconds": duration,
        "rate_card": card,
        "compute_usd_per_second": per_second,
        "basis": "reserved GPU/CPU/memory estimate; excludes storage and provider adjustments",
    }


def remaining_compute_seconds(execution):
    saved = execution.submission
    if not saved.get("intent_at") or not saved.get("allowance"):
        return None
    elapsed = max(0, (timezone.now() - parse_datetime(saved["intent_at"])).total_seconds())
    return max(0, saved["allowance"]["seconds"] - elapsed)


def remaining_allowance(job, *, exclude=None):
    policy = dict(job.hyperparameters["execution_limits"])
    seconds, compute_bound = 0.0, 0.0
    for prior in job.executions.exclude(pk=exclude):
        saved = prior.submission
        if not saved:
            continue
        allowance = saved["allowance"]
        elapsed = allowance["seconds"]
        if saved.get("exit_confirmed_at"):
            elapsed = max(
                0,
                (
                    parse_datetime(saved["exit_confirmed_at"]) - parse_datetime(saved["intent_at"])
                ).total_seconds(),
            )
        seconds += elapsed
        compute_bound += elapsed * allowance["compute_usd_per_second"]
    # The same job owns every recovery generation; a restart never resets its allowance.
    policy["max_seconds"] = max(0, int(policy["max_seconds"] - seconds))
    if policy["max_cost_usd"] is not None:
        policy["max_cost_usd"] = max(0, policy["max_cost_usd"] - compute_bound / 0.8)
    return policy


def recovery_allowance(execution):
    saved = execution.submission
    if not saved.get("intent_at") or not saved.get("allowance"):
        return {"max_seconds": None, "max_cost_usd": None, "can_start": False}
    remaining = remaining_allowance(execution.job, exclude=execution.pk)
    # Reserve the stop grace period before quoting a restart of the same trial.
    elapsed = max(0, (timezone.now() - parse_datetime(saved["intent_at"])).total_seconds()) + 30
    remaining["max_seconds"] = max(0, int(remaining["max_seconds"] - elapsed))
    if remaining["max_cost_usd"] is not None:
        remaining["max_cost_usd"] = max(
            0,
            remaining["max_cost_usd"]
            - elapsed * saved["allowance"]["compute_usd_per_second"] / 0.8,
        )
    return {
        "max_seconds": remaining["max_seconds"],
        "max_cost_usd": remaining["max_cost_usd"],
        "can_start": remaining["max_seconds"] >= 60
        and (
            remaining["max_cost_usd"] is None
            or remaining["max_cost_usd"] * 0.8 >= saved["allowance"]["compute_usd_per_second"] * 60
        ),
        "basis": "Projected allowance after stop grace; rechecked at confirmed exit",
    }


def stage(execution, *, run_id, engine_environment, gpu_type, gpu_count):
    release = execution.program.manifest["runtime"]
    image_id = (
        modal.Function.from_name(
            release["app"],
            train_function_name(engine_environment["UNSLOTH_IMAGE"]),
            environment_name=release["environment"],
        )
        .info()
        .image_info.image_id
    )
    if not image_id:
        raise InputValidationError("The pinned Training image is unavailable")
    available = remaining_allowance(execution.job, exclude=execution.pk)
    allowance = compute_allowance(available, gpu_type=gpu_type, gpu_count=gpu_count)
    base_path = PurePosixPath(engine_environment["BASE_MODEL_PATH"])
    if len(base_path.parts) != 4 or base_path.parts[:3] != ("/", "weights", ".base_models"):
        raise InputValidationError("Base weights must identify one retained model snapshot")
    contract = {
        "identity": execution.program.fingerprint,
        "generation": execution.generation,
        "manifest": execution.program.manifest,
        "files": {name: fingerprint(source) for name, source in execution.program.files.items()},
        "resources": {
            "usage_id": f"training:{execution.pk}",
            "gpu_type": gpu_type,
            "gpu_count": gpu_count,
        },
        "configuration": execution.configuration,
        "limits": {**execution.limits, "max_seconds": allowance["seconds"]},
        "qualification": execution.qualification,
        "phase": "training",
        "inputs": "/inputs",
        "base_model": str(base_path),
        "data_identity": execution.job.cell.fingerprint,
        "development_identity": (execution.job.requested_configuration or {}).get("selection"),
        "engine_environment": engine_environment,
    }
    recovery_volume = None
    transfer = None
    trial = getattr(execution.job, "trial", None)
    if trial and trial.proposal["initialization"] != "base":
        parent = trial.campaign.trials.select_related("job").get(pk=trial.proposal["parent_trial"])
        source = re.fullmatch(r"modal/([A-Za-z0-9_-]+)/final", parent.job.result.get("model", ""))
        if source is None or parent.job.status != "succeeded":
            raise InputValidationError("The parent model is not a published, verified artifact")
        owner = parent.job.executions.filter(
            state="succeeded",
            submission__published_artifact__artifact_identity=parent.job.result[
                "artifact_identity"
            ],
        ).first()
        if owner is None or not owner.submission.get("exit_confirmed_at"):
            raise InputValidationError("The verified parent execution must have a confirmed exit")
        transfer = {
            "volume": owner.submission["volume"],
            "path": "output",
            "identity": parent.job.result["artifact_identity"],
            "mode": trial.proposal["initialization"],
            "parent_trial": str(parent.pk),
            "reset": ["optimizer", "scheduler", "rng", "cursor"],
        }
        contract["initialization"] = transfer
    if execution.recovery_checkpoint_id:
        checkpoint = execution.recovery_checkpoint
        parent = TrainingExecution.objects.get(
            pk=checkpoint.manifest["execution"], job_id=execution.job_id
        )
        if not parent.submission.get("exit_confirmed_at"):
            raise InputValidationError("Checkpoint owner must have a confirmed provider exit")
        contract.update(
            recovery=checkpoint.manifest["receipt"],
            recovery_input="/recovery",
            revision=checkpoint.manifest["receipt"]["revision"],
        )
        recovery_volume = {
            "volume": parent.submission["volume"],
            "path": checkpoint.manifest["receipt"]["path"],
        }
    volume_name = f"training-execution-{execution.pk}"
    volume = modal.Volume.from_name(
        volume_name, create_if_missing=True, environment_name=release["environment"]
    )
    with volume.batch_upload() as upload:
        upload.put_file(io.BytesIO(json.dumps(contract).encode()), "/execution.json")
        for name, source in execution.program.files.items():
            upload.put_file(io.BytesIO(source.encode()), f"/program/{name}")
    return {
        "name": f"training-{execution.pk}",
        "volume": volume_name,
        "run_id": run_id,
        "image_id": image_id,
        "base_path": str(base_path.relative_to("/weights")),
        "gpu": gpu_type if gpu_count == 1 else f"{gpu_type}:{gpu_count}",
        "allowance": allowance,
        "environment": release["environment"],
        "app": release["app"],
        "contract": fingerprint(contract),
        "engine_environment": engine_environment,
        "gpu_type": gpu_type,
        "gpu_count": gpu_count,
        "recovery": recovery_volume,
        "initialization": transfer,
    }


@transaction.atomic
def claim(execution, staged):
    current = TrainingExecution.objects.select_for_update().get(pk=execution.pk)
    if current.submission:
        raise InputValidationError("An existing sandbox submission must be reconciled")
    if current.state not in {"qualified", "qualifying"} or current.job.status == "cancelled":
        raise InputValidationError("This execution no longer admits a provider submission")
    current.submission = {**staged, "state": "submitting", "intent_at": timezone.now().isoformat()}
    current.state = "submitting"
    current.save(update_fields=["submission", "state"])
    return current


def launch(execution, staged):
    current = claim(execution, staged)
    environment = staged["environment"]
    try:
        sandbox = modal.Sandbox.create(
            "python",
            "-m",
            "training_runtime.bridge",
            "--directory",
            "/execution",
            app=modal.App.lookup(staged["app"], environment_name=environment),
            name=staged["name"],
            image=modal.Image.from_id(staged["image_id"]),
            gpu=staged["gpu"],
            cpu=(8, 8),
            memory=(32768, 32768),
            timeout=staged["allowance"]["seconds"],
            block_network=True,
            secrets=[],
            include_oidc_identity_token=False,
            volumes={
                **(
                    {
                        "/initialization": modal.Volume.from_name(
                            staged["initialization"]["volume"], environment_name=environment
                        ).with_mount_options(
                            read_only=True, sub_path=staged["initialization"]["path"]
                        )
                    }
                    if staged.get("initialization")
                    else {}
                ),
                **(
                    {
                        "/recovery": modal.Volume.from_name(
                            staged["recovery"]["volume"], environment_name=environment
                        ).with_mount_options(read_only=True, sub_path=staged["recovery"]["path"])
                    }
                    if staged["recovery"]
                    else {}
                ),
                "/execution": modal.Volume.from_name(
                    staged["volume"], environment_name=environment
                ),
                "/inputs": modal.Volume.from_name(
                    "overmind-sft", environment_name=environment
                ).with_mount_options(read_only=True, sub_path=f"runs/{staged['run_id']}"),
                f"/weights/{staged['base_path']}": modal.Volume.from_name(
                    "overmind-weights", environment_name=environment
                ).with_mount_options(read_only=True, sub_path=staged["base_path"]),
            },
        )
    except Exception:
        TrainingExecution.objects.filter(pk=current.pk, state="submitting").update(
            state="submission_unknown"
        )
        raise
    acknowledge(current, sandbox.object_id)
    return sandbox.object_id


@transaction.atomic
def acknowledge(execution, provider_id):
    current = TrainingExecution.objects.select_for_update().get(pk=execution.pk)
    if current.provider_id and current.provider_id != provider_id:
        raise InputValidationError("This execution already belongs to another sandbox")
    if current.state in TERMINAL:
        raise InputValidationError("A terminal execution cannot acknowledge new provider work")
    current.provider_id = provider_id
    current.submission = {
        **current.submission,
        "state": "acknowledged",
        "acknowledged_at": timezone.now().isoformat(),
    }
    if current.state != "stopping":
        current.state = "qualifying" if current.qualification["state"] == "pending" else "qualified"
    current.save(update_fields=["provider_id", "submission", "state"])


def reconcile(execution):
    if execution.provider_id or not execution.submission:
        return execution
    saved = execution.submission
    try:
        sandbox = modal.Sandbox.from_name(
            saved["app"], saved["name"], environment_name=saved["environment"]
        )
    except modal.exception.NotFoundError:
        # This SDK cannot look up terminated sandboxes by name. Absence cannot authorize resubmission.
        return execution
    acknowledge(execution, sandbox.object_id)
    execution.refresh_from_db()
    return execution


def request(sandbox, path, *, payload=None):
    # Modal connect tokens require network access; exec uses its control plane while egress stays blocked.
    process = sandbox.exec(
        "python", "-m", "training_runtime.bridge_client", path, json.dumps(payload), timeout=25
    )
    content = process.stdout.read()
    if process.wait() != 0:
        raise RuntimeError("The isolated Training bridge request failed")
    if len(content.encode()) > 32 * 1024 * 1024:
        raise ValueError("Training bridge response exceeds its size limit")
    return json.loads(content)


def poll(execution):
    execution = reconcile(execution)
    if not execution.provider_id:
        return execution
    sandbox = modal.Sandbox.from_id(execution.provider_id)
    exit_code = sandbox.poll()
    if exit_code is not None:
        # Read committed journal records after a provider exit; don't manufacture success from exit code 0.
        volume = modal.Volume.from_name(
            execution.submission["volume"], environment_name=execution.submission["environment"]
        )
        try:
            events = json.loads(b"".join(volume.read_file("events.json")))
            remaining = [
                event for event in events if event["sequence"] > execution.observed_sequence
            ]
            for offset in range(0, len(remaining), 500):
                execution = training_execution.observe(
                    execution,
                    generation=execution.generation,
                    events=remaining[offset : offset + 500],
                )
        except (modal.exception.NotFoundError, FileNotFoundError):
            pass
        if execution.state not in TERMINAL:
            execution.state = "stopped" if execution.state == "stopping" else "failed"
            execution.completed_at = timezone.now()
            execution.save(update_fields=["state", "completed_at"])
        if not execution.submission.get("exit_confirmed_at"):
            execution.submission = {
                **execution.submission,
                "exit_code": exit_code,
                "exit_confirmed_at": timezone.now().isoformat(),
            }
            execution.save(update_fields=["submission"])
        training_supervisor.verify_controls(execution)
        return execution
    if execution.state in TERMINAL:
        sandbox.terminate(wait=True)
        return poll(execution)
    try:
        return poll_active(execution, sandbox)
    except (modal.exception.NotFoundError, modal.exception.ConflictError) as exc:
        if sandbox.poll() is None:
            if (
                isinstance(exc, modal.exception.ConflictError)
                and "shutting down" in str(exc).lower()
            ):
                return execution
            raise
        return poll(execution)


def poll_active(execution, sandbox):
    status = request(sandbox, "/status")
    if status.get("identity") != execution.program.fingerprint:
        raise ValueError("Provider sandbox identity does not match the retained program")
    if not status["process"] and execution.state != "stopping":
        request(sandbox, "/start", payload={"identity": execution.program.fingerprint})
    # Drain progress before delivering decisions made against an older observation cursor.
    while True:
        page = request(sandbox, f"/events?after={execution.observed_sequence}")
        execution = training_execution.observe(
            execution, generation=page["generation"], events=page["events"]
        )
        if len(page["events"]) < 100:
            break
    commands = training_execution.pending_controls(execution)
    if commands:
        request(sandbox, "/commands", payload={"commands": commands})
    if execution.state == "stopping":
        stop = execution.controls.filter(operation="stop").order_by("created_at").first()
        if stop and (timezone.now() - stop.created_at).total_seconds() >= 30:
            sandbox.terminate(wait=True)
            return poll(execution)
    if execution.state in TERMINAL:
        sandbox.terminate(wait=True)
        return poll(execution)
    else:
        training_supervisor.inspect(execution)
    return execution


def publish(execution):
    with transaction.atomic():
        execution = TrainingExecution.objects.select_for_update().get(pk=execution.pk)
        if receipt := execution.submission.get("published_artifact"):
            return receipt
        terminal = (
            execution.observations.filter(kind="state", payload__state="succeeded")
            .order_by("-sequence")
            .first()
        )
        if execution.state != "succeeded" or terminal is None:
            raise InputValidationError(
                "Only a confirmed successful execution can publish an artifact"
            )
        publication = execution.submission.get("publication")
        start = publication is None
        if start:
            now = timezone.now()
            publication = {
                "state": "submitting",
                "started_at": now.isoformat(),
            }
            execution.submission = {**execution.submission, "publication": publication}
            execution.save(update_fields=["submission"])
    release = execution.program.manifest["runtime"]
    if publication.get("state") == "failed":
        raise InputValidationError(
            publication.get("error") or "Artifact publication exceeded its deadline"
        )
    deadline = parse_datetime(publication["started_at"]) + timedelta(
        seconds=min(300, execution.limits["max_seconds"]) + 30
    )
    if start:
        call = (
            modal.Function.from_name(
                release["app"], "publish_native_training", environment_name=release["environment"]
            )
            .with_options(
                timeout=min(300, execution.limits["max_seconds"]),
                scaledown_window=2,
                buffer_containers=0,
                retries=0,
                cpu=(2, 2),
                memory=(4096, 4096),
            )
            .spawn(
                run_id=execution.submission["run_id"],
                volume_name=execution.submission["volume"],
                manifest=terminal.payload["artifact"],
                identity=terminal.payload["identity"],
            )
        )
        publication = {**publication, "state": "running", "call_id": call.object_id}
        with transaction.atomic():
            current = TrainingExecution.objects.select_for_update().get(pk=execution.pk)
            current.submission = {**current.submission, "publication": publication}
            current.save(update_fields=["submission"])
    elif not publication.get("call_id"):
        raise InputValidationError(
            "Artifact publication acknowledgement is unknown; reconcile the saved intent before retrying"
        )
    try:
        receipt = modal.FunctionCall.from_id(publication["call_id"]).get(timeout=0)
    except modal.exception.FunctionTimeoutError:
        error = "Artifact publication timed out after training completed; the execution checkpoint is retained"
        with transaction.atomic():
            current = TrainingExecution.objects.select_for_update().get(pk=execution.pk)
            current.submission = {
                **current.submission,
                "publication": {
                    **publication,
                    "state": "failed",
                    "error": error,
                    "completed_at": timezone.now().isoformat(),
                },
            }
            current.save(update_fields=["submission"])
        raise InputValidationError(error) from None
    except TimeoutError:
        if timezone.now() >= deadline:
            modal.FunctionCall.from_id(publication["call_id"]).cancel(terminate_containers=True)
            execution.submission = {
                **execution.submission,
                "publication": {**publication, "state": "failed"},
            }
            execution.save(update_fields=["submission"])
            raise InputValidationError("Artifact publication exceeded its deadline") from None
        return None
    if receipt.get("execution_artifact") != terminal.payload["identity"]:
        raise ValueError("Published artifact differs from the retained execution output")
    with transaction.atomic():
        current = TrainingExecution.objects.select_for_update().get(pk=execution.pk)
        current.submission = {
            **current.submission,
            "published_artifact": receipt,
            "publication": {
                **publication,
                "state": "succeeded",
                "completed_at": timezone.now().isoformat(),
            },
        }
        current.save(update_fields=["submission"])
    return receipt


def inspect_artifact(execution, *, path, offset=0, limit=8000):
    selected = PurePosixPath(path or "")
    if (
        not path
        or selected.is_absolute()
        or ".." in selected.parts
        or "\\" in path
        or str(selected) != path
        or len(selected.parts) < 2
        or selected.parts[0] not in {"workspace", "output", "qualification"}
        or selected.suffix not in {".json", ".jsonl", ".log", ".txt", ".csv", ".py"}
        or not 0 <= offset <= 64 * 1024 * 1024
        or not 1 <= limit <= 8000
    ):
        raise InputValidationError("Select a bounded text diagnostic in this execution workspace")
    saved = execution.submission
    if not saved.get("exit_confirmed_at") or not saved.get("volume"):
        raise InputValidationError("Diagnostic files require a confirmed provider exit")
    volume = modal.Volume.from_name(saved["volume"], environment_name=saved["environment"])
    content, consumed = bytearray(), 0
    try:
        for chunk in volume.read_file(path):
            start = max(0, offset - consumed)
            if start < len(chunk):
                content.extend(chunk[start : start + limit + 1 - len(content)])
            consumed += len(chunk)
            if len(content) > limit:
                break
    except (modal.exception.NotFoundError, FileNotFoundError) as exc:
        raise InputValidationError("This execution did not retain that diagnostic file") from exc
    return {
        "execution": str(execution.pk),
        "program_fingerprint": execution.program.fingerprint,
        "path": path,
        "offset_bytes": offset,
        "content": bytes(content[:limit]).decode(errors="replace"),
        "next_offset_bytes": offset + limit if len(content) > limit else None,
        "provenance": "retained program output; independently evaluate performance claims",
    }


def failure_evidence(execution):
    terminal = execution.observations.filter(kind="state").order_by("-sequence").first()
    result = {
        "runtime_result": terminal.payload if terminal else None,
        "provider_exit": execution.submission.get("exit_code"),
    }
    if execution.submission.get("exit_confirmed_at") and execution.submission.get("volume"):
        volume = modal.Volume.from_name(
            execution.submission["volume"], environment_name=execution.submission["environment"]
        )
        try:
            tail = b""
            for chunk in volume.read_file("stdout.log"):
                tail = (tail + chunk)[-12000:]
            result["runtime_log_tail"] = tail.decode(errors="replace")
        except (modal.exception.NotFoundError, FileNotFoundError):
            result["runtime_log_tail"] = None
    return result


def monitoring(execution):
    if not execution.provider_id:
        return {}
    if not execution.submission.get("exit_confirmed_at"):
        try:
            return request(modal.Sandbox.from_id(execution.provider_id), "/monitoring")
        except (modal.exception.ConflictError, modal.exception.NotFoundError):
            # Shutdown can begin after polling; the next reconciliation reads committed output.
            return {}
    volume = modal.Volume.from_name(
        execution.submission["volume"], environment_name=execution.submission["environment"]
    )
    try:
        return json.loads(b"".join(volume.read_file("workspace/monitoring.json")))
    except (modal.exception.NotFoundError, FileNotFoundError):
        return {}
