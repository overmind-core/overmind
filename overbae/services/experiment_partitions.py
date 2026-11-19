from types import SimpleNamespace

from overbae.core.errors import InputValidationError
from overbae.models import Cell, DataPartitionPlan
from overbae.services.datasets import partition_assignment, rows


def pin(project, document):
    # The native research dispatcher imports the compiler through its flow tool.
    from overbae.services.research_tools import denied_cells

    sealed, denied = denied_cells(SimpleNamespace(project=project, specification={}))
    nodes = {node["id"]: node for node in document["nodes"]}
    for node in nodes.values():
        node["config"].pop("_cached_partition", None)
        node["config"].pop("_metadata_only", None)
    for source in nodes.values():
        if (
            source["kind"] != "data"
            or not isinstance(source["config"].get("cell"), str)
            or source["config"].get("cell") not in denied
        ):
            continue
        cell_id = source["config"]["cell"]
        edges = [edge for edge in document["edges"] if edge["source"] == source["id"]]
        if (
            cell_id in sealed
            or not edges
            or any(
                output["node"] == source["id"] for output in document.get("outputs", {}).values()
            )
        ):
            raise InputValidationError("Sealed data cannot be exposed as a flow source")
        for edge in edges:
            target = nodes[edge["target"]]
            operation = target.get("operation") or {}
            arguments = operation.get("arguments", {})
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
            plan = (
                DataPartitionPlan.objects.filter(
                    project=project,
                    source_cell_id=cell_id,
                    source_fingerprint=source["config"]["fingerprint"],
                    state="completed",
                    recipe=recipe,
                )
                .order_by("created_at")
                .first()
            )
            if plan is None:
                raise InputValidationError(
                    "The sealed source requires its original partition policy; use new data for a different split"
                )
            members = list(plan.members.select_related("cell__dataset"))
            if {member.role for member in members} != recipe["fractions"].keys():
                raise InputValidationError("The retained partition is incomplete")
            for member in members:
                rows.verify(member.cell)
            target["config"]["_cached_partition"] = str(plan.pk)
        source["config"]["_metadata_only"] = True
    return document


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
