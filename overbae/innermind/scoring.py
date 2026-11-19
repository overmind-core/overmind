from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from overbae.models import EvalRun, EvalRunRow, EvalScore

LEASE = timedelta(minutes=5)


class ScoringStoppedError(RuntimeError):
    pass


def active(run_id, token):
    return EvalRun.objects.filter(
        pk=run_id, status="running", scoring_task_id=token, scoring_expires_at__gt=timezone.now()
    )


def heartbeat(run_id, token):
    if not active(run_id, token).update(
        scoring_expires_at=timezone.now() + LEASE, updated_at=timezone.now()
    ):
        raise ScoringStoppedError("Scoring attempt is no longer active")


@transaction.atomic
def settle(run_id, token, row_id, *, score=None, metrics=None, error=""):
    EvalRun.objects.select_for_update().get(pk=run_id)
    if not active(run_id, token).exists():
        raise ScoringStoppedError("Scoring attempt is no longer active")
    row = EvalRunRow.objects.select_for_update().select_related("run").get(pk=row_id, run_id=run_id)
    if row.score_state in {"completed", "failed"}:
        return False
    if not error:
        EvalScore.objects.create(
            project_id=row.run.project_id,
            source_type=EvalScore.SourceType.DATASET_ROW,
            source_id=f"{row.run.cell_id}:{row.row_index}",
            run_id=run_id,
            run_row=row,
            score=score,
            metrics=metrics or {},
        )
    row.score_state = "failed" if error else "completed"
    row.score_error = error
    row.save(update_fields=["score_state", "score_error"])
    heartbeat(run_id, token)
    return True
