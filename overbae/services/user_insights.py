"""Cross-tenant product usage metrics for Overwatch. Guest users and the
projects only guests belong to are excluded everywhere."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from statistics import median
from time import monotonic
from typing import Any

from django.db import connection, transaction
from django.db.models import (
    Aggregate,
    Count,
    DecimalField,
    Exists,
    F,
    Max,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Sum,
    Value,
)
from django.db.models.functions import Coalesce, Greatest, TruncDay
from django.utils import timezone

from overbae.models import (
    BillingService,
    BillingTelemetry,
    Capability,
    Dataset,
    DeployedModel,
    EvalRun,
    FinetuningJob,
    InferenceCall,
    Project,
    ProjectMembership,
    TraceDay,
    User,
)

ACTIVATION_STEPS = (
    "signed_up",
    "joined_project",
    "sent_first_span",
    "synced_capabilities",
    "ran_evaluation",
    "started_training",
    "deployed_model",
    "called_alias",
)
RESETTABLE_MILESTONE_STEPS = frozenset({"deployed_model", "called_alias"})
TOP_BASE_MODELS = 5
RECENT_TRAINING_JOBS = 20
LOW_BALANCE_USD = Decimal("5")
USD = DecimalField(max_digits=12, decimal_places=7)

TRAINING_OUTCOMES = {
    FinetuningJob.Status.SUCCEEDED: "completed",
    FinetuningJob.Status.FAILED: "failed",
    FinetuningJob.Status.CANCELLED: "cancelled",
}


@contextmanager
def analytics_read_budget(seconds: float = 15):
    """Bound each SQL statement and stop a multi-query report after its budget."""
    deadline = monotonic() + seconds

    def bounded(execute, sql, params, many, context):
        if monotonic() >= deadline:
            raise TimeoutError("analytics_read_timeout")
        return execute(sql, params, many, context)

    with transaction.atomic():
        previous = None
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SHOW statement_timeout")
                previous = cursor.fetchone()[0]
                cursor.execute(
                    "SELECT set_config('statement_timeout', %s, true)",
                    [f"{max(1, min(5000, int(seconds * 1000)))}ms"],
                )
        with connection.execute_wrapper(bounded):
            yield
        # On failure the atomic rollback restores SET LOCAL automatically.
        if previous is not None:
            with connection.cursor() as cursor:
                cursor.execute("SELECT set_config('statement_timeout', %s, true)", [previous])


def window_start(days: int) -> datetime:
    """Start of the first UTC calendar day, including today in the day count."""
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= 365:
        raise ValueError("days must be an integer from 1 to 365")
    return timezone.now().astimezone(UTC).replace(
        hour=0, minute=0, second=0, microsecond=0
    ) - timedelta(days=days - 1)


def _users() -> QuerySet[User]:
    return User.objects.filter(is_guest=False)


def _user_project_ids() -> QuerySet[ProjectMembership]:
    return ProjectMembership.objects.filter(user__is_guest=False).values("project_id")


def _daily(queryset: QuerySet, field: str, value: Aggregate | None = None) -> list[dict[str, Any]]:
    return list(
        queryset.annotate(day=TruncDay(field))
        .values("day")
        .annotate(value=value or Count("pk"))
        .order_by("day")
        .values("day", "value")
    )


def _counts(queryset: QuerySet, field: str) -> dict[str, int]:
    return dict(queryset.order_by().values_list(field).annotate(n=Count("pk")))


def _daily_by(
    queryset: QuerySet, field: str, group: str, bucket: Callable[[str], str]
) -> list[dict[str, Any]]:
    days: dict[datetime, dict[str, int]] = {}
    for row in (
        queryset.annotate(day=TruncDay(field))
        .values("day", group)
        .annotate(n=Count("pk"))
        .order_by("day")
    ):
        values = days.setdefault(row["day"], {})
        key = bucket(row[group])
        values[key] = values.get(key, 0) + row["n"]
    return [{"day": day, "values": values} for day, values in days.items()]


def _training_outcome(status: str) -> str:
    return TRAINING_OUTCOMES.get(status, "in_progress")


def _workflow(queryset: QuerySet, since: datetime) -> dict[str, Any]:
    return {
        "total": queryset.count(),
        "by_status": _counts(queryset, "status"),
        "daily": _daily(queryset.filter(created_at__gte=since), "created_at"),
    }


def _scalar(queryset: QuerySet, aggregate: Aggregate) -> Subquery:
    return Subquery(
        queryset.order_by().annotate(grp=Value(1)).values("grp").annotate(v=aggregate).values("v")
    )


def _received(member: OuterRef) -> QuerySet[TraceDay]:
    """Days on which a project of the member received spans while they belonged to it. ``at`` is
    the first such moment of the day that the count can tell."""
    # The filter names the membership, so the annotation reads the same one.
    return TraceDay.objects.filter(
        project__memberships__user=member,
        last_received_at__gte=F("project__memberships__created_at"),
    ).annotate(at=Greatest("first_received_at", "project__memberships__created_at"))


def _trace_days(queryset: QuerySet[TraceDay], field: str) -> list[dict[str, Any]]:
    days = queryset.order_by("day").values_list("day").annotate(value=Sum(field))
    return [
        {"day": datetime.combine(day, time.min, UTC), "value": value}
        for day, value in days.filter(value__gt=0)
    ]


def _reached() -> dict[str, Exists]:
    """Per-user activation flags, keyed ``reached_<step>``; correlate on the outer user."""
    member = OuterRef("pk")
    return {
        "reached_joined_project": Exists(ProjectMembership.objects.filter(user=member)),
        "reached_sent_first_span": Exists(_received(member)),
        "reached_synced_capabilities": Exists(
            Capability.objects.filter(
                project__memberships__user=member,
                observed=False,
                created_at__gte=F("project__memberships__created_at"),
            ).exclude(status=Capability.Status.DELETED)
        ),
        "reached_ran_evaluation": Exists(
            EvalRun.objects.filter(
                project__memberships__user=member,
                created_at__gte=F("project__memberships__created_at"),
            )
        ),
        "reached_started_training": Exists(
            FinetuningJob.objects.filter(
                project__memberships__user=member,
                created_at__gte=F("project__memberships__created_at"),
            )
        ),
        "reached_deployed_model": Exists(
            DeployedModel.objects.filter(
                project__memberships__user=member,
                deployed_at__isnull=False,
                deployed_at__gte=F("project__memberships__created_at"),
            )
        ),
        "reached_called_alias": Exists(
            Capability.objects.filter(
                project__memberships__user=member,
                first_application_request_at__isnull=False,
                first_application_request_at__gte=F("project__memberships__created_at"),
            )
        ),
    }


def stage(user: User) -> str:
    """The furthest activation step an annotated user row reached."""
    reached = [step for step in ACTIVATION_STEPS[1:] if getattr(user, f"reached_{step}")]
    return reached[-1] if reached else ACTIVATION_STEPS[0]


def _active_users(since: datetime) -> int:
    return (
        _users()
        .filter(Exists(_received(OuterRef("pk")).filter(last_received_at__gte=since)))
        .count()
    )


def overview(since: datetime, active_since: datetime) -> dict[str, Any]:
    users = _users()
    project_ids = _user_project_ids()
    days = TraceDay.objects.filter(project_id__in=project_ids, last_received_at__gte=since)
    jobs = FinetuningJob.objects.filter(project_id__in=project_ids, created_at__gte=since)
    ledger = BillingTelemetry.objects.filter(user__is_guest=False)
    window_ledger = ledger.filter(timestamp__gte=since)
    purchases = ledger.filter(service=BillingService.PURCHASE, amount__gt=0)
    ledger_balances = (
        ledger.order_by()
        .values("user")
        .annotate(
            balance=Sum("amount"),
            spent=Sum("amount", filter=Q(amount__lt=0)),
        )
    )
    return {
        "users_total": users.count(),
        "signups": _daily(users.filter(date_joined__gte=since), "date_joined"),
        "sign_on_methods": _counts(users, "sign_on_method"),
        "projects_created": _daily(
            Project.objects.filter(pk__in=project_ids, created_at__gte=since), "created_at"
        ),
        "trace_active_users_7d": _active_users(active_since),
        "trace_active_users_window": _active_users(since),
        "spans": _trace_days(days, "spans"),
        "traces": _trace_days(days, "traces"),
        "training_jobs": _counts(jobs, "status"),
        "top_base_models": list(
            jobs.order_by()
            .values("base_model")
            .annotate(jobs=Count("pk"))
            .order_by("-jobs", "base_model")[:TOP_BASE_MODELS]
        ),
        "live_deployments": DeployedModel.objects.filter(
            project_id__in=project_ids, status=DeployedModel.Status.READY
        ).count(),
        "inference_calls": _daily(
            InferenceCall.objects.filter(project_id__in=project_ids, created_at__gte=since),
            "created_at",
        ),
        "paying_users": purchases.order_by().values("user").distinct().count(),
        "low_balance_users": ledger_balances.filter(
            balance__lt=LOW_BALANCE_USD, spent__isnull=False
        ).count(),
        "purchases_usd": _daily(
            purchases.filter(timestamp__gte=since),
            "timestamp",
            Sum("amount"),
        ),
        "spend_usd": _daily(
            window_ledger.filter(amount__lt=0), "timestamp", Sum(-F("amount"), output_field=USD)
        ),
        "spend_by_service": {
            service: -total
            for service, total in window_ledger.filter(amount__lt=0)
            .order_by()
            .values_list("service")
            .annotate(total=Sum("amount"))
        },
    }


def activation(since: datetime) -> dict[str, Any]:
    cohort = _users().filter(date_joined__gte=since)
    counts = cohort.annotate(**_reached()).aggregate(
        signed_up=Count("pk"),
        **{
            step: Count("pk", filter=Q(**{f"reached_{step}": True}))
            for step in ACTIVATION_STEPS[1:]
        },
    )
    first_span = _received(OuterRef("pk")).order_by("at").values("at")[:1]
    hours = [
        max((first - joined).total_seconds(), 0) / 3600
        for joined, first in cohort.annotate(first=Subquery(first_span))
        .filter(first__isnull=False)
        .values_list("date_joined", "first")
    ]
    return {
        "steps": [{"step": step, "users": counts[step]} for step in ACTIVATION_STEPS],
        "median_hours_to_first_span": median(hours) if hours else None,
    }


def _moments(step: str) -> QuerySet:
    """When the outer user's records reached a milestone step, as ``at``."""
    member = OuterRef("pk")
    if step == "joined_project":
        return ProjectMembership.objects.filter(user=member).annotate(at=F("created_at"))
    if step == "sent_first_span":
        return _received(member)
    model, condition = {
        "synced_capabilities": (
            Capability,
            Q(observed=False) & ~Q(status=Capability.Status.DELETED),
        ),
        "ran_evaluation": (EvalRun, Q()),
        "started_training": (FinetuningJob, Q()),
    }[step]
    return model.objects.filter(
        condition,
        project__memberships__user=member,
        created_at__gte=F("project__memberships__created_at"),
    ).annotate(at=F("created_at"))


def milestone_customers(since: datetime, *, step: str, limit: int) -> dict[str, Any]:
    """Count retained milestones separately from the bounded newest-customer list."""
    if step in RESETTABLE_MILESTONE_STEPS:
        raise ValueError("First-time deployment and alias activity cannot be determined.")
    if not 1 <= limit <= 25:
        raise ValueError("Invalid customer report limit.")
    until = timezone.now()
    if step == "signed_up":
        matched = _users().filter(date_joined__gte=since, date_joined__lte=until)
        rows = matched.annotate(at=F("date_joined"))
    else:
        # Scalar user PK across all memberships. Earlier retained activity excludes the
        # user even if they reached the step in another project.
        moments = _moments(step)
        candidates = moments.filter(at__gte=since, at__lte=until)
        matched = _users().filter(Exists(candidates), ~Exists(moments.filter(at__lt=since)))
        rows = matched.annotate(at=Subquery(candidates.order_by("at").values("at")[:1]))
    return {
        "total": matched.count(),
        "customers": [
            {"email": row["email"], "reached_at": row["at"].isoformat()}
            for row in rows.order_by("-at", "pk").values("email", "at")[:limit]
        ],
    }


def users(since: datetime) -> QuerySet[User]:
    member = OuterRef("pk")
    days = TraceDay.objects.filter(project__memberships__user=member)
    ledger = BillingTelemetry.objects.filter(user=member)
    zero_usd = Value(Decimal("0"), output_field=USD)
    return _users().annotate(
        **_reached(),
        projects=Coalesce(_scalar(ProjectMembership.objects.filter(user=member), Count("pk")), 0),
        members=Coalesce(
            _scalar(
                ProjectMembership.objects.filter(
                    project__memberships__user=member, user__is_guest=False
                ),
                Count("user", distinct=True),
            ),
            0,
        ),
        last_span_at=_scalar(days, Max("last_received_at")),
        spans=Coalesce(_scalar(days.filter(last_received_at__gte=since), Sum("spans")), 0),
        training_jobs=Coalesce(
            _scalar(FinetuningJob.objects.filter(project__memberships__user=member), Count("pk")),
            0,
        ),
        live_deployments=Coalesce(
            _scalar(
                DeployedModel.objects.filter(
                    project__memberships__user=member, status=DeployedModel.Status.READY
                ),
                Count("pk"),
            ),
            0,
        ),
        spend_usd=Coalesce(
            _scalar(
                ledger.filter(amount__lt=0, timestamp__gte=since),
                Sum(-F("amount"), output_field=USD),
            ),
            zero_usd,
        ),
        purchases_usd=Coalesce(
            _scalar(
                ledger.filter(service=BillingService.PURCHASE, amount__gt=0),
                Sum("amount"),
            ),
            zero_usd,
        ),
        balance_usd=Coalesce(_scalar(ledger, Sum("amount")), zero_usd),
    )


def user_activity(user: User, since: datetime) -> dict[str, Any]:
    """Lifetime totals and in-window daily series across the user's projects."""
    project_ids = ProjectMembership.objects.filter(user=user).values("project_id")
    jobs = FinetuningJob.objects.filter(project_id__in=project_ids)
    totals = {"started": 0, "completed": 0, "failed": 0, "cancelled": 0, "in_progress": 0}
    for status, n in _counts(jobs, "status").items():
        totals["started"] += n
        totals[_training_outcome(status)] += n
    days = TraceDay.objects.filter(project_id__in=project_ids)
    calls = InferenceCall.objects.filter(project_id__in=project_ids)
    by_model = _counts(calls, "deployed_model__model_id")
    datasets = Dataset.objects.filter(project_id__in=project_ids)
    ledger = BillingTelemetry.objects.filter(user=user)
    spend = Sum(-F("amount"), output_field=USD)
    purchased = Sum("amount")
    purchases = ledger.filter(service=BillingService.PURCHASE, amount__gt=0)
    return {
        "user": user,
        "billing": {
            "spend_usd": ledger.filter(amount__lt=0).aggregate(value=spend)["value"]
            or Decimal("0"),
            "purchases_usd": purchases.aggregate(value=purchased)["value"] or Decimal("0"),
            "balance_usd": ledger.aggregate(value=Sum("amount"))["value"] or Decimal("0"),
            "spend_daily": _daily(
                ledger.filter(amount__lt=0, timestamp__gte=since), "timestamp", spend
            ),
            "purchases_daily": _daily(
                purchases.filter(timestamp__gte=since), "timestamp", purchased
            ),
        },
        "training": {
            "totals": totals,
            "daily": _daily_by(
                jobs.filter(created_at__gte=since), "created_at", "status", _training_outcome
            ),
            "recent": list(
                jobs.order_by("-created_at").values(
                    "id", "base_model", "status", "created_at", "completed_at"
                )[:RECENT_TRAINING_JOBS]
            ),
        },
        "traces": {
            "total": days.aggregate(value=Sum("traces", default=0))["value"],
            "daily": _trace_days(days.filter(last_received_at__gte=since), "traces"),
        },
        "inference": {
            "calls": sum(by_model.values()),
            "models": len(by_model),
            "by_model": by_model,
            "daily": _daily(calls.filter(created_at__gte=since), "created_at"),
        },
        "datasets": {
            "total": datasets.count(),
            "by_source": _counts(datasets, "source_kind"),
            "by_intent": _counts(datasets, "intent"),
            "daily": _daily(datasets.filter(created_at__gte=since), "created_at"),
        },
        "evaluations": _workflow(EvalRun.objects.filter(project_id__in=project_ids), since),
    }
