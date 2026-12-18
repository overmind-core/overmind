from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class TaskLimits(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_spend_usd: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=6)
    max_decision_spend_usd: Decimal | None = Field(
        default=None, ge=0, max_digits=12, decimal_places=6
    )
    max_steps: int | None = Field(default=None, ge=1)
    max_concurrent: int = Field(default=6, ge=1, le=6)
    operation_timeout_seconds: int = Field(default=7200, ge=60, le=604800)


class ObjectiveGrant(TaskLimits):
    families: list[Literal["read", "delegate"]] = Field(
        default_factory=lambda: ["read", "delegate"], max_length=2
    )
    deliverable: Literal[
        "answer", "proposal", "launch", "artifact", "execution", "product_verdict"
    ] = "answer"
    operations: list[Annotated[str, Field(min_length=1, max_length=64)]] | None = Field(
        default=None, max_length=200
    )
    max_children: int = Field(default=6, ge=0, le=12)
    approved_plans: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(
        default_factory=list, max_length=100
    )
    prior_protocol: str | None = Field(default=None, max_length=128)


class SourceBindings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    references: list[Annotated[str, Field(min_length=1, max_length=512)]] = Field(
        default_factory=list, max_length=200
    )


class WaitConditions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task: str | None = None
    reason: str | None = None


class ObjectiveSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: UUID
    project: UUID
    goal: str
    state: Literal["active", "waiting", "paused", "completed", "cancelled"]
    outcome: Literal["achieved", "unmet"] | None
    authority_revision: int = Field(ge=1)
    plan_revision: int = Field(ge=0)
    origin_task: UUID | None
    active_episode: UUID | None
    created_at: datetime
    completed_at: datetime | None


class NativeReference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: str = Field(min_length=1, max_length=64)
    id: UUID
    request_key: str | None = Field(default=None, max_length=255)
    fingerprint: str = Field(min_length=64, max_length=64)


class NativePermit(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    objective: UUID
    assignment_key: str | None
    assignment_revision: int | None = Field(ge=1)
    authority_revision: int = Field(ge=1)
    initiating_membership: UUID
    operation: str
    required_operations: list[str] = Field(min_length=1, max_length=100)
    ownership: Literal["owner", "observer"]
    source_fingerprint: str
    references: list[NativeReference] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def assignment_identity(self):
        if (self.assignment_key is None) != (self.assignment_revision is None):
            raise ValueError("Assignment key and revision must be supplied together")
        return self


class NativeObservation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    state: Literal[
        "running", "submission_unknown", "cancel_requested", "succeeded", "failed", "cancelled"
    ]
    result: dict = Field(default_factory=dict)
    cancellation_acknowledged: bool | None = None
    submission_acknowledged: bool | None = None
    provider_reference: str | None = Field(default=None, max_length=255)
