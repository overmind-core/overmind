"""An evaluation run's lifecycle: create, launch, generate, score, aggregate, finish."""

from __future__ import annotations

import json
import logging
import uuid
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal
from itertools import batched
from statistics import mean
from typing import Any

from celery import current_app
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from overbae.core import async_loop, telemetry
from overbae.core.model_registry import default_judge_model
from overbae.innermind import classes, comparison, dataset, deterministic, evals, generation
from overbae.innermind.metrics import FAIL_BELOW
from overbae.models import EvalMatrix, EvalRun, EvalRunRow, EvalSet, FinetuningJob
from overbae.services import research_wakes
from overbae.services.activity import update_task
from overbae.services.agents import tasks as agent_tasks
from overbae.services.datasets import heartbeat
from overbae.services.datasets import rows as row_store
from overbae.services.datasets.alignment import system_prompt
from overbae.services.datasets.sampling import select_rows

logger = logging.getLogger(__name__)

ROW_BATCH = 500
# A running run whose rows have not moved for this long is failed.
STALL = timedelta(minutes=30)
# A scorer beats while its process lives; a silent one is replaced, and the new
# scorer skips the scores already saved.
SCORER_STALE = timedelta(seconds=heartbeat.STALE_SECONDS)
SCORING_ATTEMPTS = 3
# A pending run whose start message was lost is sent again, then failed.
PENDING_RESEND = timedelta(minutes=10)
PENDING_LIMIT = timedelta(minutes=60)


class RunError(ValueError):
    pass


def freeze_matrix(*, eval_set: EvalSet | None = None, capability=None, project=None) -> list[dict]:
    """The set's enabled rows, else the enabled rows that apply to the capability."""
    if eval_set is not None:
        return eval_set.matrix_snapshot()
    project = project or (capability.project if capability is not None else None)
    if project is None:
        return []
    rows = EvalMatrix.objects.filter(project=project, enabled=True)
    rows = rows.filter(Q(capability__isnull=True) | Q(capability=capability))
    return [row.snapshot() for row in rows.order_by("name")]


def _check_scripts(matrix):
    for criterion in matrix:
        if criterion["type"] == EvalMatrix.Type.DETERMINISTIC and (
            error := deterministic.audit(criterion["source"])
        ):
            raise RunError(f"{criterion['name']}: {error}")


def create_run(
    *, cell, mode: str, matrix: list[dict], judges: dict | None = None, **fields: Any
) -> EvalRun:
    if cell is None:
        raise RunError("A run needs a pinned dataset version.")
    if not matrix:
        raise RunError("A run needs at least one enabled eval matrix row.")
    _check_scripts(matrix)
    if mode == EvalRun.Mode.GENERATE:
        from overbae.services.datasets.contract import evaluation_generation_error

        if reason := evaluation_generation_error(cell.intent_report):
            raise RunError(reason)
    if mode == EvalRun.Mode.GENERATE and not (fields.get("model_ref") or fields.get("model_name")):
        raise RunError("A generate run needs a model.")
    fields.setdefault("dataset", cell.dataset)
    params = dict(fields.pop("params", None) or {})
    capability = fields["dataset"].capability if fields["dataset"] else None
    fields["judge_context"] = {
        **(judges or evals.judges(fields.get("judge_model", ""))),
        "intent": capability.description if capability else "",
    }
    if params.get("grading_reference") == "criteria_only":
        fields["judge_context"]["rubric_model"] = fields.get("judge_model") or default_judge_model()
    if mode == EvalRun.Mode.GENERATE and "system_prompt" not in params and capability:
        params["system_prompt"] = system_prompt(capability)
    run = EvalRun(cell=cell, mode=mode, matrix=matrix, params=params, **fields)
    if cell is not None and (run.max_items or 0 < run.sampling < 1):
        run.selected_indices = [r.index for r in selected_rows(run)]
    run.save()
    return run


def repair_row(original, row_index, *, regenerate, request_key, user, matrix):
    """The caller holds the source run lock. Never reseed the original predictions."""
    mode = EvalRun.Mode.GENERATE if regenerate else EvalRun.Mode.PROVIDED
    _check_scripts(matrix)
    repair = EvalRun.objects.create(
        project=original.project,
        cell=original.cell,
        dataset=original.dataset,
        mode=mode,
        matrix=matrix,
        eval_set=original.eval_set,
        judge_model=original.judge_model,
        judge_context=original.judge_context,
        model_ref=original.model_ref,
        model_name=original.model_name,
        params=original.params,
        triggered_by=user,
        repair_source=original,
        repair_row=row_index,
        name=f"Repair row {row_index} · {original.name}"[:255],
        request_key=request_key,
    )
    if not regenerate:
        retained = original.rows.get(row_index=row_index)
        provide_outputs(repair, {row_index: (retained.output, retained.source_trace_id)})
    launch(repair)
    return repair


def launch(run: EvalRun) -> None:
    # tasks.innermind imports this module.
    from overbae.tasks.innermind import run_eval_run  # noqa: PLC0415

    def enqueue() -> None:
        try:
            result = run_eval_run.delay(eval_run_id=str(run.pk))
        except Exception:
            logger.exception("Queueing run %s failed", run.pk)
            fail(run.pk, "Could not queue the run. Re-launch it.")
            return
        EvalRun.objects.filter(pk=run.pk).update(celery_task_id=result.id)

    # The worker must see the committed row, or it exits "not found" and orphans the run.
    transaction.on_commit(enqueue)


def relaunch(run: EvalRun) -> bool:
    """Re-runs a terminal run from its frozen inputs."""
    _check_scripts(run.matrix)
    with transaction.atomic():
        run = EvalRun.objects.select_for_update().get(pk=run.pk)
        if run.repair_source_id or run.repairs.exists():
            raise RunError("This run is pinned by an evaluation repair.")
        if not EvalRun.objects.filter(pk=run.pk, status__in=EvalRun.TERMINAL).update(
            status=EvalRun.Status.PENDING,
            summary={},
            error="",
            completed_at=None,
            scoring_task_id="",
            scoring_started_at=None,
            scoring_attempts=0,
            updated_at=timezone.now(),
        ):
            return False
        launch(run)
    return True


def selected_rows(run: EvalRun) -> list[row_store.DatasetRow]:
    if run.repair_source_id:
        return list(row_store.rows(run.cell, [run.repair_row]))
    if run.selected_indices is not None:
        return row_store.rows(run.cell, run.selected_indices)
    fraction = run.sampling if 0 < run.sampling <= 1 else 1.0
    return select_rows(run.cell, limit=run.max_items or None, fraction=fraction)


def seed_rows(run: EvalRun) -> int:
    """Creates the run's rows: recorded outputs are done at once, generated ones wait
    for admission, and provided ones already exist."""
    if run.mode == EvalRun.Mode.PROVIDED:
        provided = set(run.rows.values_list("row_index", flat=True))
        EvalRunRow.objects.bulk_create(
            [
                EvalRunRow(
                    run=run,
                    row_index=row.index,
                    source_trace_id=row.source_trace_id,
                    degraded=True,
                    degraded_reason="no_output: the caller provided no output",
                    state=EvalRunRow.State.DONE,
                    finished_at=timezone.now(),
                )
                for row in selected_rows(run)
                if row.index not in provided
            ],
            batch_size=ROW_BATCH,
        )
        return run.rows.count()
    run.rows.all().delete()
    run.scores.all().delete()
    now = timezone.now()
    created = 0
    for chunk in batched(selected_rows(run), ROW_BATCH, strict=False):
        rows = []
        for row in chunk:
            entry = EvalRunRow(run=run, row_index=row.index, source_trace_id=row.source_trace_id)
            if run.mode == EvalRun.Mode.RECORDED:
                entry.output = generation.prepared(row).recorded_output()
                entry.state = EvalRunRow.State.DONE
                entry.finished_at = now
                if entry.output in (None, "", []):
                    entry.degraded = True
                    entry.degraded_reason = "no_output: the row has no recorded output"
            rows.append(entry)
        EvalRunRow.objects.bulk_create(rows)
        created += len(rows)
    return created


def start(run_id) -> str:
    """Claims a pending run and seeds its rows. Returns ``"generate"`` when rows wait
    for generation, ``"score"`` when the run is ready to score, or ``""`` when skipped."""
    try:
        # Admission must never observe a running run with an incomplete row inventory.
        with transaction.atomic():
            if not EvalRun.objects.filter(pk=run_id, status=EvalRun.Status.PENDING).update(
                status=EvalRun.Status.RUNNING, error="", updated_at=timezone.now()
            ):
                return ""
            run = EvalRun.objects.select_related("cell", "model_ref").get(pk=run_id)
            generation.ensure_run_active(run.pk)
            row_store.verify(run.cell)
            if not seed_rows(run):
                raise RunError("Nothing to score: the dataset version has no rows.")
    except (RunError, row_store.RowStoreError, OSError, generation.GenerationStoppedError) as exc:
        fail(run_id, str(exc))
        return ""
    if run.mode == EvalRun.Mode.GENERATE:
        generation.warm(run)
        return "generate"
    return "score"


def hand_to_scoring(run_id) -> str:
    """Stamps the run's one scoring token, so a duplicate hand-off cannot score twice;
    blank when the run was already handed off."""
    task_id = str(uuid.uuid4())
    if not EvalRun.objects.filter(pk=run_id, scoring_task_id="").update(scoring_task_id=task_id):
        return ""
    return task_id


def score(run_id, task_id) -> bool:
    if not generation.begin_scoring(run_id, task_id):
        return False
    run = EvalRun.objects.select_related("dataset", "cell", "model_ref").get(pk=run_id)

    held = Q(scoring_task_id=task_id)
    beat = heartbeat.start(
        lambda: EvalRun.objects.filter(held, pk=run_id).update(updated_at=timezone.now()),
        owner=f"scoring {run_id}",
    )
    try:
        async_loop.run(dataset.score_rows(run, task_id))
        # Aggregation runs under the heartbeat too.
        finish(run, where=held)
    except dataset.ScoringLostError:
        return False
    except Exception as exc:
        logger.exception("Scoring run %s failed", run_id)
        fail(run_id, f"scoring failed: {exc}", where=held)
        return False
    finally:
        beat.set()
    return True


def aggregate(run: EvalRun) -> dict:
    rows = list(run.rows.values("row_index", "error", "score_error", "degraded"))
    scores = comparison.scores_by_row(run).values()
    by_metric: dict[str, list[dict]] = defaultdict(list)
    for row_score in scores:
        for name, metric in row_score.metrics.items():
            by_metric[name].append(metric)
    metrics = {}
    for name, results in sorted(by_metric.items()):
        scored = [m["score"] for m in results if m.get("score") is not None]
        metrics[name] = {
            "type": results[0].get("type", ""),
            "mean": mean(scored) if scored else None,
            "n": len(scored),
            "failed": sum(value < FAIL_BELOW for value in scored),
            "errors": sum(bool(m.get("error")) for m in results),
        }
    row_scores = [s.score for s in scores if s.score is not None]
    errored = sum(bool(row["error"] or row["score_error"]) for row in rows)
    degraded = sum(row["degraded"] for row in rows)
    return {
        "score": mean(row_scores) if row_scores else None,
        "metrics": metrics,
        "rows": len(rows),
        "scored": len(row_scores),
        "errored": errored,
        "degraded": degraded,
        "trust": {
            "trusted": errored == 0 and degraded == 0 and bool(row_scores),
            "errored": errored,
            "degraded": degraded,
        },
    }


@transaction.atomic
def finish(run: EvalRun, *, where: Q = Q()) -> None:
    """Completes the run, then wires its consumers explicitly on fresh rows: the
    status flip is a queryset update, so no model signal fires. ``where`` must still
    hold when the status flips."""
    generation.ensure_run_active(run.pk)
    summary = aggregate(run)
    if found := classes.class_metrics(run):
        summary["class_metrics"] = found
    if (
        not EvalRun.objects.filter(where, pk=run.pk)
        .exclude(status__in=EvalRun.TERMINAL)
        .update(
            status=EvalRun.Status.COMPLETED,
            summary=summary,
            completed_at=timezone.now(),
            updated_at=timezone.now(),
        )
    ):
        return
    on_terminal(EvalRun.objects.get(pk=run.pk))


def on_terminal(run: EvalRun) -> None:
    agent_tasks.wake_for_request(run)
    research_wakes.evaluation_finished(run)
    update_task(run.project_id, "eval_run", run.pk, run.status)
    # finetuning_eval imports this module to create its runs.
    from overbae.services.finetuning_eval import sync_eval_scores  # noqa: PLC0415

    if run.status == EvalRun.Status.COMPLETED:
        comparison.baseline_comparison(run)
    for job in FinetuningJob.objects.filter(job_evals__eval_run_id=run.pk).distinct():
        sync_eval_scores(job)


def fail(run_id, reason: str, *, where: Q = Q()) -> bool:
    """``where`` must still hold when the status flips."""
    now = timezone.now()
    if (
        not EvalRun.objects.filter(where, pk=run_id)
        .exclude(status__in=EvalRun.TERMINAL)
        .update(status=EvalRun.Status.FAILED, error=reason, completed_at=now, updated_at=now)
    ):
        return False
    run = EvalRun.objects.get(pk=run_id)
    revoke(run)
    on_terminal(run)
    return True


def revoke(run: EvalRun) -> int:
    """Under prefork ``terminate`` kills a running generation; queued ones never start."""
    task_ids = [run.celery_task_id] if run.celery_task_id else []
    task_ids += list(
        run.rows.filter(state__in=generation.IN_FLIGHT)
        .exclude(task_id="")
        .values_list("task_id", flat=True)
    )
    run.rows.filter(state__in=generation.UNFINISHED).update(
        state=EvalRunRow.State.CANCELLED, finished_at=timezone.now()
    )
    if task_ids:
        current_app.control.revoke(task_ids, terminate=True, signal="SIGTERM")
    return len(task_ids)


def cancel(run: EvalRun) -> int:
    now = timezone.now()
    if (
        not EvalRun.objects.filter(pk=run.pk)
        .exclude(status__in=EvalRun.TERMINAL)
        .update(status=EvalRun.Status.CANCELLED, completed_at=now, updated_at=now)
    ):
        return 0
    run.refresh_from_db()
    revoked = revoke(run)
    on_terminal(run)
    return revoked


def row_scores(run: EvalRun) -> dict[int, float | None]:
    return {
        int(source_id.rsplit(":", 1)[1]): row_score.score
        for source_id, row_score in comparison.scores_by_row(run).items()
    }


def _reaped(run_id, reason: str, **kwargs) -> bool:
    failed = fail(run_id, reason, **kwargs)
    if failed:
        telemetry.report_failure("Evaluation run reaped", eval_run_id=run_id, reason=reason)
    return failed


def reap_stalled() -> int:
    now = timezone.now()
    reaped = 0
    running = EvalRun.objects.filter(status=EvalRun.Status.RUNNING)
    silent = Q(updated_at__lt=now - SCORER_STALE)
    for run_id, token, started, attempts, updated in (
        running.exclude(scoring_task_id="")
        .filter(silent)
        .values_list(
            "pk", "scoring_task_id", "scoring_started_at", "scoring_attempts", "updated_at"
        )
    ):
        if started is None and updated >= now - STALL:
            continue  # The hand-off may still wait in the queue.
        # A scorer that beat again since the read keeps its run.
        still = silent & Q(scoring_task_id=token)
        if started is not None and attempts >= SCORING_ATTEMPTS:
            reaped += _reaped(run_id, f"scoring stopped {attempts} times", where=still)
            continue
        # The dispatcher hands the run to a new scorer; the old token can no longer save.
        running.filter(still, pk=run_id).update(
            scoring_task_id="", scoring_started_at=None, updated_at=now
        )
    for run_id in running.filter(scoring_task_id="", updated_at__lt=now - STALL).values_list(
        "pk", flat=True
    ):
        if generation.wait_is_healthy(run_id):
            continue
        reaped += _reaped(
            run_id, f"evaluation stalled for over {int(STALL.total_seconds() // 60)} minutes"
        )
    # tasks.innermind imports this module.
    from overbae.tasks.innermind import run_eval_run  # noqa: PLC0415

    for run_id, updated in EvalRun.objects.filter(
        status=EvalRun.Status.PENDING, updated_at__lt=now - PENDING_RESEND
    ).values_list("pk", "updated_at"):
        if updated < now - PENDING_LIMIT:
            never_started = Q(status=EvalRun.Status.PENDING, updated_at__lt=now - PENDING_LIMIT)
            reaped += _reaped(run_id, "The run never started. Re-launch it.", where=never_started)
            continue
        # start() claims the run once, so a duplicate start does nothing.
        result = run_eval_run.delay(eval_run_id=str(run_id))
        EvalRun.objects.filter(pk=run_id, status=EvalRun.Status.PENDING).update(
            celery_task_id=result.id
        )
    return reaped


def prediction_identity(output: Any) -> Any:
    # jsonb normalizes exponents; tagged numbers preserve boolean/number distinctions.
    def number(value: str) -> tuple[str, Decimal]:
        return "number", Decimal(value)

    try:
        encoded = json.dumps(output, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise RunError("Predictions must be finite JSON values.") from exc
    return json.loads(encoded, parse_float=number, parse_int=number)


@transaction.atomic
def provide_outputs(run: EvalRun, outputs: dict[int, tuple[Any, str]]) -> None:
    """Posts a ``provided`` run's outputs, ``{row_index: (output, source_trace_id)}``.
    A missing output stays visible as a degraded row."""
    run = EvalRun.objects.select_for_update(of=("self",)).select_related("cell").get(pk=run.pk)
    if run.mode != EvalRun.Mode.PROVIDED:
        raise RunError("Only a provided-output run accepts retained predictions.")
    if run.cell_id is None:
        raise RunError("A supplied prediction requires a pinned dataset version.")
    if any(type(index) is not int for index in outputs):
        raise RunError("Prediction identities must be integer source row indices.")
    selected = {row.index for row in selected_rows(run)}
    if outputs.keys() - selected:
        raise RunError("Predictions must identify rows in the run's selected input set.")
    existing = {row.row_index: row for row in run.rows.filter(row_index__in=outputs)}
    for index, (output, trace_id) in outputs.items():
        previous = existing.get(index)
        identity = prediction_identity(output)
        if previous and (
            prediction_identity(previous.output) != identity
            or previous.source_trace_id != (trace_id or "")
        ):
            raise RunError("A retained prediction and its trace identity cannot change.")
    additions = outputs.keys() - existing.keys()
    if additions and run.status != EvalRun.Status.PENDING:
        raise RunError("Prediction coverage is frozen when scoring starts.")
    now = timezone.now()
    EvalRunRow.objects.bulk_create(
        [
            EvalRunRow(
                run=run,
                row_index=index,
                source_trace_id=trace_id or "",
                output=output,
                degraded=output is None,
                degraded_reason="no_output: the caller provided no output"
                if output is None
                else "",
                state=EvalRunRow.State.DONE,
                finished_at=now,
            )
            for index, (output, trace_id) in sorted(outputs.items())
            if index in additions
        ],
        batch_size=ROW_BATCH,
    )
