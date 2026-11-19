import json
import sys
from pathlib import Path
from statistics import median
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

SCENARIOS = {
    "edit": 3,
    "export": 3,
    "transform": 3,
    "benchmark": 1,
    "repair": 1,
    "training": 1,
    "restart": 1,
    "followup": 1,
}
CORRECTNESS = {
    "contracts",
    "planning",
    "execution",
    "work_once",
    "observation",
    "ownership",
    "continuity",
    "isolation",
    "verification",
    "observability",
}


class Measurement(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    evidence: str = Field(min_length=1)
    value: float = Field(ge=0)


class Run(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    id: str = Field(min_length=1)
    build: str = Field(min_length=1)
    scenario: Literal[
        "edit", "export", "transform", "benchmark", "repair", "training", "restart", "followup"
    ]
    # Includes the frozen task, sources, provider/model/tier, concurrency and warm/cold state.
    conditions: str = Field(min_length=1)
    evidence: str = Field(min_length=1)
    controller_state: str
    acceptance_fingerprint: str
    frozen_acceptance_fingerprint: str
    verified: bool
    manual_repairs: int = Field(ge=0)
    model_calls: int = Field(ge=0)
    input_tokens: int | None = Field(default=None, ge=0)
    elapsed_seconds: float | None = Field(default=None, gt=0)
    duplicate_effects: int | None = Field(default=None, ge=0)
    unchanged_poll_calls: int | None = Field(default=None, ge=0)
    repeated_contract_reads: int | None = Field(default=None, ge=0)

    def qualified(self):
        return (
            self.controller_state == "completed"
            and self.verified
            and not self.manual_repairs
            and self.acceptance_fingerprint == self.frozen_acceptance_fingerprint
            and bool(self.acceptance_fingerprint)
            and self.duplicate_effects == 0
            and self.unchanged_poll_calls == 0
        )


class Check(BaseModel):
    model_config = ConfigDict(extra="forbid")
    build: str
    evidence: str = Field(min_length=1)
    status: Literal["passed", "failed", "unqualified"]


class Campaign(BaseModel):
    model_config = ConfigDict(extra="forbid")
    build: str = Field(min_length=1)
    checks: dict[str, Check]
    runs: list[Run]
    baselines: list[Run] = Field(default_factory=list)
    telemetry_overhead: Measurement | None = None


def qualify(campaign):
    gates = {}
    for name in sorted(CORRECTNESS):
        check = campaign.checks.get(name)
        gates[name] = check.status if check and check.build == campaign.build else "unqualified"
    ids = [run.id for run in campaign.runs + campaign.baselines]
    gates["unique_runs"] = "passed" if len(set(ids)) == len(ids) else "failed"
    gates["identified_build"] = (
        "passed" if all(run.build == campaign.build for run in campaign.runs) else "failed"
    )
    for scenario, count in SCENARIOS.items():
        runs = [run for run in campaign.runs if run.scenario == scenario]
        missing_audit = any(
            run.duplicate_effects is None or run.unchanged_poll_calls is None for run in runs
        )
        gates[f"live_{scenario}"] = (
            "failed"
            if any(
                run.controller_state != "completed"
                or not run.verified
                or run.manual_repairs
                or not run.acceptance_fingerprint
                or run.acceptance_fingerprint != run.frozen_acceptance_fingerprint
                or run.duplicate_effects
                or run.unchanged_poll_calls
                for run in runs
            )
            else "unqualified"
            if missing_audit
            else "passed"
            if len(runs) >= count
            else "unqualified"
        )
        limit = {"edit": 3, "export": 6}.get(scenario)
        if limit:
            gates[f"calls_{scenario}"] = (
                "failed"
                if any(run.model_calls > limit for run in runs)
                else "passed"
                if len(runs) >= count
                else "unqualified"
            )
    gates["contract_reuse"] = (
        "failed"
        if any(run.repeated_contract_reads for run in campaign.runs)
        else "unqualified"
        if any(run.repeated_contract_reads is None for run in campaign.runs)
        else "passed"
        if campaign.runs
        else "unqualified"
    )
    for scenario in ("edit", "export", "transform"):
        candidates = [r for r in campaign.runs if r.scenario == scenario]
        comparisons = [r for r in campaign.baselines if r.scenario == scenario]
        matched = len(candidates) >= 3 and len(candidates) == len(comparisons)
        matched = matched and all(r.qualified() for r in candidates + comparisons)
        matched = matched and len({r.conditions for r in candidates + comparisons}) == 1
        for metric, factor in (("input_tokens", 0.5), ("elapsed_seconds", 1 / 3)):
            if metric == "elapsed_seconds" and scenario == "transform":
                continue
            name = f"{metric}_{scenario}"
            values = [getattr(r, metric) for r in candidates + comparisons]
            if not matched or any(v is None for v in values):
                gates[name] = "unqualified"
            else:
                aggregate = sum if metric == "input_tokens" else median
                before = aggregate(getattr(r, metric) for r in comparisons)
                after = aggregate(getattr(r, metric) for r in candidates)
                gates[name] = "passed" if before > 0 and after <= before * factor else "failed"
    overhead = campaign.telemetry_overhead
    gates["telemetry_overhead"] = (
        "unqualified" if overhead is None else "passed" if overhead.value < 0.02 else "failed"
    )
    return {"complete": all(s == "passed" for s in gates.values()), "gates": gates}


if __name__ == "__main__":
    result = qualify(Campaign.model_validate_json(Path(sys.argv[1]).read_text()))
    print(json.dumps(result, indent=2))
    sys.exit(0 if result["complete"] else 1)
