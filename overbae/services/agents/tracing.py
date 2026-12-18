"""Project execution traces reconstructed from the coordinator's committed receipts."""

import json
import logging
from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import NAMESPACE_URL, UUID, uuid5

from django.db.models import Count, F, Prefetch, Q, Sum
from django.utils import timezone

from overbae.models import (
    AgentAction,
    AgentOccurrence,
    AgentRun,
    AgentTask,
    BillingTelemetry,
    DatasetImport,
    ExperimentNodeExecution,
    ResearchAction,
    ResearchAssignment,
    WorkshopAction,
    WorkshopTask,
)
from overbae.services import otel_collector, research_effects, research_telemetry
from overbae.services.agents import trace_payloads

logger = logging.getLogger(__name__)
SERVICE = "overmind-orchestrator"
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
RESEARCH_MODELS = {"model", "prediction_model", "review_model"}


def combine_usage(measurements):
    calls = {}
    for identity, attrs in measurements:
        key = attrs.get("gen_ai.response.id") or identity
        call = calls.setdefault(key, {"conflicts": set()})
        call["incomplete"] = call.get("incomplete", False) or attrs.get("usage_complete") is False
        for field in ("gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens", "cost_usd"):
            value = attrs.get(field)
            if value is None or field in call["conflicts"]:
                continue
            value = Decimal(str(value)) if field == "cost_usd" else value
            if field in call and call[field] != value:
                call.pop(field)
                call["conflicts"].add(field)
            else:
                call[field] = value
    return calls


def model_usage(measurements):
    calls = combine_usage(measurements)
    summary = {
        "retained_calls": len(calls),
        "incomplete_calls": sum(call["incomplete"] for call in calls.values()),
    }
    for label, field in (
        ("input", "gen_ai.usage.input_tokens"),
        ("output", "gen_ai.usage.output_tokens"),
        ("cost", "cost_usd"),
    ):
        measured = [call[field] for call in calls.values() if field in call]
        total = sum(measured) if measured else None
        summary[label] = {
            "reported_usd" if label == "cost" else "reported_tokens": str(total)
            if label == "cost" and total is not None
            else total,
            "reporting_calls": len(measured),
            "missing_calls": len(calls) - len(measured),
            "conflicting_calls": sum(field in call["conflicts"] for call in calls.values()),
        }
    return summary


def research_model_attributes(action):
    if not research_call_recorded(action):
        return {"gen_ai.request.model": action.requested_model}
    usage = action.usage
    return {
        "gen_ai.operation.name": "chat",
        "gen_ai.request.model": action.requested_model,
        "gen_ai.response.model": usage.get("served_model"),
        "gen_ai.response.id": usage.get("provider_request_id"),
        "gen_ai.usage.input_tokens": usage.get("prompt_tokens"),
        "gen_ai.usage.output_tokens": usage.get("completion_tokens"),
        "cost_usd": str(action.cost_usd) if action.cost_usd is not None else None,
    }


def research_call_recorded(action):
    return action.state != "denied" and bool(
        action.started_at or action.completed_at or action.usage
    )


def research_actions(assignments):
    return (
        ResearchAction.objects.filter(agent__assignment__in=assignments)
        .annotate(
            requested_model=F("arguments__model"),
            assignment_id=F("agent__assignment_id"),
        )
        .defer("arguments", "result", "experiment_inputs", "experiment_outputs")
    )


def workshop_model_attributes(action):
    receipt = action.receipt
    response = receipt.get("response", {})
    body = response.get("body") or {}
    usage = body.get("usage") or {}
    return {
        "gen_ai.operation.name": "chat",
        "gen_ai.request.model": action.arguments.get("request", {}).get("model"),
        "gen_ai.response.model": body.get("model"),
        "gen_ai.response.id": body.get("id"),
        "gen_ai.usage.input_tokens": usage.get("input_tokens"),
        "gen_ai.usage.output_tokens": usage.get("output_tokens"),
        "cost_usd": str(usage["cost"]) if usage.get("cost") is not None else None,
        "usage_complete": receipt.get("usage_known"),
        "recorded_attempts": receipt.get("attempts"),
        "refused_attempts": receipt.get("refused"),
        "response_seconds": response.get("transport", {}).get("response_seconds"),
        "provider_attempts_retained": bool(receipt.get("provider_attempts")),
        "model_call_recorded": bool(receipt.get("attempts") or receipt.get("response")),
    }


def workshop_measurements(identifier, receipt):
    attempts = receipt.get("provider_attempts")
    if attempts:
        for number, attempt in attempts.items():
            usage = attempt.get("usage") or {}
            yield (
                f"{identifier}:{number}",
                {
                    "gen_ai.response.id": attempt.get("response_id"),
                    "gen_ai.response.model": attempt.get("model"),
                    "gen_ai.usage.input_tokens": usage.get("input_tokens"),
                    "gen_ai.usage.output_tokens": usage.get("output_tokens"),
                    "cost_usd": usage.get("cost"),
                    "usage_complete": attempt.get("state") in {"completed", "failed", "incomplete"}
                    and bool(usage),
                },
            )
    elif receipt.get("attempts") or receipt.get("response"):
        body = receipt.get("response", {}).get("body") or {}
        usage = body.get("usage") or {}
        yield (
            str(identifier),
            {
                "gen_ai.response.id": body.get("id"),
                "gen_ai.usage.input_tokens": usage.get("input_tokens"),
                "gen_ai.usage.output_tokens": usage.get("output_tokens"),
                "cost_usd": usage.get("cost"),
                "usage_complete": receipt.get("usage_known"),
            },
        )


def owned_research(task_ids):
    authoring = AgentRun.objects.filter(
        task_id__in=task_ids,
        action__operation="draft_workflow",
        action__result__authoring_run__isnull=False,
    ).values_list("action__result__authoring_run", flat=True)
    return ResearchAssignment.objects.filter(
        Q(pk__in=list(authoring))
        | Q(pk__in=AgentTask.objects.filter(pk__in=task_ids).values("invocations__execution_id")),
        project_id__in=AgentTask.objects.filter(pk__in=task_ids).values("project_id"),
    )


def owned_workshop(task_ids, assignments):
    return WorkshopTask.objects.filter(
        Q(
            owner_action__run__task_id__in=task_ids,
            owner_action__run__task__project_id=F("project_id"),
        )
        | Q(pk__in=research_effects.owned_tasks(assignments))
    )


def usage_for_tasks(task_ids):
    def measurements():
        for run in (
            AgentRun.objects.model_decisions()
            .filter(task_id__in=task_ids)
            .exclude(state__in=["prepared", "denied"])
            .only("pk", "usage")
            .iterator()
        ):
            yield (
                ("model", str(run.pk)),
                {
                    "gen_ai.response.id": run.usage.get("provider_request_id"),
                    "gen_ai.usage.input_tokens": run.usage.get("prompt_tokens"),
                    "gen_ai.usage.output_tokens": run.usage.get("completion_tokens"),
                    "cost_usd": run.usage.get("response_cost"),
                },
            )
        assignments = owned_research(task_ids)
        for action in research_actions(assignments).filter(tool__in=RESEARCH_MODELS).iterator():
            if research_call_recorded(action):
                yield ("research_action", str(action.pk)), research_model_attributes(action)
        for pk, response_id, usage, known, attempts, counter, status in (
            WorkshopAction.objects.filter(
                task__in=owned_workshop(task_ids, assignments),
                name="reason",
            )
            .values_list(
                "pk",
                "receipt__response__body__id",
                "receipt__response__body__usage",
                "receipt__usage_known",
                "receipt__provider_attempts",
                "receipt__attempts",
                "receipt__response__status",
            )
            .iterator()
        ):
            receipt = {
                "provider_attempts": attempts,
                "usage_known": known,
                "attempts": counter,
                "response": {"body": {"id": response_id, "usage": usage}}
                if response_id or usage or status is not None
                else {},
            }
            for identifier, attributes in workshop_measurements(pk, receipt):
                yield ("workshop_model", identifier), attributes

    return model_usage(measurements())


def span_id(kind, identifier):
    return uuid5(NAMESPACE_URL, f"overmind:orchestration:{kind}:{identifier}").hex[:16]


def measured_model(span):
    kind, attrs = span["kind"], span["attributes"]
    return (
        kind in {"model", "workshop_attempt"}
        or kind == "workshop_model"
        and attrs.get("model_call_recorded")
        and not attrs.get("provider_attempts_retained")
        or kind == "research_action"
        and attrs.get("gen_ai.operation.name") == "chat"
    )


def ns(value):
    if value is None:
        return None
    delta = value - EPOCH
    return ((delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds) * 1000


def native_cost_changed(project_id, cause_kind, cause_id):
    from overbae.services.platform_operations import OPERATIONS  # Registry imports trace readers.

    try:
        native_id = UUID(str(cause_id))
    except ValueError:
        return
    for operation in OPERATIONS.values():
        record = operation.native_record
        if record is None or record.cause_kind != cause_kind:
            continue
        kind = record.reference(native_id).split(":", 1)[0]
        owners = AgentAction.objects.filter(
            run__task__project_id=project_id,
            native_owner__isnull=True,
            retained__native_permit__ownership="owner",
            retained__native_permit__references__contains=[{"kind": kind, "id": str(native_id)}],
        ).values_list("run__task_id", "run__task__root_id")
        for task_id, root_id in owners:
            AgentTask.objects.filter(pk=root_id or task_id).update(
                trace_export_due_at=timezone.now()
            )


def attribute_compute(project_id, spans):
    from overbae.services.platform_operations import (
        OPERATIONS,  # Registry includes trace inspection.
    )

    tools = [s for s in spans if s["kind"] == "tool"]
    causes = Q()
    owners = {}
    actions = AgentAction.objects.filter(
        pk__in=[span["record_id"] for span in tools],
        run__task__project_id=project_id,
    )
    by_id = {str(action.pk): action for action in actions}
    for span in tools:
        action = by_id.get(str(span["record_id"]))
        if action is None:
            continue
        op = OPERATIONS.get(action.operation)
        if op is None or op.native_record is None:
            continue
        record = op.native_record
        permit = action.retained.get("native_permit", {})
        kind = record.reference(action.pk).split(":", 1)[0]
        references = [item for item in permit.get("references", []) if item.get("kind") == kind]
        if action.native_owner_id or permit.get("ownership") != "owner":
            span["attributes"]["native_ownership"] = "observer"
            continue
        for item in references:
            ref = item["id"]
            if not record.model.objects.filter(pk=ref, project_id=project_id).exists():
                continue
            owner_key = (record.cause_kind, ref)
            if owner_key in owners:
                continue
            span["attributes"].setdefault("native_records", []).append(record.reference(ref))
            owners[owner_key] = span["attributes"]
            causes |= Q(cause_kind=record.cause_kind, cause_id=ref)
    total, rows = Decimal(0), 0
    if owners:
        charges = (
            BillingTelemetry.objects.filter(causes, project_id=project_id, amount__lt=0)
            .values("cause_kind", "cause_id")
            .annotate(amount=Sum("amount"), entries=Count("pk"))
        )
        for charge in charges:
            cost = -charge["amount"]
            attrs = owners[(charge["cause_kind"], charge["cause_id"])]
            attrs["posted_provider_cost_usd"] = str(
                Decimal(attrs.get("posted_provider_cost_usd", "0")) + cost
            )
            total += cost
            rows += charge["entries"]
    return {
        "native_records": len(owners),
        "posted_charge_rows": rows,
        "posted_provider_cost_usd": str(total) if rows else None,
    }


def tree(task, *, task_scope=None):
    root = task.root_id or task.pk
    rows = (
        AgentTask.objects.filter(Q(pk=root) | Q(root_id=root), project_id=task.project_id)
        .select_related("event", "agent")
        .only(
            "pk",
            "parent_id",
            "root_id",
            "event__source",
            "agent__name",
            "state",
            "created_at",
            "completed_at",
            "request_key",
            "grant",
            "result",
            "event__created_at",
        )
        .prefetch_related(
            "wakes",
            "decisions",
            "predecessors",
            Prefetch(
                "invocations__execution__nodes",
                queryset=ExperimentNodeExecution.objects.only(
                    "pk", "execution_id", "node", "state", "started_at", "completed_at", "attempt"
                ),
            ),
            "activity",
            Prefetch(
                "runs",
                queryset=AgentRun.objects.select_related("action")
                .only(
                    "pk",
                    "task_id",
                    "state",
                    "step",
                    "call_metrics",
                    "call_started_at",
                    "call_finished_at",
                    "created_at",
                    "usage",
                    "action__id",
                    "action__operation",
                    "action__state",
                    "action__created_at",
                    "action__finished_at",
                )
                .annotate(
                    error_type=F("action__result__error_type"),
                    validation_field=F("action__result__field"),
                    validation_code=F("action__result__code"),
                    authoring_run=F("action__result__authoring_run"),
                    dataset_import=F("action__result__import"),
                )
                .order_by("step"),
            ),
        )
    )
    if task_scope is not None:
        rows = rows.filter(pk__in=task_scope)
    spans = []

    def add(kind, identifier, parent, name, state, start, end, *, links=(), **fields):
        spans.append(
            {
                "trace_id": root.hex,
                "span_id": span_id(kind, identifier),
                "parent_span_id": parent,
                "kind": kind,
                "name": name,
                "state": state,
                "start_time_ns": ns(start),
                "end_time_ns": ns(end),
                "record_id": str(identifier),
                "attributes": {k: v for k, v in fields.items() if v is not None},
                "links": [{"trace_id": root.hex, "span_id": other} for other in links],
            }
        )

    research_parents = {}
    imports = {}
    costs = []
    calls = 0
    actions = Counter()
    for row in rows:
        parent = span_id("task", row.pk)
        owner = span_id("task", row.parent_id) if row.parent_id else None
        if row.parent_id and row.grant.get("assignment_action"):
            owner = span_id("tool", row.grant["assignment_action"])
        add(
            "task",
            row.pk,
            owner,
            "invoke_agent",
            row.state,
            row.created_at,
            row.completed_at,
            links=[span_id("task", p.pk) for p in row.predecessors.all()],
            **{
                "gen_ai.operation.name": "invoke_agent",
                "gen_ai.agent.id": str(row.agent_id) if row.agent_id else None,
                "gen_ai.agent.name": row.agent.name if row.agent_id else "Overmind",
                "agent.role": "specialist" if row.agent_id else "lead",
                "task.reason": row.result.get("cancellation", {}).get("reason")
                or row.result.get("reason"),
                "task.cancellation.source": row.result.get("cancellation", {}).get("source"),
                "task.deliverable": row.grant.get("deliverable"),
            },
        )
        if not row.parent_id:
            occurrence = AgentOccurrence.objects.filter(task=row).first()
            add(
                "ingress",
                row.event_id,
                parent,
                row.event.source,
                "admitted",
                occurrence.created_at if occurrence else row.event.created_at,
                row.created_at,
                subscription=str(occurrence.subscription_id) if occurrence else None,
                occurrence=str(occurrence.pk) if occurrence else None,
            )
        for wake in row.wakes.all():
            add(
                "wake",
                wake.pk,
                parent,
                "deliver_wake",
                "delivered" if wake.delivered_at else "pending",
                wake.created_at,
                wake.delivered_at,
                temporal_workflow=f"agent-task:{row.pk}",
            )
        for event in row.activity.all():
            if event.kind in {"action", "admitted", "finished"}:
                continue
            add(
                "event",
                event.pk,
                parent,
                event.kind,
                "failed" if event.kind in {"blocked", "wake_failed"} else "recorded",
                event.created_at,
                event.created_at,
                **{
                    k: event.payload[k]
                    for k in ("reason", "wake", "run", "error_type", "child", "decision")
                    if k in event.payload
                },
            )
        for run in row.runs.all():
            turn = span_id("turn", run.pk)
            action = getattr(run, "action", None)
            add(
                "turn",
                run.pk,
                parent,
                "decision",
                run.state,
                run.created_at,
                action.finished_at if action else run.call_finished_at,
                step=run.step,
                record_created_ns=ns(run.created_at),
                **{
                    f"overmind.preparation.{k}": v
                    for k, v in run.call_metrics.get("preparation", {}).items()
                    if run.call_metrics.get("model_call") is not False and type(v) in (int, float)
                },
                **{f"temporal.{k}": v for k, v in run.call_metrics.get("worker", {}).items()},
            )
            usage = run.usage
            if run.call_metrics.get("model_call") is not False and (
                run.call_started_at or usage or run.state not in {"prepared", "denied"}
            ):
                calls += 1
                if usage.get("response_cost") is not None:
                    costs.append(Decimal(str(usage["response_cost"])))
                model_state = (
                    "unknown"
                    if run.state == "calling"
                    and row.result.get("reason") == "model_outcome_unknown"
                    else "returned"
                    if run.state in {"accepted", "answered"}
                    else run.state
                )
                add(
                    "model",
                    run.pk,
                    turn,
                    "model_decision",
                    model_state,
                    run.call_started_at,
                    run.call_finished_at,
                    **{
                        "record_created_ns": ns(run.created_at),
                        "gen_ai.operation.name": "chat",
                        "gen_ai.request.model": run.call_metrics.get("requested_model"),
                        "gen_ai.response.model": usage.get("served_model"),
                        "gen_ai.response.id": usage.get("provider_request_id"),
                        "gen_ai.usage.input_tokens": usage.get("prompt_tokens"),
                        "gen_ai.usage.output_tokens": usage.get("completion_tokens"),
                        "cost_usd": str(usage["response_cost"])
                        if usage.get("response_cost") is not None
                        else None,
                        "gen_ai.usage.cache_read.input_tokens": usage.get("cached_tokens") or None,
                        "context_bytes": run.call_metrics.get("context_bytes"),
                        "tool_count": run.call_metrics.get("tool_count"),
                        "tool_bytes": run.call_metrics.get("tool_bytes"),
                        **{
                            f"context.bytes.{key}": value
                            for key, value in run.call_metrics.get("context_sections", {}).items()
                        },
                        "tool_catalogue_fingerprint": run.call_metrics.get(
                            "tool_catalogue_fingerprint"
                        ),
                        "error.type": run.call_metrics.get("error_type"),
                        "context_rejected": run.call_metrics.get("context_rejected"),
                    },
                )
            if action:
                actions[action.state] += 1
                if action.operation == "draft_workflow" and run.authoring_run:
                    research_parents[run.authoring_run] = span_id("tool", action.pk)
                if (
                    action.operation in {"capture_selection", "capture_signal_traces"}
                    and run.dataset_import
                ):
                    imports[run.dataset_import] = span_id("tool", action.pk)
                add(
                    "tool",
                    action.pk,
                    turn,
                    action.operation,
                    action.state,
                    action.created_at,
                    action.finished_at,
                    **{
                        "gen_ai.operation.name": "execute_tool",
                        "gen_ai.tool.name": action.operation,
                        "error.type": run.error_type,
                        "validation.field": run.validation_field,
                        "validation.code": run.validation_code,
                        "authoring_run": run.authoring_run,
                        "import": run.dataset_import,
                    },
                )
        for decision in row.decisions.all():
            add(
                "decision",
                decision.pk,
                span_id("tool", decision.action_id),
                decision.kind,
                decision.state,
                decision.created_at,
                decision.answered_at,
                authority="standing_policy"
                if decision.answer.get("authority") == "standing_policy"
                else None,
            )
        for invocation in row.invocations.all():
            execution = invocation.execution
            add(
                "automation",
                invocation.pk,
                span_id("tool", invocation.action_id),
                "automation",
                execution.state if execution else invocation.state,
                execution.created_at if execution else invocation.created_at,
                execution.completed_at if execution else None,
                revision=str(invocation.revision_id),
                execution=str(execution.pk) if execution else None,
            )
            if execution:
                research_parents[str(execution.pk)] = span_id("automation", invocation.pk)
                for node in execution.nodes.all():
                    add(
                        "node",
                        node.pk,
                        span_id("automation", invocation.pk),
                        node.node,
                        node.state,
                        node.started_at,
                        node.completed_at,
                        attempt=node.attempt,
                    )
    assignments = ResearchAssignment.objects.filter(
        pk__in=research_parents, project_id=task.project_id
    ).only("pk", "state", "created_at", "completed_at", "trace_context")
    workshop_parents = {}
    assignment_actions = {}
    for action in research_actions(assignments):
        assignment_actions.setdefault(action.assignment_id, []).append(action)
    for assignment in assignments:
        add(
            "research",
            assignment.pk,
            research_parents[str(assignment.pk)],
            "research_assignment",
            assignment.state,
            assignment.created_at,
            assignment.completed_at,
            traceparent=assignment.trace_context.get("traceparent"),
        )
        for action in assignment_actions.get(assignment.pk, ()):
            workshop_parents[f"research:{action.pk}"] = span_id("research_action", action.pk)
            add(
                "research_action",
                action.pk,
                span_id("research", assignment.pk),
                action.tool,
                action.state,
                action.started_at,
                action.completed_at,
                agent=str(action.agent_id),
                record_created_ns=ns(action.created_at),
                **(research_model_attributes(action) if action.tool in RESEARCH_MODELS else {}),
            )
    for work in owned_workshop([row.pk for row in rows], assignments).prefetch_related("actions"):
        parent = (
            span_id("tool", work.owner_action_id)
            if work.owner_action_id
            else workshop_parents.get(work.request_key)
            or span_id("research", work.parent_assignment_id)
        )
        add(
            "workshop",
            work.pk,
            parent,
            "workshop_task",
            work.state,
            work.created_at,
            None,
            desired_state=work.desired_state,
        )
        by_sequence = {action.sequence: action for action in work.actions.all()}
        for action in by_sequence.values():
            model = action.name == "reason"
            attributes = workshop_model_attributes(action) if model else {}
            previous = by_sequence.get(action.sequence - 1)
            parent = span_id("workshop", work.pk)
            name = action.name
            if not model and previous and previous.name == "reason":
                parent = span_id("workshop_model", previous.pk)
                for call in (previous.receipt.get("response", {}).get("body") or {}).get(
                    "output", []
                ):
                    if call.get("type") == "function_call" and call.get(
                        "call_id"
                    ) == action.arguments.get("call"):
                        name = call["name"]
            add(
                "workshop_model" if model else "workshop_tool",
                action.pk,
                parent,
                name,
                action.state,
                None,
                None,
                record_created_ns=ns(action.created_at),
                **attributes,
            )
            if model and action.receipt.get("provider_attempts"):
                for identifier, measurement in workshop_measurements(action.pk, action.receipt):
                    number = identifier.rsplit(":", 1)[1]
                    attempt = action.receipt["provider_attempts"][number]
                    add(
                        "workshop_attempt",
                        identifier,
                        span_id("workshop_model", action.pk),
                        "model_request",
                        attempt["state"],
                        datetime.fromisoformat(attempt["started_at"])
                        if attempt.get("started_at")
                        else None,
                        datetime.fromisoformat(attempt["finished_at"])
                        if attempt.get("finished_at")
                        else None,
                        attempt=int(number),
                        **measurement,
                    )
    for landing in DatasetImport.objects.filter(
        pk__in=imports, dataset__project_id=task.project_id
    ).only("pk", "state", "queued_at", "updated_at", "started_at", "failure_code", "attempts"):
        add(
            "import",
            landing.pk,
            imports[str(landing.pk)],
            "land_dataset",
            landing.state,
            landing.queued_at,
            landing.updated_at if landing.state in {"complete", "cancelled", "blocked"} else None,
            attempts=landing.attempts,
            started_at_ns=ns(landing.started_at),
            failure_code=landing.failure_code or None,
        )
    spans.sort(
        key=lambda span: (
            span["start_time_ns"] or span["attributes"].get("record_created_ns") or 0,
            span["span_id"],
        )
    )
    if task_scope is not None:
        visible = {span["span_id"] for span in spans}
        for span in spans:
            if span["parent_span_id"] not in visible:
                span["parent_span_id"] = None
            span["links"] = [link for link in span["links"] if link["span_id"] in visible]
    root_span = next(s for s in spans if s["kind"] == "task" and s["parent_span_id"] is None)
    turns = [
        s["start_time_ns"]
        for s in spans
        if s["kind"] == "turn" and s["parent_span_id"] == root_span["span_id"]
    ]
    failed_tools = Counter(
        s["name"] for s in spans if s["kind"] == "tool" and s["state"] == "failed"
    )
    catalogues = Counter(
        span["attributes"].get("tool_catalogue_fingerprint") or "unknown"
        for span in spans
        if span["kind"] == "model"
    )
    usage = {}
    for label, key in (
        ("input", "gen_ai.usage.input_tokens"),
        ("output", "gen_ai.usage.output_tokens"),
    ):
        measured = [
            s["attributes"][key] for s in spans if s["kind"] == "model" and key in s["attributes"]
        ]
        usage[label] = {
            "reported_tokens": sum(measured) if measured else None,
            "reporting_calls": len(measured),
        }
    return spans, {
        "state": root_span["state"],
        "elapsed_ms": (root_span["end_time_ns"] - root_span["start_time_ns"]) / 1_000_000
        if root_span["end_time_ns"] is not None
        else None,
        "time_to_first_decision_ms": (min(turns) - root_span["start_time_ns"]) / 1_000_000
        if turns
        else None,
        "decision_usage": usage,
        "model_usage": model_usage(
            ((s["kind"], s["record_id"]), s["attributes"]) for s in spans if measured_model(s)
        ),
        "attributed_compute": attribute_compute(task.project_id, spans),
        "failed_tools_by_name": dict(failed_tools),
        "tasks": len(rows),
        "coordinator_and_bot_model_calls": calls,
        "calls_by_tool_catalogue": dict(catalogues),
        "execution_model_actions_by_state": dict(
            Counter(
                s["state"]
                for s in spans
                if s["kind"] == "workshop_model"
                or s["kind"] == "research_action"
                and s["name"] in RESEARCH_MODELS
            )
        ),
        "cost_reporting_calls": len(costs),
        "reported_decision_cost_usd": str(sum(costs)) if costs else None,
        "tool_outcomes": dict(actions),
        "timed_spans": sum(
            s["start_time_ns"] is not None and s["end_time_ns"] is not None for s in spans
        ),
    }


def export(task, *, include_retained=False):
    spans, _ = tree(task)
    usage = combine_usage(
        ((span["kind"], span["record_id"]), span["attributes"])
        for span in spans
        if measured_model(span)
    )
    assigned = {}
    for span in spans:
        attrs = span["attributes"]
        key = attrs.get("gen_ai.response.id") or (span["kind"], span["record_id"])
        for field in ("gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens", "cost_usd"):
            attrs.pop(field, None)
        if measured_model(span):
            if key in assigned:
                attrs["usage_duplicate_of"] = assigned[key]
            else:
                assigned[key] = span["span_id"]
                for field in (
                    "gen_ai.usage.input_tokens",
                    "gen_ai.usage.output_tokens",
                    "cost_usd",
                ):
                    if field in usage[key]:
                        attrs[field] = (
                            str(usage[key][field]) if field == "cost_usd" else usage[key][field]
                        )
                if usage[key]["conflicts"]:
                    attrs["usage_conflicts"] = sorted(usage[key]["conflicts"])
    payloads = {}
    if research_telemetry.captures(task.project_id):
        payloads = trace_payloads.attributes(
            task.project_id, spans, include_retained=include_retained
        )
    batch = []
    batch_bytes = 0
    for s in spans:
        start, end = s["start_time_ns"], s["end_time_ns"]
        timing = "measured"
        if start is None or end is None:
            # Old receipts know when the record was created, not the lifetime of the operation.
            stamp = start or s["attributes"].get("record_created_ns")
            if stamp is None:
                continue
            start = end = stamp
            timing = (
                "started"
                if s["state"] in {"pending", "calling", "running", "prepared", "queued", "waiting"}
                else "record_created"
            )
        attrs = s["attributes"]
        io = payloads.get((s["kind"], s["record_id"]), {})
        row = {
            **s,
            "start_time_ns": start,
            "end_time_ns": end,
            "name": s["name"] if timing == "measured" else f"{s['name']}.{timing}",
            "kind": 1,
            "service_name": SERVICE,
            "scope_name": SERVICE,
            "span_type": "llm_call"
            if measured_model(s)
            else "tool_call"
            if s["kind"] in {"tool", "workshop_tool"}
            else "function",
            "status_code": 2
            if s["state"] in {"failed", "invalid_response", "rejected", "unknown"}
            else 0,
            "attributes": {
                **attrs,
                **io,
                **({"genai.cost": float(attrs["cost_usd"])} if "cost_usd" in attrs else {}),
                "overmind.orchestration.kind": s["kind"],
                "overmind.orchestration.state": s["state"],
                "overmind.orchestration.timing": timing,
                "overmind.record.id": s["record_id"],
            },
        }
        size = len(json.dumps(row))
        if batch and (batch_bytes + size > 4 * 1024 * 1024 or len(batch) >= 100):
            otel_collector.ingest_spans(task.project_id, batch)
            batch, batch_bytes = [], 0
        batch.append(row)
        batch_bytes += size
    otel_collector.ingest_spans(task.project_id, batch)


def drain():
    if not otel_collector.enabled():
        return
    now = timezone.now()
    for root in AgentTask.objects.filter(trace_export_due_at__lte=now).order_by(
        "trace_export_due_at"
    )[:20]:
        lease = timezone.now() + timedelta(minutes=2)
        pending = AgentTask.objects.filter(pk=root.pk)
        if not pending.filter(trace_export_due_at=root.trace_export_due_at).update(
            trace_export_due_at=lease
        ):
            continue
        try:
            export(root)
        except otel_collector.CollectorError:
            logger.exception("Agent trace export failed for task %s", root.pk)
            continue
        pending.filter(trace_export_due_at=lease).update(trace_export_due_at=None)
