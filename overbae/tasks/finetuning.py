"""One fine-tune, in four steps: ``follow_training`` checks it, ``export_training`` selects
its rows, ``submit_training`` starts the remote run, and ``follow_training`` observes that run.
Provider-specific logic lives in :mod:`overbae.services.finetuning_runner`; the active
provider comes from the ``FINETUNING_BACKEND`` environment variable."""

from __future__ import annotations

import json
import logging
import math
import os
import shutil
import tempfile
import time
from itertools import chain
from typing import Any

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from procrastinate import RetryStrategy

from modal_shared.decisions import DECISION_OBJECTIVES
from modal_shared.training_telemetry import STARTUP_LABELS
from overbae.jobs import JobAborted, enqueue, failure_level, pending, recovered, task
from overbae.models import FinetuningJob, FinetuningJobEvent
from overbae.services import (
    finetuning_eval,
    finetuning_runner,
    operational_progress,
    training_agent,
    training_monitoring,
    training_submission,
    training_transfer,
)
from overbae.services.datasets import paths
from overbae.services.datasets import rows as row_store
from overbae.services.deployment import ensure_training_deployment
from overbae.services.training_preparation import for_job, preparation_error

logger = logging.getLogger(__name__)

ACTIVE = (
    FinetuningJob.Status.QUEUED,
    FinetuningJob.Status.PREPARING,
    FinetuningJob.Status.RUNNING,
    FinetuningJob.Status.SUBMISSION_UNKNOWN,
)
# A run that ended is followed until its deployment exists.
UNFINISHED = Q(status__in=ACTIVE) | Q(
    status=FinetuningJob.Status.DEPLOYING, deployed_model__isnull=True
)
LOOK_SECONDS = 15
# Fail on silence, not duration: 20 missed looks are about 5 minutes of a dead provider.
STALL_S = 30 * 60
POLL_ERROR_LIMIT = 20


@task(
    "background",
    once=True,
    retry=RetryStrategy(max_attempts=4, wait=30, linear_wait=60),
    about="FinetuningJob.project",
)
def collect_training_evidence(job_id):
    job = FinetuningJob.objects.filter(pk=job_id).first()
    if job is None or not job.remote_job_id:
        return
    snapshot = finetuning_runner.get_runner(job.provider, job=job).poll(job.remote_job_id)
    payload = (snapshot.raw or {}).get("monitoring")
    if not payload:
        return
    summary = training_monitoring.observe(job, payload, collect_examples=True)
    with transaction.atomic():
        current = FinetuningJob.objects.select_for_update().filter(pk=job.pk).first()
        if current is None:
            return
        progress = current.progress or {}
        monitoring = {
            **(progress.get("monitoring") or summary),
            "collection": summary["collection"],
        }
        FinetuningJob.objects.filter(pk=job.pk).update(
            progress={**progress, "monitoring": monitoring}
        )
    if summary["collection"]["state"] == "unavailable":
        raise RuntimeError(summary["collection"]["error"])


def _training_line(row) -> str:
    from overbae.services.finetuning_validator import row_to_finetuning_line

    return json.dumps(row_to_finetuning_line(row))


def _write_rows(rows, *, prefix: str) -> tuple[str, int]:
    """Rows → a temp JSONL the runner uploads; the caller unlinks it."""
    written = 0
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".jsonl", prefix=prefix, encoding="utf-8", delete=False
    ) as f:
        path = f.name
        for row in rows:
            f.write(_training_line(row) + "\n")
            written += 1
    return path, written


def _build_training_jsonl(version) -> tuple[str, int]:
    row_store.verify(version)
    return _write_rows(row_store.iter_rows(version), prefix="ft-train-")


def _resolve_train_val_paths(job) -> tuple[str, str | None, int, dict]:
    """Returns ``(training_path, validation_path | None, num_train_rows, event_metadata)``."""
    from overbae.services.datasets import lineage
    from overbae.services.finetuning_split import split_datapoint_ids

    meta: dict[str, Any] = {
        "train_examples": 0,
        "val_examples": 0,
        "validation_mode": "off",
        "split_method": job.split_method,
        "split_warnings": [],
    }
    version = job.cell
    if version is None:
        raise RuntimeError("This job has no pinned version.")

    if not job.validation_enabled:
        training_path, num_train = _build_training_jsonl(version)
        meta["train_examples"] = num_train
        return training_path, None, num_train, meta

    if job.validation_cell_id:
        training_path, num_train = _build_training_jsonl(version)
        row_store.verify(job.validation_cell)
        validation_path, num_val = _write_rows(
            row_store.iter_rows(job.validation_cell), prefix="ft-val-"
        )
        meta.update(
            {"train_examples": num_train, "val_examples": num_val, "validation_mode": "separate"}
        )
        return training_path, validation_path, num_train, meta

    row_store.verify(version)
    train_ids, val_ids, warnings = split_datapoint_ids(
        row_store.iter_rows(version),
        job.validation_split_ratio,
        method=job.split_method,
        group_by=version.dataset.source_spec.get("split", {}).get("group_by", []),
        stratify_by=version.dataset.source_spec.get("split", {}).get("stratify_by"),
        lineage=(keys for _, keys in lineage.read(version)),
    )
    train_ids, val_ids = set(train_ids), set(val_ids)
    training_path, num_train = _write_rows(
        (row for row in row_store.iter_rows(version) if row.id in train_ids), prefix="ft-train-"
    )
    validation_path, num_val = _write_rows(
        (row for row in row_store.iter_rows(version) if row.id in val_ids), prefix="ft-val-"
    )
    meta.update(
        {
            "train_examples": num_train,
            "val_examples": num_val,
            "validation_mode": "split",
            "split_warnings": warnings,
        }
    )
    return training_path, validation_path, num_train, meta


def _validate_jsonl_or_fail(jsonl_path: str) -> None:
    from overbae.services.finetuning_validator import validate_decision_rows, validate_rows

    with open(jsonl_path, encoding="utf-8") as source:
        rows = (json.loads(line) for line in source if line.strip())
        first = next(rows, None)
        selected = chain([first], rows) if first is not None else iter(())
        result = (
            validate_decision_rows(selected)
            if isinstance(first, dict) and "decision" in first
            else validate_rows(list(selected))
        )
    if not result.valid:
        raise RuntimeError("; ".join(result.errors) or "Dataset failed validation.")


def _record_event(job, event_type: str, message: str = "", data: dict | None = None) -> None:
    FinetuningJobEvent.objects.create(
        job=job,
        event_type=event_type,
        message=message or "",
        data=data or {},
    )


@transaction.atomic
def _transition(job, status: str, *, message: str = "", error: str = "") -> None:
    from overbae.services.finetuning_runner import sanitize_job_error

    updates: dict[str, Any] = {"status": status}
    now = timezone.now()
    if status == FinetuningJob.Status.RUNNING and job.started_at is None:
        updates["started_at"] = now
    if status in {
        FinetuningJob.Status.SUCCEEDED,
        FinetuningJob.Status.FAILED,
        FinetuningJob.Status.CANCELLED,
    }:
        updates["completed_at"] = now
    # DEPLOYING is a transient state — completed_at is set when deployment finishes
    if error:
        updates["error_message"] = sanitize_job_error(error)

    FinetuningJob.objects.filter(pk=job.pk).update(**updates)
    job.refresh_from_db()
    operational_progress.training(job)
    _record_event(
        job,
        "status_change",
        message=message or f"→ {status}",
        data={"status": status, **({"error": error} if error else {})},
    )


def _remote_id(job) -> str:
    return job.remote_job_id


def _progress_fingerprint(progress):
    metrics = progress.get("metrics") or {}
    diagnostics = progress.get("diagnostics") or {}
    download = progress.get("download") or {}
    # The committer heartbeat proves liveness, not forward progress of the training process.
    return (
        progress.get("trained_steps"),
        progress.get("latest_train_loss"),
        progress.get("latest_eval_loss"),
        len(progress.get("checkpoints") or []),
        *(len(metrics.get(key) or []) for key in ("loss", "learning_rate", "grad_norm")),
        progress.get("stage") or "",
        *(
            diagnostics.get(key)
            for key in ("attempt", "completed", "total", "unit", "checkpoint_step", "restored_step")
        ),
        *(download.get(key) for key in ("pct", "downloaded_gb", "total_gb")),
    )


def _finite_json(value):
    # Postgres json rejects NaN and Infinity; Python's encoder emits them.
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {key: _finite_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_finite_json(item) for item in value]
    return value


def _persist_snapshot_progress(job, snap, *, tick_evals: bool) -> None:
    from overbae.services.finetuning_runner import progress_from_snapshot

    job.refresh_from_db(
        fields=[
            "started_at",
            "status",
            "result",
            "progress",
            "output_model_name",
            "eval_dataset_id",
            "eval_set_id",
        ]
    )
    progress = progress_from_snapshot(snap, started_at=job.started_at)
    monitoring = (snap.raw or {}).get("monitoring") if isinstance(snap.raw, dict) else None
    if monitoring:
        progress["monitoring"] = training_monitoring.observe(job, monitoring)
        if progress["monitoring"]["collection"]["state"] in {"pending", "unavailable"}:
            enqueue(collect_training_evidence, job.pk, delay=30)
    if snap.state in {"failed", "error", "cancelled"}:
        training_monitoring.interrupt(job, reason=snap.state)
    if snap.state in {"succeeded", "failed", "error", "cancelled"}:
        training_agent.expire(job)
    prev = job.progress if isinstance(job.progress, dict) else {}
    for key in (
        "judge_evals",
        "base_model_call",
        "preparation",
        "submission_recoveries",
        "monitoring",
        "monitoring_manifest",
    ):
        if key in prev and key not in progress:
            progress[key] = prev[key]

    if isinstance(snap.raw, dict) and "run_id" in snap.raw:
        activity = list(prev.get("activity") or [])
        if (
            not progress.get("stage")
            and prev.get("stage") in {"transferring", "starting_training_worker"}
            and snap.state not in {"succeeded", "failed", "cancelled"}
        ):
            progress["stage"] = prev["stage"]
            progress["phase"] = prev.get("phase") or progress.get("phase")
            progress["diagnostics"] = prev.get("diagnostics") or {}
        stage = progress.get("stage")
        messages = {
            **STARTUP_LABELS,
            "loading_model": "Loading base model onto GPU",
            "initial_validation": "Evaluating base model before training",
            "training": "Training started",
            "validation": "Validating model checkpoint",
            "checkpointing": "Saving model checkpoint",
            "verifying_checkpoint": "Verifying saved checkpoint",
        }
        if stage and stage != prev.get("stage"):
            message = messages.get(stage, stage.replace("_", " ").capitalize())
            started = (progress.get("diagnostics") or {}).get("stage_started_at")
            activity.append(
                {
                    "ts": int(float(started) * 1000) if started else int(time.time() * 1000),
                    "kind": "stage",
                    "message": message,
                }
            )
        progress["activity"] = activity[-50:]
        detail = progress.get("diagnostics") or {}
        if stage and not progress.get("trained_steps"):
            training_submission.record_measured_stage_progress(
                job,
                progress,
                stage=detail.get("stage") or stage,
                label=messages.get(stage, stage.replace("_", " ").capitalize()),
                completed=detail.get("completed"),
                total=detail.get("total"),
                unit=detail.get("unit"),
                previous={
                    "stage": (prev.get("diagnostics") or {}).get("stage") or prev.get("stage"),
                    **(prev.get("diagnostics") or {}),
                },
                emit_event=False,
            )

    metrics = progress.get("metrics") or {}
    moved = _progress_fingerprint(progress) != _progress_fingerprint(prev) and (
        progress.get("trained_steps") is not None
        or progress.get("latest_train_loss") is not None
        or progress.get("checkpoints")
        or metrics.get("loss")
        or progress.get("stage")
    )
    observe = dict(prev.get("observe") or {})
    now_iso = timezone.now().isoformat()
    if moved:
        observe["last_move_at"] = now_iso
    else:
        observe.setdefault("last_move_at", now_iso)
    if progress.get("trained_steps") is not None:
        observe["saw_step"] = True
    observe["poll_errors"] = 0
    progress["observe"] = observe

    progress = _finite_json(progress)
    FinetuningJob.objects.filter(pk=job.pk).update(progress=progress)
    job.progress = progress
    operational_progress.training(job)

    if tick_evals:
        try:
            finetuning_eval.tick_job_evals(job)
            job.refresh_from_db(fields=["progress"])
            progress = job.progress if isinstance(job.progress, dict) else progress
        except Exception:  # noqa: BLE001 — never abort training on eval errors
            logger.warning("In-training eval tick failed for job %s", job.pk, exc_info=True)

    if moved:
        detail = progress.get("diagnostics") or {}
        download = progress.get("download") or {}
        stage = detail.get("stage") or progress.get("stage")
        trained_steps = progress.get("trained_steps")
        training_step = trained_steps is not None and (trained_steps > 0 or stage == "training")
        event_message = f"step {trained_steps}" if training_step else "progress update"
        if not training_step and stage:
            label = STARTUP_LABELS.get(stage, stage.replace("_", " ").capitalize())
            if detail.get("completed") is not None and detail.get("total"):
                event_message = (
                    f"{label} · {detail['completed']:,} / {detail['total']:,} "
                    f"{detail.get('unit') or ''}"
                ).rstrip()
            elif stage == "downloading_base_model" and download.get("pct") is not None:
                event_message = f"Downloading base model · {download['pct']}%"
        _record_event(
            job,
            "progress",
            message=event_message,
            data={
                "step": progress.get("trained_steps"),
                "train_loss": progress.get("latest_train_loss"),
                "eval_loss": progress.get("latest_eval_loss"),
                "percent": progress.get("percent"),
                "eta_seconds": progress.get("eta_seconds"),
                "n_loss_points": len(metrics.get("loss") or []),
                "n_checkpoints": len(progress.get("checkpoints") or []),
                "stage": progress.get("stage"),
                "completed": (progress.get("diagnostics") or {}).get("completed"),
                "total": (progress.get("diagnostics") or {}).get("total"),
                "unit": (progress.get("diagnostics") or {}).get("unit"),
                "download": progress.get("download"),
            },
        )


def _finalize_success(job, runner, snap, remote: str) -> dict[str, Any]:
    job.refresh_from_db(fields=["status", "started_at", "progress"])
    if job.status not in (
        FinetuningJob.Status.RUNNING,
        FinetuningJob.Status.PREPARING,
        FinetuningJob.Status.QUEUED,
    ):
        return {"status": job.status, "job_id": remote}
    epoch_losses = runner.fetch_epoch_losses(remote)
    _persist_snapshot_progress(job, snap, tick_evals=False)
    progress = job.progress
    result_blob = {
        "epoch_losses": epoch_losses,
        "model": snap.output_model_name,
        "metrics": progress.get("metrics") or {},
        "checkpoints": progress.get("checkpoints") or [],
    }
    if (job.hyperparameters or {}).get("objective") in DECISION_OBJECTIVES:
        result_blob.update(
            objective=job.hyperparameters["objective"],
            inference_contract="typed_probabilities",
            **(snap.raw.get("native_artifact") or {}),
            checkpoint_selection=snap.raw.get("checkpoint_selection"),
        )
    claimed = FinetuningJob.objects.filter(
        pk=job.pk,
        status__in=(
            FinetuningJob.Status.RUNNING,
            FinetuningJob.Status.PREPARING,
            FinetuningJob.Status.QUEUED,
        ),
    ).update(
        status=FinetuningJob.Status.DEPLOYING,
        model_weights_location=snap.weights_url,
        output_model_name=snap.output_model_name,
        progress=progress,
        result=result_blob,
    )
    if claimed != 1:
        job.refresh_from_db(fields=["status"])
        return {"status": job.status, "job_id": remote}
    job.refresh_from_db()
    operational_progress.training(job)
    _record_event(
        job,
        "status_change",
        message="Fine-tuning completed — deploying model",
        data={"status": FinetuningJob.Status.DEPLOYING},
    )
    try:
        finetuning_eval.tick_job_evals(job)
    except Exception:  # noqa: BLE001
        logger.warning("Final in-training eval tick failed for job %s", job.pk, exc_info=True)
    finetuning_eval.follow(job)
    ensure_training_deployment(str(job.pk))
    return {"status": "deploying", "job_id": remote}


@task("background", recheck=60, about="FinetuningJob.project")
def follow_training(job_id):
    """Take a fine-tune from its first check to the deployment of its model, one look at a
    time. ``export_training`` and ``submit_training`` do the long steps between."""
    job = (
        FinetuningJob.objects.select_related("cell__dataset", "validation_cell__dataset")
        .filter(UNFINISHED, pk=job_id)
        .first()
    )
    if job is None:
        return None
    training_transfer.observe(job)
    if job.status == FinetuningJob.Status.DEPLOYING:
        ensure_training_deployment(str(job.pk))
    elif job.remote_job_id:
        observe_finetuning_job(job)
    elif not (pending(export_training, job_id=job_id) or pending(submit_training, job_id=job_id)):
        # The submission may have ended since the read above.
        job.refresh_from_db()
        try:
            if job.status in ACTIVE and not job.remote_job_id and _nothing_submitted(job):
                _check(job)
        except Exception as exc:  # noqa: BLE001 - the job records why it failed
            logger.warning("Fine-tuning check failed for job %s", job_id, exc_info=True)
            _handle_failure(job, str(exc))
    unfinished = FinetuningJob.objects.filter(UNFINISHED, pk=job_id).exists()
    return LOOK_SECONDS if unfinished else None


def _nothing_submitted(job) -> bool:
    """Whether the job may be staged. A submission that lost its worker is staged again when
    it never reached the provider, and looked up there when it may have."""
    training_submission.restage(job)
    if job.provider_submission and job.status != FinetuningJob.Status.SUBMISSION_UNKNOWN:
        training_submission.unknown(job, RuntimeError("The submission lost its worker"))
        job.refresh_from_db()
    if job.status != FinetuningJob.Status.SUBMISSION_UNKNOWN:
        return True
    try:
        training_submission.recover(job)
    except Exception:  # noqa: BLE001 - the next look asks again
        logger.log(
            failure_level(f"submission:{job.pk}", 60),
            "Provider submission reconciliation unavailable for %s",
            job.pk,
            exc_info=True,
        )
    else:
        recovered(f"submission:{job.pk}")
    return False


def _check(job) -> None:
    """Hand the job to ``export_training`` once its data is tokenized and its base model is
    on the volume."""
    # Pin the capability's production model at submit time, or a later prod model change
    # would retroactively skew the before/after delta.
    if not job.baseline_model and job.capability_id:
        incumbent = finetuning_eval.resolve_baseline_model(job)
        if incumbent:
            FinetuningJob.objects.filter(pk=job.pk).update(baseline_model=incumbent)
            job.baseline_model = incumbent

    FinetuningJob.objects.filter(pk=job.pk).update(provider=FinetuningJob.Provider.MODAL)
    job.provider = FinetuningJob.Provider.MODAL
    newly_preparing = job.status != FinetuningJob.Status.PREPARING
    if newly_preparing:
        _transition(job, FinetuningJob.Status.PREPARING, message="Checking training configuration")
    if newly_preparing or not (job.progress or {}).get("preparation"):
        training_submission.record_preparation_stage(
            job,
            "checking_training_configuration",
            "Checking pinned data and model configuration",
        )
    preparation = for_job(job)
    if preparation.state in {"failed", "incompatible"}:
        raise ValueError(preparation_error(preparation))
    weights_ready = finetuning_runner.get_runner(job=job).base_model_ready(job)
    previous_preparation = (job.progress or {}).get("preparation") or {}
    observed_preparation = {
        "id": str(preparation.id),
        "state": preparation.state,
        "report": preparation.report,
        **(preparation.report.get("progress") or {}),
    }
    job.progress = {**(job.progress or {}), "preparation": observed_preparation}
    _record_preparation(job, observed_preparation, previous_preparation)
    FinetuningJob.objects.filter(pk=job.pk).update(progress=job.progress)
    if preparation.state != "ready":
        return
    if not weights_ready:
        training_submission.record_preparation_stage(
            job,
            "preparing_base_model",
            "Checking base model weights and downloading missing files",
        )
        return
    with transaction.atomic():
        FinetuningJob.objects.filter(pk=job.pk).update(
            hyperparameters={
                **job.hyperparameters,
                "context_length": preparation.config["context_length"],
            },
            error_message="",
        )
        training_submission.record_preparation_stage(
            job, "exporting_training_rows", "Splitting and exporting training rows"
        )
        enqueue(export_training, job.pk)


def _record_preparation(job, observed, previous) -> None:
    stage = observed.get("stage")
    if stage not in {"exporting", "tokenizing", "uploading"}:
        return
    uploading, tokenizing = stage == "uploading", stage == "tokenizing"
    done, total = (
        ("files_completed", "files_total") if uploading else ("completed_rows", "total_rows")
    )
    unit = "files" if uploading else "rows"
    training_submission.record_measured_stage_progress(
        job,
        job.progress,
        stage=stage,
        label={
            "uploading": "Uploading training data",
            "exporting": "Exporting rows",
            "tokenizing": "Tokenizing",
        }[stage],
        completed=observed.get(done),
        total=observed.get(total),
        unit=unit,
        reused_rows=observed.get("reused_rows") if tokenizing else None,
        committed_shards=observed.get("committed_shards") if tokenizing else None,
        previous={
            "stage": previous.get("stage"),
            "completed": previous.get(done),
            "total": previous.get(total),
            "unit": unit,
            "reused_rows": previous.get("reused_rows"),
            "committed_shards": previous.get("committed_shards"),
        },
    )


def _stageable(job_id):
    return (
        FinetuningJob.objects.select_related(
            "capability", "cell__dataset", "validation_cell__dataset", "eval_cell"
        )
        .filter(
            pk=job_id,
            status=FinetuningJob.Status.PREPARING,
            remote_job_id="",
            provider_submission={},
        )
        .first()
    )


@task("compute-batch", deadline=3600, about="FinetuningJob.project")
def export_training(job_id):
    """Split, export and validate the pinned rows, and leave their keys for the submission."""
    job = _stageable(job_id)
    if job is None:
        return
    directory = paths.training_dir(job.pk)
    shutil.rmtree(directory, ignore_errors=True)
    try:
        selections, split = _select_training_rows(job, directory)
        with transaction.atomic():
            training_submission.record_preparation_stage(
                job, "submitting_training_job", "Training files validated; submitting job"
            )
            enqueue(submit_training, job.pk, selections, split)
    except JobAborted:
        raise
    except Exception as exc:  # noqa: BLE001 - the job records why it failed
        logger.warning("Training export failed for job %s", job_id, exc_info=True)
        _handle_failure(job, str(exc))


def _select_training_rows(job, directory) -> tuple[dict, dict]:
    if job.eval_dataset_id and job.eval_cell is not None:
        overlap = row_store.contamination(job.cell, job.eval_cell)["overlap_count"]
        if overlap:
            _record_event(
                job,
                "log",
                message=f"Warning: {overlap} training rows overlap the pinned eval dataset. Scores are not held-out estimates.",
                data={"overlap_count": overlap, "eval_cell": str(job.eval_cell_id)},
            )
    training_path, validation_path, _, split = _resolve_train_val_paths(job)
    sources = {"data": training_path, **({"val": validation_path} if validation_path else {})}

    def validated(count, message):
        training_submission.record_preparation_stage(
            job,
            "validating_training_files",
            message,
            completed=count,
            total=len(sources),
            unit="files",
        )

    def building(completed, total):
        training_submission.record_preparation_stage(
            job,
            "building_selections",
            "Building row selections",
            completed=completed,
            total=total,
            unit="bytes",
        )

    try:
        validated(
            0,
            f"Exported {split['train_examples']:,} training rows and {split['val_examples']:,} validation rows",
        )
        for count, source in enumerate(sources.values(), start=1):
            _validate_jsonl_or_fail(source)
            validated(count, "Validating training files")
        directory.mkdir(parents=True)
        return training_transfer.select_rows(sources, directory, progress=building), split
    finally:
        for source in sources.values():
            os.unlink(source)


@task("background", about="FinetuningJob.project")
def submit_training(job_id, selections, split):
    """Upload the selected row keys and start the remote run."""
    job = _stageable(job_id)
    if job is None:
        return
    try:
        finetuning_eval.start_before_evals(job)
    except Exception:  # noqa: BLE001 — evaluator launch is independent of training
        logger.warning("Baseline eval launch failed for job %s", job_id, exc_info=True)
    directory = paths.training_dir(job.pk)
    try:
        training_submission.claim(job)
        try:
            result = finetuning_runner.get_runner(job=job).submit(job, directory, selections)
        except JobAborted:
            raise
        except Exception as exc:
            if training_submission.release_before_dispatch(job):
                raise
            training_submission.unknown(job, exc)
            return
        training_submission.acknowledge(job, result.remote_id)
        job.refresh_from_db()
        if job.status == FinetuningJob.Status.CANCELLED:
            _cancel_remote(finetuning_runner.get_runner(job=job), result.remote_id)
            return
        val_note = f", {split['val_examples']} validation" if split.get("val_examples") else ""
        _record_event(
            job,
            "log",
            message=f"Materialised {split['train_examples']} training{val_note} examples",
            data=split,
        )
        _transition(
            job,
            FinetuningJob.Status.RUNNING,
            message=f"Submitted (remote_id={result.remote_id})",
        )
    except JobAborted:
        raise
    except training_submission.SubmissionUnresolvedError:
        # Cancelled, or sent before: ``follow_training`` looks at what is saved.
        logger.info("Fine-tuning job %s was not submitted again", job_id)
    except Exception as exc:  # noqa: BLE001 - the job records why it failed
        logger.warning("Fine-tuning submission failed for job %s", job_id, exc_info=True)
        _handle_failure(job, str(exc))
    shutil.rmtree(directory, ignore_errors=True)


def _cancel_remote(runner, remote: str) -> None:
    try:
        runner.cancel(remote)
    except Exception:  # noqa: BLE001
        logger.warning("Remote cancel failed for %s", remote, exc_info=True)


def _fail_and_cancel(job, runner, remote: str, error: str) -> dict[str, Any]:
    if job.retry_count + 1 > job.max_retries:
        _cancel_remote(runner, remote)
    _handle_failure(job, error)
    return {"status": "failed", "job_id": remote}


def _stalled(progress: dict) -> bool:
    from datetime import datetime

    observe = progress.get("observe") or {}
    # Weight loading has no optimizer step and can sit there on a large base.
    # A training stage that never logs a step is still a stall: the committer
    # heartbeat does not move last_move_at.
    if not observe.get("saw_step") and progress.get("stage") not in {"training", "validation"}:
        return False
    raw = observe.get("last_move_at") or ""
    try:
        moved = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return False
    if timezone.is_naive(moved):
        moved = timezone.make_aware(moved, timezone.get_current_timezone())
    return (timezone.now() - moved).total_seconds() >= STALL_S


def observe_finetuning_job(job) -> dict[str, Any]:
    """One poll of a submitted remote job. Never blocks."""
    job.refresh_from_db()
    if job.status == FinetuningJob.Status.CANCELLED:
        return {"status": "cancelled"}

    remote = _remote_id(job)
    if not remote:
        return {"status": job.status}

    if job.status in (FinetuningJob.Status.PREPARING, FinetuningJob.Status.QUEUED):
        _transition(
            job,
            FinetuningJob.Status.RUNNING,
            message=f"Submitted (remote_id={remote})",
        )

    if job.status not in (
        FinetuningJob.Status.RUNNING,
        FinetuningJob.Status.PREPARING,
        FinetuningJob.Status.QUEUED,
    ):
        return {"status": job.status}

    runner = finetuning_runner.get_runner(job.provider, job=job)
    try:
        snap = runner.poll(remote)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Provider poll failed for job %s", job.id, exc_info=True)
        _record_event(job, "error", message=f"poll failed: {exc}")
        progress = dict(job.progress or {})
        observe = dict(progress.get("observe") or {})
        errors = int(observe.get("poll_errors") or 0) + 1
        observe["poll_errors"] = errors
        progress["observe"] = observe
        FinetuningJob.objects.filter(pk=job.pk).update(progress=progress)
        job.progress = progress
        if errors >= POLL_ERROR_LIMIT:
            return _fail_and_cancel(job, runner, remote, f"Provider polling kept failing: {exc}")
        return {"status": "poll_error", "error": str(exc)}

    _persist_snapshot_progress(job, snap, tick_evals=True)

    if runner.is_terminal_ok(snap.state) or snap.output_model_name or snap.weights_url:
        try:
            final_snap = runner.poll(remote)
            if not (final_snap.output_model_name or final_snap.weights_url):
                final_snap = snap
        except Exception:  # noqa: BLE001
            final_snap = snap
        return _finalize_success(job, runner, final_snap, remote)

    if runner.is_terminal_fail(snap.state):
        return _fail_and_cancel(job, runner, remote, snap.error or "Fine-tuning failed")

    if runner.is_terminal_cancelled(snap.state):
        if job.status != FinetuningJob.Status.CANCELLED:
            _transition(job, FinetuningJob.Status.CANCELLED, message="Fine-tuning cancelled")
        return {"status": "cancelled", "job_id": remote}

    job.refresh_from_db(fields=["status", "progress"])
    if job.status == FinetuningJob.Status.CANCELLED:
        _cancel_remote(runner, remote)
        return {"status": "cancelled"}

    if _stalled(job.progress if isinstance(job.progress, dict) else {}):
        return _fail_and_cancel(job, runner, remote, "Fine-tuning stalled — no progress")

    return {"status": "running", "job_id": remote}


def _transient_name_resolution(job, error: str) -> bool:
    # A lookup failure before any provider call id exists can be replayed.
    # An unknown acknowledgement cannot: that path reconciles the saved call.
    return (
        not job.remote_job_id
        and job.retry_count < 2
        and "Temporary failure in name resolution" in error
    )


def _handle_failure(job, error: str) -> None:
    from overbae.services.finetuning_runner import sanitize_job_error

    retried = job.retry_count + 1 <= job.max_retries or _transient_name_resolution(job, error)
    # Keep the raw reason in logs/events for ops; persist only the scrubbed form.
    logger.log(
        logging.WARNING if retried else logging.ERROR,
        "Finetuning job %s failed: %s",
        job.pk,
        error,
    )
    error = sanitize_job_error(error)
    if retried:
        FinetuningJob.objects.filter(pk=job.pk).update(
            retry_count=job.retry_count + 1,
            status=FinetuningJob.Status.QUEUED,
            error_message=error,
        )
        _record_event(
            job,
            "error",
            message=f"retry {job.retry_count + 1}/{job.max_retries}: {error}",
        )
        # ``follow_training`` stages it again at its next look.
        return

    _transition(job, FinetuningJob.Status.FAILED, error=error)
