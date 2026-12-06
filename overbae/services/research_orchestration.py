"""Each research agent is a Temporal workflow (workflows/research.py): a burst of turns is the
`research_advance` activity, a wake is a signal, a wait is a timer. This module is the
platform side: the activities, and starting or waking an agent's workflow."""

import asyncio
from datetime import datetime

from asgiref.sync import async_to_sync
from django.db import close_old_connections, connections, transaction
from django.utils import timezone
from temporalio import activity
from temporalio.common import WorkflowIDConflictPolicy
from temporalio.exceptions import ApplicationError

from overbae.core import temporal
from overbae.models import ResearchAgent, ResearchAssignment
from overbae.services import research, research_sdk, research_team, research_tools
from overbae.services.research_executor import ExecutorUnavailableError
from workflows.research import TASK_QUEUE, ResearchAgentWorkflow, workflow_id

RECHECK_SECONDS = 15


def load(identifier):
    return ResearchAgent.objects.select_related(
        "assignment__project", "assignment__created_by", "assignment__context"
    ).get(pk=identifier)


def advance(identifier):
    agent = load(identifier)
    if agent.assignment.deadline <= timezone.now() and agent.assignment.state == "running":
        research.stop(agent.assignment)
    try:
        return research_sdk.advance(identifier)
    except ExecutorUnavailableError:
        return {"state": "wait", "seconds": RECHECK_SECONDS}
    except ApplicationError:
        raise
    except Exception as error:
        raise ApplicationError(
            "Research advance failed", agent.execution_epoch, type=type(error).__name__
        ) from error


def disposition(identifier):
    agent = load(identifier)
    assignment = agent.assignment
    now = timezone.now()
    if agent.state in research.TERMINAL or assignment.state != "running":
        return {"state": "end"}
    if agent.lease_expires_at and agent.lease_expires_at > now:
        return {"state": "wait", "seconds": seconds(agent.lease_expires_at - now)}
    if (
        assignment.agents.exclude(pk=agent.pk).filter(lease_expires_at__gt=now).count()
        >= assignment.specification["budget"]["max_concurrent_agents"]
    ):
        return {"state": "wait", "seconds": 5}
    if agent.state == "waiting":
        if agent.wake.get("question"):
            return {"state": "wait", "seconds": 600}
        after = agent.wake.get("after")
        due = seconds(datetime.fromisoformat(after) - now) if after else 0
        # A workspace program and some native work settle without an event, so an agent
        # waiting on them looks again soon; every recorded event wakes it at once.
        if due > RECHECK_SECONDS and research_tools.pending_work(assignment):
            due = RECHECK_SECONDS
        return {"state": "wait", "seconds": due if due > 1 else RECHECK_SECONDS}
    if not research_team.ready(agent):
        return {"state": "wait", "seconds": 600}
    return {"state": "continue"}


def seconds(delta):
    return max(1, min(600, int(delta.total_seconds()) + 1))


@transaction.atomic
def fence(identifier, error, epoch):
    """Stop a run whose loop keeps failing, where its user can see that it stopped."""
    agent = ResearchAgent.objects.get(pk=identifier)
    assignment = ResearchAssignment.objects.select_for_update().get(pk=agent.assignment_id)
    agent.refresh_from_db()
    if agent.execution_epoch != epoch:
        return {"state": "wait", "seconds": RECHECK_SECONDS}
    if assignment.state == "running":
        assignment.state = "blocked"
        assignment.result = {
            **assignment.result,
            "reason": "orchestration_failed",
            "error": "The run stopped after repeated internal errors.",
            "error_type": error,
        }
        assignment.save(update_fields=["state", "result"])
        research.event(assignment, "blocked", assignment.result, agent)
    return {"state": "end"}


def in_thread(function, *args):
    close_old_connections()
    try:
        return function(*args)
    finally:
        connections.close_all()


@activity.defn(name="research_advance")
async def advance_activity(agent: str) -> dict:
    async def heartbeat():
        while True:
            activity.heartbeat()
            await asyncio.sleep(15)

    beat = asyncio.create_task(heartbeat())
    try:
        return await asyncio.to_thread(in_thread, advance, agent)
    finally:
        beat.cancel()


@activity.defn(name="research_fence")
async def fence_activity(agent: str, error: str, epoch: int | None) -> dict:
    return await asyncio.to_thread(in_thread, fence, agent, error, epoch)


async def start(identifier, **options):
    client = await temporal.connect()
    await client.start_workflow(
        ResearchAgentWorkflow.run,
        str(identifier),
        id=workflow_id(identifier),
        task_queue=TASK_QUEUE,
        **options,
    )


def nudge(identifier):
    """Wake the agent's workflow, starting it when none is running."""
    async_to_sync(start)(identifier, start_signal="wake")


def ensure(identifier):
    """Start the agent's workflow when none is running; a running one is left asleep."""
    async_to_sync(start)(identifier, id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING)
