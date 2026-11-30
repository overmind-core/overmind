import json
from types import SimpleNamespace

from overbae.core.errors import InputValidationError
from overbae.models import Cell, DataPartitionPlan
from overbae.services.datasets import partition_assignment, partition_plans

# How a source may be read once rows of it are held out. They say nothing of what the data
# is, so a stage's identity leaves them out: a run before the hold and one after reuse the
# same results.
ACCESS_PINS = ("_cached_partition", "_metadata_only")


def pin(project, document):
    # The native research dispatcher imports the compiler through its flow tool.
    from overbae.services.research_tools import source_boundary

    # A file uploaded again holds the same rows under another cell: matched by its bytes.
    sealed, denied, hashes, sealed_hashes = source_boundary(
        SimpleNamespace(project=project, specification={})
    )
    nodes = {node["id"]: node for node in document["nodes"]}
    for node in nodes.values():
        for name in ACCESS_PINS:
            node["config"].pop(name, None)
    for source in nodes.values():
        if (
            source["kind"] != "data"
            or not isinstance(source["config"].get("cell"), str)
            or (
                source["config"]["cell"] not in denied
                and source["config"].get("fingerprint") not in hashes
            )
        ):
            continue
        cell_id = source["config"]["cell"]
        edges = [edge for edge in document["edges"] if edge["source"] == source["id"]]
        if (
            cell_id in sealed
            or source["config"].get("fingerprint") in sealed_hashes
            or any(
                output["node"] == source["id"] for output in document.get("outputs", {}).values()
            )
        ):
            raise InputValidationError(
                f"{source['id']} holds rows held out for final evaluation, so no stage or "
                "output can read it. Remove it, or read the train and development partitions "
                "made from it."
            )
        # Nothing reads a source no stage is connected to: a flow that trains on the partitions
        # already made from it may leave it where the request attached it.
        for edge in edges:
            target = nodes[edge["target"]]
            operation = target.get("operation") or {}
            arguments = operation.get("arguments", {})
            if (operation.get("tool"), arguments.get("name")) == ("platform", "prepare_dataset"):
                # The compiler independently requires an identical verified preparation;
                # partitions of its output preserve inherited final rows.
                continue
            if (
                target["kind"] != "split"
                or operation.get("tool") != "platform"
                or arguments.get("name") != "create_data_partition"
            ):
                raise InputValidationError(
                    "A sealed source can only reuse its exact retained partition"
                )
            recipe = partition_assignment.validate_recipe(
                arguments.get("arguments", {}).get("recipe")
            )
            cell = Cell.objects.select_related("dataset").get(
                pk=cell_id, dataset__project=project, fingerprint=source["config"]["fingerprint"]
            )
            plan = partition_plans.verified_plan(cell, recipe)
            if plan is None:
                made = (
                    DataPartitionPlan.objects.filter(
                        project=project, source_cell_id=cell_id, state="completed"
                    )
                    .order_by("created_at")
                    .first()
                )
                kept = (
                    f" Its partition has fractions {json.dumps(made.recipe['fractions'])}: give the "
                    "split "
                    "that recipe, or connect train and development to that partition's "
                    "datasets and remove the split."
                    if made
                    else " Connect train and development to the partitions made from it and "
                    "remove the split."
                )
                raise InputValidationError(
                    f"{source['id']} was already partitioned, and its final rows stay final: it "
                    f"cannot be split another way.{kept}"
                )
            target["config"]["_cached_partition"] = str(plan.pk)
        source["config"]["_metadata_only"] = True
    return document


def member_cell(project, document, edge):
    """The cell behind a connected output when it is already known: a dataset stage's cell, or
    the member of a partition that exists for a split stage's source and recipe."""
    nodes = {node["id"]: node for node in document["nodes"]}
    producer = nodes[edge["source"]]
    if producer["kind"] == "data":
        return producer["config"].get("cell")
    feeding = next(
        (nodes[item["source"]] for item in document["edges"] if item["target"] == producer["id"]),
        None,
    )
    if producer["kind"] != "split" or feeding is None or feeding["kind"] != "data":
        return None
    recipe = (
        (producer.get("operation") or {}).get("arguments", {}).get("arguments", {}).get("recipe")
    )
    try:
        recipe = partition_assignment.validate_recipe(recipe)
    except (InputValidationError, ValueError):
        return None
    cell = (
        Cell.objects.select_related("dataset")
        .filter(
            pk=feeding["config"].get("cell"),
            fingerprint=feeding["config"].get("fingerprint"),
            dataset__project=project,
        )
        .first()
    )
    plan = partition_plans.verified_plan(cell, recipe) if cell else None
    member = plan and plan.members.filter(role=edge["output"]).first()
    return str(member.cell_id) if member else None


def source(execution, node):
    cell = Cell.objects.select_related("dataset").get(
        pk=node["config"]["cell"], dataset__project=execution.assignment.project
    )
    if cell.fingerprint != node["config"]["fingerprint"]:
        raise InputValidationError("The retained partition source changed")
    return cell


def outputs(execution, node):
    # The executor owns the shared binding shape, including sealed output roles.
    from overbae.services.experiment_execution import cell_output

    plan = DataPartitionPlan.objects.get(
        pk=node["config"]["_cached_partition"],
        project=execution.assignment.project,
        state="completed",
    )
    return {
        member.role: {
            **cell_output(member.cell, sealed=member.role == "final"),
            "partition": str(plan.pk),
        }
        for member in plan.members.select_related("cell__dataset")
    }
