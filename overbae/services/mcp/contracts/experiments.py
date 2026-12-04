"""Strict contracts for the experiment MCP tools."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import Field, model_validator

from overbae.services.mcp.contracts.common import JobReceipt, MCPModel, ResourceLinkContract

FLOW = "{parameters, outputs, nodes}; inspect_experiment catalog=true describes stages."


class ExperimentContract(MCPModel):
    id: str
    name: str
    objective: str
    version: int = Field(description="The newest revision; 0 before the first save.")
    running: bool
    runs: int
    last_run: dict[str, Any] | None = None
    created_at: str
    updated_at: str


class CreateExperimentInput(MCPModel):
    name: str = Field(
        default="", max_length=255, description="Blank uses the objective's first line."
    )
    objective: str = Field(default="", max_length=20_000)
    flow: dict[str, Any] | None = Field(default=None, description=FLOW)
    message: str = Field(
        default="", max_length=20_000, description="Starts the experiment's Console agent."
    )
    request_key: str = Field(min_length=1, max_length=128)


class ExperimentOutput(MCPModel):
    summary: str = Field(min_length=1, max_length=240)
    experiment: ExperimentContract
    resource_links: list[ResourceLinkContract]


class InspectExperimentInput(MCPModel):
    experiment: UUID
    revision: int | None = Field(default=None, ge=1)
    run: UUID | None = None
    catalog: bool = False


class InspectExperimentOutput(MCPModel):
    summary: str = Field(min_length=1, max_length=240)
    experiment: ExperimentContract
    revision: int
    flow: dict[str, Any] = Field(description=FLOW)
    problems: list[dict[str, Any]] = Field(description="What a run needs first, per stage.")
    runs: list[dict[str, Any]] = Field(description="The newest 20 runs, newest first.")
    run: dict[str, Any] | None = None
    triggers: list[dict[str, Any]]
    notes: str
    spend: dict[str, Any] = Field(
        description="Credits the ledger charged to this experiment, and the costs charged to "
        "its project but not to one experiment."
    )
    proposals: list[dict[str, Any]] = Field(description="Changes awaiting a person.")
    history: list[dict[str, Any]] = Field(
        description="The newest 20 revisions, newest first: number, note, author, the "
        "revision it restored and its changes against the one before."
    )
    catalog: list[dict[str, Any]] | None = None
    resource_links: list[ResourceLinkContract]


class StageChange(MCPModel):
    set: dict[str, Any] | None = Field(
        default=None, description="Add a stage or replace its fields."
    )
    remove: str | None = None
    parameters: list[dict[str, Any]] | None = None
    outputs: list[dict[str, Any]] | None = None

    @model_validator(mode="after")
    def one_change(self):
        given = (self.set, self.remove, self.parameters, self.outputs)
        if sum(value is not None for value in given) != 1:
            raise ValueError("Each change sets, removes, or replaces parameters or outputs.")
        return self


class ReviseExperimentInput(MCPModel):
    experiment: UUID
    expected_version: int = Field(ge=0)
    name: str | None = Field(default=None, min_length=1, max_length=255)
    notes: str | None = Field(
        default=None, max_length=20_000, description="Replaces the working notes people read."
    )
    flow: dict[str, Any] | None = Field(default=None, description=FLOW)
    changes: list[StageChange] | None = Field(default=None, max_length=50)
    restore: int | None = Field(
        default=None,
        ge=1,
        description="Save this earlier revision's flow as the new live revision.",
    )
    note: str = Field(
        default="",
        max_length=500,
        description="What this save changes, in one line; version history shows it.",
    )
    request_key: str = Field(min_length=1, max_length=128)

    @model_validator(mode="after")
    def one_form(self):
        if sum(value is not None for value in (self.flow, self.changes, self.restore)) > 1:
            raise ValueError("Give the whole flow, a list of changes or a revision to restore.")
        if (
            self.flow is None
            and self.changes is None
            and self.restore is None
            and self.name is None
            and self.notes is None
        ):
            raise ValueError("Give a name, notes, the whole flow, a list of changes or a restore.")
        return self


class DeleteExperimentInput(MCPModel):
    experiment: UUID


class ReviseExperimentOutput(MCPModel):
    summary: str = Field(min_length=1, max_length=240)
    experiment: ExperimentContract
    revision: int
    problems: list[dict[str, Any]]
    resource_links: list[ResourceLinkContract]


class RunOptions(MCPModel):
    experiment: UUID
    revision: int | None = Field(default=None, ge=1)
    parameters: dict[str, Any] = Field(default_factory=dict)
    reuse_run: UUID | None = Field(default=None, description="Reuse its unchanged stages.")
    rerun_from: list[str] = Field(default_factory=list, max_length=100)


class PlanExperimentRunOutput(MCPModel):
    summary: str = Field(min_length=1, max_length=240)
    plan: dict[str, Any]
    resource_links: list[ResourceLinkContract]


class StartExperimentRunInput(RunOptions):
    plan: str | None = Field(default=None, min_length=64, max_length=64)
    max_hours: int | None = Field(default=None, ge=1, le=168)
    request_key: str = Field(min_length=1, max_length=128)


class ExperimentRunOutput(MCPModel):
    summary: str = Field(min_length=1, max_length=240)
    run: dict[str, Any]
    job: JobReceipt
    resource_links: list[ResourceLinkContract]


class ControlExperimentRunInput(MCPModel):
    run: UUID
    action: Literal["stop", "retry"]


class ConfigureExperimentTriggerInput(MCPModel):
    experiment: UUID
    trigger: UUID | None = None
    enabled: bool = True
    kind: Literal["schedule", "failing_traces"] = "schedule"
    instruction: str = Field(default="", max_length=8000)
    hours: int = Field(default=24, ge=1, le=720)
    max_sends: int = Field(default=5, ge=1, le=100)
    max_spend_credits: Decimal | None = Field(
        default=None,
        ge=1,
        max_digits=12,
        decimal_places=2,
        description="Credits; stops unattended runs.",
    )
    capability: str | None = Field(default=None, max_length=255)
    threshold: int | None = Field(default=None, ge=1)


class ExperimentTriggerOutput(MCPModel):
    summary: str = Field(min_length=1, max_length=240)
    triggers: list[dict[str, Any]]
    resource_links: list[ResourceLinkContract]


class RunPythonInput(MCPModel):
    experiment: UUID
    code: str = Field(min_length=1, max_length=64_000)
    versions: list[UUID] = Field(
        default_factory=list, max_length=10, description="Read at data/<cell id>.parquet."
    )
    timeout: int = Field(default=120, ge=1, le=600, description="Seconds.")


class RunPythonOutput(MCPModel):
    summary: str = Field(min_length=1, max_length=240)
    ok: bool
    output: str
    error: str | None = None
    truncated: bool
    note: str | None = None


class SendExperimentMessageInput(MCPModel):
    experiment: UUID
    text: str = Field(default="", max_length=20_000)
    answer: dict[str, Any] | None = Field(default=None, description="{call, id, values}")
    request_key: str = Field(min_length=1, max_length=128)


class SendExperimentMessageOutput(MCPModel):
    summary: str = Field(min_length=1, max_length=240)
    message: dict[str, Any]
    resource_links: list[ResourceLinkContract]
