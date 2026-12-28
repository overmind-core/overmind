"""One source on its way into a dataset: its binding, its states and its landing.

``DatasetImport`` is the only record. Admission gives a queued import its owner, and every
write after that names the owner, so a worker that lost its lease changes nothing.
"""

from __future__ import annotations

import json
import logging
import shutil
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import DateTimeField, Exists, ExpressionWrapper, F, Q, Value
from django.db.models.functions import Least
from django.utils import timezone

from overbae import jobs
from overbae.core.errors import DatasetError, InputValidationError
from overbae.models import ConnectorSyncRun, Dataset, DatasetImport, ResearchAction, User
from overbae.services.activity import asset, record, source_ready, update_task
from overbae.services.datasets import (
    attachments,
    events,
    files,
    heartbeat,
    llm_calls,
    operations,
    paths,
)
from overbae.services.datasets import land as landing
from overbae.services.datasets.progress import ProgressThrottle

logger = logging.getLogger(__name__)

State = DatasetImport.State
EXECUTION_SECONDS = 60 * 60
LEASE_SECONDS = 5 * 60
MAX_ATTEMPTS = 3
WORKER_STOPPED = "The import worker stopped before publication. Its source is retained."
# The import this thread lands.
_CURRENT: ContextVar[DatasetImport | None] = ContextVar("import", default=None)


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
def enqueue(dataset, inputs, *, run_id=None):
    """Bind a source to its dataset and put it in line."""
    from overbae.tasks.datasets import follow_landing  # The task runs this service.

    locked = Dataset.objects.select_for_update().get(pk=dataset.pk)
    attachment = locked.cells.exists() or locked.imports.exists()
    if attachment and not inputs.get("attachment_request"):
        raise DatasetError(
            "Another source import already owns this dataset.", code="ownership_lost"
        )
    if locked.state != Dataset.State.LANDING:
        raise DatasetError("The dataset is not waiting for a source.", code="source_mismatch")
    if locked.ocr_languages:
        inputs = {**inputs, "source": {**inputs["source"], "ocr_languages": locked.ocr_languages}}
    inputs, manifest = (inputs, []) if attachment else _source_inputs(inputs)
    run = DatasetImport.objects.create(
        id=run_id or uuid.uuid4(),
        project_id=locked.project_id,
        dataset=locked,
        evaluation_id=(inputs.get("split") or {}).get("eval_dataset_id"),
        attachment=attachment,
        inputs=inputs,
        source_manifest=manifest,
        queued_at=timezone.now(),
    )
    if manifest:
        record(
            key=f"source-uploaded:{run.pk}",
            project_id=locked.project_id,
            user_id=inputs.get("user_id"),
            kind="source_uploaded",
            action="Uploaded source",
            assets=[asset("dataset", locked.pk, locked.name)],
        )
    _mark_queued(run)
    jobs.enqueue(follow_landing, run.pk)
    return run


def _mark_queued(run):
    Dataset.objects.filter(pk__in=_target_ids(run)).update(
        state=Dataset.State.LANDING,
        error="",
        operation={
            "state": "queued",
            "task_id": str(run.pk),
            "queued_at": run.queued_at.isoformat(),
        },
        updated_at=timezone.now(),
    )


def _lock(rows, **options):
    """The import in ``rows`` and its datasets. Datasets come first here, in publication and in
    cancellation, so none of them waits for another in a circle."""
    run = rows.first()
    if run is None:
        return None, []
    targets = list(
        Dataset.objects.select_for_update(**options).filter(pk__in=_target_ids(run)).order_by("pk")
    )
    run = rows.select_for_update(of=("self",), **options).select_related("dataset").first()
    return run, targets


def _requeue(run):
    """The caller holds the locks of ``_lock``."""
    run.state = State.QUEUED
    run.queued_at = timezone.now()
    run.started_at = run.finished_at = run.owner = run.lease_until = None
    run.failure_code = run.error = ""
    run.save()
    _mark_queued(run)


def _drop(run):
    """Nothing waits for this import any more."""
    now = timezone.now()
    DatasetImport.objects.filter(pk=run.pk).update(
        state=State.CANCELLED, owner=None, lease_until=None, finished_at=now, updated_at=now
    )


def _block(run, code, error):
    """The caller holds the locks of ``_lock``."""
    now = timezone.now()
    run.state = State.BLOCKED
    run.failure_code = code
    run.error = error[:2000]
    run.owner = run.lease_until = None
    run.finished_at = now
    run.save()
    targets = Dataset.objects.filter(pk__in=_target_ids(run))
    targets.filter(state=Dataset.State.LANDING).update(
        state=Dataset.State.ERROR, error=run.error, updated_at=now
    )
    for dataset_id in targets.values_list("pk", flat=True):
        operations.finished(dataset_id, task_id=str(run.pk))
        transaction.on_commit(
            lambda dataset_id=dataset_id: events.publish(
                dataset_id, {"dataset_id": str(dataset_id), "type": "land_failed", "error": error}
            )
        )


def require_owner(run):
    """A landing a Research flow admitted lands only while that run may still import its
    traces and prepare data."""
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
def claim(run_id, owner):
    """The admitted import, running; None when ``owner`` no longer holds it or it cannot start."""
    now = timezone.now()
    run, targets = _lock(
        DatasetImport.objects.filter(
            pk=run_id, owner=owner, state=State.ADMITTED, lease_until__gt=now
        )
    )
    if run is None:
        return None
    if (
        run.dataset.state != Dataset.State.LANDING
        or run.dataset.operation.get("state") == "cancelled"
    ):
        _drop(run)
        return None
    try:
        require_owner(run)
    except DatasetError as exc:
        _block(run, exc.code, str(exc))
        return None
    limit = settings.DATASET_IMPORT_MAX_QUEUE_SECONDS
    if limit and run.queued_at < now - timedelta(seconds=limit):
        _block(
            run,
            "queue_timeout",
            "The source waited too long for an import worker. Retry the import.",
        )
        return None
    if len(targets) != len(_target_ids(run)) or _has_source(run, targets):
        _block(run, "source_mismatch", "The import targets changed before the source could land.")
        return None
    if any(target.state != Dataset.State.LANDING for target in targets):
        _block(run, "ownership_lost", "Another operation changed this dataset.")
        return None
    run.state = State.RUNNING
    run.started_at = now
    run.lease_until = now + timedelta(seconds=LEASE_SECONDS)
    run.attempts += 1
    run.save()
    update_task(run.project_id, "dataset_run", run.dataset_id, "running")
    Dataset.objects.filter(pk__in=_target_ids(run)).update(
        operation={
            "task_id": str(run.pk),
            "state": "running",
            "started_at": now.isoformat(),
            "queued_at": run.queued_at.isoformat(),
        },
        updated_at=now,
    )
    return run


def _has_source(run, targets):
    return not run.attachment and any(target.source is not None for target in targets)


def _held(run):
    return DatasetImport.objects.filter(pk=run.pk, owner=run.owner, state=State.RUNNING)


def _live(run):
    return _held(run).filter(lease_until__gt=timezone.now())


def renew(run):
    """Progress never extends the absolute execution limit."""
    limit = ExpressionWrapper(
        F("started_at") + timedelta(seconds=EXECUTION_SECONDS), output_field=DateTimeField()
    )
    lease = Value(timezone.now() + timedelta(seconds=LEASE_SECONDS), DateTimeField())
    _live(run).update(lease_until=Least(lease, limit))


def check_current():
    run = _CURRENT.get()
    if run is not None and not _live(run).exists():
        raise DatasetError(
            "Landing ownership expired; no output was published.", code="ownership_lost"
        )


@contextmanager
def publication(run):
    """The import, complete when the block ends. It holds the datasets, which recovery and
    cancellation take first, and not the import: a lock there would stop the heartbeat for as
    long as the files take to write."""
    with transaction.atomic():
        targets = list(
            Dataset.objects.select_for_update().filter(pk__in=_target_ids(run)).order_by("pk")
        )
        current = _live(run).select_related("dataset").first()
        if current is None:
            raise DatasetError("Import ownership changed.", code="ownership_lost")
        require_owner(current)
        if (
            len(targets) != len(_target_ids(run))
            or any(target.state != Dataset.State.LANDING for target in targets)
            or _has_source(run, targets)
        ):
            raise DatasetError("The import targets changed.", code="ownership_lost")
        yield current
        now = timezone.now()
        if not _live(run).update(
            state=State.COMPLETE,
            result=current.result,
            owner=None,
            lease_until=None,
            finished_at=now,
            updated_at=now,
        ):
            raise DatasetError("Import ownership changed.", code="ownership_lost")
        for target in targets:
            operations.finished(target.pk, task_id=str(run.pk))


@transaction.atomic
def fail(run, code, error):
    held, _ = _lock(_held(run))
    if held is not None:
        _block(held, code, error)


def recover():
    """Put the imports whose worker stopped back in line, and block those that cannot run
    again or that waited past the configured limit."""
    now = timezone.now()
    late = Q(state=State.RUNNING, lease_until__lt=now)
    if settings.DATASET_IMPORT_MAX_QUEUE_SECONDS:
        limit = timedelta(seconds=settings.DATASET_IMPORT_MAX_QUEUE_SECONDS)
        late |= Q(state=State.QUEUED, queued_at__lt=now - limit)
    for run_id in list(DatasetImport.objects.filter(late).values_list("pk", flat=True)[:100]):
        with transaction.atomic():
            run, targets = _lock(DatasetImport.objects.filter(late, pk=run_id), skip_locked=True)
            if run is None or len(targets) != len(_target_ids(run)):
                continue
            if run.dataset.state != Dataset.State.LANDING:
                _drop(run)
            elif run.state == State.QUEUED:
                _block(run, "queue_timeout", "The import exceeded its configured queue-wait limit.")
            elif not run.attachment and run.attempts >= MAX_ATTEMPTS:
                _block(
                    run,
                    "attempts_exhausted",
                    f"The import stopped {run.attempts} times. Its source is retained.",
                )
            elif run.attachment or not _sources_intact(run):
                _block(
                    run,
                    "worker_timeout",
                    "The landing worker stopped; retry explicitly from the retained source.",
                )
            else:
                _requeue(run)


def _first_import(dataset):
    return DatasetImport.objects.filter(
        Q(dataset=dataset) | Q(evaluation=dataset), attachment=False
    )


@transaction.atomic
def resume_dataset(dataset):
    from overbae.tasks.datasets import follow_landing  # The task runs this service.

    run, targets = _lock(_first_import(dataset).filter(state=State.BLOCKED))
    if run is None:
        raise DatasetError("No stopped source import is available.", code="import_not_found")
    if run.attempts >= MAX_ATTEMPTS:
        raise DatasetError(
            "The import attempt limit was reached. Its source is retained.",
            code="attempts_exhausted",
        )
    if (
        len(targets) != len(_target_ids(run))
        or _has_source(run, targets)
        or any(
            target.state not in (Dataset.State.LANDING, Dataset.State.ERROR) for target in targets
        )
    ):
        raise DatasetError("The import targets changed before recovery.", code="ownership_lost")
    validate_sources(run)
    _requeue(run)
    jobs.enqueue(follow_landing, run.pk)
    dataset.refresh_from_db()
    return dataset


def status(dataset):
    run = _first_import(dataset).first()
    if run is None:
        return None
    return {
        "id": str(run.pk),
        "state": run.progress_state,
        "attempts": run.attempts,
        "queued_at": run.queued_at.isoformat(),
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "failure_code": run.failure_code,
        "error": run.error,
        "can_resume": run.state == State.BLOCKED and run.attempts < MAX_ATTEMPTS,
    }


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


def _sources_intact(run):
    try:
        validate_sources(run)
    except DatasetError:
        return False
    return True


def retained_uploads():
    retained = set()
    for manifest in (
        DatasetImport.objects.exclude(state=State.COMPLETE)
        .values_list("source_manifest", flat=True)
        .iterator()
    ):
        retained.update(source["upload_id"] for source in manifest)
    return retained


def _release_sources(run):
    for source in run.source_manifest:
        retained = (
            DatasetImport.objects.exclude(state=State.COMPLETE)
            .filter(
                source_manifest__contains=[{"upload_id": source["upload_id"]}],
            )
            .exists()
        )
        if not retained:
            files.discard_upload(source["upload_id"])


def _landing_progress(run, targets):
    """Each target's landing stage and counters, throttled, while this attempt owns it."""

    def progress(detail):
        for target in targets:
            changed = Dataset.objects.filter(
                Exists(_held(run)), pk=target.pk, state=Dataset.State.LANDING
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
        path = files.upload_data_path(source["upload_id"])
        if not path.exists():
            raise landing.LandError("The upload has expired. Start it again.")
        groups = landing.read_file(
            path,
            filename=source.get("filename")
            or files.upload_filename(source["upload_id"])
            or "upload",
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
            intents=("train", "eval") if split else (run.dataset.intent,),
        )
        if split:
            train, evaluation = llm_calls.hash_split(read.rows, int(split["eval_percent"]))
            parts = []
            for target, rows, sibling in (
                (targets[0], train, targets[1]),
                (targets[1], evaluation, targets[0]),
            ):
                spec = {
                    **read.spec,
                    "split": {
                        "eval_percent": int(split["eval_percent"]),
                        "position": llm_calls.HASH_POSITION,
                        "role": target.intent,
                        "sibling": str(sibling.pk),
                    },
                }
                parts.append(
                    (
                        target,
                        landing.Landing(
                            llm_calls.shape(rows, target.intent),
                            kind=Dataset.SourceKind.LLM_CALLS,
                            spec=spec,
                            manifest=llm_calls.manifest_for(target.intent),
                        ),
                    )
                )
            return parts
        return [
            (
                targets[0],
                landing.Landing(
                    llm_calls.shape(read.rows, targets[0].intent),
                    kind=Dataset.SourceKind.LLM_CALLS,
                    spec=read.spec,
                    manifest=llm_calls.manifest_for(targets[0].intent),
                ),
            )
        ]
    elif source.get("rows") is not None:
        groups = [landing.read_rows(source["rows"], spec={"pasted": True})]
    else:
        raise landing.LandError("No saved source is available.")
    if run.attachment:
        return [(targets[0], landing.single(groups))]
    if not split:
        return _column_groups(run, targets[0], groups)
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
    ]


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
                intent=primary.intent,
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


def execute(run_id, owner):
    """Read an admitted import's source and publish its rows."""
    run = claim(run_id, owner)
    if run is None:
        return
    stage = paths.dataset_dir(run.dataset_id) / "imports" / str(run.pk) / str(run.owner)
    beat = heartbeat.start(lambda: renew(run), owner=f"import {run.pk}")
    current = _CURRENT.set(run)
    try:
        _land(run, stage)
    except Exception as exc:  # noqa: BLE001 - a failed attempt retains its exact source
        code = getattr(exc, "code", None)
        retried = (
            code == "parser_unavailable" and not run.attachment and run.attempts < MAX_ATTEMPTS
        )
        # Any other coded error is a rule the source broke, and its uploader reads why.
        ours = code in {None, "parser_unavailable", "parser_misconfigured"}
        logger.log(
            logging.ERROR if ours and not retried else logging.WARNING,
            "dataset import %s failed",
            run.pk,
            exc_info=True,
        )
        # A retried import stays claimed until its lease lapses; ``recover`` then requeues it.
        if not retried:
            fail(run, *_failure(run, exc))
    except BaseException:
        fail(run, "worker_timeout", WORKER_STOPPED)
        raise
    finally:
        beat.set()
        _CURRENT.reset(current)
        if run.attachment:
            for upload_id in _uploads(run.inputs["source"]):
                files.discard_upload(upload_id)
        shutil.rmtree(stage, ignore_errors=True)


def _failure(run, exc):
    if not run.attachment:
        return getattr(exc, "code", None) or "import_failed", str(exc)
    if isinstance(exc, landing.LandError):
        return "import_failed", str(exc)
    return "import_failed", "Landing failed on the server. The file was not the cause."


def _land(run, stage):
    from overbae.tasks.datasets import prepare_landed  # The tasks run this service.

    validate_sources(run)
    targets = [Dataset.objects.get(pk=pk) for pk in _target_ids(run)]
    user = User.objects.filter(pk=run.inputs.get("user_id")).first()
    for target in targets:
        events.publish(target.pk, {"type": "land_started", "dataset_id": str(target.pk)})
    parts = _read_parts(run, targets, _landing_progress(run, targets))
    appends = targets[0].cells.exists()
    prepared = [
        (
            target,
            landing.prepare(
                target,
                part,
                path=stage / f"{target.pk}.parquet",
                state=Dataset.State.IDLE,
                infer_capability=run.inputs.get("infer_capability", True),
                # Each half of a split counts its own rows.
                on_progress=_landing_progress(run, [target]),
            ),
        )
        for target, part in ([] if appends else parts)
    ]
    validate_sources(run)
    if run.inputs["source"].get("llm_calls") is not None and not run.attachment:
        for target, result in prepared:
            report = result.cell_fields["intent_report"].get(target.intent, {})
            if not report.get("ok") or not result.cell_fields["rows"]:
                raise landing.LandError(
                    report.get("reason") or "The source does not fit its intent."
                )
    # The rows and the exact version each dataset gained, for a flow that binds what it imported.
    rows, cells = {}, {}
    with publication(run) as current:
        if appends:
            cell = attachments.commit(current.dataset, parts[0][1], user=user)
            rows[run.dataset_id] = cell.review["added_rows"]
            cells[str(run.dataset_id)] = str(cell.pk)
        saved = {target.pk for target in targets}
        for target, result in prepared:
            if target.pk not in saved:
                target.save(force_insert=True)
            landing.publish(target, result, user=user)
            source_ready(target, result.cell_id, user)
            rows[target.pk] = result.cell_fields["rows"]
            cells[str(target.pk)] = str(result.cell_id)
        if run.inputs.get("prepare"):
            for target in targets:
                jobs.enqueue(prepare_landed, target.pk, run.inputs["user_id"])
        current.result = {"rows": sum(rows.values()), "cells": cells}
    for dataset_id, count in rows.items():
        events.publish(
            dataset_id, {"type": "land_done", "dataset_id": str(dataset_id), "rows": count}
        )
    try:
        _release_sources(run)
    except OSError:
        logger.warning("could not clean up completed dataset import %s", run.pk, exc_info=True)
