from typing import Literal
from uuid import UUID

from django.db import transaction
from pydantic import Field, model_validator

from agent_runtime.tool_contract import nested_schema
from overbae.core.errors import InputValidationError
from overbae.models import Dataset, NativeEvaluationPlan
from overbae.services import (
    experiment_native_contract,
    model_workflows,
    research_model_catalog,
    training_monitoring,
    training_plans,
)
from overbae.services.datasets import partition_plans, prepare, workbench
from overbae.services.datasets.workbench_requests import (
    InspectInput,
    PrepareInput,
    RunInput,
    SaveInput,
    ValidateInput,
)
from overbae.services.research_contract import Contract
from overbae.services.training_plan_contract import TrainingPlanRequest
from overbae.tasks.data_partitions import build_plan


class Catalog(Contract):
    query: str = Field(
        default="",
        max_length=200,
        description="Search model identity or display name across chat and decision models.",
    )
    family: Literal["chat", "decision"] | None = None
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=20)
    has_tool_calling: bool = False
    max_context: int | None = Field(default=None, gt=0, le=10000000)


class DatasetInspect(InspectInput):
    dataset: str = Field(min_length=1, max_length=255)


class DatasetUpdate(Contract):
    dataset: str = Field(min_length=1, max_length=255)
    name: str | None = Field(default=None, min_length=1, max_length=255)
    intent: Literal["train", "eval", "explore"] | None = None


class Job(Contract):
    kind: Literal["finetune_job", "dataset_pipeline", "data_partition", "native_evaluation"]
    id: UUID


class Progress(Contract):
    job: UUID
    probe: Literal["development", "training_reference", "generation"] | None = None
    check: UUID | None = None
    field: str | None = Field(default=None, max_length=4096)
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=25, ge=1, le=100)

    @model_validator(mode="after")
    def one_selector(self):
        if sum(value is not None for value in (self.probe, self.check, self.field)) > 1:
            raise ValueError("Choose one check, probe or receipt field")
        return self


class Holdout(Contract):
    field: str = Field(min_length=1, max_length=200)
    values: list[str | int | float | bool | None] = Field(min_length=1)
    role: Literal["train", "development", "calibration", "final"]


class Recipe(Contract):
    seed: int = Field(ge=0, le=4294967295)
    fractions: dict[Literal["train", "development", "calibration", "final"], float]
    group_by: list[str] = Field(default_factory=list, max_length=20)
    stratify_by: str | None = None
    holdouts: list[Holdout] = Field(default_factory=list, max_length=20)


class Partition(Contract):
    name: str = Field(min_length=1, max_length=255)
    request_key: str = Field(min_length=1, max_length=128)
    source_cell: UUID
    recipe: Recipe


READS = {
    **experiment_native_contract.READS,
    "get_model_catalog": (
        Catalog,
        "Find training models across chat and decision families, including Clef. Search by query, filter family, and follow next_offset. Returns exact model identities, availability, methods and limits; does not launch work.",
    ),
    "inspect_dataset_workbench": (
        DatasetInspect,
        "Inspect an approved dataset's pipelines, preparation and retained runs.",
    ),
    "get_job": (
        Job,
        "Read an existing job's state and execution evidence in this project; job ownership does not restrict inspection.",
    ),
    "inspect_training_progress": (
        Progress,
        "Read live recorded training metrics or page exact check/probe evidence.",
    ),
}
WRITES = {
    **experiment_native_contract.WRITES,
    "update_dataset": (DatasetUpdate, "Set an approved dataset's name or explicit intent."),
    "save_dataset_pipeline": (
        SaveInput,
        "Save an executable pipeline revision from a retained package.",
    ),
    "validate_dataset_pipeline": (
        ValidateInput,
        "Validate a pipeline against an approved source and pinned runtime.",
    ),
    "run_dataset_pipeline": (
        RunInput,
        "Run the validated pipeline through the native isolated execution service.",
    ),
    "prepare_dataset": (
        PrepareInput,
        "Prepare decision-training data from a transform spec. The platform writes, runs and verifies the transformation.",
    ),
    "create_data_partition": (
        Partition,
        "Create seeded, group-preserving partitions with explicit holdouts. Held-out ancestors require an identical previously verified partition recipe; strata and row-derived errors remain private.",
    ),
    "save_training_plan": (
        TrainingPlanRequest,
        "Save the task, exact inputs, evidence and training plan.",
    ),
}
OPERATIONS = {**READS, **WRITES}
# Operations whose receipt is a dataset pipeline run.
PIPELINE_RUNS = {"run_dataset_pipeline", "prepare_dataset"}


def input_schema(name):
    definitions = {}
    schema = nested_schema(OPERATIONS[name][0], definitions, name, injected=("request_key",))
    return {**schema, "$defs": definitions}


def tool_schema(allowed, *, execute=None):
    execute = set(allowed) if execute is None else set(execute)
    definitions, constraints = {}, []
    for name in sorted(allowed):
        if name not in execute:
            constraints.append(
                {
                    "if": {"properties": {"name": {"const": name}}},
                    "then": {"required": ["describe"], "properties": {"describe": {"const": True}}},
                }
            )
            continue
        arguments = input_schema(name)
        definitions.update(arguments.pop("$defs", {}))
        constraints.append(
            {
                "if": {"properties": {"name": {"const": name}, "describe": {"const": False}}},
                "then": {
                    "description": OPERATIONS[name][1],
                    "required": ["arguments"] if arguments.get("required") else [],
                    "properties": {"arguments": arguments},
                },
            }
        )
    return {
        "type": "object",
        "required": ["name"],
        "properties": {
            "name": {"type": "string", "enum": sorted(allowed)},
            "arguments": {"type": "object"},
            "describe": {"type": "boolean", "default": False},
        },
        "additionalProperties": False,
        "allOf": constraints,
        "$defs": definitions,
    }


def dataset(project, identifier):
    query = Dataset.objects.filter(project=project).select_related("active")
    try:
        identifier = UUID(str(identifier))
    except ValueError:
        query = query.filter(name=identifier)
    else:
        query = query.filter(pk=identifier)
    matches = list(query[:2])
    if len(matches) != 1:
        raise InputValidationError("Select an unambiguous dataset from this project")
    return matches[0]


def invoke(
    name,
    request,
    assignment,
    *,
    dataset=None,
    job=None,
    pipeline_runs=None,
    partitions=None,
    source=None,
    action=None,
):
    # Team contracts import this native dispatcher.
    from overbae.services import research_team

    if name in experiment_native_contract.READS or name in experiment_native_contract.WRITES:
        # Native flow adapters share the research dispatcher.
        from overbae.services import experiment_native

        return experiment_native.invoke(action, name, request, source=source)
    args = request.model_dump(exclude={"dataset"}, exclude_unset=True)
    if name == "get_model_catalog":
        return research_model_catalog.discover(request)
    if name == "inspect_dataset_workbench":
        return workbench.describe(dataset, project=assignment.project, **args)
    if name == "update_dataset":
        if not args or any(value is None for value in args.values()):
            raise InputValidationError("Supply a non-null dataset name or intent")
        with transaction.atomic():
            if action is not None:
                research_team.current_turn(action.agent)
            updated = workbench.update_dataset(dataset, **args)
        return {"dataset": str(updated.pk), "name": updated.name, "intent": updated.intent}
    if name == "save_dataset_pipeline":
        with transaction.atomic():
            if action is not None:
                research_team.current_turn(action.agent)
            return {
                "pipeline": workbench.pipeline_record(
                    workbench.save_pipeline(
                        assignment.project, assignment.created_by, dataset=dataset, **args
                    )
                )
            }
    if name == "validate_dataset_pipeline":
        return {"validation": workbench.validate_pipeline(assignment.project, **args)}
    if name == "run_dataset_pipeline":
        with transaction.atomic():
            if action is not None:
                research_team.current_turn(action.agent)
            return {
                "run": workbench.run_record(
                    workbench.submit(dataset, assignment.created_by, **args)
                )
            }
    if name == "prepare_dataset":
        return {
            "run": workbench.run_record(
                prepare.prepare(
                    dataset,
                    assignment.created_by,
                    source_cell=request.source_cell,
                    source_fingerprint=request.source_fingerprint,
                    spec=request.spec,
                    request_key=request.request_key,
                    actor=action.agent if action is not None else None,
                    author=action,
                )
            )
        }
    if name == "create_data_partition":
        with transaction.atomic():
            if action is not None:
                research_team.current_turn(action.agent)
            plan = partition_plans.request_plan(
                assignment.project,
                source_cell=source,
                **request.model_dump(exclude={"source_cell"}),
            )
            if plan.state == "queued":
                transaction.on_commit(lambda: build_plan.delay(str(plan.pk)), robust=True)
        return {
            "workflow": {"id": str(plan.pk), "kind": "data_partition", "state": plan.state},
            "progress": partition_plans.describe(plan),
        }
    if name == "save_training_plan":
        with transaction.atomic():
            if action is not None:
                research_team.current_turn(action.agent)
            plan = training_plans.save(
                assignment.project, user=assignment.created_by, **request.model_dump(mode="json")
            )
        return {
            "workflow": {"id": str(plan.pk), "kind": "training_plan", "state": plan.state},
            "progress": training_plans.describe(plan),
        }
    if name == "get_job":
        if request.kind == "dataset_pipeline":
            progress = workbench.run_record(pipeline_runs.get(pk=request.id))
        elif request.kind == "data_partition":
            progress = partition_plans.describe(partitions.get(pk=request.id))
        elif request.kind == "native_evaluation":
            evaluation = NativeEvaluationPlan.objects.get(pk=request.id, project=assignment.project)
            progress = model_workflows.describe(
                "native_evaluation",
                evaluation,
            )
            progress["phase"] = (
                "development" if evaluation.config.get("purpose") == "development" else "final"
            )
        else:
            progress = {
                "id": str(job.pk),
                "status": job.status,
                "error": job.error_message,
                "base_model": job.base_model,
                "progress": job.progress,
                "monitoring": training_monitoring.summary(job),
            }
        return {
            "kind": request.kind,
            "id": str(request.id),
            "status": progress.get("state", progress.get("status")),
            "progress": progress,
        }
    if name == "inspect_training_progress":
        paging = {"offset": request.offset, "limit": request.limit}
        progress = (
            training_monitoring.field_page(job, request.field, **paging)
            if request.field is not None
            else training_monitoring.probe_rows(job, request.probe, **paging)
            if request.probe
            else training_monitoring.examples(job, request.check, **paging)
            if request.check
            else training_monitoring.overview(job, **paging)
        )
        return {"progress": progress}
    raise InputValidationError("Unknown native research service")
