from datetime import datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import Field, model_validator

from agent_runtime.contracts import Contract
from overbae.services.execution_mandates import ExecutionMandate
from overbae.services.integration_triggers import IntegrationRule
from overbae.services.research_contract import ResearchBudget


class EventBinding(Contract):
    kind: Literal["cell", "artifact", "asset", "campaign", "run", "value"]
    id: UUID | None = None
    fingerprint: str | None = Field(default=None, pattern="^[a-f0-9]{64}$")
    value: Any = None

    @model_validator(mode="after")
    def identity(self):
        if self.kind == "value":
            if self.id or self.fingerprint:
                raise ValueError("A value binding has no resource identity")
        elif self.id is None or self.fingerprint is None or self.value is not None:
            raise ValueError("Resource bindings require an exact ID and fingerprint")
        return self


class ExternalEvent(Contract):
    event_name: str = Field(min_length=1, max_length=100)
    occurred_at: datetime
    bindings: dict[str, EventBinding] = Field(default_factory=dict, max_length=100)
    request_key: str = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def utc_time(self):
        if (
            self.occurred_at.utcoffset() is None
            or self.occurred_at.utcoffset().total_seconds() != 0
        ):
            raise ValueError("occurred_at requires a UTC timestamp")
        return self


class TriggerConfiguration(Contract):
    mandate: ExecutionMandate
    budget: ResearchBudget = Field(default_factory=ResearchBudget)
    revision: int | Literal["current"] = "current"
    assignment: UUID | None = None
    parameters: dict = Field(default_factory=dict)
    event_parameters: dict[str, str] = Field(default_factory=dict, max_length=100)
    integration: IntegrationRule | None = None
    dataset: UUID | None = None
    event_name: str | None = Field(default=None, min_length=1, max_length=100)


class TriggerSettings(Contract):
    kind: Literal["schedule", "failing_traces", "dataset", "api", "integration"]
    target: Literal["investigate", "wake", "run"]
    instruction: str = Field(min_length=1, max_length=8000)
    every_hours: int | None = Field(default=None, ge=1, le=8760)
    max_sends: int | None = Field(default=None, ge=1)
    max_spend_credits: Decimal | None = Field(default=None, gt=0, max_digits=12, decimal_places=2)
    capability: UUID | None = None
    threshold: int | None = Field(default=None, ge=1)
    configuration: TriggerConfiguration
    enabled: bool = True

    @model_validator(mode="after")
    def bindings(self):
        configuration = self.configuration
        if (self.kind == "integration") != (configuration.integration is not None):
            raise ValueError("Integration sources require an integration rule")
        if self.kind == "integration":
            if self.target != "run":
                raise ValueError("Integration events execute saved flows")
            if not configuration.event_parameters or set(
                configuration.event_parameters.values()
            ) != {"model"}:
                raise ValueError("Bind the discovered model to a flow parameter")
        if (self.kind in {"schedule", "failing_traces", "integration"}) != (
            self.every_hours is not None
        ):
            raise ValueError("Polling triggers require an interval")
        if (self.kind == "failing_traces") != bool(self.capability and self.threshold):
            raise ValueError("Failing traces require both capability and threshold")
        if self.kind != "failing_traces" and (self.capability or self.threshold):
            raise ValueError("This source cannot configure trace detection")
        if (self.kind == "dataset") != (configuration.dataset is not None):
            raise ValueError("Dataset sources require a dataset selector")
        if (self.kind == "api") != (configuration.event_name is not None):
            raise ValueError("API sources require an event name")
        if (self.target == "wake") != (configuration.assignment is not None):
            raise ValueError("Wake targets require an exact assignment")
        if self.target == "run":
            if configuration.revision == "current" or configuration.revision < 1:
                raise ValueError("Run targets pin an exact positive revision")
            if configuration.mandate.authority != "act":
                raise ValueError("Run targets require acting authority")
        elif configuration.parameters or configuration.event_parameters:
            raise ValueError("Only run targets bind flow parameters")
        return self


class TriggerMutation(Contract):
    request_key: str = Field(min_length=1, max_length=100)
    expected_version: int | None = Field(default=None, ge=1)
    settings: TriggerSettings | None = None
