"""Strict contracts for fine-tuning and model lifecycle tools."""

from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from pydantic import Field

from overbae.services.mcp.contracts.common import (
    DatasetCellContract,
    JobReceipt,
    MCPModel,
    ResourceLinkContract,
)
from overbae.services.mcp.contracts.training_monitoring import TrainingMonitoringPolicy


class FinetuneSelectionInput(MCPModel):
    monitoring: TrainingMonitoringPolicy | None = None
    validation_dataset: str | None = None
    validation_cell: str | None = None
    validation_version: str | None = None
    validation_enabled: bool = True
    validation_split_ratio: float = Field(default=0.2, ge=0.05, le=0.5)
    split_method: Literal["random", "ordered"] = "random"
    eval_dataset: str | None = None
    eval_cell: str | None = None
    eval_version: str | None = None
    eval_set: str | None = None
    eval_incumbent_before: bool = False
    eval_incumbent_after: bool = False
    eval_model_before: bool | None = None
    eval_model_after: bool | None = None


class InspectTrainingProgressInput(MCPModel):
    job: UUID
    include_logs: bool = Field(
        default=False,
        description="Read provider log output without starting compute.",
    )
    probe: Literal["development", "training_reference", "generation"] | None = None
    check: UUID | None = Field(
        default=None, description="Optional check ID for retained example evidence"
    )
    field: str | None = Field(
        default=None,
        max_length=4096,
        description="Retained receipt JSON Pointer from collections; page objects as key/value entries or arrays as items. Append escaped keys or indices to inspect nested values. Exclusive with check/probe.",
    )
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=25, ge=1, le=100)


class InspectTrainingProgressOutput(MCPModel):
    summary: str
    progress: dict[str, Any]
    resource: ResourceLinkContract


class CancelFinetuneInput(MCPModel):
    job: UUID


class CancelFinetuneOutput(MCPModel):
    summary: str
    id: UUID
    status: str
    warning: str
    resource: ResourceLinkContract


class ControlTrainingInput(MCPModel):
    job: UUID
    operation: Literal[
        "set_learning_rate",
        "set_clip_norm",
        "checkpoint",
        "restore_checkpoint",
        "finish",
        "stop",
    ]
    arguments: dict[str, Any] = Field(
        default_factory=dict,
        description="{value} for set_learning_rate and set_clip_norm; {step} for restore_checkpoint.",
    )
    reason: str = Field(default="", max_length=1200)
    request_key: str = Field(min_length=1, max_length=128)


class ControlTrainingOutput(MCPModel):
    summary: str
    control: dict[str, Any]
    resource: ResourceLinkContract


class SetTrainingSupervisionInput(MCPModel):
    job: UUID
    enabled: bool


class SetTrainingSupervisionOutput(MCPModel):
    agent: dict[str, Any]
    resource: ResourceLinkContract


class StartTrainingCampaignInput(MCPModel):
    run: dict[str, Any] = Field(
        description="The start_finetune arguments every run shares, without request_key. "
        "Each run after the first gets the learning rate and epochs the agent plans."
    )
    trials: int = Field(ge=1, le=5, description="The most runs the campaign starts.")
    request_key: str = Field(min_length=1, max_length=128)


class TrainingCampaignOutput(MCPModel):
    summary: str
    campaign: dict[str, Any]
    resource: ResourceLinkContract


class CancelTrainingCampaignInput(MCPModel):
    campaign: UUID


class CheckFinetuneReadinessInput(FinetuneSelectionInput):
    dataset: str = Field(min_length=1, max_length=255)
    capability: str | None = Field(
        default=None, max_length=255, description="Optional capability; omit or null for none."
    )
    cell: str | None = Field(default=None, max_length=255)
    version: str | None = Field(default=None, max_length=32)


class FineTuneDatasetReadiness(MCPModel):
    id: str
    name: str
    cell: DatasetCellContract | None = None
    validation: dict[str, Any]


class FineTuneEvalDatasetReadiness(MCPModel):
    id: str
    name: str
    cell: DatasetCellContract | None = None


class FineTuneCapabilityReadiness(MCPModel):
    id: str
    name: str
    slug: str


class FineTuneEvalSetReadiness(MCPModel):
    id: str
    name: str
    capability: str | None
    active: bool
    row_count: int = Field(ge=0)


class FineTuneMatrixReadiness(MCPModel):
    ready: bool
    eval_set: FineTuneEvalSetReadiness | None = None
    rows: list[dict[str, Any]] = Field(default_factory=list, max_length=200)


class FineTuneCreditReadiness(MCPModel):
    required: bool
    available: bool


class FineTuneAssessment(MCPModel):
    technical: Literal["pass", "blocked"]
    task_suitability: Literal["unmeasured"] = "unmeasured"
    capability_linked: bool | None = None
    validation: Literal["separate_dataset", "automatic_split", "disabled"]


class CheckFinetuneReadinessOutput(MCPModel):
    monitoring: dict[str, Any] = Field(default_factory=dict)
    selection: dict[str, Any] = Field(default_factory=dict)
    training_contract: dict[str, Any] = Field(default_factory=dict)
    summary: str = Field(min_length=1, max_length=240)
    ready: bool
    assessment: FineTuneAssessment
    missing: list[str] = Field(default_factory=list, max_length=20)
    warnings: list[str] = Field(default_factory=list)
    dataset: FineTuneDatasetReadiness
    capability: FineTuneCapabilityReadiness | None = None
    eval_dataset: FineTuneEvalDatasetReadiness | None = None
    eval_set: FineTuneEvalSetReadiness | None = None
    overlap_count: int | None = Field(default=None, ge=0)
    recommendations: list[dict[str, Any]] = Field(default_factory=list, max_length=8)
    n_candidates: int = Field(ge=0)
    catalog: dict[str, list[str]]
    has_tool_calling: bool
    task_type: str | None = None
    task_type_source: str | None = None
    excluded: list[dict[str, Any]] = Field(default_factory=list, max_length=100)
    recommendation_error: str | None = Field(default=None, max_length=500)
    matrix_readiness: FineTuneMatrixReadiness
    credits: FineTuneCreditReadiness
    resource_links: list[ResourceLinkContract] = Field(max_length=4)


class EstimateFinetuneInput(FinetuneSelectionInput):
    hyperparameters: dict[str, Any] = Field(
        default_factory=dict,
        description="Model recipe. batch_size is the effective optimizer batch; do not supply gradient_accumulation_steps or per_device_train_batch_size. lora_r must be 8, 16, 32, 64, 128, 256, 320, or 512. lora_alpha is twice lora_r.",
    )
    dataset: str = Field(min_length=1, max_length=255)
    base_model: str = Field(min_length=1, max_length=255)
    n_epochs: int = Field(default=3, ge=1, le=20)
    use_lora: bool = True
    cell: str | None = Field(default=None, max_length=255)
    version: str | None = Field(default=None, max_length=32)


class FineTuneTimeEstimate(MCPModel):
    seconds: int | None = Field(default=None, ge=0)
    human: str = Field(min_length=1, max_length=80)


class EstimateFinetuneOutput(MCPModel):
    monitoring: dict[str, Any] = Field(default_factory=dict)
    forecast: dict[str, Any] | None = None
    selection: dict[str, Any] = Field(default_factory=dict)
    training_contract: dict[str, Any] = Field(default_factory=dict)
    summary: str = Field(min_length=1, max_length=240)
    cost_estimate: dict[str, Any] | None = None
    time_estimate: FineTuneTimeEstimate
    trained_tokens: int = Field(ge=0)
    cell: DatasetCellContract | None = None
    resource_links: list[ResourceLinkContract] = Field(max_length=1)


class PrepareTrainingInput(MCPModel):
    monitoring: TrainingMonitoringPolicy | None = None
    retry_failed: bool = False
    validation_cell: str | None = None
    training_type: Literal["lora", "full"] = "lora"
    dataset: str = Field(min_length=1, max_length=255)
    base_model: str = Field(min_length=1, max_length=255)
    context_length: int = Field(ge=128, le=2_000_000)
    validation_dataset: str | None = None
    cell: str | None = None


class FineTuneJobReference(JobReceipt):
    kind: Literal["finetune_job"] = "finetune_job"
    name: str


class PrepareTrainingOutput(MCPModel):
    training_job: FineTuneJobReference
    decision_job: JobReceipt | None = None
    monitoring: dict[str, Any] = Field(default_factory=dict)
    job: JobReceipt
    id: str
    state: str
    report: dict[str, Any] = Field(default_factory=dict)
    error: str = ""
    config: dict[str, Any]


class StartFinetuneInput(MCPModel):
    training_plan: UUID | None = Field(
        default=None,
        description="Optional saved training plan binding the exact train and development versions",
    )
    stage: Literal["exploratory", "pilot", "full"] = "exploratory"
    monitoring: TrainingMonitoringPolicy | None = None
    execution_limits: dict[str, Any] | None = Field(
        default=None,
        description="Give the run to the training agent within these limits: max_cost_usd, "
        "max_seconds, max_reviews, max_interventions, learning_rate [low, high], clip_norm "
        "[low, high]. Omitted fields take the defaults. Modal only; not for decision training.",
    )
    request_key: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        description="Stable client launch identity. Repeat the same request to recover its job; changed recipes are rejected.",
    )
    accepted_findings: list[str] = Field(default_factory=list, max_length=100)

    dataset: str = Field(min_length=1, max_length=255)
    base_model: str = Field(min_length=1, max_length=255)
    baseline_model: str | None = Field(
        default=None,
        min_length=1,
        max_length=255,
        description="Run-specific benchmark: codebase incumbent or ready trained serving model ID in this project. Omit for capability default.",
    )
    capability: str | None = Field(
        default=None, max_length=255, description="Optional capability; omit or null for none."
    )
    eval_dataset: str | None = Field(default=None, max_length=255)
    eval_set: str | None = Field(default=None, max_length=255)
    eval_judge_model: str = Field(default="", max_length=255)
    validation_dataset: str | None = Field(default=None, max_length=255)
    cell: str | None = Field(default=None, max_length=255)
    version: str | None = Field(default=None, max_length=32)
    eval_cell: str | None = Field(default=None, max_length=255)
    eval_version: str | None = Field(default=None, max_length=32)
    validation_cell: str | None = Field(default=None, max_length=255)
    validation_version: str | None = Field(default=None, max_length=32)
    validation_enabled: bool = True
    eval_incumbent_before: bool | None = Field(
        default=None,
        description=("Evaluate the incumbent separately alongside training; defaults off."),
    )
    eval_incumbent_after: bool = False
    eval_model_before: bool | None = Field(
        default=None,
        description="Evaluate the untouched training base model for a matched comparison; defaults on.",
    )
    eval_model_after: bool | None = None
    validation_split_ratio: float = Field(default=0.2, ge=0.05, le=0.5)
    split_method: Literal["random", "ordered"] = "random"
    name: str | None = Field(default=None, max_length=255)
    use_case: str = Field(default="", max_length=10_000)
    hyperparameters: dict[str, Any] | None = Field(
        default=None,
        description="Model recipe. batch_size is the effective optimizer batch; do not supply gradient_accumulation_steps or per_device_train_batch_size. lora_r must be 8, 16, 32, 64, 128, 256, 320, or 512. lora_alpha is twice lora_r. Native decisions accept pre_training_baseline (boolean, default true); false skips only the initial development evaluation.",
    )
    group_id: UUID | None = None


class StartFinetuneOutput(MCPModel):
    summary: str = Field(min_length=1, max_length=240)
    finetune: FineTuneJobReference
    decision_job: JobReceipt | None = None
    job: FineTuneJobReference
    cell: DatasetCellContract | None = None
    resource_links: list[ResourceLinkContract] = Field(max_length=3)


class StartDecisionJobOutput(MCPModel):
    summary: str = Field(min_length=1, max_length=240)
    decision_job: JobReceipt
    training_run: FineTuneJobReference
    cell: DatasetCellContract | None = None
    resource_links: list[ResourceLinkContract] = Field(max_length=3)


class DecisionModelsInput(MCPModel):
    pass


class DecisionTrainingModel(MCPModel):
    id: str
    name: str
    family: Literal["clef", "d3", "d1", "kev"]
    training_available: bool
    unavailable_reason: str | None
    max_context_length: int
    limits: dict[str, int]
    decision_index: float | None


class DecisionModelsOutput(MCPModel):
    models: list[DecisionTrainingModel]


class RetryDeploymentInput(MCPModel):
    deployment: str = Field(min_length=1, max_length=255)


class DeployFinetuneInput(MCPModel):
    finetune: str = Field(min_length=1, max_length=255)


class DeploymentReference(MCPModel):
    id: str
    model_id: str
    status: str
    inference_contract: str = "chat"
    inference_url: str | None = None
    resource: ResourceLinkContract


class RetryDeploymentOutput(MCPModel):
    summary: str = Field(min_length=1, max_length=240)
    deployment: DeploymentReference
    retry: JobReceipt
    resource_links: list[ResourceLinkContract] = Field(max_length=2)


class DeployFinetuneOutput(MCPModel):
    summary: str = Field(min_length=1, max_length=240)
    deployment: DeploymentReference
    job: JobReceipt
    resource_links: list[ResourceLinkContract] = Field(max_length=2)


class SetActiveModelInput(MCPModel):
    capability: str = Field(min_length=1, max_length=255)
    deployment: str | None = Field(default=None, max_length=255)


class SetActiveModelOutput(MCPModel):
    activation: JobReceipt | None = None
    summary: str = Field(min_length=1, max_length=340)
    capability: ResourceLinkContract
    active_model: DeploymentReference | None = None
    cleared: bool
    resource_links: list[ResourceLinkContract] = Field(max_length=3)


class SetBenchmarkModelInput(MCPModel):
    capability: str = Field(min_length=1, max_length=255)
    deployment: str | None = Field(default=None, max_length=255)


class SetBenchmarkModelOutput(MCPModel):
    summary: str = Field(min_length=1, max_length=240)
    capability: ResourceLinkContract
    benchmark_model: DeploymentReference | None = None
    model_id: str
    source: Literal["codebase", "trained"]
    resource_links: list[ResourceLinkContract] = Field(max_length=2)


class ScheduleNativeEvaluationInput(MCPModel):
    job: UUID
    calibration_cell: UUID
    final_cell: UUID


class NativeEvaluationOutput(MCPModel):
    summary: str
    plan: dict[str, Any]
    resource_links: list[ResourceLinkContract]
