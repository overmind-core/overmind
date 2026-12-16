from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import asdict, dataclass
from statistics import mean

from overbae.models import Span

# Below this a judge's score earns a written reason; below FAIL_BELOW the span fails.
REASON_BELOW = 0.75
FAIL_BELOW = 0.5


@dataclass
class Metric:
    expectation: str
    score: float | None = None
    verdict: str = ""
    reason: str = ""
    error: str = ""
    grader: dict | None = None

    def as_dict(self, row_type: str) -> dict:
        data = asdict(self)
        if self.grader is None:
            del data["grader"]
        return {"type": row_type, **data}


def mean_of(scores) -> float | None:
    """None when nothing was scored: every metric abstained or errored."""
    scored = [score for score in scores if score is not None]
    return mean(scored) if scored else None


def mean_score(metrics: list[Metric]) -> float | None:
    return mean_of(metric.score for metric in metrics)


def score_of(span: Span) -> float | None:
    return span.eval_attributes.get("score")


def scores_of(spans: list[Span]) -> list[float]:
    return [score for span in spans if (score := score_of(span)) is not None]


def is_failing(span: Span) -> bool:
    score = score_of(span)
    return score is not None and score < FAIL_BELOW


def is_final(span: Span) -> bool:
    return "score" in span.eval_attributes


def group_by(spans: list[Span], key) -> dict[str, list[Span]]:
    groups = defaultdict(list)
    for span in spans:
        if value := key(span):
            groups[value].append(span)
    return groups


def roots_of(spans: list[Span]) -> list[Span]:
    return [span for span in spans if span.is_root]


def answers_for_capability(span: Span, trace: dict[str, Span]) -> bool:
    """The trace root, or the topmost span of a capability: the span that carries its answer."""
    if span.is_root:
        return True
    if span.capability_id is None:
        return False
    parent = trace.get(span.parent_span_id)
    return parent is None or parent.capability_id != span.capability_id


def grade_validity(metric):
    score = metric.get("score")
    if score is None or metric.get("error"):
        return "unscored"
    if type(score) not in (int, float) or not math.isfinite(score) or not 0 <= score <= 1:
        return "invalid"
    grader = metric.get("grader") or {}
    mapping = grader.get("option_values")
    if grader.get("method") == "script" and "raw_score" in grader:
        return "verified" if score == grader["raw_score"] else "invalid"
    if not isinstance(mapping, dict) or not mapping:
        return "unknown"
    if any(type(n) not in (int, float) or not math.isfinite(n) for n in mapping.values()):
        return "invalid"
    if grader.get("method") == "categorical_rubric":
        return "verified" if mapping.get(metric.get("verdict")) == score else "invalid"
    if grader.get("method") == "probability_weighted_options":
        probabilities = grader.get("probabilities")
        if (
            not isinstance(probabilities, dict)
            or not probabilities
            or not set(probabilities) <= mapping.keys()
            or any(type(p) not in (int, float) or not 0 <= p <= 1 for p in probabilities.values())
            or not math.isclose(sum(probabilities.values()), 1.0, abs_tol=1e-6)
        ):
            return "invalid"
        expected = sum(mapping[k] * p for k, p in probabilities.items())
        return "verified" if math.isclose(expected, score, abs_tol=1e-6) else "invalid"
    return "unknown"
