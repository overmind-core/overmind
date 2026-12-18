from django.db import transaction
from pydantic import Field

from overbae.core.errors import InputValidationError
from overbae.models import Cell, DataPartitionPlan
from overbae.services import context_graph
from overbae.services.agents import findings
from overbae.services.agents.contracts import NativeObservation
from overbae.services.datasets import partition_plans
from overbae.services.mcp.contracts.model_workflows import PartitionRecipe
from overbae.services.platform_operations import lifecycle as native_lifecycle
from overbae.services.platform_operations.contracts import Arguments, CellID, Operation, Result
from overbae.tasks.data_partitions import build_plan


class Partition(Arguments):
    source_cell: CellID
    name: str = Field(min_length=1, max_length=255)
    recipe: PartitionRecipe


class PartitionResult(Result):
    plan: dict


def propose(caller, args):
    cell = (
        Cell.objects.select_related("dataset")
        .filter(pk=args.source_cell, dataset__project=caller.project, state="ok")
        .first()
    )
    if cell is None or not cell.rows:
        raise InputValidationError("Select a published, nonempty source cell in this project")
    partition_plans.refuse_sealed([cell])
    plan = {
        "source_cell": str(cell.pk),
        "source_fingerprint": cell.fingerprint,
        "name": args.name,
        "recipe": partition_plans.validate_recipe(args.recipe.model_dump()),
    }
    return {"plan": {**plan, "fingerprint": context_graph.fingerprint(plan)}}


def start(action):
    task = action.run.task
    spec = action.result["plan"]
    cell = Cell.objects.select_related("dataset").get(
        pk=spec["source_cell"],
        dataset__project=task.project,
        fingerprint=spec["source_fingerprint"],
    )
    partition_plans.refuse_sealed([cell])
    plan = partition_plans.request_plan(
        task.project,
        source_cell=cell,
        name=spec["name"],
        request_key=f"agent-partition:{action.pk}",
        recipe=spec["recipe"],
    )
    action.result.update(state=plan.state, partition=str(plan.pk))
    action.save(update_fields=["result"])
    if plan.state == "queued":
        transaction.on_commit(lambda: build_plan.delay(str(plan.pk)))


def owned(action):
    return DataPartitionPlan.objects.get(
        project_id=action.run.task.project_id,
        pk=action.result["partition"],
        request_key=f"agent-partition:{action.pk}",
    )


def settle(action):
    plan = owned(action)
    if plan.state == "cancelled":
        return NativeObservation(
            state="cancelled", cancellation_acknowledged=True, result={"state": "cancelled"}
        )
    if plan.state in {"queued", "running"}:
        return NativeObservation(state="running")
    result = {**action.result, "state": plan.state}
    if plan.state == "completed":
        result["members"] = [
            {
                "role": m.role,
                "cell": str(m.cell_id),
                "fingerprint": m.cell.fingerprint,
                "rows": m.cell.rows,
                "fit": m.cell.fit(),
            }
            for m in plan.members.select_related("cell").order_by("role")
        ]
    else:
        result["error"] = plan.error
    return NativeObservation(
        state="succeeded" if plan.state == "completed" else "failed", result=result
    )


def cancel(action):
    partition_plans.cancel(owned(action))
    return settle(action)


def check_acceptance(caller, action, request):
    spec = action.result["plan"]
    source_stamps = findings.cell_stamps(
        caller, [{"cell": spec["source_cell"], "fingerprint": spec["source_fingerprint"]}]
    )
    observed = settle(action)
    members = observed.result.get("members", [])
    retained = {
        (item["role"], item["cell"], item["fingerprint"])
        for item in action.result.get("members", [])
    }
    if {(item["role"], item["cell"], item["fingerprint"]) for item in members} != retained:
        return findings.unavailable("changed_outputs", "The retained partition membership changed")
    stamps = (
        findings.cell_stamps(
            caller, members, references=request.references, sealed_publication=True
        )
        if members
        else {}
    )
    evidence = {"artifact": [f"cell:{member['cell']}" for member in members]}
    stamps.update(source_stamps)
    return findings.completed_native(caller, action, request, observed, evidence, stamps=stamps)


def native_identity(action):
    plan = owned(action)
    return [
        native_lifecycle.reference(
            "partition",
            plan,
            {
                "source": plan.source_cell_id,
                "source_fingerprint": plan.source_fingerprint,
                "recipe": plan.recipe,
            },
            request_key=plan.request_key,
        )
    ]


OPERATIONS = (
    Operation(
        "partition_dataset",
        "Split a pinned version into reproducible, disjoint train, development, calibration and sealed final partitions. Prepare verified references before sealing a labeled final holdout. Group related sessions to prevent leakage. Returns each version ID, row count and measured consumer compatibility.",
        Partition,
        propose,
        PartitionResult,
        "propose",
        "bot",
        start_action=start,
        execution="async",
        native_identity=native_identity,
        acceptance_validators=("artifact.retained.v1",),
        check_acceptance=check_acceptance,
        cancellation="cooperative",
        settle_action=settle,
        completion_event=True,
        cancel_action=cancel,
        receipt_fields=("state", "partition", "members"),
        artifact_fields=("members",),
        output_kinds=("artifact",),
        outputs=lambda result: {
            "artifact": ["cell:" + member["cell"] for member in result.get("members", [])]
        },
    ),
)
