"""The work that waits and runs, counted from its own rows and not from the jobs."""

from __future__ import annotations

from datetime import timedelta

from django.db.models import Count, Exists, Min, OuterRef, Q
from django.utils import timezone

from overbae.models import (
    AssistantInput,
    AssistantThread,
    DatasetImport,
    DatasetLandingWork,
    DatasetPipelineRun,
    EvalRunRow,
)

NAMESPACE = "Overmind/Queues"
SYSTEM_BLOCKS = ("queue_timeout", "worker_timeout", "dispatch_failed", "attempts_exhausted")
NEWLY_BLOCKED_SECONDS = 5 * 60


def read_workloads():
    newly_blocked = Q(
        state="blocked",
        failure_code__in=SYSTEM_BLOCKS,
        updated_at__gte=timezone.now() - timedelta(seconds=NEWLY_BLOCKED_SECONDS),
    )
    legacy_imports = DatasetImport.objects.annotate(
        has_admission=Exists(DatasetLandingWork.objects.filter(pk=OuterRef("pk")))
    ).filter(has_admission=False)
    imports = legacy_imports.filter(Q(state__in=["queued", "running"]) | newly_blocked).aggregate(
        waiting=Count("pk", filter=Q(state="queued")),
        running=Count("pk", filter=Q(state="running")),
        blocked=Count("pk", filter=newly_blocked),
        oldest=Min("queued_at", filter=Q(state="queued")),
    )
    landing_blocked = Q(
        state="failed",
        failure_code__in=SYSTEM_BLOCKS,
        finished_at__gte=timezone.now() - timedelta(seconds=NEWLY_BLOCKED_SECONDS),
    )
    landing = DatasetLandingWork.objects.filter(
        Q(state__in=["waiting", "admitted", "running"]) | landing_blocked
    ).aggregate(
        waiting=Count("pk", filter=Q(state__in=["waiting", "admitted"])),
        running=Count("pk", filter=Q(state="running")),
        blocked=Count("pk", filter=landing_blocked),
        oldest=Min("queued_at", filter=Q(state__in=["waiting", "admitted"])),
    )
    for key in ("waiting", "running", "blocked"):
        imports[key] += landing[key]
    ages = [imports["oldest"], landing["oldest"]]
    imports["oldest"] = min((stamp for stamp in ages if stamp is not None), default=None)
    evaluation = EvalRunRow.objects.filter(run__status="running").aggregate(
        waiting=Count("pk", filter=Q(state__in=["waiting", "queued"])),
        running=Count("pk", filter=Q(state="running")),
        blocked=Count("pk", filter=Q(state="unknown")),
        oldest_waiting=Min("created_at", filter=Q(state="waiting")),
        oldest_queued=Min("queued_at", filter=Q(state="queued")),
    )
    ages = [evaluation.pop(key) for key in ("oldest_waiting", "oldest_queued")]
    evaluation["oldest"] = min((stamp for stamp in ages if stamp is not None), default=None)
    workshop = DatasetPipelineRun.objects.filter(state__in=["queued", "running"]).aggregate(
        waiting=Count("pk", filter=Q(state="queued")),
        running=Count("pk", filter=Q(state="running")),
        blocked=Count("pk", filter=Q(state="running", lease_until__isnull=True)),
        oldest=Min("created_at", filter=Q(state="queued")),
    )
    asked = AssistantInput.objects.filter(state=AssistantInput.State.QUEUED)
    assistant = (
        AssistantThread.objects.annotate(asked=Exists(asked.filter(thread=OuterRef("pk"))))
        .filter(Q(state=AssistantThread.State.RUNNING) | Q(asked=True))
        .aggregate(
            waiting=Count("pk", filter=Q(state=AssistantThread.State.IDLE)),
            running=Count("pk", filter=Q(state=AssistantThread.State.RUNNING)),
        )
    )
    assistant["oldest"] = asked.filter(thread__state=AssistantThread.State.IDLE).aggregate(
        oldest=Min("created_at")
    )["oldest"]
    assistant["blocked"] = 0
    return {
        "landing": imports,
        "batch": evaluation,
        "interactive": workshop,
        "assistant": assistant,
    }


def metric_data(workloads, *, cluster, now=None):
    now = now or timezone.now()
    points = []
    for queue, workload in workloads.items():
        oldest = workload["oldest"]
        values = {
            "WaitingWork": workload["waiting"],
            "RunningWork": workload["running"],
            "OldestQueuedAgeSeconds": max(0, (now - oldest).total_seconds()) if oldest else 0,
            "MetricHeartbeat": 1,
            "NewlyBlockedImports" if queue == "landing" else "UnknownWork": workload["blocked"],
        }
        dimensions = [
            {"Name": "ClusterName", "Value": cluster},
            {"Name": "Queue", "Value": queue},
        ]
        for name, value in values.items():
            points.append(
                {
                    "MetricName": name,
                    "Dimensions": dimensions,
                    "Timestamp": now,
                    "Value": value,
                    "Unit": "Seconds" if name.endswith("Seconds") else "Count",
                }
            )
    return points
