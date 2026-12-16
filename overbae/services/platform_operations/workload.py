from collections import Counter, defaultdict
from datetime import timedelta
from itertools import islice
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field

from overbae.core.errors import InputValidationError
from overbae.services import agent_mcp, otel_collector, trace_models
from overbae.services.agents import product_comparisons, receipts
from overbae.services.datasets import rows, store
from overbae.services.platform_operations import preparation, records
from overbae.services.platform_operations.contracts import (
    ActionID,
    Arguments,
    CellID,
    Operation,
    Result,
)
from overbae.services.research_contract import TOOLS as RESEARCH_TOOLS
from overbae.services.research_contract import ResearchCalls


class ToolOutcome(Arguments):
    tool: str | None = Field(default=None, min_length=1, max_length=128)
    state: Literal["completed", "failed", "denied", "unknown"]
    current_argument_status: Literal["accepted", "rejected"] | None = Field(
        default=None,
        description="Select recorded calls that pass or fail the current native parser. Use with registered_diagnostics_only. Completed, currently accepted calls provide candidate controls for the same behavior.",
    )
    error_type: str | None = Field(default=None, max_length=128)
    diagnostic: str | None = Field(
        default=None,
        pattern=r"^[0-9a-f]{64}$",
        description="Use the diagnostic fingerprint for this specific validator failure, or its category for the whole error message.",
    )
    after_diagnostic: str | None = Field(
        default=None,
        pattern=r"^[0-9a-f]{64}$",
        description="Select a completed call whose input directly observes this diagnostic, including a different next tool. This records sequence, not whether the original problem was resolved.",
    )
    immediately_after_failure: bool = Field(
        default=False,
        description="Select successful executions of the same tool following a directly observed failed call in the model's input. These are examples of recovery in context.",
    )


class Workload(Arguments):
    view: Literal["overview", "completed_requests", "delivery_attribution"] = Field(
        default="overview",
        description="For the native research service, delivery_attribution counts every completed request by observed serving model and attribution status in the selected window. completed_requests pages the delivery records directly, including the provider that issued the finish call when verified. Both delivery views take the native service and time window. Use overview for role, action_tool, stage, capability, environment or signal filters.",
    )
    completion: UUID | None = Field(
        default=None,
        description="Exact native completion to reopen in the completed_requests view.",
    )
    service: str = Field(
        default="", max_length=255, description="Exact service; omit to discover recorded services."
    )
    capability: str = Field(default="", max_length=128)
    stage: str = Field(
        default="",
        max_length=255,
        description="Exact name of a run, turn or model stage returned by workload discovery.",
    )
    role: str = Field(
        default="", max_length=128, description="Exact actor role from model_call_scopes."
    )
    action_tool: str = Field(
        default="", max_length=128, description="Exact invocation type from model_call_scopes."
    )
    offset: int = Field(
        default=0, ge=0, description="Assignment example offset for a role and action_tool read."
    )
    limit: int = Field(
        default=8, ge=1, le=32, description="Distinct assignment examples on a role-scoped read."
    )
    outcome: ToolOutcome | None = Field(
        default=None,
        description="Select one measured tool/state/error_type group from tool_outcomes for paging or capturing exact model calls. Copy its outcome object. Omit tool or error_type for all matches.",
    )
    include_tool_outcomes: bool = Field(
        default=False,
        description="For a role and model operation, measure executed tool outcomes and exact failure diagnostics by distinct affected assignments. Follow next_diagnostic_offset for additional causes. Capture matching model actions to inspect failures and successful controls.",
    )
    registered_diagnostics_only: bool = Field(
        default=False,
        description="For a current research-agent improvement, limit failure diagnostics to tools still registered in the native or project MCP catalogue. current_argument_status checks failed calls against today's parser. Each recovery has its own current_argument_status and currently_accepted_assignments when checked. Historical completions rejected today are unsuitable as current targets. Historical call counts are preserved. Catalogue membership does not establish role permission or unchanged behavior.",
    )
    signal_selection: ActionID | None = Field(
        default=None,
        description="Receipt from inspect_signals. Compare the selected traces to the role-scoped call population. Signal membership is an exposure marker, not a correction label.",
    )
    environment: str = Field(default="", max_length=255)
    days: int = Field(
        default=7,
        ge=1,
        le=31,
        description="Rolling window ending at the triggering event; omit absolute dates for recent traffic.",
    )
    start: AwareDatetime | None = None
    end: AwareDatetime | None = None


class WorkloadResult(Result):
    service: str | None = None
    stage: str | None = None
    baseline_evidence: dict | None = None
    trace_baseline_model: str | None = None
    services: list[str] | None = None
    complete: bool | None = None
    request_count: int | None = None


def summarize(rows, args, members=None):
    boundaries = set()
    attempts = {}
    model_stages = defaultdict(Counter)
    tagged_traces = defaultdict(list)
    parents = {}
    excluded = set()
    examples = []
    requested = Counter()
    served = Counter()
    stage_names = Counter()
    deliveries = set()
    for key, span in rows.items():
        attrs = span.get("attributes") or {}
        parent = span.get("parentSpanId")
        if parent:
            parents[key] = (key[0], parent)
        if attrs.get("overmind.orchestration.kind") or attrs.get("research.agent.role") in {
            "grader",
            "evaluator",
            "coordinator",
        }:
            excluded.add(key)
        if str(attrs.get("overmind.delivery", "")).lower() == "true":
            deliveries.add(key)
        if attrs.get("overmind.unit_kind") in {"turn", "run"}:
            stage_names[span["name"]] += 1
            if (not args.stage or span["name"] == args.stage) and (
                not args.capability or attrs.get("overmind.capability.id") == args.capability
            ):
                boundaries.add(key)
        request = attrs.get("gen_ai.request.model") or attrs.get("genai.model")
        response = attrs.get("gen_ai.response.model") or attrs.get("genai.response.model")
        if (
            request
            or response
            or attrs.get("gen_ai.operation.name") in {"chat", "generate_content", "text_completion"}
        ):
            attempts[key] = (request, response, span.get("statusCode") != 2)

    def lineage(key):
        seen = set()
        while key and key not in seen:
            seen.add(key)
            yield key
            key = parents.get(key)

    groups = defaultdict(list)
    unmatched = 0
    delivered = {next((k for k in lineage(d) if k in attempts), None) for d in deliveries}
    for key, (request, response, success) in attempts.items():
        path = list(lineage(key))
        if excluded.intersection(path):
            continue
        boundary = next((k for k in path if k in boundaries), None)
        if not (
            (not args.stage or boundary or rows[key]["name"] == args.stage)
            and (
                not args.capability
                or any(
                    rows.get(k, {}).get("attributes", {}).get("overmind.capability.id")
                    == args.capability
                    for k in path
                )
            )
        ):
            continue
        model_stages[rows[key]["name"]][response or request or "unknown"] += 1
        if success:
            tagged_traces[key[0]].append((key, request, response))
        if boundary is None:
            unmatched += 1
        else:
            groups[boundary].append((key, response, success))
        if request:
            requested[request] += 1
        if response:
            served[response] += 1
        if len(examples) < 8:
            examples.append(
                {"trace_id": key[0], "span_id": key[1], "requested": request, "served": response}
            )
    routes = Counter()
    unknown = ambiguous = 0
    for boundary in boundaries:
        if excluded.intersection(lineage(boundary)):
            continue
        calls = [v for v in groups[boundary] if v[2]]
        final = [v for v in calls if v[0] in delivered or v[0] == boundary]
        identities = {v[1] for v in final}
        if not identities or None in identities:
            unknown += 1
        elif len(identities) > 1:
            ambiguous += 1
        else:
            route = identities.pop()
            routes[route] += 1
            if members is not None:
                members.append(
                    {
                        "trace_id": boundary[0],
                        "span_id": boundary[1],
                        "served_model": route,
                        "delivery_spans": sorted(v[0][1] for v in final),
                    }
                )
    tagged_models = Counter()
    evidence = Counter()
    incomplete = 0
    tagged_members = []
    for trace_id, calls in tagged_traces.items():
        identities = {served or requested for _, requested, served in calls}
        if len(identities) != 1 or None in identities:
            incomplete += 1
            continue
        (model,) = identities
        confirmed = all(served for _, _, served in calls)
        basis = "provider_response" if confirmed else "model_tag"
        tagged_models[model] += 1
        evidence[basis] += 1
        tagged_members.append(
            {
                "trace_id": trace_id,
                "span_id": min(k[1] for k, _, _ in calls),
                "model": model,
                "basis": basis,
            }
        )
    if members is not None and not boundaries:
        members.extend(tagged_members)
    return {
        "model_stages": dict(model_stages),
        "tagged_traces_by_model": dict(tagged_models),
        "trace_model_evidence": dict(evidence),
        "ambiguous_or_unknown_model_traces": incomplete,
        "request_count": sum(routes.values()) + unknown + ambiguous,
        "matched_attempts": sum(map(len, groups.values())),
        "requests_by_served_model": dict(routes),
        "unknown_requests": unknown,
        "ambiguous_requests": ambiguous,
        "unmatched_model_attempts": unmatched,
        "requested_model_attempts": dict(requested),
        "served_model_attempts": dict(served),
        "observed_boundary_names": dict(stage_names.most_common(20)),
        "examples": examples,
    }


def inspect(caller, args):
    if args.role and args.action_tool and args.stage == f"{args.role}/{args.action_tool}":
        args = args.model_copy(update={"stage": ""})
    if args.outcome and not args.role:
        raise InputValidationError(
            "Choose a model-call role and operation to measure its tool outcomes"
        )
    if (
        args.outcome
        and args.outcome.current_argument_status
        and (
            not args.registered_diagnostics_only
            or (
                caller.task
                and caller.task.grant.get("operations") is not None
                and "check_research_tool_arguments" not in caller.task.grant["operations"]
            )
        )
    ):
        raise InputValidationError(
            "Filtering current argument status requires registered diagnostics and current parser access"
        )
    if args.signal_selection and (not args.role or not caller.task):
        raise InputValidationError("Use an authorized signal receipt with a scoped model-call read")
    if bool(args.role) != bool(args.action_tool) or (
        args.role
        and (
            args.service != trace_models.RESEARCH_SERVICE
            or args.stage
            or args.environment
            or args.capability
        )
    ):
        raise InputValidationError(
            "Use a discovered role and action_tool together in their service scope"
        )
    if args.view in {"completed_requests", "delivery_attribution"}:
        if args.service != trace_models.RESEARCH_SERVICE:
            raise InputValidationError(
                f"{args.view} requires service {trace_models.RESEARCH_SERVICE}"
            )
        if args.role or args.stage or args.capability or args.environment or args.signal_selection:
            raise InputValidationError(
                f"{args.view} covers whole-service deliveries. Use view=overview for a filtered workload."
            )
    if args.completion and (args.view != "completed_requests" or args.offset):
        raise InputValidationError(
            "An exact completion requires view=completed_requests and offset zero"
        )
    if args.registered_diagnostics_only and not (
        args.include_tool_outcomes and args.role and args.action_tool
    ):
        raise InputValidationError(
            "Select a research role and action_tool with include_tool_outcomes"
        )
    if not args.service:
        services = otel_collector.list_services(caller.project.pk)
        end_offset = args.offset + args.limit
        return {
            "services": services[args.offset : end_offset],
            "next_offset": end_offset if end_offset < len(services) else None,
        }
    end = args.end or caller.as_of
    start = args.start or end - timedelta(days=args.days)
    if start >= end or end > caller.as_of or end - start > timedelta(days=31):
        raise InputValidationError(
            f"Select an interval of at most 31 days ending by {caller.as_of.isoformat()}, or supply days alone"
        )
    if args.view == "delivery_attribution":
        if args.offset or args.include_tool_outcomes:
            raise InputValidationError(
                "Delivery attribution covers all visible completions. Use completed_requests for individual tool receipts."
            )
        return {
            "service": args.service,
            "view": args.view,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "delivery_attribution": trace_models.request_outcomes(
                caller.project, None, start=start, end=end, summarize=True
            ),
        }
    if args.view == "completed_requests":
        page = trace_models.request_outcomes(
            caller.project,
            None,
            args.offset,
            args.limit,
            start=start,
            end=end,
            contents=bool(args.completion),
            include_tool_outcomes=args.include_tool_outcomes,
            completion=args.completion,
        )
        return {
            "service": args.service,
            "view": args.view,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "completion": str(args.completion) if args.completion else None,
            "read_attribution": {
                "operation": "inspect_workload",
                "service": args.service,
                "view": "delivery_attribution",
                "start": start.isoformat(),
                "end": end.isoformat(),
            },
            "more_request_outcomes": page["next_request_offset"] is not None,
            **page,
        }
    roles = {}
    if args.service == trace_models.RESEARCH_SERVICE and not (
        args.stage or args.environment or args.capability
    ):
        roles = trace_models.research_model_calls(
            caller.project,
            start,
            end,
            args.role,
            args.action_tool,
            args.include_tool_outcomes or args.outcome is not None,
            check_current_arguments=args.registered_diagnostics_only
            and (
                caller.task is None
                or caller.task.grant.get("operations") is None
                or "check_research_tool_arguments" in caller.task.grant["operations"]
            ),
        )
        if args.include_tool_outcomes and not args.role:
            return {"service": args.service, **roles}
        if args.role:
            members = roles.pop("members")
            models = roles["served_model_attempts"]
            incumbent = next(iter(models)) if len(models) == 1 and members else None
            routing = trace_models.research_routing(args.role, args.action_tool)
            if "new_assignment_model" in routing:
                routing["matches_observed_model"] = (
                    routing["new_assignment_model"] == incumbent if incumbent else None
                )
            executions = roles.pop("executions")
            measured = {}
            if args.include_tool_outcomes:
                groups = trace_models.behavior_population(executions)
                measured["observed_recoveries"] = [
                    {
                        "outcome": {
                            "tool": group["outcome"]["tool"],
                            "state": "completed",
                            "immediately_after_failure": True,
                        },
                        "calls": group["immediately_after_failure"],
                        "assignments": group["recovery_assignments"],
                    }
                    for group in groups
                    if group.get("immediately_after_failure")
                ]
                measured["tool_outcomes"] = groups
                diagnostics = trace_models.failure_diagnostics(executions)
                catalogue = dict.fromkeys(RESEARCH_TOOLS, "native")
                catalogue.update(dict.fromkeys(agent_mcp.names(caller.project.pk), "project_mcp"))
                for group in [*groups, *diagnostics]:
                    group["current_tool_catalogue"] = catalogue.get(
                        group["outcome"]["tool"], "absent"
                    )
                if args.registered_diagnostics_only:
                    diagnostics = [
                        g for g in diagnostics if g["current_tool_catalogue"] != "absent"
                    ]
                measured["failure_diagnostics"] = diagnostics[
                    args.offset : args.offset + args.limit
                ]
                measured["diagnostic_groups"] = len(diagnostics)
                measured["next_diagnostic_offset"] = (
                    args.offset + args.limit
                    if len(diagnostics) > args.offset + args.limit
                    else None
                )
            scoped = members
            if args.outcome:
                target = args.outcome.model_dump(exclude_none=True)
                criteria = {
                    k: v
                    for k, v in target.items()
                    if k not in ("immediately_after_failure", "after_diagnostic", "diagnostic")
                }
                prior_ids = (
                    {
                        item["receipt"]
                        for item in executions
                        if args.outcome.after_diagnostic
                        in (item.get("diagnostic"), item.get("category"))
                    }
                    if args.outcome.after_diagnostic
                    else None
                )
                recovery = args.outcome.immediately_after_failure or prior_ids is not None
                matches = defaultdict(list)
                for item in executions:
                    if args.outcome.diagnostic and args.outcome.diagnostic not in (
                        item.get("diagnostic"),
                        item.get("category"),
                    ):
                        continue
                    if not all(item.get(k) == v for k, v in criteria.items()):
                        continue
                    link = (
                        "previous_failures"
                        if args.outcome.immediately_after_failure
                        else "preceding_failures"
                    )
                    prior = set(item.get(link, []))
                    if prior_ids is not None:
                        prior.intersection_update(prior_ids)
                    if not recovery or prior:
                        matches[item["action"]].append(prior)
                scoped = [
                    {
                        **member,
                        **(
                            {
                                "previous_failure_receipts": sorted(
                                    {
                                        receipt
                                        for prior in matches[member["action"]]
                                        for receipt in prior
                                    }
                                )
                            }
                            if recovery
                            else {}
                        ),
                    }
                    for member in members
                    if member["action"] in matches
                ]
                measured["outcome"] = target
            if caller.action:
                caller.action.retained = {"requests": scoped}
            exposure = {}
            if args.signal_selection:
                signal = receipts.authorized_read(caller.task, args.signal_selection)
                if signal.operation != "inspect_signals" or "trace_ids" not in signal.retained:
                    raise InputValidationError("Select an originating signal-collection receipt")
                selected = set(signal.retained["trace_ids"])
                linked = {m["trace_id"] for m in members if m["trace_id"]}
                groups = {}
                for name, ids in (
                    ("with_selected_signal", selected & linked),
                    ("without_selected_signal", linked - selected),
                ):
                    calls = [m for m in members if m["trace_id"] in ids]
                    samples = {
                        m["assignment"]: m for m in sorted(calls, key=lambda m: m["stored_request"])
                    }
                    groups[name] = {
                        "calls": len(calls),
                        "traces": len(ids),
                        "assignments": len(samples),
                        "examples": list(samples.values())[:4],
                    }
                exposure = {
                    "signal_exposure": {
                        "selection": str(signal.pk),
                        "selection_complete": signal.result.get("complete"),
                        "unmatched_signal_traces": len(selected - linked),
                        "calls_without_trace": sum(not m["trace_id"] for m in members),
                        **groups,
                    }
                }
            examples = {}
            for member in scoped:
                key = member["assignment"]
                if key not in examples or (
                    member["stored_request"] and not examples[key]["stored_request"]
                ):
                    examples[key] = member
            ordered = sorted(
                examples.values(), key=lambda r: (not r["stored_request"], r["assignment"])
            )
            end_offset = args.offset + args.limit
            return {
                **measured,
                **roles,
                "routing": routing,
                **({"selection": str(caller.action.pk)} if caller.action else {}),
                **exposure,
                "role": args.role,
                "action_tool": args.action_tool,
                "service": args.service,
                "stage": f"{args.role}/{args.action_tool}",
                "start": start.isoformat(),
                "end": end.isoformat(),
                "complete": True,
                "incumbent": {
                    "status": "observed" if incumbent else "mixed" if models else "unknown",
                    "model": incumbent,
                    "unit": "role_operation",
                    "as_of": end.isoformat(),
                    "identified_calls": sum(models.values()),
                    "unattributed_calls": roles["unknown_served_model_calls"],
                    "last_observed": roles["last_provider_observation"],
                },
                "trace_baseline_model": incumbent,
                "trace_baseline_basis": "role_operation_provider" if incumbent else None,
                "baseline_evidence": {
                    "model": incumbent,
                    "scope": "provider-identified calls for the selected role and operation",
                    "unattributed_calls": roles["unknown_served_model_calls"],
                    "trace_linked_calls": sum(bool(m["span_id"]) for m in members),
                    "stored_requests": sum(m["stored_request"] for m in members),
                },
                "examples": ordered[args.offset : end_offset],
                "distinct_assignments": len(ordered),
                "next_offset": end_offset if end_offset < len(ordered) else None,
                **(
                    {
                        "capture": {
                            "operation": "capture_selection",
                            "parameters": {
                                "selection": str(caller.action.pk),
                                "model_actions": [
                                    m["action"]
                                    for m in ordered[args.offset : end_offset]
                                    if m["stored_request"]
                                ],
                            },
                        }
                    }
                    if caller.action
                    and any(m["stored_request"] for m in ordered[args.offset : end_offset])
                    else {}
                ),
            }
    filters = {
        "service_name": args.service,
        "start_time_ns__gte": int(start.timestamp() * 1_000_000_000),
        "start_time_ns__lte": int(end.timestamp() * 1_000_000_000) - 1,
    }
    cursor = ""
    rows = {}
    pages_scanned = 0
    for _ in range(64):
        pages_scanned += 1
        page = otel_collector.list_trace_page(
            caller.project.pk,
            filters=filters,
            page_size=100,
            page_token=cursor,
            all_spans=True,
            workload_identity_only=True,
            ordering="start_time_ns",
        )
        for row in page.get("rows", []):
            span = row["span"]
            if (
                args.environment
                and (span.get("resourceAttributes") or {}).get("deployment.environment.name")
                != args.environment
            ):
                continue
            # The scan needs identifiers and classification, never full tool or model payloads.
            attrs = span.get("attributes") or {}
            request, response = trace_models.identities(attrs)
            attrs = {
                k: attrs[k]
                for k in (
                    "gen_ai.operation.name",
                    "overmind.unit_kind",
                    "overmind.capability.id",
                    "research.agent.role",
                    "research.assignment.id",
                    "overmind.orchestration.kind",
                    "overmind.delivery",
                )
                if k in attrs
            }
            if request:
                attrs["gen_ai.request.model"] = request
            if response:
                attrs["gen_ai.response.model"] = response
            rows[(span["traceId"], span["spanId"])] = {
                "name": span["name"],
                "parentSpanId": span.get("parentSpanId"),
                "statusCode": span.get("statusCode", 0),
                "attributes": attrs,
            }
        cursor = page.get("nextPageToken") or ""
        if not cursor:
            break
    boundaries = trace_models.assignment_boundaries(
        caller.project,
        (
            (trace_id, span_id, span["parentSpanId"], span["attributes"])
            for (trace_id, span_id), span in rows.items()
        ),
    )
    configured = Counter(
        item["configured_model"] for item in boundaries if item["configured_model"]
    )
    members = []
    result = summarize(rows, args, members)
    if caller.action and not cursor:
        caller.action.retained = {
            "requests": sorted(members, key=lambda m: (m["trace_id"], m["span_id"]))
        }
    missing = []
    subintervals = []
    if cursor:
        missing.append("complete_scan")
        midpoint = start + (end - start) / 2
        if start < midpoint < end:
            scope = args.model_dump(
                mode="json", exclude_defaults=True, exclude={"start", "end", "days"}
            )
            subintervals = [
                {**scope, "start": left.isoformat(), "end": right.isoformat()}
                for left, right in ((start, midpoint), (midpoint, end))
            ]
    if not result["observed_boundary_names"]:
        missing.append("instrumented_request_boundary")
    if not result["served_model_attempts"]:
        missing.append("provider_response_model")
    tagged = result["tagged_traces_by_model"]
    tagged_baseline = (
        next(iter(tagged))
        if not cursor and len(tagged) == 1 and not result["ambiguous_or_unknown_model_traces"]
        else None
    )
    linked = {}
    if boundaries and not (args.stage or args.capability):
        page = trace_models.request_outcomes(
            caller.project,
            boundaries,
            offset=args.offset,
            limit=args.limit,
            start=start,
            end=end,
        )
        linked = {
            "request_outcomes": page["request_outcomes"],
            "more_request_outcomes": page["next_request_offset"] is not None,
            "next_request_offset": page["next_request_offset"],
        }
    if args.service == trace_models.RESEARCH_SERVICE and not (
        args.stage or args.capability or args.environment
    ):
        linked["read_attribution"] = {
            "operation": "inspect_workload",
            "service": args.service,
            "view": "delivery_attribution",
            "start": start.isoformat(),
            "end": end.isoformat(),
        }
        linked["read_completed_requests"] = {
            "service": args.service,
            "view": "completed_requests",
            "start": start.isoformat(),
            "end": end.isoformat(),
        }
    return {
        "assignment_leads_by_configured_model": dict(configured),
        "assignment_count": len({item["assignment"] for item in boundaries}),
        "assignment_examples": boundaries[:8],
        **roles,
        **linked,
        **result,
        "trace_baseline_model": tagged_baseline,
        "trace_baseline_basis": (
            "model_tag" if result["trace_model_evidence"].get("model_tag") else "provider_response"
        )
        if tagged_baseline
        else None,
        **(otel_collector.service_scope(caller.project.pk, args.service) if not rows else {}),
        "service": args.service,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "baseline_evidence": {
            "model": tagged_baseline,
            "configured_leads_differ": bool(
                tagged_baseline and set(configured) - {tagged_baseline}
            ),
            "request_boundaries_observed": bool(result["observed_boundary_names"]),
            "missing": missing,
            **({"subinterval_reads": subintervals} if subintervals else {}),
            **(
                {
                    "stage_reads": [
                        {
                            **args.model_dump(mode="json", exclude_defaults=True),
                            "start": start.isoformat(),
                            "end": end.isoformat(),
                            "stage": name,
                        }
                        for name in sorted(result["model_stages"])
                    ]
                }
                if not cursor and not args.stage and result["model_stages"]
                else {}
            ),
            "requires_new_telemetry": bool(
                not cursor
                and rows
                and not tagged_baseline
                and (not result["observed_boundary_names"] or not result["served_model_attempts"])
            ),
            "scope": args.stage
            or (
                "observed inference stages" if not result["request_count"] else "request boundaries"
            ),
        },
        "scanned_spans": len(rows),
        "source_pages_scanned": pages_scanned,
        "stage": args.stage,
        "capability": args.capability,
        "environment": args.environment,
        "complete": not cursor,
        "baseline_verified": bool(
            len(result["requests_by_served_model"]) == 1
            and result["request_count"]
            and not cursor
            and not any(
                result[k]
                for k in ("unknown_requests", "ambiguous_requests", "unmatched_model_attempts")
            )
        ),
    }


class CheckedCalls(Result):
    checks: list[dict]


def check_arguments(caller, args):
    return {"checks": [trace_models.current_call_contract(c.tool, c.arguments) for c in args.calls]}


class CapturedCalls(Arguments):
    cell: CellID
    tool: str = Field(min_length=1, max_length=128)
    state: Literal["completed", "failed", "denied", "unknown"]
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=24, ge=1, le=100)


def matching_calls(cell, args):
    columns = ["conversation_id", "source_model_action", "output", "tool_execution_receipts"]
    for index, row in enumerate(store.iter_rows(rows.frame_path(cell), columns=columns)):
        attempts = {
            c["id"]: c["function"]
            for c in (row.get("output") or {}).get("calls") or []
            if isinstance(c, dict) and isinstance(c.get("function"), dict) and c.get("id")
        }
        for receipt in row.get("tool_execution_receipts") or []:
            if receipt.get("tool") == args.tool and receipt.get("state") == args.state:
                call = attempts.get(receipt.get("tool_call_id"), {})
                yield (
                    {
                        "row": index,
                        "assignment": row.get("conversation_id"),
                        "model_action": row.get("source_model_action"),
                        "receipt": receipt["receipt"],
                    },
                    call.get("arguments") if call.get("name") == args.tool else None,
                )


def check_captured(caller, args):
    cell = preparation.source(caller.project, args.cell, None)
    if not product_comparisons.authorized_capture(cell):
        raise InputValidationError("Select an original captured research workload version")
    rows.verify(cell)
    end = args.offset + args.limit
    page = list(islice(matching_calls(cell, args), args.offset, end + 1))
    checks = [
        {**source, **trace_models.check_wire_arguments(args.tool, arguments)}
        for source, arguments in page[: args.limit]
    ]
    return {
        "cell": str(cell.pk),
        "fingerprint": cell.fingerprint,
        "checks": checks,
        "next_offset": end if len(page) > args.limit else None,
    }


OPERATIONS = (
    Operation(
        "check_captured_tool_arguments",
        "Recheck the original calls from a captured research dataset against today's native parser. Select a tool and observed execution state. Returns source receipt, assignment and current argument status for each matching call without dispatching it. A parser pass alone cannot establish task correctness.",
        CapturedCalls,
        check_captured,
        CheckedCalls,
        requires_operations=("query_dataset_version",),
        project_saved_read=records.cell_read,
        workspace_source=lambda caller, action: records.cell_read(caller, action.result),
        receipt_fields=("cell", "fingerprint", "checks", "next_offset"),
        receipt_collection="checks",
    ),
    Operation(
        "check_research_tool_arguments",
        "Check recorded or proposed calls using the current native research tool parser without dispatching them. For failure-based training, test both the original and the proposed correction or synthetic variant. Acceptance confirms argument validation only. Authorization, resource state and task suitability require separate evidence. External tools return unavailable.",
        ResearchCalls,
        check_arguments,
        CheckedCalls,
        receipt_fields=("checks",),
        receipt_collection="checks",
    ),
    Operation(
        "inspect_workload",
        "Resolve ordinary product traffic, excluding signal selection. Discover services and follow model_call_scopes to identify primary decisions, predictions under evaluation and review. A scoped primary read compares the current route for new assignments with observed serving in the requested window. completed_requests with include_tool_outcomes returns observed executions from the exact model call that issued each delivery. Then identify baseline models from nested inference spans, including retained provider responses. Model-stage and trace counts also cover traces missing a request boundary. A whole-service read includes request completion receipts from linked research assignments within the selected window. Follow each trace with inspect_trace_evidence for more. These operational outcomes carry no quality score.",
        Workload,
        inspect,
        WorkloadResult,
        evidence_fields=(
            "service",
            "stage",
            "start",
            "end",
            "request_count",
            "baseline_verified",
            "complete",
            "trace_baseline_model",
            "trace_baseline_basis",
            "requests_by_served_model",
            "model_stages",
            "model_call_scopes",
            "signal_exposure",
            "failure_diagnostics",
            "diagnostic_groups",
            "next_diagnostic_offset",
            "observed_recoveries",
            "tool_outcomes",
            "outcome",
            "selection",
            "role",
            "action_tool",
            "examples",
            "capture",
            "served_model_attempts",
            "unknown_served_model_calls",
            "assignment_leads_by_configured_model",
            "baseline_evidence",
            "incumbent",
            "routing",
            "delivery_attribution",
            "read_attribution",
            "read_completed_requests",
            "request_outcomes",
            "more_request_outcomes",
        ),
        project_saved_read=trace_models.visible_request_outcomes,
        receipt_collection="services",
        remote_read=True,
    ),
)
