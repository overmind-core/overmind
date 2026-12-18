from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
from functools import cache, cached_property
from typing import Annotated, Literal
from uuid import UUID

from django.db import transaction
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, ValidationError

from agent_runtime.tool_contract import argument_limits
from overbae.core.errors import DatasetError, InputValidationError, InvalidFieldError
from overbae.models import ManagedAgent
from overbae.services import context_graph
from overbae.services.agent_specialties import SPECIALTIES
from overbae.services.agents import decisions, receipts


def reference_identifier(*kinds):
    def parse(value):
        if isinstance(value, str):
            kind, separator, identifier = value.partition(":")
            if separator and kind in kinds:
                return identifier
        return value

    pattern = "^(" + "|".join(kinds) + r"):[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$"
    return BeforeValidator(
        parse, json_schema_input_type=UUID | Annotated[str, Field(pattern=pattern)]
    )


ActionID = Annotated[UUID, reference_identifier("action")]
CellID = Annotated[UUID, reference_identifier("cell")]
EvaluationSetID = Annotated[UUID, reference_identifier("evaluation_set", "eval_set")]
EvaluationRunID = Annotated[UUID, reference_identifier("evaluation_run", "eval_run")]
TrainingRunID = Annotated[UUID, reference_identifier("training_run", "finetune_job", "finetune")]


class OperationArgumentsError(InvalidFieldError):
    def __init__(self, error: ValidationError):
        problem = error.errors(include_input=False, include_url=False)[0]
        field = ".".join(map(str, problem["loc"]))
        super().__init__(f"{field}: {problem['msg']}", field=field, code=problem["type"])


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)


class Result(BaseModel):
    model_config = ConfigDict(extra="allow", strict=True)


@dataclass(frozen=True)
class Caller:
    project: object
    as_of: datetime
    action: object | None = None
    task: object | None = None

    @cached_property
    def lead_roles(self):
        if (
            not self.task
            or self.task.agent_id
            or "delegate" not in self.task.grant.get("families", ())
        ):
            return ()
        roles = ManagedAgent.objects.filter(
            project_id=self.project.pk, enabled=True, specialty__in=SPECIALTIES
        ).values_list("specialty", flat=True)
        return tuple(SPECIALTIES[key] for key in roles)


@cache
def parameter_constraints(model):
    schema = model.model_json_schema(by_alias=True)
    return {
        name: limits
        for name, prop in schema.get("properties", {}).items()
        if (limits := argument_limits(prop, schema.get("$defs")))
    }


@dataclass(frozen=True)
class NativeRecord:
    model: type
    cause_kind: str
    request_prefix: str

    def reference(self, pk):
        return f"{context_graph.BY_MODEL[self.model._meta.model_name].kind}:{pk}"

    def request_key(self, action_id):
        return self.request_prefix + str(action_id)


@dataclass(frozen=True)
class Operation:
    name: str
    description: str
    arguments: type[Arguments]
    handler: Callable
    result: type[Result]
    effect: Literal["read", "propose", "author"] = "read"
    audience: Literal["project", "task", "bot", "operator", "catalogue"] = "project"

    adapt: Callable | None = None
    project_saved_read: Callable | None = None
    workspace_source: Callable | None = None
    source_kinds: tuple[str, ...] = ()
    bind_source: Callable | None = None
    source_evidence: bool = True
    remote_read: bool = False
    requires_operations: tuple[str, ...] = ()
    evidence_fields: tuple[str, ...] = ()
    receipt_fields: tuple[str, ...] = ()
    receipt_collection: str | None = None

    execution: Literal["sync", "async"] = "sync"
    cancellation: Literal["unsupported", "cooperative", "physical"] | None = None
    stage_action: Callable | None = None
    start_action: Callable | None = None
    proposal_identity: Callable | None = None
    proposal_source: Callable[[dict], str] | None = None
    settle_action: Callable | None = None
    completion_event: bool = False
    cancel_action: Callable | None = None
    publish_action: Callable | None = None
    native_identity: Callable | None = None
    authority_operations: Callable | None = None
    outputs: Callable[[dict], dict[str, list[str]]] | None = None
    acceptance_validators: tuple[str, ...] = ()
    check_acceptance: Callable | None = None
    inspection_stamps: Callable | None = None
    inspect_output: Callable | None = None
    output_reader: str | None = None

    # First field identifies a receipt with a published artifact; the rest feed its output extractor.
    artifact_fields: tuple[str, ...] = ()
    output_kinds: tuple[Literal["artifact", "execution"], ...] = ()
    native_record: NativeRecord | None = None

    def __post_init__(self):
        if bool(self.source_kinds) != bool(self.bind_source) or (
            self.bind_source and self.effect != "read"
        ):
            raise ValueError(f"Source bindings need a native reader: {self.name}")
        if self.workspace_source and self.effect != "read":
            raise ValueError(f"Workspace inputs need a retained source reader: {self.name}")
        if bool(self.acceptance_validators) != bool(self.check_acceptance):
            raise ValueError(f"Incomplete acceptance contract for {self.name}")
        if self.proposal_source and (self.start_action or self.effect != "read"):
            raise ValueError("A proposal source must be a non-dispatching read")
        if self.start_action:
            boundaries = ("proposal.pinned.v1",)
            if self.execution == "async":
                boundaries += ("launch.accepted.v1",)
            object.__setattr__(
                self, "acceptance_validators", self.acceptance_validators + boundaries
            )
        if self.execution == "async" and (
            not self.start_action
            or not self.settle_action
            or not self.native_identity
            or self.cancellation is None
            or self.cancellation != "unsupported"
            and not self.cancel_action
        ):
            raise ValueError(f"Incomplete native lifecycle for {self.name}")
        if self.execution == "sync" and (
            self.settle_action or self.cancel_action or self.native_identity
        ):
            raise ValueError(f"Synchronous operation {self.name} declares native execution")

    def receipt(self, result, offset=0, limit=25):
        keys = self.receipt_fields or self.evidence_fields
        fields = {k: result[k] for k in keys if k in result}
        if self.receipt_collection and self.receipt_collection in result:
            rows = result[self.receipt_collection]
            end = offset + limit
            fields[self.receipt_collection] = rows[offset:end]
            fields["next_receipt_offset"] = end if end < len(rows) else None
        return fields

    def reopen(self, caller, result):
        if self.project_saved_read is None:
            return result
        try:
            return self.project_saved_read(caller, result)
        except InputValidationError as error:
            return {"unavailable": True, "reason": str(error)[:512]}
        except OSError:
            return {"unavailable": True, "reason": "The retained source could not be read"}

    def allowed(self, caller, *, reopening=False):
        if self.audience == "catalogue":
            return caller.task is None or caller.task.project_id == caller.project.pk
        if self.audience == "operator":
            return caller.task is None and self.effect == "read"
        if caller.task is not None:
            if caller.task.project_id != caller.project.pk:
                return False
            if self.effect != "read" and caller.task.agent_id and caller.task.agent.specialty:
                role = SPECIALTIES[caller.task.agent.specialty]
                # Reading a completed workspace receipt does not authorize launching a new one.
                if not role.can_write(self.name) and not (
                    reopening and self.name == "execute_workspace"
                ):
                    return False
            names = caller.task.grant.get("operations")
            if names is not None and not {self.name, *self.requires_operations}.issubset(names):
                return False
            if self.effect == "read" and "read" not in caller.task.grant.get("families", []):
                return False
        if self.audience == "project":
            return self.effect == "read"
        if caller.task is None:
            return False
        return (
            self.audience == "task"
            or caller.task.agent_id is not None
            or names is not None
            or any(role.can_write(self.name) for role in caller.lead_roles)
        )

    def dependencies(self, action):
        return set(self.requires_operations).union(
            self.authority_operations(action) if self.authority_operations else ()
        )

    def output_readers(self, action):
        # Linked files retain their input permissions. Independent publications have their own scope.
        readers = self.dependencies(action) if self.output_reader else set(self.requires_operations)
        readers.add(self.output_reader or "read_project_records")
        return sorted(readers)

    def missing_output_readers(self, caller, action, *, readers=None):
        from overbae.services.platform_operations import OPERATIONS  # Registry owns the readers.

        if readers is None:
            readers = self.output_readers(action)
        return sorted(
            name
            for name in readers
            if name not in OPERATIONS or not OPERATIONS[name].allowed(caller)
        )

    def contract(self):
        from overbae.services.agents import findings  # Findings resolve the operation registry.

        return {
            "input_schema": self.arguments.model_json_schema(by_alias=True),
            "output_schema": self.result.model_json_schema(by_alias=True, mode="serialization"),
            "evidence_fields": self.evidence_fields,
            "receipt_fields": self.receipt_fields or self.evidence_fields,
            "receipt_collection": self.receipt_collection,
            "workspace_input": self.workspace_source is not None,
            **({"output_reader": self.output_reader} if self.output_reader else {}),
            **({"source_kinds": self.source_kinds} if self.source_kinds else {}),
            **({"source_evidence": False} if not self.source_evidence else {}),
            "acceptance_validators": [
                {
                    "id": identifier,
                    "parameters_schema": findings.PARAMETER_MODELS[identifier].model_json_schema(),
                }
                for identifier in self.acceptance_validators
            ],
        }

    def index_entry(self):
        fields = self.arguments.model_fields
        return {
            "name": self.name,
            "description": self.description,
            "effect": self.effect,
            **({"workspace_input": True} if self.workspace_source else {}),
            **({"output_reader": self.output_reader} if self.output_reader else {}),
            "acceptance_validators": list(self.acceptance_validators),
            **({"output_kinds": list(self.output_kinds)} if self.output_kinds else {}),
            "required": [f.alias or key for key, f in fields.items() if f.is_required()],
            "optional": [f.alias or key for key, f in fields.items() if not f.is_required()],
            **(
                {"constraints": limits} if (limits := parameter_constraints(self.arguments)) else {}
            ),
        }

    def describe(self):
        schema = self.arguments.model_json_schema()
        return {
            "name": self.name,
            "description": self.description,
            "effect": self.effect,
            "acceptance_validators": list(self.acceptance_validators),
            **({"output_kinds": list(self.output_kinds)} if self.output_kinds else {}),
            "version": 1,
            "returns": list(self.result.model_fields),
            "parameters": schema.get("properties", {}),
            "required": schema.get("required", []),
            **({"$defs": schema["$defs"]} if "$defs" in schema else {}),
        }

    def stage(self, caller, parameters):
        if not self.allowed(caller):
            raise InputValidationError("This operation is outside the caller's authority")
        try:
            args = self.arguments.model_validate(parameters)
        except ValidationError as error:
            raise OperationArgumentsError(error) from error
        self.stage_action(caller, args)

    def invoke(self, caller, parameters):
        if not self.allowed(caller):
            raise InputValidationError("This operation is outside the caller's authority")
        try:
            if self.adapt and caller.action:
                parameters = self.adapt(caller.action.arguments, parameters)
            args = self.arguments.model_validate(parameters)
        except ValidationError as error:
            raise OperationArgumentsError(error) from error
        if caller.action is not None:
            caller.action.arguments = {
                **caller.action.arguments,
                "validated_parameters": args.model_dump(mode="json", by_alias=True),
            }
            if not self.remote_read:
                caller.action.save(update_fields=["arguments"])
        with nullcontext() if self.remote_read else transaction.atomic():
            try:
                with receipts.receipt_projection() if self.effect == "read" else nullcontext():
                    result = self.handler(caller, args)
                if self.start_action:
                    result = decisions.admit_plan(caller.task, caller.action, self, result["plan"])
            except DatasetError as error:
                raise InputValidationError(error.detail) from error
            return self.result.model_validate(result).model_dump(mode="json", exclude_unset=True)
