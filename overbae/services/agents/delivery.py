import asyncio
import logging
from datetime import timedelta
from uuid import uuid4

from asgiref.sync import async_to_sync
from django.db import close_old_connections, connections, transaction
from django.db.models import Q
from django.utils import timezone
from temporalio import activity
from temporalio.common import WorkflowIDConflictPolicy
from temporalio.exceptions import WorkflowAlreadyStartedError

from overbae.core import temporal
from overbae.models import AgentTask, AgentWake
from overbae.services.agents import activity as task_activity
from overbae.services.agents import runtime
from workflows.agents import AgentTaskWorkflow
from workflows.research import TASK_QUEUE

logger = logging.getLogger(__name__)


async def start(task):
    client = await temporal.connect()
    try:
        await client.start_workflow(
            AgentTaskWorkflow.run,
            str(task),
            id=f"agent-task:{task}",
            task_queue=TASK_QUEUE,
            start_signal="wake",
            id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
        )
    except WorkflowAlreadyStartedError:
        await client.get_workflow_handle(f"agent-task:{task}").signal(AgentTaskWorkflow.wake)


def deliver():
    for _ in range(100):
        with transaction.atomic():
            row = (
                AgentWake.objects.select_related("task")
                .select_for_update(of=("self",), skip_locked=True)
                .filter(
                    Q(lease_until__isnull=True) | Q(lease_until__lt=timezone.now()),
                    delivered_at__isnull=True,
                )
                .order_by("created_at")
                .first()
            )
            if row is None:
                return
            row.token, row.lease_until = uuid4(), timezone.now() + timedelta(minutes=1)
            row.save(update_fields=["token", "lease_until"])
        try:
            async_to_sync(start)(row.task_id)
        except Exception as error:
            task_activity.record(
                row.task,
                "wake_failed",
                f"wake-failed:{row.token}",
                wake=str(row.pk),
                error_type=type(error).__name__,
            )
            logger.exception("Agent wake delivery failed for wake %s", row.pk)
            continue
        with transaction.atomic():
            if AgentWake.objects.filter(pk=row.pk, token=row.token).update(
                delivered_at=timezone.now()
            ):
                AgentTask.objects.filter(
                    pk=row.task.root_id or row.task_id,
                    state__in=["succeeded", "failed", "cancelled"],
                ).update(trace_export_due_at=timezone.now())


def advance(task, worker):
    close_old_connections()
    try:
        return runtime.advance(task, worker=worker)
    finally:
        connections.close_all()


@activity.defn(name="agent_task_advance")
async def advance_activity(task: str) -> dict:
    info = activity.info()
    entered = timezone.now()
    scheduled = info.current_attempt_scheduled_time
    started = info.started_time
    return await asyncio.to_thread(
        advance,
        task,
        {
            "workflow_id": info.workflow_id,
            "workflow_run_id": info.workflow_run_id,
            "activity_id": info.activity_id,
            "attempt": info.attempt,
            "scheduled_at": scheduled.isoformat(),
            "started_at": started.isoformat(),
            "entered_at": entered.isoformat(),
            **(
                {"queue_ms": (started - scheduled).total_seconds() * 1000}
                if started >= scheduled
                else {}
            ),
            **(
                {"entry_ms": (entered - started).total_seconds() * 1000}
                if entered >= started
                else {}
            ),
        },
    )
