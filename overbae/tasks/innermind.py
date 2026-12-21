"""Evaluation runs:

follow_eval_run -> dispatch_generation -> generate_row ... -> score_eval_run
"""

from __future__ import annotations

import logging

from django.db import transaction
from django.db.models import Q

from overbae.innermind import generation, runs
from overbae.jobs import DeadlineExceededError, JobAborted, enqueue, task
from overbae.models import EvalRun, EvalRunRow
from overbae.services.datasets import heartbeat

logger = logging.getLogger(__name__)


@task("background", recheck=300, about="EvalRun.project")
def follow_eval_run(eval_run_id):
    """Start a run, then look at it until it ends: a lost scorer is replaced, and a stalled
    run fails."""
    outcome = runs.start(eval_run_id)
    if outcome == "score":
        with transaction.atomic():
            task_id = runs.hand_to_scoring(eval_run_id)
            if task_id:
                enqueue(score_eval_run, eval_run_id, task_id)
    elif not outcome:
        runs.reap_stalled(eval_run_id)
    running = EvalRun.objects.filter(pk=eval_run_id, status=EvalRun.Status.RUNNING)
    if not running.exists():
        return None
    enqueue(dispatch_generation)
    return 60


@task("control", once=True)
def dispatch_generation():
    generation.dispatch(
        lambda row_id, task_id: enqueue(generate_row, row_id, task_id),
        lambda run_id, task_id: enqueue(score_eval_run, run_id, task_id),
    )


# A claimed admission is never replayed: a heartbeat renews the row's lease, and the
# dispatcher retries or records the row once it lapses.
@task("background", deadline=1200, about="EvalRunRow.run__project")
def generate_row(row_id, task_id):
    if not generation.claim(row_id, task_id):
        return
    beat = heartbeat.hold(
        generation.owned(row_id, task_id), owner=f"eval row {row_id}", field="expires_at"
    )
    try:
        row = (
            EvalRunRow.objects.select_related("run__cell", "run__model_ref")
            .filter(pk=row_id, task_id=task_id)
            .first()
        )
        if row is None:
            return
        generation.generate(row)
    except (generation.GenerationStoppedError, JobAborted):
        pass
    except DeadlineExceededError:
        record_row_error(row_id, task_id, "generation timed out")
    except Exception as exc:  # noqa: BLE001 — the row records the failure; the run carries on
        logger.warning("generation failed for row %s", row_id, exc_info=True)
        record_row_error(row_id, task_id, str(exc))
    finally:
        beat.set()
        with transaction.atomic():
            generation.finish(row_id, task_id)
            enqueue(dispatch_generation)


def record_row_error(row_id: str, task_id: str, error: str) -> None:
    generation.owned(row_id, task_id).exclude(run__status__in=EvalRun.TERMINAL).update(error=error)


@task("background", deadline=7000, about="EvalRun.project")
def score_eval_run(eval_run_id, task_id):
    try:
        runs.score(eval_run_id, task_id)
    except DeadlineExceededError:
        runs.fail(eval_run_id, "scoring timed out", where=Q(scoring_task_id=task_id))
