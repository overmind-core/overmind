"""Live scoring health over collector traces."""

from __future__ import annotations

import json

from django.utils import timezone

from overbae.services.otel_collector import list_failures

METRIC_CAP = 50


def scoring(data: dict) -> dict:
    """The live scoring part of the collector's health answer, the weakest checks first."""
    spans = int(data.get("spans") or 0)
    scored = int(data.get("scored") or 0)
    metrics = [_metric(row) for row in data.get("metrics") or []]
    metrics.sort(
        key=lambda m: next((v for v in (m["pass_rate"], m["avg_score"]) if v is not None), 1.0)
    )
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
        "metrics": metrics[:METRIC_CAP],
    }


def _metric(row: dict) -> dict:
    scored = int(row.get("scored") or 0)
    pass_rate, avg_score = row.get("passRate"), row.get("avgScore")
    return {
        "metric": str(row.get("name") or ""),
        "n": scored,
        "avg_score": avg_score,
        "pass_rate": pass_rate,
        "n_failed": round((1 - pass_rate) * scored) if pass_rate is not None else 0,
        "n_errors": 0,
        "pass_rate_delta": _delta(pass_rate, row.get("previousPassRate")),
        "avg_score_delta": _delta(avg_score, row.get("previousAvgScore")),
    }


def _delta(current: float | None, previous: float | None) -> float | None:
    if current is None or previous is None:
        return None
    return round(current - previous, 3)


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
