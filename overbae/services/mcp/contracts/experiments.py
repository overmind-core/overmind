from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import Field, field_validator

from overbae.services.mcp.contracts.common import MCPModel, ResourceLinkContract
from overbae.services.research_trigger_contract import (
    ExternalEvent,
    TriggerConfiguration,
    TriggerMutation,
)


class InspectExperiment(MCPModel):
    experiment: UUID
    revision: int | None = Field(default=None, ge=1)
    run: UUID | None = None
    plan: bool = False
    automation: bool = False
    evidence_fire: UUID | None = None
    evidence_cursor: int = Field(default=0, ge=0)
    decisions: bool = False
    operator: bool = False
    after: int = Field(default=0, ge=0)
    cursor: UUID | None = None
    page_size: int = Field(default=100, ge=1, le=100)
    parameters: dict = Field(default_factory=dict)
    reuse_run: UUID | None = None
    rerun_from: list[str] = Field(default_factory=list, max_length=100)
    node: str | None = Field(default=None, max_length=600)
    file: str | None = Field(default=None, max_length=255)
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=8000, ge=1, le=16000)


class ExperimentReceipt(MCPModel):
    experiment: dict


class SaveExperimentSource(MCPModel):
    experiment: UUID
    expected_version: int = Field(ge=1)
    node: str = Field(min_length=1, max_length=600)
    files: dict[str, str] = Field(min_length=1, max_length=100)
    manifest: dict
    request_key: str = Field(min_length=1, max_length=100)


class PreviewExperimentCell(MCPModel):
    experiment: UUID
    revision: int = Field(ge=1)
    node: str = Field(min_length=1, max_length=600)
    step: str = Field(min_length=1, max_length=64)
    parameters: dict | None = None
    preview_rows: int = Field(default=100, ge=1, le=1000)
    reuse_run: UUID | None = None
    request_key: str = Field(min_length=1, max_length=100)


class StartExperimentRun(MCPModel):
    experiment: UUID
    revision: int = Field(ge=1)
    plan_fingerprint: str = Field(min_length=64, max_length=64)
    parameters: dict = Field(default_factory=dict)
    reuse_run: UUID | None = None
    rerun_from: list[str] = Field(default_factory=list, max_length=100)
    request_key: str = Field(min_length=1, max_length=48)
    operator: Literal["suggest", "remediate"] | None = None


class RetainedTriggerCreate(MCPModel):
    request_key: str = Field(min_length=1, max_length=128)
    kind: Literal["schedule", "failing_traces"]
    instruction: str
    every_hours: int | None = None
    max_sends: int | None = None
    capability: UUID | None = None
    threshold: int | None = None


class ConfigureExperimentTrigger(MCPModel):
    experiment: UUID
    operation: Literal["create", "update", "disable"]
    trigger: UUID | None = None
    payload: dict

    @field_validator(
        "payload", mode="plain", json_schema_input_type=TriggerMutation | RetainedTriggerCreate
    )
    @classmethod
    def retained_wire_input(cls, value):
        # Receipt lookup precedes current-schema parsing and default resolution.
        if not isinstance(value, dict):
            raise ValueError("Supply a trigger mutation object")
        return value


class SubmitExperimentEvent(ExternalEvent):
    experiment: UUID


class TriggerReceipt(MCPModel):
    id: UUID
    experiment: UUID
    version: int
    kind: Literal["schedule", "failing_traces", "dataset", "api", "integration"]
    target: Literal["investigate", "wake", "run"]
    instruction: str
    every_hours: int | None
    capability: UUID | None
    threshold: int | None
    max_sends: int | None
    max_spend_credits: Decimal | None = None
    configuration: TriggerConfiguration
    enabled: bool
    sends: int
    next_at: datetime
    last_sent_at: datetime | None
    disabled_at: datetime | None
    note: str
    created_at: datetime


class EventReceipt(MCPModel):
    event_id: UUID
    state: Literal["received", "processed"]
    received_at: datetime
    inspect: str


class AutomationReceipt(MCPModel):
    trigger: TriggerReceipt | None = None
    event: EventReceipt | None = None
    resource: ResourceLinkContract
