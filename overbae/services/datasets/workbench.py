import hashlib
import json
import logging
import uuid
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from overbae.core.errors import DatasetError
from overbae.jobs import enqueue
from overbae.models import (
    Cell,
    Dataset,
    DatasetPipeline,
    DatasetPipelinePackage,
    DatasetPipelineRun,
    DatasetPipelineRunner,
    Project,
)
from overbae.services import activity, operational_progress, research_wakes
from overbae.services.datasets import (
    events,
    heartbeat,
    lifecycle,
    operations,
    pipeline_graph,
    pipeline_packages,
    preparation,
)

logger = logging.getLogger(__name__)
# A queued run waits this long for interactive capacity before it fails.
QUEUE_LEASE = timedelta(minutes=15)


def digest(value):
    try:
        encoded = json.dumps(value, sort_keys=True, allow_nan=False).encode()
    except (TypeError, ValueError) as exc:
        raise DatasetError("Provide finite JSON values.", code="invalid_json") from exc
    return hashlib.sha256(encoded).hexdigest()


def require_package(pipeline):
    if not pipeline.package_id:
        raise DatasetError(
            "This revision has no retained script package and is read-only. Author the "
            "transformation stages in Python, upload with overmind dataset pipeline-upload "
            "(overmind://dataset-upload), then save a new revision with its package ID.",
            code="pipeline_package_required",
        )


def execution_definition(recipe):
    return {
        "pipeline": str(recipe.pk),
        "revision_fingerprint": recipe.fingerprint,
        "package": str(recipe.package_id),
        "package_sha256": recipe.package.sha256,
        "manifest": recipe.package.manifest,
    }


def save_pipeline(
    project,
    user,
    *,
    name,
    request_key,
    package,
    pipeline=None,
    expected_revision=None,
    derived_from=None,
    dataset=None,
):
    if expected_revision is not None and pipeline is None:
        raise DatasetError("expected_revision requires a pipeline family ID.", code="pipeline")
    if not package:
        raise DatasetError(
            "A retained script package is required. Author staged Python, upload with "
            "overmind dataset pipeline-upload (overmind://dataset-upload), then supply package.",
            code="pipeline_package_required",
        )
    bundle = DatasetPipelinePackage.objects.filter(project=project, pk=package).first()
    if bundle is None:
        raise DatasetError("Package not found in this project.", code="pipeline_package")
    steps = bundle.manifest["steps"]
    if dataset and dataset.project_id != project.pk:
        raise DatasetError("Dataset not found in this project.", code="dataset")
    fields = {
        **({"dataset": str(dataset.pk)} if dataset else {}),
        "name": name,
        "steps": steps,
        "package": str(package or ""),
        "pipeline": str(pipeline or ""),
        "expected_revision": expected_revision,
        "derived_from": str(derived_from or ""),
    }
    fingerprint = digest(fields)
    with transaction.atomic():
        Project.objects.lock(project.pk)
        existing = DatasetPipeline.objects.filter(project=project, request_key=request_key).first()
        if existing:
            if existing.fingerprint != fingerprint:
                raise DatasetError(
                    "This request key already identifies a different pipeline.", code="conflict"
                )
            return existing
        parent = (
            DatasetPipeline.objects.filter(project=project, family=pipeline)
            .order_by("-revision")
            .first()
            if pipeline
            else None
        )
        if pipeline and (parent is None or parent.revision != expected_revision):
            raise DatasetError(
                "Inspect the current revision before updating this pipeline.",
                code="revision_conflict",
            )
        origin = (
            DatasetPipeline.objects.filter(project=project, pk=derived_from).first()
            if derived_from
            else None
        )
        if derived_from and origin is None:
            raise DatasetError("Parent revision not found in this project.", code="pipeline")
        if pipeline and derived_from:
            raise DatasetError("Choose a new revision or a derived pipeline.", code="pipeline")
        saved = DatasetPipeline.objects.create(
            project=project,
            authoring_dataset_id=dataset.pk if dataset else None,
            name=name,
            request_key=request_key,
            steps=steps,
            package=bundle,
            fingerprint=fingerprint,
            created_by=user,
            family=parent.family if parent else uuid.uuid4(),
            revision=parent.revision + 1 if parent else 1,
            parent=parent,
            derived_from=origin,
        )
        if dataset:
            Dataset.objects.filter(pk=dataset.pk).update(preparation_pipeline=saved)
        return saved


# A run or partition whose key carries one of these is authorized as that Research action's
# or Workshop task's own work, so REST and MCP callers may not choose them.
PLATFORM_KEY_PREFIXES = ("research:", "workshop:")


def caller_key(request_key: str) -> str:
    if request_key.startswith(PLATFORM_KEY_PREFIXES):
        raise DatasetError(
            "Request keys starting with research: or workshop: are reserved.", code="request_key"
        )
    return request_key


def submit(
    dataset,
    user,
    *,
    source_cell,
    source_fingerprint,
    request_key,
    pipeline=None,
    imported_rows=None,
    artifact_cell=None,
    artifact_fingerprint="",
    name="",
    provenance="",
    mode="publish",
    preview_rows=100,
    parameters=None,
    binding=None,
    binding_checkpoint="",
    context=None,
):
    """``context`` names the research run that submits this work, if one does: the run
    executes only while that run may prepare data."""
    if (
        mode not in {"publish", "preview"}
        or type(preview_rows) is not int
        or not 1 <= preview_rows <= 1000
    ):
        raise DatasetError("Use publish or preview, with 1–1,000 preview rows.", code="pipeline")
    parameters = parameters or {}
    if not isinstance(parameters, dict) or len(json.dumps(parameters)) > 65536:
        raise DatasetError("Parameters must be a JSON object of at most 64 KiB.", code="parameters")
    if sum([pipeline is not None, imported_rows is not None, artifact_cell is not None]) != 1:
        raise DatasetError(
            "Provide exactly one pipeline, row collection or artifact cell.", code="source"
        )
    specification = {
        "name": name,
        "provenance": provenance,
        "artifact_cell": str(artifact_cell or ""),
        "artifact_fingerprint": artifact_fingerprint,
        "mode": mode,
        "preview_rows": preview_rows,
        "parameters": parameters,
        "binding_checkpoint": binding_checkpoint,
        **({"context": context} if context else {}),
    }
    if not pipeline and not provenance.strip():
        raise DatasetError("Describe how the external output was produced.", code="provenance")
    if imported_rows is not None:
        if (
            not isinstance(imported_rows, list)
            or not 1 <= len(imported_rows) <= 2000
            or not all(isinstance(r, dict) for r in imported_rows)
        ):
            raise DatasetError("Import requires 1–2,000 row objects.", code="rows")
        digest(imported_rows)
        if len(json.dumps(imported_rows).encode()) > 4 * 1024 * 1024:
            raise DatasetError(
                "Import exceeds 4 MiB. Upload a file and supply its artifact cell instead.",
                code="rows",
            )
        specification["rows"] = imported_rows
    fingerprint = digest(
        {
            "source": str(source_cell),
            "fingerprint": source_fingerprint,
            "pipeline": str(pipeline or ""),
            "specification": specification,
        }
    )
    with transaction.atomic():
        locked = Dataset.objects.select_for_update().get(pk=dataset.pk)
        existing = locked.pipeline_runs.filter(request_key=request_key).first()
        if existing:
            if existing.fingerprint != fingerprint:
                raise DatasetError(
                    "This request key already identifies different work.", code="conflict"
                )
            return existing
        source = (
            Cell.objects.select_related("dataset")
            .filter(dataset__project_id=dataset.project_id, pk=source_cell, state=Cell.State.OK)
            .first()
        )
        if source is None or source.fingerprint != source_fingerprint:
            raise DatasetError(
                "The source version or fingerprint does not match.", code="source_conflict"
            )
        recipe = (
            DatasetPipeline.objects.select_related("package")
            .filter(project_id=dataset.project_id, pk=pipeline)
            .first()
            if pipeline
            else None
        )
        if pipeline and recipe is None:
            raise DatasetError(
                "Select a pipeline revision belonging to this project.", code="pipeline"
            )
        if recipe:
            require_package(recipe)
            contract = recipe.package.manifest.get("parameters", {})
            if set(parameters) != set(contract):
                raise DatasetError(
                    "Supply exactly the package's declared parameters.", code="parameters"
                )
            try:
                list(pipeline_packages.check_rows([parameters], contract))
            except ValueError as exc:
                raise DatasetError(str(exc), code="parameters") from exc
        elif parameters:
            raise DatasetError(
                "External imports do not accept execution parameters.", code="parameters"
            )
        artifact = (
            Cell.objects.filter(
                pk=artifact_cell, dataset__project_id=dataset.project_id, state=Cell.State.OK
            ).first()
            if artifact_cell
            else None
        )
        if artifact_cell and (
            artifact is None
            or not artifact_fingerprint
            or artifact.fingerprint != artifact_fingerprint
        ):
            raise DatasetError(
                "The artifact version or fingerprint does not match this project.", code="artifact"
            )
        if locked.state not in (Dataset.State.IDLE, Dataset.State.ERROR):
            raise DatasetError("The dataset has an operation in progress.", code="busy")
        # A preview shows a step's output; only a publication replaces the dataset's recipe.
        if recipe and mode == "publish":
            Dataset.objects.filter(pk=locked.pk).update(preparation_pipeline=recipe)
        run = DatasetPipelineRun.objects.create(
            dataset=locked,
            pipeline=recipe,
            source=source,
            source_fingerprint=source_fingerprint,
            artifact=artifact,
            artifact_fingerprint=artifact_fingerprint,
            request_key=request_key,
            fingerprint=fingerprint,
            specification=specification,
            created_by=user,
            mode=mode,
            binding=binding,
            lease_until=timezone.now() + QUEUE_LEASE,
            result={
                "stage": "queued",
                "source_rows": source.rows,
                "source_columns": source.columns,
                "revision_fingerprint": recipe.fingerprint if recipe else None,
                # What was admitted; the worker runs only this definition.
                **({"definition": execution_definition(recipe)} if recipe else {}),
            },
        )
        Dataset.objects.filter(pk=locked.pk).update(
            state=Dataset.State.RUNNING,
            error="",
            active=locked.active_cell,
            updated_at=timezone.now(),
        )
        _enqueue(run)
        transaction.on_commit(lambda: events.publish(locked.pk, {"type": "dataset_changed"}))
    run.refresh_from_db()
    return run


def _enqueue(run):
    from overbae.tasks.datasets import execute_pipeline  # The task runs this service.

    enqueue(execute_pipeline, run.pk)


def wake_next(project_id):
    """A run ended: the project's oldest waiting run may take its place."""
    run = (
        DatasetPipelineRun.objects.filter(dataset__project=project_id, state="queued")
        .order_by("created_at")
        .first()
    )
    if run:
        _enqueue(run)


CONSUMER_INTENTS = {
    "chat_train": (Dataset.Intent.TRAIN, Dataset.TrainFormat.SFT),
    "decision_train": (Dataset.Intent.TRAIN, Dataset.TrainFormat.DECISION),
    "model_eval": (Dataset.Intent.EVAL, ""),
    "decision_eval": (Dataset.Intent.EVAL, ""),
}


def cancel(dataset):
    landing = operations.cancel(dataset.pk, only_landing=True) is not None
    with transaction.atomic():
        Dataset.objects.select_for_update().get(pk=dataset.pk)
        changed = dataset.pipeline_runs.filter(state__in=["queued", "running"]).update(
            state="cancelled", lease_until=None, updated_at=timezone.now()
        )
        if changed and not landing:
            Dataset.objects.filter(pk=dataset.pk).update(
                state=Dataset.State.IDLE, updated_at=timezone.now()
            )
        transaction.on_commit(lambda: events.publish(dataset.pk, {"type": "dataset_changed"}))
    return changed


def cancel_run(project, run_id):
    run = (
        DatasetPipelineRun.objects.select_related("dataset")
        .filter(dataset__project=project, pk=run_id)
        .first()
    )
    if run is None:
        raise DatasetError("Run not found in this project.", code="run_not_found")
    with transaction.atomic():
        Dataset.objects.select_for_update().get(pk=run.dataset_id)
        changed = DatasetPipelineRun.objects.filter(
            pk=run.pk, state__in=["queued", "running"]
        ).update(state="cancelled", lease_until=None, updated_at=timezone.now())
        if changed:
            Dataset.objects.filter(pk=run.dataset_id).update(
                state=Dataset.State.IDLE, updated_at=timezone.now()
            )
            operational_progress.record(
                project.pk,
                "dataset_pipeline",
                run.pk,
                run.attempt,
                stage="publication_cancelled",
                status="cancelled",
                facts={"retry_safe": False},
            )
    run.refresh_from_db()
    return run


def fail(run_id, error, *, expired_before=None, attempt=None):
    """``attempt`` fences a worker's own failure: a run handed to a new attempt stays."""
    with transaction.atomic():
        run = DatasetPipelineRun.objects.select_related("dataset").get(pk=run_id)
        Dataset.objects.select_for_update().get(pk=run.dataset_id)
        eligible = DatasetPipelineRun.objects.filter(pk=run_id, state__in=["queued", "running"])
        if expired_before is not None:
            eligible = eligible.filter(lease_until__lt=expired_before)
        if attempt is not None:
            eligible = eligible.filter(attempt=attempt)
        result = {**run.result, "stage": "failed"}
        for step in result.get("steps", []):
            if step.get("state") == "running":
                step.update(state="failed", error=error, completed_at=timezone.now().isoformat())
        if eligible.update(
            state="failed", error=error, result=result, lease_until=None, updated_at=timezone.now()
        ):
            operational_progress.record(
                run.dataset.project_id,
                "dataset_pipeline",
                run.pk,
                run.attempt,
                stage="failed",
                status="failed",
                # Scripts change nothing outside the run (see hand_off).
                facts={"retry_safe": True},
            )
            Dataset.objects.filter(pk=run.dataset_id).update(
                state=Dataset.State.IDLE, error="", updated_at=timezone.now()
            )
            if run.mode != "preview":
                activity.update_task(
                    run.dataset.project_id, "dataset_preparation", run.dataset_id, "failed"
                )
            research_wakes.native_request(run.request_key)
            transaction.on_commit(
                lambda: events.publish(run.dataset_id, {"type": "dataset_changed"})
            )


def settle_lost(run_id):
    """Hand on a run whose worker stopped, and fail one that waited too long."""
    expired_before = timezone.now()
    state = (
        DatasetPipelineRun.objects.filter(pk=run_id, lease_until__lt=expired_before)
        .values_list("state", flat=True)
        .first()
    )
    if state == "running":
        hand_off(run_id, expired_before=expired_before)
    elif state == "queued":
        fail(
            run_id,
            "The run waited 15 minutes for interactive capacity. Submit a new request key to retry.",
            expired_before=expired_before,
        )


def hand_off(run_id, *, attempt=None, expired_before=None):
    """Put a run whose worker or sandbox stopped back in the queue under a new attempt.
    Scripts run in a sandbox with no network, credentials or shared disk, and only the
    attempt that holds the run publishes, so running one again changes nothing outside
    the run. A run stopped too often fails."""
    with transaction.atomic():
        run = DatasetPipelineRun.objects.select_for_update().get(pk=run_id)
        if run.state != "running":
            return
        if attempt is not None and run.attempt != attempt:
            return
        if attempt is None and (run.lease_until is None or run.lease_until >= expired_before):
            return
        if run.handoffs < heartbeat.MAX_ATTEMPTS - 1:
            run.state, run.attempt, run.handoffs = "queued", uuid.uuid4(), run.handoffs + 1
            run.lease_until = timezone.now() + QUEUE_LEASE
            run.result = {**run.result, "stage": "queued"}
            run.save(
                update_fields=[
                    "state",
                    "attempt",
                    "handoffs",
                    "lease_until",
                    "result",
                    "updated_at",
                ]
            )
            _enqueue(run)
            transaction.on_commit(
                lambda: events.publish(run.dataset_id, {"type": "dataset_changed"})
            )
            return
    fail(
        run_id,
        f"{heartbeat.STOPPED} No output was published. Submit a new request key to retry.",
        attempt=run.attempt,
    )


@transaction.atomic
def update_dataset(dataset, **fields):
    dataset = Dataset.objects.select_for_update().get(pk=dataset.pk)
    if "ocr_languages" in fields:
        from sandbox.documents.languages import validate_languages

        if dataset.state in (Dataset.State.LANDING, Dataset.State.RUNNING):
            raise DatasetError(
                "Wait for the current operation before changing OCR languages.", code="dataset_busy"
            )
        try:
            languages = validate_languages(fields["ocr_languages"])
        except ValueError as exc:
            raise DatasetError(str(exc), code="invalid_ocr_languages") from exc
        dataset.ocr_languages = languages
        dataset.save(update_fields=["ocr_languages", "updated_at"])
    if "name" in fields:
        lifecycle.rename(dataset, fields["name"])
    if "intent" in fields or "train_format" in fields:
        intent = fields.get("intent", dataset.intent)
        # A format survives a request that keeps the intent train and does not name one.
        kept = dataset.train_format if intent == Dataset.Intent.TRAIN else ""
        lifecycle.set_intent(dataset, intent, fields.get("train_format", kept))
    if "capability" in fields:
        lifecycle.set_capability(dataset, fields["capability"])
    if "active" in fields:
        active = fields["active"]
        cell = dataset.cells.filter(pk=getattr(active, "pk", active)).first() if active else None
        if active and cell is None:
            raise DatasetError("Version not found in this dataset.", code="no_cell")
        lifecycle.set_active(dataset, cell)
    return dataset


def pipeline_record(pipeline):
    return {
        "id": str(pipeline.pk),
        "pipeline_id": str(pipeline.family),
        "revision": pipeline.revision,
        "parent": str(pipeline.parent_id) if pipeline.parent_id else None,
        "derived_from": str(pipeline.derived_from_id) if pipeline.derived_from_id else None,
        "package": str(pipeline.package_id) if pipeline.package_id else None,
        "executable": bool(pipeline.package_id),
        "runtime": pipeline.package.manifest["runtime"] if pipeline.package_id else "platform",
        "name": pipeline.name,
        "fingerprint": pipeline.fingerprint,
        "steps": pipeline.steps,
        "flow": pipeline_graph.describe(pipeline.steps),
        "created_at": pipeline.created_at.isoformat(),
    }


def run_record(run):
    terminal = run.state in {"completed", "failed", "cancelled"}
    return {
        "id": str(run.pk),
        "pipeline": str(run.pipeline_id) if run.pipeline_id else None,
        "pipeline_name": run.pipeline.name if run.pipeline_id else None,
        "revision": run.pipeline.revision if run.pipeline_id else None,
        "source_dataset": str(run.source.dataset_id),
        "source_cell": str(run.source_id),
        "source_fingerprint": run.source_fingerprint,
        "artifact_cell": str(run.artifact_id) if run.artifact_id else None,
        "artifact_fingerprint": run.artifact_fingerprint,
        "provenance": run.specification.get("provenance", ""),
        "execution": "isolated_container"
        if run.pipeline_id and run.pipeline.package_id
        else "platform"
        if run.pipeline_id
        else "external_attributed",
        "mode": run.mode,
        "parameters": run.specification.get("parameters", {}),
        "binding": str(run.binding_id) if run.binding_id else None,
        "operation": operational_progress.latest(
            run.dataset.project_id, "dataset_pipeline", run.pk
        ),
        "runner": runner_status() if run.pipeline_id and run.pipeline.package_id else None,
        "output_cell": str(run.output_id) if run.output_id else None,
        "state": run.state,
        "error": run.error,
        "result": run.result,
        "created_at": run.created_at.isoformat(),
        "updated_at": run.updated_at.isoformat(),
        "completed_at": run.updated_at.isoformat() if terminal else None,
        "poll_after_seconds": None if terminal else 1,
        "queue_seconds": round(max(0, (timezone.now() - run.created_at).total_seconds()), 3)
        if run.state == "queued"
        else run.result.get("queue_seconds"),
    }


def describe(
    dataset=None,
    *,
    project=None,
    pipeline=None,
    pipeline_offset=0,
    run_offset=0,
    binding_offset=0,
    limit=20,
):
    # Bindings submit through this module; defer the reciprocal record import.
    from overbae.services.datasets.pipeline_bindings import binding_record

    project = project or dataset.project
    pipelines = project.pipelines.select_related("package").order_by("-created_at", "-pk")
    runs = (
        DatasetPipelineRun.objects.filter(dataset__project=project)
        .select_related("pipeline__package", "dataset", "source")
        .order_by("-created_at", "-pk")
    )
    bindings = project.datasetpipelinebinding_set.select_related("pipeline").order_by(
        "-created_at", "-pk"
    )
    if dataset:
        runs = runs.filter(dataset=dataset)
        bindings = bindings.filter(dataset=dataset)
    selected = None
    if pipeline:
        selected = pipelines.filter(pk=pipeline).first()
        if selected is None:
            raise DatasetError("Pipeline revision not found in this project.", code="pipeline")
        pipelines = pipelines.filter(family=selected.family)
        runs = runs.filter(pipeline=selected)
        bindings = bindings.filter(pipeline=selected)

    def page(query, offset):
        total = query.count()
        next_offset = offset + limit
        return {
            "limit": limit,
            "offset": offset,
            "total": total,
            "has_more": next_offset < total,
            "next_cursor": str(next_offset) if next_offset < total else None,
        }

    return {
        **({"pipeline": pipeline_record(selected)} if selected else {}),
        "current_pipeline": str(dataset.preparation_pipeline_id)
        if dataset and dataset.preparation_pipeline_id
        else None,
        "preparation": preparation.record(preparation.describe(dataset)) if dataset else None,
        "dataset": str(dataset.pk) if dataset else None,
        "pipelines": [
            pipeline_record(p) for p in pipelines[pipeline_offset : pipeline_offset + limit]
        ],
        "runs": [run_record(r) for r in runs[run_offset : run_offset + limit]],
        "pipeline_page": page(pipelines, pipeline_offset),
        "run_page": page(runs, run_offset),
        "bindings": [binding_record(b) for b in bindings[binding_offset : binding_offset + limit]],
        "binding_page": page(bindings, binding_offset),
        "runner": runner_status(),
        "authoring": {
            "package_required": True,
            "upload_resource": "overmind://dataset-upload",
            "execution": "isolated_container",
            "historical_package_free_revisions": "read_only",
        },
        "semantic_quality": "Externally authored reviews are not independently verified.",
    }


def runner_status():
    """What the sandbox last reported; asked again when nobody asked for 45 seconds."""
    from overbae.services.datasets import pipeline_runner  # The runner reads this service's store.

    fresh = DatasetPipelineRunner.objects.filter(
        pk="sandbox", heartbeat_at__gt=timezone.now() - timedelta(seconds=45)
    )
    if not fresh.exists():
        pipeline_runner.heartbeat()
    worker = DatasetPipelineRunner.objects.get(pk="sandbox")
    return {
        "status": worker.status,
        "images": [pipeline_packages.runtime_id()],
        "last_heartbeat_at": worker.heartbeat_at.isoformat(),
        "network": "disabled",
        "package_max_bytes": pipeline_packages.MAX_BYTES,
        "action": None
        if worker.status == "ready"
        else "Check the sandbox service; its runtime release must match the platform's.",
    }


def validate_pipeline(project, pipeline, *, source_cell=None, source_fingerprint=None):
    recipe = (
        DatasetPipeline.objects.select_related("package")
        .filter(project=project, pk=pipeline)
        .first()
    )
    if recipe is None:
        raise DatasetError("Pipeline revision not found in this project.", code="pipeline")
    require_package(recipe)
    pipeline_packages.files(recipe.package)
    flow = pipeline_graph.describe(recipe.steps)
    source = None
    if source_cell:
        source = Cell.objects.filter(
            pk=source_cell, dataset__project=project, state=Cell.State.OK
        ).first()
        if source is None or source.fingerprint != source_fingerprint:
            raise DatasetError(
                "The source version or fingerprint does not match.", code="source_conflict"
            )
    available = {c["name"] for c in source.columns} if source else set()
    missing = []
    if source:
        outputs = {"source": available}
        missing_names = set()
        for step, node in zip(recipe.steps, flow["nodes"], strict=True):
            available = set.intersection(*(set(outputs[identity]) for identity in node["inputs"]))
            # Output contracts guarantee named columns, but do not exclude other columns.
            if "source" in node["inputs"]:
                missing_names.update(set(step.get("input_schema", {})) - available)
            outputs[node["id"]] = set(step.get("output_schema", {}))
        missing = sorted(missing_names)
    warnings = []
    if flow["unconsumed_steps"]:
        warnings.append(
            {
                "code": "unconsumed_branches",
                "steps": flow["unconsumed_steps"],
                "message": "These branch outputs do not feed the final output. Merge intended observations or explicitly retain them as separate deliverables.",
            }
        )
    if recipe.package_id:
        for step, node in zip(recipe.steps, flow["nodes"], strict=True):
            if not {"source_row", "_overmind_parent_rows"} & step.get("output_schema", {}).keys():
                warnings.append(
                    {
                        "code": "lineage_contract_missing",
                        "step": node["id"],
                        "message": "Declare and emit source_row or _overmind_parent_rows. Runtime validates every parent.",
                    }
                )
    return {
        "valid": not missing,
        "warnings": warnings,
        "checks": {
            "min_rows": "publish_only",
            "max_rows": "publish_only",
            "preserve_rows": "preview_and_publish",
            "lineage": "preview_and_publish",
        },
        "execution": "not_run",
        "missing_columns": missing,
        "schema_coverage": "source_column_presence_only" if source else "not_checked",
        "semantic_compatibility": "unmeasured",
        "runtime": runner_status(),
        "pipeline": pipeline_record(recipe),
    }


def resolve_pipeline(project, pipeline, *, parameters):
    recipe = (
        DatasetPipeline.objects.select_related("package")
        .filter(project=project, pk=pipeline)
        .first()
    )
    if recipe is None:
        raise DatasetError("Select a pipeline revision belonging to this project.", code="pipeline")
    require_package(recipe)
    if recipe.package.project_id != project.pk:
        raise DatasetError("Package not found in this project.", code="pipeline_package")
    retained = pipeline_packages.files(recipe.package)
    pipeline_packages.validate_manifest(recipe.package.manifest, retained)
    if recipe.steps != recipe.package.manifest["steps"]:
        raise DatasetError("The pipeline steps differ from its retained package.", code="pipeline")
    contract = recipe.package.manifest.get("parameters", {})
    if set(parameters) != set(contract):
        raise DatasetError("Supply exactly the package's declared parameters.", code="parameters")
    try:
        list(pipeline_packages.check_rows([parameters], contract))
    except ValueError as exc:
        raise DatasetError(str(exc), code="parameters") from exc
    return recipe
