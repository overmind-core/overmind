from typing import Literal
from uuid import UUID

from pydantic import Field, field_validator

from agent_runtime.contracts import Contract

MAX_EVALUATION_PARTICIPANTS = 8


class Participant(Contract):
    key: str = Field(
        pattern=r"^[a-z][a-z0-9-]{0,47}$", json_schema_extra={"not": {"const": "prepare"}}
    )
    name: str = Field(min_length=1, max_length=255)
    kind: Literal["foundation", "trained", "external"]
    model: str | None = None
    job: UUID | None = Field(
        default=None,
        description=(
            "Saved training job in this project. With kind=trained, evaluates its retained "
            "trained checkpoint; with kind=foundation, evaluates that job's unchanged base "
            "model. Model identity comes from the job, not a similar catalogue model. "
            "The job base is not necessarily a parent-initialized trial's initial checkpoint."
        ),
    )
    served_model: str | None = None

    @field_validator("key")
    @classmethod
    def available_key(cls, value):
        if value == "prepare":
            raise ValueError("The participant key prepare is reserved for provider preparation")
        return value


class PromptParticipant(Participant):
    instructions: str = Field(default="", max_length=8000)


class InferenceSettings(Contract):
    context_length: int = Field(default=8192, ge=128, le=131072, strict=True)
    batch_size: int = Field(default=64, ge=1, le=256, strict=True)
    padded_tokens: int = Field(default=32768, ge=128, le=262144, strict=True)
    concurrency: int = Field(default=8, ge=1, le=16, strict=True)
