import json

from django.db.models import F, Q
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Coalesce, Left
from django.utils.text import Truncator

from overbae.models import AgentTaskEvent


def board_events(tasks):
    return (
        AgentTaskEvent.objects.filter(task__in=tasks)
        .exclude(kind__endswith="_migrated")
        .filter(Q(task__root=None) | Q(task__root__project_id=F("task__project_id")))
        .filter(Q(task__agent=None) | Q(task__agent__project_id=F("task__project_id")))
        .select_related("task__agent__created_by", "task__root")
        .only(
            "kind",
            "created_at",
            "task__agent__name",
            "task__agent__icon",
            "task__agent__created_by__first_name",
            "task__agent__created_by__last_name",
            "task__agent__created_by__avatar_url",
            "task__root__state",
            "task__state",
        )
        .annotate(
            title=Coalesce("task__root__objective", "task__objective"),
            assignment=Left("task__objective", 481),
            summary=Left(KeyTextTransform("summary", "task__result"), 1201),
            operation=KeyTextTransform("operation", "payload"),
            status=KeyTextTransform("state", "payload"),
            reason=Left(KeyTextTransform("reason", "payload"), 481),
            delegated=Left(KeyTextTransform("objective", "payload"), 481),
        )
    )


def _headline(text):
    if text.lstrip().startswith(("{", "[")):
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if isinstance(data, dict):
            signal = data.get("signalType")
            if isinstance(signal, str) and signal:
                service = data.get("serviceName")
                title = signal.replace("_", " ").capitalize()
                return (
                    f"{title} in {service}"[:240]
                    if isinstance(service, str) and service
                    else title[:240]
                )
            for key in ("title", "objective", "goal", "name"):
                if isinstance(data.get(key), str) and data[key]:
                    return data[key][:240]
        return "Incoming event"
    return text[:240] or "Agent run"


def board_entry(event):
    task = event.task
    agent = task.agent
    owner = agent.created_by if agent else None
    message = ""
    if event.kind == "finished":
        message = event.summary
    elif event.kind == "delegated":
        message = event.delegated
    elif event.kind in {"plan_updated", "cancelled", "blocked"}:
        message = event.reason
    elif event.kind == "admitted" and task.root_id:
        message = (
            _headline(event.assignment)
            if event.assignment.lstrip().startswith(("{", "["))
            else event.assignment
        )
    return {
        "id": event.pk,
        "created_at": event.created_at,
        "run": task.root_id or task.pk,
        "title": _headline(event.title),
        "run_state": (task.root or task).state,
        "task": task.pk,
        "agent": task.agent_id,
        "name": agent.name if agent else "Overmind",
        "icon": agent.icon if agent else "",
        "owner": (owner.get_full_name() or f"Member {owner.pk}") if owner else "Overmind",
        "owner_avatar": owner.avatar_url if owner else "",
        "system_owned": owner is None,
        "kind": event.kind,
        "operation": event.operation or "",
        "state": event.status or "",
        "message": Truncator(message or "").chars(1200 if event.kind == "finished" else 480),
    }
