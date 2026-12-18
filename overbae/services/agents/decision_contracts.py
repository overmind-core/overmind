import json
import re
from copy import deepcopy
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, create_model

from agent_runtime.hermes import tool_round
from agent_runtime.hermes.tool_round import InvalidDecisionError as InvalidDecisionError
from overbae.core.errors import InputValidationError
from overbae.core.utils import fingerprint
from overbae.models import AgentAction
from overbae.services.agents import context, coordination, findings, plans, procedures
from overbae.services.platform_operations.contracts import ActionID, Caller


class Delegation(findings.EvidenceContract):
    agent_id: UUID
    goal: str = Field(min_length=1, max_length=12000)
    context: str = Field(default="", max_length=2500)
    operation: str | None = Field(
        default=None,
        description="Required native operation for a verifiable output. Omit for an investigation.",
    )
    outcome: findings.OutputKind | None = Field(
        default=None,
        description="Optional when operation is supplied. Omit both for an investigation. Use revise_plan for formal review.",
    )
    sources: list[findings.Reference] = Field(default_factory=list, max_length=32)


class Todo(findings.EvidenceContract):
    id: str = Field(min_length=1, pattern=r"\S")
    content: str = Field(min_length=1, pattern=r"\S")
    status: Literal["pending", "in_progress", "completed", "cancelled"]
    parent: str | None = None


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: str = Field(min_length=1, max_length=64)
    text: str = Field(default="", max_length=12000)
    expected_plan_revision: int | None = Field(default=None, ge=0)
    todos: list[Todo] | None = None
    merge: bool = False
    tasks: list[Delegation] = Field(default_factory=list)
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
    "todo_list": ("todos", "merge"),
    "delegate_task": ("tasks",),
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


def coordination_tools(task=None):
    leaf = task is not None and (
        not task.grant.get("max_children") or "delegate" not in task.grant.get("families", [])
    )
    assigned = task is None or bool(plans.controlled_keys(task))

    for name, names in COORDINATION_FIELDS.items():
        if leaf and name in {
            "delegate_task",
            "revise_plan",
            "continue_assignment",
            "cancel_assignment",
        }:
            continue
        if not assigned and name in {"continue_assignment", "cancel_assignment"}:
            continue
        arguments = fields("handled_inputs", *names)
        if name == "delegate_task":
            arguments["tasks"] = (list[Delegation], Field(min_length=1, max_length=12))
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
                    description="Exact deferred name or native:<name>. Issue all needed descriptions in one response. Use search_tools only for unknown names.",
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
        function = {"name": name, "parameters": schema}
        if name == "todo_list":
            function["description"] = (
                "Optional private checklist for complex work with 3+ steps or multiple requested items. "
                "Read with no arguments. Replace with todos, or merge by id with merge=true. "
                "Order by priority, nest via parent, keep one item in progress and complete only verified work. "
                "Cancel failed items and add revised steps. Does not dispatch or certify work."
            )
        if name == "delegate_task":
            function["description"] = (
                "Each isolated child receives its goal, context and scoped sources. Supply all independent "
                "workstreams in one tasks array for parallel execution. Delegate reasoning-heavy work or "
                "large independent investigations that need separate contexts. Execute simple tool calls, "
                "mechanical sequences and independent lookups directly in a batch. Children cannot ask "
                "the user questions. Verify effects via their receipts. "
                + coordination.delivery_instructions(task)
            )
        if name == "report_missing_input":
            function["description"] = (
                "Return a blocker to the lead. State what failed, exact references and which specialist or permission can unblock it."
            )
        if name == "report_gap":
            function["description"] = (
                "Return a blocker with successful source reads and optional failed action IDs as diagnostics. The lead can arrange a prerequisite."
            )
        yield function


def selected_operations(task, *, sources=None, caller=None):
    from overbae.services import platform_operations  # The registry imports decision consumers.

    caller = caller or Caller(task.project, task.event.created_at, task=task)
    available = {
        name: operation
        for name, operation in platform_operations.OPERATIONS.items()
        if operation.allowed(caller)
    }
    names = {name for name, operation in available.items() if operation.audience == "catalogue"}
    granted = task.grant.get("operations")
    if granted is not None and len(granted) < len(platform_operations.OPERATIONS):
        names.update(name for name in granted if name in available)
    if sources is None:
        _, _, mentions = context.conversation(
            caller, plans.accepted_inputs(task), read_records="read_project_records" in available
        )
        sources = [*mentions, *context.declared_sources(caller)]
    kinds = {reference.partition(":")[0] for reference in sources}
    if task.event.source == "webhook" and isinstance(task.event.payload.get("model"), dict):
        kinds.add("model")
    for procedure in procedures.visible(caller):
        if (task.agent_id and task.agent.specialty) or (
            not task.agent_id and kinds.intersection(procedure.source_kinds)
        ):
            names.update(available.keys() & set(procedure.operations))
    if kinds.intersection({"cell", "dataset"}):
        names.update(available.keys() & {"read_project_records", "inspect_dataset_contract"})
    names.update(
        name for name, operation in available.items() if kinds.intersection(operation.source_kinds)
    )
    if "inspect_receipt" in available and task.children.exists():
        names.add("inspect_receipt")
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
    names.update(
        AgentAction.objects.filter(run__task=task, state="succeeded", operation__in=available)
        .order_by()
        .values_list("operation", flat=True)
        .distinct()
    )
    descriptions = history.filter(operation="describe_operation").values_list(
        "result__name", flat=True
    )
    names.update(available.keys() & set(descriptions.order_by().distinct()))
    lookups = (
        history.filter(operation="search_tools")
        .order_by("-created_at", "-pk")
        .values_list("result__tools", flat=True)
    )
    for index, entries in enumerate(lookups.iterator()):
        if index == 0 and entries:
            names.update(entry["name"] for entry in entries[:3] if entry.get("name") in available)
        if (
            entries
            and len(entries) == 1
            and ("input_schema" in entries[0] or "schema_path" in entries[0])
        ):
            name = entries[0]["id"].removeprefix("native:")
            if name in available:
                names.add(name)
    return [available[name] for name in sorted(names)]


def compact_schema(schema):
    if isinstance(schema, list):
        return [compact_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    return {
        key: {name: compact_schema(prop) for name, prop in value.items()}
        if key in {"properties", "$defs"}
        else compact_schema(value)
        for key, value in schema.items()
        if key not in {"title", "default"}
    }


def compact_plan_edit(function):
    schema = function["parameters"]
    properties = dict(schema["properties"])
    for key in ("assignments", "obligations", "cancel_assignments"):
        if key in properties:
            properties[key] = {**properties[key], "items": {"type": "object"}}
    parameters = {key: value for key, value in schema.items() if key != "$defs"}
    parameters["properties"] = properties
    return {
        **function,
        "parameters": parameters,
        "description": "For advanced plan edits, call inspect_plan first to load assignment and obligation schemas. Use delegate_task for independent work.",
    }


def validation_tools(contract):
    # The stored tools match the wire. Restore full constraints before decoding any call.
    schemas = contract.get("validation_schemas", {})
    return [
        {**tool, "function": {**tool["function"], "parameters": schemas[tool["function"]["name"]]}}
        if tool["function"]["name"] in schemas
        else tool
        for tool in contract["tools"]
    ]


def retain(operations, instructions, *, task=None):
    operations = tuple(operations)
    functions = list(coordination_tools(task))
    for function in functions:
        function["parameters"] = compact_schema(function["parameters"])
    for operation in operations:
        schema = operation.arguments.model_json_schema(by_alias=True)
        schema["properties"]["handled_inputs"] = {"type": "array", "items": {"type": "integer"}}
        functions.append(
            {"name": operation.name, "description": operation.description, "parameters": schema}
        )
    validation_schemas = {}
    if (
        task
        and task.grant.get("max_children")
        and not AgentAction.objects.filter(
            run__task=task, operation="inspect_plan", state="succeeded"
        ).exists()
    ):
        for index, function in enumerate(functions):
            if function["name"] in {"revise_plan", "continue_assignment"}:
                validation_schemas[function["name"]] = function["parameters"]
                functions[index] = compact_plan_edit(function)
    value = {
        **({"validation_schemas": validation_schemas} if validation_schemas else {}),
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
        calls = tool_round.prepare_tool_calls(
            validation_tools(contract), value["tool_calls"], taken=taken
        )
    except InvalidDecisionError:
        raise
    except (KeyError, TypeError, ValueError) as error:
        raise InvalidDecisionError("invalid_json") from error
    return decisions(calls)


def final_answer(content, run):
    if not isinstance(content, str) or not content.strip() or len(content) > 12000:
        raise InvalidDecisionError("missing_tool_calls")
    if re.search(r'\{\s*"(?:operation|decision|tool_calls|function)"\s*:', content):
        raise InvalidDecisionError("missing_tool_calls")
    try:
        value = json.loads(content)
    except ValueError:
        value = None
    if isinstance(value, dict) and {"operation", "decision", "tool_calls", "function"}.intersection(
        value
    ):
        raise InvalidDecisionError("missing_tool_calls")
    return {
        "operation": "calls",
        "final_text": True,
        "calls": [{"operation": "finish", "text": content.strip()}],
        "tool_call_ids": [f"answer_{run.pk.hex}"],
    }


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
