import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import best_match
from pydantic import BaseModel

from agent_runtime.contracts import Contract


class ToolError(Contract):
    code: Literal["invalid_arguments", "rejected", "outcome_unknown"]
    message: str
    details: list[dict] = []
    recovery: str


class ToolResponse(Contract):
    tool: str
    operation: str | None
    status: Literal["pending", "running", "completed", "failed", "unknown", "denied"]
    data: dict
    error: ToolError | None
    receipt: str
    compacted: bool


class ToolArgumentsError(ValueError):
    def __init__(self, details):
        super().__init__("Invalid tool arguments")
        self.details = details


@dataclass(frozen=True)
class Operation:
    required: tuple[str, ...] = ()
    payload: type[BaseModel] | None = None
    injected: tuple[str, ...] = ()
    payload_field: str = "arguments"
    effect: Literal["read", "workspace", "mutation", "submission"] = "mutation"


def argument_limits(schema, definitions=None):
    variants = [v for v in schema.get("anyOf", ()) if v.get("type") != "null"]
    variant = variants[0] if len(variants) == 1 else {}
    field = {**variant, **schema}
    reference = field.get("$ref", "").removeprefix("#/$defs/")
    field = {**(definitions or {}).get(reference, {}), **field}
    limits = {
        key: field[key]
        for key in (
            "enum",
            "minProperties",
            "maxProperties",
            "minimum",
            "maximum",
            "exclusiveMinimum",
            "exclusiveMaximum",
            "examples",
        )
        if key in field
    }

    values = field.get("additionalProperties")
    if isinstance(values, dict) and "enum" in values:
        limits["additionalProperties"] = {"enum": values["enum"]}
    return limits


def nested_schema(contract, definitions, namespace, *, injected=()):
    schema = json.loads(
        json.dumps(contract.model_json_schema()).replace("#/$defs/", f"#/$defs/{namespace}_")
    )
    definitions.update(
        {f"{namespace}_{key}": value for key, value in schema.pop("$defs", {}).items()}
    )
    for key in injected:
        schema.get("properties", {}).pop(key, None)
    schema["required"] = [key for key in schema.get("required", []) if key not in injected]
    return schema


@dataclass(frozen=True)
class ToolDefinition:
    request: type[BaseModel]
    description: str
    returns: str
    operations: dict[str, Operation] = field(default_factory=dict)
    schema_factory: Callable[[str | None], dict] | None = None
    definition_types: dict[str, type[BaseModel]] = field(default_factory=dict)
    effect: Literal["read", "workspace", "mutation", "submission"] = "mutation"
    effect_factory: Callable[[dict], str] | None = None

    def execution_effect(self, arguments):
        if arguments.get("describe"):
            return "read"
        if self.effect_factory:
            return self.effect_factory(arguments)
        selected = self.operations.get(arguments.get("operation"))
        return selected.effect if selected else self.effect

    @property
    def guidance(self):
        return f"{self.description}\nReturns: {self.returns}"

    def schema(self, *, operation=None, execute=None):
        if self.schema_factory:
            return self.schema_factory(operation)
        schema = self.request.model_json_schema()
        definitions = schema.setdefault("$defs", {})
        for name, selected in self.operations.items():
            if operation is not None and name != operation:
                continue
            if execute is not None and name not in execute and "describe" in schema["properties"]:
                schema.setdefault("allOf", []).append(
                    {
                        "if": {"properties": {"operation": {"const": name}}},
                        "then": {
                            "required": ["describe"],
                            "properties": {"describe": {"const": True}},
                        },
                    }
                )
                continue
            properties = {key: {"not": {"type": "null"}} for key in selected.required}
            required = list(selected.required)
            if selected.payload:
                properties[selected.payload_field] = nested_schema(
                    selected.payload, definitions, name, injected=selected.injected
                )
                if properties[selected.payload_field].get("required"):
                    required.append(selected.payload_field)
            constraint = {"properties": properties, "required": required}
            if name == "publish" and self.definition_types:
                constraint["anyOf"] = [
                    {
                        "properties": {
                            "kind": {"const": kind},
                            "definition": nested_schema(contract, definitions, kind),
                        },
                        "required": ["kind", "definition"],
                    }
                    for kind, contract in self.definition_types.items()
                ]
            condition = {"operation": {"const": name}}
            if "describe" in schema["properties"]:
                condition["describe"] = {"const": False}
            schema.setdefault("allOf", []).append(
                {"if": {"properties": condition, "required": ["operation"]}, "then": constraint}
            )
        if operation is not None:
            schema["properties"]["operation"] = {"const": operation}
            schema["required"] = list(dict.fromkeys([*schema.get("required", []), "operation"]))
        return schema

    def parse(self, arguments):
        request = self.request.model_validate(arguments)
        validator = Draft202012Validator(self.schema(), format_checker=FormatChecker())
        errors = list(validator.iter_errors(arguments))
        if errors:
            details = []
            for error in errors[:20]:
                error = best_match([error])
                path = ".".join(map(str, error.absolute_path))
                # Schema failures must not echo input data or scripts into error messages.
                if error.validator == "required":
                    missing = sorted(set(error.validator_value) - set(error.instance))
                    details.extend(
                        {"field": ".".join(filter(None, (path, key))), "message": "Required"}
                        for key in missing
                    )
                elif error.validator == "additionalProperties" and isinstance(error.instance, dict):
                    details.extend(
                        {
                            "field": ".".join(filter(None, (path, key))),
                            "message": "Unexpected field",
                        }
                        for key in sorted(
                            set(error.instance) - set(error.schema.get("properties", {}))
                        )
                    )
                elif error.validator in {
                    "enum",
                    "const",
                    "type",
                    "minimum",
                    "maximum",
                    "minLength",
                    "maxLength",
                    "minItems",
                    "maxItems",
                }:
                    details.append(
                        {
                            "field": path,
                            "message": f"Expected {error.validator}: {json.dumps(error.validator_value)}",
                        }
                    )
                else:
                    details.append(
                        {
                            "field": path,
                            "message": f"Must satisfy {error.validator}; use the attached schema",
                        }
                    )
            raise ToolArgumentsError(details)
        return request

    def payload_schema(self, operation):
        selected = self.operations[operation]
        definitions = {}
        schema = nested_schema(selected.payload, definitions, operation, injected=selected.injected)
        return {**schema, "$defs": definitions}
