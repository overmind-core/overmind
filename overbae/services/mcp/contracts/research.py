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
        description="Decision on an access request or a benchmark draft. For an access request, true opens the workspace network for the current request. For a benchmark draft (a user_question carrying eval_set_draft), true saves the drafted eval set as proposed; anything else rejects it and saves nothing. Omit for an ordinary question.",
    )
    request_key: str = Field(min_length=1, max_length=48)


class QualifyResearch(MCPModel):
    assignment: UUID
    artifact: UUID
    cell: UUID
    request_key: str = Field(min_length=1, max_length=100)
    positive: str = Field(default="1", max_length=100)
    negative: str = Field(default="0", max_length=100)
