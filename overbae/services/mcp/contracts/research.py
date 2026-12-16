from uuid import UUID

from pydantic import Field

from overbae.services.mcp.contracts.common import MCPModel
from overbae.services.research_contract import ResearchRequest


class StartResearch(ResearchRequest):
    pass


class InspectResearch(MCPModel):
    assignment: UUID
    after: int = Field(default=0, ge=0)


class ResearchReceipt(MCPModel):
    assignment: dict


class StopResearch(MCPModel):
    assignment: UUID


class ResumeResearch(MCPModel):
    assignment: UUID
    request_key: str = Field(min_length=1, max_length=100)
    instructions: str = Field(min_length=1, max_length=8000)
    max_model_calls: int | None = Field(default=None, ge=1, le=1000)


class AnswerResearchQuestion(MCPModel):
    assignment: UUID
    question: UUID
    text: str = Field(min_length=1, max_length=8000)
    approved: bool | None = Field(
        default=None,
        description="For access: true opens this request’s workspace network. For eval_set_draft: true saves the proposed eval set; otherwise rejects it. Omit for ordinary questions.",
    )
    request_key: str = Field(min_length=1, max_length=48)


class QualifyResearch(MCPModel):
    assignment: UUID
    artifact: UUID
    cell: UUID
    request_key: str = Field(min_length=1, max_length=100)
    positive: str = Field(default="1", max_length=100)
    negative: str = Field(default="0", max_length=100)
