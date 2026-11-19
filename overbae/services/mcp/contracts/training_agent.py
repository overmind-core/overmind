from typing import Literal
from uuid import UUID

from pydantic import Field

from overbae.services.mcp.contracts.common import MCPModel
from overbae.services.training_campaign_contract import CampaignRequest


class StartTrainingCampaign(CampaignRequest):
    pass


class InspectTrainingCampaign(MCPModel):
    campaign: UUID


class CampaignReceipt(MCPModel):
    campaign: dict


class InspectExecution(MCPModel):
    execution: UUID
    after: int = Field(default=0, ge=0)


class ControlExecution(MCPModel):
    execution: UUID
    request_key: str = Field(min_length=1, max_length=128)
    expected_revision: int = Field(ge=0)
    operation: Literal[
        "stop", "finish", "checkpoint", "evaluate", "set_learning_rate", "set_clip_norm"
    ]
    arguments: dict = Field(default_factory=dict)
    reason: str = Field(min_length=1, max_length=4000)


class ExecutionReceipt(MCPModel):
    execution: dict
    events: list[dict]
    next_after: int


class ControlReceipt(MCPModel):
    control: dict
