"""Bindings keep a dataset up to date. A pipeline runs on another dataset's active version or on
the traces that a selection matches; without a pipeline, the traces themselves are the rows."""

import logging
from contextlib import suppress
from datetime import UTC, datetime, timedelta

from django.db import transaction
from django.db.models import Max, ProtectedError, Q, RestrictedError
from django.utils import timezone

from overbae.core.errors import INTERRUPTIONS, DatasetError
from overbae.jobs import enqueue, until
from overbae.models import Cell, Dataset, DatasetPipeline, DatasetPipelineBinding, Project
from overbae.services.datasets import events, frames, live_traces, measure, store, workbench

logger = logging.getLogger(__name__)
# How long one look reads new traces, in a job and while a caller waits. The rest is left to the
# next look.
READ_SECONDS = 240
CALLER_SECONDS = 25
# A version that new traces made, and that nothing used, stays this long beside a newer one.
UNUSED_FOR = timedelta(hours=1)


def binding_record(binding):
    return {
        "id": str(binding.pk),
        "dataset": str(binding.dataset_id),
        "pipeline": str(binding.pipeline_id) if binding.pipeline_id else None,
        "source_dataset": str(binding.source_dataset_id) if binding.source_dataset_id else None,
        "trace_source": binding.trace_source,
        "taken_until": datetime.fromtimestamp(binding.taken_until / 1000, UTC).isoformat()
        if binding.taken_until
        else None,
        "parameters": binding.parameters,
        "trigger": binding.trigger,
        "interval_seconds": binding.interval_seconds,
        "enabled": binding.enabled,
        "version": binding.version,
        "checkpoint": binding.checkpoint,
        "max_runs": binding.max_runs,
        "runs_started": binding.runs_started,
        "max_source_rows": binding.max_source_rows,
        "error": binding.error,
        "last_checked_at": binding.last_checked_at.isoformat() if binding.last_checked_at else None,
        "next_check_at": binding.next_check_at.isoformat() if binding.next_check_at else None,
        "execution_semantics": "active_version"
        if binding.source_dataset_id
        else "new_traces_appended",
        "revision_adoption": "explicit_rebuild",
    }


def save(
    project,
    user,
    *,
    dataset,
    request_key,
    pipeline=None,
    source_dataset=None,
    trace_source=None,
    parameters=None,
    trigger="manual",
    interval_seconds=60,
    max_runs=1000,
    max_source_rows=1000000,
    binding=None,
    expected_version=None,
):
    if pipeline is None and (source_dataset or trace_source or parameters):
        raise DatasetError(
            "Without a pipeline, a dataset takes the new traces of its own selection. Give no "
            "source and no parameters.",
            code="binding_source",
        )
    if pipeline and bool(source_dataset) == bool(trace_source):
        raise DatasetError("Choose a source dataset or a trace selection.", code="binding_source")
    if str(dataset) == str(source_dataset):
        raise DatasetError(
            "Source and destination must differ to prevent feedback loops.", code="binding_source"
        )
    if (
        trigger not in {"manual", "scheduled", "ingestion"}
        or not 10 <= interval_seconds <= 86400
        or not 1 <= max_runs <= 100000
        or not 1 <= max_source_rows <= 10000000
    ):
        raise DatasetError(
            "Use supported triggers and bounded intervals, runs and source rows.",
            code="binding_limits",
        )
    target = Dataset.objects.filter(project=project, pk=dataset).first()
    source = (
        Dataset.objects.filter(project=project, pk=source_dataset).first()
        if source_dataset
        else None
    )
    recipe = DatasetPipeline.objects.filter(project=project, pk=pipeline).first()
    if target is None or (pipeline and recipe is None) or (source_dataset and source is None):
        raise DatasetError("Binding references must belong to this project.", code="binding_source")
    if recipe:
        workbench.require_package(recipe)
    elif (trace_source := live_traces.own_selection(target)) is None:
        raise DatasetError(
            "Only a dataset made from filters or a search, without a limit or a split, takes "
            "new traces without a pipeline.",
            code="binding_source",
        )
    if trace_source:
        trace_source = live_traces.follow(trace_source).spec()
    specification = {
        "dataset": str(dataset),
        "pipeline": str(pipeline or ""),
        "source_dataset": str(source_dataset or ""),
        "trace_source": trace_source or {},
        "parameters": parameters or {},
        "trigger": trigger,
        "interval_seconds": interval_seconds,
        "max_runs": max_runs,
        "max_source_rows": max_source_rows,
    }
    fingerprint = workbench.digest(specification)
    with transaction.atomic():
        Project.objects.lock(project.pk)
        current = (
            DatasetPipelineBinding.objects.select_for_update(of=("self",))
            .select_related("pipeline")
            .filter(project=project, pk=binding)
            .first()
            if binding
            else None
        )
        if current and current.request_key == request_key and current.fingerprint == fingerprint:
            return current
        if binding and (current is None or current.version != expected_version):
            raise DatasetError(
                "The binding changed. Inspect it before revising.", code="binding_conflict"
            )
        if current and current.runs.filter(state__in=["queued", "running"]).exists():
            raise DatasetError(
                "Finish or cancel the binding's current run before revising.", code="busy"
            )
        existing = DatasetPipelineBinding.objects.filter(
            project=project, request_key=request_key
        ).first()
        if existing and not current:
            if existing.fingerprint != fingerprint:
                raise DatasetError("This request key identifies another binding.", code="conflict")
            return existing
        if existing and current and existing.pk != current.pk:
            raise DatasetError("This request key identifies another binding.", code="conflict")
        if source:
            visited, pending = {str(target.pk)}, [str(source.pk)]
            while pending:
                identity = pending.pop()
                if identity == str(target.pk):
                    raise DatasetError(
                        "This binding would create a dataset feedback loop.", code="binding_source"
                    )
                if identity in visited:
                    continue
                visited.add(identity)
                pending.extend(
                    str(value)
                    for value in DatasetPipelineBinding.objects.filter(
                        project=project, dataset_id=identity, source_dataset__isnull=False
                    )
                    .exclude(pk=binding)
                    .values_list("source_dataset_id", flat=True)
                )
        result = current or DatasetPipelineBinding(project=project, created_by=user)
        if (result.dataset_id, result.trace_source) != (target.pk, specification["trace_source"]):
            landed = trace_source and live_traces.own_selection(target) == trace_source
            has_rows = landed and target.source is not None
            result.taken_until = live_traces.landed_until(target) if has_rows else 0
        for key, value in specification.items():
            if key not in {"dataset", "pipeline", "source_dataset"}:
                setattr(result, key, value)
        result.dataset, result.pipeline, result.source_dataset = target, recipe, source
        result.request_key, result.fingerprint = request_key, fingerprint
        if current:
            result.version += 1
        result.enabled, result.checkpoint, result.next_check_at = False, "", None
        result.error = ""
        result.save()
        return result


def set_state(project, *, binding, expected_version, enabled):
    from overbae.tasks.datasets import follow_binding  # The task runs this service.

    with transaction.atomic():
        current = (
            DatasetPipelineBinding.objects.select_for_update(of=("self",))
            .select_related("pipeline")
            .filter(project=project, pk=binding)
            .first()
        )
        if current is None:
            raise DatasetError("Binding not found in this project.", code="binding_not_found")
        if current.version != expected_version:
            raise DatasetError(
                "The binding changed. Inspect it before changing state.", code="binding_conflict"
            )
        if enabled and current.pipeline_id:
            workbench.require_package(current.pipeline)
        current.enabled, current.next_check_at = enabled, timezone.now() if enabled else None
        current.version += 1
        current.save(update_fields=["enabled", "next_check_at", "version", "updated_at"])
        if enabled:
            enqueue(follow_binding, current.pk)
        return current


def _hold(project, binding_id, *, manual) -> DatasetPipelineBinding | None:
    """The binding and its dataset, locked in this order; None while either is at work."""
    binding = (
        DatasetPipelineBinding.objects.select_for_update(of=("self",))
        .select_related("project", "pipeline", "source_dataset", "created_by")
        .filter(project=project, pk=binding_id)
        .first()
    )
    if binding is None:
        raise DatasetError("Binding not found in this project.", code="binding_not_found")
    if (not manual and not binding.enabled) or binding.runs.filter(
        state__in=["queued", "running"]
    ).exists():
        return None
    if binding.runs_started >= binding.max_runs:
        raise DatasetError("The binding reached its authorized run limit.", code="binding_limit")
    if binding.pipeline_id:
        workbench.require_package(binding.pipeline)
    binding.dataset = Dataset.objects.select_for_update().get(pk=binding.dataset_id)
    idle = binding.dataset.state in {Dataset.State.IDLE, Dataset.State.ERROR}
    return binding if idle else None


def advance(project, binding_id, *, manual=False):
    """Bring the binding's dataset up to date. Returns the run of its pipeline, or the version
    that new traces gave a dataset without one; None when there is nothing to do."""
    with transaction.atomic():
        binding = _hold(project, binding_id, manual=manual)
        if binding is None:
            return None
        binding.last_checked_at = now = timezone.now()
        binding.next_check_at = now + timedelta(seconds=binding.interval_seconds)
        binding.save(update_fields=["last_checked_at", "next_check_at"])
        if binding.source_dataset_id:
            return _run(binding, _active_source(binding))
        base = _base(binding)
    # Reading takes minutes, so it holds no lock, and what it was based on is compared after it.
    with frames.staging(binding.dataset_id) as directory:
        took = live_traces.take(
            binding.project_id,
            live_traces.follow(binding.trace_source),
            frames.of(base) if base else store.Frame(()),
            binding.taken_until,
            directory,
            most=binding.max_source_rows,
            seconds=CALLER_SECONDS if manual else READ_SECONDS,
        )
        fields = None
        if took.added or took.removed:
            fields = measure.describe_frame(binding.dataset, took.frame)
        with transaction.atomic():
            held = _hold(project, binding_id, manual=manual)
            if held is None or _basis(held) != _basis(binding) or _base(held) != base:
                return None
            held.taken_until = took.until
            if took.behind:
                held.next_check_at = now
            held.save(update_fields=["taken_until", "next_check_at", "updated_at"])
            if fields:
                base = _publish(held, took, fields)
            if held.pipeline_id:
                return _run(held, base) if base else None
            return base if fields else None


def _basis(binding):
    dataset = binding.dataset
    return binding.version, binding.taken_until, dataset.intent, dataset.capability_id


def _active_source(binding) -> Cell:
    source = binding.source_dataset.active_cell
    if source is None or source.state != Cell.State.OK:
        raise DatasetError("The source has no readable active version.", code="binding_source")
    if source.rows > binding.max_source_rows:
        raise DatasetError(
            "The source exceeds the binding's row limit; no rows were dropped.",
            code="binding_limit",
        )
    return source


def _base(binding) -> Cell | None:
    """The version that new traces are added to: the last one they made, or the one that the
    dataset's own selection landed."""
    dataset = binding.dataset
    base = _taken(binding).filter(review__selection=binding.trace_source).last()
    if base is None and live_traces.own_selection(dataset) == binding.trace_source:
        base = dataset.source
    if binding.pipeline_id is None and dataset.active_cell != base:
        raise DatasetError(
            "The dataset's active version was not made by adding traces, so new ones do not "
            "belong in it. Bind the traces to the pipeline that prepared it.",
            code="binding_source",
        )
    return base


def _taken(binding):
    made = binding.dataset.cells.filter(state=Cell.State.OK, review__kind="source_snapshot")
    return made.filter(review__binding=str(binding.pk)).order_by("position")


def _publish(binding, took, fields) -> Cell:
    """The traces as a version of the dataset: its active one when no pipeline reads them."""
    dataset, now = binding.dataset, timezone.now()
    cell = Cell.objects.create(
        dataset=dataset,
        position=(dataset.cells.aggregate(n=Max("position"))["n"] or 0) + 1,
        title="Trace snapshot",
        note=str(took),
        created_by=binding.created_by,
        published_at=now,
        review={
            "kind": "source_snapshot",
            "binding": str(binding.pk),
            "selection": binding.trace_source,
            "added_rows": took.added,
            "removed_rows": took.removed,
            "unread_traces": took.unread,
        },
        **fields,
    )
    frames.save(cell, took.frame)
    if binding.pipeline_id is None:
        Dataset.objects.filter(pk=dataset.pk).update(active=cell, error="", updated_at=now)
        # The versions before this one have had a newer one beside them for long enough.
        past = _taken(binding).filter(created_at__lt=now - UNUSED_FOR).last()
        if past:
            for old in _taken(binding).filter(used_at=None, position__lt=past.position):
                # Whatever refers to a version protects it.
                with suppress(ProtectedError, RestrictedError), transaction.atomic():
                    old.delete()
        transaction.on_commit(lambda: events.publish(dataset.pk, {"type": "dataset_changed"}))
    return cell


def _run(binding, source):
    """The run of the binding's pipeline on ``source``; None when the last one published it."""
    checkpoint = source.fingerprint
    if checkpoint == binding.checkpoint:
        return None
    request_key = f"binding:{binding.pk}:{binding.version}:{checkpoint[:32]}"
    previous = binding.runs.filter(request_key=request_key).first()
    if previous:
        if previous.state in {"failed", "cancelled"}:
            raise DatasetError(
                f"Run {previous.pk} {previous.state}. Inspect its receipt, then explicitly "
                "re-enable or revise the binding to authorize another attempt.",
                code="binding_run_failed",
            )
        return previous
    run = workbench.submit(
        binding.dataset,
        binding.created_by,
        pipeline=binding.pipeline_id,
        source_cell=source.pk,
        source_fingerprint=source.fingerprint,
        request_key=request_key,
        parameters=binding.parameters,
        binding=binding,
        binding_checkpoint=checkpoint,
    )
    binding.runs_started += 1
    binding.save(update_fields=["runs_started", "updated_at"])
    return run


def follow(binding_id) -> float | None:
    """Start the binding's next run when it is due. Returns the seconds until then."""
    now = timezone.now()
    due = DatasetPipelineBinding.objects.filter(pk=binding_id, enabled=True).exclude(
        trigger="manual"
    )
    binding = (
        due.filter(Q(next_check_at__isnull=True) | Q(next_check_at__lte=now))
        .select_related("project")
        .first()
    )
    if binding is not None:
        try:
            advance(binding.project, binding.pk)
        except DatasetError as exc:
            if exc.code == "collector_unavailable":
                # The job's next look is saved already.
                raise
            DatasetPipelineBinding.objects.filter(pk=binding.pk, version=binding.version).update(
                error=exc.detail, enabled=False
            )
        except INTERRUPTIONS:
            raise
        except Exception:
            logger.exception("Pipeline binding %s could not advance", binding.pk)
            DatasetPipelineBinding.objects.filter(pk=binding.pk, version=binding.version).update(
                error="Source inspection failed. Inspect the source and re-enable the binding.",
                enabled=False,
            )
    binding = due.first()
    # A binding whose last run still works stays due: it is looked at again in 30 seconds.
    return binding and max(until(binding.next_check_at), 30)
