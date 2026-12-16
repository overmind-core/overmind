from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class GraphCitation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    snapshot: UUID | None = Field(
        default=None,
        description="Pin the cited facts to a retained context snapshot. Omit for a claim about current conditions.",
    )
    reference: str = Field(min_length=3, max_length=304)
    fingerprint: str = Field(pattern="^[0-9a-f]{64}$")


class GraphStatement(BaseModel):
    model_config = ConfigDict(extra="forbid")

    supersedes: UUID | None = None
    subject: str = Field(min_length=3, max_length=304)
    claim: str = Field(min_length=1, max_length=4000)
    limitations: str = Field(default="", max_length=2000)
    evidence: list[GraphCitation] = Field(min_length=1, max_length=16)
