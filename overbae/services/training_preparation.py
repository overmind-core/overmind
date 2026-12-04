from __future__ import annotations

import gzip
import hashlib
import io
import json
import logging
import math
import tempfile
import uuid
from datetime import timedelta
from pathlib import Path

import modal
from django.conf import settings
from django.db import models, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from modal.exception import ConnectionError as ModalConnectionError
from modal.exception import (
    FunctionTimeoutError,
    InputCancellation,
    InternalError,
    NotFoundError,
    ServiceError,
)

from modal_shared.decisions import DECISION_OBJECTIVES
from modal_shared.modelfam import resolve
from modal_shared.preparation import processor_fingerprint as asset_fingerprint
from modal_shared.preparation import validate_preparation_report
from modal_shared.stacks import TRAIN_DECISION, TRAIN_KEV, train_function_name
from modal_shared.training_data import file_digest
from overbae.core.errors import InputValidationError
from overbae.modal.decision_catalog import get as decision_catalog_model
from overbae.modal.decision_catalog import training_refusal
from overbae.modal.model_registry import (
    get_hf_base,
    get_model_config_any_backend,
    get_unsloth_image,
)
from overbae.modal.training_type import training_context_length, training_enabled
from overbae.models import (
    DecisionJob,
    FinetuningJob,
    Project,
    ProjectMembership,
    TrainingPreparation,
)
from overbae.services import (
    operational_progress,
    provider_calls,
    training_provider,
    training_release,
)
from overbae.services.context_graph import canonical, fingerprint
from overbae.services.datasets import heartbeat
from overbae.services.datasets import rows as row_store
from overbae.services.datasets import use as dataset_use
from overbae.services.finetuning_policy import (
    estimated_training_context_length,
    snap_context_length,
    validate_requested_context_length,
)
from overbae.services.finetuning_validator import row_to_finetuning_line
from overbae.services.training_contract import dataset_objective
from overbae.services.training_execution import reported_total_steps

logger = logging.getLogger(__name__)

FINISHED_JOBS = (
    FinetuningJob.Status.SUCCEEDED,
    FinetuningJob.Status.FAILED,
    FinetuningJob.Status.CANCELLED,
)


def processor_fingerprint():
    return asset_fingerprint(Path(__file__).parent / "sft_assets")


def training_stack(model: str, objective: str) -> str:
    """The image a job prepares and trains on. A decision objective needs the qualified
    decision encoder, so it runs on the decision runtime unless its family brings its own
    (Kev); a foundation's chat image does not carry that encoder."""
    if objective not in DECISION_OBJECTIVES:
        return get_unsloth_image(model)
    family = resolve(get_hf_base(model) or model).train_image
    return family if family in {TRAIN_DECISION, TRAIN_KEV} else TRAIN_DECISION


def request_preparation(
    cell,
    model: str,
    context_length: int,
    *,
    validation_cell=None,
    training_type="lora",
    runtime=None,
):
    if runtime is None and settings.FINETUNING_BACKEND != "modal":
        raise InputValidationError(
            "Exact preprocessing is available for the Modal training backend."
        )
    model_config = get_model_config_any_backend(model)
    if not model_config:
        raise InputValidationError("Choose a catalog training model.")
    decision_model = decision_catalog_model(model)
    if decision_model and not decision_model["training_available"]:
        raise InputValidationError(training_refusal(decision_model))
    if training_type not in {"lora", "full"} or not training_enabled(model_config, training_type):
        raise InputValidationError("This model does not support the selected training type.")
    maximum = training_context_length(model_config, training_type)
    validate_requested_context_length(context_length, model_max=maximum)
    dataset_use.check(cell.dataset, "train", cell=cell)
    if validation_cell is not None:
        if validation_cell.dataset.project_id != cell.dataset.project_id:
            raise InputValidationError("Both datasets must belong to the same project.")
        dataset_use.check(validation_cell.dataset, "development", cell=validation_cell)
    objective = dataset_objective(cell)
    if objective in DECISION_OBJECTIVES and training_type != "lora":
        raise InputValidationError("Native decision training currently supports LoRA only.")
    if validation_cell is not None:
        validation_objective = dataset_objective(validation_cell)
        if (
            objective != validation_objective
            and not {objective, validation_objective} <= DECISION_OBJECTIVES
        ):
            raise InputValidationError(
                "Training and validation must use the same inference contract."
            )
    runtime = runtime or training_release.current()
    config = {
        "runtime": runtime,
        "objective": objective,
        "model": model,
        "tokenizer_model": get_hf_base(model),
        "context_length": context_length,
        "training_type": training_type,
        "cell": str(cell.id),
        "fingerprint": cell.fingerprint,
        "validation_cell": str(validation_cell.id) if validation_cell else None,
        "validation_fingerprint": validation_cell.fingerprint if validation_cell else None,
        "processor": runtime["processor"] if runtime else processor_fingerprint(),
        "data_format": runtime["data_format"],
        "stack": training_stack(model, objective),
    }
    signature = hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()
    preparation, _ = TrainingPreparation.objects.get_or_create(
        signature=signature,
        defaults={
            "cell": cell,
            "validation_cell": validation_cell,
            "config": config,
            "deadline": timezone.now() + timedelta(hours=24),
        },
    )
    return preparation


def pending(preparations):
    return preparations.filter(
        models.Q(state__in=["queued", "starting", "running"])
        | (
            models.Q(submission__has_key="intent_at")
            & ~models.Q(submission__has_key="exit_confirmed_at")
        )
    )


@transaction.atomic
def retry_preparation(preparation):
    current = TrainingPreparation.objects.select_for_update().get(pk=preparation.pk)
    if (
        current.state != "failed"
        or not current.report.get("retryable")
        or pending(TrainingPreparation.objects.filter(pk=current.pk)).exists()
        or (current.remote_id and not current.submission.get("exit_confirmed_at"))
    ):
        raise InputValidationError("This preprocessing operation cannot be retried safely.")
    history = list(current.submission.get("history", []))
    if current.submission:
        history.append(
            {
                **{key: value for key, value in current.submission.items() if key != "history"},
                "provider_id": current.remote_id,
            }
        )
    current.state, current.remote_id, current.report, current.error = "queued", "", {}, ""
    current.submission = {"history": history} if history else {}
    current.deadline = timezone.now() + timedelta(hours=24)
    current.save(
        update_fields=[
            "state",
            "remote_id",
            "report",
            "error",
            "submission",
            "deadline",
            "touched_at",
        ]
    )
    preparation.refresh_from_db()
    sync_setup_jobs(preparation)
    return preparation


def record_observation(prep, **changes):
    with transaction.atomic():
        current = TrainingPreparation.objects.select_for_update().get(pk=prep.pk)
        if current.submission.get("attempt") != prep.submission.get("attempt"):
            return None
        current.submission = {**current.submission, **changes}
        current.save(update_fields=["submission", "touched_at"])
        return current


def complete(prep, report, *, terminal_state):
    with transaction.atomic():
        current = TrainingPreparation.objects.select_for_update().get(pk=prep.pk)
        if (
            current.submission.get("attempt") != prep.submission.get("attempt")
            or current.remote_id != prep.remote_id
            or current.submission.get("exit_confirmed_at")
        ):
            return
        current.submission.update(
            exit_confirmed_at=timezone.now().isoformat(), terminal_state=terminal_state
        )
        if current.submission.get("cancel_requested_at"):
            report = {"retryable": True, "error": current.error or "Preprocessing was cancelled."}
        current.state = (
            "failed" if report.get("error") else "ready" if report["ready"] else "incompatible"
        )
        current.report, current.error = report, report.get("error", "")
        current.save(update_fields=["state", "report", "error", "submission", "touched_at"])
    # Wake after committing the provider receipt; periodic inspection recovers lost delivery.
    from overbae.services import research_wakes

    for campaign_id in (
        current.training_jobs.exclude(trial__isnull=True)
        .values_list("trial__campaign_id", flat=True)
        .distinct()
    ):
        research_wakes.campaign(campaign_id)


def inspect_call(prep):
    try:
        call = modal.FunctionCall.from_id(prep.remote_id)
        if prep.submission.get("cancel_requested_at"):
            try:
                call.cancel(terminate_containers=True)
            except Exception as error:
                record_observation(prep, observation_error=str(error)[:1000])
        try:
            raw = call.get(timeout=0)
        except (InputCancellation, FunctionTimeoutError) as error:
            if provider_calls.finished(call):
                complete(
                    prep,
                    {"retryable": True, "error": str(error) or "Preprocessing stopped."},
                    terminal_state="stopped",
                )
            return
        except TimeoutError:
            observe_progress(prep)
            return
        except Exception as error:
            if provider_calls.finished(call):
                complete(
                    prep,
                    {
                        "retryable": True,
                        "error": str(error)[:1000] or "Preprocessing worker failed.",
                    },
                    terminal_state="failed",
                )
            else:
                record_observation(prep, observation_error=str(error)[:1000])
            return
        if provider_calls.finished(call):
            complete(prep, validate_preparation_report(raw), terminal_state="returned")
    except (InputCancellation, Exception) as error:
        record_observation(prep, observation_error=str(error)[:1000])


@transaction.atomic
def request_stop(job):
    if not job.preparation_id:
        return
    prep = TrainingPreparation.objects.select_for_update().get(pk=job.preparation_id)
    if prep.training_jobs.exclude(status__in=["failed", "cancelled", "succeeded"]).exists():
        return
    if not pending(TrainingPreparation.objects.filter(pk=prep.pk)).exists():
        return
    prep.submission.setdefault("cancel_requested_at", timezone.now().isoformat())
    prep.error = "Preprocessing was cancelled."
    prep.save(update_fields=["submission", "error", "touched_at"])
    from overbae.tasks.training_preparation import inspect_preparation

    transaction.on_commit(lambda: inspect_preparation.delay(str(prep.pk)))


@transaction.atomic
def resolve_intent(preparation, *, provider_id, receipt, operator):
    current = (
        TrainingPreparation.objects.select_for_update()
        .select_related("cell__dataset")
        .get(pk=preparation.pk)
    )
    if not ProjectMembership.objects.filter(
        project_id=current.cell.dataset.project_id,
        project__is_active=True,
        user_id=operator.pk,
        user__is_active=True,
    ).exists():
        raise InputValidationError("Intent resolution requires active project membership")
    submission = current.submission
    if (
        not submission.get("intent_at")
        or not isinstance(receipt, dict)
        or not isinstance(provider_id, str)
        or not provider_id
        or len(provider_id) > 255
    ):
        raise InputValidationError("Resolve a retained preparation submission intent")
    expected = {
        "provider_id": provider_id,
        **{
            name: submission.get(name)
            for name in (
                "preparation",
                "attempt",
                "signature",
                "app",
                "function",
                "environment",
                "rows_sha256",
            )
        },
    }
    if any(receipt.get(name) != value for name, value in expected.items()) or not receipt.get(
        "source"
    ):
        raise InputValidationError(
            "The creation receipt must identify this exact provider intent and its source"
        )
    if len(canonical(receipt).encode()) > 32768:
        raise InputValidationError("Creation receipts are limited to 32 KiB")
    identity = fingerprint({"receipt": receipt, "operator": str(operator.pk)})
    prior = submission.get("intent_resolution")
    if prior:
        if prior["fingerprint"] != identity:
            raise InputValidationError("This intent already has a different retained resolution")
        return current
    if current.remote_id not in {"", provider_id}:
        raise InputValidationError("A resolution cannot replace an acknowledged provider identity")
    current.remote_id = provider_id
    current.submission["intent_resolution"] = {
        "receipt": receipt,
        "operator": str(operator.pk),
        "fingerprint": identity,
        "at": timezone.now().isoformat(),
        "verification": "operator_attestation",
    }
    current.save(update_fields=["remote_id", "submission", "touched_at"])
    from overbae.tasks.training_preparation import inspect_preparation

    transaction.on_commit(lambda: inspect_preparation.delay(str(current.pk)))
    return current


@transaction.atomic
def retain_consumer(prep, job_id):
    current = TrainingPreparation.objects.select_for_update().get(pk=prep.pk)
    if not current.submission.get("attempt") or current.submission.get("exit_confirmed_at"):
        return
    if (
        not current.training_jobs.filter(pk=job_id)
        .exclude(status__in=["failed", "cancelled", "succeeded"])
        .exists()
    ):
        return
    consumers = current.submission.setdefault("consumers", [])
    if str(job_id) not in consumers:
        consumers.append(str(job_id))
        current.save(update_fields=["submission", "touched_at"])


@transaction.atomic
def begin_preparation(cell, model, context_length, *, user, retry_failed=False, **kwargs):
    Project.objects.select_for_update().get(pk=cell.dataset.project_id)
    prep = request_preparation(cell, model, context_length, **kwargs)
    retrying = retry_failed and prep.state == "failed"
    if retrying:
        retry_preparation(prep)
    if not prep.training_jobs.exists() or (
        retrying
        and not prep.training_jobs.exclude(
            status__in=[
                FinetuningJob.Status.FAILED,
                FinetuningJob.Status.CANCELLED,
                FinetuningJob.Status.SUCCEEDED,
            ]
        ).exists()
    ):
        FinetuningJob.objects.create(
            project_id=prep.cell.dataset.project_id,
            dataset=prep.cell.dataset,
            cell=prep.cell,
            validation_cell=prep.validation_cell,
            validation_dataset=prep.validation_cell.dataset if prep.validation_cell_id else None,
            triggered_by=user,
            preparation=prep,
            base_model=prep.config["model"],
            provider=FinetuningJob.Provider.MODAL,
            name=f"{prep.cell.dataset.name} · {prep.config['model'].split('/')[-1]}",
            hyperparameters={
                "context_length": prep.config["context_length"],
                "objective": prep.config["objective"],
                "training_type": {
                    "type": "Full" if prep.config["training_type"] == "full" else "Lora"
                },
            },
            status=FinetuningJob.Status.PREPROCESSING,
            eval_model_before=False,
            eval_model_after=False,
        )
    if decision_catalog_model(model):
        for training_job in prep.training_jobs.all():
            DecisionJob.objects.get_or_create(finetuning_job=training_job)
    for job_id in prep.training_jobs.values_list("pk", flat=True):
        retain_consumer(prep, job_id)
    sync_setup_jobs(prep)
    return prep


def _estimated_tokens(*cells) -> int:
    return max(
        (
            int((cell.stats or {}).get("max_token_length") or 0)
            for cell in cells
            if cell is not None
        ),
        default=0,
    )


def _matches_estimate(context, estimated_tokens, maximum) -> bool:
    # The row-length bucket is the first preprocessing pass, not a chosen context.
    return int(context) == estimated_training_context_length(estimated_tokens, model_max=maximum)


def _adopt_measured_context(prep):
    if prep.state != "incompatible":
        return prep
    exact = int((prep.report or {}).get("max_tokens") or 0)
    context = int(prep.config["context_length"])
    if exact <= context:
        return prep
    maximum = training_context_length(
        get_model_config_any_backend(prep.config["model"]), prep.config["training_type"]
    )
    if maximum is not None and exact > maximum:
        return prep
    raised = snap_context_length(model_max=maximum, requested=exact)
    if raised == context:
        return prep
    measured = request_preparation(
        prep.cell,
        prep.config["model"],
        raised,
        validation_cell=prep.validation_cell,
        training_type=prep.config["training_type"],
        runtime=prep.config.get("runtime"),
    )
    moved = (
        FinetuningJob.objects.filter(preparation=prep, requested_configuration={})
        .exclude(status="cancelled")
        .update(preparation=measured)
    )
    if not moved:
        return prep
    if measured.state == "queued":
        from overbae.tasks.training_preparation import inspect_preparation

        inspect_preparation.delay(str(measured.id))
    return measured


def sync_setup_jobs(prep):
    prep = _adopt_measured_context(prep)
    failed = prep.state in {"failed", "incompatible"}
    status = (
        FinetuningJob.Status.FAILED
        if failed
        else FinetuningJob.Status.AWAITING_LAUNCH
        if prep.state == "ready"
        else FinetuningJob.Status.PREPROCESSING
    )
    progress = {
        "phase": "awaiting_launch" if prep.state == "ready" else "preprocessing",
        "preparation": {
            "id": str(prep.pk),
            "state": prep.state,
            "report": prep.report,
            **(prep.report.get("progress") or {}),
        },
    }
    # Only setup jobs follow the tokenization receipt; launched and cancelled jobs own their state.
    prep.training_jobs.filter(requested_configuration={}, trial__isnull=True).exclude(
        status="cancelled"
    ).update(
        status=status,
        progress=progress,
        error_message=preparation_error(prep) if failed else "",
        completed_at=prep.touched_at if failed else None,
        updated_at=timezone.now(),
    )


def setup_job_for_launch(values, runtime):
    hp = values.get("hyperparameters") or {}
    return (
        FinetuningJob.objects.filter(
            project=values["project"],
            cell=values["cell"],
            validation_cell=values.get("validation_cell")
            if values.get("validation_enabled", True)
            else None,
            base_model=values["base_model"],
            status__in=[FinetuningJob.Status.PREPROCESSING, FinetuningJob.Status.AWAITING_LAUNCH],
            requested_configuration={},
            preparation__config__runtime=runtime,
            preparation__config__context_length=hp.get("context_length"),
            preparation__config__training_type="full"
            if (hp.get("training_type") or {}).get("type") == "Full"
            else "lora",
        )
        .select_for_update()
        .first()
    )


def observe_progress(prep):
    try:
        volume = modal.Volume.from_name(
            "overmind-sft", environment_name=prep.config["runtime"]["environment"]
        )
        content = bytearray()
        for chunk in volume.read_file(f"/preparations/{prep.id}/progress.json"):
            content.extend(chunk)
            if len(content) > 65536:
                return
        raw = json.loads(content)
        progress = {
            key: raw[key]
            for key in ("completed_rows", "reused_rows", "committed_shards", "updated_at")
            if isinstance(raw.get(key), (int, float)) and math.isfinite(raw[key]) and raw[key] >= 0
        }
        progress["stage"] = str(raw.get("stage", "tokenizing"))[:80]
        progress["total_rows"] = prep.cell.rows + (
            prep.validation_cell.rows if prep.validation_cell_id else 0
        )
        TrainingPreparation.objects.filter(
            pk=prep.pk, state="running", remote_id=prep.remote_id
        ).update(report={"progress": progress}, touched_at=timezone.now())
        operational_progress.preparation(prep, progress)
    except (
        OSError,
        ValueError,
        TypeError,
        ModalConnectionError,
        InternalError,
        ServiceError,
        NotFoundError,
    ):
        return


def live_progress_for_job(job):
    progress = dict(job.progress) if isinstance(job.progress, dict) else {}
    if job.status == "deploying":
        deployment = getattr(job, "deployed_model", None)
        progress["stage"] = (
            "deployment_queued"
            if deployment is None or deployment.status == "queued"
            else "deploying"
        )
        progress["stage_label"] = (
            "Queued for deployment"
            if progress["stage"] == "deployment_queued"
            else "Deploying model"
        )
    if progress.get("total_steps") is None:
        execution = job.executions.order_by("-generation").first()
        total = reported_total_steps(execution) if execution else None
        if total is not None:
            progress["total_steps"] = total
            step = progress.get("trained_steps")
            if type(step) is int:
                progress["percent"] = min(100.0, 100.0 * step / total)
    binding = progress.get("preparation")
    if (
        job.status not in {"preparing", "preprocessing", "awaiting_launch"}
        or not isinstance(binding, dict)
        or not binding.get("id")
    ):
        return progress
    current = (
        TrainingPreparation.objects.filter(
            pk=binding["id"], cell__dataset__project_id=job.project_id
        )
        .values("state", "report")
        .first()
    )
    if current:
        report = current["report"] or {}
        progress["preparation"] = {
            **binding,
            "state": current["state"],
            "report": report,
            **(report.get("progress") or {}),
        }
    return progress


def admitted_consumers(prep):
    # Submission authority checks campaign admission, which imports preprocessing.
    from overbae.services import training_submission

    project = Project.objects.filter(pk=prep.cell.dataset.project_id, is_active=True).first()
    if project is None:
        return False, []
    jobs = list(prep.training_jobs.select_related("trial__campaign__research_assignment"))
    admitted = []
    for job in jobs:
        if (
            job.is_terminal
            or not ProjectMembership.objects.filter(
                project_id=job.project_id,
                project__is_active=True,
                user_id=job.triggered_by_id,
                user__is_active=True,
            ).exists()
        ):
            continue
        try:
            training_submission.require_authority(job, continuation=True)
        except InputValidationError:
            continue
        admitted.append(str(job.pk))
    return not jobs or bool(admitted), admitted


def advance(preparation_id):
    now = timezone.now()
    with transaction.atomic():
        prep = (
            TrainingPreparation.objects.select_for_update(of=("self",))
            .select_related("cell", "validation_cell")
            .get(pk=preparation_id)
        )
        if prep.submission.get("exit_confirmed_at") or (
            prep.state in {"ready", "incompatible", "failed"}
            and not prep.submission.get("intent_at")
        ):
            return
        # Old active receipts can be inspected, but never submitted a second time.
        if prep.state in {"starting", "running"} and not prep.submission.get("attempt"):
            prep.submission.update(
                attempt=str(uuid.uuid4()), intent_at=prep.touched_at.isoformat(), historical=True
            )
        allowed, consumers = admitted_consumers(prep)
        if not allowed:
            prep.submission.setdefault("cancel_requested_at", now.isoformat())
            prep.error = "Preprocessing execution authority ended."
        expired = prep.deadline <= now
        if expired:
            prep.submission.setdefault("cancel_requested_at", now.isoformat())
            prep.error = "Preprocessing exceeded its deadline."
        if (expired or prep.submission.get("cancel_requested_at")) and not prep.submission.get(
            "intent_at"
        ):
            prep.state, prep.report = "failed", {"retryable": True}
            prep.save(update_fields=["state", "error", "report", "submission", "touched_at"])
            return
        starting = prep.state == "queued" and not prep.submission.get("intent_at")
        if starting:
            prep.state = "starting"
            prep.submission.update(
                attempt=str(uuid.uuid4()),
                claimed_at=now.isoformat(),
                consumers=consumers,
            )
        elif prep.state == "starting" and not prep.submission.get("intent_at"):
            if parse_datetime(
                prep.submission.get("preflight_touched_at", prep.submission["claimed_at"])
            ) >= now - timedelta(seconds=heartbeat.STALE_SECONDS):
                return
            # The worker stopped before it asked Modal for anything, so it starts again
            # under a new attempt; the old one can no longer write.
            starting = True
            prep.submission.pop("preflight_touched_at", None)
            prep.submission.update(
                attempt=str(uuid.uuid4()), claimed_at=now.isoformat(), consumers=consumers
            )
        prep.save(update_fields=["state", "error", "submission", "touched_at"])
    if not starting:
        if prep.remote_id:
            inspect_call(prep)
        return

    def touch():
        with transaction.atomic():
            current = (
                TrainingPreparation.objects.select_for_update()
                .filter(
                    pk=prep.pk,
                    state="starting",
                    submission__attempt=prep.submission["attempt"],
                    submission__intent_at__isnull=True,
                )
                .first()
            )
            if current is not None:
                current.submission["preflight_touched_at"] = timezone.now().isoformat()
                current.save(update_fields=["submission", "touched_at"])

    # The export, the volume slot and the upload can each take minutes.
    beat = heartbeat.start(touch, owner=f"training preparation {prep.pk}")
    try:
        if starting:
            training_release.verify(prep.config["runtime"])
            for cell in (prep.cell, prep.validation_cell):
                if cell is None:
                    continue
                row_store.verify(cell)
                expected = prep.config[
                    "fingerprint" if cell.id == prep.cell_id else "validation_fingerprint"
                ]
                if cell.fingerprint != expected:
                    raise ValueError("Dataset version changed before preprocessing.")
            total_rows = prep.cell.rows + (prep.validation_cell.rows if prep.validation_cell else 0)
            report_interval = max(1, min(1000, total_rows // 10))

            def report_export(stage, completed_rows):
                with transaction.atomic():
                    current = (
                        TrainingPreparation.objects.select_for_update()
                        .filter(
                            pk=prep.pk,
                            state="starting",
                            submission__attempt=prep.submission["attempt"],
                        )
                        .first()
                    )
                    if current is None:
                        return
                    current.submission["preflight_touched_at"] = timezone.now().isoformat()
                    current.report = {
                        "progress": {
                            "stage": stage,
                            "completed_rows": completed_rows,
                            "total_rows": total_rows,
                        }
                    }
                    current.save(update_fields=["report", "submission", "touched_at"])
                operational_progress.preparation(
                    prep,
                    {"stage": stage, "completed_rows": completed_rows, "total_rows": total_rows},
                )

            completed_rows = 0
            report_export("exporting", completed_rows)
            with tempfile.TemporaryDirectory(prefix="training-preparation-") as directory:
                source = Path(directory) / "rows.jsonl.gz"
                with (
                    source.open("wb") as raw,
                    gzip.GzipFile(
                        filename="", fileobj=raw, mode="wb", compresslevel=1, mtime=0
                    ) as compressed,
                    io.TextIOWrapper(compressed, encoding="utf-8") as stream,
                ):
                    for cell in (prep.cell, prep.validation_cell):
                        if cell is None:
                            continue
                        for row in row_store.iter_rows(cell):
                            stream.write(
                                json.dumps(
                                    {
                                        **row_to_finetuning_line(row),
                                        "source_row": row.extra.get("source_row", row.index),
                                        "cell": str(cell.id),
                                    }
                                )
                                + "\n"
                            )
                            completed_rows += 1
                            if (
                                completed_rows % report_interval == 0
                                or completed_rows == total_rows
                            ):
                                report_export("exporting", completed_rows)
                digest = file_digest(source)
                report_export("uploading", completed_rows)
                remote = f"/preparations/{prep.id}/rows.jsonl.gz"
                volume = modal.Volume.from_name(
                    "overmind-sft", environment_name=prep.config["runtime"]["environment"]
                )
                # Same cap as training-file commits. A launch wave otherwise stacks layers
                # until Modal refuses every writer on this volume.
                from overbae.services.training_transfer import VOLUME_WRITERS
                from overbae.tasks.utils.task_lock import hold_one_slot

                with (
                    hold_one_slot("sft-volume", VOLUME_WRITERS, timeout=3600),
                    volume.batch_upload(force=True) as batch,
                ):
                    batch.put_file(source, remote)
            function = modal.Function.from_name(
                prep.config["runtime"]["app"],
                "prepare_" + train_function_name(prep.config["stack"]),
                environment_name=prep.config["runtime"]["environment"],
            )
            function.info()
            limits = [
                hp["execution_limits"]
                for hp in prep.training_jobs.values_list("hyperparameters", flat=True)
                if hp.get("execution_limits")
            ]
            if limits:
                cost_limits = [
                    item["max_cost_usd"] for item in limits if item["max_cost_usd"] is not None
                ]
                lease = training_provider.compute_allowance(
                    {
                        "max_seconds": min(item["max_seconds"] for item in limits),
                        "max_cost_usd": min(cost_limits) * 0.1 if cost_limits else None,
                    },
                    gpu_type="H100",
                    gpu_count=0,
                    cpu_count=8,
                    memory_gib=8,
                )
                function = function.with_options(
                    timeout=lease["seconds"],
                    scaledown_window=2,
                    buffer_containers=0,
                    retries=0,
                    cpu=(8, 8),
                    memory=(8192, 8192),
                )
                # A Function timeout is per attempt; the persisted deadline also bounds retries.
                prep.deadline = min(
                    prep.deadline, timezone.now() + timedelta(seconds=lease["seconds"] + 30)
                )
            with transaction.atomic():
                current = TrainingPreparation.objects.select_for_update().get(pk=prep.pk)
                if (
                    current.state != "starting"
                    or current.submission.get("attempt") != prep.submission["attempt"]
                    or current.deadline <= timezone.now()
                    or current.submission.get("cancel_requested_at")
                ):
                    return
                allowed, consumers = admitted_consumers(current)
                if not allowed:
                    current.submission.setdefault("cancel_requested_at", timezone.now().isoformat())
                    current.state, current.error, current.report = (
                        "failed",
                        "Preprocessing execution authority ended.",
                        {"retryable": True},
                    )
                    current.save(
                        update_fields=["state", "error", "report", "submission", "touched_at"]
                    )
                    return
                current.submission["consumers"] = sorted(
                    set(current.submission.get("consumers", [])) | set(consumers)
                )
                current.deadline = min(current.deadline, prep.deadline)
                current.submission.update(
                    intent_at=timezone.now().isoformat(),
                    preparation=str(prep.pk),
                    signature=prep.signature,
                    app=prep.config["runtime"]["app"],
                    environment=prep.config["runtime"]["environment"],
                    function="prepare_" + train_function_name(prep.config["stack"]),
                    rows_sha256=digest,
                )
                current.save(update_fields=["deadline", "submission", "touched_at"])
                prep = current
            call = function.spawn(
                str(prep.id), {**prep.config, "rows_path": "/data" + remote, "rows_sha256": digest}
            )
            with transaction.atomic():
                current = TrainingPreparation.objects.select_for_update().get(pk=prep.pk)
                if current.submission.get("attempt") != prep.submission["attempt"]:
                    raise InputValidationError(
                        "Preparation submission attempt changed before acknowledgement"
                    )
                if current.remote_id not in {"", call.object_id}:
                    raise InputValidationError("Preparation already has another provider identity")
                current.remote_id = call.object_id
                if not current.submission.get("exit_confirmed_at"):
                    current.state = "running"
                current.submission["acknowledged_at"] = timezone.now().isoformat()
                current.save(update_fields=["state", "remote_id", "submission", "touched_at"])
            if current.submission.get("cancel_requested_at"):
                inspect_call(current)
    except Exception as exc:
        with transaction.atomic():
            current = TrainingPreparation.objects.select_for_update().get(pk=prep.pk)
            if current.submission.get("attempt") != prep.submission.get("attempt"):
                return
            if current.submission.get("intent_at"):
                current.submission["observation_error"] = str(exc)[:1000]
                current.save(update_fields=["submission", "touched_at"])
                return
            volume_busy = "too many layers" in str(exc).lower()
            current.state = "queued" if volume_busy else "failed"
            current.error = "" if volume_busy else str(exc)[:1000]
            current.report = {} if volume_busy else {"retryable": isinstance(exc, NotFoundError)}
            current.save(update_fields=["state", "error", "report", "touched_at"])
    finally:
        beat.set()


def ready_for_job(job, context_length):
    prep = request_preparation(
        job.cell,
        job.base_model,
        context_length,
        runtime=training_release.for_job(job),
        validation_cell=job.validation_cell if job.validation_enabled else None,
        training_type="full"
        if (job.hyperparameters or {}).get("training_type", {}).get("type") == "Full"
        else "lora",
    )
    if prep.state != "ready":
        raise ValueError(
            prep.error or "Exact preprocessing is not ready for this training configuration."
        )
    FinetuningJob.objects.filter(pk=job.pk).update(preparation=prep)
    retain_consumer(prep, job.pk)
    return prep


def for_job(job):
    hp = job.hyperparameters or {}
    kind = "full" if hp.get("training_type", {}).get("type") == "Full" else "lora"
    config = get_model_config_any_backend(job.base_model) or {}
    maximum = training_context_length(config, kind)
    validation = job.validation_cell if job.validation_enabled else None
    estimated_tokens = _estimated_tokens(job.cell, validation)
    explicit_context = (
        (getattr(job, "requested_configuration", {}) or {})
        .get("configuration", {})
        .get("hyperparameters", {})
        or {}
    ).get("context_length")
    pinned = int(explicit_context) if explicit_context else None
    # A pin that is not the estimate still starts there. Measured rows that do not fit raise it.
    frozen = pinned is not None and not _matches_estimate(pinned, estimated_tokens, maximum)
    context = (
        pinned
        if frozen
        else estimated_training_context_length(
            estimated_tokens,
            model_max=maximum,
            requested=pinned or (int(hp.get("context_length") or 0) or None),
        )
    )
    prep = request_preparation(
        job.cell,
        job.base_model,
        context,
        validation_cell=validation,
        runtime=training_release.for_job(job),
        training_type=kind,
    )
    exact_tokens = int(prep.report.get("max_tokens") or 0)
    if (
        prep.state == "incompatible"
        and exact_tokens > context
        and (maximum is None or exact_tokens <= maximum)
    ):
        # Recheck every row at the measured size; length can coexist with other errors.
        context = snap_context_length(model_max=maximum, requested=exact_tokens)
        prep = request_preparation(
            job.cell,
            job.base_model,
            context,
            validation_cell=validation,
            runtime=training_release.for_job(job),
            training_type=kind,
        )
    FinetuningJob.objects.filter(pk=job.pk).update(preparation=prep)
    retain_consumer(prep, job.pk)
    return prep


def preparation_error(prep):
    if prep.error:
        return prep.error
    longest = int(prep.report.get("max_tokens") or 0)
    context = int(prep.config["context_length"])
    if longest > context:
        return (
            f"The longest training or validation row needs {longest:,} tokens; "
            f"the selected training context is {context:,}. "
            "Choose a model with a larger training context or restructure the affected rows "
            "in the data workshop. No rows were truncated or dropped."
        )
    return (
        f"{prep.report.get('incompatible_rows', 0)} rows are incompatible with this "
        "training configuration. Inspect the preprocessing report for the affected rows."
    )


def retry_for_job(job):
    if settings.FINETUNING_BACKEND != "modal" or job.remote_job_id:
        return
    prep = for_job(job)
    if prep.state == "failed":
        retry_preparation(prep)
    elif prep.state == "incompatible":
        raise InputValidationError(
            "Training data is incompatible with this configuration. Inspect the preprocessing report."
            if prep.error
            else preparation_error(prep)
        )
