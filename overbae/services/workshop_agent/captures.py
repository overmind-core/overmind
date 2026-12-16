import time
from datetime import datetime
from typing import Literal

from django.db import transaction
from pydantic import Field

from agent_runtime.contracts import Contract
from overbae.core.errors import DatasetError
from overbae.models import AgentAction, DatasetImport, WorkshopAction
from overbae.services import context_graph, trace_models
from overbae.services.datasets import dispatch
from overbae.services.workshop_agent import lifecycle


class WorkloadCases(Contract):
    role: str = Field(min_length=1, max_length=128)
    tool: str = Field(min_length=1, max_length=128)
    states: list[Literal["failed", "completed"]] = Field(
        default_factory=lambda: ["failed", "completed"], min_length=1, max_length=2
    )
    days: int = Field(default=7, ge=1, le=31)
    sessions_per_state: int = Field(default=12, ge=1, le=32)
    offset: int = Field(default=0, ge=0)


def granted(task, *operations):
    if not task.owner_action_id:
        return False
    grant = (
        AgentAction.objects.filter(pk=task.owner_action_id, run__task__project_id=task.project_id)
        .values_list("run__task__grant", flat=True)
        .get()
    )
    names = grant.get("operations")
    return "read" in grant.get("families", []) and (
        names is None or set(operations).issubset(names)
    )


def authorize(task):
    lifecycle.mutation(task)
    if not granted(task, "capture_selection", "inspect_workload"):
        raise DatasetError(
            "Workload capture exceeds the delegated grant.", code="permission_denied"
        )


def require_owner(landing):
    action = (
        WorkshopAction.objects.select_related("task")
        .filter(
            pk=landing.inputs["workshop_action"],
            name="capture_workload_cases",
            task__project_id=landing.dataset.project_id,
            receipt__dataset=str(landing.dataset_id),
        )
        .first()
    )
    if not action:
        raise DatasetError(
            "The workload capture has no originating Workshop action.", code="permission_denied"
        )
    authorize(action.task)


def gather(task, args):
    # The platform operation registry dispatches to this Workshop.
    from overbae.services.platform_operations import execute
    from overbae.services.platform_operations.contracts import Caller

    owner = task.owner_action.run.task
    caller = Caller(task.project, owner.event.created_at, task=owner)
    members, populations = {}, {}
    for state in dict.fromkeys(args.states):
        result = execute(
            "inspect_workload",
            caller,
            {
                "service": trace_models.RESEARCH_SERVICE,
                "role": args.role,
                "action_tool": "model",
                "include_tool_outcomes": True,
                "outcome": {"tool": args.tool, "state": state},
                "days": args.days,
                "limit": args.sessions_per_state,
                "offset": args.offset,
            },
        )
        populations[state] = {
            "sessions": result["distinct_assignments"],
            "next_offset": result["next_offset"],
        }
        members.update({m["action"]: m for m in result["examples"] if m["stored_request"]})
    if not members:
        raise DatasetError("No stored requests matched this role, tool and time window.")
    cases = trace_models.invocation_cases(
        task.project, members.values(), list(members), as_of=datetime.fromisoformat(result["end"])
    )
    return cases, {
        "selection": args.model_dump(),
        "start": result["start"],
        "end": result["end"],
        "incumbent": result["incumbent"],
        "populations": populations,
        "model_actions": sorted(members),
        "inputs_fingerprint": context_graph.fingerprint(cases),
    }


def submit(task, action, args):
    authorize(task)
    if not action.receipt.get("dataset"):
        cases, evidence = gather(task, args)
        with transaction.atomic():
            current = WorkshopAction.objects.select_for_update().get(pk=action.pk, task=task)
            authorize(task)
            if not current.receipt.get("dataset"):
                dataset = dispatch.create_dataset(
                    project=task.project,
                    user=task.created_by,
                    name=f"{args.role} · {args.tool} workload cases",
                    source={"rows": cases},
                    infer_capability=False,
                    workshop_action=action.pk,
                )
                current.receipt = {**evidence, "dataset": str(dataset.pk)}
                current.save(update_fields=["receipt"])
            action.receipt = current.receipt
    return DatasetImport.objects.get(
        dataset_id=action.receipt["dataset"], dataset__project=task.project
    )


def capture(task, action, args):
    landing = submit(task, action, args)
    deadline = time.monotonic() + 240
    while landing.state in {"queued", "running"}:
        authorize(task)
        if time.monotonic() >= deadline:
            raise DatasetError(
                f"Capture is still landing in dataset {landing.dataset_id}. Inspect the existing dataset before retrying."
            )
        time.sleep(1)
        landing.refresh_from_db(fields=["state", "result", "error"])
    identifier = landing.result.get("cells", {}).get(str(landing.dataset_id))
    if not identifier:
        raise DatasetError(landing.error or "The captured source has no published version.")
    cell = lifecycle.retain_source(task, identifier)
    return {
        "dataset": str(cell.dataset_id),
        "cell": str(cell.pk),
        "fingerprint": cell.fingerprint,
        "rows": cell.rows,
        "path": f"/workspace/inputs/context/{cell.pk}.parquet",
        "populations": action.receipt["populations"],
        "incumbent": action.receipt["incumbent"],
    }
