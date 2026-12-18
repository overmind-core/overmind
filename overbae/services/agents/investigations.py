from datetime import UTC

from django.db.models import Count, DateTimeField, FloatField, Func, Q
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, Left, TruncDate

from overbae.models import AgentOccurrence, AgentTask


def signal_activity(project, since, until, service="", signal="", page=1):
    # A continuing objective can receive multiple signals on the same task.
    events = (
        AgentOccurrence.objects.filter(
            subscription__project_id=project,
            subscription__source__in=("signal", "webhook"),
            task__project_id=project,
            payload__signalType__isnull=False,
        )
        .annotate(
            stamp=KeyTextTransform("occurredAtMs", "payload"),
        )
        .filter(stamp__regex=r"^[0-9]{13}$", stamp__gte=str(since), stamp__lt=str(until))
    )
    if service:
        events = events.filter(payload__serviceName=service)
    if signal:
        events = events.filter(payload__signalType=signal)
    date = TruncDate(
        Func(
            Cast("stamp", FloatField()) / 1000.0,
            function="to_timestamp",
            output_field=DateTimeField(),
        ),
        tzinfo=UTC,
    )
    days = events.annotate(day=date).values("day").annotate(total=Count("pk"))
    size = 10
    offset = (page - 1) * size
    rows = list(
        events.annotate(
            summary=Left(KeyTextTransform("summary", "task__result"), 320),
            service=KeyTextTransform("serviceName", "payload"),
            signal=KeyTextTransform("signalType", "payload"),
            signal_id=KeyTextTransform("id", "payload"),
            trace=KeyTextTransform("traceId", "payload"),
        )
        .values(
            "id",
            "task_id",
            "task__state",
            "subscription__source",
            "stamp",
            "service",
            "signal",
            "signal_id",
            "summary",
            "trace",
        )
        .order_by("-stamp", "-id")[offset : offset + size + 1]
    )
    ids = {row["task_id"] for row in rows[:size]}
    members = (
        AgentTask.objects.filter(Q(pk__in=ids) | Q(root_id__in=ids), project_id=project)
        .filter(Q(agent=None) | Q(agent__project_id=project))
        .order_by("created_at")
        .values("pk", "root_id", "agent__name", "agent__icon", "state")
        .annotate(actions=Count("runs__action", filter=Q(runs__action__state="succeeded")))
    )
    families = {key: [] for key in ids}
    for member in members:
        families[member["root_id"] or member["pk"]].append(
            {
                "name": member["agent__name"] or "Overmind",
                "icon": member["agent__icon"] or "",
                "state": member["state"],
                "actions": member["actions"],
            }
        )
    return {
        "runs": events.values("task_id").distinct().count(),
        "days": {row["day"].isoformat(): row["total"] for row in days},
        "more": len(rows) > size,
        "items": [
            {
                "id": row["id"],
                "run": row["task_id"],
                "state": row["task__state"],
                "source": row["subscription__source"],
                "occurred": int(row["stamp"]),
                "signal": row["signal"] or "",
                "service": row["service"] or "",
                "signal_id": row["signal_id"] or "",
                "trace": row["trace"] or "",
                "summary": row["summary"] or "",
                "participants": families[row["task_id"]],
            }
            for row in rows[:size]
        ],
    }
