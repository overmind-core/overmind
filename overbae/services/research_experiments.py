from copy import deepcopy
from functools import cache
from uuid import UUID

from django.db import transaction
from django.db.models import Case, F, IntegerField, Value, When
from pydantic import ValidationError

from overbae.core.errors import InputValidationError
from overbae.modal.model_registry import get_model_config_any_backend
from overbae.models import Cell, Project, ResearchAction, ResearchAssignment, ResearchExperiment
from overbae.services import (
    context_graph,
    experiment_execution,
    experiment_interfaces,
    experiment_preflight,
    research,
    research_requests,
)
from overbae.services.datasets import use
from overbae.services.experiment_catalog import PORTS
from overbae.services.experiment_compiler import authoring_contract, references
from overbae.services.experiment_contract import Document
from overbae.services.research_contract import TOOLS, Artifact


def validate_document(project, document):
    from overbae.services import (
        experiment_assets,
    )  # Asset definitions are admitted before graph compilation.

    document = inline_models(document)
    for node in document.get("nodes", []):
        kind, config = node.get("kind"), node.get("config", {})
        selection = config.get("model")
        if (
            isinstance(selection, dict)
            and selection.get("asset")
            and not list(references(selection))
        ):
            asset = experiment_assets.get(project, selection["asset"], "candidate")
            if selection.get("fingerprint") != asset.fingerprint:
                raise InputValidationError("Pin the exact retained candidate fingerprint")
            selection.pop("_checkpoint", None)
            if asset.definition["kind"] == "checkpoint":
                selection["_checkpoint"] = asset.definition["checkpoint"]
        if kind in {"component", "suite"} or kind == "model" and config.get("asset"):
            if not config.get("asset") and not node.get("operation"):
                continue
            config.pop("_checkpoint", None)
            if list(references(config)):
                if kind == "component":
                    raise InputValidationError(
                        "Component interfaces must be pinned before connecting ports"
                    )
                continue
            asset = experiment_assets.get(
                project, config.get("asset"), "candidate" if kind == "model" else kind
            )
            if kind == "model" and asset.definition["kind"] == "checkpoint":
                config["_checkpoint"] = asset.definition["checkpoint"]
            if kind == "component":
                config["ports"] = {
                    direction: {
                        name: port["type"] for name, port in asset.definition[direction].items()
                    }
                    for direction in ("inputs", "outputs")
                }
            if config.get("fingerprint") != asset.fingerprint:
                raise InputValidationError("Pin the exact retained asset fingerprint")
    try:
        parsed = Document.model_validate(document)
    except ValidationError as exc:
        raise InputValidationError(
            "Check node identities, compatible ports and acyclic connections"
        ) from exc
    for node in parsed.nodes:
        declared = set(references(node.model_dump(mode="json")))
        if declared - parsed.parameters.keys():
            raise InputValidationError("Declare every referenced flow parameter")
        if node.kind == "data":
            if list(references(node.config)):
                continue
            try:
                identifier = UUID(str(node.config.get("cell", "")))
            except ValueError as exc:
                raise InputValidationError(
                    "Data nodes require a local platform dataset version"
                ) from exc
            cell = Cell.objects.filter(pk=identifier, dataset__project=project, state="ok").first()
            if (
                cell is None
                or not cell.fingerprint
                or cell.fingerprint != node.config.get("fingerprint")
            ):
                raise InputValidationError(
                    "Select an available local dataset version and its exact fingerprint"
                )
            if node.config.get("dataset", str(cell.dataset_id)) != str(cell.dataset_id):
                raise InputValidationError("The data node names a different dataset from its cell")
            node.config = {**node.config, "dataset": str(cell.dataset_id)}
        if node.operation and not list(references(node.operation.arguments)):
            try:
                TOOLS[node.operation.tool].request.model_validate(node.operation.arguments)
            except ValidationError as exc:
                details = "; ".join(
                    f"operation.arguments.{'.'.join(map(str, item['loc']))}: {item['msg']}"
                    for item in exc.errors(include_input=False, include_url=False)[:8]
                )
                raise InputValidationError(
                    f"Node {node.id} ({node.operation.tool}) has invalid native arguments: {details}. "
                    f"Expected envelope fields: {', '.join(TOOLS[node.operation.tool].request.model_fields)}. "
                    "Use the same complete payload as a direct tool call inside operation.arguments."
                ) from exc
    return parsed.model_dump(mode="json")


def inline_models(document):
    # Constant model references belong to their consumers. Preserve old revisions
    # verbatim; saving a revision canonicalizes them without rewriting run evidence.
    document = deepcopy(document)
    sources = {n["id"]: n for n in document.get("nodes", []) if n["kind"] == "model"}
    nodes = {n["id"]: n for n in document.get("nodes", []) if n["id"] not in sources}
    for edge in document.get("edges", []):
        if edge["target"] in sources:
            raise InputValidationError("Model references cannot consume workflow outputs")
        if edge["source"] not in sources:
            continue
        if edge["input"] != "model" or edge["output"] != "model":
            raise InputValidationError("Model references bind the consumer's model input")
        node = nodes.get(edge["target"])
        if node is None:
            raise InputValidationError(f"Connection target {edge['target']} does not exist")
        config = node.setdefault("config", {})
        selection = sources[edge["source"]].get("config", {})
        if "model" in config and config["model"] != selection:
            raise InputValidationError("Select the model once on its consuming node")
        config["model"] = deepcopy(selection)
    if any(output["node"] in sources for output in document.get("outputs", {}).values()):
        raise InputValidationError("Declare a processing output, not a constant model reference")
    document["nodes"] = list(nodes.values())
    document["edges"] = [e for e in document.get("edges", []) if e["source"] not in sources]
    for node in document["nodes"]:
        selection = node.get("config", {}).get("model", {})
        operation = node.get("operation") or {}
        arguments = operation.get("arguments", {})
        if (
            node["kind"] == "train"
            and operation.get("tool") == "training"
            and arguments.get("operation") == "create"
        ):
            native = arguments.get("arguments", {})
            # Equal copies are executor-owned bindings, not additional constraints.
            if selection.get("model") and native.get("allowed_models") == [selection["model"]]:
                native.pop("allowed_models")
    return document


def sources(project):
    from overbae.services.research_tools import (
        denied_cells,  # Research tools execute experiment nodes.
    )

    boundary = ResearchAssignment(project=project, specification={})
    _, denied = denied_cells(boundary)
    fingerprints = set(Cell.objects.filter(pk__in=denied).values_list("fingerprint", flat=True))
    cells = (
        Cell.objects.filter(dataset__project=project, state="ok")
        .exclude(fingerprint="")
        .select_related("dataset")
        .annotate(
            selected=Case(
                When(pk=F("dataset__active_id"), then=Value(1)),
                default=Value(0),
                output_field=IntegerField(),
            )
        )
        .order_by("dataset_id", "-selected", "-position")
        .distinct("dataset_id")
    )
    return [
        {
            "id": c.pk,
            "dataset": c.dataset_id,
            "name": c.dataset.name,
            "title": c.title,
            "version": c.position,
            "fingerprint": c.fingerprint,
            "available": str(c.pk) not in denied and c.fingerprint not in fingerprints,
            "reason": "Reserved for final evaluation"
            if str(c.pk) in denied or c.fingerprint in fingerprints
            else "",
        }
        for c in sorted(cells, key=lambda item: item.dataset.name.lower())
    ]


@transaction.atomic
def create(project, user, *, name, objective, cells, request_key):
    Project.objects.select_for_update().get(pk=project.pk)
    identifiers = list(dict.fromkeys(str(c) for c in cells))
    identity = context_graph.fingerprint(
        {"name": name, "objective": objective, "cells": identifiers}
    )
    existing = ResearchExperiment.objects.filter(project=project, request_key=request_key).first()
    if existing:
        if existing.fingerprint != identity:
            raise InputValidationError("This request key belongs to a different experiment")
        return existing
    sources = list(
        Cell.objects.filter(
            pk__in=identifiers, dataset__project=project, state="ok"
        ).select_related("dataset")
    )
    if not sources or len(sources) != len(identifiers):
        raise InputValidationError("Select existing readable datasets from this project")
    experiment = ResearchExperiment.objects.create(
        project=project,
        created_by=user,
        name=name,
        objective=objective,
        request_key=request_key,
        fingerprint=identity,
    )
    sources.sort(key=lambda c: identifiers.index(str(c.pk)))
    nodes = [
        {
            "id": f"data_{i}",
            "kind": "data",
            "title": cell.dataset.name,
            "position": {"x": 80, "y": 80 + i * 270},
            "config": {
                "cell": str(cell.pk),
                "fingerprint": cell.fingerprint,
                "dataset": str(cell.dataset_id),
                "version": cell.position,
            },
        }
        for i, cell in enumerate(sources)
    ]
    revise(
        experiment,
        expected_version=0,
        document={"nodes": nodes, "edges": []},
        request_key="initial",
        note="Dataset inputs",
    )
    experiment.refresh_from_db()
    return experiment


@transaction.atomic
def revise(experiment, *, expected_version, document, request_key, note="", agent=None):
    experiment = ResearchExperiment.objects.select_for_update().get(pk=experiment.pk)
    document = validate_document(experiment.project, document)
    fingerprint = context_graph.fingerprint(document)
    existing = experiment.revisions.filter(request_key=request_key).first()
    if existing:
        if existing.fingerprint != fingerprint or existing.note != note:
            raise InputValidationError("This revision key already saved a different document")
        return existing
    current = current_revision(agent.assignment).number if agent else experiment.version
    if current != expected_version:
        raise InputValidationError(
            f"The experiment changed: expected revision {expected_version}, current revision {current}. "
            "Inspect the current document before saving."
        )
    for node in document["nodes"]:
        if node["kind"] == "data" and not list(references(node["config"])):
            use.freeze(Cell.objects.get(pk=node["config"]["cell"]))
    revision = experiment.revisions.create(
        number=experiment.version + 1,
        document=document,
        fingerprint=fingerprint,
        request_key=request_key,
        note=note,
        agent=agent,
    )
    experiment.version = revision.number
    experiment.save(update_fields=["version", "updated_at"])
    return revision


@transaction.atomic
def start(experiment, user, *, revision, request_key, budget, instructions="", scoped=False):
    # Research tools dispatch flow edits through this document service.
    from overbae.services.research_tools import source_boundary, source_cell

    experiment = ResearchExperiment.objects.select_for_update().get(pk=experiment.pk)
    version = experiment.revisions.filter(number=revision).first()
    if version is None:
        raise InputValidationError("Select a saved experiment revision")
    key = f"experiment:{experiment.pk}:{request_key}"
    roots = [
        f"cell:{n['config']['cell']}" for n in version.document["nodes"] if n["kind"] == "data"
    ]
    sealed, denied, denied_hashes, sealed_hashes = source_boundary(
        ResearchAssignment(project=experiment.project, specification={})
    )
    source_hashes = dict(
        Cell.objects.filter(pk__in=[root.split(":", 1)[1] for root in roots]).values_list(
            "pk", "fingerprint"
        )
    )
    if any(
        root.split(":", 1)[1] in sealed
        or source_hashes[UUID(root.split(":", 1)[1])] in sealed_hashes
        for root in roots
    ):
        raise InputValidationError("Sealed qualification data cannot be a research input")
    request = {
        "request_key": key,
        "objective": experiment.objective,
        "task": {
            "experiment": str(experiment.pk),
            "revision": version.number,
            "instructions": instructions,
            "deliverable": "Fulfil the user's request for this saved experiment; an edit-only request does not authorize execution",
        },
        "context_roots": roots,
        "constraints": {"local_platform_data_only": True},
        "budget": budget,
    }
    previous = ResearchAssignment.objects.filter(
        project=experiment.project, request_key=key
    ).first()
    if (
        previous is None
        and ResearchAssignment.objects.filter(
            experiment_revision__experiment=experiment, execution__isnull=True
        )
        .exclude(state__in=research.TERMINAL)
        .exists()
    ):
        raise InputValidationError("This experiment already has an active run")
    assignment = (research.initialize if scoped else research.create)(
        experiment.project, user=user, **request
    )
    for root in roots:
        # Sealed ancestors remain metadata-only; the lead can select readable training descendants.
        if (
            root.split(":", 1)[1] not in denied
            and source_hashes[UUID(root.split(":", 1)[1])] not in denied_hashes
        ):
            source_cell(assignment, root.split(":", 1)[1])
    if assignment.experiment_revision_id is None:
        assignment.experiment_revision = version
        assignment.save(update_fields=["experiment_revision"])
    return assignment


def node_identity(document, node_id):
    nodes = {n["id"]: n for n in document["nodes"]}

    @cache
    def identity(identifier):
        node = nodes[identifier]
        return context_graph.fingerprint(
            {
                "kind": node["kind"],
                "config": node["config"],
                "operation": node.get("operation"),
                "inputs": sorted(
                    (e["input"], e["output"], identity(e["source"]))
                    for e in document["edges"]
                    if e["target"] == identifier
                ),
            }
        )

    return identity(node_id)


def current_revision(assignment):
    initial = assignment.experiment_revision
    if initial is None:
        return None
    if hasattr(assignment, "execution"):
        return initial
    scope = research_requests.for_assignment(assignment)
    if scope and scope["mode"] in {"pending", "edit"}:
        return initial.experiment.revisions.latest("number")
    authored = (
        initial.experiment.revisions.filter(agent__assignment=assignment)
        .order_by("-number")
        .first()
    )
    return authored if authored and authored.number > initial.number else initial


def action_state(action):
    return experiment_execution.observe(action)["state"]


def describe(experiment):
    revisions = list(experiment.revisions.order_by("-number"))
    source_ids = {
        node["config"]["cell"]
        for revision in revisions
        for node in revision.document["nodes"]
        if node["kind"] == "data" and isinstance(node["config"].get("cell"), str)
    }
    runs = (
        ResearchAssignment.objects.filter(experiment_revision__experiment=experiment)
        .select_related("experiment_revision", "project", "created_by", "execution__revision")
        .order_by("-created_at")
    )
    return {
        "id": str(experiment.pk),
        "project": str(experiment.project_id),
        "name": experiment.name,
        "objective": experiment.objective,
        "version": experiment.version,
        "document": revisions[0].document,
        "source_references": [
            {"cell": str(cell), "dataset": str(dataset)}
            for cell, dataset in Cell.objects.filter(
                pk__in=source_ids, dataset__project=experiment.project
            ).values_list("pk", "dataset_id")
        ],
        "node_identities": {
            n["id"]: node_identity(revisions[0].document, n["id"])
            for n in revisions[0].document["nodes"]
        },
        "ports": PORTS,
        "revisions": [
            {
                "id": str(r.pk),
                "number": r.number,
                "document": r.document,
                "node_identities": {
                    n["id"]: node_identity(r.document, n["id"]) for n in r.document["nodes"]
                },
                "fingerprint": r.fingerprint,
                "note": r.note,
                "agent": str(r.agent_id) if r.agent_id else None,
                "created_at": r.created_at.isoformat(),
            }
            for r in revisions
        ],
        "runs": [run_record(run) for run in runs],
    }


def run_progress(run):
    flow = (
        run
        if hasattr(run, "execution")
        else (
            ResearchAssignment.objects.filter(
                project=run.project,
                execution__isnull=False,
                specification__task__controller_assignment=str(run.pk),
            )
            .order_by("-created_at")
            .first()
        )
    )
    if run.state in research.TERMINAL or run.state == "stopping":
        phase = run.state
    elif flow is None:
        phase = "drafting"
    elif flow.state == "completed":
        phase = "verifying"
    elif flow.state in research.TERMINAL:
        phase = "repairing"
    else:
        phase = "executing"
    return {
        "phase": phase,
        "flow_run": str(flow.pk) if flow else None,
        "controller": run.specification.get("task", {}).get("controller_assignment"),
    }


def run_record(run):
    progress = run_progress(run)
    if hasattr(run, "execution"):
        execution = run.execution
        nodes = list(
            execution.nodes.filter(scope__parent__isnull=True)
            .select_related("action", "reused_from__execution")
            .order_by("attempt", "node")
        )
        latest = {node.node: node.pk for node in nodes}
        return {
            **progress,
            "id": str(run.pk),
            "request_key": run.request_key,
            "state": run.state,
            "revision": execution.revision.number,
            "current_revision": execution.revision.number,
            "created_at": run.created_at.isoformat(),
            "completed_at": run.completed_at.isoformat() if run.completed_at else None,
            "budget": research.allowance(run),
            "result": run.result,
            "execution": "flow",
            "parameters": execution.parameters,
            "document": execution.document,
            "nodes": [
                {
                    "node": node.node,
                    "revision": execution.revision.number,
                    "action": str(node.action_id or node.pk),
                    "identity": node.identity,
                    "tool": node.action.tool if node.action_id else "flow",
                    "state": node.state,
                    "outputs": node.outputs,
                    "current": latest[node.node] == node.pk,
                    "arguments": node.action.arguments if node.action_id else {},
                    "result": {
                        **node.action.result,
                        **({"error": node.error} if node.error else {}),
                    }
                    if node.action_id
                    else {"error": node.error}
                    if node.error
                    else {},
                    "started_at": node.started_at.isoformat() if node.started_at else None,
                    "completed_at": node.completed_at.isoformat() if node.completed_at else None,
                    "attempt": node.attempt,
                    "reused_from": {
                        "run": str(node.reused_from.execution_id),
                        "node": node.reused_from.node,
                        "receipt": str(node.reused_from_id),
                    }
                    if node.reused_from_id
                    else None,
                }
                for node in nodes
            ],
            "artifacts": [research.artifact_record(artifact) for artifact in run.artifacts.all()],
        }
    revision = current_revision(run)
    actions = (
        ResearchAction.objects.filter(agent__assignment=run, experiment_revision__isnull=False)
        .select_related("agent__assignment", "experiment_revision")
        .order_by("created_at")
    )
    return {
        **progress,
        "id": str(run.pk),
        "state": run.state,
        "revision": run.experiment_revision.number,
        "current_revision": revision.number,
        "created_at": run.created_at.isoformat(),
        "completed_at": run.completed_at.isoformat() if run.completed_at else None,
        "budget": research.allowance(run),
        "result": run.result,
        "nodes": [
            {
                "node": a.experiment_node,
                "revision": a.experiment_revision.number,
                "action": str(a.pk),
                "identity": node_identity(a.experiment_revision.document, a.experiment_node),
                "tool": a.tool,
                "state": action_state(a),
                "outputs": experiment_execution.observe(a)["outputs"],
                "current": any(n["id"] == a.experiment_node for n in revision.document["nodes"])
                and node_identity(revision.document, a.experiment_node)
                == node_identity(a.experiment_revision.document, a.experiment_node),
                "arguments": a.arguments,
                "result": experiment_execution.execution_result(a),
                "started_at": a.started_at.isoformat() if a.started_at else None,
                "completed_at": a.completed_at.isoformat() if a.completed_at else None,
            }
            for a in actions
        ],
        "artifacts": [research.artifact_record(a) for a in run.artifacts.all()],
    }


@transaction.atomic
def patch_node_fields(action, request, experiment):
    experiment = ResearchExperiment.objects.select_for_update().get(pk=experiment.pk)
    previous = experiment.revisions.filter(request_key=str(action.pk)).first()
    if previous:
        saved = previous
        before = experiment.revisions.get(number=request.revision)
    else:
        if request.revision != experiment.version:
            raise InputValidationError(
                f"The experiment changed: expected revision {request.revision}, current revision {experiment.version}. Inspect before retrying."
            )
        before = experiment.revisions.get(number=request.revision)
        document = inline_models(before.document)
        nodes = {node["id"]: node for node in document["nodes"]}
        changed = set()
        for change in request.changes:
            node = nodes.get(change.node)
            if node is None:
                raise InputValidationError(f"Unknown node: {change.node}")
            if (
                change.path[0] not in {"config", "operation", "title", "notes"}
                or node["kind"] == "data"
                and change.path[0] == "config"
            ):
                raise InputValidationError(
                    "Patch editable node settings; use a full revision to change data bindings or topology"
                )
            identity = (change.node, tuple(change.path))
            if any(
                n == change.node
                and (
                    p[: len(change.path)] == tuple(change.path) or tuple(change.path)[: len(p)] == p
                )
                for n, p in changed
            ):
                raise InputValidationError("Node field changes must not overlap")
            changed.add(identity)
            target = node
            for key in change.path[:-1]:
                if (
                    not isinstance(target, dict)
                    or key not in target
                    or not isinstance(target[key], dict)
                ):
                    raise InputValidationError(
                        f"Unknown parent field on {change.node}: {'.'.join(change.path)}"
                    )
                target = target[key]
            target[change.path[-1]] = deepcopy(change.value)
        for identifier in {change.node for change in request.changes}:
            node = nodes[identifier]
            selection = node["config"].get("model")
            if (
                node["kind"] == "train"
                and isinstance(selection, dict)
                and "model" in selection
                and (
                    not isinstance(selection["model"], str)
                    or get_model_config_any_backend(selection["model"]) is None
                )
            ):
                raise InputValidationError(
                    "Select an exact training model ID from get_model_catalog"
                )
        saved = revise(
            experiment,
            expected_version=request.revision,
            document=document,
            request_key=str(action.pk),
            note=request.note,
            agent=action.agent,
        )
    actual = {node["id"]: node for node in saved.document["nodes"]}
    for change in request.changes:
        value = actual.get(change.node)
        for key in change.path:
            value = value.get(key) if isinstance(value, dict) else None
        if value != change.value:
            raise InputValidationError("Saved definition does not match the requested field change")
    return {
        "revision": saved.number,
        "fingerprint": saved.fingerprint,
        "previous_revision": before.number,
        "changes": [change.model_dump(mode="json") for change in request.changes],
        "validation": experiment_preflight.readiness(experiment.project, saved.document),
    }


def agent_operation(action, request):
    from overbae.services import (
        experiment_dispatch,
        research_tools,  # Native tool execution uses this document service.
    )

    agent = action.agent
    revision = current_revision(agent.assignment)
    if revision is None:
        raise InputValidationError("This research assignment has no experiment document")
    experiment = revision.experiment
    if request.operation == "patch":
        if agent.parent_id:
            raise InputValidationError("Return proposed edits to the research lead")
        return patch_node_fields(action, request, experiment)
    if request.operation == "inspect":
        return {
            "id": str(experiment.pk),
            "name": experiment.name,
            "objective": experiment.objective,
            "version": revision.number,
            "document": revision.document,
            "components": authoring_contract(),
            "binding_formats": experiment_interfaces.BINDINGS,
            "run": run_record(agent.assignment),
            "flow_runs": experiment_dispatch.observations(agent.assignment, include_reports=True),
            "validation": experiment_preflight.readiness(experiment.project, revision.document),
        }
    if request.operation == "run":
        version = experiment.revisions.filter(number=request.revision).first()
        if version is None:
            raise InputValidationError("Select a saved experiment revision")
        return experiment_dispatch.launch(action, request, version)
    if agent.parent_id:
        raise InputValidationError("Return proposed edits to the research lead")
    if request.operation in {"plan", "revise"}:
        if request.document is not None:
            document = request.document.model_dump(mode="json")
        elif (
            request.nodes is not None
            or request.edges is not None
            or request.outputs is not None
            or request.remove_nodes
        ):
            base = experiment.revisions.filter(number=request.revision).first()
            if base is None:
                raise InputValidationError("Select a saved experiment revision")
            nodes = {node["id"]: node for node in base.document["nodes"]}
            removed = set(request.remove_nodes)
            if removed - nodes.keys():
                raise InputValidationError(
                    "Cannot remove unknown node IDs: " + ", ".join(sorted(removed - nodes.keys()))
                )
            nodes = {
                identifier: node for identifier, node in nodes.items() if identifier not in removed
            }
            nodes.update({node.id: node.model_dump(mode="json") for node in request.nodes or []})
            document = {
                **base.document,
                "outputs": {
                    name: output.model_dump(mode="json") for name, output in request.outputs.items()
                }
                if request.outputs is not None
                else base.document.get("outputs", {}),
                "nodes": list(nodes.values()),
                "edges": [edge.model_dump(mode="json") for edge in request.edges]
                if request.edges is not None
                else [
                    edge
                    for edge in base.document["edges"]
                    if edge["source"] not in removed and edge["target"] not in removed
                ],
            }
        else:
            raise InputValidationError("Supply changed nodes/edges or the revised document")
        # New data cannot silently widen a run's admitted input authority.
        admitted = {
            (n["config"]["cell"], n["config"]["fingerprint"])
            for n in revision.document["nodes"]
            if n["kind"] == "data"
        }
        metadata_inputs = None
        for node in document["nodes"]:
            if node.get("kind") == "data":
                config = node.get("config", {})
                if (config.get("cell"), config.get("fingerprint")) not in admitted:
                    if metadata_inputs is None:
                        metadata_inputs = {
                            (item["source"]["cell"], item["source"]["fingerprint"])
                            for item in research_tools.input_partitions(agent.assignment)
                        }
                    if (config.get("cell"), config.get("fingerprint")) not in metadata_inputs:
                        research_tools.source_cell(agent.assignment, config.get("cell"))
        saved = revise(
            experiment,
            expected_version=request.revision,
            document=document,
            request_key=str(action.pk),
            note=request.note,
            agent=agent,
        )
        definition = None
        if request.delivery == "definition":
            definition = research.retain(
                action,
                Artifact(
                    path=f"experiment/revision-{saved.number}.json",
                    title=f"Experiment revision {saved.number}",
                    kind="code",
                    metadata={
                        "experiment_revision": str(saved.pk),
                        "definition": saved.fingerprint,
                    },
                ),
                context_graph.canonical(saved.document).encode(),
            )
        return {
            "revision": saved.number,
            "fingerprint": saved.fingerprint,
            "validation": experiment_preflight.readiness(experiment.project, saved.document),
            **({"definition": research.artifact_record(definition)} if definition else {}),
        }


def require_definition(assignment, artifacts):
    revision = current_revision(assignment)
    if revision is None:
        raise InputValidationError("A definition deliverable requires a saved experiment")
    expected = context_graph.canonical(revision.document).encode()
    for artifact in artifacts:
        if (
            artifact.action.tool == "experiment"
            and artifact.action.arguments.get("delivery") == "definition"
            and artifact.metadata.get("experiment_revision") == str(revision.pk)
            and research.artifact_bytes(artifact, limit=len(expected)) == expected
        ):
            return {
                "artifact": str(artifact.pk),
                "sha256": artifact.sha256,
                "revision": revision.number,
                "before": assignment.experiment_revision.document,
                "after": revision.document,
                "validation": experiment_preflight.readiness(assignment.project, revision.document),
            }
    raise InputValidationError("Retain and verify the current native experiment definition")


def require_outputs(assignment):
    # Flow dispatch consumes the document service when admitting an agent's run.
    from overbae.services import experiment_dispatch

    revision = current_revision(assignment)
    if revision is None:
        return
    identities = {
        node["id"]: node_identity(revision.document, node["id"])
        for node in revision.document["nodes"]
    }
    for run in experiment_dispatch.owned(assignment).order_by("-created_at"):
        document = run.execution.revision.document
        if revision.document.get("outputs") != document.get("outputs") or revision.document.get(
            "parameters"
        ) != document.get("parameters"):
            continue
        if identities == {
            node["id"]: node_identity(document, node["id"]) for node in document["nodes"]
        }:
            if run.state == "completed":
                return run
            break
    raise InputValidationError(
        "Execute the current saved flow with experiment.run and retain all declared outputs "
        "before completing. An earlier revision or individual scratch actions cannot satisfy it."
    )
