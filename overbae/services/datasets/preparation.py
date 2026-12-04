from graphlib import CycleError, TopologicalSorter
from uuid import UUID

from django.db.models import F, OuterRef, Q, Subquery

from overbae.models import (
    Cell,
    DataExploration,
    DataPartitionMember,
    DataPartitionPlan,
    Dataset,
    DatasetPipelineRun,
    WorkshopTask,
)
from overbae.services.datasets.lifecycle import DatasetError


def describe(dataset, *, cell=None, include_siblings=True):
    selected = cell or dataset.active_cell
    nodes, edges, visited_plans, visited_runs = {}, {}, set(), set()

    def visit(current, role=""):
        identity = str(current.pk)
        if identity in nodes:
            if role:
                nodes[identity]["role"] = role
            return
        if len(nodes) >= 200:
            raise DatasetError(
                "This preparation exceeds 200 cells. Inspect its source datasets separately.",
                code="preparation_limit",
            )
        nodes[identity] = {
            "cell": current,
            "dataset": str(current.dataset_id),
            "dataset_name": current.dataset.name,
            "intent": current.dataset.intent,
            "train_format": current.dataset.train_format,
            "role": role,
        }
        member = (
            DataPartitionMember.objects.filter(
                cell=current,
                plan__project_id=dataset.project_id,
                plan__source_cell__dataset__project_id=dataset.project_id,
            )
            .select_related("plan__source_cell__dataset")
            .first()
        )
        if member and member.plan.source_fingerprint == member.plan.source_cell.fingerprint:
            nodes[identity]["role"] = member.role
            parent = member.plan.source_cell
            visit(parent)
            edges[(str(parent.pk), identity)] = {
                "source": str(parent.pk),
                "target": identity,
                "kind": "split",
                "value": member.role,
            }
            if include_siblings:
                add_members(member.plan)
            return
        derivation = (
            DataExploration.objects.filter(
                output_dataset_id=current.dataset_id,
                project_id=dataset.project_id,
                state="completed",
                kind="derive",
                report__output__id=identity,
                report__output__fingerprint=current.fingerprint,
                source_cell__dataset__project_id=dataset.project_id,
            )
            .select_related("source_cell__dataset")
            .first()
        )
        if derivation and derivation.source_fingerprint == derivation.source_cell.fingerprint:
            parent = derivation.source_cell
            visit(parent)
            edges[(str(parent.pk), identity)] = {
                "source": str(parent.pk),
                "target": identity,
                "kind": "derived",
                "value": "",
            }
            return
        if (current.review or {}).get("kind") == "attachment" and current.input_fingerprint:
            parent = (
                Cell.objects.filter(
                    dataset_id=current.dataset_id,
                    state="ok",
                    position__lt=current.position,
                    fingerprint=current.input_fingerprint,
                )
                .select_related("dataset")
                .order_by("-position")
                .first()
            )
            if parent:
                visit(parent)
                edges[(str(parent.pk), identity)] = {
                    "source": str(parent.pk),
                    "target": identity,
                    "kind": "attachment",
                    "value": "",
                }
            return
        try:
            run_id = UUID(str((current.review or {}).get("run")))
        except ValueError:
            return
        run = DatasetPipelineRun.objects.filter(
            pk=run_id,
            dataset_id=current.dataset_id,
            state="completed",
            mode="publish",
        ).first()
        if run is None:
            return
        step = next(
            (
                step
                for step in run.result.get("steps", [])
                if step.get("output_cell") == identity
                and step.get("output_fingerprint") == current.fingerprint
            ),
            None,
        )
        if step is None:
            return
        for entry in step.get("inputs", []):
            parent = (
                Cell.objects.filter(
                    pk=entry["cell"],
                    fingerprint=entry["fingerprint"],
                    state="ok",
                    dataset__project_id=dataset.project_id,
                )
                .select_related("dataset")
                .first()
            )
            if parent:
                visit(parent)
                edges[(str(parent.pk), identity)] = {
                    "source": str(parent.pk),
                    "target": identity,
                    "kind": "condition" if step.get("condition") else "step",
                    "value": step.get("condition", ""),
                }
            else:
                nodes[identity]["unresolved_inputs"] = (
                    nodes[identity].get("unresolved_inputs", 0) + 1
                )
        if include_siblings and current.pk == run.output_id and run.pk not in visited_runs:
            visited_runs.add(run.pk)
            fingerprints = {
                entry["output_cell"]: entry["output_fingerprint"]
                for entry in run.result.get("steps", [])
                if entry.get("output_cell") and entry.get("output_fingerprint")
            }
            for sibling in (
                Cell.objects.filter(dataset_id=current.dataset_id, pk__in=fingerprints, state="ok")
                .select_related("dataset")
                .order_by("position")
            ):
                if sibling.fingerprint == fingerprints[str(sibling.pk)]:
                    visit(sibling)

    def add_members(plan):
        if plan.pk in visited_plans:
            return
        visited_plans.add(plan.pk)
        for member in (
            plan.members.filter(cell__dataset__project_id=dataset.project_id)
            .select_related("cell__dataset")
            .order_by("pk")
        ):
            visit(member.cell, member.role)

    if selected:
        visit(selected)
        if include_siblings and not visited_plans:
            plan = (
                DataPartitionPlan.objects.filter(
                    project_id=dataset.project_id,
                    source_cell=selected,
                    source_fingerprint=selected.fingerprint,
                    state="completed",
                )
                .order_by("-created_at", "-pk")
                .first()
            )
            if plan:
                add_members(plan)
    return {
        "selected": str(selected.pk) if selected else None,
        "nodes": list(nodes.values()),
        "edges": list(edges.values()),
    }


def with_task_cells(process, dataset):
    nodes = {str(node["cell"].pk): node for node in process["nodes"]}
    edges = {(edge["source"], edge["target"]): edge for edge in process["edges"]}
    outputs = {
        identifier
        for published in WorkshopTask.objects.filter(dataset=dataset).values_list(
            "result__outputs", flat=True
        )
        for identifier in published or []
    }
    for cell in Cell.objects.filter(
        pk__in=outputs, state="ok", dataset__project_id=dataset.project_id
    ).select_related("dataset"):
        branch = describe(dataset, cell=cell)
        nodes.update((str(node["cell"].pk), node) for node in branch["nodes"])
        edges.update(((edge["source"], edge["target"]), edge) for edge in branch["edges"])
    visited = set()
    while frontier := set(nodes) - visited:
        visited.update(frontier)
        for run in DatasetPipelineRun.objects.filter(
            source_id__in=frontier,
            dataset__project_id=dataset.project_id,
            mode="publish",
            state="completed",
            output__state="ok",
        ).select_related("output__dataset"):
            if str(run.output_id) in nodes:
                continue
            branch = describe(dataset, cell=run.output)
            nodes.update((str(node["cell"].pk), node) for node in branch["nodes"])
            edges.update(((edge["source"], edge["target"]), edge) for edge in branch["edges"])
            if len(nodes) > 200:
                raise DatasetError("This preparation exceeds 200 cells.", code="preparation_limit")
    if len(nodes) > 200:
        raise DatasetError("This preparation exceeds 200 cells.", code="preparation_limit")
    process = {**process, "nodes": list(nodes.values()), "edges": list(edges.values())}
    task = WorkshopTask.objects.filter(dataset=dataset).order_by("-created_at", "-pk").first()
    if task is None or not task.context_sources:
        return process
    pins = {item["cell"]: item["fingerprint"] for item in task.context_sources}
    shown = {str(node["cell"].pk) for node in process["nodes"]}
    sources = [
        {
            "cell": cell,
            "dataset": str(cell.dataset_id),
            "dataset_name": cell.dataset.name,
            "intent": cell.dataset.intent,
            "train_format": cell.dataset.train_format,
            "role": "",
        }
        for cell in Cell.objects.filter(
            pk__in=pins, state="ok", dataset__project_id=dataset.project_id
        ).select_related("dataset")
        if str(cell.pk) not in shown and cell.fingerprint == pins[str(cell.pk)]
    ]
    return {**process, "nodes": [*process["nodes"], *sources]}


def record(process):
    return {
        **process,
        "nodes": [
            {
                **node,
                "cell": str(node["cell"].pk),
                "title": node["cell"].title,
                "rows": node["cell"].rows,
                "fingerprint": node["cell"].fingerprint,
            }
            for node in process["nodes"]
        ],
    }


def input_cells(cell):
    process = describe(cell.dataset, cell=cell)
    parents = {edge["source"] for edge in process["edges"] if edge["target"] == str(cell.pk)}
    return [node["cell"] for node in process["nodes"] if str(node["cell"].pk) in parents]


def copied_source_edges(project_id, frontier, *, both_directions=False):
    frontier = {UUID(str(identifier)) for identifier in frontier}
    # Split members intentionally do not propagate their source's held-out rows.
    cells = Cell.objects.filter(dataset__project_id=project_id, state="ok")
    previous = (
        cells.filter(
            dataset_id=OuterRef("dataset_id"),
            position__lt=OuterRef("position"),
            fingerprint=OuterRef("input_fingerprint"),
        )
        .order_by("-position")
        .values("pk")[:1]
    )
    attachments = (
        cells.filter(review__kind="attachment")
        .exclude(input_fingerprint="")
        .annotate(parent=Subquery(previous))
        .exclude(parent__isnull=True)
    )
    adjacent = Q(parent__in=frontier)
    derived = Q(source_cell_id__in=frontier)
    if both_directions:
        adjacent |= Q(pk__in=frontier)
        derived |= Q(report__output__id__in=[str(value) for value in frontier])
    edges = set(attachments.filter(adjacent).values_list("parent", "pk")[:2001])
    derivations = list(
        DataExploration.objects.filter(
            project_id=project_id,
            source_cell__dataset__project_id=project_id,
            output_dataset__project_id=project_id,
            source_fingerprint=F("source_cell__fingerprint"),
            state="completed",
            kind="derive",
        )
        .filter(derived)
        .only("source_cell_id", "output_dataset_id", "report")[:2001]
    )
    if len(edges) + len(derivations) > 2000:
        raise DatasetError(
            "This data's copied lineage exceeds the inspection limit", code="preparation_limit"
        )
    combined = list(
        Dataset.objects.filter(
            project_id=project_id, source_spec__has_key="combined_from"
        ).values_list("pk", "source_spec__combined_from")[:2001]
    )
    if len(edges) + len(derivations) + len(combined) > 2000:
        raise DatasetError(
            "This data's copied lineage exceeds the inspection limit", code="preparation_limit"
        )
    stacked = dict(
        cells.filter(dataset_id__in=[pk for pk, _ in combined], position=0).values_list(
            "dataset_id", "pk"
        )
    )
    parents = {
        (UUID(member["cell"]), member["fingerprint"]): stacked[pk]
        for pk, members in combined
        if pk in stacked
        for member in members
        if UUID(member["cell"]) in frontier or (both_directions and stacked[pk] in frontier)
    }
    for parent, pin in cells.filter(pk__in=[cell for cell, _ in parents]).values_list(
        "pk", "fingerprint"
    ):
        if (parent, pin) in parents:
            edges.add((parent, parents[(parent, pin)]))
    retained = []
    for derivation in derivations:
        output = derivation.report.get("output", {})
        try:
            identifier = UUID(str(output.get("id")))
        except (AttributeError, TypeError, ValueError):
            continue
        if not output.get("fingerprint"):
            continue
        retained.append(
            (
                derivation.source_cell_id,
                identifier,
                derivation.output_dataset_id,
                output["fingerprint"],
            )
        )
    verified = set(
        cells.filter(pk__in=[item[1] for item in retained]).values_list(
            "pk", "dataset_id", "fingerprint"
        )
    )
    for parent, child, dataset_id, identity in retained:
        if (child, dataset_id, identity) in verified:
            edges.add((parent, child))
    run_ids = set()
    for identifier in cells.filter(pk__in=frontier).values_list("review__run", flat=True):
        try:
            run_ids.add(UUID(str(identifier)))
        except (TypeError, ValueError):
            continue
    runs = list(
        DatasetPipelineRun.objects.filter(
            Q(source_id__in=frontier) | Q(pk__in=run_ids),
            dataset__project_id=project_id,
            source__dataset__project_id=project_id,
            source_fingerprint=F("source__fingerprint"),
            state="completed",
            mode="publish",
        ).only("pk", "dataset_id", "source_id", "source_fingerprint", "result")[:2001]
    )
    candidates, inspected = [], len(edges) + len(derivations)
    if inspected + len(runs) > 2000:
        raise DatasetError(
            "This data's copied lineage exceeds the inspection limit", code="preparation_limit"
        )
    for run in runs:
        known = {"source": (run.source_id, run.source_fingerprint)}
        for step in run.result.get("steps", []):
            inputs = step.get("inputs", [])
            inspected += max(1, len(inputs))
            if inspected > 2000:
                raise DatasetError(
                    "This data's copied lineage exceeds the inspection limit",
                    code="preparation_limit",
                )
            try:
                child = UUID(str(step.get("output_cell")))
                parents = [(UUID(str(item["cell"])), item["fingerprint"]) for item in inputs]
            except (AttributeError, KeyError, TypeError, ValueError):
                continue
            identity, pin = step.get("step_id"), step.get("output_fingerprint")
            if (
                step.get("state") != "completed"
                or not isinstance(identity, str)
                or identity in known
                or not pin
                or not parents
                or any(
                    known.get(item.get("step")) != parent
                    for item, parent in zip(inputs, parents, strict=True)
                )
            ):
                continue
            known[identity] = (child, pin)
            if any(parent in frontier for parent, _ in parents) or (
                both_directions and child in frontier
            ):
                candidates.append((run, child, pin, parents))
    required = {
        identifier
        for run, child, _, parents in candidates
        for identifier in [run.source_id, child, *(parent for parent, _ in parents)]
    }
    identities = {
        identifier: (dataset_id, pin, owner)
        for identifier, dataset_id, pin, owner in cells.filter(pk__in=required).values_list(
            "pk", "dataset_id", "fingerprint", "review__run"
        )
    }
    for run, child, pin, parents in candidates:
        source = identities.get(run.source_id)
        if (
            source is None
            or source[1] != run.source_fingerprint
            or identities.get(child) != (run.dataset_id, pin, str(run.pk))
        ):
            continue
        if all(
            identities.get(parent) == source
            if parent == run.source_id
            else identities.get(parent) == (run.dataset_id, parent_pin, str(run.pk))
            for parent, parent_pin in parents
        ):
            edges.update((parent, child) for parent, _ in parents)
    return edges


def lineage(cell):
    try:
        process = describe(cell.dataset, cell=cell, include_siblings=False)
    except DatasetError as error:
        if error.code != "preparation_limit":
            raise
        return {"stage": "unknown", "status": "incomplete", "parents": [], "source_cells": []}
    cells = {str(node["cell"].pk): node["cell"] for node in process["nodes"]}
    incoming = {}
    for edge in process["edges"]:
        incoming.setdefault(edge["target"], []).append(edge)

    def identity(value):
        return {
            "cell": str(value.pk),
            "dataset": str(value.dataset_id),
            "fingerprint": value.fingerprint,
        }

    stages, incomplete = {}, any(node.get("unresolved_inputs") for node in process["nodes"])
    try:
        tuple(
            TopologicalSorter(
                {
                    identifier: [edge["source"] for edge in incoming.get(identifier, [])]
                    for identifier in cells
                }
            ).static_order()
        )
    except CycleError:
        incomplete = True
    ambiguous = set()
    for identifier, value in cells.items():
        links = incoming.get(identifier, [])
        if links:
            kinds = {edge["kind"] for edge in links}
            stages[identifier] = (
                "partition_member"
                if "split" in kinds
                else "attachment"
                if "attachment" in kinds
                else "derived"
                if "derived" in kinds
                else "prepared"
            )
            if (
                "attachment" in kinds
                and value.dataset.cells.filter(
                    position__lt=value.position, fingerprint=value.input_fingerprint, state="ok"
                ).count()
                != 1
            ):
                incomplete = True
                ambiguous.add(identifier)
        elif (
            value.position == 0
            and not value.input_fingerprint
            and not value.review
            and not value.dataset.source_spec.get("partition_plan")
            and not DataPartitionMember.objects.filter(cell=value).exists()
            and not DataExploration.objects.filter(
                output_dataset=value.dataset, kind="derive"
            ).exists()
        ):
            stages[identifier] = "source"
        else:
            stages[identifier] = "unknown"
            incomplete = True
    return {
        "stage": stages[str(cell.pk)],
        "status": "incomplete" if incomplete else "resolved_links",
        "parents": [
            {
                **identity(cells[edge["source"]]),
                "relationship": edge["kind"],
                "certainty": "ambiguous" if str(cell.pk) in ambiguous else "retained",
            }
            for edge in incoming.get(str(cell.pk), [])
        ],
        "source_cells": [
            {**identity(value), "certainty": "ambiguous" if ambiguous else "retained"}
            for identifier, value in cells.items()
            if stages[identifier] == "source"
        ],
    }
