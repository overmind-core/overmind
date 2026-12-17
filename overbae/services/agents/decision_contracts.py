import json
from copy import deepcopy
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, create_model

from agent_runtime.hermes import tool_round
from agent_runtime.hermes.tool_round import InvalidDecisionError as InvalidDecisionError
from overbae.core.errors import InputValidationError
from overbae.core.utils import fingerprint
from overbae.models import AgentAction
from overbae.services.agents import context, coordination, findings, plans
from overbae.services.platform_operations.contracts import ActionID, Caller


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: str = Field(min_length=1, max_length=64)
    text: str = Field(default="", max_length=12000)
    expected_plan_revision: int | None = Field(default=None, ge=0)
    assignments: list[plans.AssignmentDefinition] = Field(default_factory=list)
    obligations: list[plans.Obligation] = Field(default_factory=list)
    cancel_assignments: list[str] = Field(default_factory=list)
    assignment: plans.AssignmentRef | None = None
    nominations: list[coordination.Nomination] = Field(default_factory=list)
    feedback: coordination.Feedback | None = None
    handled_inputs: list[int] = Field(default_factory=list, max_length=20)
    review_coverage: list[findings.ReviewOutput] = Field(default_factory=list)
    source_action: ActionID | None = Field(
        default=None,
        description="When finishing a contracted finding, supply the ID of the successful originating action.",
    )
    evidence_actions: list[ActionID] = Field(
        default_factory=list,
        description="Cite originating source reads, including child or predecessor reads. Finish includes accepted output origins automatically. Omit plan, coordination and catalogue actions.",
    )
    record_ids: list[UUID] = Field(
        default_factory=list,
        description="For partial finish or report_gap, identify verified project records in your evidence_actions so the parent receives their source facts.",
    )
    unresolved: list[str] = Field(
        default_factory=list,
        description="Deliverables missing from this task's own assignment. For an independent review, a verified missing artifact is a verdict in text. Use unresolved only when your own assignment is incomplete.",
    )
    limitations: list[str] = Field(
        default_factory=list,
        description="Uncertainties or optional follow-up that do not prevent delivery. Put missing requested outcomes in unresolved.",
    )
    parameters: dict[str, JsonValue] = Field(default_factory=dict)


COORDINATION_FIELDS = {
    "revise_plan": (
        "expected_plan_revision",
        "assignments",
        "obligations",
        "cancel_assignments",
        "text",
    ),
    "continue_assignment": ("expected_plan_revision", "assignments", "obligations", "text"),
    "cancel_assignment": ("expected_plan_revision", "assignment", "text"),
    "inspect_plan": (),
    "validate_outputs": ("nominations", "review_coverage"),
    "send_feedback": ("feedback", "text"),
    "describe_operation": ("text",),
    "wait": (),
    "report_missing_input": ("text",),
    "report_gap": ("text", "evidence_actions", "record_ids"),
    "finish": (
        "text",
        "source_action",
        "evidence_actions",
        "record_ids",
        "unresolved",
        "limitations",
        "nominations",
        "review_coverage",
    ),
}


def fields(*names):
    return {
        name: (Decision.model_fields[name].annotation, deepcopy(Decision.model_fields[name]))
        for name in names
    }


def coordination_tools():
    for name, names in COORDINATION_FIELDS.items():
        arguments = fields("handled_inputs", *names)
        if "expected_plan_revision" in names:
            arguments["expected_plan_revision"] = (int, Field(ge=0))
        if name == "cancel_assignment":
            arguments["assignment"] = (plans.AssignmentRef, ...)
        if name == "continue_assignment":
            arguments["assignments"] = (
                list[plans.AssignmentDefinition],
                Field(min_length=1, max_length=1),
            )
        if name == "send_feedback":
            arguments["feedback"] = (coordination.Feedback, ...)
        if name == "validate_outputs":
            arguments["nominations"] = (list[coordination.Nomination], Field(min_length=1))
        if name in {
            "report_gap",
            "report_missing_input",
            "send_feedback",
            "revise_plan",
            "continue_assignment",
            "cancel_assignment",
        }:
            arguments["text"] = (str, Field(min_length=1, max_length=12000, pattern=r"\S"))
        if name == "describe_operation":
            arguments["text"] = (
                str,
                Field(
                    min_length=1,
                    pattern=r"\S",
                    description="Exact operation name or native:<name> from the catalogue. Use search_tools for a free-text query.",
                ),
            )
        schema = create_model(
            name, __config__=ConfigDict(extra="forbid"), **arguments
        ).model_json_schema(by_alias=True)
        if "assignments" in names:
            for prop in schema["$defs"]["TaskLimits"]["properties"].values():
                prop.pop("default", None)
        if "obligations" in names:
            schema["$defs"]["Obligation"]["required"].remove("validator")
        if name == "revise_plan":
            schema["anyOf"] = [
                {"required": [key], "properties": {key: {"minItems": 1}}}
                for key in ("assignments", "obligations", "cancel_assignments")
            ]
        yield {"name": name, "parameters": schema}


def selected_operations(task):
    from overbae.services import platform_operations  # The registry imports decision consumers.

    caller = Caller(task.project, task.event.created_at, task=task)
    available = {
        name: operation
        for name, operation in platform_operations.OPERATIONS.items()
        if operation.allowed(caller)
    }
    names = {name for name, operation in available.items() if operation.audience == "catalogue"}
    granted = task.grant.get("operations")
    if granted is not None:
        names.update(name for name in granted if name in available)
    kinds = {reference.partition(":")[0] for reference in context.declared_sources(caller)}
    names.update(
        name for name, operation in available.items() if kinds.intersection(operation.source_kinds)
    )
    plan = plans.snapshot(task)
    names.update(
        obligation.operation
        for obligation in coordination.required_obligations(task, plan)
        if obligation.operation in available
    )
    history = AgentAction.objects.filter(
        run__task__objective_record_id=task.objective_record_id,
        run__task__assignment_key=task.assignment_key,
        state="succeeded",
        operation__in=("describe_operation", "search_tools"),
    )
    descriptions = history.filter(operation="describe_operation").values_list(
        "result__name", flat=True
    )
    names.update(available.keys() & set(descriptions.order_by().distinct()))
    lookups = history.filter(operation="search_tools").values_list("result__tools", flat=True)
    for entries in lookups.iterator():
        if (
            entries
            and len(entries) == 1
            and ("input_schema" in entries[0] or "schema_path" in entries[0])
        ):
            name = entries[0]["id"].removeprefix("native:")
            if name in available:
                names.add(name)
    return [available[name] for name in sorted(names)]


def retain(operations, instructions):
    operations = tuple(operations)
    functions = list(coordination_tools())
    for operation in operations:
        schema = operation.arguments.model_json_schema(by_alias=True)
        schema["properties"]["handled_inputs"] = {"type": "array", "items": {"type": "integer"}}
        functions.append(
            {"name": operation.name, "description": operation.description, "parameters": schema}
        )
    value = {
        "tools": [{"type": "function", "function": function} for function in functions],
        "operations": {operation.name: operation.contract() for operation in operations},
        "instructions": instructions,
        "instruction_fingerprint": fingerprint(instructions),
    }
    return {**value, "fingerprint": fingerprint(value)}


def require_contract(contract):
    if not contract or contract.get("fingerprint") != fingerprint(
        {key: item for key, item in contract.items() if key != "fingerprint"}
    ):
        raise InputValidationError("The retained decision contract is unavailable")


def retained_decision(run):
    require_contract(run.packet.get("decision_contract"))
    if run.packet.get("round_fingerprint") != fingerprint(
        [run.packet.get("decision_output"), run.response]
    ):
        raise InputValidationError("The retained decision changed after receipt")
    return run.response


def selected_decision(run):
    value = retained_decision(run)
    return value["calls"][run.call_metrics.get("call_index", 0)]


def decode(contract, value, *, taken=()):
    require_contract(contract)
    try:
        if isinstance(value, str):
            value = json.loads(value, object_pairs_hook=tool_round.unique_object)
        calls = tool_round.prepare_tool_calls(contract["tools"], value["tool_calls"], taken=taken)
    except InvalidDecisionError:
        raise
    except (KeyError, TypeError, ValueError) as error:
        raise InvalidDecisionError("invalid_json") from error
    return decisions(calls)


def decisions(calls):
    if not calls:
        raise InvalidDecisionError("missing_tool_calls")
    if all(call.error for call in calls):
        first = calls[0].error
        raise InvalidDecisionError(first["code"], first["field"])
    result = []
    for call in calls:
        if call.error:
            result.append({"operation": call.name, "invalid_call": call.error})
        elif call.name in COORDINATION_FIELDS:
            result.append({"operation": call.name, **call.parameters})
        else:
            params = dict(call.parameters)
            metadata = (
                {"handled_inputs": params.pop("handled_inputs")}
                if "handled_inputs" in params
                else {}
            )
            result.append({"operation": call.name, "parameters": params, **metadata})
    return {"operation": "calls", "calls": result, "tool_call_ids": [tc.id for tc in calls]}
