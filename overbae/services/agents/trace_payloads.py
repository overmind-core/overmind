"""Redacted I/O from the execution records represented by a project trace."""

import json
from collections import defaultdict

from django.db.models import Q

from overbae.models import (
    AgentDecisionRequest,
    AgentRun,
    AgentTask,
    AgentTaskEvent,
    AgentWake,
    AgentWorkflowInvocation,
    DatasetImport,
    ExperimentNodeExecution,
    ResearchAction,
    ResearchAssignment,
    WorkshopTask,
)
from overbae.services import research_effects
from overbae.services.overwatch_privacy import report_text


def scrub(value, depth=0, *, notices=None, preserve_json_text=False):
    if depth > 64:
        return "[depth limit]"
    if isinstance(value, list):
        return [
            scrub(item, depth + 1, notices=notices, preserve_json_text=preserve_json_text)
            for item in value
            if not private_block(item)
        ]
    if isinstance(value, dict):
        if private_block(value):
            return "<redacted>"
        result = {}
        for key, item in value.items():
            name = key.casefold().replace("-", "_")
            if name in {
                "analysis",
                "thinking",
                "thinking_blocks",
                "encrypted_content",
            } or name.startswith("reasoning"):
                continue
            if any(
                marker in name
                for marker in (
                    "cookie",
                    "private_key",
                    "password",
                    "credential",
                    "secret",
                    "authorization",
                    "api_key",
                    "apikey",
                    "access_token",
                    "refresh_token",
                    "auth_token",
                )
            ) or name in {"token", "headers"}:
                result[key] = "<redacted>"
            else:
                result[key] = scrub(
                    item, depth + 1, notices=notices, preserve_json_text=preserve_json_text
                )
        return result
    if isinstance(value, str):
        if value.lstrip().startswith(("{", "[")):
            try:
                clean = scrub(
                    json.loads(value),
                    depth + 1,
                    notices=notices,
                    preserve_json_text=preserve_json_text,
                )
                return (
                    json.dumps(clean, ensure_ascii=False, separators=(",", ":"))
                    if preserve_json_text
                    else clean
                )
            except (ValueError, RecursionError):
                if notices is not None:
                    notices.add("invalid_structured_text")
                return "[unparsed structured text]"
        if value.startswith("data:") and ";base64," in value[:160]:
            return "[encoded attachment]"
        return report_text(value)
    return value


def private_block(value):
    return isinstance(value, dict) and (
        value.get("type") in ("reasoning", "thinking", "redacted_thinking", "analysis")
        or value.get("role") in ("analysis", "reasoning")
    )


def encode(value):
    return json.dumps(scrub(value), ensure_ascii=False, default=str, separators=(",", ":"))


def action_arguments(action):
    params = action.arguments.get("validated_parameters", action.arguments.get("parameters", {}))
    if action.operation in {
        "revise_plan",
        "continue_assignment",
        "cancel_assignment",
        "inspect_plan",
        "validate_outputs",
        "send_feedback",
        "wait",
        "ask",
        "finish",
        "report_gap",
        "report_missing_input",
        "describe_operation",
    }:
        params = {
            k: v
            for k, v in action.arguments.items()
            if k != "parameters" and v not in (None, "", [])
        }
    elif action.arguments.get("workflow_id") and "validated_parameters" not in action.arguments:
        params = {"workflow_id": action.arguments["workflow_id"], "parameters": params}
    return params


def attributes(project_id, spans, *, include_retained=False):
    identifiers = defaultdict(set)
    for span in spans:
        identifiers[span["kind"]].add(span["record_id"])
    payloads = {}
    tasks = AgentTask.objects.filter(project_id=project_id, pk__in=identifiers["task"])
    if not include_retained:
        tasks = tasks.filter(
            Q(activity__kind="admitted", activity__payload__capture_io=True)
            | Q(runs__packet__has_key="system_prompt")
        ).distinct()
    eligible = list(tasks.values_list("pk", flat=True))
    if not eligible:
        return payloads

    def put(kind, pk, inputs, outputs):
        data = {}
        if inputs is not None:
            data["overmind.input"] = encode(inputs)
        if outputs is not None:
            data["overmind.output"] = encode(outputs)
        if kind in {"tool", "workshop_tool"}:
            if inputs is not None:
                data["gen_ai.tool.call.arguments"] = data["overmind.input"]
            if outputs is not None:
                data["gen_ai.tool.call.result"] = data["overmind.output"]
        payloads[(kind, str(pk))] = data

    for task in tasks.select_related("event"):
        put(
            "task",
            task.pk,
            {"objective": task.objective, "instructions": task.instructions},
            task.result if task.result else None,
        )
        if not task.parent_id:
            put(
                "ingress",
                task.event_id,
                task.event.payload,
                {"task": str(task.pk), "source": task.event.source},
            )
    for wake in AgentWake.objects.filter(task_id__in=eligible, pk__in=identifiers["wake"]):
        put(
            "wake",
            wake.pk,
            {"task": str(wake.task_id), "request_key": wake.request_key},
            {"workflow_id": f"agent-task:{wake.task_id}", "delivered_at": wake.delivered_at}
            if wake.delivered_at
            else None,
        )
    for event in AgentTaskEvent.objects.filter(task_id__in=eligible, pk__in=identifiers["event"]):
        put("event", event.pk, {"task": str(event.task_id), "event": event.kind}, event.payload)
    research_ids, import_ids = set(), set()
    for run in AgentRun.objects.filter(
        task_id__in=eligible, pk__in=identifiers["turn"] | identifiers["model"]
    ).select_related("action"):
        if not include_retained and "system_prompt" not in run.packet:
            continue
        decision = run.response or None
        messages = []
        if run.packet.get("system_prompt"):
            messages.append({"role": "system", "content": run.packet["system_prompt"]})
        if "context" in run.packet:
            messages.append({"role": "user", "content": run.packet["context"]})
        put(
            "turn",
            run.pk,
            {"step": run.step, "objective": run.packet.get("context", {}).get("objective")},
            decision,
        )
        model_output = run.packet.get("model_output", decision)
        if model_output is not None:
            reply = [{"role": "assistant", "content": model_output}]
        else:
            reply = None
        put("model", run.pk, messages or None, reply)
        if reply is None and run.call_metrics.get("error_type"):
            payloads[("model", str(run.pk))]["overmind.output"] = encode(
                {"error_type": run.call_metrics["error_type"], "state": run.state}
            )
        action = getattr(run, "action", None)
        if action:
            if action.operation == "draft_workflow" and action.result.get("authoring_run"):
                research_ids.add(action.result["authoring_run"])
            if action.operation in {
                "capture_signal_traces",
                "capture_selection",
            } and action.result.get("import"):
                import_ids.add(action.result["import"])
            put("tool", action.pk, action_arguments(action), action.result)
    for d in AgentDecisionRequest.objects.filter(
        task_id__in=eligible, pk__in=identifiers["decision"]
    ).select_related("action"):
        put(
            "decision",
            d.pk,
            d.questions
            or d.action.result.get("plan")
            or {"kind": d.kind, "action": str(d.action_id)},
            d.answer if d.answered_at else None,
        )
    execution_ids = set()
    for i in AgentWorkflowInvocation.objects.filter(
        task_id__in=eligible, pk__in=identifiers["automation"]
    ).select_related("execution"):
        if i.execution_id:
            execution_ids.add(i.execution_id)
            research_ids.add(i.execution_id)
        put(
            "automation",
            i.pk,
            {"revision": str(i.revision_id), "parameters": i.parameters},
            i.execution.result if i.execution and i.execution.completed_at else None,
        )
    for n in ExperimentNodeExecution.objects.filter(
        execution_id__in=execution_ids, pk__in=identifiers["node"]
    ):
        put(
            "node",
            n.pk,
            n.inputs,
            n.outputs or ({"error": n.error} if n.error else n.outputs if n.completed_at else None),
        )
    for a in ResearchAssignment.objects.filter(project_id=project_id, pk__in=research_ids):
        put("research", a.pk, a.specification, a.result if a.completed_at else None)
    for action in ResearchAction.objects.filter(
        agent__assignment_id__in=research_ids,
        agent__assignment__project_id=project_id,
        pk__in=identifiers["research_action"],
    ):
        put(
            "research_action",
            action.pk,
            action.arguments,
            action.result if action.completed_at else None,
        )
    assignments = ResearchAssignment.objects.filter(project_id=project_id, pk__in=research_ids)
    for work in WorkshopTask.objects.filter(
        Q(owner_action__run__task_id__in=eligible)
        | Q(pk__in=research_effects.owned_tasks(assignments)),
        project_id=project_id,
        pk__in=identifiers["workshop"],
    ).prefetch_related("actions"):
        actions = {action.sequence: action for action in work.actions.all()}
        bootstrap = actions.get(0)
        result_captured = include_retained or all(
            action.receipt.get("capture_io")
            for action in actions.values()
            if action.name == "reason"
        )
        if include_retained or bootstrap and bootstrap.receipt.get("capture_io"):
            put(
                "workshop",
                work.pk,
                {"objective": work.objective, "sources": work.context_sources},
                (work.result or None) if result_captured else None,
            )
        for action in actions.values():
            if not include_retained and not action.receipt.get("capture_io"):
                continue
            if action.name == "reason":
                put(
                    "workshop_model",
                    action.pk,
                    action.arguments.get("request"),
                    action.receipt.get("response") or action.result or None,
                )
                for number, attempt in action.receipt.get("provider_attempts", {}).items():
                    response = action.receipt.get("response") or {}
                    output = (
                        response
                        if attempt.get("response_id")
                        and attempt["response_id"] == (response.get("body") or {}).get("id")
                        else attempt
                    )
                    put(
                        "workshop_attempt",
                        f"{action.pk}:{number}",
                        action.arguments.get("request"),
                        output,
                    )
            else:
                arguments = action.arguments
                previous = actions.get(action.sequence - 1)
                if previous and previous.name == "reason":
                    for call in (previous.receipt.get("response", {}).get("body") or {}).get(
                        "output", []
                    ):
                        if call.get("type") == "function_call" and call.get(
                            "call_id"
                        ) == arguments.get("call"):
                            arguments = call.get("arguments")
                            break
                put(
                    "workshop_tool",
                    action.pk,
                    arguments,
                    {"receipt": action.receipt, "result": action.result}
                    if action.state in {"completed", "failed", "unknown"}
                    else None,
                )
    for landing in DatasetImport.objects.filter(dataset__project_id=project_id, pk__in=import_ids):
        put(
            "import",
            landing.pk,
            landing.inputs,
            landing.result or ({"error": landing.error} if landing.error else None),
        )
    return payloads
