import json
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    Json,
    WithJsonSchema,
    field_validator,
    model_validator,
)


class AdapterRecipe(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    type: Literal["Lora"] = "Lora"
    lora_r: int = Field(default=16, ge=1, le=256)
    lora_alpha: int = Field(default=32, ge=2, le=512)
    lora_dropout: float = Field(default=0, ge=0, lt=1)
    lora_trainable_modules: Literal["all-linear"] = "all-linear"

    @model_validator(mode="after")
    def supported_adapter(self):
        if self.lora_r & (self.lora_r - 1) or self.lora_alpha != 2 * self.lora_r:
            raise ValueError("Adapter rank must be a power of two and alpha must be twice rank")
        return self


class RecipeEarlyStopping(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    min_delta: float = Field(default=0.001, ge=0)
    patience: int = Field(default=2, ge=1, le=100)
    warmup_checks: int = Field(default=2, ge=0, le=100)


class RecipeGeneration(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    kind: Literal["classification", "exact_match", "json_schema", "json_fields", "tool_calls"]
    labels: list[str] | None = None
    sample: int = Field(default=32, ge=1, le=10000)
    max_new_tokens: int = Field(default=128, ge=1, le=4096)
    normalization: Literal["none", "strip", "strip_thinking"] = "strip"
    schema_: Annotated[Json[dict], WithJsonSchema({"type": "string"})] | None = Field(
        default=None,
        alias="schema",
        description="JSON Schema encoded as a JSON string for json_schema checks; otherwise null.",
    )
    fields: list[str] | None = None

    @field_validator("schema_", mode="before")
    @classmethod
    def encode_schema(cls, value):
        return json.dumps(value, allow_nan=False) if isinstance(value, dict) else value


class RecipeMonitoring(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    mode: Literal["adaptive", "steps", "epoch", "off"] | None = None
    initial: bool | None = Field(
        default=None,
        description=(
            "For chat training, enables the initial monitoring check. For native decision "
            "training, derived from pre_training_baseline; set that field instead."
        ),
    )
    final: bool | None = None
    loss_sample: int | None = Field(default=None, ge=1, le=1000000)
    train_sample: int | None = Field(default=None, ge=0, le=1000000)
    seed: int | None = Field(default=None, ge=0, le=2**32 - 1)
    interval_steps: int | None = Field(default=None, ge=1, le=100000000)
    target_seconds: float | None = Field(default=None, ge=1, le=86400)
    overhead_fraction: float | None = Field(default=None, ge=0.001, le=0.9)
    max_checks: int | None = Field(default=None, ge=1, le=100)
    generation_every: int | None = Field(default=None, ge=1, le=100)
    generation: RecipeGeneration | None = None
    selection: Literal["last", "development_loss", "generation"] | None = None
    early_stopping: RecipeEarlyStopping | None = None
    failure_policy: Literal["continue", "stop"] | None = None


class TrainingRecipe(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    seed: int | None = Field(default=None, ge=0, le=2**32 - 1)
    batch_size: int | None = Field(default=None, ge=1, le=256)
    context_length: int | None = Field(default=None, ge=4096)
    n_epochs: int | None = Field(default=None, ge=1, le=1000)
    max_steps: int | None = Field(default=None, ge=1, le=100000000)
    learning_rate: float | None = Field(default=None, gt=0, le=0.01)
    warmup_ratio: float | None = Field(default=None, ge=0, lt=1)
    weight_decay: float | None = Field(default=None, ge=0, le=1)
    packing: bool | None = None
    pre_training_baseline: bool | None = Field(
        default=None,
        description=(
            "Native decision training only; defaults to true and determines monitoring.initial. "
            "Must be null for chat SFT."
        ),
    )
    head_width: int | None = Field(default=None, ge=64, le=4096, multiple_of=16)
    head_learning_rate: float | None = Field(default=None, ge=1e-7, le=0.01)
    training_type: AdapterRecipe | None = None
    monitoring: RecipeMonitoring | None = None

    @classmethod
    def resolve(cls, defaults, overrides):
        values = {**defaults, **overrides}
        for field in ("monitoring", "training_type"):
            if field in overrides and overrides[field] is not None:
                values[field] = {**(defaults.get(field) or {}), **overrides[field]}
        adapter = overrides.get("training_type") or {}
        if "lora_r" in adapter and "lora_alpha" not in adapter:
            # Alpha follows a stated rank: the default alpha belongs to the default rank.
            values["training_type"]["lora_alpha"] = 2 * adapter["lora_r"]
        return cls.model_validate(values).model_dump(exclude_none=True, by_alias=True)

    @field_validator("batch_size")
    @classmethod
    def supported_batch(cls, value):
        if value is not None and value & (value - 1):
            raise ValueError("Batch size must be a power of two")
        return value


class CampaignBudget(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    max_cost_usd: float | None = Field(
        default=None,
        gt=0,
        le=1000000,
        description="Optional ceiling for manually configured training campaigns.",
    )
    max_seconds: int = Field(ge=60, le=604800)
    max_trials: int = Field(ge=1, le=32)
    max_decisions: int = Field(ge=1, le=64)
    evaluation_reserve_usd: float = Field(default=0, ge=0)
    max_concurrent_trials: int = Field(default=2, ge=1, le=4)


class GenerationQualification(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["tool_calls", "rouge"]
    max_new_tokens: int = Field(default=256, ge=1, le=4096)


class RecipeConstraints(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_model: str | None = None
    hyperparameters: TrainingRecipe = Field(default_factory=TrainingRecipe)


class CampaignSupervision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: Literal["trial", "search"] = "search"
    authority: Literal["observe", "act"] = "act"
    controls: list[
        Literal[
            "checkpoint",
            "evaluate",
            "finish",
            "cancel",
            "set_learning_rate",
            "set_clip_norm",
            "rollback",
        ]
    ] = Field(
        default_factory=lambda: [
            "checkpoint",
            "evaluate",
            "finish",
            "cancel",
            "set_learning_rate",
            "set_clip_norm",
            "rollback",
        ]
    )

    @model_validator(mode="after")
    def unique_controls(self):
        if len(self.controls) != len(set(self.controls)):
            raise ValueError("Supervision controls must be distinct")
        return self


class CampaignRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_key: str = Field(min_length=1, max_length=100)
    task: str = Field(min_length=1, max_length=12000)
    train_cell: UUID
    development_cell: UUID
    final_cell: UUID | None = None
    allowed_models: list[str] = Field(min_length=1, max_length=32)
    fixed_recipe: RecipeConstraints = Field(
        default_factory=RecipeConstraints,
        description="Explicit user constraints only. Put the agent's selected starting recipe in defaults so it can be revised after observations.",
    )
    defaults: TrainingRecipe = Field(
        default_factory=TrainingRecipe,
        description="Editable starting recipe; later trial proposals may change these values.",
    )
    budget: CampaignBudget
    metric: str = Field(
        min_length=1,
        max_length=100,
        description="Exact key or JSON Pointer in retained development check metrics. Native decision and chat loss is /eval_loss. decision_cross_entropy is an objective and development_loss is a checkpoint selection policy; neither is a measured metric key.",
    )
    direction: Literal["minimize", "maximize"]
    qualification: GenerationQualification | None = Field(
        default=None,
        description="Chat training only, and required there once final data is reserved: how "
        "the final model is qualified. Decision training takes none.",
    )

    @field_validator("metric")
    @classmethod
    def observed_metric(cls, value):
        if value.lstrip("/") in {"development_loss", "decision_cross_entropy"}:
            raise ValueError("Use /eval_loss for measured native development loss")
        return value


class TrialProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    name: str = Field(min_length=1, max_length=200)
    base_model: str
    hyperparameters: TrainingRecipe = Field(
        description="Overrides editable campaign defaults. Explicit null removes an inherited setting; omitted fields retain it."
    )
    rationale: str = Field(min_length=1, max_length=8000)
    procedure: Literal["platform", "authored"] = "platform"
    implementation: str = Field(default="", max_length=12000)
    program: UUID | None = None
    parent_trial: UUID | None = None
    initialization: Literal["base", "parent_weights", "parent_encoder"] = "base"
    allocation_usd: float | None = Field(
        default=None,
        gt=0,
        description="Optional ceiling for manually configured training trials.",
    )
    max_seconds: int = Field(ge=60, le=86400)

    @model_validator(mode="after")
    def authored_hypothesis(self):
        if self.program is not None and self.procedure != "authored":
            raise ValueError("A retained program requires an authored procedure")
        if self.procedure == "authored" and not self.implementation.strip():
            raise ValueError("An authored procedure requires an implementation hypothesis")
        return self


class TrainingInspection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["data", "program", "events", "artifact", "runtime", "development", "predictions"]
    role: Literal["train", "development"] = "train"
    trial: UUID | None = None
    check: UUID | None = None
    path: str | None = Field(default=None, max_length=255)
    query: str | None = Field(default=None, min_length=1, max_length=200)
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=8000)


class TrainingDiagnostic(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    source: str = Field(min_length=1, max_length=24000)
    hypothesis: str = Field(min_length=1, max_length=2000)
    max_seconds: int = Field(default=60, ge=10, le=180)


class InvestigationHypothesis(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    question: str = Field(min_length=1, max_length=2000)
    mechanism: str = Field(min_length=1, max_length=2000)
    alternatives: list[str] = Field(min_length=1, max_length=5)
    prediction: str = Field(min_length=1, max_length=2000)
    comparison: str = Field(min_length=1, max_length=2000)
    falsification: str = Field(min_length=1, max_length=2000)
    recovery: str = Field(min_length=1, max_length=2000)


class CampaignControl(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    execution: UUID
    expected_revision: int = Field(ge=0)
    operation: Literal[
        "set_learning_rate",
        "set_clip_norm",
        "evaluate",
        "checkpoint",
        "finish",
        "cancel",
        "rollback",
    ]
    checkpoint: UUID | None = None
    value: float | None = None
    metric: str | None = Field(default=None, max_length=128)


class InvestigationConclusion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    investigation: UUID
    outcome: Literal["supported", "contradicted", "inconclusive", "invalid"]
    findings: str = Field(min_length=1, max_length=4000)
    next_action: str = Field(min_length=1, max_length=2000)


class CampaignDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["inspect", "diagnose", "trial", "control", "conclude", "wait", "finish"] = (
        Field(
            description="inspect reads evidence; diagnose runs a CPU program; trial starts training; "
            "control changes an active execution; conclude records an investigation outcome; "
            "wait awaits active work; finish selects and ends the campaign."
        )
    )
    proposal: TrialProposal | None = Field(
        description="Required for trial; null for other actions."
    )
    inspection: TrainingInspection | None = None
    diagnostic: TrainingDiagnostic | None = None
    hypothesis: InvestigationHypothesis | None = Field(
        default=None,
        description="Required for diagnose, a follow-up trial, or numeric live control unless "
        "continuing an open investigation. Include the observed problem, prediction and comparison.",
    )
    investigation: UUID | None = Field(
        default=None,
        description="Continue an open investigation in this campaign instead of supplying hypothesis.",
    )
    control: CampaignControl | None = None
    conclusion: InvestigationConclusion | None = None
    rationale: str = Field(min_length=1, max_length=8000)
    evidence: list[str] = Field(
        min_length=1,
        max_length=64,
        description="Exact prefixed references from training.inspect.evidence_references, including "
        "retained development comparisons within the same research assignment.",
    )


class ResearchCampaignDecision(CampaignDecision):
    @classmethod
    def model_json_schema(cls, **kwargs):
        return execution_schema(super().model_json_schema(**kwargs))


def research_schema(contract):
    return execution_schema(contract.model_json_schema())


def execution_schema(schema):
    """Shared manual training ceilings are not agent inputs."""
    for name, fields in {
        "CampaignBudget": {"max_cost_usd", "evaluation_reserve_usd"},
        "TrialProposal": {"allocation_usd"},
    }.items():
        definition = next(
            (
                value
                for value in [schema, *schema.get("$defs", {}).values()]
                if value.get("title") == name
            ),
            None,
        )
        if definition:
            for field in fields:
                definition["properties"].pop(field, None)
            definition["required"] = [
                key for key in definition.get("required", []) if key not in fields
            ]
    return schema
