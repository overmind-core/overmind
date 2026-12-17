import json
import re
from collections import Counter
from typing import Literal, NotRequired

from pydantic import Field
from typing_extensions import TypedDict

from overbae.core.errors import InputValidationError
from overbae.models import AgentTask
from overbae.services.agents import procedures
from overbae.services.platform_operations.contracts import Arguments, Caller, Operation, Result


class CatalogQuery(Arguments):
    query: str = Field(default="", max_length=250)
    domain: str = Field(default="", max_length=80)
    surface: Literal["mcp", "native"] | None = None
    tool_id: str = Field(
        default="", max_length=160, description="Exact ID from search for its wire schemas"
    )
    schema_path: str | None = Field(
        default=None,
        max_length=600,
        description="JSON Pointer into the exact contract, e.g. /input_schema/properties/limit. An empty pointer selects the full contract.",
    )
    schema_offset: int = Field(
        default=0, ge=0, description="Character offset for a bounded schema_path excerpt."
    )
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=10, ge=1, le=50)


class DelegationInvocation(TypedDict):
    assign_operation: str
    eligible_agents: list[str]


class AcceptanceValidator(TypedDict):
    id: str
    parameters_schema: dict


class ToolEntry(TypedDict):
    id: str
    name: str
    domain: str
    surface: Literal["mcp", "native"]
    description: str
    effect: str
    inputs: list[str]
    outputs: list[str]
    invoke: dict[str, str] | DelegationInvocation
    acceptance_validators: NotRequired[list[AcceptanceValidator]]
    input_schema: NotRequired[dict]
    output_schema: NotRequired[dict]
    evidence_fields: NotRequired[tuple[str, ...]]
    receipt_fields: NotRequired[tuple[str, ...]]
    receipt_collection: NotRequired[str | None]
    workspace_input: NotRequired[bool]
    output_reader: NotRequired[str]
    cost_class: NotRequired[str]
    async_mode: NotRequired[str]
    procedures: NotRequired[list[dict]]


class SchemaExcerpt(TypedDict):
    id: str
    schema_path: str
    schema_offset: int
    schema_chunk: str
    next_schema_offset: int | None


class CatalogPage(Result):
    tools: list[ToolEntry | SchemaExcerpt]
    total: int
    next_offset: int | None
    domains: dict[str, int]


def words(text):
    return set(re.findall(r"[a-z0-9]+", text.casefold()))


def encoded_at(value, path):
    if path and not path.startswith("/"):
        raise InputValidationError("Use a JSON Pointer starting with /")
    try:
        for part in path.split("/")[1:]:
            key = part.replace("~1", "/").replace("~0", "~")
            if isinstance(value, list) and key.isascii() and key.isdigit():
                value = value[int(key)]
            elif isinstance(value, dict):
                value = value[key]
            else:
                raise KeyError(key)
    except (KeyError, IndexError, ValueError) as error:
        available = (
            ", ".join(str(k)[:80] for k in list(value)[:24]) if isinstance(value, dict) else ""
        )
        hint = (
            f" Available keys here: {available}."
            if available
            else (f" Array length: {len(value)}." if isinstance(value, list) else "")
        )
        raise InputValidationError(f"Unknown JSON Pointer.{hint}") from error
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True)


def detail_page(contract, args):
    if args.schema_path is None:
        return contract
    path = args.schema_path
    encoded = encoded_at(contract, path)
    end = args.schema_offset + 384
    return {
        "schema_path": path,
        "schema_offset": args.schema_offset,
        "schema_chunk": encoded[args.schema_offset : end],
        "next_schema_offset": end if end < len(encoded) else None,
    }


def lookup(entries, args):
    """Each entry pairs searchable metadata with a deferred exact-contract reader."""
    if (args.schema_path is not None and not args.tool_id) or (
        args.schema_offset and args.schema_path is None
    ):
        raise InputValidationError("Schema excerpts require a tool_id and schema_path")
    pool = [
        (entry, detail) for entry, detail in entries if args.surface in (None, entry["surface"])
    ]
    domains = dict(sorted(Counter(entry["domain"] for entry, _ in pool).items()))
    tool_id = args.tool_id
    if tool_id and not any(entry["id"] == tool_id for entry, _ in pool):
        names = [
            entry["id"]
            for entry, _ in pool
            if entry["name"] == tool_id and (not args.domain or entry["domain"] == args.domain)
        ]
        if len(names) == 1:
            tool_id = names[0]
        elif len(names) > 1:
            raise InputValidationError(
                "Select one of the visible catalogue IDs: " + ", ".join(names)
            )
    terms = words(args.query)
    matches = []
    for entry, detail in pool:
        if args.domain and args.domain != entry["domain"]:
            continue
        if args.tool_id:
            if entry["id"] == tool_id:
                contract = detail_page(detail(), args)
                result = (
                    {**entry, **contract}
                    if args.schema_path is None
                    else {"id": entry["id"], **contract}
                )
                return {"tools": [result], "total": 1, "next_offset": None, "domains": domains}
            continue
        name = words(entry["name"])
        contract = words(" ".join([entry["domain"], *entry["inputs"], *entry["outputs"]]))
        description = words(entry["description"])
        score = 5 * len(terms & name) + 3 * len(terms & contract) + len(terms & description)
        if terms and not score:
            continue
        matches.append((entry["name"] != args.query.strip().lower(), -score, entry["id"], entry))
    if args.tool_id:
        raise InputValidationError("Choose a visible catalogue ID")
    matches.sort(key=lambda item: item[:3])
    end = args.offset + args.limit
    return {
        "tools": [item[3] for item in matches[args.offset : end]],
        "total": len(matches),
        "next_offset": end if end < len(matches) else None,
        "domains": domains,
    }


def delegation_candidates(caller):
    from overbae.services.agents import tasks  # Task admission imports the operation registry.

    if caller.task is None or "delegate" not in caller.task.grant.get("families", []):
        return []
    return [
        (
            str(agent.pk),
            Caller(
                caller.project,
                caller.as_of,
                task=AgentTask(
                    project=caller.project,
                    agent=agent,
                    grant=caller.task.grant,
                ),
            ),
        )
        for agent in tasks.delegation_targets(caller.task).only("id", "specialty").order_by("pk")
    ]


def native_entries(caller, *, external=False):
    from overbae.services.platform_operations import (  # Registry contains this reader.
        DOMAINS,
        OPERATIONS,
    )

    delegates = delegation_candidates(caller) if not external else []
    guides = procedures.visible(caller)
    for op in OPERATIONS.values():
        callable_here = op.allowed(caller)
        eligible = (
            [identifier for identifier, candidate in delegates if op.allowed(candidate)]
            if not callable_here
            else []
        )
        if not callable_here and not eligible:
            continue
        yield (
            {
                "id": f"native:{op.name}",
                "name": op.name,
                "domain": DOMAINS[op.name],
                "surface": "native",
                "description": op.description,
                "effect": op.effect,
                "procedures": [
                    p.metadata()
                    for p in guides
                    if op.name in p.operations or op.name == "read_procedure"
                ],
                "inputs": [field.alias or key for key, field in op.arguments.model_fields.items()],
                "outputs": list(op.result.model_fields),
                "invoke": {"tool": "read_project_operation", "operation": op.name}
                if external
                else {"operation": op.name}
                if callable_here
                else {"assign_operation": op.name, "eligible_agents": eligible},
            },
            op.contract,
        )


def search(caller, args):
    return lookup(native_entries(caller, external=caller.task is None), args)


OPERATIONS = (
    Operation(
        "search_tools",
        "Search authorized operations by domain, name, purpose, input or output. Pass a returned tool_id for the full contract.",
        CatalogQuery,
        search,
        CatalogPage,
        audience="catalogue",
    ),
)
