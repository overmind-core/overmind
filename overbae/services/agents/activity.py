from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from overbae.models import AgentTask, AgentTaskEvent
from overbae.services import activity as notifications
from overbae.services import research_telemetry
from overbae.services.datasets import events


def chat_channel(chat_id):
    return f"agent-chat:{chat_id}"


def changed(task):
    if task.chat_id:
        channel = chat_channel(task.chat_id)
        transaction.on_commit(lambda: events.signal(channel), robust=True)


def schedule_trace_export(task):
    AgentTask.objects.filter(pk=task.root_id or task.pk).update(trace_export_due_at=timezone.now())


def schedule_research_trace_export(assignment):
    owners = AgentTask.objects.filter(
        Q(invocations__execution_id=assignment.pk)
        | Q(
            runs__action__operation="draft_workflow",
            runs__action__result__authoring_run=str(assignment.pk),
        ),
        project_id=assignment.project_id,
    )
    roots = {root or pk for pk, root in owners.values_list("pk", "root_id")}
    AgentTask.objects.filter(pk__in=roots).update(trace_export_due_at=timezone.now())


def record(task, kind, key, **payload):
    if kind == "admitted":
        payload["capture_io"] = research_telemetry.captures(task.project_id)
    if kind in {"admitted", "action", "blocked", "finished", "cancelled", "decision_answered"}:
        schedule_trace_export(task)
    event = AgentTaskEvent.objects.get_or_create(
        task=task,
        key=key,
        defaults={
            "objective_record_id": task.objective_record_id,
            "kind": kind,
            "payload": payload,
        },
    )[0]

    changed(task)
    if kind == "blocked":
        from overbae.services.agents import coordination  # Coordination records task activity.

        coordination.assignment_interrupted(task, cause=f"blocked:{event.pk}")
    return event


@transaction.atomic
def cancel_tasks(query, *, reason, source, **details):
    cause = {"reason": reason, "source": source, **details}
    for task in query.exclude(state__in=["succeeded", "failed", "cancelled"]).select_for_update():
        task.state = "cancelled"
        task.version += 1
        task.completed_at = timezone.now()
        task.result = {**task.result, "cancellation": cause}
        task.save(update_fields=["state", "version", "completed_at", "result"])
        record(task, "cancelled", "cancelled", **cause)


def notify(task, key, action, status="waiting"):
    bot = task.agent_id or task.event.payload.get("target_agent")
    return notifications.record(
        key=f"agent-task:{task.pk}:{key}",
        kind="agent_task",
        action=action,
        project_id=task.project_id,
        user_id=task.created_by_id,
        actor_name=task.agent.name if task.agent_id else "Overmind",
        task_kind="agent_chat" if task.chat_id else "bot" if bot else "",
        task_id=task.chat_id or bot or "",
        status=status,
    )
