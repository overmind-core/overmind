import json
from collections import Counter, defaultdict
from datetime import timedelta
from itertools import batched
from uuid import UUID

from django.db.models import Count, Exists, Func, JSONField, Max, OuterRef, Q, Value
from django.db.models.fields.json import KeyTransform
from django.db.models.functions import Coalesce
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import ValidationError
from referencing import Registry
from referencing.exceptions import Unresolvable

from agent_runtime.tool_contract import ToolArgumentsError
from overbae.core import model_registry
from overbae.core.errors import InputValidationError
from overbae.models import ResearchAction, ResearchAgent, ResearchAssignment, ResearchEvent
from overbae.services import context_graph, otel_collector
from overbae.services.agents import trace_payloads
from overbae.services.research_contract import TOOLS as RESEARCH_TOOLS
from overbae.services.research_telemetry import RESEARCH_SERVICE


def identities(attributes):
    requested = attributes.get("gen_ai.request.model") or attributes.get("genai.model")
    served = attributes.get("gen_ai.response.model") or attributes.get("genai.response.model")
    requested = requested if isinstance(requested, str) and requested.strip() else None
    served = served if isinstance(served, str) and served.strip() else None
    if served or not (
        requested
        or attributes.get("overmind.span.type") == "llm_call"
        or attributes.get("gen_ai.operation.name")
        in {"chat", "generate_content", "text_completion"}
    ):
        return requested, served
    for key in ("outputs", "overmind.output.data", "overmind.output"):
        output = attributes.get(key)
        if isinstance(output, str):
            try:
                output = json.loads(output)
            except (ValueError, RecursionError):
                continue
        if not isinstance(output, dict) or output.get("status") != 200:
            continue
        body = output.get("body")
        if isinstance(body, dict) and body.get("object") in {"response", "chat.completion"}:
            model = body.get("model")
            if isinstance(model, str) and model:
                return requested, model
    return requested, None


def research_routing(role, tool):
    if tool == "model" and role == "lead":
        name = model_registry.model_chain(model_registry.TaskType.RESEARCH_AGENT)[0]
        entry = model_registry.MODELS_BY_NAME.get(name)
        return {
            "purpose": "primary research agent decisions",
            "new_assignment_model": entry.slug if entry and entry.slug else name,
        }
    purposes = {
        "model": "specialist research agent decisions",
        "prediction_model": "prediction being evaluated",
        "review_model": "review of research output",
    }
    return {"purpose": purposes.get(tool, "unknown")}


def research_model_calls(
    project,
    start,
    end,
    role="",
    tool="",
    include_tool_outcomes=False,
    *,
    check_current_arguments=False,
):
    base = ResearchAction.objects.filter(
        agent__assignment__project=project,
        completed_at__lt=end,
        state="completed",
        tool__in=("model", "review_model", "prediction_model"),
    ).exclude(agent__assignment__in=context_graph.final_assignments(project))
    window = base.filter(completed_at__gte=start)
    if not role:
        groups = (
            base.values("agent__role", "tool")
            .annotate(last=Max("completed_at", filter=Q(usage__served_model__isnull=False)))
            .order_by("agent__role", "tool")
        )
        return {
            "model_call_scopes": [
                {
                    "role": row["agent__role"],
                    "action_tool": row["tool"],
                    "routing": research_routing(row["agent__role"], row["tool"]),
                    "last_provider_observation": row["last"].isoformat() if row["last"] else None,
                    "read": {
                        **({"include_tool_outcomes": True} if include_tool_outcomes else {}),
                        "service": RESEARCH_SERVICE,
                        "role": row["agent__role"],
                        "action_tool": row["tool"],
                        "start": (end - timedelta(days=31)).isoformat(),
                        "end": end.isoformat(),
                    },
                }
                for row in groups
            ]
        }
    selected = window.filter(agent__role=role, tool=tool)
    groups = selected.values("usage__served_model", "agent__model").annotate(
        n=Count("pk"), last=Max("completed_at")
    )
    aliases = {m.name: m.slug for m in model_registry.CATALOG if m.slug}
    served, configured = Counter(), Counter()
    unknown = 0
    for row in groups:
        configured[row["agent__model"]] += row["n"]
        name = row["usage__served_model"]
        if name:
            served[aliases.get(name, name)] += row["n"]
        else:
            unknown += row["n"]
    members = []
    schema_records = ResearchAction.objects.filter(
        agent_id=OuterRef("agent_id"),
        arguments__request__tools_fingerprint=OuterRef("arguments__request__tools_fingerprint"),
        arguments__request__has_key="tool_definitions",
    )
    for pk, context, assignment, assignment_context, has_request in (
        selected.exclude(usage__served_model__isnull=True)
        .order_by("pk")
        .annotate(
            full_request=(Q(arguments__has_key="messages") & Q(arguments__has_key="tools"))
            | (
                Q(arguments__has_key="appended")
                & Q(arguments__request__has_key="fingerprint")
                & Exists(schema_records)
            )
        )
        .values_list(
            "pk",
            "trace_context",
            "agent__assignment_id",
            "agent__assignment__trace_context",
            "full_request",
        )
    ):
        parts = (context or {}).get("traceparent", "").split("-")
        root = (assignment_context or {}).get("traceparent", "").split("-")
        members.append(
            {
                "trace_id": parts[1] if len(parts) == 4 else root[1] if len(root) == 4 else "",
                "span_id": parts[2] if len(parts) == 4 else "",
                "assignment": str(assignment),
                "action": str(pk),
                "stored_request": has_request,
            }
        )
    return {
        "executions": tool_outcomes(
            project,
            selected.exclude(usage__served_model__isnull=True)
            .order_by("pk")
            .values_list("pk", "agent_id", "agent__assignment_id", "result__calls"),
            end,
            include_errors=True,
            link_recoveries=True,
            check_current_arguments=check_current_arguments,
        )
        if include_tool_outcomes
        else [],
        "served_model_attempts": dict(served),
        "configured_model_calls": dict(configured),
        "unknown_served_model_calls": unknown,
        "observed_calls": sum(served.values()) + unknown,
        "last_provider_observation": max(
            (r["last"] for r in groups if r["usage__served_model"]), default=None
        ),
        "members": members,
    }


def validation_fields(details):
    # Validator inputs can contain complete customer payloads. Retain only the diagnosed fields.
    issues = []
    for item in details if isinstance(details, list) else []:
        if not isinstance(item, dict):
            continue
        message = item.get("msg") or item.get("message")
        if not isinstance(message, str):
            continue
        field = item.get("loc", item.get("field"))
        if isinstance(field, tuple):
            field = list(field)
        issue = {"message": trace_payloads.scrub(message[:800])}
        if isinstance(field, (list, str)):
            issue["field"] = trace_payloads.scrub(field)
        if isinstance(item.get("type"), str):
            issue["type"] = item["type"][:128]
        issues.append(issue)
    return {"validation_errors": issues} if issues else {}


def tool_outcomes(
    project,
    calls,
    end,
    *,
    include_errors=False,
    link_recoveries=False,
    check_current_arguments=False,
):
    links = {}
    for model_id, agent_id, assignment_id, result_calls in calls:
        for call in result_calls if isinstance(result_calls, list) else []:
            if not isinstance(call, dict) or not isinstance(call.get("id"), str):
                continue
            function = call.get("function")
            if not isinstance(function, dict):
                continue
            name = function.get("name")
            links[agent_id, call["id"], name] = (
                str(model_id),
                str(assignment_id),
                function.get("arguments") if check_current_arguments else None,
            )
    if not links:
        return []
    receipts = (
        ResearchAction.objects.filter(
            agent__assignment__project=project,
            agent_id__in={agent for agent, _, _ in links},
            request_key__in={key for _, key, _ in links},
            completed_at__lt=end,
        )
        .order_by("completed_at", "pk")
        .values_list(
            "agent_id",
            "request_key",
            "tool",
            "state",
            "result__type",
            "pk",
            *(["result__error", "result__details"] if include_errors else []),
        )
    )
    observations = []
    failed = {}
    completed = defaultdict(list)
    for agent, key, tool, state, error_type, receipt, *detail in receipts:
        source = links.get((agent, key, tool))
        if source:
            diagnostic = {}
            if state == "failed" and detail and isinstance(detail[0], str) and detail[0]:
                message = trace_payloads.scrub(detail[0])
                fields = validation_fields(detail[1])
                category = context_graph.fingerprint(message)
                diagnostic = {
                    "diagnostic": context_graph.fingerprint([message, fields]),
                    "category": category,
                    **fields,
                    "error": (
                        message if isinstance(message, str) else json.dumps(message, sort_keys=True)
                    )[:800],
                }
            if (
                check_current_arguments
                and tool in RESEARCH_TOOLS
                and state in {"failed", "completed"}
            ):
                diagnostic["current_argument_status"] = check_wire_arguments(tool, source[2])[
                    "status"
                ]
            observations.append(
                {
                    "action": source[0],
                    "assignment": source[1],
                    "tool_call_id": key,
                    "tool": tool,
                    "state": state,
                    "error_type": error_type if state == "failed" else None,
                    "receipt": str(receipt),
                    **diagnostic,
                }
            )
            if link_recoveries:
                if state == "failed":
                    failed[agent, key, tool] = str(receipt)
                elif state == "completed":
                    completed[source[0]].append(observations[-1])
    if failed and completed:
        prior_by_call = {(agent, key): (tool, pk) for (agent, key, tool), pk in failed.items()}
        agents = {agent for agent, _ in prior_by_call}
        candidates = {
            model_id
            for (agent, _, _), (model_id, _, _) in links.items()
            if model_id in completed and agent in agents
        }
        for pk, agent, key in preceding_tool_results(project, candidates):
            if prior := prior_by_call.get((agent, key)):
                tool, receipt = prior
                for item in completed[str(pk)]:
                    item.setdefault("preceding_failures", []).append(receipt)
                    if item["tool"] == tool:
                        item.setdefault("previous_failures", []).append(receipt)
    return observations


def preceding_tool_results(project, action_ids):
    # A research turn can return several tools and append its own state update before
    # the next decision. Stop at an assistant turn or a new user instruction.
    source = ResearchAction.objects.filter(agent__assignment__project=project)
    pending = action_ids
    offset = 0
    messages = Coalesce(
        KeyTransform("messages", "arguments"), KeyTransform("appended", "arguments")
    )
    while pending:
        tail = Func(
            messages,
            Value(f"$[last - {offset + 3} to last - {offset}]"),
            function="jsonb_path_query_array",
            output_field=JSONField(),
        )
        batch = source.filter(pk__in=pending).values_list(
            "pk",
            "agent_id",
            "agent__role",
            "agent__work_order",
            "agent__assignment__specification__acceptance",
            tail,
        )
        pending = []
        for pk, agent, role, order, acceptance, page in batch.iterator(chunk_size=20):
            if not isinstance(page, list):
                continue
            for index, message in enumerate(reversed(page)):
                if not isinstance(message, dict):
                    break
                if message.get("role") == "tool":
                    if isinstance(key := message.get("tool_call_id"), str):
                        yield pk, agent, key
                elif (
                    offset or index or not research_context_update(message, role, order, acceptance)
                ):
                    break
            else:
                if len(page) == 4:
                    pending.append(pk)
        offset += 4


def research_context_update(message, role, order, acceptance):
    if message.get("role") != "user" or not isinstance(message.get("content"), str):
        return False
    try:
        update = json.loads(message["content"])
    except ValueError:
        return False
    if not isinstance(update, dict):
        return False
    if set(update) == {"state_update"}:
        return isinstance(update["state_update"], dict)
    # A full context snapshot repeats the owning assignment after a tool batch.
    return (
        set(update) == {"role", "work_order", "acceptance", "observations", "notes", "budget"}
        and update["role"] == role
        and update["work_order"] == order
        and update["acceptance"] == (acceptance or {})
    )


def behavior_population(outcomes):
    groups = {}
    for item in outcomes:
        key = item["tool"], item["state"], item["error_type"]
        summary = groups.setdefault(
            key,
            {
                "calls": 0,
                "assignments": set(),
                "after_failure": 0,
                "recovery_assignments": set(),
                "parser": Counter(),
                "accepted_assignments": set(),
            },
        )
        summary["calls"] += 1
        summary["assignments"].add(item["assignment"])
        if status := item.get("current_argument_status"):
            summary["parser"][status] += 1
            if status == "accepted":
                summary["accepted_assignments"].add(item["assignment"])
        if item.get("previous_failures"):
            summary["after_failure"] += 1
            summary["recovery_assignments"].add(item["assignment"])
    return sorted(
        (
            {
                "outcome": {"tool": tool, "state": state, "error_type": error_type},
                "calls": info["calls"],
                "assignments": len(info["assignments"]),
                **(
                    {
                        "current_argument_status": dict(info["parser"]),
                        "currently_accepted_assignments": len(info["accepted_assignments"]),
                    }
                    if info["parser"]
                    else {}
                ),
                **(
                    {
                        "immediately_after_failure": info["after_failure"],
                        "recovery_assignments": len(info["recovery_assignments"]),
                    }
                    if info["after_failure"]
                    else {}
                ),
            }
            for (tool, state, error_type), info in groups.items()
        ),
        key=lambda group: (
            group["outcome"]["state"] != "failed",
            -group["assignments"],
            group["outcome"]["tool"],
        ),
    )


def failure_diagnostics(outcomes):
    recovered = defaultdict(list)
    continuations = defaultdict(list)
    tool_states = defaultdict(Counter)
    tool_assignments = defaultdict(set)
    for item in outcomes:
        tool_states[item["tool"]][item["state"]] += 1
        tool_assignments[item["tool"]].add(item["assignment"])
        for receipt in item.get("preceding_failures", []):
            continuations[receipt].append(item)
        for receipt in item.get("previous_failures", []):
            recovered[receipt].append(item)
    groups = {}
    for item in outcomes:
        if not item.get("diagnostic"):
            continue
        key = item["tool"], item["error_type"], item["diagnostic"]
        group = groups.setdefault(
            key,
            {
                "message": item["error"],
                "category": item["category"],
                "fields": {"validation_errors": item["validation_errors"]}
                if item.get("validation_errors")
                else {},
                "calls": 0,
                "assignments": set(),
                "controls": set(),
                "control_assignments": set(),
                "control_status": Counter(),
                "next_tools": defaultdict(set),
                "accepted_control_assignments": set(),
                "current_argument_status": Counter(),
            },
        )
        if status := item.get("current_argument_status"):
            group["current_argument_status"][status] += 1
        for successor in continuations[item["receipt"]]:
            if successor["tool"] != item["tool"]:
                group["next_tools"][successor["tool"]].add(successor["assignment"])
        for control in recovered[item["receipt"]]:
            if control["receipt"] in group["controls"]:
                continue
            group["controls"].add(control["receipt"])
            if status := control.get("current_argument_status"):
                group["control_status"][status] += 1
                if status == "accepted":
                    group["accepted_control_assignments"].add(control["assignment"])
            group["control_assignments"].add(control["assignment"])
        group["calls"] += 1
        group["assignments"].add(item["assignment"])
    return sorted(
        (
            {
                "outcome": {
                    "tool": tool,
                    "state": "failed",
                    "error_type": error,
                    "diagnostic": key,
                },
                "recovery": {
                    "outcome": {"tool": tool, "state": "completed", "after_diagnostic": key},
                    "calls": len(group["controls"]),
                    "assignments": len(group["control_assignments"]),
                    **(
                        {
                            "current_argument_status": dict(group["control_status"]),
                            "currently_accepted_assignments": len(
                                group["accepted_control_assignments"]
                            ),
                        }
                        if group["control_status"]
                        else {}
                    ),
                },
                "other_observed_next_actions": [
                    {
                        "outcome": {"tool": name, "state": "completed", "after_diagnostic": key},
                        "assignments": len(assignments),
                    }
                    for name, assignments in sorted(group["next_tools"].items())
                ],
                "message": group["message"][:240],
                "category": group["category"],
                **(
                    {"current_argument_status": dict(group["current_argument_status"])}
                    if group["current_argument_status"]
                    else {}
                ),
                "observed_tool_population": {
                    "calls_by_state": dict(tool_states[tool]),
                    "distinct_assignments": len(tool_assignments[tool]),
                },
                **group["fields"],
                "calls": group["calls"],
                "assignments": len(group["assignments"]),
            }
            for (tool, error, key), group in groups.items()
        ),
        key=lambda g: (-g["assignments"], -g["calls"], g["outcome"]["diagnostic"]),
    )


def check_wire_arguments(tool, arguments):
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            return {"status": "invalid_json"}
    if not isinstance(arguments, dict):
        return {"status": "missing_argument_object"}
    return current_call_contract(tool, arguments)


def current_call_contract(name, arguments):
    check = {"tool": name, "arguments_fingerprint": context_graph.fingerprint(arguments)}
    definition = RESEARCH_TOOLS.get(name)
    if definition is None:
        return {**check, "status": "unavailable"}
    try:
        definition.parse(arguments)
    except ValidationError as exc:
        issues = exc.errors(include_input=False, include_url=False)
    except ToolArgumentsError as exc:
        issues = exc.details
    except InputValidationError as exc:
        issues = [{"message": exc.detail}]
    else:
        return {**check, "status": "accepted"}
    return {**check, "status": "rejected", **validation_fields(issues[:20])}


def call_contracts(calls, tools):
    schemas = {
        t["function"]["name"]: t["function"].get("parameters")
        for t in tools
        if isinstance(t, dict)
        and isinstance(t.get("function"), dict)
        and isinstance(t["function"].get("name"), str)
    }
    if not isinstance(calls, list):
        return []
    checks = []
    for call in calls:
        function = call.get("function") if isinstance(call, dict) else None
        if not isinstance(function, dict):
            checks.append({"status": "unknown", "reason": "missing_function"})
            continue
        name = function.get("name")
        if not isinstance(name, str) or name not in schemas:
            checks.append({"status": "invalid", "reason": "undeclared_tool"})
            continue
        if not isinstance(schemas[name], dict):
            checks.append({"name": name, "status": "unknown", "reason": "missing_schema"})
            continue
        arguments = function.get("arguments")
        try:
            value = json.loads(arguments) if isinstance(arguments, str) else arguments
        except ValueError:
            checks.append({"name": name, "status": "invalid", "reason": "invalid_json"})
            continue
        try:
            validator = Draft202012Validator(schemas[name], registry=Registry())
            Draft202012Validator.check_schema(schemas[name])
            error = next(validator.iter_errors(value), None)
        except (SchemaError, Unresolvable):
            checks.append({"name": name, "status": "unknown", "reason": "unresolved_schema"})
            continue
        checks.append(
            {
                "name": name,
                "status": "invalid" if error else "valid",
                **(
                    {"constraint": error.validator, "path": list(error.absolute_path)}
                    if error
                    else {}
                ),
            }
        )
    for call, check in zip(calls, checks, strict=True):
        if isinstance(call, dict) and isinstance(call.get("id"), str):
            check["tool_call_id"] = call["id"]
    return checks


def invocation_cases(project, members, action_ids, *, as_of):
    # The research catalogue imports the dataset landing contract, which uses trace models.
    from overbae.services import research_catalogue

    chosen = {str(k) for k in action_ids}
    by_id = {r["action"]: r for r in members if r.get("action") in chosen}
    if not chosen or set(by_id) != chosen:
        raise InputValidationError("Select model call IDs from this workload receipt")
    records = (
        ResearchAction.objects.select_related("agent")
        .only("id", "agent__id", "agent__assignment_id", "arguments", "usage", "result")
        .filter(
            pk__in=chosen,
            agent__assignment__project=project,
            state="completed",
            completed_at__lte=as_of,
        )
        .exclude(agent__assignment__in=context_graph.final_assignments(project))
        .order_by("pk")
    )
    prior_ids = {
        pk for member in by_id.values() for pk in member.get("previous_failure_receipts", [])
    }
    preceding = {
        (agent, str(pk)): {
            "receipt": str(pk),
            "tool": tool,
            "tool_call_id": call_id,
            "error_type": kind,
            "submitted_arguments": trace_payloads.scrub(arguments, preserve_json_text=True),
            **validation_fields(details),
            **({"error": trace_payloads.scrub(error[:800])} if isinstance(error, str) else {}),
        }
        for agent, pk, tool, call_id, kind, error, arguments, details in ResearchAction.objects.filter(
            pk__in=prior_ids,
            agent__assignment__project=project,
            state="failed",
            completed_at__lt=as_of,
        ).values_list(
            "agent_id",
            "pk",
            "tool",
            "request_key",
            "result__type",
            "result__error",
            "arguments",
            "result__details",
        )
    }
    cases = []
    for record in records:
        item = by_id[str(record.pk)]
        args = record.arguments
        header = args.get("request") or {}
        tail = args.get("appended")
        messages = tools = None
        if (
            isinstance(args.get("messages"), list)
            and isinstance(args.get("tools"), list)
            and all(
                isinstance(schema, dict) and isinstance(schema.get("function"), dict)
                for schema in args["tools"]
            )
        ):
            messages, tools = args["messages"], args["tools"]
        if (
            isinstance(tail, list)
            and isinstance(header, dict)
            and isinstance(header.get("messages"), int)
        ):
            prefix_length = header["messages"] - len(tail)
            if prefix_length >= 0:
                history = (
                    record.agent.messages[:prefix_length] + tail
                    if header.get("extends_transcript")
                    else tail
                )
                if context_graph.fingerprint(history) == header.get("fingerprint"):
                    definitions = (
                        record.agent.actions.filter(
                            arguments__request__tools_fingerprint=header.get("tools_fingerprint"),
                            arguments__request__has_key="tool_definitions",
                        )
                        .values_list("arguments__request__tool_definitions", flat=True)
                        .first()
                    )
                    if definitions is None:
                        definitions = research_catalogue.definitions(record.agent)
                    if context_graph.fingerprint(definitions) == header.get("tools_fingerprint"):
                        messages, tools = history, definitions
        if messages is None and item["span_id"]:
            for span in otel_collector.trace_evidence_spans(
                project, item["trace_id"], span_id=item["span_id"]
            ):
                attrs = span.attributes or {}
                captured = attrs.get("inputs")
                if isinstance(captured, str):
                    try:
                        captured = json.loads(captured)
                    except ValueError:
                        continue
                if (
                    attrs.get("research.action.id") == str(record.pk)
                    and isinstance(captured, dict)
                    and isinstance(captured.get("messages"), list)
                    and isinstance(captured.get("tools"), list)
                ):
                    messages, tools = captured["messages"], captured["tools"]
        if not messages:
            raise InputValidationError(
                f"Model call {record.pk} has no complete verified request and tool schema. Select another observed call."
            )
        cases.append(
            {
                "trace_id": item["trace_id"],
                "conversation_id": str(record.agent.assignment_id),
                "source_model_action": str(record.pk),
                **(
                    {
                        "previous_failure_receipts": item["previous_failure_receipts"],
                        "preceding_failures": [
                            preceding[record.agent_id, pk]
                            for pk in item["previous_failure_receipts"]
                            if (record.agent_id, pk) in preceding
                        ],
                    }
                    if item.get("previous_failure_receipts")
                    else {}
                ),
                "input": {"messages": messages, "tools": tools},
                "output": {k: record.result[k] for k in ("text", "calls") if k in record.result},
                "tool_execution_receipts": tool_outcomes(
                    project,
                    [
                        (
                            record.pk,
                            record.agent_id,
                            record.agent.assignment_id,
                            record.result.get("calls"),
                        )
                    ],
                    as_of,
                    include_errors=True,
                ),
                "tool_contract_checks": call_contracts(record.result.get("calls"), tools),
                "served_model": record.usage.get("served_model"),
            }
        )
        case = cases[-1]
        receipts = [r["receipt"] for r in case["tool_execution_receipts"] if r.get("receipt")]
        case["evidence"] = {
            "as_of": as_of.isoformat(),
            "source": f"research_action:{record.pk}",
            "request_digest": context_graph.fingerprint(case["input"]),
            "observed_response_digest": context_graph.fingerprint(case["output"])
            if case["output"]
            else None,
            "tool_schema_digest": context_graph.fingerprint(tools),
            "tool_receipts": receipts,
            "tool_calls_digest": context_graph.fingerprint(case["output"]["calls"])
            if isinstance(case["output"].get("calls"), list)
            else None,
            "supports": {
                "inspect_request": True,
                "inspect_observed_response": bool(case["output"]),
                "inspect_tool_execution": bool(receipts),
                "replay_environment": False,
                "verified_supervision": False,
            },
            "executable_environment": None,
            "verified_training_target": None,
        }
    if len(cases) != len(chosen):
        raise InputValidationError("Some selected model calls are unavailable in this project")
    return cases


def assignment_boundaries(project, spans):
    references = defaultdict(set)
    for trace_id, span_id, parent_id, attributes in spans:
        try:
            assignment = UUID(str(attributes["research.assignment.id"]))
        except (KeyError, ValueError):
            continue
        references[assignment].update(((trace_id, span_id), (trace_id, parent_id)))
    if not references:
        return []
    boundaries = []
    leads = (
        ResearchAgent.objects.filter(
            assignment__project=project, assignment_id__in=references, parent__isnull=True
        )
        .values_list("assignment_id", "assignment__trace_context", "pk", "role", "model")
        .order_by("assignment_id", "pk")
    )
    for assignment, context, agent, role, model in leads:
        parts = (context or {}).get("traceparent", "").split("-")
        if len(parts) != 4 or (parts[1], parts[2]) not in references[assignment]:
            continue
        boundaries.append(
            {
                "trace_id": parts[1],
                "span_id": parts[2],
                "assignment": str(assignment),
                "agent": str(agent),
                "role": role,
                "configured_model": model,
            }
        )
    return boundaries


def delivery_model_calls(project, deliveries, openings):
    matched = defaultdict(list)
    keys = {
        (a["agent_id"], a["request_key"]): (opening["created_at"], a["completed_at"])
        for a in deliveries
        if type(a["result__request"]) is int
        and (opening := openings.get(a["result__request"]))
        and opening["assignment_id"] == a["agent__assignment_id"]
        and opening["created_at"] <= a["completed_at"]
    }
    if not keys:
        return matched
    filters = Q()
    for agent, key in keys:
        filters |= Q(
            agent_id=agent, result__calls__contains=[{"id": key, "function": {"name": "finish"}}]
        )
    calls = (
        ResearchAction.objects.filter(
            filters,
            agent__assignment__project=project,
            tool="model",
            state="completed",
            completed_at__gte=min(a for a, _ in keys.values()),
            completed_at__lte=max(b for _, b in keys.values()),
        )
        .annotate(
            finish_ids=Func(
                "result",
                Value('$.calls[*] ? (@.function.name == "finish").id'),
                function="jsonb_path_query_array",
                output_field=JSONField(),
            )
        )
        .values_list("pk", "agent_id", "completed_at", "usage__served_model", "finish_ids")
    )
    for pk, agent, stamp, served, call_ids in calls:
        for key in (k for k in call_ids if isinstance(k, str)):
            bounds = keys.get((agent, key))
            if bounds and bounds[0] <= stamp <= bounds[1]:
                served = served.strip() if isinstance(served, str) else None
                route = model_registry.MODELS_BY_NAME.get(served)
                matched[agent, key].append(
                    {
                        "action": f"research_action:{pk}",
                        "served_model": route.slug if route and route.slug else served,
                    }
                )
    return matched


def request_outcomes(
    project,
    boundaries,
    offset=0,
    limit=12,
    *,
    start=None,
    end=None,
    contents=False,
    completion=None,
    include_tool_outcomes=False,
    summarize=False,
):
    native = boundaries is None
    traces = {b["assignment"]: b["trace_id"] for b in boundaries or ()}
    if not native and not traces:
        return {"request_outcomes": [], "next_request_offset": None}
    finished = ResearchAction.objects.filter(
        agent__assignment__project=project,
        agent__parent__isnull=True,
        state="completed",
        tool="finish",
        completed_at__isnull=False,
        result__has_key="request",
    )
    if not native:
        finished = finished.filter(agent__assignment_id__in=traces)
    if start is not None:
        finished = finished.filter(completed_at__gte=start)
    if completion is not None:
        finished = finished.filter(pk=completion)
    if end is not None:
        finished = finished.filter(completed_at__lt=end)
    selected = (
        finished.exclude(agent__assignment_id__in=context_graph.final_assignments(project))
        .order_by("completed_at", "pk")
        .values(
            "pk",
            "agent_id",
            "request_key",
            "agent__assignment_id",
            "completed_at",
            "result__request",
            "agent__assignment__trace_context",
            "result__outcome",
            "result__delivery",
            *(["result__summary"] if contents else []),
        )
    )
    if summarize:
        observed, coverage = Counter(), Counter()
        for page in batched(selected.iterator(chunk_size=256), 256, strict=False):
            for result in delivery_page(project, page, traces, native, contents, start, end, False):
                issuer = result["delivery_model"]
                coverage[issuer["status"]] += 1
                if issuer["status"] == "observed":
                    observed[issuer["served_model"]] += 1
        return {
            "completed_requests": sum(coverage.values()),
            "by_attribution": dict(coverage),
            "by_served_model": dict(observed),
        }
    actions = list(selected[offset : offset + limit + 1])
    return {
        "request_outcomes": delivery_page(
            project, actions[:limit], traces, native, contents, start, end, include_tool_outcomes
        ),
        "next_request_offset": offset + limit if len(actions) > limit else None,
    }


def delivery_page(project, page, traces, native, contents, start, end, include_tool_outcomes):
    ids = {r["result__request"] for r in page if type(r["result__request"]) is int}
    openings = {
        entry["pk"]: entry
        for entry in (
            ResearchEvent.objects.filter(
                pk__in=ids, assignment__project=project, kind__in=("request_received", "resumed")
            )
            .exclude(kind="resumed", payload__has_key="automatic")
            .values(
                "pk",
                "assignment_id",
                "created_at",
                *(["payload__instructions"] if contents else []),
            )
        )
    }
    delivery_calls = delivery_model_calls(project, page, openings)
    executions = defaultdict(list)
    if include_tool_outcomes:
        model_ids = [
            items[0]["action"].split(":")[1] for items in delivery_calls.values() if len(items) == 1
        ]
        calls = ResearchAction.objects.filter(
            agent__assignment__project=project, pk__in=model_ids
        ).values_list("pk", "agent_id", "agent__assignment_id", "result__calls")
        for receipt in tool_outcomes(project, calls, end, include_errors=True):
            executions["research_action:" + receipt["action"]].append(receipt)
    results = []
    for action in page:
        request = action["result__request"]
        assignment = action["agent__assignment_id"]
        if type(request) is not int or request not in openings or not action["result__outcome"]:
            continue
        opening = openings[request]
        opened = opening["created_at"]
        if opening["assignment_id"] != assignment or opened > action["completed_at"]:
            continue
        parts = (action["agent__assignment__trace_context"] or {}).get("traceparent", "").split("-")
        trace_id = traces.get(str(assignment)) or (parts[1] if len(parts) == 4 else "")
        candidates = delivery_calls[action["agent_id"], action["request_key"]]
        results.append(
            {
                "action": f"research_action:{action['pk']}",
                "trace_id": trace_id,
                "assignment": f"research_assignment:{assignment}",
                "request_event": request,
                "opened_at": opened.isoformat(),
                "completed_at": action["completed_at"].isoformat(),
                "outcome": action["result__outcome"],
                "delivery": action["result__delivery"],
                **(
                    {
                        "issuing_call_tool_outcomes": executions[candidates[0]["action"]]
                        if len(candidates) == 1
                        else None
                    }
                    if include_tool_outcomes
                    else {}
                ),
                "delivery_model": {
                    "status": "ambiguous"
                    if len(candidates) > 1
                    else (
                        "observed" if candidates and candidates[0]["served_model"] else "unknown"
                    ),
                    **(candidates[0] if len(candidates) == 1 else {"served_model": None}),
                },
                **(
                    {"input": opening["payload__instructions"], "output": action["result__summary"]}
                    if contents
                    else {
                        "read": {
                            **(
                                {
                                    "operation": "inspect_workload",
                                    "service": RESEARCH_SERVICE,
                                    "view": "completed_requests",
                                    **(
                                        {"include_tool_outcomes": True}
                                        if include_tool_outcomes
                                        else {}
                                    ),
                                    "start": start.isoformat(),
                                    "end": end.isoformat(),
                                }
                                if native
                                else {
                                    "operation": "inspect_trace_evidence",
                                    "trace_id": trace_id,
                                    "field": "request_outcomes",
                                }
                            ),
                            "completion": str(action["pk"]),
                        }
                    }
                ),
            }
        )
    return results


def visible_request_outcomes(caller, result):
    outcomes = result.get("request_outcomes")
    if not outcomes:
        return result
    ids = {r["assignment"].removeprefix("research_assignment:") for r in outcomes}
    visible = set(
        map(
            str,
            ResearchAssignment.objects.filter(project=caller.project, pk__in=ids)
            .exclude(pk__in=context_graph.final_assignments(caller.project))
            .values_list("pk", flat=True),
        )
    )
    return {
        **result,
        "request_outcomes": [
            r for r in outcomes if r["assignment"].removeprefix("research_assignment:") in visible
        ],
    }
