import json
from copy import deepcopy
from functools import reduce
from operator import or_
from typing import Literal
from uuid import UUID

from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import ValidationError as SchemaValidationError
from pydantic import BaseModel, ConfigDict, Field, JsonValue, create_model

from overbae.core.errors import InputValidationError
from overbae.core.utils import fingerprint
from overbae.models import AgentAction
from overbae.services.agents import context, coordination, findings, plans
from overbae.services.platform_operations.contracts import ActionID, Caller


class InvalidDecisionError(ValueError):
    def __init__(self, code, field="/"):
        self.diagnostic = {"code": code, "field": field[:256]}
        super().__init__(f"Invalid decision: {code} at {self.diagnostic['field']}")


class IssuedCall(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: str = Field(min_length=1, max_length=64)
    parameters: dict[str, JsonValue] = Field(default_factory=dict)


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: str = Field(min_length=1, max_length=64)
    text: str = Field(default="", max_length=12000)
    expected_plan_revision: int | None = Field(default=None, ge=0)
    assignments: list[plans.AssignmentDefinition] = Field(
        default_factory=list, max_length=plans.MAX_STEPS
    )
    obligations: list[plans.Obligation] = Field(default_factory=list, max_length=plans.MAX_STEPS)
    cancel_assignments: list[str] = Field(default_factory=list, max_length=plans.MAX_STEPS)
    assignment: plans.AssignmentRef | None = None
    nominations: list[coordination.Nomination] = Field(
        default_factory=list, max_length=plans.MAX_STEPS
    )
    feedback: coordination.Feedback | None = None
    handled_inputs: list[int] = Field(default_factory=list, max_length=20)
    review_coverage: list[findings.ReviewOutput] = Field(default_factory=list, max_length=100)
    source_action: ActionID | None = Field(
        default=None,
        description="When finishing a contracted finding, supply the ID of the successful originating action.",
    )
    evidence_actions: list[ActionID] = Field(
        default_factory=list,
        max_length=8,
        description="For report_gap or finish, cite the source reads supporting the result, including child or predecessor reads.",
    )
    record_ids: list[UUID] = Field(
        default_factory=list,
        max_length=50,
        description="For partial finish or report_gap, identify verified project records in your evidence_actions so the parent receives their source facts.",
    )
    unresolved: list[str] = Field(
        default_factory=list,
        max_length=8,
        description="Deliverables missing from this task's own assignment. For an independent review, a verified missing artifact is a verdict in text. Use unresolved only when your own assignment is incomplete.",
    )
    limitations: list[str] = Field(
        default_factory=list,
        max_length=8,
        description="Uncertainties or optional follow-up that do not prevent delivery. Put missing requested outcomes in unresolved.",
    )
    repair_action: ActionID | None = Field(
        default=None,
        description="Set only when the last failure returned repair.remaining=1. Omit when sending a complete new request.",
    )
    parameters: dict[str, JsonValue] = Field(default_factory=dict)
    calls: list[IssuedCall] = Field(default_factory=list, max_length=8)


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


def response_model(operations):
    variants = []
    for name, names in COORDINATION_FIELDS.items():
        required = fields("handled_inputs", *names)
        if "expected_plan_revision" in names:
            required["expected_plan_revision"] = (int, Field(ge=0))
        if name == "cancel_assignment":
            required["assignment"] = (plans.AssignmentRef, ...)
        if name == "continue_assignment":
            required["assignments"] = (
                list[plans.AssignmentDefinition],
                Field(min_length=1, max_length=1),
            )
        if name == "send_feedback":
            required["feedback"] = (coordination.Feedback, ...)
        if name == "validate_outputs":
            required["nominations"] = (
                list[coordination.Nomination],
                Field(min_length=1, max_length=plans.MAX_STEPS),
            )
        if name in {
            "describe_operation",
            "report_gap",
            "report_missing_input",
            "send_feedback",
            "revise_plan",
            "continue_assignment",
            "cancel_assignment",
        }:
            required["text"] = (str, Field(min_length=1, max_length=12000, pattern=r"\S"))
        for change in (
            ("assignments", "obligations", "cancel_assignments")
            if name == "revise_plan"
            else (None,)
        ):
            variant = dict(required)
            if change:
                variant[change] = (
                    variant[change][0],
                    Field(min_length=1, max_length=plans.MAX_STEPS),
                )
            variants.append(
                create_model(
                    "Decision_" + name + ("_" + change if change else ""),
                    __config__=ConfigDict(extra="forbid"),
                    kind=(Literal[name], name),
                    **variant,
                )
            )
    call_models = [
        create_model(
            "Call_" + operation.name,
            __config__=ConfigDict(extra="forbid"),
            kind=(Literal[operation.name], operation.name),
            parameters=(operation.arguments, ...),
        )
        for operation in operations
    ]
    if call_models:
        variants.append(
            create_model(
                "Decision_calls",
                __config__=ConfigDict(extra="forbid"),
                kind=(Literal["calls"], "calls"),
                calls=(
                    list[reduce(or_, call_models)],
                    Field(min_length=1, max_length=8),
                ),
                **fields("handled_inputs", "repair_action"),
            )
        )
    return create_model(
        "AgentDecision",
        __config__=ConfigDict(extra="forbid"),
        decision=(reduce(or_, variants), ...),
    )


def delegating_lead(task):
    # Planned assignments still need the lead's wait before anyone starts. A running
    # specialist or an assignment stuck waiting is what turns later reads into a loop.
    if task.parent_id or task.agent_id or task.assignment_key:
        return False
    from overbae.services.agents import tasks as agent_tasks

    if any(item.state == "waiting" for item in plans.snapshot(task).assignments):
        return True
    return (
        agent_tasks.AgentTask.objects.filter(objective_record_id=task.objective_record_id)
        .exclude(pk=task.pk)
        .exclude(state__in=agent_tasks.STOPPED)
        .exists()
    )


def selected_operations(task):
    from overbae.services import platform_operations  # The registry imports decision consumers.

    if delegating_lead(task):
        return []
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
    recent = []
    history = AgentAction.objects.filter(
        run__task__objective_record_id=task.objective_record_id,
        run__task__assignment_key=task.assignment_key,
        state="succeeded",
        operation__in=("describe_operation", "search_tools"),
    ).order_by("-created_at")[:100]
    for action in history:
        name = action.operation
        if name == "describe_operation":
            name = action.result.get("name")
        elif name == "search_tools":
            entries = action.result.get("tools", [])
            if len(entries) != 1 or not (
                "input_schema" in entries[0] or "schema_path" in entries[0]
            ):
                continue
            name = entries[0]["id"].removeprefix("native:")
        if name in available and name not in names and name not in recent:
            recent.append(name)
            if len(recent) == 4:
                break
    names.update(recent)
    return [available[name] for name in sorted(names)]


JSON_VALUE = {
    "anyOf": [
        {"type": "null"},
        {"type": "boolean"},
        {"type": "number"},
        {"type": "string"},
        {"type": "array", "items": {"$ref": "#/$defs/DecisionJSONValue"}},
        {"type": "object", "additionalProperties": {"$ref": "#/$defs/DecisionJSONValue"}},
    ]
}


def wire_schema(schema):
    if schema is True or schema == {}:
        return {"$ref": "#/$defs/DecisionJSONValue"}
    result = deepcopy(schema)
    result.pop("default", None)
    if (
        result.get("type") == "object"
        and "properties" not in result
        and result.get("additionalProperties") is not False
    ):
        item = {
            "type": "object",
            "properties": {
                "key": {"type": "string", **result.get("propertyNames", {})},
                "value": wire_schema(result.get("additionalProperties", {})),
            },
            "required": ["key", "value"],
            "additionalProperties": False,
        }
        return {
            "type": "object",
            "description": "JSON object as unique key/value entries. "
            + result.get("description", ""),
            "properties": {
                "entries": {
                    "type": "array",
                    "items": item,
                    **({"minItems": result["minProperties"]} if "minProperties" in result else {}),
                    **({"maxItems": result["maxProperties"]} if "maxProperties" in result else {}),
                }
            },
            "required": ["entries"],
            "additionalProperties": False,
        }
    for key in ("$defs", "properties"):
        if key in result:
            result[key] = {name: wire_schema(item) for name, item in result[key].items()}
    for key in ("anyOf", "oneOf", "allOf"):
        if key in result:
            result[key] = [wire_schema(item) for item in result[key]]
    if "items" in result:
        result["items"] = wire_schema(result["items"])
    if result.get("type") == "object":
        result["additionalProperties"] = False
        result["required"] = list(result.get("properties", {}))
    return result


def decode_value(schema, value, root, definitions):
    while isinstance(schema, dict) and "$ref" in schema:
        schema = root["$defs"][schema["$ref"].removeprefix("#/$defs/")]
    if schema is True or schema == {}:
        schema = JSON_VALUE
    if "anyOf" in schema:
        for choice in schema["anyOf"]:
            candidate = {**wire_schema(choice), "$defs": definitions}
            if Draft202012Validator(candidate).is_valid(value):
                return decode_value(choice, value, root, definitions)
        raise InvalidDecisionError("No retained schema alternative accepts this value")
    if schema.get("type") == "object":
        if "properties" not in schema and schema.get("additionalProperties") is not False:
            entries = value["entries"]
            if len({entry["key"] for entry in entries}) != len(entries):
                raise InvalidDecisionError("duplicate_map_key")
            return {
                entry["key"]: decode_value(
                    schema.get("additionalProperties", {}), entry["value"], root, definitions
                )
                for entry in entries
            }
        return {
            key: decode_value(schema["properties"][key], item, root, definitions)
            for key, item in value.items()
        }
    if schema.get("type") == "array":
        return [decode_value(schema["items"], item, root, definitions) for item in value]
    return value


def retain(operations, instructions):
    operations = tuple(operations)
    schema = response_model(operations).model_json_schema(by_alias=True)
    schema.setdefault("$defs", {})["DecisionJSONValue"] = JSON_VALUE
    value = {
        "native_schema": schema,
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "AgentDecision", "strict": True, "schema": wire_schema(schema)},
        },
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


def unique_object(entries):
    value = {}
    for key, item in entries:
        if key in value:
            raise InvalidDecisionError("duplicate_json_property")
        value[key] = item
    return value


def schema_diagnostic(error, definitions):
    missing = None
    while error.validator == "anyOf" and isinstance(error.instance, dict):
        selected = []
        discriminators = set()
        for index, alternative in enumerate(error.schema["anyOf"]):
            while "$ref" in alternative:
                alternative = definitions[alternative["$ref"].rsplit("/", 1)[-1]]
            constants = {
                key: item["const"]
                for key, item in alternative.get("properties", {}).items()
                if "const" in item
            }
            discriminators.update(constants)
            if constants and all(
                error.instance.get(key) == item for key, item in constants.items()
            ):
                selected.append(index)
        if len(selected) != 1:
            if len(discriminators) == 1:
                missing = next(iter(discriminators))
            break
        errors = [item for item in error.context if item.schema_path[0] == selected[0]]
        if not errors:
            break
        error = errors[0]
    path = "/" + "/".join(
        str(item).replace("~", "~0").replace("/", "~1") for item in error.absolute_path
    )
    if missing:
        return InvalidDecisionError(
            "required" if missing not in error.instance else "enum", path + "/" + missing
        )
    if error.validator == "required":
        missing = next(name for name in error.schema["required"] if name not in error.instance)
        path += "/" + missing
    return InvalidDecisionError(str(error.validator), path)


def decode(contract, value):
    require_contract(contract)
    try:
        if isinstance(value, str):
            value = json.loads(value, object_pairs_hook=unique_object)
        json.dumps(value, allow_nan=False)
        schema = contract["response_format"]["json_schema"]["schema"]
        Draft202012Validator(schema, format_checker=FormatChecker()).validate(value)
        native = contract["native_schema"]
        value = decode_value(native, value, native, schema["$defs"])
        Draft202012Validator(native, format_checker=FormatChecker()).validate(value)
    except InvalidDecisionError:
        raise
    except SchemaValidationError as error:
        raise schema_diagnostic(error, schema["$defs"]) from error
    except (TypeError, ValueError) as error:
        raise InvalidDecisionError("invalid_json") from error
    selected = dict(value["decision"])
    kind = selected.pop("kind")
    if kind == "calls":
        selected["operation"] = "calls"
        selected["calls"] = [
            {"operation": item.pop("kind"), "parameters": item.get("parameters") or {}}
            for item in selected["calls"]
        ]
    elif kind == "invoke":
        selected.update(selected.pop("call"))
    else:
        selected["operation"] = kind
    return selected
