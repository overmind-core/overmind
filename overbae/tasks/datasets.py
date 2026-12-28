from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any

from django.db import transaction
from django.utils import timezone
from procrastinate import RetryStrategy

from overbae.core.errors import DatasetError
from overbae.jobs import DeadlineExceededError, enqueue, task
from overbae.models import Dataset, DatasetImport, DatasetLandingWork, DatasetPipelineRun, User
from overbae.services.billing_ledger import can_spend
from overbae.services.datasets import (
    admission,
    attachments,
    files,
    heartbeat,
    imports,
    operations,
)
from overbae.services.workshop_agent import conversation

logger = logging.getLogger(__name__)


def _landed(targets: list) -> dict[str, Any]:
    rows = 0
    for target in targets:
        target.refresh_from_db()
        if target.operation.get("state") == "cancelled":
            continue
        source_cell = target.source
        landed = source_cell.rows if source_cell else 0
        rows += landed
        _emit(target.id, {"type": "land_done", "rows": landed})
    return {"status": "ok", "rows": rows}


def _ensure_contract(dataset) -> bool:
    dataset.refresh_from_db()
    cell = dataset.active_cell
    if cell is None or not cell.fits(dataset.intent)[0]:
        reason = ""
        if cell is not None:
            reason = cell.fits(dataset.intent)[1]
        _fail(dataset.id, reason or "The table does not fit its intent.")
        return False
    return True


def _land_llm_calls(targets, read, *, user, split, infer_capability: bool) -> bool:
    from overbae.services.datasets import land as landing
    from overbae.services.datasets import llm_calls

    if split:
        train_records, eval_records = llm_calls.hash_split(read.rows, int(split["eval_percent"]))
        parts = (
            (targets[0], train_records, "train", targets[1]),
            (targets[1], eval_records, "eval", targets[0]),
        )
        with transaction.atomic():
            for target, records, role, sibling in parts:
                shaped = llm_calls.shape(records, target.intent)
                spec = {
                    **read.spec,
                    "split": {
                        "eval_percent": int(split["eval_percent"]),
                        "position": llm_calls.HASH_POSITION,
                        "role": role,
                        "sibling": str(sibling.id),
                    },
                }
                landing.commit(
                    target,
                    landing.Landing(
                        shaped,
                        kind=Dataset.SourceKind.LLM_CALLS,
                        spec=spec,
                        manifest=llm_calls.manifest_for(target.intent),
                    ),
                    user=user,
                    state=Dataset.State.IDLE,
                    infer_capability=infer_capability,
                )
    else:
        target = targets[0]
        landing.commit(
            target,
            landing.Landing(
                llm_calls.shape(read.rows, target.intent),
                kind=Dataset.SourceKind.LLM_CALLS,
                spec=read.spec,
                manifest=llm_calls.manifest_for(target.intent),
            ),
            user=user,
            state=Dataset.State.IDLE,
            infer_capability=infer_capability,
        )
    return all(_ensure_contract(target) for target in targets)


def _emit(dataset_id: Any, event: dict[str, Any]) -> None:
    from overbae.services.datasets import events

    events.publish(dataset_id, {"dataset_id": str(dataset_id), **event})


def _fail(dataset_id: Any, error: str, *, task_id=None) -> None:

    targets = Dataset.objects.filter(pk=dataset_id)
    if task_id:
        targets = targets.filter(operation__task_id=task_id)
    if targets.update(state=Dataset.State.ERROR, error=error[:2000], updated_at=timezone.now()):
        _emit(dataset_id, {"type": "land_failed", "error": error[:2000]})


@task("control", recheck=120, about="DatasetLandingWork.project")
def follow_landing(task_id):
    """Admit a landing when its project's turn comes, and recover one that lost its worker."""
    admission.reconcile()
    imports.settle_lost(task_id)
    return 60 if admission.waiting(task_id) else None


@task("control", alone=True)
def dispatch_landings():
    admission.reconcile()


@task("compute-interactive", deadline=55 * 60, about="DatasetLandingWork.project")
def land(task_id, owner):
    """Read a landing's source and publish its rows."""
    if not admission.claim(task_id, owner):
        admission.wake()
        return
    inputs = DatasetLandingWork.objects.values_list("inputs", flat=True).get(pk=task_id)
    beat = heartbeat.start(lambda: admission.renew(task_id, owner), owner=f"landing {task_id}")
    outcome = None
    try:
        with admission.owned(task_id, owner):
            outcome = execute_landing(task_id, **inputs)
    finally:
        beat.set()
        admission.finish(task_id, owner, outcome)


@task(
    "control",
    alone=True,
    retry=RetryStrategy(max_attempts=5, wait=10),
    about="Dataset.project",
)
def prepare_landed(dataset_id, user_id):
    """Start the Workshop agent on a landed dataset whose creator asked for it."""
    dataset = Dataset.objects.select_related("project").filter(pk=dataset_id).first()
    user = User.objects.filter(pk=user_id).first()
    if dataset is None or user is None:
        return
    if not can_spend(dataset.project_id):
        logger.info("dataset %s was not prepared: its project has no credits", dataset_id)
        return
    try:
        conversation.prepare_landed(dataset, user)
    except DatasetError as exc:
        logger.warning("dataset %s was not prepared: %s", dataset_id, exc.detail)


def execute_landing(
    task_id,
    *,
    dataset_id,
    source,
    user_id=None,
    split=None,
    infer_capability=True,
    attachment_request="",
    research_action=None,
    prepare=False,
) -> dict[str, Any]:
    """``source`` is ``{"uploads": [...]}``, ``{"upload_id", "filename"}``, ``{"rows": [...]}``,
    ``{"traces": {trace_ids | filters}}`` or ``{"llm_calls": {...}}``. With ``split``
    (``eval_dataset_id``, ``eval_percent``, ``position``) the source is read once and cut
    in two. With ``prepare`` the Workshop agent starts on what landed."""
    task_id = str(task_id)

    if (
        not attachment_request
        or DatasetImport.objects.filter(pk=task_id, dataset_id=dataset_id).exists()
    ):
        inputs = {
            "dataset_id": dataset_id,
            "source": source,
            "user_id": user_id,
            "infer_capability": infer_capability,
        }
        if split is not None:
            inputs["split"] = split
        if research_action is not None:
            inputs["research_action"] = research_action
        if prepare:
            inputs["prepare"] = True
        return imports.execute(task_id, inputs)
    from overbae.services.datasets import land as landing

    dataset = Dataset.objects.filter(pk=dataset_id).first()
    if dataset is None:
        return {"status": "gone"}
    targets = [dataset]
    if split:
        evaluation = Dataset.objects.filter(pk=split["eval_dataset_id"]).first()
        if evaluation is None:
            return {"status": "gone"}
        targets.append(evaluation)
    with transaction.atomic():
        locked = {
            target.pk: target
            for target in Dataset.objects.select_for_update()
            .filter(pk__in=[target.pk for target in targets])
            .order_by("pk")
        }
        if len(locked) != len(targets):
            return {"status": "gone"}
        targets = [locked[target.pk] for target in targets]
        dataset = targets[0]
        if any(
            target.state != Dataset.State.LANDING
            or target.source_spec.get("attachment_request", "") != attachment_request
            for target in targets
        ):
            if split:
                for target in targets:
                    if (
                        target.state == Dataset.State.LANDING
                        and target.source_spec.get("attachment_request", "") == attachment_request
                        and target.operation.get("state") not in {"running", "cancelled"}
                    ):
                        _fail(
                            target.pk,
                            "The paired source import was cancelled or replaced. Attach the source again.",
                        )
            return {"status": "landed"}
        for target in targets:
            if (
                operations.started(target.id, task_id, attachment_request=attachment_request)
                is None
            ):
                transaction.set_rollback(True)
                return {"status": "not_claimed"}
    appended = None
    user = User.objects.filter(pk=user_id).first() if user_id else None
    for target in targets:
        _emit(target.id, {"type": "land_started"})

    def progress(done: int) -> None:
        _emit(dataset_id, {"type": "land_progress", "traces": done})

    from overbae.services.datasets.progress import ProgressThrottle

    def file_progress(detail: dict) -> None:
        for target in targets:
            target.source_spec = {**target.source_spec, "landing_progress": detail}
            changed = Dataset.objects.filter(
                pk=target.id,
                state=Dataset.State.LANDING,
                operation__task_id=task_id,
                source_spec__attachment_request=attachment_request,
            ).update(source_spec=target.source_spec, updated_at=timezone.now())
            if changed:
                _emit(target.id, {"type": "land_progress", **detail})

    file_progress = ProgressThrottle(file_progress)
    extraction = {
        "project_id": dataset.project_id,
        "ocr_languages": source.get("ocr_languages", []),
    }
    upload_id = source.get("upload_id")
    upload_ids = source.get("uploads") or []
    try:
        if upload_ids:
            read = landing.single(
                landing.read_uploads(upload_ids, on_progress=file_progress, **extraction)
            )
        elif upload_id:
            filename = source.get("filename") or files.upload_filename(upload_id) or "upload"
            path = files.upload_data_path(upload_id)
            if not path.exists():
                raise landing.LandError("The upload has expired. Start it again.")
            read = landing.single(
                landing.read_file(
                    path,
                    json_rows_field=source.get("json_rows_field"),
                    filename=filename,
                    on_progress=lambda detail: file_progress(
                        {"completed": 0, "total": 1, **detail}
                    ),
                    **extraction,
                )
            )
        elif source.get("rows") is not None:
            read = landing.read_rows(list(source["rows"]), spec={"pasted": True})
        elif source.get("traces") is not None:
            read = landing.read_traces(
                dataset.project_id, dict(source["traces"]), on_progress=progress
            )
        elif source.get("llm_calls") is not None:
            from overbae.services.datasets import llm_calls

            intents = ("train", "eval") if split else (dataset.intent,)
            read = llm_calls.read(dataset.project_id, dict(source["llm_calls"]), intents=intents)
        else:
            raise landing.LandError("No source given.")
        if upload_id or upload_ids:
            total = len(upload_ids) if upload_ids else 1
            file_progress(
                {"completed": total, "total": total, "stage": "publishing", "rows": len(read.rows)}
            )
        if source.get("llm_calls") is not None:
            if split or not attachment_request:
                if not _land_llm_calls(
                    targets, read, user=user, split=split, infer_capability=infer_capability
                ):
                    return {"status": "failed"}
                return _landed(targets)
            # More calls for an existing dataset are its next version, like any other
            # attached source: the version a job or evaluation used stays as it was.
            read = landing.Landing(
                llm_calls.shape(read.rows, dataset.intent),
                kind=Dataset.SourceKind.LLM_CALLS,
                spec=read.spec,
                manifest=llm_calls.manifest_for(dataset.intent),
            )
        if split:
            cut = {
                "eval_percent": int(split["eval_percent"]),
                "position": split["position"],
                "group_by": split.get("group_by", []),
                "stratify_by": split.get("stratify_by"),
                "deduplicate": split.get("deduplicate", True),
            }
            train_part, eval_part = read.split(**cut)
            # Both halves land or neither does: a lone half would read as a whole dataset.
            with transaction.atomic():
                for target, part, role, sibling in (
                    (targets[0], train_part, "train", targets[1]),
                    (targets[1], eval_part, "eval", targets[0]),
                ):
                    spec = {**part.spec, "split": {**cut, "role": role, "sibling": str(sibling.id)}}
                    landing.commit(
                        target,
                        replace(part, spec=spec),
                        user=user,
                        state=Dataset.State.IDLE,
                        infer_capability=infer_capability,
                    )
        elif attachment_request:
            with transaction.atomic():
                dataset = Dataset.objects.select_for_update().get(pk=dataset_id)
                if dataset.source_spec.get("attachment_request") != attachment_request:
                    return {"status": "landed"}
                if dataset.cells.exists():
                    appended = attachments.commit(dataset, read, user=user)
                else:
                    landing.commit(
                        dataset,
                        read,
                        user=user,
                        state=Dataset.State.IDLE,
                        infer_capability=False,
                    )
                    if prepare:
                        enqueue(prepare_landed, dataset.pk, user_id)
                targets = [dataset]
        else:
            landing.commit(
                dataset,
                read,
                user=user,
                state=Dataset.State.IDLE,
                infer_capability=infer_capability,
            )
    except landing.LandError as exc:
        for target in targets:
            _fail(target.id, str(exc), task_id=task_id)
        return {"status": "failed", "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 — the dataset must reach a terminal state
        logger.exception("landing failed for dataset %s", dataset_id)
        for target in targets:
            _fail(
                target.id,
                "Landing failed on the server. The file was not the cause.",
                task_id=task_id,
            )
        return {"status": "failed", "error": str(exc)}
    finally:
        for target in targets:
            operations.finished(target.id, task_id=task_id)
        if upload_id:
            files.discard_upload(upload_id)
        for uploaded_id in upload_ids:
            files.discard_upload(uploaded_id)

    rows = 0
    for target in targets:
        target.refresh_from_db()
        source_cell = target.source
        landed = (
            appended.review["added_rows"] if appended else source_cell.rows if source_cell else 0
        )
        rows += landed
        _emit(target.id, {"type": "land_done", "rows": landed})
        if target.operation.get("state") != "cancelled":
            Dataset.objects.filter(pk=target.pk, operation__task_id=task_id).update(
                state=Dataset.State.IDLE
            )
    return {"status": "ok", "rows": rows}


@task("compute-batch", deadline=540, recheck=600, about="DatasetPipelineBinding.project")
def follow_binding(binding_id):
    from overbae.services.datasets import pipeline_bindings

    return pipeline_bindings.follow(binding_id)


@task("interactive", deadline=1500, recheck=60, about="DatasetPipelineRun.dataset__project")
def execute_pipeline(run_id):
    """Run a pipeline once its project has a free place, and follow it until it ends."""
    from overbae.services.datasets import pipeline_run, pipeline_runner, workbench

    runs = DatasetPipelineRun.objects.filter(pk=run_id, state__in=["queued", "running"])
    workbench.settle_lost(run_id)
    run = runs.select_related("dataset").first()
    if run is None:
        return None
    if run.state == "queued":
        beat = heartbeat.start(pipeline_runner.heartbeat, owner=f"pipeline {run.pk}")
        try:
            pipeline_run.execute(run_id, script_executor=pipeline_runner.execute_script)
        except DeadlineExceededError:
            workbench.fail(
                run_id,
                "The interactive task exceeded its 25 minute deadline. No output was published.",
                attempt=run.attempt,
            )
            raise
        finally:
            beat.set()
            if not runs.exists():
                workbench.wake_next(run.dataset.project_id)
    return 15 if runs.exists() else None
