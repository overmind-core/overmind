from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError, model_validator

from overbae.core.errors import InputValidationError, SourceReadError
from overbae.models import AgentAction, AgentRun, AgentTaskEvent, Cell, Project
from overbae.services import context_graph
from overbae.services.agents.contracts import NativePermit
from overbae.services.datasets import rows

Key = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,31}$")]
Reference = Annotated[str, Field(min_length=1, max_length=512)]
OutputKind = Literal[
    "proposal", "launch", "read", "artifact", "execution", "review", "product_verdict"
]
ValidatorID = Literal[
    "proposal.pinned.v1",
    "launch.accepted.v1",
    "receipt.read.v1",
    "artifact.retained.v1",
    "artifact.file.v1",
    "execution.completed.v1",
    "review.coverage.v1",
    "product.comparison.v1",
]


class EvidenceContract(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ReadParameters(EvidenceContract):
    pass


class SourceStamp(EvidenceContract):
    reference: Reference
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


FileKind = Literal["report", "table", "json", "code", "binary"]


class FileParameters(EvidenceContract):
    content_kind: FileKind
    sources: list[SourceStamp] = Field(
        default_factory=list,
        description="Required input provenance, including transitive sources. These are not output references.",
    )


class ArtifactParameters(EvidenceContract):
    artifact_kind: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        description="Output record prefix such as cell, checkpoint or agent_artifact. Use artifact.file.v1 for file content kinds such as report or json.",
    )


class ExecutionParameters(EvidenceContract):
    disposition: Literal["succeeded"] = "succeeded"


class EvidenceTarget(EvidenceContract):
    assignment_key: Key | None
    assignment_revision: int | None = Field(ge=1, strict=True)
    obligation_key: Key
    obligation_revision: int = Field(ge=1, strict=True)

    @model_validator(mode="after")
    def assignment_identity(self):
        if (self.assignment_key is None) != (self.assignment_revision is None):
            raise ValueError("Assignment key and revision must be supplied together")
        return self


class ReviewOutput(EvidenceContract):
    acceptance_id: int = Field(ge=1, strict=True)
    reference: Reference
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    inspection_action: UUID
    verdict: Literal["supported", "unsupported"]


class ReviewDeclaration(EvidenceContract):
    reviewer_task: UUID
    declaration_action: UUID
    coverage: list[ReviewOutput] = Field(min_length=1)


class ReviewParameters(EvidenceContract):
    targets: list[EvidenceTarget] = Field(
        description="Exact obligations to inspect. An empty set is unresolved and cannot be accepted.",
    )


class ComparisonParameters(EvidenceContract):
    protocol_fingerprint: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    require_improvement: bool = Field(default=False, strict=True)


ValidatorParameters = (
    ReadParameters
    | ArtifactParameters
    | FileParameters
    | ExecutionParameters
    | ReviewParameters
    | ComparisonParameters
)

PARAMETER_MODELS = {
    "proposal.pinned.v1": ReadParameters,
    "launch.accepted.v1": ReadParameters,
    "receipt.read.v1": ReadParameters,
    "artifact.retained.v1": ArtifactParameters,
    "artifact.file.v1": FileParameters,
    "execution.completed.v1": ExecutionParameters,
    "review.coverage.v1": ReviewParameters,
    "product.comparison.v1": ComparisonParameters,
}

DEFAULT_VALIDATORS = {
    "proposal": "proposal.pinned.v1",
    "launch": "launch.accepted.v1",
    "read": "receipt.read.v1",
    "artifact": "artifact.retained.v1",
    "execution": "execution.completed.v1",
    "review": "review.coverage.v1",
    "product_verdict": "product.comparison.v1",
}


VALIDATOR_OUTPUTS = {
    **{validator: kind for kind, validator in DEFAULT_VALIDATORS.items()},
    "artifact.file.v1": "artifact",
}


def validator_parameters(identifier, parameters):
    model = PARAMETER_MODELS.get(identifier)
    if model is None:
        raise ValueError("Unknown evidence validator")
    if isinstance(parameters, BaseModel):
        parameters = parameters.model_dump(mode="json")
    return model.model_validate(parameters)


class OutputSelection(EvidenceContract):
    validator: ValidatorID
    validator_parameters: ValidatorParameters = Field(default_factory=ReadParameters)
    references: list[Reference] = Field(default_factory=list)
    validity: Literal["pinned_snapshot", "revalidate"]

    @model_validator(mode="before")
    @classmethod
    def parameters_match_validator(cls, value):
        if isinstance(value, dict):
            value = {
                **value,
                "validator_parameters": validator_parameters(
                    value.get("validator"), value.get("validator_parameters", {})
                ),
            }
        return value


class AcceptanceRequest(EvidenceTarget, OutputSelection):
    objective: UUID
    actions: list[UUID] = Field(min_length=1)
    review: ReviewDeclaration | None = None
    cause: str = Field(min_length=1, max_length=128)

    @model_validator(mode="after")
    def distinct_sources(self):
        if len(set(self.actions)) != len(self.actions) or len(set(self.references)) != len(
            self.references
        ):
            raise ValueError("Acceptance sources must be distinct")
        if (self.validator == "review.coverage.v1") != (self.review is not None):
            raise ValueError("Only review acceptance requires a retained review declaration")
        return self


class OutputInspection(EvidenceContract):
    reference: Reference
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    projection: dict[str, JsonValue]


def inspected_output(reference, checked, projection):
    if checked.status != "accepted" or reference not in checked.outputs:
        raise InputValidationError("The selected output has no current accepted evidence")
    stamp = next((item for item in checked.source_stamps if item.reference == reference), None)
    if stamp is None:
        raise InputValidationError("The selected output has no retained identity")
    return OutputInspection(
        reference=reference, fingerprint=stamp.fingerprint, projection=projection
    )


class AcceptanceReason(EvidenceContract):
    code: str = Field(min_length=1, max_length=64)
    reference: Reference | None = None
    detail: str = Field(min_length=1, max_length=512)


class CheckedEvidence(EvidenceContract):
    status: Literal["accepted", "rejected", "unavailable"]
    source_stamps: list[SourceStamp] = Field(default_factory=list)
    outputs: list[Reference] = Field(default_factory=list)
    executions: list[Reference] = Field(default_factory=list)
    reasons: list[AcceptanceReason] = Field(default_factory=list)
    measurements: dict[str, JsonValue] = Field(default_factory=dict)

    @model_validator(mode="after")
    def disposition(self):
        if self.status == "accepted" and (self.reasons or not self.outputs):
            raise ValueError("Accepted evidence requires outputs and no rejection reasons")
        if self.status != "accepted" and not self.reasons:
            raise ValueError("Unaccepted evidence requires a reason")
        stamps = {item.reference: item.fingerprint for item in self.source_stamps}
        if len(stamps) != len(self.source_stamps):
            raise ValueError("Evidence source stamps must be distinct")
        if self.status == "accepted" and not {*self.outputs, *self.executions}.issubset(stamps):
            raise ValueError("Every accepted output needs an exact source stamp")
        return self


class AcceptanceResult(CheckedEvidence):
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    observed_at: datetime


@dataclass(frozen=True)
class Validator:
    id: str
    version: int
    output_kind: OutputKind
    parameters_model: type[EvidenceContract]
    result_model: type[AcceptanceResult]
    validate: Callable


def unavailable(code, detail, reference=None):
    return CheckedEvidence(
        status="unavailable",
        reasons=[AcceptanceReason(code=code, detail=detail, reference=reference)],
    )


def native_evidence(action, *, identity=None):
    from overbae.services import platform_operations  # Registry adapters use this checker.

    operation = platform_operations.OPERATIONS[action.operation]
    try:
        permit = NativePermit.model_validate(action.retained.get("native_permit"))
    except ValidationError as error:
        raise InputValidationError("The native execution has no verifiable permit") from error
    task = action.run.task
    if (
        permit.objective != task.objective_record_id
        or permit.assignment_key != task.assignment_key
        or permit.assignment_revision != task.assignment_revision
        or permit.operation != action.operation
        or permit.source_fingerprint
        != context_graph.fingerprint(
            {
                "plan": action.result.get("plan"),
                "staged_source": action.result.get("source_fingerprint"),
            }
        )
        or action.retained.get("native_migration", {}).get("disposition") == "unavailable"
        or action.retained.get("native_observation", {}).get("attachment") == "detached"
    ):
        raise InputValidationError("The native evidence differs from its admitted owner")
    expected = [item.model_dump(mode="json") for item in permit.references]
    if (operation.native_identity(action) if identity is None else identity) != expected:
        raise InputValidationError("The native evidence differs from its admitted sources")
    if action.native_owner_id:
        owner = AgentAction.objects.select_related("run__task").get(pk=action.native_owner_id)
        try:
            owner_permit = NativePermit.model_validate(owner.retained.get("native_permit"))
        except ValidationError as error:
            raise InputValidationError("The canonical execution permit is unavailable") from error
        if (
            permit.ownership != "observer"
            or owner.native_owner_id
            or owner.run.task.project_id != task.project_id
            or owner_permit.ownership != "owner"
            or owner_permit.references != permit.references
        ):
            raise InputValidationError("The observed execution has no matching canonical owner")
    return permit


def certify_outputs(action, request, outputs, stamps, *, measurements=None):
    kind = VALIDATOR_OUTPUTS[request.validator]
    available = outputs.get(kind, [])
    selected = request.references or available
    if not selected or not set(selected).issubset(available):
        return unavailable("missing_outputs", "The completed operation lacks the requested outputs")
    if isinstance(request.validator_parameters, ArtifactParameters):
        expected = request.validator_parameters.artifact_kind
        if expected and any(reference.partition(":")[0] != expected for reference in selected):
            return unavailable("wrong_artifact_kind", "The output has a different artifact kind")
    proof = context_graph.fingerprint(
        {
            "action": str(action.pk),
            "operation": action.operation,
            "arguments": action.arguments.get("validated_parameters"),
            "stamps": stamps,
        }
    )
    return CheckedEvidence(
        status="accepted",
        outputs=selected,
        source_stamps=[
            SourceStamp(reference=reference, fingerprint=value)
            for reference, value in {**stamps, f"action:{action.pk}": proof}.items()
        ],
        measurements=measurements or {},
    )


def require_read_scope(caller, action=None):
    from overbae.services import platform_operations  # Registry includes dataset publishers.

    operations = platform_operations.OPERATIONS
    if action is None:
        denied = not operations["read_project_records"].allowed(caller)
    else:
        denied = operations[action.operation].missing_output_readers(caller, action)
    if denied:
        raise InputValidationError("Published evidence is outside the current read scope")


def read_stamp(action):
    return context_graph.fingerprint(
        {
            "operation": action.operation,
            "arguments": action.arguments["validated_parameters"],
            "result": action.result,
        }
    )


def read_inspection_stamps(action, presented):
    from overbae.services.agents import receipts  # Receipt readers use evidence contracts.

    if receipts.confirms_observation(presented, action.result):
        return {f"action:{action.pk}": read_stamp(action)}
    return {}


def check_current_read(caller, action, request, read, *, ignored_fields=()):
    from overbae.services import platform_operations  # Read adapters register this checker.
    from overbae.services.agents import receipts

    operation = platform_operations.OPERATIONS[action.operation]
    if operation.effect != "read" or not operation.allowed(caller) or not operation.source_evidence:
        return unavailable("source_unavailable", "The retained source is no longer readable")
    arguments = operation.arguments.model_validate(action.arguments["validated_parameters"])
    current = operation.result.model_validate(read(caller, arguments)).model_dump(
        mode="json", exclude_unset=True
    )
    observed = {key: value for key, value in action.result.items() if key not in ignored_fields}
    if request.validity == "revalidate" and not receipts.confirms_observation(current, observed):
        return unavailable("source_changed", "The retained source facts changed")
    reference = f"action:{action.pk}"
    return CheckedEvidence(
        status="accepted",
        outputs=[reference],
        source_stamps=[SourceStamp(reference=reference, fingerprint=read_stamp(action))],
    )


def cell_stamps(caller, members, *, references=(), sealed_publication=False):
    require_read_scope(caller)
    published = {f"cell:{member['cell']}": member["fingerprint"] for member in members}
    selected = references or list(published)
    if not selected or not set(selected).issubset(published):
        raise InputValidationError("A required output is not part of this publication")
    if not sealed_publication and {reference[5:] for reference in selected}.intersection(
        map(str, context_graph.sealed(caller.project))
    ):
        raise InputValidationError("The published dataset is no longer readable")
    cells = Cell.objects.select_related("dataset").filter(
        pk__in=[reference[5:] for reference in selected],
        dataset__project=caller.project,
        state="ok",
    )
    verified = {}
    for cell in cells:
        reference = f"cell:{cell.pk}"
        if cell.fingerprint != published[reference]:
            raise InputValidationError("A published dataset version changed")
        rows.verify(cell)
        verified[reference] = cell.fingerprint
    if set(verified) != set(selected):
        raise InputValidationError("A published dataset version is unavailable")
    # Sealed outputs expose their identity and checksum, never their rows or labels.
    return verified


def completed_native(caller, action, request, observation, outputs, *, stamps=None, identity=None):
    require_read_scope(caller, action)
    permit = native_evidence(action, identity=identity)
    if action.native_state != "succeeded" or observation.state != "succeeded":
        return unavailable("execution_incomplete", "The native execution has not completed")
    if not isinstance(
        request.validator_parameters, (ArtifactParameters, FileParameters, ExecutionParameters)
    ):
        return unavailable(
            "validator_unavailable", "This native checker cannot validate that output"
        )
    source_stamps = {f"{item.kind}:{item.id}": item.fingerprint for item in permit.references}
    source_stamps.update(stamps or {})
    for reference in outputs.get("execution", []):
        source_stamps[reference] = context_graph.fingerprint(
            {
                "permit": permit.model_dump(mode="json"),
                "completion": observation.model_dump(mode="json"),
            }
        )
    checked = certify_outputs(action, request, outputs, source_stamps)
    if checked.status == "accepted" and VALIDATOR_OUTPUTS[request.validator] == "artifact":
        checked.executions = outputs.get("execution", [])
    return checked


def plan_stamp(action):
    return context_graph.fingerprint(
        {
            "action": str(action.pk),
            "operation": action.operation,
            "parameters": action.arguments.get("validated_parameters"),
            "plan": action.result.get("plan"),
        }
    )


def check_boundary(caller, operation, action, request):
    from overbae.services.platform_operations.contracts import (
        Caller,  # Operation contracts import findings.
    )

    task = action.run.task
    producer = Caller(task.project, task.event.created_at, task=task, action=action)
    if caller.task and caller.task.pk != task.pk:
        require_read_scope(caller, action)
    if not operation.allowed(producer):
        return unavailable("source_unavailable", "The producer no longer has operation access")
    if request.validator == "proposal.pinned.v1":
        if (
            (action.result.get("state") != "proposed" and not operation.proposal_source)
            or action.native_state
            or not (operation.start_action or operation.proposal_source)
            or not action.result.get("plan")
            or action.retained.get("proposal_stamp") != plan_stamp(action)
        ):
            return unavailable("invalid_proposal", "A pinned proposal is required")
        if request.validity == "revalidate":
            # Rebuild the plan through the proposal handler only. Calling execute would dispatch.
            try:
                parameters = operation.arguments.model_validate(
                    action.arguments["validated_parameters"]
                )
                plan = operation.handler(producer, parameters)["plan"]
            except (ValidationError, SourceReadError) as error:
                return unavailable("source_unavailable", str(error)[:512])
            identity = operation.proposal_identity or context_graph.fingerprint
            if identity(plan) != identity(action.result["plan"]):
                return unavailable(
                    "source_changed",
                    "The inputs or configuration of the proposed operation changed",
                )
        ref = f"action:{action.pk}"
        return certify_outputs(action, request, {"proposal": [ref]}, {ref: plan_stamp(action)})
    if action.native_state not in {"running", "succeeded"} or not operation.native_identity:
        return unavailable("launch_unconfirmed", "The platform has not confirmed this launch")
    permit = native_evidence(action)
    stamps = {f"{r.kind}:{r.id}": r.fingerprint for r in permit.references}
    return certify_outputs(action, request, {"launch": list(stamps)}, stamps)


def check_operation(caller, operation, action, request):
    try:
        if request.validator in {"proposal.pinned.v1", "launch.accepted.v1"}:
            return check_boundary(caller, operation, action, request)
        if action.result.get("state") in {"proposed", "not_authorized"} and operation.start_action:
            return unavailable("not_executed", "This receipt does not establish an executed result")
        return CheckedEvidence.model_validate(operation.check_acceptance(caller, action, request))
    except (InputValidationError, ObjectDoesNotExist, rows.RowStoreError, OSError) as error:
        return unavailable("source_unavailable", str(error)[:512])


def can_reuse_artifacts(task, request, source):
    from overbae.services.agents import plans  # Assignment contracts use evidence validators.

    if not request.references or VALIDATOR_OUTPUTS[request.validator] != "artifact":
        return False
    # A lead can nominate an objective's files. A revised producer must explicitly pin its prior outputs.
    if request.assignment_key is None:
        return True
    if (
        source.assignment_key != request.assignment_key
        or source.assignment_revision >= request.assignment_revision
    ):
        return False
    plan = plans.snapshot(task)
    return any(
        assignment.key == request.assignment_key
        and assignment.revision == request.assignment_revision
        and assignment.owns_work
        and set(request.references).issubset(assignment.scope.sources)
        for assignment in plan.assignments
    )


def operation_evidence(caller, request, obligation):
    # The operation registry imports findings through task and receipt services.
    from overbae.services import platform_operations
    from overbae.services.agents import receipts

    checked = []
    for identifier in request.actions:
        try:
            action = receipts.reachable(caller.task, identifier)
        except InputValidationError:
            return unavailable("source_unavailable", "The source receipt is no longer accessible")
        source = action.run.task
        if source.objective_record_id != request.objective:
            return unavailable("wrong_producer", "The receipt belongs to a different objective")
        if (source.assignment_key, source.assignment_revision) != (
            request.assignment_key,
            request.assignment_revision,
        ) and not can_reuse_artifacts(caller.task, request, source):
            return unavailable(
                "wrong_producer",
                "Use the producing assignment or nominate named artifacts on the objective",
            )
        if action.retained.get("native_migration", {}).get("disposition") == "unavailable":
            return unavailable(
                "historical_authority_unavailable", "Historical authority cannot certify new work"
            )
        operation = platform_operations.OPERATIONS.get(action.operation)
        if (
            operation is None
            or not operation.check_acceptance
            or request.validator not in operation.acceptance_validators
        ):
            return unavailable(
                "validator_unavailable", "This operation has no checker for the requested evidence"
            )
        if obligation.operation and action.operation != obligation.operation:
            return unavailable("wrong_operation", "The receipt came from a different operation")
        parameters = action.arguments.get("validated_parameters")
        if not isinstance(parameters, dict) or not receipts.confirms_observation(
            parameters, obligation.argument_constraints
        ):
            return unavailable(
                "wrong_arguments", "The receipt does not satisfy the operation constraints"
            )
        selected = request
        if request.validator == "launch.accepted.v1":
            # The launch validator derives job identities from the permit before filtering.
            selected = request.model_copy(update={"references": []})
        elif request.references:
            nominated = (
                [f"action:{action.pk}"]
                if request.validator
                in {"receipt.read.v1", "product.comparison.v1", "proposal.pinned.v1"}
                else [
                    reference
                    for group in (
                        operation.outputs(action.result) if operation.outputs else {}
                    ).values()
                    for reference in group
                ]
            )
            scoped = [reference for reference in request.references if reference in nominated]
            if nominated and not scoped:
                continue
            if scoped:
                selected = request.model_copy(update={"references": scoped})
        result = check_operation(caller, operation, action, selected)
        if result.status != "accepted":
            return result
        checked.append((identifier, result))
    outputs = list(dict.fromkeys(output for _, item in checked for output in item.outputs))
    if not outputs or not {*obligation.references, *request.references}.issubset(outputs):
        return unavailable("missing_outputs", "The receipts lack required validated outputs")
    selected = request.references or outputs
    stamps = {}
    for _, item in checked:
        for stamp in item.source_stamps:
            if stamp.reference in stamps and stamps[stamp.reference] != stamp.fingerprint:
                return unavailable(
                    "conflicting_source",
                    "The receipts disagree about an exact source",
                    stamp.reference,
                )
            stamps[stamp.reference] = stamp.fingerprint
    return CheckedEvidence(
        status="accepted",
        outputs=selected,
        executions=list(dict.fromkeys(ref for _, item in checked for ref in item.executions)),
        source_stamps=[
            SourceStamp(reference=reference, fingerprint=value)
            for reference, value in stamps.items()
        ],
        measurements={str(identifier): item.measurements for identifier, item in checked},
    )


def confirms_acceptance(caller, request, obligation, retained):
    try:
        current = VALIDATORS[request.validator].validate(caller, request, obligation)
    except (
        InputValidationError,
        SourceReadError,
        ObjectDoesNotExist,
        rows.RowStoreError,
        OSError,
        ValidationError,
    ):
        return False
    return (
        current.status == retained.status == "accepted"
        and current.source_stamps == retained.source_stamps
        and current.outputs == retained.outputs
    )


def review_evidence(caller, request, obligation):
    from overbae.services import platform_operations  # Registry imports evidence contracts.
    from overbae.services.agents import decision_contracts, plans, receipts
    from overbae.services.platform_operations.contracts import Caller

    if not request.validator_parameters.targets:
        return unavailable("review_targets_missing", "The review has no declared output targets")
    declaration = request.review
    action = (
        AgentAction.objects.select_related("run__task")
        .filter(
            pk=declaration.declaration_action,
            run__task_id=declaration.reviewer_task,
            run__task__objective_record_id=request.objective,
        )
        .first()
    )
    if action is None or (
        action.state != "succeeded" and (caller.action is None or caller.action.pk != action.pk)
    ):
        return unavailable(
            "review_declaration_unavailable", "The review has no applied declaration"
        )
    reviewer = action.run.task
    coverage = [item.model_dump(mode="json") for item in declaration.coverage]
    if (
        (reviewer.assignment_key, reviewer.assignment_revision)
        != (request.assignment_key, request.assignment_revision)
        or action.operation not in {"finish", "send_feedback", "validate_outputs"}
        or action.run.state not in {"answered", "accepted"}
        or action.arguments.get("review_coverage") != coverage
        or decision_contracts.selected_decision(action.run).get("review_coverage") != coverage
    ):
        return unavailable(
            "review_declaration_mismatch",
            "The verdicts do not match the assigned reviewer's retained decision",
        )
    requested = {target.model_dump_json() for target in request.validator_parameters.targets}
    covered = {}
    targets = set()
    unsupported = []
    accepted = {}
    for item in declaration.coverage:
        if item.acceptance_id not in accepted:
            event = AgentTaskEvent.objects.filter(
                pk=item.acceptance_id,
                objective_record_id=request.objective,
                kind="acceptance_recorded",
            ).first()
            if event is None:
                return unavailable(
                    "acceptance_unavailable", "The reviewed acceptance is unavailable"
                )
            original = AcceptanceRequest.model_validate(event.payload["request"])
            target = EvidenceTarget.model_validate(
                original.model_dump(include=set(EvidenceTarget.model_fields))
            )
            if target.model_dump_json() not in requested:
                return unavailable(
                    "wrong_review_target", "The review cites an undeclared obligation"
                )
            if original.validator == "review.coverage.v1":
                return unavailable("recursive_review", "A review must inspect producing evidence")
            _, target_obligation = plans.acceptance_scope(caller.task, original)
            retained = AcceptanceResult.model_validate(event.payload["result"])
            if not confirms_acceptance(caller, original, target_obligation, retained):
                return unavailable(
                    "changed_review_target", "The reviewed output no longer matches its acceptance"
                )
            accepted[item.acceptance_id] = (event, original, target, retained)
        event, original, target, retained = accepted[item.acceptance_id]
        stamps = {stamp.reference: stamp.fingerprint for stamp in retained.source_stamps}
        if item.reference not in retained.outputs or stamps.get(item.reference) != item.fingerprint:
            return unavailable(
                "wrong_review_output", "The review does not identify an accepted output"
            )
        producers = AgentAction.objects.filter(pk__in=original.actions).select_related("run__task")
        if any(
            source.run.task_id == reviewer.pk or source.run.task.agent_id == reviewer.agent_id
            for source in producers
        ):
            return unavailable(
                "dependent_reviewer", "The reviewer must be distinct from the producer"
            )
        inspection = receipts.reachable(reviewer, item.inspection_action)
        if obligation.operation and (
            inspection.operation != obligation.operation
            or not receipts.confirms_observation(
                inspection.arguments.get("validated_parameters", {}),
                obligation.argument_constraints,
            )
        ):
            return unavailable(
                "wrong_operation",
                "The review inspection does not satisfy its operation constraints",
            )
        if inspection.run.task_id != reviewer.pk or inspection.pk not in request.actions:
            return unavailable(
                "wrong_inspector", "The declared reviewer did not perform this inspection"
            )
        operation = platform_operations.OPERATIONS.get(inspection.operation)
        if not operation or not operation.allowed(caller) or not operation.inspection_stamps:
            return unavailable(
                "inspection_unavailable", "The declaration lacks a readable inspection"
            )
        reviewer_scope = Caller(reviewer.project, reviewer.event.created_at, task=reviewer)
        if not operation.allowed(reviewer_scope):
            return unavailable("inspection_unavailable", "The reviewer's inspection access changed")
        current_inspection = receipts.display(inspection, caller.task)
        if (
            operation.inspection_stamps(inspection, current_inspection).get(item.reference)
            != item.fingerprint
        ):
            return unavailable(
                "inspection_unavailable", "The inspected output is no longer readable or unchanged"
            )
        packets = (
            AgentRun.objects.filter(
                Q(action__state__in=["succeeded", "failed"]) | Q(pk=action.run_id),
                task=reviewer,
                step__gt=inspection.run.step,
                step__lte=action.run.step,
            )
            .order_by("step")
            .values_list("packet", flat=True)
        )
        presented = [
            row["result"]
            for packet in packets
            for row in packet.get("context", {}).get("actions", [])
            if row.get("id") == str(inspection.pk) and isinstance(row.get("result"), dict)
        ]
        if not any(
            operation.inspection_stamps(inspection, payload).get(item.reference) == item.fingerprint
            for payload in presented
        ):
            return unavailable(
                "inspection_incomplete", "The presented inspection does not cover this exact output"
            )
        identity = (event.pk, item.reference, item.fingerprint)
        if covered.get(identity) is not None:
            return unavailable(
                "duplicate_review_output", "Each accepted output needs one review verdict"
            )
        covered[identity] = item
        targets.add(target.model_dump_json())
        if item.verdict == "unsupported":
            unsupported.append(item.reference)
        for reference in retained.outputs:
            covered.setdefault((event.pk, reference, stamps[reference]), None)
    if targets != requested or any(value is None for value in covered.values()):
        return unavailable(
            "review_incomplete", "Every required output needs an explicit independent review"
        )
    if unsupported:
        return CheckedEvidence(
            status="rejected",
            reasons=[
                AcceptanceReason(
                    code="unsupported_output",
                    reference=ref,
                    detail="The independent reviewer did not support this output",
                )
                for ref in unsupported
            ],
        )
    reference = f"action:{action.pk}"
    return CheckedEvidence(
        status="accepted",
        outputs=[reference],
        source_stamps=[
            SourceStamp(
                reference=reference,
                fingerprint=context_graph.fingerprint(declaration.model_dump(mode="json")),
            )
        ],
        measurements={"reviewed_outputs": len(covered)},
    )


VALIDATORS = {
    identifier: Validator(
        identifier,
        1,
        kind,
        PARAMETER_MODELS[identifier],
        AcceptanceResult,
        review_evidence if kind == "review" else operation_evidence,
    )
    for identifier, kind in VALIDATOR_OUTPUTS.items()
}


def resolve_acceptance(caller, request):
    from overbae.services import (
        platform_operations,
    )  # Registry and plans import evidence contracts.
    from overbae.services.agents import objectives, plans, receipts

    if caller.task is None:
        raise InputValidationError("Acceptance requires an authorized objective task")
    request = AcceptanceRequest.model_validate(request)
    payload = request.model_dump(mode="json")
    identity = {
        key: payload[key]
        for key in (
            "objective",
            "assignment_key",
            "assignment_revision",
            "obligation_key",
            "obligation_revision",
            "validator",
            "cause",
        )
    }
    key = objectives.input_key("acceptance", identity)
    digest = context_graph.fingerprint(payload)
    with transaction.atomic():
        objective = objectives.require_task(caller.task)
        plan, obligation = plans.acceptance_scope(caller.task, request)
        previous = objective.events.filter(objective_key=key).first()
        if previous:
            if previous.payload["request_fingerprint"] != digest:
                raise InputValidationError("This acceptance cause already has different evidence")
            return previous
        fence = acceptance_fence(caller.task, objective, plan, obligation, request)
    try:
        checked = VALIDATORS[request.validator].validate(caller, request, obligation)
        # A consumer revalidates the full prerequisite internally but can only nominate its own subset.
        if checked.status == "accepted" and VALIDATOR_OUTPUTS[request.validator] == "artifact":
            for identifier in request.actions:
                allowed = receipts.bound_outputs(caller.task, identifier)
                if allowed is not None:
                    source = receipts.reachable(caller.task, identifier)
                    outputs = (
                        platform_operations.OPERATIONS[source.operation]
                        .outputs(source.result)
                        .get("artifact", ())
                    )
                    if set(checked.outputs).intersection(outputs).difference(allowed):
                        checked = unavailable(
                            "source_unavailable", "The selected outputs are outside the assignment"
                        )
                        break
    except (
        InputValidationError,
        ObjectDoesNotExist,
        rows.RowStoreError,
        OSError,
        ValidationError,
    ) as error:
        checked = unavailable("evidence_unavailable", str(error)[:512])
    if checked.status == "accepted" and not {*obligation.references, *request.references}.issubset(
        checked.outputs
    ):
        checked = unavailable("missing_outputs", "The acceptance lacks required output references")
    result = AcceptanceResult(
        **checked.model_dump(),
        observed_at=timezone.now(),
        fingerprint=context_graph.fingerprint(
            {"request": payload, "evidence": checked.model_dump(mode="json")}
        ),
    )
    with transaction.atomic():
        Project.objects.lock(caller.project.pk)
        objective = objectives.require_task(caller.task)
        plan, obligation = plans.acceptance_scope(caller.task, request)
        if fence != acceptance_fence(caller.task, objective, plan, obligation, request):
            raise InputValidationError("The acceptance scope changed during validation")
        previous = objective.events.filter(objective_key=key).first()
        if previous:
            if previous.payload["request_fingerprint"] != digest:
                raise InputValidationError("This acceptance cause already has different evidence")
            return previous
        return AgentTaskEvent.objects.create(
            objective_record=objective,
            task=caller.task,
            objective_key=key,
            key=key,
            recipient_key=request.assignment_key,
            kind="acceptance_recorded",
            payload={
                "request": payload,
                "request_fingerprint": digest,
                "result": result.model_dump(mode="json"),
            },
        )


def acceptance_fence(task, objective, plan, obligation, request):
    relevant = {task.assignment_key, request.assignment_key} - {None}
    obligations = {obligation.key}
    if isinstance(request.validator_parameters, ReviewParameters):
        obligations.update(item.obligation_key for item in request.validator_parameters.targets)
        relevant.update(
            item.assignment_key
            for item in request.validator_parameters.targets
            if item.assignment_key is not None
        )
    relevant.update(
        item.key
        for item in plan.assignments
        if any(reference.key in obligations for reference in item.obligation_ids)
    )
    return context_graph.fingerprint(
        {
            "authority": objective.authority_revision,
            "membership": str(objective.owner_membership_id),
            "grant": objective.grant,
            "sources": objective.source_bindings,
            "task": str(task.pk),
            "version": task.version,
            "task_grant": task.grant,
            "obligations": [
                item.model_dump(mode="json")
                for item in sorted(plan.obligations, key=lambda item: item.key)
                if item.key in obligations
            ],
            "assignments": [
                {
                    **item.model_dump(mode="json", exclude={"state"}),
                    "revoked": item.state in {"cancelled", "superseded"},
                }
                for item in sorted(plan.assignments, key=lambda item: item.key)
                if item.key in relevant
            ],
        }
    )


def export_reference(action):
    parameters = action.arguments.get(
        "validated_parameters", action.arguments.get("parameters", {})
    )
    requested = parameters.get("reference", "").removeprefix("research_artifact:")
    reference = f"research_artifact:{requested}"
    observed = next(
        (n for n in action.result.get("nodes", []) if n["reference"] == reference), None
    )
    return reference, observed


def export_artifact(action, consumer):
    reference, observed = export_reference(action)
    if not observed or observed.get("exposure") != "metadata" or not observed.get("sha256"):
        return None
    page = context_graph.inspect(
        consumer.project, roots=[reference], kind="research_artifact", limit=1, purpose="workshop"
    )
    for node in page["nodes"]:
        if (
            node["reference"] == reference
            and node["exposure"] == "metadata"
            and node["fingerprint"] == observed["fingerprint"]
            and node["facts"].get("kind") == "data"
            and observed.get("format")
        ):
            return {
                key: observed.get(key) for key in ("reference", "format", "size_bytes", "sha256")
            }
    return None


@dataclass(frozen=True)
class Finding:
    kind: str
    operation: str
    project_result: Callable
    receipt_field: str

    restricts_summary: Callable

    def allowed(self, grant):
        operations = grant.get("operations")
        return "read" in grant.get("families", ()) and (
            operations is None or self.operation in operations
        )

    def inspect(self, action, consumer):
        if (
            not self.allowed(consumer.grant)
            or action.state != "succeeded"
            or action.operation != self.operation
            or action.run.task.project_id != consumer.project_id
        ):
            return None
        result = self.project_result(action, consumer)
        return (
            {**result, "kind": self.kind, "action": str(action.pk)} if result is not None else None
        )


CONTRACTS = {
    c.kind: c
    for c in (
        Finding(
            "export_artifact.v1",
            "resolve_resource",
            export_artifact,
            "export_artifact",
            lambda action: bool(export_reference(action)[1]),
        ),
    )
}


BY_OPERATION = {contract.operation: contract for contract in CONTRACTS.values()}


def read(producer, consumer, identifier):
    if producer.project_id != consumer.project_id:
        return None
    if (
        producer.pk != consumer.pk
        and producer.parent_id != consumer.pk
        and not consumer.predecessors.filter(pk=producer.pk).exists()
    ):
        return None
    contract = CONTRACTS.get(producer.grant.get("result_kind"))
    if not contract or not identifier:
        return None
    action = (
        AgentAction.objects.select_related("run__task")
        .filter(pk=identifier, run__task=producer, operation=contract.operation, state="succeeded")
        .first()
    )
    return contract.inspect(action, consumer) if action else None
