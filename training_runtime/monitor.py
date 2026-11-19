import math
import os

from training_runtime import Session


def record_check(check):
    if not os.environ.get("TRAINING_EXECUTION_DIR") or not check:
        return
    session = Session()
    identity = f"development:{check['key']}"
    if session.journal.fact(identity):
        return
    coverage = check.get("coverage", {})
    expected, evaluated = coverage.get("expected", 0), coverage.get("scored", 0)
    metrics = {
        key: value
        for key, value in check.get("metrics", {}).items()
        if type(value) in {int, float} and math.isfinite(value)
    }
    session.validation(
        check["step"],
        sample_fingerprint=check["sample_fingerprint"],
        metrics=metrics,
        coverage={
            "expected": expected,
            "evaluated": evaluated,
            "complete": check["state"] == "completed" and expected > 0 and evaluated == expected,
        },
    )
    generation = check.get("metrics", {}).get("generation")
    if generation is not None:
        expected, scored = generation["expected"], generation["scored"]
        session.validation(
            check["step"],
            sample_fingerprint=check["facts"]["generation_sample_fingerprint"],
            metrics={
                "generation/" + name: value
                for name, value in generation.items()
                if type(value) in {int, float} and math.isfinite(value)
            },
            coverage={
                "expected": expected,
                "evaluated": scored,
                "complete": check["state"] == "completed" and expected > 0 and scored == expected,
            },
        )
    session.journal.save_fact(identity, True)
