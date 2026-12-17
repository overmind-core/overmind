import json
from datetime import timedelta
from typing import Literal
from uuid import UUID

from django.db.models import Aggregate, Count, DecimalField, DurationField, F, Q, Sum
from django.db.models.fields.json import KT
from django.db.models.functions import Cast
from pydantic import AwareDatetime, Field

from overbae.core.errors import InputValidationError
from overbae.core.utils import fingerprint
from overbae.models import AgentAction, AgentRun, AgentTask
from overbae.services import research_telemetry
from overbae.services.agents import plans, receipts, repairs, tasks, trace_payloads, tracing
from overbae.services.platform_operations import resources
from overbae.services.platform_operations.catalogue import encoded_at
from overbae.services.platform_operations.contracts import Arguments, Operation, Result


class Trace(Arguments):
    task: UUID
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=50, ge=1, le=100)


class TracePage(Result):
    trace_id: str
    spans: list[dict]
    summary: dict
    next_offset: int | None


def task_scope(caller):
    scope = AgentTask.objects.filter(project=caller.project)
    if caller.task is None:
        return scope
    tasks.require_active(caller.task)
    scope = scope.filter(objective_record_id=caller.task.objective_record_id)
    if caller.task.assignment_key:
        scope = scope.filter(
            Q(assignment_key=caller.task.assignment_key)
            | Q(pk__in=plans.related_tasks(caller.task, descendants=True))
        )
    return scope


def inspect(caller, args):
    scope = task_scope(caller)
    task = scope.filter(pk=args.task).first()
    if task is None:
        raise InputValidationError("Select a task in this project")
    rows, summary = tracing.tree(task, task_scope=scope if caller.task else None)
    end = args.offset + args.limit
    return {
        "selection": args.model_dump(mode="json"),
        "trace_id": (task.root_id or task.pk).hex,
        "spans": rows[args.offset : end],
        "summary": {**summary, "deterministic_repair_history": repairs.attempts(task)},
        "next_offset": end if end < len(rows) else None,
    }


class Step(Arguments):
    run: UUID
    section: Literal["instructions", "context", "decision", "arguments", "result"]
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=6000, ge=1, le=12000)


class StepPage(Result):
    captured: bool
    content: str | None
    next_offset: int | None


class ExecutionBundle(Arguments):
    task: UUID
    section: Literal["identity", "decisions", "actions", "events"] = "identity"
    item_offset: int = Field(default=0, ge=0)
    value_path: str = Field(default="", max_length=600)
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=6000, ge=1, le=12000)
    fingerprint: str | None = Field(default=None, pattern="^[0-9a-f]{64}$")


class ExecutionBundlePage(Result):
    schema_version: int
    selection: dict
    fingerprint: str
    content: str
    next_offset: int | None
    next_item_offset: int | None


def execution_bundle(caller, args):
    task = task_scope(caller).select_related("objective_record").filter(pk=args.task).first()
    if task is None:
        raise InputValidationError("Select a task within the current diagnostic scope")
    if args.offset and args.fingerprint is None:
        raise InputValidationError("Bundle continuation requires its content fingerprint")
    next_item = None
    if args.section == "identity":
        if args.item_offset:
            raise InputValidationError("The identity section has one item")
        objective = task.objective_record
        value = {
            "objective": str(objective.pk),
            "task": str(task.pk),
            "task_version": task.version,
            "authority_revision": objective.authority_revision,
            "plan_revision": objective.plan_revision,
            "assignment": {"key": task.assignment_key, "revision": task.assignment_revision},
            "state": task.state,
            "objective_state": objective.state,
            "outcome": objective.outcome,
            "created_at": task.created_at,
            "completed_at": task.completed_at,
            "plan": (
                plans.context(caller.task)["shared_plan"] if caller.task else plans.latest(task)
            ),
            "trace": {"operation": "inspect_agent_trace", "parameters": {"task": str(task.pk)}},
        }
    else:
        query = {
            "decisions": lambda: task.runs.select_related("action").order_by("step"),
            "actions": lambda: (
                AgentAction.objects.filter(run__task=task)
                .select_related("run__task")
                .order_by("run__step")
            ),
            "events": lambda: task.activity.order_by("id"),
        }[args.section]()
        items = list(query[args.item_offset : args.item_offset + 2])
        if not items:
            value = None
        else:
            item = items[0]
            next_item = args.item_offset + 1 if len(items) > 1 else None
            if args.section == "decisions":
                value = {
                    "run": str(item.pk),
                    "step": item.step,
                    "state": item.state,
                    "created_at": item.created_at,
                    "call_started_at": item.call_started_at,
                    "call_finished_at": item.call_finished_at,
                    "usage": item.usage or None,
                    "contract_fingerprint": item.packet.get("decision_contract", {}).get(
                        "fingerprint"
                    ),
                    "assignment_fingerprint": item.packet.get("assignment_contract"),
                    "payload_captured": research_telemetry.captures(caller.project.pk)
                    and "system_prompt" in item.packet,
                    "readback": {
                        "operation": "inspect_agent_step",
                        "parameters": {"run": str(item.pk)},
                    },
                }
            elif args.section == "actions":
                value = {
                    "action": str(item.pk),
                    "run": str(item.run_id),
                    "operation": item.operation,
                    "state": item.state,
                    "created_at": item.created_at,
                    "finished_at": item.finished_at,
                    "arguments": trace_payloads.action_arguments(item),
                    "result_fingerprint": fingerprint(item.result),
                    "native_execution": receipts.native_execution(item),
                    "readback": {
                        "operation": "inspect_receipt",
                        "parameters": {"action": str(item.pk)},
                    },
                }
            else:
                value = {
                    "event": item.pk,
                    "kind": item.kind,
                    "created_at": item.created_at,
                    "payload_fingerprint": fingerprint(item.payload),
                    **(
                        {"revision": item.payload["revision"]}
                        if isinstance(item.payload.get("revision"), int)
                        else {}
                    ),
                }
    encoded = encoded_at(json.loads(trace_payloads.encode(value)), args.value_path)
    stamp = fingerprint(encoded)
    if args.fingerprint is not None and args.fingerprint != stamp:
        raise InputValidationError("The execution item changed; restart its readback")
    end = args.offset + args.limit
    return {
        "schema_version": 1,
        "selection": args.model_copy(update={"fingerprint": stamp}).model_dump(mode="json"),
        "fingerprint": stamp,
        "content": encoded[args.offset : end],
        "next_offset": end if end < len(encoded) else None,
        "next_item_offset": next_item,
    }


def inspect_step(caller, args):
    scope = task_scope(caller)
    run = (
        AgentRun.objects.select_related("action")
        .filter(pk=args.run, task__project=caller.project)
        .first()
    )
    if run is None:
        raise InputValidationError("Select a run in this project")
    full = scope.filter(pk=run.task_id).exists()
    action = getattr(run, "action", None)
    if not full:
        if not action or args.section != "result":
            raise InputValidationError("Only the explicitly shared receipt is available")
        receipts.reachable(caller.task, action.pk)
    if not research_telemetry.captures(caller.project.pk) or "system_prompt" not in run.packet:
        return {
            "selection": args.model_dump(mode="json"),
            "captured": False,
            "content": None,
            "next_offset": None,
        }
    value = {
        "instructions": run.packet["system_prompt"],
        "context": run.packet["context"],
        "decision": run.response or None,
        "arguments": trace_payloads.action_arguments(action) if action else None,
        "result": action.result if action else None,
    }[args.section]
    if not full:
        value = resources.receipt_details(caller, resources.Receipt(action=action.pk), action)
    if value is None:
        return {
            "selection": args.model_dump(mode="json"),
            "captured": False,
            "content": None,
            "next_offset": None,
        }
    text = trace_payloads.encode(value)
    end = args.offset + args.limit
    return {
        "selection": args.model_dump(mode="json"),
        "captured": True,
        "content": text[args.offset : end],
        "next_offset": end if end < len(text) else None,
    }


class PerformanceWindow(Arguments):
    days: int = Field(default=7, ge=1, le=90)
    end_at: AwareDatetime | None = None
    source: (
        Literal["request", "direct", "schedule", "webhook", "signal", "workflow_completion", "chat"]
        | None
    ) = None


class PerformanceReport(Result):
    window_start: str
    window_end: str
    task_states: dict[str, int]
    terminal_latency_ms: dict
    model_usage: dict
    tool_failures: list[dict]
    recent_failed_steps: list[dict]


class DurationPercentile(Aggregate):
    template = "PERCENTILE_CONT(%(fraction)s) WITHIN GROUP (ORDER BY %(expressions)s)"
    output_field = DurationField()


def performance(caller, args):
    end = args.end_at or caller.as_of
    if end > caller.as_of:
        raise InputValidationError("Select a window ending in the past or present")
    start = end - timedelta(days=args.days)
    roots = task_scope(caller).filter(created_at__gte=start, created_at__lt=end)
    if caller.task is None:
        roots = roots.filter(parent=None)
    if args.source:
        roots = roots.filter(event__source=args.source)
    state_counts = {
        r["state"]: r["total"] for r in roots.values("state").annotate(total=Count("pk"))
    }
    duration = F("completed_at") - F("created_at")
    latency = roots.filter(completed_at__isnull=False).aggregate(
        measured=Count("pk"),
        p50=DurationPercentile(duration, fraction=0.5),
        p95=DurationPercentile(duration, fraction=0.95),
    )
    family = AgentTask.objects.filter(project=caller.project).filter(
        Q(pk__in=roots) | Q(root_id__in=roots)
    )
    if caller.task:
        family = family.filter(pk__in=task_scope(caller))
    runs = (
        AgentRun.objects.model_decisions()
        .filter(task__in=family)
        .exclude(state__in=["prepared", "denied"])
    )
    usage = runs.annotate(
        reported=Cast(KT("usage__response_cost"), DecimalField(max_digits=30, decimal_places=14))
    ).aggregate(
        model_calls=Count("pk"),
        cost_reporting_calls=Count("reported"),
        reported_decision_cost_usd=Sum("reported"),
    )
    if usage["reported_decision_cost_usd"] is not None:
        usage["reported_decision_cost_usd"] = str(usage["reported_decision_cost_usd"])
    usage["all_models"] = tracing.usage_for_tasks(family)
    failures = AgentAction.objects.filter(run__task__in=family, state="failed")
    errors = (
        failures.values("operation").annotate(count=Count("pk")).order_by("-count", "operation")
    )
    return {
        "selection": args.model_dump(mode="json"),
        "window_start": start.isoformat(),
        "window_end": end.isoformat(),
        "task_states": state_counts,
        "terminal_latency_ms": {
            "measured": latency["measured"],
            **{
                k: latency[k].total_seconds() * 1000 if latency[k] is not None else None
                for k in ("p50", "p95")
            },
        },
        "model_usage": usage,
        "tool_failures": list(errors),
        "recent_failed_steps": [
            {
                "operation": op,
                "trace_id": (root_id or task_id).hex,
                "span_id": tracing.span_id("tool", pk),
            }
            for pk, op, root_id, task_id in failures.order_by("-created_at", "-pk").values_list(
                "pk", "operation", "run__task__root_id", "run__task_id"
            )[:20]
        ],
    }


OPERATIONS = (
    Operation(
        "inspect_agent_execution",
        "Read a scoped execution bundle without replaying work. Page exact identities, retained decision contracts, normalized action evidence, native acknowledgements and event identities. Content continuation requires its fingerprint; payload readbacks retain current capture and source permissions.",
        ExecutionBundle,
        execution_bundle,
        ExecutionBundlePage,
        source_evidence=False,
        receipt_fields=(
            "schema_version",
            "selection",
            "fingerprint",
            "content",
            "next_offset",
            "next_item_offset",
        ),
        project_saved_read=lambda caller, result: execution_bundle(
            caller, ExecutionBundle.model_validate(result["selection"])
        ),
    ),
    Operation(
        "summarize_agent_performance",
        "Measure current outcomes, terminal latency, reported decision cost and tool failures for project root tasks admitted in a time window. Filter by trigger or request source.",
        PerformanceWindow,
        performance,
        PerformanceReport,
        project_saved_read=lambda caller, result: performance(
            caller, PerformanceWindow.model_validate(result["selection"])
        ),
    ),
    Operation(
        "inspect_agent_trace",
        "Read an authorized task's execution trace, including waits, model calls, tools and native work. Specialists see their assignments and descendants.",
        Trace,
        inspect,
        TracePage,
        project_saved_read=lambda caller, result: inspect(
            caller, Trace.model_validate(result["selection"])
        ),
    ),
    Operation(
        "inspect_agent_step",
        "Read one redacted section of a decision run when project payload capture was enabled for that call.",
        Step,
        inspect_step,
        StepPage,
        project_saved_read=lambda caller, result: inspect_step(
            caller, Step.model_validate(result["selection"])
        ),
    ),
)
