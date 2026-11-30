from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from agent_runtime.contracts import Contract
from sandbox import packages

ValueType = Literal["data", "model", "predictions", "scores", "program", "artifact"]


class ComponentPorts(Contract):
    inputs: dict[str, ValueType] = Field(default_factory=dict, max_length=20)
    outputs: dict[str, ValueType] = Field(min_length=1, max_length=20)


class Port(Contract):
    type: ValueType = "artifact"
    schema_: dict = Field(default_factory=dict, alias="schema")


class ComponentDefinition(Contract):
    runtime: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    files: dict[str, str] = Field(min_length=1, max_length=100)
    entrypoint: str
    inputs: dict[str, Port] = Field(default_factory=dict, max_length=20)
    outputs: dict[str, Port] = Field(min_length=1, max_length=20)
    parameters: dict = Field(
        default_factory=lambda: {"type": "object", "additionalProperties": False}
    )
    limits: dict = Field(default_factory=dict)


class CandidateDefinition(Contract):
    model_config = {
        "json_schema_extra": {
            "allOf": [
                {
                    "if": {"properties": {"kind": {"enum": ["catalogue", "agent"]}}},
                    "then": {"required": ["model"], "properties": {"model": {"minLength": 1}}},
                },
                {
                    "if": {"properties": {"kind": {"const": "component"}}},
                    "then": {
                        "required": ["component"],
                        "properties": {"component": {"type": "string"}},
                    },
                },
                {
                    "if": {"properties": {"kind": {"const": "checkpoint"}}},
                    "then": {
                        "required": ["job"],
                        "properties": {"job": {"type": "string", "format": "uuid"}},
                    },
                },
            ]
        }
    }
    kind: Literal["catalogue", "agent", "component", "checkpoint"]
    model: str = Field(default="", max_length=255)
    system_prompt: str = Field(default="", max_length=32000)
    reasoning_effort: str | None = None
    strategy: Literal["single_completion", "replay"] = "single_completion"
    max_steps: int = Field(default=8, ge=1, le=40)
    max_tokens: int = Field(default=2048, ge=16, le=32768)
    component: UUID | None = None
    parameters: dict = Field(default_factory=dict)
    job: UUID | None = Field(
        default=None,
        description="For a checkpoint candidate, the completed training job in this project. The platform pins its reload-verified published checkpoint.",
    )
    checkpoint_identity: str | None = Field(
        default=None,
        min_length=64,
        max_length=64,
        pattern=r"^[0-9a-f]{64}$",
        description="Optional exact checkpoint identity; reject publication if the job publishes a different checkpoint.",
    )
    input_schema: dict = Field(default_factory=dict)
    output_schema: dict = Field(default_factory=dict)

    @model_validator(mode="after")
    def implementation(self):
        if self.kind != "component" and self.parameters:
            raise ValueError(
                "Parameters apply to component candidates; use the declared inference settings for catalogue candidates"
            )
        if self.kind in {"catalogue", "agent"} and not self.model:
            raise ValueError("A catalogue model identity is required")
        if self.kind == "component" and self.component is None:
            raise ValueError("A retained execution component is required")
        if self.kind == "checkpoint" and self.job is None:
            raise ValueError("A completed training job is required")
        if self.kind != "checkpoint" and (
            self.job is not None or self.checkpoint_identity is not None
        ):
            raise ValueError("Training job references apply only to checkpoint candidates")
        return self


class SuiteDefinition(Contract):
    eval_set: UUID
    input_schema: dict = Field(default_factory=dict)
    output_schema: dict = Field(default_factory=dict)
    judge_model: str = Field(default="", max_length=255)
    minimum_score: float | None = Field(default=None, ge=0, le=1)
    require_complete: Literal[True] = True


class AssetRequest(Contract):
    operation: Literal["list", "inspect", "publish"]
    kind: Literal["candidate", "component", "suite"] | None = None
    asset: UUID | None = None
    name: str = Field(default="", max_length=255)
    definition: dict = Field(default_factory=dict)
    parent: UUID | None = None
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=100)


class PredictionRequest(Contract):
    operation: Literal["run", "inspect", "resume", "cancel"]
    candidate: UUID | None = None
    cell: UUID | None = None
    prediction_set: UUID | None = None


class ScoreRequest(Contract):
    operation: Literal["run", "native", "inspect", "cancel"]
    prediction_set: UUID | None = None
    suite: UUID | None = None
    evaluation: UUID | None = None
    participant: str = Field(default="", max_length=48)


class ComponentRequest(Contract):
    operation: Literal["run", "validate"]
    component: UUID | None = None
    inputs: dict = Field(default_factory=dict)
    parameters: dict = Field(default_factory=dict)
    schema_: dict = Field(default_factory=dict, alias="schema")


def component_authoring_contract():
    return {
        "publish_tool": "asset",
        "definition_schema": ComponentDefinition.model_json_schema(),
        "runtime": packages.runtime_id(),
        "command": [
            "python",
            "<entrypoint>",
            "<inputs.jsonl>",
            "<outputs.jsonl>",
            "<parameters.json>",
        ],
        "input_record": {"port": "declared input name", "value": "JSON value matching its schema"},
        "output_record": {
            "port": "declared output name",
            "value": "JSON value matching its schema",
        },
        "records": "Exactly one JSONL record per named port; produce every output exactly once.",
        "dataset_input": "An array of records with index, input, expected_output and retained extra fields.",
        "max_port_bytes": 4 * 1024 * 1024,
        "isolation": "No credentials or network. Use Workshop packages for larger streamed datasets.",
    }
