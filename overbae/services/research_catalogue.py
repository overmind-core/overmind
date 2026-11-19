from agent_runtime.tool_contract import ToolResponse
from overbae.core.errors import InputValidationError
from overbae.models import ResearchAction
from overbae.services import (
    context_graph,
    context_query,
    research,
    research_requests,
    research_services,
    research_team,
)
from overbae.services.experiment_catalog import catalogue
from overbae.services.experiment_compiler import authoring_contract
from overbae.services.research_contract import TOOLS


def flow_contracts(tool, operation):
    return [
        {
            "kind": component["kind"],
            "inputs": component["inputs"],
            "outputs": component["outputs"],
            "interface": selected["interface"],
            "bound_arguments": selected["bound_arguments"],
            "read": {"operation": "contracts", "kind": component["kind"]},
        }
        for component in authoring_contract()
        for selected in component["operations"]
        if selected["tool"] == tool and selected["operation"] == operation
    ]


def needs_plan(agent):
    scope = research_requests.current(agent)
    if scope and scope["mode"] in {"pending", "edit"}:
        return False
    if not agent.assignment.experiment_revision_id:
        return False
    if agent.assignment.experiment_revision.document.get("outputs"):
        return False
    return not ResearchAction.objects.filter(
        agent__assignment=agent.assignment,
        agent__parent__isnull=True,
        tool="experiment",
        arguments__operation="plan",
        state="completed",
    ).exists()


def planning_schema(name):
    if name not in {
        "experiment",
        "platform",
        "training",
        "benchmark",
        "history",
        "explore_context",
        "inspect_source",
        "workshop",
        "wait",
    }:
        return None
    schema = TOOLS[name].schema(execute=set() if name == "training" else None)
    if name == "experiment":
        schema["properties"]["operation"]["enum"] = ["inspect", "plan"]
    elif name == "platform":
        schema = research_services.tool_schema(
            research_services.OPERATIONS, execute={"get_model_catalog"}
        )
    elif name == "training":
        schema["properties"]["describe"] = {"const": True}
        schema["required"] = [*schema.get("required", []), "describe"]
    elif name == "benchmark":
        schema["properties"]["operation"]["enum"] = ["catalog"]
    elif name == "inspect_source":
        schema["properties"]["export"] = {"const": False}
        schema["properties"]["original"] = {"type": "null"}
    return schema


def resolved_operations(agent, name):
    selected = set()
    for action in agent.actions.filter(state="completed"):
        if action.tool == name:
            selected.add(action.arguments.get("operation") or action.arguments.get("name"))
        elif action.tool == "explore_context" and action.arguments.get("kind") == f"tool:{name}":
            path = action.arguments.get("path", "") or ""
            parts = path.split("/")
            if len(parts) >= 3 and parts[1] == "operations":
                selected.add(parts[2])
    return selected


def definitions(agent):
    scope = research_requests.current(agent)
    if scope and scope["mode"] != "continue":
        names = (
            ["request_scope"]
            if scope["mode"] == "pending"
            else ["platform", "experiment", "history", "inspect_action", "finish"]
        )
        result = []
        for name in names:
            schema = TOOLS[name].schema()
            if name == "platform":
                schema = research_services.tool_schema(
                    {"get_model_catalog"}, execute={"get_model_catalog"}
                )
            elif name == "experiment":
                schema = {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        key: value
                        for key, value in schema["properties"].items()
                        if key in {"operation", "revision", "changes", "note"}
                    },
                    "required": ["operation"],
                    "$defs": {"NodeChange": schema["$defs"]["NodeChange"]},
                }
                schema["properties"]["operation"]["enum"] = ["inspect", "patch"]
                schema["allOf"] = [
                    {
                        "if": {"properties": {"operation": {"const": "patch"}}},
                        "then": {"required": ["revision", "changes"]},
                    }
                ]
            elif name == "finish":
                schema = {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        key: value
                        for key, value in schema["properties"].items()
                        if key in {"outcome", "summary", "limitations"}
                    },
                    "required": ["outcome", "summary"],
                }
            result.append(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": TOOLS[name].guidance,
                        "parameters": schema,
                    },
                }
            )
        return result
    planning = needs_plan(agent)
    allowance = research.allowance(agent.assignment, agent)
    definitions = []
    for name, tool in TOOLS.items():
        if name == "request_scope":
            continue
        if not research_team.permits(agent, name):
            continue
        schema = planning_schema(name) if planning else tool.schema()
        if schema is None:
            continue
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
            }
            if planning:
                execute &= {"get_model_catalog"}
            else:
                execute &= set(research_services.READS) | resolved_operations(agent, name)
            schema = research_services.tool_schema(allowed, execute=execute)
        elif name == "training" and not planning:
            schema = tool.schema(execute={"inspect", "runtime"} | resolved_operations(agent, name))
        block_schema = schema.get("$defs", {}).get("Block")
        if block_schema:
            kinds = block_schema["properties"]["kind"]["enum"]
            block_schema["properties"]["kind"]["enum"] = [kind for kind in kinds if kind != "model"]
        if agent.parent_id and name in research_team.HELPER_CONSTRAINTS:
            schema.setdefault("allOf", []).append(research_team.HELPER_CONSTRAINTS[name])
        if name == "message_agent":
            recipients = [
                str(member.pk)
                for member in agent.assignment.agents.exclude(pk=agent.pk)
                if research_team.coordination(member)["message"]
            ]
            if not recipients:
                continue
            schema["properties"]["agent"]["enum"] = recipients
        if name == "manage_agent":
            children = list(agent.children.all())
            choices = []
            for operation in ("stop", "resume"):
                targets = [
                    str(child.pk)
                    for child in children
                    if (
                        child.state not in research.TERMINAL
                        if operation == "stop"
                        else research_team.resume_blocker(child) is None
                    )
                ]
                if targets:
                    choices.append(
                        {
                            "properties": {
                                "agent": {"enum": targets},
                                "operation": {"const": operation},
                            }
                        }
                    )
            if not choices:
                continue
            schema["anyOf"] = choices
        if name == "experiment" and not agent.parent_id:
            seconds = allowance["remaining_seconds"]
            if seconds < 60:
                operations = schema["properties"]["operation"]["enum"]
                schema["properties"]["operation"]["enum"] = [op for op in operations if op != "run"]
        definitions.append(
            {
                "type": "function",
                "function": {"name": name, "description": tool.guidance, "parameters": schema},
            }
        )
    return definitions


def contracts(agent, request):
    if request.kind is None:
        return context_query.contracts(
            request,
            additional={
                "native_tools": {"operation": "contracts", "kind": "tools"},
                "tool_response": {"operation": "contracts", "kind": "tool_response"},
            },
        )
    if request.kind == "tool_response":
        return context_query.content_page(ToolResponse.model_json_schema(), request)
    if request.kind != "tools" and not request.kind.startswith("tool:"):
        return context_query.contracts(request)
    available = {item["function"]["name"]: item["function"] for item in definitions(agent)}
    if request.kind == "tools":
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
                                "flow": flow_contracts(name, operation),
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
    name = request.kind.removeprefix("tool:")
    if name not in TOOLS:
        if name in research_services.OPERATIONS:
            raise InputValidationError(
                f"{name} is an operation of platform, not a tool. Read contracts with "
                f"kind=tool:platform and path=/operations/{name}/input_schema, "
                f"or call platform with name={name} and describe=true."
            )
        raise InputValidationError("Unknown native tool; read contracts with kind=tools")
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
                "flow": flow_contracts(name, operation),
            }
            for operation in operations
        },
        "flow_components": [
            item["kind"]
            for item in catalogue()
            if any(operation["tool"] == name for operation in item["operations"])
        ],
        "response_schema": {"operation": "contracts", "kind": "tool_response"},
    }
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
