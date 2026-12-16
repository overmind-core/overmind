from collections import defaultdict
from datetime import UTC, timedelta
from decimal import Decimal

from django.db.models import F, Q, Sum
from django.db.models.functions import TruncDate
from django.utils import timezone

from overbae.models import BillingBudget, BillingService, BillingTelemetry


def _daily_spend(user, start, now, project_ids=None):
    rows = BillingTelemetry.objects.filter(user=user, amount__lt=0, timestamp__lte=now)
    if project_ids is not None:
        rows = rows.filter(project_id__in=project_ids)
    timed = Q(started_at__isnull=False, ended_at__gt=F("started_at"))
    totals = defaultdict(Decimal)
    for row in (
        rows.exclude(timed)
        .filter(timestamp__gte=start)
        .annotate(day=TruncDate("timestamp", tzinfo=UTC))
        .values("day", "service")
        .annotate(amount=Sum("amount"))
    ):
        totals[row["day"], row["service"]] -= row["amount"]
    # Container rows grow in place; allocate measured cost across their recorded interval.
    for amount, service, began, ended in (
        rows.filter(timed, ended_at__gt=start, started_at__lt=now)
        .values_list("amount", "service", "started_at", "ended_at")
        .iterator()
    ):
        cursor = max(start, began).astimezone(UTC)
        stop = min(now, ended)
        duration = Decimal(str((ended - began).total_seconds()))
        while cursor < stop:
            boundary = min(
                cursor.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1), stop
            )
            fraction = Decimal(str((boundary - cursor).total_seconds())) / duration
            totals[cursor.date(), service] -= amount * fraction
            cursor = boundary
    return totals


def usage_overview(user, days, project_ids=None):
    now = timezone.now()
    start = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(
        days=days - 1
    )
    labels = dict(BillingService.choices)
    return {
        "observed_at": now,
        "from_date": start.date(),
        "days": days,
        "records": [
            {
                "day": day,
                "service": service,
                "label": labels.get(service, service),
                "spent_usd": spent,
            }
            for (day, service), spent in sorted(_daily_spend(user, start, now, project_ids).items())
        ],
    }


def budget_status(user):
    now = timezone.now()
    start = now.astimezone(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    reset = (start + timedelta(days=32)).replace(day=1)
    budget = BillingBudget.objects.filter(user=user).first()
    spent = sum(_daily_spend(user, start, now).values(), Decimal("0"))
    return {
        "amount_usd": budget.amount_usd if budget else None,
        "thresholds": budget.thresholds if budget else [50, 80],
        "spent_usd": spent,
        "resets_at": reset,
    }


def save_budget(user, data):
    BillingBudget.objects.update_or_create(user=user, defaults=data)
    return budget_status(user)
