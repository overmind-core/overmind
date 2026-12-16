"""Curated MCP tool catalog with typed schemas and safe invocation."""

from __future__ import annotations

import inspect
import json
import logging
import time
from collections.abc import Awaitable, Callable, Iterable
from typing import Any, Literal

from asgiref.sync import sync_to_async
from mcp import types
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from overbae.core import telemetry
from overbae.services.activity import mcp_succeeded
from overbae.services.feedback import agent_reports_allowed
from overbae.services.mcp import mutations
from overbae.services.mcp.annotations import annotations_for
from overbae.services.mcp.context import MCPContext, project_context
from overbae.services.mcp.errors import MCPError, error_result, internal_error
from overbae.services.mcp.references import project_references
from overbae.services.mcp.result_compat import tool_result

logger = logging.getLogger(__name__)

CostClass = Literal["free", "compute", "llm", "gpu"]
AsyncMode = Literal["sync", "job", "task"]
_TOOL_NAME = r"^[a-z][a-z0-9_]{0,63}$"
_FORBIDDEN_NAME_PARTS = ("delete", "remove", "cancel", "retry", "undeploy")
_ALLOWED_LIFECYCLE_TOOLS = frozenset(
    {
        "retry_deployment",
        "delete_eval_matrix_row",
        "cancel_dataset",
        "retry_data_partition",
        "cancel_dataset_pipeline_run",
        "cancel_finetune",
        "cancel_training_campaign",
        "cancel_native_evaluation",
    }
)
_DESTRUCTIVE_TOOLS = frozenset({"cancel_dataset", "delete_eval_matrix_row"})
# A friction report changes no project state, so read-only connections may send one.
_READ_CREDENTIAL_WRITES = frozenset({"submit_feedback"})
# Listed only for a person who allowed their coding agents to report friction.
_AGENT_FEEDBACK_TOOLS = frozenset({"submit_feedback"})
_REPORTABLE_ERRORS = frozenset({"internal_error", "invalid_output"})


def _server_failure(error: MCPError, context: MCPContext) -> types.CallToolResult:
    """A server failure points a caller who allowed agent reports at submit_feedback."""
    if error.data.code in _REPORTABLE_ERRORS and agent_reports_allowed(context.user):
        error.data = error.data.model_copy(
            update={"next_actions": [*error.data.next_actions, "submit_feedback"]}
        )
    return error_result(error)


_SCHEMA_NOISE_KEYS = frozenset({"default", "discriminator", "title"})
_KNOWN_SCOPES = frozenset(
    {
        "overmind:read",
        "overmind:observability:write",
        "overmind:data:write",
        "overmind:evaluate",
        "overmind:train",
        "overmind:deploy",
        "overmind:connectors",
        "overmind:account:write",
    }
)


class CatalogError(ValueError):
    """Raised when a catalog definition is not safe to publish."""


class ToolDefinition(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

    name: str = Field(pattern=_TOOL_NAME)
    title: str = Field(min_length=1, max_length=120)
    description: str = Field(min_length=1, max_length=4_000)
    input_model: type[BaseModel]
    output_model: type[BaseModel]
    read_only: bool
    destructive: bool = False
    idempotent: bool
    open_world: bool
    required_scopes: frozenset[str] = Field(default_factory=frozenset)
    cost_class: CostClass
    async_mode: AsyncMode
    project_scoped: bool = True

    @field_validator("required_scopes")
    @classmethod
    def validate_scopes(cls, values: frozenset[str]) -> frozenset[str]:
        unknown = values - _KNOWN_SCOPES
        if unknown:
            raise ValueError("required_scopes contains an unknown scope")
        return values

    @model_validator(mode="after")
    def validate_metadata(self) -> ToolDefinition:
        if not self.required_scopes:
            raise CatalogError("catalog tools must declare a required scope")
        return self

    def model_post_init(self, __context: Any) -> None:
        if self.name == "ping" or self.name.startswith("notifications_"):
            raise CatalogError("protocol methods cannot be catalog tools")
        if self.name not in _ALLOWED_LIFECYCLE_TOOLS and any(
            part in self.name for part in _FORBIDDEN_NAME_PARTS
        ):
            raise CatalogError("destructive lifecycle tools are not supported")
        if self.destructive != (self.name in _DESTRUCTIVE_TOOLS):
            raise CatalogError("destructive tools are not supported")

    @property
    def receipt_supported(self) -> bool:
        return (
            self.project_scoped
            and not self.read_only
            and "request_key" not in self.input_model.model_fields
        )

    def as_mcp_tool(self) -> types.Tool:
        schema = _compact_schema(self.input_model.model_json_schema(by_alias=True))
        if self.receipt_supported:
            schema.setdefault("properties", {})["request_key"] = {
                "type": "string",
                "minLength": 1,
                "maxLength": 128,
            }
        if self.project_scoped:
            schema.setdefault("properties", {})["project_id"] = {
                "type": "string",
                "format": "uuid",
            }
        return types.Tool(
            name=self.name,
            title=self.title,
            description=self.description,
            inputSchema=schema,
            annotations=annotations_for(self),
        )


def _compact_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Inline every non-recursive $def and fold nullable anyOf pairs; validation stays
    identical."""
    defs = schema.get("$defs", {})
    inline = {name for name in defs if not _reaches(defs, name, name, set())}
    compacted = _compact_node({k: v for k, v in schema.items() if k != "$defs"}, defs, inline)
    shared = {name: _compact_node(defs[name], defs, inline) for name in defs if name not in inline}
    if shared:
        compacted["$defs"] = shared
    return compacted


def _reaches(defs: dict[str, Any], start: str, target: str, seen: set[str]) -> bool:
    """Whether the definition ``start`` refers, directly or through others, to ``target``."""
    for name in _refs(defs.get(start)):
        if name == target:
            return True
        if name not in seen:
            seen.add(name)
            if _reaches(defs, name, target, seen):
                return True
    return False


def _refs(value: Any) -> set[str]:
    if isinstance(value, list):
        return set().union(*(_refs(item) for item in value))
    if isinstance(value, dict):
        own = _def_name(value.get("$ref"))
        return ({own} if own else set()).union(*(_refs(item) for item in value.values()))
    return set()


def _def_name(ref: Any) -> str | None:
    if isinstance(ref, str) and ref.startswith("#/$defs/"):
        return ref.removeprefix("#/$defs/")
    return None


def _compact_node(value: Any, defs: dict[str, Any], inline: set[str]) -> Any:
    if isinstance(value, list):
        return [_compact_node(item, defs, inline) for item in value]
    if not isinstance(value, dict):
        return value

    name = _def_name(value.get("$ref"))
    if name in inline:
        siblings = {key: item for key, item in value.items() if key != "$ref"}
        value = {**defs[name], **siblings}

    compacted: dict[str, Any] = {}
    for key, item in value.items():
        if key in _SCHEMA_NOISE_KEYS or (key == "additionalProperties" and item is True):
            continue
        if key in {"properties", "$defs"}:
            compacted[key] = {
                field: _compact_node(child, defs, inline) for field, child in item.items()
            }
        else:
            compacted[key] = _compact_node(item, defs, inline)

    any_of = compacted.get("anyOf")
    if isinstance(any_of, list) and len(any_of) == 2 and {"type": "null"} in any_of:
        value_schema = next(item for item in any_of if item != {"type": "null"})
        if isinstance(value_schema, dict) and isinstance(value_schema.get("type"), str):
            compacted.pop("anyOf")
            compacted = {**value_schema, **compacted, "type": [value_schema["type"], "null"]}
            if "enum" in value_schema:
                compacted["enum"] = [*value_schema["enum"], None]
    return compacted


ToolHandler = Callable[[BaseModel, MCPContext], BaseModel | Awaitable[BaseModel]]


class CatalogEntry:
    __slots__ = ("definition", "handler", "domain")

    def __init__(self, definition: ToolDefinition, handler: ToolHandler) -> None:
        self.domain = "platform"
        self.definition = definition
        self.handler = handler


class ToolCatalog:
    def __init__(self, entries: Iterable[tuple[ToolDefinition, ToolHandler]] = ()) -> None:
        self._entries: dict[str, CatalogEntry] = {}
        for definition, handler in entries:
            self.register(definition, handler)

    def register(self, definition: ToolDefinition, handler: ToolHandler) -> None:
        if definition.name in self._entries:
            raise CatalogError("tool names must be unique")
        if not callable(handler):
            raise CatalogError("tool handler must be callable")
        self._entries[definition.name] = CatalogEntry(definition, handler)

    def register_group(self, domain, register):
        existing = set(self._entries)
        register(self)
        for name in self._entries.keys() - existing:
            self._entries[name].domain = domain

    def visible_entries(self, context):
        scope = context.token.scope if isinstance(context.token.scope, dict) else {}
        permissions = frozenset(scope.get("permission", []))
        feedback = agent_reports_allowed(context.user)
        return [
            entry
            for entry in self._entries.values()
            if self._visible(entry.definition, permissions)
            and (feedback or entry.definition.name not in _AGENT_FEEDBACK_TOOLS)
        ]

    def get(self, name: str) -> CatalogEntry | None:
        return self._entries.get(name)

    def definitions(self) -> tuple[ToolDefinition, ...]:
        return tuple(entry.definition for entry in self._entries.values())

    def visible_to(self, context: MCPContext) -> list[types.Tool]:
        return [entry.definition.as_mcp_tool() for entry in self.visible_entries(context)]

    def tools(self, permissions: frozenset[str]) -> list[types.Tool]:
        return [
            entry.definition.as_mcp_tool()
            for entry in self._entries.values()
            if self._visible(entry.definition, permissions)
        ]

    async def call(self, name, arguments, context):
        started = time.monotonic()
        result = await self.invoke(name, arguments, context)
        logger.info(
            "MCP operation name=%s elapsed_ms=%.1f response_bytes=%d is_error=%s",
            name,
            (time.monotonic() - started) * 1000,
            len(json.dumps(result.model_dump(mode="json"), separators=(",", ":")).encode()),
            result.isError,
        )
        return result

    async def invoke(
        self,
        name: str,
        arguments: dict[str, Any],
        context: MCPContext,
    ) -> types.CallToolResult:
        entry = self.get(name)
        if entry is None:
            return error_result(MCPError("invalid_tool", "The requested tool is not available."))
        scope = context.token.scope if isinstance(context.token.scope, dict) else {}
        permissions = frozenset(scope.get("permission", []))
        if not self._visible(entry.definition, permissions):
            return error_result(
                MCPError("permission_denied", "The connection does not grant access to this tool.")
            )
        try:
            arguments = dict(arguments)
            if entry.definition.project_scoped:
                context = await sync_to_async(project_context, thread_sensitive=True)(
                    context, arguments.pop("project_id", None)
                )
                telemetry.annotate(project_id=context.project.pk, mcp_tool=name)
            request_key = (
                arguments.pop("request_key", None) if entry.definition.receipt_supported else None
            )
            if request_key is not None and (
                not isinstance(request_key, str) or not 1 <= len(request_key) <= 128
            ):
                raise MCPError("invalid_input", "request_key must contain 1–128 characters.")
            payload = entry.definition.input_model.model_validate(arguments)
        except MCPError as error:
            return error_result(error)
        except ValidationError as error:
            fields = {
                ".".join(map(str, issue["loc"])) or "arguments": issue["msg"][:300]
                for issue in error.errors(include_input=False, include_url=False)[:20]
            }
            return error_result(
                MCPError(
                    "invalid_input",
                    "Tool arguments do not match its schema: " + ", ".join(fields),
                    fields=fields,
                )
            )

        receipt = None
        if request_key is not None:
            try:
                receipt, created = await sync_to_async(mutations.claim, thread_sensitive=True)(
                    context, name, request_key, payload.model_dump(mode="json")
                )
            except MCPError as error:
                return error_result(error)
            if not created:
                return types.CallToolResult.model_validate(receipt.result)
        try:
            result = entry.handler(payload, context)
            if inspect.isawaitable(result):
                result = await result
            output = entry.definition.output_model.model_validate(result)
        except MCPError as error:
            failure = _server_failure(error, context)
            if receipt and error.data.retryable:
                await sync_to_async(mutations.release, thread_sensitive=True)(receipt)
            elif receipt:
                await sync_to_async(mutations.finish, thread_sensitive=True)(
                    receipt, failure.model_dump(mode="json")
                )
            return failure
        except ValidationError:
            if receipt:
                await sync_to_async(mutations.mark_unknown, thread_sensitive=True)(receipt)
            return _server_failure(
                MCPError("invalid_output", "The tool returned an invalid result."), context
            )
        except Exception:
            if receipt:
                await sync_to_async(mutations.mark_unknown, thread_sensitive=True)(receipt)
            logger.exception(
                "MCP tool %s failed for project %s", name, getattr(context.project, "id", None)
            )
            return _server_failure(internal_error(), context)

        structured = output.model_dump(mode="json", by_alias=True)

        try:
            await sync_to_async(mcp_succeeded, thread_sensitive=True)(
                name, entry.definition, structured, context
            )
        except Exception:
            logger.exception("Could not retain MCP activity for %s", name)
        if entry.definition.project_scoped and context.token.scope.get("scope") == "account":
            structured = project_references(structured, context.project.pk)
        response = tool_result(structured)
        if receipt:
            await sync_to_async(mutations.finish, thread_sensitive=True)(
                receipt, response.model_dump(mode="json")
            )
        return response

    @staticmethod
    def _visible(definition: ToolDefinition, permissions: frozenset[str]) -> bool:
        read = definition.read_only or definition.name in _READ_CREDENTIAL_WRITES
        permission = "read" if read else "write"
        return permission in permissions


CATALOG = ToolCatalog()

from overbae.services.mcp.tools_projects import register_project_tools  # noqa: E402

CATALOG.register_group("platform", register_project_tools)

from overbae.services.mcp.tools_observability import (  # noqa: E402
    register_observability_tools,
)

CATALOG.register_group("observability", register_observability_tools)

from overbae.services.mcp.tools_datasets import register_dataset_tools  # noqa: E402

CATALOG.register_group("datasets", register_dataset_tools)

from overbae.services.mcp.tools_workbench import register_workbench_tools  # noqa: E402

CATALOG.register_group("datasets", register_workbench_tools)

from overbae.services.mcp.tools_evaluations import register_evaluation_tools  # noqa: E402

CATALOG.register_group("evaluations", register_evaluation_tools)

from overbae.services.mcp.tools_dedicated import register_dedicated_tools  # noqa: E402
from overbae.services.mcp.tools_finetuning import register_finetuning_tools  # noqa: E402

CATALOG.register_group("training", register_finetuning_tools)
CATALOG.register_group("serving", register_dedicated_tools)

from overbae.services.mcp.tools_model_catalog import (  # noqa: E402
    register_model_catalog_tools,
)

CATALOG.register_group("models", register_model_catalog_tools)

from overbae.services.mcp.tools_connectors import register_connector_tools  # noqa: E402

CATALOG.register_group("integrations", register_connector_tools)

from overbae.services.mcp.tools_instrumentation import (  # noqa: E402
    register_instrumentation_tools,
)

CATALOG.register_group("observability", register_instrumentation_tools)

from overbae.services.mcp.tools_model_workflows import register_model_workflow_tools  # noqa: E402

CATALOG.register_group("models", register_model_workflow_tools)

from overbae.services.mcp.tools_signals import register_signal_tools  # noqa: E402

CATALOG.register_group("observability", register_signal_tools)

from overbae.services.mcp.tools_inventory import register_inventory_tools  # noqa: E402

CATALOG.register_group("platform", register_inventory_tools)

from overbae.services.mcp.tools_monitoring import register_monitoring_tools  # noqa: E402

CATALOG.register_group("observability", register_monitoring_tools)

from overbae.services.mcp.tools_workshop_agent import register_workshop_agent_tools  # noqa: E402

CATALOG.register_group("datasets", register_workshop_agent_tools)

from overbae.services.mcp.tools_context import register_context_tools  # noqa: E402

CATALOG.register_group("platform", register_context_tools)

from overbae.services.mcp.tools_research import register_research_tools  # noqa: E402

CATALOG.register_group("orchestration", register_research_tools)

from overbae.services.mcp.tools_feedback import register_feedback_tools  # noqa: E402

CATALOG.register_group("platform", register_feedback_tools)

from overbae.services.mcp.tools_catalogue import register_catalogue_tools  # noqa: E402

CATALOG.register_group("platform", register_catalogue_tools)

from overbae.services.mcp.tools_managed_agents import register_managed_agent_tools  # noqa: E402

CATALOG.register_group("orchestration", register_managed_agent_tools)
