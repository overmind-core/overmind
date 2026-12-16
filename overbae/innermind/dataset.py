"""Scores a run's dataset rows: each row and its output become one unsaved root span,
graded by the run's frozen matrix like a live trace."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from asgiref.sync import sync_to_async
from django.db import transaction

from overbae.core import execution_guard
from overbae.core.decisions import DecisionError
from overbae.innermind import generation
from overbae.innermind.span_processor import SpanProcessor
from overbae.models import EvalMatrix, EvalRun, EvalRunRow, EvalScore, Span
from overbae.services import model_meter
from overbae.services.datasets import rows as row_store

MAX_CONCURRENT_ROWS = 64
ROW_ATTEMPTS = 3
RETRY_SECONDS = 5


def as_attribute(value: Any) -> str:
    """Ingested spans carry OTLP-flattened strings; rows match them so readers and checks agree."""
    if value is None or isinstance(value, str):
        return value or ""
    return json.dumps(value, ensure_ascii=False, default=str)


class DatasetRowProcessor(SpanProcessor):
    span_name = "dataset_row"

    def __init__(self, run: EvalRun):
        super().__init__(run.project_id, run.judge_context)
        self.run = run
        self.reference_mode = run.repair_source.mode if run.repair_source_id else run.mode
        self.capability_id = run.dataset.capability_id if run.dataset_id else None

    def applies(self, row: EvalMatrix, span: Span) -> bool:
        """A dataset row is the capability's answer, so it takes every answer-level matrix
        row; a ``span_name`` names where that answer is produced live, which no dataset row
        is called."""
        return row.span_type in ("", span.span_type)

    def process(self, row: row_store.DatasetRow, run_row: EvalRunRow) -> Span:
        row = generation.prepared(row)
        seed = generation.row_seed(row)
        attributes = {
            "input": as_attribute(seed.messages or row.input),
            "output": as_attribute(run_row.output),
        }
        if (self.run.params or {}).get("grading_reference") != "criteria_only":
            attributes["expected"] = as_attribute(generation.reference_of(row, self.reference_mode))
        if isinstance(row.input, dict) and isinstance(row.input.get("tools"), list):
            attributes["overmind.declared_tools"] = as_attribute(row.input["tools"])
        span_id = f"{run_row.row_index:016x}"
        return Span(
            span_id=span_id,
            trace_id=f"{self.run.pk.hex[:16]}{span_id}",
            project_id=self.run.project_id,
            capability_id=self.capability_id,
            span_type=Span.SpanType.LLM_CALL,
            name=self.span_name,
            attributes={k: v for k, v in attributes.items() if v},
            eval_attributes={},
        )


def scoreable(run: EvalRun) -> list[tuple[row_store.DatasetRow, EvalRunRow]]:
    """Rows a previous scorer already saved are skipped; rows it failed to score are not."""
    scored = set(run.scores.values_list("source_id", flat=True))
    run_rows = [
        row
        for row in run.rows.filter(error="", degraded=False).exclude(output=None)
        if f"{run.cell_id}:{row.row_index}" not in scored
    ]
    if not run_rows:
        return []
    dataset_rows = {
        row.index: row for row in row_store.rows(run.cell, [r.row_index for r in run_rows])
    }
    return [(dataset_rows[r.row_index], r) for r in run_rows if r.row_index in dataset_rows]


class ScoringLostError(execution_guard.ExecutionStoppedError):
    pass


@transaction.atomic
def _hold(run_id, task_id) -> None:
    """Writes go through only while this scorer holds the run; the caller is atomic."""
    try:
        generation.ensure_run_active(run_id)
    except generation.GenerationStoppedError as error:
        raise ScoringLostError("scoring authority ended") from error
    held = (
        EvalRun.objects.select_for_update()
        .filter(pk=run_id, scoring_task_id=task_id)
        .exclude(status__in=EvalRun.TERMINAL)
    )
    if held.values_list("pk", flat=True).first() is None:
        raise ScoringLostError("scoring was handed to another worker")


@transaction.atomic
def _save(score: EvalScore, run_row: EvalRunRow, task_id: str) -> None:
    """Each score is saved as soon as it exists."""
    _hold(score.run_id, task_id)
    score.save()
    EvalRunRow.objects.filter(pk=run_row.pk).exclude(score_error="").update(score_error="")


@transaction.atomic
def _row_failed(run_row: EvalRunRow, task_id: str, error: str) -> None:
    _hold(run_row.run_id, task_id)
    EvalRunRow.objects.filter(pk=run_row.pk).update(score_error=error)


async def score_rows(run: EvalRun, task_id: str) -> int:
    """Saves one EvalScore per scoreable row and returns how many were written. The
    run must arrive with ``dataset`` and ``cell`` loaded."""
    pairs = await sync_to_async(scoreable)(run)
    if run.repair_source_id:
        await sync_to_async(getattr)(run, "repair_source")
    processor = DatasetRowProcessor(run)
    matrix = [EvalMatrix.from_snapshot(data) for data in run.matrix]
    fallback = run.judge_context["intent"]
    slots = asyncio.Semaphore(MAX_CONCURRENT_ROWS)

    async def score(row: row_store.DatasetRow, run_row: EvalRunRow) -> EvalScore | None:
        span = processor.process(row, run_row)
        for attempt in range(ROW_ATTEMPTS):
            try:
                async with slots:
                    await sync_to_async(generation.ensure_run_active)(run.pk)
                    await processor.evaluate(span, matrix, fallback_intent=fallback)
                break
            except DecisionError as exc:
                if attempt + 1 == ROW_ATTEMPTS:
                    await sync_to_async(_row_failed)(
                        run_row, task_id, f"scoring failed: Jev {exc.reason}"
                    )
                    return None
                await asyncio.sleep(RETRY_SECONDS * 2**attempt)
        saved = EvalScore(
            project_id=run.project_id,
            source_type=EvalScore.SourceType.DATASET_ROW,
            source_id=f"{run.cell_id}:{run_row.row_index}",
            run=run,
            score=span.eval_attributes["score"],
            metrics=span.eval_attributes["metrics"],
        )
        await sync_to_async(_save)(saved, run_row, task_id)
        return saved

    with (
        model_meter.billed(await sync_to_async(generation.run_cause)(run)),
        execution_guard.guarded(lambda: _hold(run.pk, task_id)),
    ):
        results = await asyncio.gather(*(score(row, run_row) for row, run_row in pairs))
    return sum(score is not None for score in results)
