"""Scores a run's dataset rows in the collector, which holds the platform's one scoring engine."""

from __future__ import annotations

import json
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from typing import Any

from django.db import connections, transaction

from overbae.innermind import generation
from overbae.models import EvalRun, EvalRunRow, EvalScore
from overbae.services import model_meter, otel_collector
from overbae.services.datasets import rows as row_store

# Judges are paced in the collector; more rows at once would only wait there.
MAX_CONCURRENT_ROWS = 16
# A job is interrupted between two bytecodes of its thread, so it waits in steps.
WAIT_SECONDS = 1


def as_text(value: Any) -> str:
    """Spans carry OTLP-flattened strings; rows match them so checks and judges agree."""
    if value is None or isinstance(value, str):
        return value or ""
    return json.dumps(value, ensure_ascii=False, default=str)


def criteria(run: EvalRun) -> list[dict[str, Any]]:
    """A dataset row is the capability's answer, so it takes every answer-level matrix row; a
    ``span_name`` names where that answer is produced live, which no dataset row is called."""
    return [
        {
            "name": row["name"],
            "type": row["type"],
            "source": row["source"],
            "options": row.get("options") or [],
        }
        for row in run.matrix
        if row.get("span_type", "") in ("", "llm_call")
    ]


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


class ScoringLostError(Exception):
    pass


def _hold(run_id, task_id) -> None:
    """Writes go through only while this scorer holds the run; the caller is atomic."""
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


def _settle(charges: list[dict[str, Any]]) -> None:
    for charge in charges:
        tokens = {
            key: int(charge[field]) if field in charge else None
            for key, field in (
                ("prompt_tokens", "promptTokens"),
                ("completion_tokens", "completionTokens"),
            )
        }
        model_meter.settle(
            charge.get("generationId"), charge.get("usd"), model=charge.get("model", ""), **tokens
        )


def _metric(criterion: dict[str, Any]) -> dict[str, Any]:
    texts = ("type", "expectation", "verdict", "reason", "error")
    return {**{key: criterion.get(key, "") for key in texts}, "score": criterion.get("score")}


def score_row(
    run: EvalRun,
    matrix: list[dict[str, Any]],
    row: row_store.DatasetRow,
    run_row: EvalRunRow,
    task_id: str,
) -> bool:
    row = generation.prepared(row)
    seed = generation.row_seed(row)
    expected = generation.reference_of(row, run.mode)
    if run.mode == EvalRun.Mode.RECORDED and run_row.output == row.expected_output:
        # The recorded answer is the reference itself, so it cannot be judged against it.
        expected = None
    request = {
        "rowId": f"{run_row.row_index:016x}",
        "intent": run.judge_context["intent"],
        "input": as_text(seed.messages or row.input),
        "output": as_text(run_row.output),
        "expected": as_text(expected),
        "criteria": matrix,
        "decisionModel": run.judge_context["decision_model"],
        "explanationModels": run.judge_context["explanation_models"],
    }
    try:
        result = otel_collector.score_output(run.project_id, request)
    except otel_collector.CollectorError as exc:
        _row_failed(run_row, task_id, f"scoring failed: {exc}")
        return False
    # The database proxy drops a connection that waits this long.
    connections.close_all()
    _settle(result.get("charges", []))
    if error := result.get("error"):
        _row_failed(run_row, task_id, f"scoring failed: Jev {error}")
        return False
    saved = EvalScore(
        project_id=run.project_id,
        source_type=EvalScore.SourceType.DATASET_ROW,
        source_id=f"{run.cell_id}:{run_row.row_index}",
        run=run,
        score=result.get("score"),
        metrics={item["name"]: _metric(item) for item in result.get("criteria", [])},
    )
    _save(saved, run_row, task_id)
    return True


def score_rows(run: EvalRun, task_id: str) -> int:
    """Saves one EvalScore per scoreable row and returns how many were written. The
    run must arrive with ``dataset`` and ``cell`` loaded."""
    matrix = criteria(run)

    def score(pair: tuple[row_store.DatasetRow, EvalRunRow]) -> bool:
        try:
            return score_row(run, matrix, *pair, task_id)
        finally:
            connections.close_all()

    with model_meter.billed(generation.run_cause(run)):
        pool = ThreadPoolExecutor(MAX_CONCURRENT_ROWS, thread_name_prefix="score-row")
        try:
            rows = [pool.submit(model_meter.carried(score), pair) for pair in scoreable(run)]
            pending = set(rows)
            while pending:
                done, pending = wait(pending, WAIT_SECONDS, return_when=FIRST_EXCEPTION)
                for row in done:
                    row.result()
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
    return sum(row.result() for row in rows)
