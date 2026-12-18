from django.db import transaction
from pydantic import Field

from overbae.core.errors import DatasetError, InputValidationError
from overbae.models import AgentAction, Cell, WorkshopTask
from overbae.services import (
    context_graph,
    execution_mandates,
    research_model_catalog,
    research_workshop,
)
from overbae.services.agents import budgets, findings
from overbae.services.agents.contracts import NativeObservation
from overbae.services.agents.decisions import dispatch_authority
from overbae.services.datasets import dispatch, use
from overbae.services.platform_operations import lifecycle as native_lifecycle
from overbae.services.platform_operations.contracts import Arguments, CellID, Operation
from overbae.services.platform_operations.preparation import Planned, source
from overbae.services.workshop_agent import lifecycle, sandbox
from overbae.services.workshop_agent.contracts import StartTask


class Source(Arguments):
    cell: CellID
    fingerprint: str = Field(min_length=1, max_length=128)


class Assembly(Arguments):
    source: Source
    controls: list[Source] = Field(default_factory=list, max_length=16)
    objective: str = Field(min_length=1, max_length=12000)


def propose(caller, args):
    pins = []
    for item in [args.source, *args.controls]:
        cell = source(caller.project, item.cell, item.fingerprint)
        pins.append({"cell": str(cell.pk), "fingerprint": cell.fingerprint})
    if len({p["cell"] for p in pins}) != len(pins):
        raise InputValidationError("Select distinct source versions")
    plan = {"sources": pins, "objective": args.objective}
    return {"plan": {**plan, "fingerprint": context_graph.fingerprint(plan)}}


def require_owner(work):
    action = (
        AgentAction.objects.select_related("run__task")
        .filter(
            dispatch_authority(),
            pk=work.owner_action_id,
            operation="assemble_dataset",
            run__task__project_id=work.project_id,
            run__task__created_by_id=work.created_by_id,
        )
        .first()
    )
    if action is None:
        raise DatasetError("Workshop delegation authority has ended", code="permission_denied")
    owner = action.run.task
    native_lifecycle.require_authority(
        action, {"kind": "workshop_task", "id": str(work.pk), "request_key": work.request_key}
    )
    if (
        owner.grant.get("operations") is not None
        and action.operation not in owner.grant["operations"]
    ):
        raise DatasetError("Workshop operation is outside the task grant", code="permission_denied")
    budgets.require_compute_allowance(owner, action)


@transaction.atomic
def start(action):
    task = action.run.task
    budgets.require_compute_allowance(task, action)
    plan = action.result["plan"]
    cells = [source(task.project, pin["cell"], pin["fingerprint"]) for pin in plan["sources"]]
    for cell in cells:
        use.freeze(cell)
    action.save(update_fields=["result"])
    previous = WorkshopTask.objects.filter(owner_action=action, project=task.project).first()
    # The immutable source can be open in another Workshop. Each delegation publishes to its own dataset.
    destination = (
        previous.dataset_id
        if previous
        else dispatch.create_dataset(
            project=task.project,
            user=task.created_by,
            name=f"{cells[0].dataset.name[:160]} · Workshop",
            brief=plan["objective"],
            infer_capability=False,
        ).pk
    )
    work = lifecycle.start(
        lifecycle.NativeGrant(
            task.project,
            task.created_by,
            owner_action=action,
            execution_mandate=execution_mandates.admission(
                roots=[f"cell:{cell.pk}" for cell in cells], families=["read", "prepare"]
            ),
        ),
        StartTask(
            dataset=destination,
            objective=plan["objective"],
            request_key=f"agent-workshop:{action.pk}",
        ),
    )
    action.result = {**action.result, "state": "submitted", "workshop": str(work.pk)}
    action.save(update_fields=["result"])
    native_lifecycle.bind(action)
    bootstrap, created = lifecycle.claim(work.pk, 0, "prepare_workshop_environment", {})
    if created:
        bootstrap.receipt = {**bootstrap.receipt, "source_cell": str(cells[0].pk)}
        bootstrap.save(update_fields=["receipt"])
    elif research_workshop.pinned_source(work) != str(cells[0].pk):
        raise InputValidationError("Retained Workshop source changed")
    for cell in cells[1:]:
        lifecycle.retain_source(work, cell.pk)
    action.result = {**action.result, "state": "submitted", "workshop": str(work.pk)}
    action.save(update_fields=["result"])


def settle(action):
    task = action.run.task
    work = WorkshopTask.objects.select_related("owner_action").get(
        owner_action=action, owner_action__run__task=task, project=task.project
    )
    if work.state not in research_workshop.SETTLED:
        return NativeObservation(state="running")
    if work.state == "cancelled":
        stopped = bool(work.workspace.get("stopped_at"))
        return NativeObservation(
            state="cancelled" if stopped else "cancel_requested",
            cancellation_acknowledged=stopped,
            result={"state": "cancelled" if stopped else "cancel_requested"},
        )
    record = research_workshop.describe(work)
    selected = set(work.result.get("outputs", []))
    publications = record.get("publications") or (
        [record["published"]] if record["published"] else []
    )
    publications = [
        item
        for item in publications
        if item["prepared"]["cell"] in selected
        or any(member["cell"] in selected for member in item["outputs"])
    ]
    published = (
        record["published"]
        if record["published"] in publications
        else next(iter(publications), None)
    )
    record["published"] = published
    if "publications" in record:
        record["publications"] = publications
    members = [
        member
        for publication in publications
        for member in [publication["prepared"], *publication["outputs"]]
    ]
    cells = {
        str(c.pk): c
        for c in Cell.objects.filter(
            pk__in=[member["cell"] for member in members], dataset__project=task.project
        )
    }
    for member in members:
        cell = cells[member["cell"]]
        member["fingerprint"] = cell.fingerprint
        member["fit"] = cell.fit()
        if member.get("role") != "final" and (
            capacity := research_model_catalog.training_context_fit(cell)
        ):
            member["model_context_fit"] = capacity
        if member.get("role") == "final":
            member["access"] = "sealed"
    state = work.state
    if state == "completed" and not published:
        state = "failed"
    return NativeObservation(
        state="succeeded" if state == "completed" else "failed",
        result={**action.result, **record, "state": state, "workshop_state": work.state},
    )


def cancel(action):
    work = WorkshopTask.objects.get(owner_action=action, project_id=action.run.task.project_id)
    lifecycle.control(action.run.task.project, work.pk, "cancel")
    stopped = sandbox.stop(work)
    return NativeObservation(
        state="cancelled" if stopped else "cancel_requested",
        cancellation_acknowledged=stopped,
        result={"state": "cancelled" if stopped else "cancel_requested"},
    )


def outputs(result):
    if result.get("state") != "completed" or not result.get("published"):
        return {}
    publications = result.get("publications") or [result["published"]]
    return {
        "artifact": list(
            dict.fromkeys(
                f"cell:{member['cell']}"
                for publication in publications
                for member in [publication["prepared"], *publication["outputs"]]
            )
        )
    }


def check_acceptance(caller, action, request):
    source_stamps = findings.cell_stamps(caller, action.result["plan"]["sources"])
    observed = settle(action)

    def members(result):
        return [
            member
            for publication in result.get("publications")
            or ([result["published"]] if result.get("published") else [])
            for member in [publication["prepared"], *publication["outputs"]]
        ]

    current, retained = members(observed.result), members(action.result)
    if {item["cell"]: item.get("fingerprint") for item in current} != {
        item["cell"]: item.get("fingerprint") for item in retained
    }:
        return findings.unavailable("changed_outputs", "The retained Workshop publications changed")
    stamps = (
        findings.cell_stamps(
            caller, current, references=request.references, sealed_publication=True
        )
        if current
        else {}
    )
    stamps.update(source_stamps)
    return findings.completed_native(
        caller, action, request, observed, outputs(observed.result), stamps=stamps
    )


def native_identity(action):
    work = WorkshopTask.objects.get(owner_action=action, project_id=action.run.task.project_id)
    return [
        native_lifecycle.reference(
            "workshop_task",
            work,
            {
                "dataset": work.dataset_id,
                "objective": work.objective,
                "mandate": work.execution_mandate,
            },
            request_key=work.request_key,
        )
    ]


OPERATIONS = (
    Operation(
        "assemble_dataset",
        "Delegate a data objective to the native Data Workshop agent. Supply a pinned source and optional pinned controls. Workshop inspects examples, chooses supervision, authors and validates the transformation, and returns verified published cells and partition evidence or a concrete evidence gap.",
        Assembly,
        propose,
        Planned,
        "propose",
        "bot",
        start_action=start,
        execution="async",
        native_identity=native_identity,
        acceptance_validators=("artifact.retained.v1",),
        check_acceptance=check_acceptance,
        cancellation="physical",
        settle_action=settle,
        completion_event=True,
        cancel_action=cancel,
        artifact_fields=("workshop", "published", "publications", "state"),
        receipt_fields=(
            "workshop",
            "workshop_state",
            "published",
            "publications",
            "summary",
            "state",
        ),
        output_kinds=("artifact",),
        outputs=outputs,
    ),
)
