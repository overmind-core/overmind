"""Reopen the retained inputs behind a Workshop example or transformation."""

from typing import Literal
from uuid import UUID

from django.db.models import Q
from pydantic import Field

from agent_runtime.contracts import Contract
from overbae.core.errors import DatasetError
from overbae.models import Cell, DataPartitionMember, DatasetPipelineRun, ResearchAction
from overbae.services import context_graph, research_evidence, trace_models
from overbae.services.agents import trace_payloads
from overbae.services.datasets import partition_plans, pipeline_packages, rows, store
from overbae.services.workshop_agent import captures, lifecycle


class CaseEvidence(Contract):
    cell: UUID = Field(description="Readable source, training, or development version.")
    row: int = Field(ge=0, description="Zero-based row position in this exact version.")
    tool_call_id: str = Field(
        default="",
        max_length=256,
        description="Original tool call ID from the model's pre-action conversation or its proposed calls. Omit for the available calls.",
    )
    field: Literal["arguments", "result"] = "result"
    offset: int = Field(default=0, ge=0)


def require_read(task, *names):
    lifecycle.authorise(task)
    if not captures.granted(task, *names):
        raise DatasetError("Source read is outside the delegated grant.", code="permission_denied")


def cell_version(task, identifier):
    cell = (
        Cell.objects.select_related("dataset")
        .filter(pk=identifier, dataset__project=task.project, state="ok")
        .first()
    )
    if not cell:
        raise DatasetError("Dataset version unavailable.")
    partition_plans.refuse_sealed(partition_plans.related_cells(cell))
    return lifecycle.source(task, cell)


def case_evidence(task, args):
    require_read(task, "query_dataset_version", "inspect_trace_evidence", "inspect_workload")
    cell = cell_version(task, args.cell)
    if DataPartitionMember.objects.filter(
        plan__project=task.project,
        role="final",
        plan__source_cell__in=partition_plans.related_cells(cell),
    ).exists():
        raise DatasetError("Select a readable member of this partition to inspect a case.")
    chosen = store.read_rows(rows.frame_path(cell), [args.row])
    if not chosen:
        raise DatasetError("Row outside the selected version.")
    row = chosen[0]
    try:
        model_id = UUID(str(row.get("source_model_action") or row.get("original_action")))
        session = UUID(str(row.get("conversation_id") or row.get("original_session")))
    except ValueError as exc:
        raise DatasetError("Row has no originating research model action and assignment.") from exc
    as_of = task.owner_action.run.task.event.created_at
    decisions = ResearchAction.objects.filter(
        agent__assignment__project=task.project,
        agent__assignment_id=session,
        pk=model_id,
        tool="model",
        state="completed",
        completed_at__lte=as_of,
    ).exclude(agent__assignment__in=context_graph.final_assignments(task.project))
    decision = decisions.select_related("agent__assignment").first()
    if not decision:
        raise DatasetError("Originating model call unavailable in this project.")
    parts = (decision.trace_context or {}).get("traceparent", "").split("-")
    member = {
        "action": str(decision.pk),
        "trace_id": parts[1] if len(parts) == 4 else "",
        "span_id": parts[2] if len(parts) == 4 else "",
    }
    original = trace_models.invocation_cases(task.project, [member], [decision.pk], as_of=as_of)[0]
    before = {
        m["tool_call_id"]
        for m in original["input"]["messages"]
        if m.get("role") == "tool" and m.get("tool_call_id")
    }
    after = {c["id"] for c in original["output"].get("calls") or [] if c.get("id")}
    matched = (
        ResearchAction.objects.filter(agent=decision.agent, completed_at__lte=as_of)
        .filter(
            Q(request_key__in=before, completed_at__lte=decision.created_at)
            | Q(request_key__in=after, created_at__gte=decision.created_at)
        )
        .exclude(tool="model")
    )
    if not args.tool_call_id:
        ids = list(
            matched.order_by("created_at", "pk").values_list("request_key", "tool", "state")[
                args.offset : args.offset + 21
            ]
        )
        page = ids[:20]
        return {
            "model_action": str(decision.pk),
            "calls": [
                {
                    "tool_call_id": key,
                    "tool": tool,
                    "state": state,
                    "timing": "pre_decision" if key in before else "outcome",
                }
                for key, tool, state in page
            ],
            "next_offset": args.offset + 20 if len(ids) > 20 else None,
        }
    action = matched.filter(request_key=args.tool_call_id).first()
    if not action:
        raise DatasetError("No matching retained tool execution at this point in the case.")
    assignment = decision.agent.assignment
    for source in research_evidence.action_sources(assignment, action):
        if source == "unresolved_evidence":
            raise DatasetError("Retained tool evidence has unresolved source permissions.")
        cell_version(task, source)
    projection = (
        research_evidence.action_result
        if args.field == "result"
        else research_evidence.action_arguments
    )
    authorized = projection(assignment, action)
    stored = action.result if args.field == "result" else action.arguments
    value = trace_payloads.encode(authorized)
    end = args.offset + 2400
    return {
        "model_action": str(decision.pk),
        "receipt": str(action.pk),
        "tool": action.tool,
        "timing": "pre_decision" if args.tool_call_id in before else "outcome",
        "field": args.field,
        "evidence": "retained" if authorized == stored else "current_authorized_projection",
        "excerpt": value[args.offset : end],
        "next_offset": end if end < len(value) else None,
    }


class PreparationSource(Contract):
    cell: UUID
    path: str = Field(default="", max_length=256)
    offset: int = Field(default=0, ge=0)


def preparation_source(task, args):
    require_read(task, "read_project_records", "query_dataset_version")
    cell = cell_version(task, args.cell)
    member = (
        DataPartitionMember.objects.filter(
            cell=cell, plan__project=task.project, plan__state="completed"
        )
        .select_related("plan")
        .first()
    )
    parent = cell_version(task, member.plan.source_cell_id) if member else cell
    run = (
        DatasetPipelineRun.objects.filter(
            dataset__project=task.project, output=parent, state="completed", mode="publish"
        )
        .select_related("pipeline__package", "source__dataset", "artifact__dataset")
        .order_by("-created_at")
        .first()
    )
    if not run or not run.pipeline_id or not run.pipeline.package_id:
        raise DatasetError("This version has no retained executable publication.")
    lifecycle.source(task, run.source)
    if run.artifact_id:
        lifecycle.source(task, run.artifact)
    package = run.pipeline.package
    if package.project_id != task.project_id:
        raise DatasetError("Source package unavailable.")
    for source in pipeline_packages.authored_sources(package):
        if source == "unresolved_evidence":
            raise DatasetError("Source package authorship cannot be verified.")
        cell_version(task, source)
    result = {
        "run": str(run.pk),
        "source_cell": str(run.source_id),
        "source_fingerprint": run.source_fingerprint,
        "package": str(package.pk),
        "sha256": package.sha256,
        "files": [item["path"] for item in package.inventory],
    }
    if args.path:
        result["file"] = pipeline_packages.source_file(
            package, args.path, offset=args.offset, limit=2400
        )
    return result
