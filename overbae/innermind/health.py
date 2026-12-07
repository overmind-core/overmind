"""Live scoring health over collector traces."""

from __future__ import annotations

import json

from django.utils import timezone

from overbae.services.otel_collector import capability_health, list_failures


def summarize(project, capability, start, end) -> dict:
    days = max(1, int((end - start).total_seconds() // 86400) or 1)
    data = capability_health(
        project.id,
        str(capability.id) if capability is not None else "",
        days,
    )
    metrics = {}
    for metric in data.get("metrics") or []:
        name = str(metric.get("name") or "")
        scored = int(metric.get("scored") or 0)
        pass_rate = metric.get("passRate")
        metrics[name] = {
            "metric": name,
            "type": "",
            "n": scored,
            "avg_score": metric.get("avgScore"),
            "pass_rate": pass_rate,
            "n_failed": int(round((1 - (pass_rate or 0)) * scored)) if pass_rate is not None else 0,
            "n_errors": 0,
        }
    spans = int(data.get("spans") or 0)
    scored = int(data.get("scored") or 0)
    return {
        "spans": spans,
        "scored": scored,
        "abstained": 0,
        "errored": int(data.get("errors") or 0),
        "pending": max(spans - scored, 0),
        "coverage": data.get("coverage"),
        "avg_score": data.get("avgScore"),
        "pass_rate": data.get("passRate"),
        "trajectories": int(data.get("traces") or 0),
        "avg_trajectory_score": None,
        "metrics": metrics,
    }


def failures(project, capability, start, limit: int) -> list[dict]:
    since_days = max(1, int((timezone.now() - start).total_seconds() / 86400 + 0.999))
    rows = list_failures(
        project.id,
        str(capability.id) if capability is not None else "",
        since_days,
        limit,
    )
    found = []
    for row in rows:
        trace_id = str(row.get("traceId") or "")
        if not trace_id:
            continue
        found.append(
            {
                "trace_id": trace_id,
                "summary": str(row.get("summary") or ""),
                "failed": json.loads(row.get("failedScoresJson") or "[]"),
                "tools": json.loads(row.get("toolsJson") or "[]"),
            }
        )
    return found
