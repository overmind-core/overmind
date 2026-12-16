from copy import deepcopy
from functools import cache
from uuid import UUID

from django.db import transaction
from django.db.models import Case, F, IntegerField, Value, When
from django.utils import timezone
from pydantic import ValidationError

from overbae.core.errors import InputValidationError
from overbae.models import (
    Cell,
    ResearchAction,
    ResearchAssignment,
    ResearchExperiment,
)
from overbae.services import (
    context_graph,
    experiment_execution,
    experiment_operator,
    experiment_partitions,
    experiment_preflight,
    experiment_stages,
    research,
    research_context_authorship,
    research_metrics,
    research_requests,
)
from overbae.services.experiment_catalog import PORTS
from overbae.services.experiment_compiler import references
from overbae.services.experiment_contract import Document
from overbae.services.experiment_settings import Mapping
from overbae.services.research_contract import TOOLS, Artifact


def validate_document(project, document):
    from overbae.services import (
        experiment_assets,
    )  # Asset definitions are admitted before graph compilation.

    require_shape(document)
    context_graph.require_storable(document)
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
                    'Data nodes require cell as a local version UUID string or a declared {"$parameter":"name"} reference.'
                ) from exc
            cell = Cell.objects.filter(pk=identifier, dataset__project=project, state="ok").first()
            # The cell identifies the version; an omitted fingerprint is recorded from it.
            if (
                cell is None
                or not cell.fingerprint
                or node.config.get("fingerprint", cell.fingerprint) != cell.fingerprint
            ):
                raise InputValidationError(
                    "Select an available local dataset version and its exact fingerprint"
                )
            if node.config.get("dataset", str(cell.dataset_id)) != str(cell.dataset_id):
                raise InputValidationError("The data node names a different dataset from its cell")
            node.config = {
                **node.config,
                "dataset": str(cell.dataset_id),
                "fingerprint": cell.fingerprint,
            }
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


def require_shape(document):
    """The asset and model passes read the raw JSON before the typed check; they need this much."""

    def records(value):
        return isinstance(value, list) and all(isinstance(item, dict) for item in value)

    def texts(record, *keys):
        return all(isinstance(record.get(key), str) for key in keys)

    if not (
        isinstance(document, dict)
        and records(document.get("nodes", []))
        and records(document.get("edges", []))
        and isinstance(document.get("outputs", {}), dict)
        and records(list(document.get("outputs", {}).values()))
        and all(texts(output, "node") for output in document.get("outputs", {}).values())
        and all(
            texts(edge, "source", "output", "target", "input") for edge in document.get("edges", [])
        )
        and all(
            texts(node, "id", "kind")
            and isinstance(node.get("config", {}), dict)
            and isinstance(node.get("operation") or {}, dict)
            and isinstance((node.get("operation") or {}).get("arguments", {}), dict)
            for node in document.get("nodes", [])
        )
    ):
        raise InputValidationError(
            "Check node identities, compatible ports and acyclic connections"
        )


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
            if (
                isinstance(selection, dict)
                and isinstance(native, dict)
                and selection.get("model")
                and native.get("allowed_models") == [selection["model"]]
            ):
                native.pop("allowed_models")
    return document


def sources(project):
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
            "available": True,
            "reason": "",
        }
        for c in sorted(cells, key=lambda item: item.dataset.name.lower())
    ]


@transaction.atomic
def create(project, user, *, name, objective, cells, request_key, document=None, icon="agent"):
    raise InputValidationError("Saved experiments have been retired")


@transaction.atomic
def delete(experiment):
    experiment = ResearchExperiment.objects.select_for_update().get(pk=experiment.pk)
    # A hidden experiment has no stop control, so its runs stop here.
    for run in ResearchAssignment.objects.filter(experiment_revision__experiment=experiment):
        research.stop(run)
    experiment.deleted_at = timezone.now()
    experiment.save(update_fields=["deleted_at", "updated_at"])


def scientific_document(document):
    return {
        **document,
        "nodes": [
            {key: value for key, value in node.items() if key not in {"title", "position", "notes"}}
            for node in document["nodes"]
        ],
    }


@transaction.atomic
def revise(experiment, *, expected_version, document, request_key, note="", agent=None):
    raise InputValidationError("Saved experiments have been retired")


@transaction.atomic
def start(
    experiment,
    user,
    *,
    revision,
    request_key,
    budget,
    instructions="",
    execution_mandate=None,
    cause=None,
    frozen_objective=None,
    event_sources=None,
):
    raise InputValidationError("Saved experiments have been retired")


def identity_config(node):
    config = {
        key: value
        for key, value in node["config"].items()
        if key not in experiment_partitions.ACCESS_PINS
    }
    if node["kind"] == "map" and config.get("bindings"):
        try:
            settings = Mapping.model_validate(config)
        except ValidationError:
            return config
        config = {
            key: value for key, value in config.items() if key not in {"keys", "labels", "bindings"}
        }
        config["bindings"] = sorted(zip(settings.keys, settings.bindings, strict=True))
        for key in ("recipe", "_definition"):
            if config.get(key):
                child = config[key]
                config[key] = {
                    **child,
                    "nodes": sorted(
                        [
                            {
                                "id": item["id"],
                                "kind": item["kind"],
                                "config": identity_config(item),
                                "operation": item.get("operation"),
                            }
                            for item in child["nodes"]
                        ],
                        key=lambda item: item["id"],
                    ),
                    "edges": sorted(
                        child["edges"],
                        key=lambda edge: (
                            edge["source"],
                            edge["output"],
                            edge["target"],
                            edge["input"],
                        ),
                    ),
                }
    return config


def node_identity(document, node_id):
    nodes = {n["id"]: n for n in document["nodes"]}

    @cache
    def identity(identifier):
        node = nodes[identifier]
        return context_graph.fingerprint(
            {
                "kind": node["kind"],
                "config": identity_config(node),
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
        # An operator belongs to the experiment, not to one of its revisions.
        if experiment_operator.is_operator(assignment):
            return experiment_operator.experiment(assignment).revisions.order_by("-number").first()
        return None
    if hasattr(assignment, "execution"):
        return initial
    authored = initial.experiment.revisions.filter(agent__assignment=assignment)
    boundary = research_requests.boundary_of(assignment)
    if boundary is not None:
        # A request starts from the flow as it stands, with what the user changed on the
        # canvas since; once the lead has saved a change for it, work continues from that.
        authored = authored.filter(created_at__gte=boundary.created_at)
        return authored.order_by("-number").first() or initial.experiment.revisions.latest("number")
    authored = authored.order_by("-number").first()
    return authored if authored and authored.number > initial.number else initial


def action_state(action):
    return experiment_execution.observe(action)["state"]


def table_references(experiment):
    revision = max(experiment.revisions.all(), key=lambda item: item.number, default=None)
    datasets, models = set(), set()
    for node in revision.document.get("nodes", []) if revision else []:
        config = node.get("config", {})
        if node.get("kind") == "data" and config.get("dataset"):
            datasets.add(config["dataset"])
        selection = config if node.get("kind") == "model" else config.get("model", {})
        if isinstance(selection, dict) and isinstance(selection.get("model"), str):
            models.add(selection["model"])
    return {"datasets": sorted(datasets), "models": sorted(models)}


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
        "icon": experiment.icon,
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


def node_result(node):
    """What a node's operation returned, as one record. Serving returns its deployments as a
    list."""
    result = node.action.result if node.action_id else {}
    record = result if isinstance(result, dict) else {"records": result}
    return {**record, **({"error": node.error} if node.error else {})}


def execution_scopes(execution):
    scopes = list(
        execution.scopes.exclude(parent__isnull=True)
        .select_related("parent__scope", "execution__revision")
        .prefetch_related("nodes__action", "nodes__reused_from__execution")
        .order_by("index", "pk")
    )
    seen = {scope.pk for scope in scopes}
    pending = list(execution.nodes.filter(reused_from__isnull=False).select_related("reused_from"))
    visited = set()
    while pending:
        receipt = pending.pop()
        if receipt.pk in visited:
            continue
        visited.add(receipt.pk)
        if receipt.reused_from_id:
            pending.append(receipt.reused_from)
        for scope in receipt.scopes.select_related(
            "parent__scope", "execution__revision"
        ).prefetch_related("nodes__action", "nodes__reused_from__execution"):
            if scope.pk not in seen:
                scopes.append(scope)
                seen.add(scope.pk)
                pending.extend(scope.nodes.all())
    return scopes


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
            "scopes": [
                {
                    "id": str(scope.pk),
                    "parent": scope.parent.node,
                    "parent_receipt": str(scope.parent_id),
                    "parent_scope": str(scope.parent.scope_id),
                    "run": str(scope.execution_id),
                    "index": scope.index,
                    "variant": scope.variant_key,
                    "document": scope.document,
                    "parameters": scope.parameters,
                    "state": scope.state,
                    "error": scope.error,
                    "outputs": scope.outputs,
                    "nodes": [
                        {
                            "node": node.node,
                            "receipt": str(node.pk),
                            "action": str(node.action_id or node.pk),
                            "revision": scope.execution.revision.number,
                            "identity": node.identity,
                            "tool": node.action.tool if node.action_id else "flow",
                            "arguments": node.action.arguments if node.action_id else {},
                            "current": not any(
                                other.node == node.node and other.attempt > node.attempt
                                for other in scope.nodes.all()
                            ),
                            "reused_from": {
                                "run": str(node.reused_from.execution_id),
                                "node": node.reused_from.node,
                                "receipt": str(node.reused_from_id),
                            }
                            if node.reused_from_id
                            else None,
                            "attempt": node.attempt,
                            "state": node.state,
                            "outputs": node.outputs,
                            "result": node_result(node),
                            "started_at": node.started_at.isoformat() if node.started_at else None,
                            "completed_at": node.completed_at.isoformat()
                            if node.completed_at
                            else None,
                        }
                        for node in scope.nodes.all()
                    ],
                }
                for scope in execution_scopes(execution)
            ],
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
                    "result": node_result(node),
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
        "metrics": research_metrics.request(run),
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


def flow(project, revision, *, assignment=None, base=None):
    """A saved revision as an agent reads it: its stages, and whether it can run."""
    readiness = experiment_preflight.readiness(project, revision.document, template=True)
    document = (
        research_context_authorship.project_document(assignment, revision, base=base)
        if assignment
        else revision.document
    )
    return {
        "experiment": str(revision.experiment_id),
        "revision": revision.number,
        **experiment_stages.describe(document),
        "parameter_definitions": document.get("parameters", {}),
        "ready": readiness["ready"],
        "issues": research_context_authorship.project_issue_titles(
            revision.document, document, readiness["errors"]
        ),
    }


def admit_inputs(agent, base, document):
    """New data cannot silently widen the input authority a run was admitted with."""
    from overbae.services import research_tools  # Native tool execution uses this service.

    admitted = {
        node["config"]["cell"]
        for node in base["nodes"]
        if node["kind"] == "data" and not list(references(node["config"]))
    }
    partitioned = None
    for node in document["nodes"]:
        cell = node["config"].get("cell") if node["kind"] == "data" else None
        if cell is None or list(references(node["config"])) or cell in admitted:
            continue
        if partitioned is None:
            # A partition's source is named for its retained split, never read.
            partitioned = {
                item["source"]["cell"] for item in research_tools.input_partitions(agent.assignment)
            }
        if cell not in partitioned:
            # A data stage names a version; the stage that reads its rows is checked, so a
            # final holdout can be named for a Qualify stage.
            research_tools.source_cell(agent.assignment, cell, platform_reads=True)


def agent_operation(action, request):
    raise InputValidationError("Saved experiments have been retired")


def definition(assignment):
    """The current revision, retained as an artifact of the action that saved it. It is created
    on first use and then reused, so its author and its reviewer cite one identity."""
    revision = current_revision(assignment)
    if revision is None:
        raise InputValidationError("A definition deliverable requires a saved experiment")
    try:
        author = ResearchAction.objects.filter(
            pk=UUID(revision.request_key), agent__assignment=assignment, tool="experiment"
        ).first()
    except ValueError:
        author = None
    if author is None:
        raise InputValidationError("The current flow was not edited in this assignment")
    return research.retain(
        author,
        Artifact(
            path=f"experiment/revision-{revision.number}.json",
            title=f"Experiment revision {revision.number}",
            kind="code",
            metadata={"experiment_revision": str(revision.pk), "definition": revision.fingerprint},
        ),
        context_graph.canonical(revision.document).encode(),
    )


def require_definition(assignment, artifacts):
    current = definition(assignment)
    if all(artifact.pk != current.pk for artifact in artifacts):
        raise InputValidationError(
            f"Deliver the current flow definition, artifact {current.pk}; an earlier revision "
            "cannot stand in for it"
        )
    revision = current_revision(assignment)
    return {
        "artifact": str(current.pk),
        "sha256": current.sha256,
        "revision": revision.number,
        "before": experiment_stages.describe(assignment.experiment_revision.document),
        "after": experiment_stages.describe(revision.document),
        "validation": experiment_preflight.readiness(assignment.project, revision.document),
    }


def require_delivery(assignment, artifacts, delivery):
    """Retain the matching flow receipt when the request was fulfilled through a flow."""
    from overbae.services import experiment_dispatch  # Dispatch consumes this document service.

    if delivery == "definition":
        require_definition(assignment, artifacts)
        return
    # The reconciler retains a settled run's receipt; a finish that arrives first does it here.
    try:
        run = require_outputs(assignment)
    except InputValidationError:
        return None
    if run is None:
        return None
    experiment_dispatch.reconcile_run(assignment, run)
    return run


def output_delivery(assignment):
    # Dispatch imports the document service to admit executions.
    from overbae.services import experiment_dispatch

    return {
        "completed_runs": [
            experiment_dispatch.receipt_record(run)
            for run in experiment_dispatch.owned(assignment)
            .filter(state="completed")
            .order_by("created_at", "pk")
        ]
    }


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
