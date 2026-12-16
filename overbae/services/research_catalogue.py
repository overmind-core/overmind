from agent_runtime.tool_contract import ToolResponse
from overbae.services import (
    agent_mcp,
    context_graph,
    context_query,
    experiment_operator,
    research_requests,
    research_services,
    research_team,
)
from overbae.services.datasets.context import CONSUMERS
from overbae.services.experiment_asset_contract import component_authoring_contract
from overbae.services.experiment_interfaces import BINDINGS
from overbae.services.research_contract import TOOLS

REPLY = (
    "The reply the user reads, in Markdown. The outcome first; then the value of each result "
    "the request asked to be told or shown, and of each one this summary says was made: an "
    "evaluation as its score with the sample size, a comparison as each arm's score and their "
    "difference, a prediction as the predicted answer with its probability. Then what limits "
    "the result. No receipts, identifiers or process narration."
)


def definitions(agent):
    """Tool schemas for one agent. They depend only on its role: the provider caches tools
    first, so a per-turn change would discard the whole cached transcript."""
    bound = research_requests.flow_bound(agent.assignment)
    from overbae.services import managed_agent_tasks  # Task dispatch uses native contracts.

    managed = managed_agent_tasks.owns(agent.assignment)
    operating = experiment_operator.is_operator(agent.assignment)
    definitions = []
    for name, tool in TOOLS.items():
        if managed and name not in managed_agent_tasks.TOOLS:
            continue
        if bound and not research_requests.permits(agent, name, {}):
            continue
        if name == "supervise" and not operating:
            continue
        if not research_team.permits(agent, name):
            continue
        schema = tool.schema()
        if name == "platform":
            allowed = {
                operation
                for operation in research_services.OPERATIONS
                if research_team.permits(agent, "platform", {"name": operation, "describe": True})
            }
            execute = {
                operation
                for operation in allowed
                if research_team.permits(agent, "platform", {"name": operation})
                and research_requests.permits(agent, "platform", {"name": operation})
            }
            schema = research_services.tool_schema(allowed, execute=execute)
        if name == "finish" and not agent.parent_id:
            schema["properties"] = {
                key: value
                for key, value in schema["properties"].items()
                if key not in research_team.HANDOFF
            }
            schema["properties"]["summary"] = {
                **schema["properties"]["summary"],
                "description": REPLY,
            }
        if agent.parent_id and name in research_team.HELPER_CONSTRAINTS:
            schema.setdefault("allOf", []).append(research_team.HELPER_CONSTRAINTS[name])
        definitions.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": tool.guidance,
                    "parameters": schema,
                },
            }
        )
    if not managed:
        definitions.extend(agent_mcp.catalogue(agent.assignment.project_id))
    return definitions


def platform_operation(name):
    """One platform operation's contract: agents ask for these by the operation's own name."""
    return {
        "tool": "platform",
        "name": name,
        "description": research_services.OPERATIONS[name][1],
        "call": {"name": name, "arguments": "an object matching input_schema"},
        "input_schema": research_services.input_schema(name),
        "effect": TOOLS["platform"].execution_effect({"name": name}),
    }


def unknown(kind):
    """A lookup that matched nothing answers with what can be looked up."""
    return {
        "found": False,
        "kind": kind,
        "tools": sorted(TOOLS),
        "platform_operations": sorted(research_services.OPERATIONS),
        "binding_formats": sorted(BINDINGS),
        "data_consumers": sorted(CONSUMERS),
    }


def has_contract(name):
    return (
        name in TOOLS
        or name in research_services.OPERATIONS
        or name in BINDINGS
        or name in CONSUMERS
    )


def contract_request(request):
    if request.operation == "contracts":
        return request
    named = (request.reference or "").removeprefix("contracts:")
    if request.operation == "read" and has_contract(named):
        return request.model_copy(update={"operation": "contracts", "kind": named})
    return None


def contracts(agent, request):
    if request.kind is None:
        return context_query.contracts(
            request,
            additional={
                "native_tools": {"operation": "contracts", "kind": "tools"},
                "tool_response": {"operation": "contracts", "kind": "tool_response"},
            },
        )
    kind = request.kind
    if kind == "tool_response":
        return context_query.content_page(ToolResponse.model_json_schema(), request)
    if kind in BINDINGS or kind in CONSUMERS:
        return context_query.contracts(request.model_copy(update={"kind": kind}))
    name = kind.removeprefix("tool:")
    if name in research_services.OPERATIONS and name not in TOOLS:
        return platform_operation(name)
    if kind != "tools" and name not in TOOLS:
        return unknown(request.kind)
    available = {item["function"]["name"]: item["function"] for item in definitions(agent)}
    if kind == "tools":
        terms = set((request.query or "").casefold().split())
        matches = []
        for name, tool in TOOLS.items():
            operations = research_services.OPERATIONS if name == "platform" else tool.operations
            descriptions = {
                operation: research_services.OPERATIONS[operation][1]
                if name == "platform"
                else tool.description
                for operation in operations
            }
            searchable = " ".join(
                (name, tool.description, *operations, *descriptions.values())
            ).casefold()
            score = sum(term in searchable for term in terms)
            if terms and not score:
                continue
            matches.append(
                (
                    score,
                    {
                        "name": name,
                        "description": tool.description.split(". ")[0],
                        "available_now": name in available,
                        "read": {"operation": "contracts", "kind": f"tool:{name}"},
                        "matching_operations": [
                            {
                                "name": operation,
                                "read": {
                                    "operation": "contracts",
                                    "kind": f"tool:{name}",
                                    "path": f"/operations/{operation}",
                                },
                            }
                            for operation, description in descriptions.items()
                            if terms
                            and any(
                                term in f"{operation} {description}".casefold() for term in terms
                            )
                        ],
                    },
                )
            )
        value = {"tools": [entry for _, entry in sorted(matches, key=lambda item: -item[0])]}
        return context_query.content_page(value, request)
    tool = TOOLS[name]
    operations = research_services.OPERATIONS if name == "platform" else tool.operations
    value = {
        "name": name,
        "description": tool.description,
        "returns": tool.returns,
        "available_now": name in available,
        "input_schema": tool.schema(),
        "available_input_schema": available.get(name, {}).get("parameters"),
        "operations": {
            operation: {
                "description": research_services.OPERATIONS[operation][1]
                if name == "platform"
                else tool.description,
                "input_schema": tool.schema(operation=operation),
                "effect": tool.execution_effect(
                    {"name" if name == "platform" else "operation": operation}
                ),
            }
            for operation in operations
        },
        "response_schema": {"operation": "contracts", "kind": "tool_response"},
    }
    if name == "component":
        value["authoring"] = component_authoring_contract()
    fingerprint = context_graph.fingerprint(value)
    if not request.path:

        def read(path):
            return {
                "read": {
                    "operation": "contracts",
                    "kind": request.kind,
                    "path": path,
                    "fingerprint": fingerprint,
                }
            }

        value = {
            **value,
            "input_schema": read("/input_schema"),
            "available_input_schema": read("/available_input_schema")
            if name in available
            else None,
            "operations": {
                operation: {
                    **contract,
                    "input_schema": read(f"/operations/{operation}/input_schema"),
                }
                for operation, contract in value["operations"].items()
            },
        }
    return context_query.content_page(value, request, fingerprint=fingerprint)
