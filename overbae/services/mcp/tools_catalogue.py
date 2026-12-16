from asgiref.sync import sync_to_async
from django.utils import timezone

from overbae.core.errors import InputValidationError
from overbae.services.mcp.errors import MCPError
from overbae.services.platform_operations import catalogue
from overbae.services.platform_operations.contracts import Caller


def register_catalogue_tools(catalog):
    from overbae.services.mcp.catalog import ToolDefinition  # The catalogue registers this module.

    def search_catalogue(payload, context):
        visible = catalog.visible_entries(context)
        entries = []
        for entry in visible:
            definition = entry.definition

            def contract(tool=definition):
                return {
                    "input_schema": tool.as_mcp_tool().inputSchema,
                    "output_schema": tool.output_model.model_json_schema(
                        by_alias=True, mode="serialization"
                    ),
                }

            inputs = [
                field.alias or key for key, field in definition.input_model.model_fields.items()
            ]
            if definition.project_scoped and "project_id" not in inputs:
                inputs.append("project_id")
            if definition.receipt_supported and "request_key" not in inputs:
                inputs.append("request_key")
            entries.append(
                (
                    {
                        "id": "mcp:" + definition.name,
                        "name": definition.name,
                        "surface": "mcp",
                        "cost_class": definition.cost_class,
                        "async_mode": definition.async_mode,
                        "domain": entry.domain,
                        "description": definition.description,
                        "effect": "read" if definition.read_only else "write",
                        "inputs": inputs,
                        "outputs": [
                            field.alias or key
                            for key, field in definition.output_model.model_fields.items()
                        ],
                        "invoke": {"tool": definition.name},
                    },
                    contract,
                )
            )
        if any(entry.definition.name == "read_project_operation" for entry in visible):
            entries.extend(
                catalogue.native_entries(Caller(context.project, timezone.now()), external=True)
            )
        try:
            return catalogue.lookup(entries, payload)
        except InputValidationError as error:
            raise MCPError("invalid_catalogue_query", str(error.detail)) from error

    catalog.register(
        ToolDefinition(
            name="search_platform_tools",
            title="Search platform tools",
            description="Find tools available to this connection. Search by objective or domain; use a returned surface-qualified tool_id for its exact input/output contract and invocation route.",
            input_model=catalogue.CatalogQuery,
            output_model=catalogue.CatalogPage,
            read_only=True,
            idempotent=True,
            open_world=False,
            required_scopes=frozenset({"overmind:read"}),
            cost_class="free",
            async_mode="sync",
        ),
        sync_to_async(search_catalogue, thread_sensitive=True),
    )
