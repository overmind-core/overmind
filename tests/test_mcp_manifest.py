from __future__ import annotations

import json

import pytest
from jsonschema import Draft202012Validator
from mcp_fixtures import EXPECTED_TOOL_NAMES, MAX_MANIFEST_BYTES
from pydantic import Field

from overbae.services.mcp.annotations import SPEC_DEFAULTS
from overbae.services.mcp.catalog import CATALOG
from overbae.services.mcp.contracts.common import MCPModel

pytestmark = pytest.mark.covers("mcp-surface")

SECRET_INPUT_PARTS = {
    "access_token",
    "api_key",
    "authorization",
    "cookie",
    "credential",
    "password",
    "private_key",
    "refresh_token",
    "secret",
    "token",
}
FORBIDDEN_NAME_PARTS = ("delete", "remove", "cancel", "retry", "undeploy")
ALLOWED_LIFECYCLE_TOOLS = {
    "retry_deployment",
    "delete_eval_matrix_row",
    "cancel_dataset",
    "retry_data_partition",
    "cancel_dataset_pipeline_run",
    "cancel_finetune",
}
DESTRUCTIVE_TOOLS = {"cancel_dataset", "delete_eval_matrix_row"}


def _serialized_tools(permissions: frozenset[str]) -> bytes:
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "tools": [
                tool.model_dump(mode="json", exclude_none=True)
                for tool in CATALOG.tools(permissions)
            ]
        },
    }
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()


def _property_names(value):
    if isinstance(value, dict):
        for key, child in value.get("properties", {}).items():
            yield key
            yield from _property_names(child)
        for child in value.get("$defs", {}).values():
            yield from _property_names(child)
        for key, child in value.items():
            if key not in {"properties", "$defs"}:
                yield from _property_names(child)
    elif isinstance(value, list):
        for child in value:
            yield from _property_names(child)


def test_read_only_and_read_write_manifests_are_filtered():
    read_names = {tool.name for tool in CATALOG.tools(frozenset({"read"}))}
    full_names = {tool.name for tool in CATALOG.tools(frozenset({"read", "write"}))}
    read_definition_names = {
        definition.name for definition in CATALOG.definitions() if definition.read_only
    }

    assert read_names == read_definition_names | {"submit_feedback"}
    assert full_names == EXPECTED_TOOL_NAMES


def test_manifest_is_compact_and_omits_optional_output_schemas():
    tools = CATALOG.tools(frozenset({"read", "write"}))
    definitions = {definition.name: definition for definition in CATALOG.definitions()}

    assert len(_serialized_tools(frozenset({"read", "write"}))) <= MAX_MANIFEST_BYTES
    assert all(tool.outputSchema is None for tool in tools)
    assert all(tool.description == definitions[tool.name].description for tool in tools)


def test_dataset_upload_resource_is_listed_and_static():
    from overbae.services.mcp.resources import resource_list

    resource = next(item for item in resource_list() if item.name == "dataset-upload")
    assert str(resource.uri) == "overmind://dataset-upload"


def test_input_schemas_keep_strict_validation_without_secret_fields():
    for definition in CATALOG.definitions():
        schema = definition.as_mcp_tool().inputSchema
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        assert "title" not in json.dumps(schema)
        assert '"default":' not in json.dumps(schema)
        for name in _property_names(schema):
            parts = name.casefold().replace("-", "_").split("_")
            assert not SECRET_INPUT_PARTS.intersection(parts), (definition.name, name)


def test_manifest_annotations_cover_read_only_world_and_cost_metadata():
    expected = {
        "run_evaluation": (False, False, True, "llm", "job"),
        "start_finetune": (False, False, True, "gpu", "job"),
        "retry_deployment": (False, False, True, "gpu", "job"),
        "run_inference": (False, True, True, "llm", "job"),
        "inspect_operation": (True, True, False, "free", "sync"),
        "inspect_native_evaluation": (True, True, False, "free", "sync"),
        "get_model_swap_prompt": (True, True, False, "free", "sync"),
        "inspect_connectors": (True, True, True, "compute", "sync"),
        "configure_connector": (False, False, False, "free", "sync"),
        "sync_connector": (False, False, True, "free", "task"),
        "get_model_catalog": (True, True, False, "free", "sync"),
        "set_benchmark_model": (False, True, False, "free", "sync"),
        "list_decision_models": (True, True, False, "free", "sync"),
        "create_data_partition": (False, True, False, "compute", "job"),
        "retry_data_partition": (False, True, False, "compute", "job"),
        "create_native_evaluation": (False, True, False, "compute", "job"),
        "resume_native_evaluation": (False, False, True, "gpu", "job"),
        "create_training_experiment": (False, True, False, "compute", "job"),
        "launch_training_experiment": (False, True, True, "gpu", "job"),
        "measure_decision_performance": (False, True, True, "gpu", "job"),
        "resume_decision_performance": (False, True, True, "gpu", "job"),
    }
    definitions = {definition.name: definition for definition in CATALOG.definitions()}

    assert {name for name, definition in definitions.items() if definition.destructive} == (
        DESTRUCTIVE_TOOLS
    )
    assert all(
        definition.name in ALLOWED_LIFECYCLE_TOOLS
        or not any(part in definition.name for part in FORBIDDEN_NAME_PARTS)
        for definition in definitions.values()
    )
    for name, (read_only, idempotent, open_world, cost_class, async_mode) in expected.items():
        definition = definitions[name]
        assert (
            definition.read_only,
            definition.idempotent,
            definition.open_world,
            definition.cost_class,
            definition.async_mode,
        ) == (read_only, idempotent, open_world, cost_class, async_mode)

        hints = {
            **SPEC_DEFAULTS,
            **definition.as_mcp_tool().annotations.model_dump(exclude_none=True),
        }
        assert hints == {
            "readOnlyHint": read_only,
            "destructiveHint": False,
            "idempotentHint": idempotent,
            "openWorldHint": open_world,
        }


class CompactionLeaf(MCPModel):
    label: str = Field(min_length=2)
    count: int = Field(ge=1, le=3)


class CompactionEnvelope(MCPModel):
    leaf: CompactionLeaf


class NestedCompactionInput(MCPModel):
    envelope: CompactionEnvelope


class ReusedCompactionInput(MCPModel):
    left: CompactionLeaf
    right: CompactionLeaf


class NullableCompactionInput(MCPModel):
    leaf: CompactionLeaf | None


class RecursiveCompactionNode(MCPModel):
    label: str = Field(min_length=2)
    children: list[RecursiveCompactionNode] = Field(default_factory=list, max_length=2)


class RecursiveCompactionInput(MCPModel):
    root: RecursiveCompactionNode


class SiblingCompactionLeaf(MCPModel):
    label: str = Field(min_length=2)
    note: str | None = None


class SiblingCompactionInput(MCPModel):
    leaf: SiblingCompactionLeaf = Field(json_schema_extra={"maxProperties": 1})


class RecursiveSiblingCompactionInput(MCPModel):
    root: RecursiveCompactionNode = Field(json_schema_extra={"maxProperties": 1})


@pytest.mark.parametrize(
    ("model", "examples"),
    [
        pytest.param(
            NestedCompactionInput,
            [
                ({"envelope": {"leaf": {"label": "ok", "count": 1}}}, True),
                ({"envelope": {"leaf": {"label": "ok", "count": 3}}}, True),
                ({"envelope": {"leaf": {"label": "x", "count": 1}}}, False),
                ({"envelope": {"leaf": {"label": "ok", "count": 4}}}, False),
                ({"envelope": {"leaf": {"label": "ok", "count": 1, "extra": 0}}}, False),
                ({"envelope": {"leaf": {"label": "ok", "count": 1}, "extra": 0}}, False),
                ({"envelope": {}}, False),
                ({}, False),
            ],
            id="single-use-nested",
        ),
        pytest.param(
            ReusedCompactionInput,
            [
                (
                    {"left": {"label": "ok", "count": 1}, "right": {"label": "yes", "count": 3}},
                    True,
                ),
                (
                    {"left": {"label": "x", "count": 1}, "right": {"label": "yes", "count": 3}},
                    False,
                ),
                (
                    {"left": {"label": "ok", "count": 1}, "right": {"label": "yes", "count": 0}},
                    False,
                ),
                ({"left": {"label": "ok", "count": 1}}, False),
                ({"left": None, "right": {"label": "yes", "count": 1}}, False),
            ],
            id="reused-definition",
        ),
        pytest.param(
            NullableCompactionInput,
            [
                ({"leaf": None}, True),
                ({"leaf": {"label": "ok", "count": 2}}, True),
                ({"leaf": {"label": "ok", "count": 9}}, False),
                ({"leaf": "ok"}, False),
                ({"leaf": {}}, False),
                ({}, False),
            ],
            id="nullable-reference",
        ),
        pytest.param(
            RecursiveCompactionInput,
            [
                ({"root": {"label": "ok"}}, True),
                (
                    {
                        "root": {
                            "label": "ok",
                            "children": [{"label": "child", "children": [{"label": "leaf"}]}],
                        }
                    },
                    True,
                ),
                ({"root": {"label": "ok", "children": [{"label": "x"}]}}, False),
                ({"root": {"label": "ok", "children": [{"label": "ok"}] * 3}}, False),
                ({"root": {"label": "ok", "children": [{"label": "ok", "extra": 1}]}}, False),
                ({"root": {"label": "ok", "children": None}}, False),
                ({"root": {}}, False),
            ],
            id="recursive-reference",
        ),
        pytest.param(
            SiblingCompactionInput,
            [
                ({"leaf": {"label": "ok"}}, True),
                ({"leaf": {"label": "x"}}, False),
                ({"leaf": {"label": "ok", "note": "otherwise allowed"}}, False),
                ({"leaf": {"label": "ok", "note": None}}, False),
                ({"leaf": {}}, False),
            ],
            id="reference-sibling-constraint",
        ),
        pytest.param(
            RecursiveSiblingCompactionInput,
            [
                ({"root": {"label": "ok"}}, True),
                ({"root": {"label": "x"}}, False),
                ({"root": {"label": "ok", "children": []}}, False),
                ({"root": {"label": "ok", "children": [{"label": "child"}]}}, False),
                ({"root": {}}, False),
            ],
            id="recursive-reference-sibling-constraint",
        ),
    ],
)
def test_compacted_tool_inputs_preserve_nested_validation(model, examples):
    entry = CATALOG.get("inspect_operation")
    assert entry is not None
    definition = entry.definition.model_copy(update={"input_model": model, "project_scoped": False})
    original = model.model_json_schema(by_alias=True)
    published = definition.as_mcp_tool().inputSchema
    Draft202012Validator.check_schema(original)
    Draft202012Validator.check_schema(published)
    before = Draft202012Validator(original)
    after = Draft202012Validator(published)
    for value, expected in examples:
        assert before.is_valid(value) is expected, (model.__name__, value)
        assert after.is_valid(value) is expected, (
            model.__name__,
            value,
            [error.message for error in after.iter_errors(value)],
        )
