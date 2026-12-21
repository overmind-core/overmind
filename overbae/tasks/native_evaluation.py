from django.db import transaction
from django.utils import timezone

from overbae.jobs import enqueue, pending, task
from overbae.models import NativeEvaluationPlan
from overbae.services import native_evaluation
from overbae.services.native_evaluation_monitor import refresh_safely

SETTLED = (
    "draft",
    "prepared",
    "paused",
    "completed",
    "failed",
    "submission_unknown",
    "cancelled",
)


@task("compute-interactive", deadline=1200, once=True, about="NativeEvaluationPlan.project")
def refresh_monitor(plan_id):
    plan = NativeEvaluationPlan.objects.filter(pk=plan_id, deleted_at=None).first()
    if plan is not None:
        refresh_safely(plan)


@task("background", recheck=60, about="NativeEvaluationPlan.project")
def follow_evaluation(plan_id):
    """Start each stage of a plan as soon as the stages before it are done."""
    native_evaluation.advance(plan_id, run=False)
    with transaction.atomic():
        plan = (
            NativeEvaluationPlan.objects.select_for_update()
            .filter(pk=plan_id, deleted_at=None)
            .exclude(state__in=SETTLED)
            .first()
        )
        if plan is None:
            return None
        for stage in native_evaluation.ready_stages(plan):
            call = plan.calls.get(stage, {})
            job = _runner(stage)
            if native_evaluation.stage_held(call) or pending(job, plan_id=plan_id, stage=stage):
                continue
            plan.calls = {
                **plan.calls,
                stage: {**call, "enqueued_at": timezone.now().isoformat()},
            }
            enqueue(job, plan_id, stage)
        plan.save(update_fields=["calls"])
    return 15


def _runner(stage):
    return compute_stage if stage in native_evaluation.LOCAL_STAGES else call_stage


def _run(plan_id, stage):
    native_evaluation.advance(plan_id, stage=stage)
    plan = NativeEvaluationPlan.objects.get(pk=plan_id)
    if plan.calls.get(stage, {}).get("state") != "running":
        enqueue(follow_evaluation, plan_id)
    elif native_evaluation.external_stage(plan, stage):
        enqueue(call_stage, plan_id, stage, delay=2)


@task("compute-batch", deadline=1200, once=True, about="NativeEvaluationPlan.project")
def compute_stage(plan_id, stage):
    """Verify, calibrate or score on the plan's own files."""
    _run(plan_id, stage)


@task("background", deadline=1200, once=True, about="NativeEvaluationPlan.project")
def call_stage(plan_id, stage):
    """Submit a stage to its provider, or ask for its result."""
    _run(plan_id, stage)
