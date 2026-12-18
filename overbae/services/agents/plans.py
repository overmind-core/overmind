import json
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from pydantic import (
    Field,
    JsonValue,
    TypeAdapter,
    ValidationError,
    model_validator,
)
from pydantic.json_schema import SkipJsonSchema

from overbae.core.errors import InputValidationError, InvalidFieldError
from overbae.models import (
    AgentAction,
    AgentObjective,
    AgentRun,
    AgentTask,
    AgentTaskEvent,
    ManagedAgent,
    Project,
)
from overbae.services import context_graph, platform_operations
from overbae.services.agents import activity, findings, receipts
from overbae.services.agents.contracts import TaskLimits
from overbae.services.platform_operations.contracts import Caller


def argument_constraints(name, constraints):
    operation = platform_operations.OPERATIONS.get(name)
    if operation is None:
        raise ValueError("Choose a registered operation")
    fields = {field.alias or key: field for key, field in operation.arguments.model_fields.items()}
    if set(constraints) - fields.keys():
        raise ValueError("Constraints contain undeclared operation arguments")
    result = {}
    for key, value in constraints.items():
        adapter = TypeAdapter(fields[key].rebuild_annotation())
        parsed = adapter.validate_json(json.dumps(value), strict=True)
        result[key] = adapter.dump_python(parsed, mode="json", by_alias=True)
    return result


class AssignmentRef(findings.EvidenceContract):
    key: findings.Key
    revision: int = Field(ge=1, strict=True)


class Prerequisite(findings.EvidenceContract):
    assignment: AssignmentRef | None = None
    obligation: AssignmentRef


class InputBinding(findings.EvidenceContract):
    prerequisite: Prerequisite
    name: findings.Key
    output_reference: findings.Reference
    pointer: str | None = Field(default=None, max_length=512, pattern=r"^(?:/(?:[^~/]|~[01])*)*$")


class AssignmentScope(findings.EvidenceContract):
    operations: list[Annotated[str, Field(min_length=1, max_length=64)]] = Field(
        description="Admitted execution and delegation ceiling. Each executing role also applies its own policy.",
    )
    sources: list[findings.Reference] = Field(
        default_factory=list,
        description="Exact input pins, rechecked when used. An empty list declares no pins. Discovery still requires operation and source access; pins never grant access.",
    )
    receipt_bindings: list[UUID] = Field(
        default_factory=list,
        description="Exact external receipts this assignment may reopen under its current permissions.",
    )
    limits: TaskLimits = Field(
        default_factory=TaskLimits,
        description="Omit limits to inherit the controlling grants. Supply only narrower limits.",
    )
    # Persist the server-selected allowance with the assignment. The model cannot set it.
    decision_allowance: SkipJsonSchema[int] = Field(
        default_factory=lambda: settings.AGENT_SPECIALIST_MAX_ITERATIONS,
        ge=0,
        strict=True,
        validate_default=True,
    )
    max_children: int = Field(ge=0, le=12, strict=True)

    @model_validator(mode="after")
    def distinct_scope(self):
        for values in (self.operations, self.sources, self.receipt_bindings):
            if len(set(values)) != len(values):
                raise ValueError("Assignment scope members must be distinct")
        return self


class Obligation(findings.EvidenceContract):
    key: findings.Key
    revision: int = Field(default=1, ge=1, strict=True)
    description: str = Field(min_length=1, max_length=512)
    required: bool = Field(default=True, strict=True)
    output_kind: findings.OutputKind
    operation: str | None = Field(default=None, min_length=1, max_length=64)
    argument_constraints: dict[str, JsonValue] = Field(default_factory=dict)
    references: list[findings.Reference] = Field(
        default_factory=list,
        description="Required output references. Leave empty for outputs not yet created. Input sources belong in assignment scope or validator source requirements.",
    )
    validator: findings.ValidatorID
    validator_parameters: findings.ValidatorParameters = Field(
        default_factory=findings.ReadParameters
    )
    validity: Literal["pinned_snapshot", "revalidate"]
    required_review: AssignmentRef | None = None

    @model_validator(mode="before")
    @classmethod
    def select_validator(cls, value):
        if isinstance(value, dict):
            value = dict(value)
            identifier = value.get(
                "validator", findings.DEFAULT_VALIDATORS.get(value.get("output_kind"))
            )
            value["validator"] = identifier
            value["validator_parameters"] = findings.validator_parameters(
                identifier, value.get("validator_parameters", {})
            )
        return value

    @model_validator(mode="after")
    def contract(self):
        if findings.VALIDATOR_OUTPUTS[self.validator] != self.output_kind:
            raise ValueError("The validator does not accept this output kind")
        if self.operation is None and self.argument_constraints:
            raise ValueError("Argument constraints require an operation")
        if self.operation:
            self.argument_constraints = argument_constraints(
                self.operation, self.argument_constraints
            )
        if len(set(self.references)) != len(self.references):
            raise ValueError("Obligation references must be distinct")
        if self.required_review and self.required_review.key == self.key:
            raise ValueError("An obligation cannot review itself")
        if self.output_kind == "review" and self.required_review:
            raise ValueError("A review cannot require another review")
        return self


class AssignmentDefinition(findings.EvidenceContract):
    key: findings.Key
    revision: int = Field(default=1, ge=1, strict=True)
    agent_id: UUID
    brief: str = Field(min_length=1, max_length=15000)
    scope: AssignmentScope
    parent_assignment: AssignmentRef | None = None
    obligation_ids: list[AssignmentRef] = Field(default_factory=list)
    prerequisites: list[Prerequisite] = Field(default_factory=list)
    input_bindings: list[InputBinding] = Field(default_factory=list)

    @model_validator(mode="after")
    def dependencies(self):
        if self.parent_assignment and self.parent_assignment.key == self.key:
            raise ValueError("An assignment cannot delegate to itself")
        if any(item.assignment and item.assignment.key == self.key for item in self.prerequisites):
            raise ValueError("An assignment cannot depend on itself")
        obligations = [(item.key, item.revision) for item in self.obligation_ids]
        prerequisites = [item.model_dump_json() for item in self.prerequisites]
        if len(set(obligations)) != len(obligations) or len(set(prerequisites)) != len(
            prerequisites
        ):
            raise ValueError("Assignment dependencies must be distinct")
        names = [item.name for item in self.input_bindings]
        if len(set(names)) != len(names):
            raise ValueError("Input binding names must be distinct")
        if any(
            item.prerequisite.model_dump_json() not in prerequisites for item in self.input_bindings
        ):
            raise ValueError("Each input binding must identify a declared prerequisite")
        return self


class Assignment(AssignmentDefinition):
    task_id: UUID | None = None
    state: Literal[
        "planned", "ready", "running", "waiting", "delivered", "superseded", "cancelled", "unmet"
    ] = "planned"

    @property
    def owns_work(self):
        return self.state not in {"superseded", "cancelled"}


class PlanSnapshot(findings.EvidenceContract):
    revision: int = Field(ge=0, strict=True)
    assignments: list[Assignment] = Field(default_factory=list)
    obligations: list[Obligation] = Field(default_factory=list)
    actor: UUID | None = None
    action: UUID | None = None
    reason: str = Field(default="", max_length=512)

    @model_validator(mode="after")
    def graph(self):
        assignments = {item.key: item for item in self.assignments}
        obligations = {item.key: item for item in self.obligations}
        if len(assignments) != len(self.assignments) or len(obligations) != len(self.obligations):
            raise ValueError("Plan keys must be distinct")
        edges = {}
        owners = {}
        for item in self.assignments:
            if not item.owns_work:
                edges[item.key] = set()
                continue
            for reference in item.obligation_ids:
                obligation = obligations.get(reference.key)
                if obligation is None or obligation.revision != reference.revision:
                    raise ValueError(
                        f"Assignment {item.key} needs the current revision of obligation {reference.key}"
                    )
                if reference.key in owners:
                    raise ValueError(
                        f"Obligation {reference.key} already belongs to {owners[reference.key]}. Revise or cancel that assignment before reassigning it."
                    )
                owners[reference.key] = item.key
            edges[item.key] = set()
            for prerequisite in item.prerequisites:
                if prerequisite.assignment is None:
                    obligation = obligations.get(prerequisite.obligation.key)
                    if obligation is None or obligation.revision < prerequisite.obligation.revision:
                        raise ValueError("Objective prerequisite obligation is unavailable")
                    continue
                producer = assignments.get(prerequisite.assignment.key)
                if producer is None or producer.revision < prerequisite.assignment.revision:
                    raise ValueError("Prerequisite assignment revision is unavailable")
                if (
                    producer.revision == prerequisite.assignment.revision
                    and prerequisite.obligation not in producer.obligation_ids
                ):
                    raise ValueError("Prerequisite obligation is not owned by its producer")
                edges[item.key].add(producer.key)
            if item.parent_assignment:
                parent = assignments.get(item.parent_assignment.key)
                if parent is None or parent.revision < item.parent_assignment.revision:
                    raise ValueError("Logical parent assignment revision is unavailable")
        for obligation in self.obligations:
            if obligation.required_review:
                review = obligations.get(obligation.required_review.key)
                if (
                    review is None
                    or review.revision != obligation.required_review.revision
                    or review.output_kind != "review"
                ):
                    raise ValueError("Required independent review is unavailable")
                if review.validator_parameters.targets and not any(
                    target.obligation_key == obligation.key
                    and target.obligation_revision == obligation.revision
                    for target in review.validator_parameters.targets
                ):
                    raise ValueError("The required review must cover this obligation")
        if any(
            prerequisite.assignment is None and prerequisite.obligation.key in owners
            for item in self.assignments
            if item.owns_work
            for prerequisite in item.prerequisites
        ):
            raise ValueError("Objective prerequisites cannot claim a specialist's obligation")
        for item in self.assignments:
            if not item.owns_work:
                continue
            edges[item.key].update(
                prerequisite.assignment.key
                for prerequisite in prerequisites(self, item)
                if prerequisite.assignment
            )
        for field in (
            edges,
            {
                item.key: {item.parent_assignment.key} if item.parent_assignment else set()
                for item in self.assignments
            },
        ):
            done = set()
            while len(done) < len(field):
                ready = {
                    key
                    for key, dependencies in field.items()
                    if key not in done and dependencies <= done
                }
                if not ready:
                    raise ValueError("Assignment relationships must be acyclic")
                done.update(ready)
        return self


def snapshot(task):
    payload = events(task).order_by("-id").values_list("payload", flat=True).first()
    return PlanSnapshot.model_validate(payload or {"revision": 0})


@transaction.atomic
def retain_snapshot(task, previous, updated, *, cause):
    Project.objects.lock(task.project_id)
    objective = AgentObjective.objects.get(pk=task.objective_record_id)
    updated = PlanSnapshot.model_validate(updated.model_dump(mode="json"))
    payload = updated.model_dump(mode="json")
    event_key = "plan:" + context_graph.fingerprint(cause)
    existing = objective.events.filter(objective_key=event_key).first()
    if existing:
        if existing.payload != payload:
            raise InputValidationError("This plan transition already has different content")
        return PlanSnapshot.model_validate(existing.payload)
    if objective.plan_revision != previous.revision or updated.revision != previous.revision + 1:
        raise InputValidationError("The shared plan changed. Read its current revision")
    current = snapshot(task)
    if current != previous:
        raise InputValidationError("The transition does not use the retained current plan")
    for field in ("assignments", "obligations"):
        before = {item.key: item for item in getattr(current, field)}
        after = {item.key: item for item in getattr(updated, field)}
        if before.keys() - after.keys():
            raise InputValidationError(
                "Retain cancelled assignments and retired obligations in plan history"
            )
        for key, item in after.items():
            prior = before.get(key)
            if prior is None:
                if item.revision != 1:
                    raise InputValidationError("New plan entries start at revision one")
                continue
            if item.revision not in {prior.revision, prior.revision + 1}:
                raise InputValidationError(
                    "A plan entry must retain or increment its current revision"
                )
            ignored = {"state", "task_id"} if field == "assignments" else set()
            if item.revision == prior.revision and item.model_dump(
                exclude=ignored
            ) != prior.model_dump(exclude=ignored):
                raise InputValidationError("A retained revision cannot change its definition")
            if field == "assignments":
                if item.parent_assignment != prior.parent_assignment:
                    raise InputValidationError("The logical delegation parent is immutable")
                if (
                    item.revision == prior.revision
                    and prior.task_id
                    and item.task_id != prior.task_id
                ):
                    raise InputValidationError("The retained assignment task cannot be replaced")
    for assignment in updated.assignments:
        if (
            assignment.task_id
            and not AgentTask.objects.filter(
                pk=assignment.task_id,
                objective_record_id=objective.pk,
                project_id=objective.project_id,
                assignment_key=assignment.key,
                assignment_revision=assignment.revision,
                agent_id=assignment.agent_id,
            ).exists()
        ):
            raise InputValidationError("The task does not belong to this assignment revision")
        if assignment.parent_assignment:
            assignment_at(task, assignment.parent_assignment, plan=updated)
        for prerequisite in assignment.prerequisites:
            if prerequisite.assignment:
                producer = assignment_at(task, prerequisite.assignment, plan=updated)
                if prerequisite.obligation not in producer.obligation_ids:
                    raise InputValidationError(
                        "The pinned obligation did not belong to that producer revision"
                    )
    AgentTaskEvent.objects.create(
        task=task,
        objective_record=objective,
        objective_key=event_key,
        key=event_key,
        kind="plan_updated",
        payload=payload,
    )
    objective.plan_revision = updated.revision
    objective.save(update_fields=["plan_revision", "updated_at"])
    return updated


def assignment_at(task, reference, *, plan=None):
    current = plan or snapshot(task)
    found = next((item for item in current.assignments if item.key == reference.key), None)
    if found and found.revision == reference.revision:
        return found
    payload = (
        events(task)
        .filter(payload__assignments__contains=[reference.model_dump(mode="json")])
        .order_by("-id")
        .values_list("payload", flat=True)
        .first()
    )
    if payload:
        return next(
            item
            for item in PlanSnapshot.model_validate(payload).assignments
            if item.key == reference.key
        )
    raise InputValidationError("The pinned assignment revision is unavailable")


def current_assignment(task, *, plan=None):
    if task.assignment_key is None:
        return None
    current = plan or snapshot(task)
    assignment = next(
        (item for item in current.assignments if item.key == task.assignment_key), None
    )
    if (
        assignment is None
        or assignment.revision != task.assignment_revision
        or assignment.task_id != task.pk
        or assignment.agent_id != task.agent_id
    ):
        raise InputValidationError("This task no longer owns the current assignment")
    if assignment.state in {"superseded", "cancelled"}:
        raise InputValidationError("The assignment no longer permits work")
    return assignment


def require_assignment_scope(task, objective):
    assignment = current_assignment(task)
    if assignment is None:
        return None
    require_scope(assignment.scope, objective.grant)
    ceiling = scope_grant(assignment.scope, objective.grant)
    operations = task.grant.get("operations")
    if operations is None or set(operations) - set(ceiling["operations"]):
        raise InputValidationError("The task exceeds its current assignment operations")
    limits = TaskLimits.model_validate(
        {key: task.grant[key] for key in TaskLimits.model_fields if key in task.grant}
    )
    inherited = TaskLimits.model_validate(
        {key: ceiling[key] for key in TaskLimits.model_fields if key in ceiling}
    ).model_dump()
    for key, value in limits.model_dump().items():
        upper = inherited[key]
        if upper is not None and (value is None or value > upper):
            raise InputValidationError("The task exceeds its current assignment limits")
    for key in ("decision_allowance", "max_children"):
        if task.grant.get(key, 0) > ceiling[key]:
            raise InputValidationError("The task exceeds its current assignment allowance")
    return assignment


def execution_fingerprint(task):
    objective = AgentObjective.objects.get(pk=task.objective_record_id)
    assignment = require_assignment_scope(task, objective)
    return context_graph.fingerprint(
        {
            "objective": str(objective.pk),
            "authority_revision": objective.authority_revision,
            "objective_grant": objective.grant,
            "source_bindings": objective.source_bindings,
            "assignment": assignment.model_dump(mode="json", exclude={"state"})
            if assignment
            else None,
            "task_grant": task.grant,
        }
    )


def require_native_scope(task, permit):
    if permit.assignment_key is None:
        return
    plan = snapshot(task)
    pinned = assignment_at(
        task,
        AssignmentRef(key=permit.assignment_key, revision=permit.assignment_revision),
        plan=plan,
    )
    if pinned.task_id != task.pk or pinned.agent_id != task.agent_id:
        raise InputValidationError("The native permit does not match its retained assignment")
    current = next((item for item in plan.assignments if item.key == permit.assignment_key), None)
    if current is None:
        raise InputValidationError("The native assignment has no current authority ceiling")
    required = set(permit.required_operations)
    if not required.issubset(pinned.scope.operations):
        raise InputValidationError("The admitted operation exceeds its retained assignment scope")
    while current:
        if current.state == "cancelled" or not required.issubset(current.scope.operations):
            raise InputValidationError(
                "The native operation is outside its current assignment scope"
            )
        parent = current.parent_assignment
        current = (
            next((item for item in plan.assignments if item.key == parent.key), None)
            if parent
            else None
        )
        if parent and current is None:
            raise InputValidationError("The native assignment lost its controlling scope")


def controlled_keys(task, *, plan=None):
    current = plan or snapshot(task)
    if task.assignment_key is None:
        if AgentObjective.objects.filter(pk=task.objective_record_id, active_episode=task).exists():
            return {item.key for item in current.assignments}
        return set()
    current_assignment(task, plan=current)
    return branch_keys(current, {task.assignment_key}) - {task.assignment_key}


def branch_keys(plan, roots):
    descendants = set(roots)
    while True:
        added = {
            item.key
            for item in plan.assignments
            if item.parent_assignment and item.parent_assignment.key in descendants
        } - descendants
        if not added:
            return descendants
        descendants.update(added)


def acceptance_scope(task, request):
    if task.objective_record_id != request.objective:
        raise InputValidationError("Acceptance belongs to another objective")
    current = snapshot(task)
    obligation = next(
        (item for item in current.obligations if item.key == request.obligation_key), None
    )
    if obligation is None or obligation.revision != request.obligation_revision:
        raise InputValidationError("The obligation revision is no longer current")
    producer = obligation_owner(
        current, AssignmentRef(key=obligation.key, revision=obligation.revision)
    )
    if (producer.key if producer else None, producer.revision if producer else None) != (
        request.assignment_key,
        request.assignment_revision,
    ):
        raise InputValidationError("Acceptance does not identify the current producing assignment")
    if task.assignment_key is not None:
        own = current_assignment(task, plan=current)
        target = Prerequisite(
            assignment=AssignmentRef(key=producer.key, revision=producer.revision)
            if producer
            else None,
            obligation=AssignmentRef(key=obligation.key, revision=obligation.revision),
        )
        evidence_target = findings.EvidenceTarget(
            assignment_key=request.assignment_key,
            assignment_revision=request.assignment_revision,
            obligation_key=request.obligation_key,
            obligation_revision=request.obligation_revision,
        )
        reviewing = any(
            definition.output_kind == "review"
            and AssignmentRef(key=definition.key, revision=definition.revision)
            in own.obligation_ids
            and evidence_target in definition.validator_parameters.targets
            for definition in current.obligations
        )
        if (
            producer
            and producer.key == own.key
            or target in own.prerequisites
            or producer
            and producer.key in controlled_keys(task, plan=current)
        ):
            pass
        elif not reviewing:
            raise InputValidationError("This assignment cannot accept unrelated work")
    if (
        request.validator != obligation.validator
        or request.validator_parameters != obligation.validator_parameters
        or request.validity != obligation.validity
    ):
        raise InputValidationError("Acceptance must preserve the obligation's validation contract")
    return current, obligation


def obligation_owner(plan, reference):
    return next(
        (item for item in plan.assignments if item.owns_work and reference in item.obligation_ids),
        None,
    )


def prerequisites(plan, assignment):
    required = list(assignment.prerequisites)
    for prerequisite in assignment.prerequisites:
        obligation = next(
            item for item in plan.obligations if item.key == prerequisite.obligation.key
        )
        review = obligation.required_review
        if review and review not in assignment.obligation_ids:
            owner = obligation_owner(plan, review)
            target = Prerequisite(
                assignment=AssignmentRef(key=owner.key, revision=owner.revision) if owner else None,
                obligation=review,
            )
            if target not in required:
                required.append(target)
    return required


def scope_grant(scope, inherited):
    return {
        **inherited,
        **scope.limits.model_dump(mode="json", exclude_none=True),
        "operations": scope.operations,
        "decision_allowance": scope.decision_allowance,
        "max_children": scope.max_children,
        "shared_reads": [str(identifier) for identifier in scope.receipt_bindings],
    }


def resolve_limits(definitions, entries, task, objective):
    # The validated graph is acyclic. A single revision can list children before their parents.
    for key, definition in definitions.items():
        grants = [task.grant, objective.grant]
        parent = definition.parent_assignment
        while parent:
            owner = definitions.get(parent.key) or entries[parent.key]
            grants.append(owner.scope.limits.model_dump(exclude_unset=True))
            parent = owner.parent_assignment
        limits = definition.scope.limits.model_dump(exclude_unset=True)
        for name in TaskLimits.model_fields.keys() - limits.keys():
            values = [grant[name] for grant in grants if grant.get(name) is not None]
            if values:
                limits[name] = min(values, key=Decimal)
        entries[key].scope.limits = TaskLimits.model_validate(limits)


def require_scope(scope, ceiling):
    allowed = ceiling.get("operations")
    if set(scope.operations) - platform_operations.OPERATIONS.keys() or (
        allowed is not None and set(scope.operations) - set(allowed)
    ):
        raise InputValidationError("Assignment operations exceed their admitted authority")
    inherited_limits = TaskLimits.model_validate(
        {key: ceiling[key] for key in TaskLimits.model_fields if key in ceiling}
    ).model_dump()
    for name, value in scope.limits.model_dump().items():
        upper = inherited_limits[name]
        if upper is not None and (value is None or value > upper):
            raise InputValidationError(f"Assignment {name} exceeds its admitted authority")
    if scope.max_children > ceiling.get("max_children", 0):
        raise InputValidationError("Assignment delegation allowance exceeds its scope")


def require_obligation_validator(obligation):
    if not obligation.operation:
        return
    operation = platform_operations.OPERATIONS[obligation.operation]
    if obligation.output_kind == "review":
        if not operation.inspection_stamps:
            raise InputValidationError("The operation cannot provide a verifiable inspection")
    elif obligation.validator not in operation.acceptance_validators:
        raise InputValidationError("The operation cannot validate the requested output")


def validate_assignment(task, assignment, plan, objective):
    if "delegate" not in task.grant.get("families", []):
        raise InputValidationError("The controller no longer permits delegation")
    if len(controlled_keys(task, plan=plan)) > task.grant.get("max_children", 0):
        raise InputValidationError("The controller delegation allowance is exhausted")
    agent = ManagedAgent.objects.filter(
        project_id=task.project_id, pk=assignment.agent_id, enabled=True
    ).first()
    if agent is None:
        raise InputValidationError("Choose an enabled agent in this project")
    ceiling = objective.grant
    if assignment.parent_assignment:
        parent = next(
            item for item in plan.assignments if item.key == assignment.parent_assignment.key
        )
        if parent.state in {"cancelled", "superseded"}:
            raise InputValidationError("The logical parent no longer permits delegation")
        ceiling = scope_grant(parent.scope, ceiling)
    require_scope(assignment.scope, ceiling)
    require_scope(assignment.scope, task.grant)
    candidate = AgentTask(
        project_id=task.project_id,
        agent=agent,
        grant=scope_grant(assignment.scope, objective.grant),
    )
    caller = Caller(task.project, task.event.created_at, task=candidate)
    for reference in assignment.obligation_ids:
        obligation = next(item for item in plan.obligations if item.key == reference.key)
        if (
            agent.specialty == "training"
            and obligation.output_kind in {"artifact", "execution", "proposal", "launch"}
            and obligation.operation != "train_model"
            and not (
                obligation.output_kind == "proposal"
                and obligation.operation == "estimate_training_plan"
            )
        ):
            raise InputValidationError(
                "Training requires train_model. Select the validator for the requested outcome. Assign preparation to Data."
            )
        if (
            obligation.operation == "train_model"
            and obligation.output_kind in {"artifact", "execution", "proposal", "launch"}
            and agent.specialty != "training"
            and (
                agent.specialty
                or ManagedAgent.objects.filter(
                    project_id=task.project_id, specialty="training", enabled=True
                ).exists()
            )
        ):
            raise InputValidationError("Assign native training to the enabled Training specialist")
        require_obligation_validator(obligation)
        if obligation.operation:
            operation = platform_operations.OPERATIONS[obligation.operation]
            if not operation.allowed(caller):
                raise InputValidationError(
                    "The assigned agent cannot perform the obligation operation"
                )
    for identifier in assignment.scope.receipt_bindings:
        receipts.reachable(task, identifier)


def fence_assignments(task, identifiers, reason, *, source="assignment_revision", actor=None):
    from overbae.services.platform_operations import lifecycle  # Lifecycle uses plan authority.

    now = timezone.now()
    selected = AgentTask.objects.filter(
        objective_record_id=task.objective_record_id, pk__in=identifiers
    )
    AgentRun.objects.filter(
        task__in=selected, state__in=["prepared", "calling", "answered", "invalid_response"]
    ).filter(
        Q(action__isnull=True) | Q(action__state="prepared", action__native_state__isnull=True)
    ).update(state="superseded", recovery_after=now)
    AgentAction.objects.filter(
        run__task__in=selected, state="prepared", native_state__isnull=True
    ).update(state="failed", result={"state": "not_authorized", "error": reason})
    plan = snapshot(task)
    activity.cancel_tasks(
        selected,
        reason=reason,
        source=source,
        controller_task=str(task.pk),
        plan_revision=plan.revision,
        **({"action": str(plan.action)} if plan.action else {}),
        **({"actor": str(actor.pk)} if actor else {}),
    )
    for assignment_task in selected:
        lifecycle.cancel(assignment_task)


def invalidate_dependants(previous, updated, invalid):
    entries = {item.key: item for item in updated.assignments}
    while True:
        affected = {
            item.key
            for item in updated.assignments
            if item.key not in invalid
            and (
                any(
                    p.assignment and p.assignment.key in invalid
                    for p in prerequisites(previous, item)
                )
                or item.parent_assignment
                and entries[item.parent_assignment.key].state in {"cancelled", "superseded"}
            )
        }
        if not affected:
            return
        invalid.update(affected)
        for item in updated.assignments:
            if item.key in affected:
                item.state = "superseded"


@transaction.atomic
def cancel_task_branch(task, *, actor=None):
    Project.objects.lock(task.project_id)
    objective = AgentObjective.objects.get(pk=task.objective_record_id)
    previous = snapshot(task)
    if task.assignment_key:
        cancelled = branch_keys(previous, {task.assignment_key})
    elif objective.active_episode_id == task.pk:
        cancelled = {item.key for item in previous.assignments}
    else:
        cancelled = set()
    updated = previous.model_copy(deep=True)
    for item in updated.assignments:
        if item.key in cancelled:
            item.state = "cancelled"
    affected = set(cancelled)
    invalidate_dependants(previous, updated, affected)
    if updated != previous:
        updated.revision += 1
        updated.actor = task.pk
        updated.action = None
        updated.reason = "Task branch cancelled"
        retain_snapshot(
            task, previous, updated, cause={"cancel_task": str(task.pk), "plan": previous.revision}
        )
    selected = set(
        AgentTask.objects.filter(
            objective_record_id=objective.pk,
            assignment_key__in=affected,
        ).values_list("pk", flat=True)
    ) | {task.pk}
    fence_assignments(task, selected, "Task branch cancelled", source="task_cancel", actor=actor)
    return selected


@transaction.atomic
def update_assignments(
    task,
    *,
    expected_revision,
    assignments=(),
    obligations=(),
    cancel=(),
    reason,
    cause,
    action=None,
):
    from overbae.services.agents import objectives  # Objective admission reads plan authority.

    Project.objects.lock(task.project_id)
    objective = objectives.require_task(task)
    if not reason.strip() or not (assignments or obligations or cancel):
        raise InvalidFieldError(
            "Supply a plan change and its reason", field="assignments", code="missing"
        )
    if "delegate" not in task.grant.get("families", []) and (assignments or cancel):
        raise InputValidationError("This task cannot assign work")
    definitions = [AssignmentDefinition.model_validate(item) for item in assignments]
    definitions_by_key = {item.key: item for item in definitions}
    changes = [Obligation.model_validate(item) for item in obligations]
    for index, item in enumerate(changes):
        operation = platform_operations.OPERATIONS.get(item.operation)
        if item.output_kind == "launch" and objective.grant.get("deliverable") != "launch":
            raise InputValidationError(
                "Launch-only completion requires an explicit launch objective"
            )
        if (
            item.output_kind == "proposal"
            and objective.grant.get("deliverable") != "proposal"
            and not (operation and operation.proposal_source)
        ):
            raise InputValidationError("A proposal requires a proposal-only objective")
        if (
            objective.grant.get("deliverable") == "proposal"
            and operation
            and operation.start_action
            and item.output_kind in {"artifact", "execution"}
        ):
            if (
                item.references
                or item.validator_parameters.model_dump(exclude_defaults=True)
                or item.required_review
            ):
                raise InputValidationError(
                    "A proposed plan cannot supply executed outputs or reviews"
                )
            changes[index] = Obligation.model_validate(
                {
                    **item.model_dump(exclude={"validator", "validator_parameters"}),
                    "output_kind": "proposal",
                }
            )
    identity = context_graph.fingerprint(
        {
            "task": str(task.pk),
            "expected_revision": expected_revision,
            "assignments": [
                item.model_dump(mode="json", exclude_unset=True) for item in definitions
            ],
            "obligations": [item.model_dump(mode="json") for item in changes],
            "cancel": list(cancel),
            "reason": reason,
            "action": str(action.pk) if action else None,
        }
    )
    request_key = objectives.input_key("plan_request", cause)
    existing = objective.events.filter(objective_key=request_key).first()
    if existing:
        if existing.payload["fingerprint"] != identity:
            raise InputValidationError("This plan request already has different content")
        return PlanSnapshot.model_validate(
            objective.events.get(pk=existing.payload["plan_event"]).payload
        )
    previous = snapshot(task)
    if previous.revision != expected_revision:
        raise InputValidationError("The shared plan changed. Read its current revision")
    if (
        len(definitions_by_key) != len(definitions)
        or len({item.key for item in changes}) != len(changes)
        or len(set(cancel)) != len(cancel)
    ):
        raise InputValidationError("Choose each plan entry once")
    controlled = controlled_keys(task, plan=previous)
    before = {item.key: item for item in previous.assignments}
    entries = {key: item.model_copy(deep=True) for key, item in before.items()}
    outputs = {item.key: item for item in previous.obligations}
    for definition in definitions:
        prior = before.get(definition.key)
        if prior and definition.key not in controlled:
            raise InputValidationError("This task cannot revise another assignment")
        if (
            not prior
            and task.assignment_key is not None
            and definition.parent_assignment
            != AssignmentRef(key=task.assignment_key, revision=task.assignment_revision)
        ):
            raise InputValidationError("A specialist must own its new delegation")
        if not prior and definition.parent_assignment:
            parent = definitions_by_key.get(definition.parent_assignment.key) or before.get(
                definition.parent_assignment.key
            )
            if parent is None or parent.revision != definition.parent_assignment.revision:
                raise InputValidationError("New delegation must name the current logical parent")
        if (
            prior
            and definition.revision != prior.revision + 1
            or not prior
            and definition.revision != 1
        ):
            raise InputValidationError("A changed assignment must use its next revision")
        if prior:
            definition.scope.decision_allowance = prior.scope.decision_allowance
        entries[definition.key] = Assignment(**definition.model_dump())
    for key in cancel:
        if key not in controlled:
            raise InputValidationError("This task cannot cancel that assignment")
        if entries[key].state == "cancelled":
            raise InvalidFieldError(
                "This assignment is already cancelled", field="cancel_assignments", code="no_change"
            )
        entries[key] = entries[key].model_copy(update={"state": "cancelled"})
    for definition in changes:
        require_obligation_validator(definition)
        prior = outputs.get(definition.key)
        if task.assignment_key is not None:
            owner = (
                obligation_owner(previous, AssignmentRef(key=prior.key, revision=prior.revision))
                if prior
                else None
            )
            if owner and owner.key not in controlled or prior and owner is None:
                raise InputValidationError("A specialist cannot revise another owner's obligation")
            next_owner = next(
                (
                    entry
                    for entry in entries.values()
                    if entry.owns_work
                    and AssignmentRef(key=definition.key, revision=definition.revision)
                    in entry.obligation_ids
                ),
                None,
            )
            if next_owner is None or next_owner.key not in controlled | (
                definitions_by_key.keys() - before.keys()
            ):
                raise InputValidationError(
                    "A specialist's obligation must belong to its descendant"
                )
        if (
            prior
            and definition.revision != prior.revision + 1
            or not prior
            and definition.revision != 1
        ):
            expected = prior.revision + 1 if prior else 1
            raise InputValidationError(
                f"Use revision {expected} for obligation {definition.key} and update its producing assignment or cancel it."
            )
        outputs[definition.key] = definition
    # Resolve omitted owners once when the edge is authored. Never move existing pins.
    owners = {
        (ref.key, ref.revision): AssignmentRef(key=item.key, revision=item.revision)
        for item in entries.values()
        if item.owns_work
        for ref in item.obligation_ids
    }
    for key in definitions_by_key:
        item = entries[key]
        for pin in [
            *item.prerequisites,
            *(binding.prerequisite for binding in item.input_bindings),
        ]:
            if pin.assignment is None:
                pin.assignment = owners.get((pin.obligation.key, pin.obligation.revision))
    invalid = set(definitions_by_key) | set(cancel)
    changed_outputs = {item.key for item in changes}
    proposed = previous.model_copy(
        update={"assignments": list(entries.values()), "obligations": list(outputs.values())}
    )
    invalid.update(
        item.key
        for item in entries.values()
        if item.key not in invalid
        and {p.model_dump_json() for p in prerequisites(previous, item)}
        != {p.model_dump_json() for p in prerequisites(proposed, item)}
    )
    # Pending consumers retain their pins. Only a later explicit revision can bind replacement work.
    while True:
        added = {
            item.key
            for item in entries.values()
            if item.key not in invalid
            and (
                any(
                    p.assignment
                    and p.assignment.key in invalid
                    or p.assignment is None
                    and p.obligation.key in changed_outputs
                    for p in prerequisites(previous, item)
                )
                or item.parent_assignment
                and item.parent_assignment.key in cancel
            )
        }
        if not added:
            break
        invalid.update(added)
    for key in invalid - definitions_by_key.keys() - set(cancel):
        entries[key] = entries[key].model_copy(update={"state": "superseded"})
    try:
        updated = PlanSnapshot(
            revision=previous.revision + 1,
            assignments=list(entries.values()),
            obligations=list(outputs.values()),
            actor=task.pk,
            action=action.pk if action else None,
            reason=reason,
        )
    except ValidationError as error:
        raise InputValidationError(error.errors(include_input=False)[0]["msg"]) from error
    if task.assignment_key is not None:
        for old_obligation in previous.obligations:
            old_owner = obligation_owner(
                previous, AssignmentRef(key=old_obligation.key, revision=old_obligation.revision)
            )
            new_obligation = outputs[old_obligation.key]
            new_owner = obligation_owner(
                updated, AssignmentRef(key=new_obligation.key, revision=new_obligation.revision)
            )
            before_key, after_key = (
                old_owner.key if old_owner else None,
                new_owner.key if new_owner else None,
            )
            if before_key != after_key and (
                before_key not in controlled
                or after_key not in controlled | (definitions_by_key.keys() - before.keys())
            ):
                raise InputValidationError(
                    "A specialist cannot transfer another owner's obligation"
                )
    if len(updated.assignments) > objective.grant["max_children"]:
        raise InputValidationError("The objective delegation allowance is exhausted")
    resolve_limits(definitions_by_key, entries, task, objective)
    for parent in updated.assignments:
        descendants = branch_keys(updated, {parent.key})
        if len(descendants) - 1 > parent.scope.max_children:
            raise InputValidationError("The assignment delegation allowance is exhausted")
    for key in definitions_by_key:
        if entries[key].state != "cancelled":
            validate_assignment(task, entries[key], updated, objective)
        else:
            require_scope(entries[key].scope, objective.grant)
    for item in updated.assignments:
        if item.key not in definitions_by_key and item.state not in {"cancelled", "superseded"}:
            try:
                require_scope(
                    item.scope,
                    scope_grant(entries[item.parent_assignment.key].scope, objective.grant)
                    if item.parent_assignment
                    else objective.grant,
                )
            except InputValidationError:
                invalid.add(item.key)
                item.state = "superseded"
    invalidate_dependants(previous, updated, invalid)
    retained = retain_snapshot(task, previous, updated, cause=cause)
    AgentTaskEvent.objects.create(
        task=task,
        objective_record=objective,
        key=request_key,
        objective_key=request_key,
        kind="plan_requested",
        payload={
            "fingerprint": identity,
            "plan_event": objective.events.get(
                objective_key="plan:" + context_graph.fingerprint(cause)
            ).pk,
        },
    )
    fence_assignments(
        task,
        [before[key].task_id for key in invalid if key in before and before[key].task_id],
        "The assignment or its inputs changed",
    )
    return retained


def events(task):
    return AgentTaskEvent.objects.filter(
        objective_record_id=task.objective_record_id, kind="plan_updated"
    )


def latest(task):
    return snapshot(task).model_dump(mode="json")


def page(task, after, limit):
    rows = list(
        events(task).filter(id__gt=after).order_by("id").values("id", "payload")[: limit + 1]
    )
    return {
        "revisions": [r["payload"] for r in rows[:limit]],
        "next_cursor": rows[limit - 1]["id"] if len(rows) > limit else None,
    }


def obligation_context(task, plan, own):
    owned = {item.key for item in own.obligation_ids} if own else set()
    items = []
    current = {}
    for item in plan.obligations:
        if own and item.key not in owned:
            items.append(
                item.model_dump(
                    mode="json",
                    include={"key", "revision", "description", "required", "output_kind"},
                )
            )
            continue
        owner = obligation_owner(plan, AssignmentRef(key=item.key, revision=item.revision))
        key = (
            item.key,
            item.revision,
            owner.key if owner else None,
            owner.revision if owner else None,
        )
        current[key] = item.model_dump(mode="json")
        items.append(current[key])
    if current:
        # Match both revisions. A previous assignee's validation cannot satisfy a replacement.
        statuses = (
            task.objective_record.events.filter(kind="acceptance_recorded")
            .order_by("id")
            .values_list(
                "payload__request__obligation_key",
                "payload__request__obligation_revision",
                "payload__request__assignment_key",
                "payload__request__assignment_revision",
                "payload__result__status",
            )
        )
        for name, revision, assignment, assigned_revision, status in statuses:
            if entry := current.get((name, revision, assignment, assigned_revision)):
                entry["last_validation"] = status
    return items


def accepted_inputs(task):
    saved = task.grant.get("accepted_inputs", {})
    ids = task.grant.get("input_acceptances", [])
    if not ids and not saved:
        return {"bindings": {}, "acceptances": []}
    projection = receipts.current_projection.get()
    key = (
        "prerequisites",
        task.pk,
        task.version,
        task.assignment_revision,
        context_graph.fingerprint(task.grant),
    )
    if projection is not None and key in projection:
        return projection[key]

    own = current_assignment(task)
    caller = Caller(task.project, task.event.created_at, task=task)
    bindings = {name: {"unavailable": True} for name in saved}
    acceptances = []
    for event in task.objective_record.events.filter(
        kind="acceptance_recorded", pk__in=ids
    ).order_by("id"):
        request = findings.AcceptanceRequest.model_validate(event.payload["request"])
        retained = findings.AcceptanceResult.model_validate(event.payload["result"])
        try:
            _, obligation = acceptance_scope(task, request)
        except InputValidationError:
            acceptances.append({"event": event.pk, "unavailable": True})
            continue
        if not findings.confirms_acceptance(caller, request, obligation, retained):
            acceptances.append({"event": event.pk, "unavailable": True})
            continue
        if any(
            receipts.bound_outputs(task, identifier) is not None for identifier in request.actions
        ):
            acceptances.append(
                {
                    "event": event.pk,
                    "obligation": request.obligation_key,
                    "status": retained.status,
                    "outputs": [
                        ref
                        for ref in retained.outputs
                        if any(b["reference"] == ref for b in saved.values())
                    ],
                }
            )
        else:
            acceptances.append(
                {
                    "event": event.pk,
                    "request": event.payload["request"],
                    "observation": event.payload["result"],
                }
            )
        stamps = {s.reference: s.fingerprint for s in retained.source_stamps}
        target = Prerequisite(
            assignment=AssignmentRef(
                key=request.assignment_key, revision=request.assignment_revision
            )
            if request.assignment_key
            else None,
            obligation=AssignmentRef(
                key=request.obligation_key, revision=request.obligation_revision
            ),
        )
        for binding in own.input_bindings if own else ():
            value = saved.get(binding.name)
            reference = binding.output_reference
            if (
                binding.prerequisite == target
                and value
                and value["reference"] == reference
                and reference in retained.outputs
                and stamps.get(reference) == value["fingerprint"]
            ):
                bindings[binding.name] = value
    result = {"bindings": bindings, "acceptances": acceptances}
    if projection is not None:
        projection[key] = result
    return result


def context(task, *, include_evidence=True):
    plan = snapshot(task)
    own = current_assignment(task, plan=plan)
    controlled = controlled_keys(task, plan=plan)
    visible = controlled | ({own.key} if own else set())
    dependencies = {}
    for event in (
        task.objective_record.events.filter(
            kind="dependency_needed",
            recipient_key=task.assignment_key,
            payload__input__assignment__key__in=visible,
        )
        .select_related("task")
        .order_by("id")
    ):
        payload = receipts.feedback_projection(task, event)
        reference = payload.get("assignment") or {}
        if reference.get("key") in visible and payload.get("reason"):
            dependencies[(reference["key"], reference["revision"])] = {
                key: payload[key] for key in ("reason", "bindings") if key in payload
            }
    assignments = []
    for item in plan.assignments:
        value = item.model_dump(mode="json")
        if own is not None and item.key not in visible:
            value = {key: value[key] for key in ("key", "revision", "agent_id", "state")}
        elif item.state == "waiting" and (item.key, item.revision) in dependencies:
            value["dependency"] = dependencies[(item.key, item.revision)]
        assignments.append(value)
    return {
        "shared_plan": {
            "revision": plan.revision,
            "assignments": assignments,
            "obligations": obligation_context(task, plan, own),
            "your_assignment": own.key if own else None,
            "controlled_assignments": sorted(controlled),
            "accepted_prerequisites": accepted_inputs(task)["acceptances"]
            if include_evidence
            else [{"event": identifier} for identifier in task.grant.get("input_acceptances", ())],
        }
    }


def related_tasks(task, *, descendants=False):
    plan = snapshot(task)
    own = current_assignment(task, plan=plan)
    if own is None:
        return task.objective_record.tasks.exclude(pk=task.pk)
    keys = (
        controlled_keys(task, plan=plan)
        if descendants
        else {
            item.key
            for item in plan.assignments
            if item.parent_assignment and item.parent_assignment.key == own.key
        }
    )
    return task.objective_record.tasks.filter(assignment_key__in=keys)


def outstanding(task):
    from overbae.services.agents import coordination, scheduling  # Coordination validates plans.

    plan = snapshot(task)
    missing = []
    for obligation in coordination.required_obligations(task, plan):
        evidence = scheduling.nominated_evidence(task, coordination.target(plan, obligation))
        if evidence is None or evidence.payload["result"]["status"] != "accepted":
            missing.append(obligation.key)
    return missing
