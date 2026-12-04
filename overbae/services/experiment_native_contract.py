from typing import Literal
from uuid import UUID

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import Field, model_validator

from agent_runtime.contracts import Contract
from overbae.services.experiment_settings import ServingCheck


class Connectors(Contract):
    pass


class TraceImport(Contract):
    connector: UUID
    request_key: str = Field(min_length=1, max_length=128)
    max_pages: int = Field(default=100, ge=1, le=1000)


class TraceDataset(Contract):
    sync: UUID
    name: str = Field(min_length=1, max_length=255)
    intent: Literal["train", "eval", "explore"] = "explore"


class DataCheck(Contract):
    source_cell: UUID
    row_schema: dict = Field(min_length=1)
    minimum_rows: int = Field(default=1, ge=0)

    @model_validator(mode="after")
    def valid_schema(self):
        try:
            Draft202012Validator.check_schema(self.row_schema)
        except SchemaError as exc:
            raise ValueError("Supply a valid row JSON schema") from exc
        return self


class DataExport(Contract):
    source_cell: UUID
    format: Literal["parquet", "jsonl"] = "parquet"


class DeploymentCheck(Contract):
    deployment: UUID
    checks: list[ServingCheck] = Field(min_length=1, max_length=10)

    @model_validator(mode="after")
    def explicit_checks(self):
        for check in self.checks:
            if bool(check.messages) == bool(check.decisions):
                raise ValueError("Each check needs either messages or decisions")
            try:
                Draft202012Validator.check_schema(check.response_schema)
            except SchemaError as exc:
                raise ValueError("Supply a valid deployment response schema") from exc
        return self


class PerformanceWorkload(Contract):
    sample_size: int = Field(default=16, ge=1, le=64)
    repetitions: int = Field(default=3, ge=1, le=10)
    concurrency: int = Field(default=1, ge=1, le=16)
    seed: int = Field(default=42, ge=0, le=4294967295)
    questions_per_request: int = Field(default=1, ge=1, le=16)
    amortization_decisions: int = Field(default=1000000, ge=1, le=1000000000000)


class ServingPerformance(Contract):
    evaluation: UUID
    name: str = Field(min_length=1, max_length=255)
    request_key: str = Field(min_length=1, max_length=128)
    workload: PerformanceWorkload = Field(default_factory=PerformanceWorkload)


READS = {
    "list_connectors": (
        Connectors,
        "List configured trace providers in this project without credentials.",
    )
}
WRITES = {
    "import_traces": (
        TraceImport,
        "Import a provider backfill through native connector adapters. Retains a sync receipt and exact trace selection. Refuses incomplete imports at the page limit.",
    ),
    "create_trace_dataset": (
        TraceDataset,
        "Land a completed import's exact trace selection as a registered dataset and immutable source cell.",
    ),
    "check_data": (
        DataCheck,
        "Validate all rows of an exact cell. Retain the check report; failed checks block downstream execution.",
    ),
    "export_data": (
        DataExport,
        "Retain verified dataset bytes as an artifact. Does not modify the source.",
    ),
    "verify_deployment": (
        DeploymentCheck,
        "Check the connected deployment using native inference requests and JSON response contracts.",
    ),
    "measure_serving": (
        ServingPerformance,
        "Create a native decision performance run from a qualified native evaluation, measuring serving time and cost.",
    ),
}
