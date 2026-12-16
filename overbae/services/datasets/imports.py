"""Durable source bindings, broker publication and fenced import attempts."""

from __future__ import annotations

import json
import logging
import shutil
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import timedelta

from celery import current_app
from django.conf import settings
from django.db import transaction
from django.db.models import DateTimeField, Exists, ExpressionWrapper, F, Q, Value
from django.db.models.functions import Least
from django.utils import timezone

from overbae.core.errors import DatasetError, InputValidationError
from overbae.models import (
    ConnectorSyncRun,
    Dataset,
    DatasetImport,
    DatasetLandingWork,
    ResearchAction,
    User,
)
from overbae.services.activity import asset, record, source_ready, update_task
from overbae.services.agents import tasks as agent_tasks
from overbae.services.datasets import events, files, heartbeat, llm_calls, operations, paths
from overbae.services.datasets import land as landing
from overbae.services.datasets.progress import ProgressThrottle

logger = logging.getLogger(__name__)

LANDING_RECEIPT_VERSION = 1
EXECUTION_SECONDS = 60 * 60
LEASE_GRACE_SECONDS = 5 * 60
LEASE_SECONDS = 5 * 60
MAX_ATTEMPTS = 3
MAX_PUBLICATIONS = 8
RECONCILE_BATCH = 40
PUBLISH_LEASE_SECONDS = 30
WORKER_STOPPED = "The import worker stopped before publication. Its source is retained."


@dataclass(frozen=True)
class ImportClaim:
    run_id: uuid.UUID
    owner: uuid.UUID


def _target_ids(run):
    ids = [run.dataset_id]
    evaluation_id = (run.inputs.get("split") or {}).get("eval_dataset_id")
    if evaluation_id:
        ids.append(uuid.UUID(str(evaluation_id)))
    return ids


def _uploads(source):
    return list(source.get("uploads") or []) + (
        [source["upload_id"]] if source.get("upload_id") else []
    )


def _source_inputs(inputs):
    inputs = {**inputs, "source": dict(inputs["source"])}
    source = inputs["source"]
    if source.get("rows") is not None:
        upload_id, _filename = files.begin_upload("pasted.jsonl")
        with files.upload_data_path(upload_id).open("w", encoding="utf-8") as output:
            for row in source["rows"]:
                output.write(json.dumps(row, ensure_ascii=False) + "\n")
        inputs["source"] = {"uploads": [upload_id], "pasted": True}
    manifest = []
    for value in _uploads(inputs["source"]):
        upload_id = str(uuid.UUID(str(value)))
        filename = files.upload_filename(upload_id)
        try:
            stat = files.stored_stat(files.upload_data_path(upload_id))
        except OSError:
            stat = None
        if not filename or stat is None:
            raise DatasetError(
                "The source upload is missing. Upload it again.", code="source_missing"
            )
        if not inputs["source"].get("pasted") and files.inspection(upload_id) is None:
            raise DatasetError(
                f"Inspect upload {upload_id} with POST /api/uploads/{upload_id}/inspect/ "
                "before creating a dataset from it.",
                code="upload_not_inspected",
            )
        manifest.append(
            {
                "upload_id": upload_id,
                "filename": filename,
                "bytes": stat.st_size,
                "mtime_ns": stat.st_mtime_ns,
            }
        )
    return inputs, manifest


@transaction.atomic
def queue_landing_receipt(dataset, task_id, inputs, *, published=False, preserve_error=False):
    """Bind a known message without publishing it; also used by bounded recovery."""
    task_id = uuid.UUID(str(task_id))
    locked = Dataset.objects.select_for_update().get(pk=dataset.pk)
    existing = DatasetImport.objects.filter(dataset=locked).first()
    if existing is not None:
        if existing.pk != task_id or existing.inputs != inputs:
            raise DatasetError(
                "Another source import already owns this dataset.", code="ownership_lost"
            )
        return existing
    if str(inputs.get("dataset_id")) != str(locked.pk) or locked.cells.exists():
        raise DatasetError("The import does not match an empty dataset.", code="source_mismatch")
    if locked.state not in (Dataset.State.LANDING, Dataset.State.ERROR):
        raise DatasetError("The dataset is not waiting for a source.", code="source_mismatch")
    evaluation = None
    evaluation_id = (inputs.get("split") or {}).get("eval_dataset_id")
    if evaluation_id:
        evaluation = Dataset.objects.select_for_update().get(
            pk=evaluation_id, project_id=locked.project_id
        )
        if evaluation.cells.exists() or evaluation.state not in (
            Dataset.State.LANDING,
            Dataset.State.ERROR,
        ):
            raise DatasetError("The split target is no longer empty.", code="source_mismatch")
    was_error = locked.state == Dataset.State.ERROR or (
        evaluation is not None and evaluation.state == Dataset.State.ERROR
    )
    inputs, manifest = _source_inputs(inputs)
    now = timezone.now()
    run = DatasetImport.objects.create(
        id=task_id,
        dataset=locked,
        evaluation=evaluation,
        inputs=inputs,
        source_manifest=manifest,
        queued_at=now,
        published_at=now if published else None,
        next_publish_at=None if published else now,
    )
    if _uploads(inputs["source"]):
        record(
            key=f"source-uploaded:{run.pk}",
            project_id=locked.project_id,
            user_id=inputs.get("user_id"),
            kind="source_uploaded",
            action="Uploaded source",
            assets=[asset("dataset", locked.pk, locked.name)],
        )
    Dataset.objects.filter(pk__in=_target_ids(run)).update(
        state=Dataset.State.LANDING, error="", updated_at=now
    )
    if preserve_error and was_error:
        block_locked(
            run,
            "legacy_interrupted",
            "The source import stopped before publication. Retry the import.",
        )
    return run


def enqueue(dataset, inputs):
    if dataset.ocr_languages:
        inputs = {**inputs, "source": {**inputs["source"], "ocr_languages": dataset.ocr_languages}}
    run = queue_landing_receipt(dataset, uuid.uuid4(), inputs)
    transaction.on_commit(lambda: publish(run.pk))
    return run


def publish(run_id):
    # The task imports this service, so task imports stay at dispatch boundaries.
    from overbae.tasks.datasets import land

    with transaction.atomic():
        run = DatasetImport.objects.select_for_update().get(pk=run_id)
        now = timezone.now()
        if run.state != DatasetImport.State.QUEUED or run.published_at is not None:
            return
        if run.next_publish_at and run.next_publish_at > now:
            return
        if run.publish_attempts >= MAX_PUBLICATIONS:
            block_locked(
                run, "dispatch_failed", "The source could not be queued. Retry the import."
            )
            return
        run.publish_attempts += 1
        owner = uuid.uuid4()
        run.publish_owner = owner
        run.next_publish_at = now + timedelta(
            seconds=max(PUBLISH_LEASE_SECONDS, min(2**run.publish_attempts, 60))
        )
        run.save(
            update_fields=["publish_attempts", "publish_owner", "next_publish_at", "updated_at"]
        )
        inputs = run.inputs
    try:
        with current_app.connection_for_write(
            connect_timeout=5,
            transport_options={"socket_connect_timeout": 5, "socket_timeout": 5},
        ) as connection:
            land.apply_async(kwargs=inputs, task_id=str(run_id), connection=connection, retry=False)
    except Exception:  # noqa: BLE001 — the durable row remains publishable
        logger.exception("could not publish dataset import %s", run_id)
        DatasetImport.objects.filter(
            pk=run_id, state=DatasetImport.State.QUEUED, publish_owner=owner
        ).update(
            failure_code="dispatch_failed",
            error="The broker did not acknowledge the import.",
            updated_at=timezone.now(),
        )
        return
    DatasetImport.objects.filter(
        pk=run_id, state=DatasetImport.State.QUEUED, publish_owner=owner
    ).update(
        published_at=timezone.now(),
        publish_owner=None,
        next_publish_at=None,
        failure_code="",
        error="",
        updated_at=timezone.now(),
    )


def block_locked(run, code, error):
    run.state = DatasetImport.State.BLOCKED
    run.failure_code = code
    run.error = error[:2000]
    run.owner = None
    run.lease_until = None
    run.save(update_fields=["state", "failure_code", "error", "owner", "lease_until", "updated_at"])

    agent_tasks.wake_for_receipt(
        run.dataset.project_id, run.inputs.get("agent_action"), "signal_traces"
    )
    update_task(run.dataset.project_id, "dataset_run", run.dataset_id, "failed")
    Dataset.objects.filter(pk__in=_target_ids(run), state=Dataset.State.LANDING).update(
        state=Dataset.State.ERROR, error=run.error, updated_at=timezone.now()
    )
    for dataset_id in _target_ids(run):
        transaction.on_commit(
            lambda dataset_id=dataset_id: events.publish(
                dataset_id, {"dataset_id": str(dataset_id), "type": "land_failed", "error": error}
            )
        )


def require_owner(run):
    """A landing a Research flow admitted lands only while that run may still import its
    traces and prepare data."""
    if "workshop_action" in run.inputs:
        # Native Workshop capture creates imports through dispatch.
        from overbae.services.workshop_agent import captures

        captures.require_owner(run)
    if "agent_action" in run.inputs:
        from overbae.services.agents import signal_data  # Signal captures enqueue dataset imports.

        signal_data.require_owner(run)
    if "research_action" not in run.inputs:
        return
    # Lazy: native Research admission creates landing receipts through this service.
    from overbae.services import context_graph, execution_mandates  # noqa: PLC0415
    from overbae.services.connectors import imports as connector_imports  # noqa: PLC0415

    try:
        identifier = uuid.UUID(str(run.inputs["research_action"]))
        action = (
            ResearchAction.objects.select_related("agent__assignment")
            .filter(
                pk=identifier,
                agent__assignment__project_id=run.dataset.project_id,
                tool="platform",
            )
            .first()
        )
        if (
            action is None
            or action.arguments.get("name") != "create_trace_dataset"
            or action.result != {"native": "trace_dataset", "id": str(run.pk)}
            or str(run.inputs.get("user_id")) != str(action.agent.assignment.created_by_id)
        ):
            raise InputValidationError("The landing's admitted Research action is unavailable")
        owner = action.agent.assignment
        execution_mandates.require_action_continuation(action, "prepare")
        binding = action.experiment_inputs.get("traces", {})
        sync_id = uuid.UUID(str(binding.get("sync")))
        sync = (
            ConnectorSyncRun.objects.select_related("credential__project")
            .filter(pk=sync_id, credential__project_id=owner.project_id, status="completed")
            .first()
        )
        if sync is None or not sync.request_key.startswith("research:"):
            raise InputValidationError("The landing's retained trace import is unavailable")
        ingest_id = uuid.UUID(sync.request_key.removeprefix("research:"))
        source = run.inputs.get("source", {})
        if (
            str(action.arguments.get("arguments", {}).get("sync")) != str(sync.pk)
            or binding.get("connector") != str(sync.credential_id)
            or binding.get("fingerprint") != context_graph.fingerprint(sync.result.get("trace_ids"))
            or source.get("traces") != {"trace_ids": sync.result.get("trace_ids")}
            or set(source) - {"traces", "ocr_languages"}
            or not ResearchAction.objects.filter(pk=ingest_id, agent__assignment=owner).exists()
            or execution_mandates.require_import(owner, sync.credential_id, action=action)
            != connector_imports.retained_fingerprint(sync)
        ):
            raise InputValidationError("The landing differs from its admitted trace source")
        connector_imports.require_owner(sync, consumer_action=action)
    except (InputValidationError, TypeError, ValueError) as exc:
        raise DatasetError(
            "The landing's Research authority is unavailable.", code="permission_denied"
        ) from exc


@transaction.atomic
def claim(run_id):
    run = (
        DatasetImport.objects.select_for_update(of=("self",))
        .select_related("dataset")
        .get(pk=run_id)
    )
    if run.state != DatasetImport.State.QUEUED:
        return None
    try:
        require_owner(run)
    except DatasetError as exc:
        block_locked(run, exc.code, str(exc))
        return None
    now = timezone.now()
    queue_seconds = settings.DATASET_IMPORT_MAX_QUEUE_SECONDS or None
    if queue_seconds is not None and run.queued_at < now - timedelta(seconds=queue_seconds):
        block_locked(
            run,
            "queue_timeout",
            "The source waited too long for an import worker. Retry the import.",
        )
        return None
    if run.attempts >= MAX_ATTEMPTS:
        block_locked(
            run, "attempts_exhausted", "The import failed repeatedly. Its source is retained."
        )
        return None
    targets = list(
        Dataset.objects.select_for_update().filter(pk__in=_target_ids(run)).order_by("id")
    )
    if len(targets) != len(_target_ids(run)) or any(
        target.source is not None for target in targets
    ):
        block_locked(
            run, "source_mismatch", "The import targets changed before the source could land."
        )
        return None
    if any(target.state not in (Dataset.State.LANDING, Dataset.State.ERROR) for target in targets):
        block_locked(run, "ownership_lost", "Another operation changed this dataset.")
        return None
    run.state = DatasetImport.State.RUNNING

    update_task(run.dataset.project_id, "dataset_run", run.dataset_id, "running")
    run.owner = uuid.uuid4()
    run.started_at = now
    run.lease_until = now + timedelta(seconds=LEASE_SECONDS)
    run.attempts += 1
    run.failure_code = run.error = ""
    run.save(
        update_fields=[
            "state",
            "owner",
            "started_at",
            "lease_until",
            "attempts",
            "failure_code",
            "error",
            "updated_at",
        ]
    )
    Dataset.objects.filter(pk__in=_target_ids(run)).update(
        state=Dataset.State.LANDING, error="", updated_at=now
    )
    return ImportClaim(run.pk, run.owner)


def renew(claimed):
    """Progress never extends the absolute execution limit."""
    limit = ExpressionWrapper(
        F("started_at") + timedelta(seconds=EXECUTION_SECONDS + LEASE_GRACE_SECONDS),
        output_field=DateTimeField(),
    )
    lease = Value(timezone.now() + timedelta(seconds=LEASE_SECONDS), DateTimeField())
    DatasetImport.objects.filter(
        pk=claimed.run_id, owner=claimed.owner, state=DatasetImport.State.RUNNING
    ).update(lease_until=Least(lease, limit))


@contextmanager
def publication(claimed):
    with transaction.atomic():
        run = (
            DatasetImport.objects.select_for_update(of=("self",))
            .select_related("dataset")
            .get(pk=claimed.run_id)
        )
        if (
            run.state != DatasetImport.State.RUNNING
            or run.owner != claimed.owner
            or run.lease_until is None
            or run.lease_until <= timezone.now()
        ):
            raise DatasetError("Import ownership changed.", code="ownership_lost")
        require_owner(run)
        targets = list(
            Dataset.objects.select_for_update().filter(pk__in=_target_ids(run)).order_by("id")
        )
        if len(targets) != len(_target_ids(run)) or any(
            target.state != Dataset.State.LANDING or target.source is not None for target in targets
        ):
            raise DatasetError("The import targets changed.", code="ownership_lost")
        yield run


@transaction.atomic
def fail(claimed, error, *, code="import_failed"):
    run = DatasetImport.objects.select_for_update().get(pk=claimed.run_id)
    if run.state == DatasetImport.State.RUNNING and run.owner == claimed.owner:
        block_locked(run, code, error)
        targets = Dataset.objects.filter(pk__in=_target_ids(run), state=Dataset.State.ERROR)
        for target_id in targets.values_list("pk", flat=True):
            operations.finished(target_id, task_id=str(run.pk))


@transaction.atomic
def resume(run_id):
    run = DatasetImport.objects.select_for_update().get(pk=run_id)
    if run.state != DatasetImport.State.BLOCKED:
        raise DatasetError("Only a stopped import can be retried.", code="import_busy")
    if run.attempts >= MAX_ATTEMPTS:
        raise DatasetError(
            "The import attempt limit was reached. Its source is retained.",
            code="attempts_exhausted",
        )
    return _requeue(run)


def stopped_draft(dataset):
    if (
        dataset.state != Dataset.State.ERROR
        or dataset.cells.exists()
        or DatasetImport.objects.filter(dataset=dataset).exists()
    ):
        return None
    work = DatasetLandingWork.objects.filter(
        pk=dataset.operation.get("task_id"), dataset=dataset, state="failed"
    ).first()
    return work if work and _uploads(work.inputs["source"]) else None


@transaction.atomic
def resume_dataset(dataset):
    run = (
        DatasetImport.objects.select_for_update()
        .filter(Q(dataset=dataset) | Q(evaluation=dataset))
        .first()
    )
    if run is not None and worker_stopped(run):
        block_locked(run, "worker_timeout", WORKER_STOPPED)
    if run is not None and run.state != DatasetImport.State.BLOCKED:
        run = None
    if run is None and (work := stopped_draft(dataset)) is not None:
        run = queue_landing_receipt(dataset, work.pk, work.inputs, preserve_error=True)
    if run is None:
        raise DatasetError("No stopped source import is available.", code="import_not_found")
    resume(run.pk)
    dataset.refresh_from_db()
    return dataset


def worker_stopped(run):
    """The reconciler blocks this run on its next pass; a resume need not wait for it."""
    return (
        run.state == DatasetImport.State.RUNNING
        and run.lease_until is not None
        and run.lease_until < timezone.now()
        and DatasetLandingWork.objects.filter(pk=run.pk, state="failed").exists()
    )


def status(dataset):
    run = DatasetImport.objects.filter(Q(dataset=dataset) | Q(evaluation=dataset)).first()
    if run is None:
        return None
    return {
        "id": str(run.pk),
        "state": run.state,
        "attempts": run.attempts,
        "queued_at": run.queued_at.isoformat(),
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "failure_code": run.failure_code,
        "error": run.error,
        "can_resume": (run.state == DatasetImport.State.BLOCKED or worker_stopped(run))
        and run.attempts < MAX_ATTEMPTS,
    }


def _requeue(run):
    """The caller holds the receipt's row lock."""
    targets = list(
        Dataset.objects.select_for_update().filter(pk__in=_target_ids(run)).order_by("id")
    )
    if len(targets) != len(_target_ids(run)) or any(
        target.source is not None
        or target.state not in (Dataset.State.LANDING, Dataset.State.ERROR)
        for target in targets
    ):
        raise DatasetError("The import targets changed before recovery.", code="ownership_lost")
    validate_sources(run)
    now = timezone.now()
    run.state = DatasetImport.State.QUEUED
    run.queued_at = now
    run.started_at = run.published_at = run.owner = run.lease_until = None
    run.next_publish_at = now
    run.publish_attempts = 0
    run.publish_owner = None
    run.failure_code = run.error = ""
    run.save()
    Dataset.objects.filter(pk__in=_target_ids(run)).update(
        state=Dataset.State.LANDING, error="", updated_at=now
    )
    transaction.on_commit(lambda: publish(run.pk))
    return run


def validate_sources(run):
    require_owner(run)
    for source in run.source_manifest:
        try:
            stat = files.stored_stat(files.upload_data_path(source["upload_id"]))
        except OSError as exc:
            raise DatasetError(
                "The saved upload is missing. Upload it again.", code="source_missing"
            ) from exc
        if stat.st_size != source["bytes"] or stat.st_mtime_ns != source["mtime_ns"]:
            raise DatasetError(
                "The saved upload changed after it was queued.", code="source_changed"
            )


def retained_uploads():
    retained = set()
    for manifest in (
        DatasetImport.objects.exclude(state=DatasetImport.State.COMPLETE)
        .values_list("source_manifest", flat=True)
        .iterator()
    ):
        retained.update(source["upload_id"] for source in manifest)
    return retained


def _release_sources(run):
    for source in run.source_manifest:
        retained = (
            DatasetImport.objects.exclude(state=DatasetImport.State.COMPLETE)
            .filter(
                source_manifest__contains=[{"upload_id": source["upload_id"]}],
            )
            .exists()
        )
        if not retained:
            files.discard_upload(source["upload_id"])


def reconcile():
    now = timezone.now()
    queue_seconds = settings.DATASET_IMPORT_MAX_QUEUE_SECONDS or None
    candidates = (
        DatasetImport.objects.filter(
            (
                Q(
                    state=DatasetImport.State.QUEUED,
                    queued_at__lt=now - timedelta(seconds=queue_seconds),
                )
                if queue_seconds is not None
                else Q(pk__in=[])
            )
            | Q(
                state=DatasetImport.State.QUEUED,
                published_at__isnull=True,
                next_publish_at__lte=now,
            )
            | Q(state=DatasetImport.State.RUNNING, lease_until__lt=now)
        )
        .order_by("queued_at")
        .values_list("pk", flat=True)[:RECONCILE_BATCH]
    )
    processed = 0
    for run_id in list(candidates):
        with transaction.atomic():
            run = (
                DatasetImport.objects.select_for_update(skip_locked=True).filter(pk=run_id).first()
            )
            if run is None:
                continue
            if (
                run.state == DatasetImport.State.RUNNING
                and run.lease_until
                and run.lease_until < now
            ):
                if DatasetLandingWork.objects.filter(
                    pk=run.pk, state__in=("waiting", "admitted", "running")
                ).exists():
                    # Admission owns lost landing work and retries it.
                    pass
                elif (
                    run.attempts >= MAX_ATTEMPTS
                    or DatasetLandingWork.objects.filter(pk=run.pk).exists()
                ):
                    block_locked(run, "worker_timeout", WORKER_STOPPED)
                else:
                    try:
                        _requeue(run)
                    except DatasetError as exc:
                        block_locked(run, exc.code, exc.detail)
            elif (
                run.state == DatasetImport.State.QUEUED
                and queue_seconds is not None
                and run.queued_at < now - timedelta(seconds=queue_seconds)
            ):
                block_locked(
                    run,
                    "queue_timeout",
                    "The source waited too long for an import worker. Retry the import.",
                )
            elif run.state == DatasetImport.State.QUEUED:
                transaction.on_commit(lambda run_id=run_id: publish(run_id))
        processed += 1
    return {"processed": processed}


def _landing_progress(run, targets):
    """Each target's landing stage and counters, throttled, while this attempt owns it."""

    def progress(detail):
        for target in targets:
            current = DatasetImport.objects.filter(
                pk=run.pk, owner=run.owner, state=DatasetImport.State.RUNNING
            )
            changed = Dataset.objects.filter(
                Exists(current), pk=target.pk, state=Dataset.State.LANDING
            ).update(
                source_spec={**target.source_spec, "landing_progress": detail},
                updated_at=timezone.now(),
            )
            if changed:
                events.publish(
                    target.pk, {"type": "land_progress", "dataset_id": str(target.pk), **detail}
                )

    return ProgressThrottle(progress)


def _read_parts(run, targets, progress):
    source = run.inputs["source"]
    split = run.inputs.get("split")
    extraction = {
        "project_id": run.dataset.project_id,
        "ocr_languages": source.get("ocr_languages", []),
    }
    if source.get("uploads"):
        groups = landing.read_uploads(source["uploads"], on_progress=progress, **extraction)
        if source.get("pasted"):
            groups = [replace(landing.single(groups), spec={"pasted": True})]
    elif source.get("upload_id"):
        groups = landing.read_file(
            files.upload_data_path(source["upload_id"]),
            filename=source.get("filename") or files.upload_filename(source["upload_id"]),
            json_rows_field=source.get("json_rows_field"),
            on_progress=progress,
            **extraction,
        )
    elif source.get("traces") is not None:
        groups = [
            landing.read_traces(
                run.dataset.project_id,
                source["traces"],
                on_progress=lambda done: events.publish(
                    run.dataset_id,
                    {
                        "dataset_id": str(run.dataset_id),
                        "type": "land_progress",
                        "traces": done,
                    },
                ),
            )
        ]
    elif source.get("llm_calls") is not None:
        read = llm_calls.read(
            run.dataset.project_id,
            source["llm_calls"],
            intents=("train", "eval") if split else (),
        )
        if split:
            train, evaluation = llm_calls.hash_split(read.rows, int(split["eval_percent"]))
            parts = []
            for target, rows, sibling, role in (
                (targets[0], train, targets[1], "train"),
                (targets[1], evaluation, targets[0], "eval"),
            ):
                spec = {
                    **read.spec,
                    "split": {
                        "eval_percent": int(split["eval_percent"]),
                        "position": llm_calls.HASH_POSITION,
                        "role": role,
                        "sibling": str(sibling.pk),
                    },
                }
                parts.append(
                    (
                        target,
                        landing.Landing(
                            llm_calls.shape(rows, role),
                            kind=Dataset.SourceKind.LLM_CALLS,
                            spec=spec,
                            manifest=llm_calls.manifest_for(role),
                        ),
                    )
                )
            return parts, Dataset.State.IDLE
        return [
            (
                targets[0],
                landing.Landing(
                    read.rows,
                    kind=Dataset.SourceKind.LLM_CALLS,
                    spec=read.spec,
                    manifest=llm_calls.manifest_for(),
                ),
            )
        ], Dataset.State.IDLE
    else:
        raise landing.LandError("No saved source is available.")
    if not split:
        return _column_groups(run, targets[0], groups), Dataset.State.IDLE
    read = landing.single(groups)
    cut = {
        "eval_percent": int(split["eval_percent"]),
        "position": split["position"],
        "group_by": split.get("group_by", []),
        "stratify_by": split.get("stratify_by"),
        "deduplicate": split.get("deduplicate", True),
    }
    train, evaluation = read.split(**cut)
    return [
        (
            target,
            replace(
                part, spec={**part.spec, "split": {**cut, "role": role, "sibling": str(sibling.pk)}}
            ),
        )
        for target, part, role, sibling in (
            (targets[0], train, "train", targets[1]),
            (targets[1], evaluation, "eval", targets[0]),
        )
    ], Dataset.State.IDLE


def _column_groups(run, primary, groups):
    """The first set of columns lands in ``primary``; each other set lands in a dataset of
    its own, saved only when the landing publishes. Every landed dataset lists them all."""
    if len(groups) == 1:
        return [(primary, groups[0])]
    targets = [primary]
    for index, group in enumerate(groups[1:], start=1):
        first = group.spec["files"][0]
        name = first["filename"].removesuffix(".gz").rsplit(".", 1)[0] or "Untitled dataset"
        targets.append(
            Dataset(
                id=uuid.uuid5(run.pk, f"columns:{index}"),
                project_id=primary.project_id,
                name=(f"{name} · {first['sheet']}" if "sheet" in first else name)[:255],
                capability_id=primary.capability_id,
                train_format=primary.train_format,
                ocr_languages=primary.ocr_languages,
                created_by_id=primary.created_by_id,
                state=Dataset.State.LANDING,
            )
        )
    listed = [
        {"dataset": str(target.pk), "files": group.spec["files"]}
        for target, group in zip(targets, groups, strict=True)
    ]
    return [
        (target, replace(group, spec={**group.spec, "column_groups": listed}))
        for target, group in zip(targets, groups, strict=True)
    ]


def execute(task_id, inputs):
    dataset = Dataset.objects.filter(pk=inputs["dataset_id"]).first()
    if dataset is None:
        return {"status": "gone"}
    run = DatasetImport.objects.select_related("dataset").filter(dataset=dataset).first()
    if run is None:
        if dataset.source is not None:
            return {"status": "landed"}
        run = queue_landing_receipt(
            dataset, task_id or uuid.uuid4(), inputs, published=True, preserve_error=True
        )
    elif task_id and str(run.pk) != str(task_id):
        return {"status": "superseded"}
    if dataset.operation.get("state") == "cancelled":
        DatasetImport.objects.filter(pk=run.pk).update(state=DatasetImport.State.CANCELLED)
        return {"status": "cancelled"}
    claimed = claim(run.pk)
    if claimed is None:
        run.refresh_from_db()
        return {"status": run.state}
    stage = paths.dataset_dir(dataset.pk) / "imports" / str(run.pk) / str(claimed.owner)
    beat = heartbeat.start(lambda: renew(claimed), owner=f"import {run.pk}")
    try:
        run.refresh_from_db()
        validate_sources(run)
        targets = [Dataset.objects.get(pk=pk) for pk in _target_ids(run)]
        user = (
            User.objects.filter(pk=run.inputs.get("user_id")).first()
            if run.inputs.get("user_id")
            else None
        )
        for target in targets:
            Dataset.objects.filter(pk=target.pk).update(
                operation={
                    "task_id": str(run.pk),
                    "state": "running",
                    "started_at": run.started_at.isoformat(),
                    "queued_at": run.queued_at.isoformat(),
                }
            )
            events.publish(target.pk, {"type": "land_started", "dataset_id": str(target.pk)})
        progress = _landing_progress(run, targets)
        parts, state = _read_parts(run, targets, progress)
        saved = {target.pk for target in targets}
        prepared = [
            (
                target,
                landing.prepare(
                    target,
                    part,
                    path=stage / f"{target.pk}.parquet",
                    state=state,
                    infer_capability=run.inputs.get("infer_capability", True),
                    # Each half of a split counts its own rows.
                    on_progress=_landing_progress(run, [target]),
                ),
            )
            for target, part in parts
        ]
        validate_sources(run)
        if run.inputs["source"].get("llm_calls") is not None and run.inputs.get("split"):
            for role, (_, result) in zip(("train", "eval"), prepared, strict=True):
                report = result.cell_fields["intent_report"].get(role, {})
                if not report.get("ok") or not result.cell_fields["rows"]:
                    raise landing.LandError(
                        report.get("reason") or "The split rows do not meet the consumer contract."
                    )
        with publication(claimed) as locked:
            rows = 0
            for target, result in prepared:
                if target.pk not in saved:
                    target.save(force_insert=True)
                landing.publish(target, result, user=user)
                if target.pk in saved:
                    operations.finished(target.pk, task_id=str(locked.pk))
                source_ready(target, result.cell_id, user)
                rows += result.cell_fields["rows"]
            locked.state = DatasetImport.State.COMPLETE
            agent_tasks.wake_for_receipt(
                dataset.project_id, locked.inputs.get("agent_action"), "signal_traces"
            )

            # The exact versions this landing published, for a flow that binds what it imported.
            locked.result = {
                "rows": rows,
                "cells": {str(target.pk): str(result.cell_id) for target, result in prepared},
            }
            locked.owner = locked.lease_until = None
            locked.save(
                update_fields=[
                    "state",
                    "result",
                    "owner",
                    "lease_until",
                    "updated_at",
                ]
            )
        for target, result in prepared:
            events.publish(
                target.pk,
                {
                    "type": "land_done",
                    "dataset_id": str(target.pk),
                    "rows": result.cell_fields["rows"],
                },
            )
        run.refresh_from_db()
        try:
            _release_sources(run)
        except OSError:
            logger.exception("could not clean up completed dataset import %s", run.pk)
        return {"status": "ok", "rows": rows}
    except Exception as exc:  # noqa: BLE001 — a failed attempt retains its exact source
        logger.exception("dataset import %s failed", run.pk)
        if getattr(exc, "code", "") == "parser_unavailable" and run.attempts < MAX_ATTEMPTS:
            # The import stays claimed until its lease lapses; admission then retries it.
            return {"status": "retry", "error": str(exc)}
        fail(claimed, str(exc), code=getattr(exc, "code", "import_failed"))
        return {"status": "failed", "error": str(exc)}
    except BaseException:
        fail(claimed, WORKER_STOPPED, code="worker_timeout")
        raise
    finally:
        beat.set()
        shutil.rmtree(stage, ignore_errors=True)
