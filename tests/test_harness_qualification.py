import pytest

from tests.harness.qualification import CORRECTNESS, SCENARIOS, Campaign, qualify

pytestmark = pytest.mark.covers("measured-facts")


def campaign():
    runs, baselines = [], []
    for scenario, count in SCENARIOS.items():
        for index in range(count):
            run = {
                "id": f"{scenario}-{index}",
                "build": "candidate",
                "scenario": scenario,
                "conditions": "frozen-input-provider-and-concurrency",
                "evidence": "retained.json",
                "controller_state": "completed",
                "verified": True,
                "manual_repairs": 0,
                "acceptance_fingerprint": "acceptance",
                "frozen_acceptance_fingerprint": "acceptance",
                "model_calls": 3,
                "input_tokens": 100,
                "elapsed_seconds": 10,
                "duplicate_effects": 0,
                "unchanged_poll_calls": 0,
                "repeated_contract_reads": 0,
            }
            runs.append(run)
            if scenario in {"edit", "export", "transform"}:
                baselines.append(
                    {
                        **run,
                        "id": f"baseline-{run['id']}",
                        "build": "baseline",
                        "input_tokens": 300,
                        "elapsed_seconds": 40,
                    }
                )
    return Campaign.model_validate(
        {
            "build": "candidate",
            "runs": runs,
            "baselines": baselines,
            "checks": {
                key: {"build": "candidate", "status": "passed", "evidence": "tests.log"}
                for key in CORRECTNESS
            },
            "telemetry_overhead": {"value": 0.01, "evidence": "overhead.json"},
        }
    )


@pytest.mark.parametrize(
    "fault",
    [
        "pending_review",
        "changed_acceptance",
        "manual_repair",
        "missing_usage",
        "missing_execution_audit",
        "duplicate_run",
        "extra_calls",
        "different_conditions",
        "old_build",
    ],
)
def test_incomplete_or_unmatched_evidence_cannot_qualify(fault):
    evidence = campaign()
    assert qualify(evidence)["complete"]
    run = evidence.runs[0]
    if fault == "pending_review":
        run.controller_state = "running"
    elif fault == "changed_acceptance":
        run.acceptance_fingerprint = "weakened"
    elif fault == "manual_repair":
        run.manual_repairs = 1
    elif fault == "missing_usage":
        run.input_tokens = None
    elif fault == "missing_execution_audit":
        run.duplicate_effects = None
        run.unchanged_poll_calls = None
        run.repeated_contract_reads = None
    elif fault == "duplicate_run":
        evidence.runs[1].id = run.id
    elif fault == "extra_calls":
        run.model_calls = 4
    elif fault == "different_conditions":
        run.conditions = "different-provider"
    else:
        evidence.checks["verification"].build = "old"
    assert not qualify(evidence)["complete"]


def test_missing_scenarios_and_measurements_remain_unqualified():
    evidence = Campaign(build="candidate", checks={}, runs=[])
    result = qualify(evidence)
    assert not result["complete"]
    assert result["gates"]["live_training"] == "unqualified"
    assert result["gates"]["telemetry_overhead"] == "unqualified"


def test_missing_audit_does_not_hide_a_known_failed_attempt():
    evidence = campaign()
    evidence.runs[0].controller_state = "failed"
    evidence.runs[0].duplicate_effects = None
    assert qualify(evidence)["gates"]["live_edit"] == "failed"
