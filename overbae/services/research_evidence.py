import json
from copy import deepcopy
from uuid import UUID

from django.core import signing
from django.db.models import Q

from overbae.core.errors import InputValidationError
from overbae.models import (
    ComponentExecution,
    DataPartitionPlan,
    DatasetPipelineRun,
    ExperimentNodeExecution,
    FinetuningJob,
    InferenceRequest,
    ResearchAction,
    ResearchArtifact,
    ResearchAssignment,
    TrainingCampaign,
    TrainingPlan,
    TrainingTrial,
)
from overbae.services import (
    context_graph,
    research_context_authorship,
    research_notes,
    research_training_evidence,
    training_campaigns,
    training_plans,
)
from overbae.services.research_contract import Explore


def flows(assignment):
    actions = assignment.agents.values_list("actions__pk", flat=True)
    return ResearchAssignment.objects.filter(
        project=assignment.project,
        execution__isnull=False,
        specification__task__controller_assignment=str(assignment.pk),
        specification__task__controller_action__in=[str(key) for key in actions if key],
    )


def owners(assignment):
    """The assignment and the flow runs it started; their receipts are one body of evidence."""
    return [assignment.pk, *flows(assignment).values_list("pk", flat=True)]


def investigation(assignment):
    """Every assignment working on what this one works on: the runs of its experiment, whoever
    started them. Outside an experiment, a flow run is traced to the assignment that started
    it, then to that assignment's other flow runs."""
    experiment_id = (
        assignment.experiment_revision.experiment_id
        if assignment.experiment_revision_id
        else assignment.execution_mandate.get("experiment")
    )
    if experiment_id:
        return list(
            ResearchAssignment.objects.filter(
                Q(experiment_revision__experiment_id=experiment_id)
                | Q(execution_mandate__experiment=str(experiment_id)),
                project=assignment.project,
            ).values_list("pk", flat=True)
        )
    controller = assignment.specification.get("task", {}).get("controller_assignment")
    root = (
        ResearchAssignment.objects.filter(pk=controller, project=assignment.project).first()
        if controller
        else None
    )
    return owners(root or assignment)


def artifacts(assignment):
    return ResearchArtifact.objects.filter(assignment__project=assignment.project)


def campaigns(assignment, *, observe=False):
    scope = owners(assignment) if observe else [assignment.pk]
    inherited = set()
    receipts = ExperimentNodeExecution.objects.filter(
        execution__assignment_id__in=scope,
        execution__assignment__project=assignment.project,
        reused_from__execution__assignment__project=assignment.project,
        state="completed",
    ).values_list("outputs", flat=True)
    for outputs in receipts:
        inherited.update(
            binding["campaign"]
            for binding in outputs.values()
            if binding.get("kind") == "model" and binding.get("campaign")
        )
    if observe:
        inherited.update(
            grant["id"]
            for grant in assignment.execution_mandate.get("sources", [])
            if grant["kind"] == "campaign"
        )
        # A pinned checkpoint grants read access, never control of its original campaign.
        for inputs in ExperimentNodeExecution.objects.filter(
            execution__assignment_id__in=scope,
            execution__assignment__project=assignment.project,
        ).values_list("inputs", flat=True):
            binding = inputs.get("model", {})
            if binding.get("campaign") and verified_model(assignment.project, binding):
                inherited.add(binding["campaign"])
    return TrainingCampaign.objects.filter(project=assignment.project).filter(
        Q(research_assignment_id__in=scope) | Q(pk__in=inherited)
    )


def published_model(project, job):
    job = FinetuningJob.objects.filter(project=project, pk=job).first()
    if job is None:
        return None
    proof = training_campaigns.published_checkpoint(job)
    if not proof["eligible"]:
        return None
    campaign = (
        TrainingTrial.objects.filter(job=job, campaign__project=project)
        .values_list("campaign_id", flat=True)
        .first()
    )
    return {
        "kind": "model",
        **({"campaign": str(campaign)} if campaign else {}),
        "job": str(job.pk),
        "model": job.base_model,
        "fingerprint": proof["checkpoint"]["identity"],
        "checkpoint": proof["checkpoint"],
    }


def verified_model(project, binding):
    if not binding.get("job"):
        return False
    published = published_model(project, binding["job"])
    return bool(
        published
        and binding.get("campaign") == published.get("campaign")
        and binding.get("model") == published["model"]
        and binding.get("fingerprint") == published["fingerprint"]
        and binding.get("checkpoint", {}).get("identity") == published["fingerprint"]
    )


def can_read_final(assignment):
    return context_graph.final_assignments(assignment.project_id).filter(pk=assignment.pk).exists()


def artifact_sources(artifact, *, seen=None):
    seen = {} if seen is None else seen
    key = ("artifact", artifact.pk)
    if key in seen:
        return {"unresolved_evidence"} if seen[key] is None else seen[key]
    if len(seen) >= 200:
        return {"unresolved_evidence"}
    seen[key] = None
    metadata = artifact.metadata
    cells = {str(metadata[key]) for key in ("cell", "source_cell") if metadata.get(key)}
    if isinstance(metadata.get("source_cells"), list):
        cells.update(research_notes.source_identifiers(metadata["source_cells"]))
    if artifact.action.tool == "retain_artifact":
        cells.update(workspace_sources(artifact.action, seen=seen))
        cells.update(
            research_notes.saved_sources(
                {"source_cells": artifact.action.result.get("authored_source_cells")}
            )
        )
    cells.update(producer_sources(artifact, seen=seen))
    cells.update(report_artifact_sources(artifact))
    seen[key] = cells
    return cells


def input_sources(project, bindings, *, seen=None):
    cells = set()
    for value in bindings.values():
        for binding in value if isinstance(value, list) else [value]:
            if not isinstance(binding, dict):
                continue
            if binding.get("cell"):
                cells.add(str(binding["cell"]))
            if not binding.get("artifact"):
                continue
            try:
                identifier = UUID(str(binding["artifact"]))
            except ValueError:
                cells.add("unresolved_evidence")
                continue
            artifact = (
                ResearchArtifact.objects.filter(
                    pk=identifier,
                    assignment__project=project,
                    sha256=binding.get("fingerprint"),
                )
                .select_related("action__agent__assignment")
                .first()
            )
            cells.update(
                artifact_sources(artifact, seen=seen) if artifact else {"unresolved_evidence"}
            )
    return cells


def producer_sources(artifact, *, seen=None):
    action = artifact.action
    prefix = action.request_key.split(":", 1)[0]
    if action.tool != "artifact" or prefix not in {"component-output", "flow-output"}:
        return set()
    try:
        identifier = UUID(str(artifact.metadata.get("producer_action")))
    except ValueError:
        return {"unresolved_evidence"}
    producer = (
        ResearchAction.objects.filter(
            pk=identifier,
            agent_id=action.agent_id,
            tool="component" if prefix == "component-output" else "workspace",
        )
        .select_related("agent__assignment")
        .first()
    )
    if producer is None or not action.request_key.startswith(f"{prefix}:{producer.pk}:"):
        return {"unresolved_evidence"}
    inputs = producer.experiment_inputs
    if prefix == "component-output":
        saved = (
            ComponentExecution.objects.filter(action=producer)
            .values_list("request", flat=True)
            .first()
        )
        request = saved or producer.arguments
        inputs = inputs or request.get("inputs", {})
        if request.get("operation") != "run":
            return {"unresolved_evidence"}
    elif producer.arguments.get("operation") != "python":
        return {"unresolved_evidence"}
    if artifact.metadata.get("inputs_fingerprint") != context_graph.fingerprint(inputs):
        return {"unresolved_evidence"}
    cells = input_sources(producer.agent.assignment.project, inputs, seen=seen)
    if prefix == "component-output":
        # Asset provenance resolves native authoring through this evidence service.
        from overbae.services import research_context_authorship

        cells.update(
            input_sources(producer.agent.assignment.project, request.get("inputs", {}), seen=seen)
        )
        component = research_context_authorship.resolve(
            producer.agent.assignment.project, f"experiment_asset:{request.get('component')}"
        )
        cells.update(
            research_context_authorship.asset_use_sources(component)
            if component and component.fingerprint == artifact.metadata.get("component_fingerprint")
            else {"unresolved_evidence"}
        )
    else:
        cells.update(workspace_sources(producer, seen=seen))
    return cells


def workspace_sources(action, *, seen=None):
    authored = research_notes.retained_sources(action, "authoring_sources")
    inputs = research_notes.retained_sources(action, "workspace_inputs")
    if authored is not None or inputs is not None:
        observed = action.result.get("source_cells")
        return (
            (authored or set())
            | (inputs or set())
            | (set(observed) if isinstance(observed, list) else set())
        )
    # Historical result hints and staged transfers cannot prove complete authoring inputs.
    if isinstance(action.result.get("source_cells"), list):
        return set(action.result["source_cells"]) | research_notes.UNRESOLVED
    seen = {} if seen is None else seen
    key = ("workspace", action.pk)
    if key in seen:
        return {"unresolved_evidence"} if seen[key] is None else seen[key]
    if len(seen) >= 200:
        return {"unresolved_evidence"}
    seen[key] = None
    # The retained lease bounds transfers even after discard empties the current workspace.
    cutoff = (
        action.agent.actions.filter(tool="workspace_lease", created_at__lte=action.created_at)
        .order_by("-created_at", "-pk")
        .values_list("result__discarded_sources_at", flat=True)
        .first()
    )
    transfers = action.agent.actions.filter(
        tool__in={"inspect_source", "fetch_artifact"},
        created_at__lte=action.completed_at or action.created_at,
    )
    if cutoff:
        transfers = transfers.filter(created_at__gte=cutoff)
    cells, artifacts = set(research_notes.UNRESOLVED), []
    for tool, arguments in transfers.values_list("tool", "arguments"):
        if tool == "inspect_source" and (arguments.get("export") or arguments.get("original")):
            cells.add(str(arguments.get("cell")))
        elif tool == "fetch_artifact":
            try:
                artifacts.append(UUID(str(arguments.get("artifact"))))
            except ValueError:
                continue
    for artifact in ResearchArtifact.objects.filter(
        pk__in=artifacts, assignment__project_id=action.agent.assignment.project_id
    ).select_related("action__agent__assignment"):
        cells.update(artifact_sources(artifact, seen=seen))
    seen[key] = cells
    return cells


def inference_sources(assignment, *, identifier=None, request_key=None):
    records = InferenceRequest.objects.filter(
        project=assignment.project, payload__source="research"
    )
    if request_key:
        records = records.filter(request_key=request_key)
    else:
        try:
            records = records.filter(pk=UUID(str(identifier)))
        except ValueError:
            return set()
    cells = set()
    for payload in records.values_list("payload", flat=True):
        source = payload.get("research_source", {})
        if source.get("cell"):
            cells.add(str(source["cell"]))
    return cells


def report_fields(assignment, value, *, seen=None, cache=None):
    cache = {} if cache is None else cache
    if isinstance(value, list):
        for item in value:
            yield from report_fields(assignment, item, seen=seen, cache=cache)
        return
    if not isinstance(value, dict):
        return

    def resolved(key, lookup):
        if key not in cache:
            if len(cache) >= 200:
                return {"unresolved_evidence"}
            cache[key] = {"unresolved_evidence"}
            cache[key] = lookup()
        return cache[key]

    def action_cells(identifier):
        def lookup():
            action = (
                ResearchAction.objects.filter(
                    pk=identifier, agent__assignment__project=assignment.project
                )
                .select_related("agent__assignment")
                .first()
            )
            return action_sources(assignment, action, seen=set(seen or ())) if action else set()

        return resolved(("action", identifier), lookup)

    for item in value.get("executions", []):
        try:
            identifier = UUID(str(item.get("full_receipt") or item.get("receipt")))
        except ValueError:
            continue
        yield item, ("code", "output", "error"), action_cells(identifier)
    for item in value.get("execution_failures", []):
        if not item.get("error"):
            continue
        try:
            identifier = UUID(str(item.get("receipt")))
        except ValueError:
            continue
        yield item, ("error",), action_cells(identifier)
    if value.get("run"):
        try:
            run = UUID(str(value["run"]))
        except ValueError:
            run = None
        if run:
            for item in value.get("nodes", []):
                if not item.get("error"):
                    continue

                def node_cells(item=item):
                    records = ExperimentNodeExecution.objects.filter(
                        execution_id=run,
                        execution__assignment__project=assignment.project,
                        node=item.get("node"),
                    )
                    if item.get("scope_id"):
                        records = records.filter(scope_id=item["scope_id"])
                    if item.get("attempt") is not None:
                        records = records.filter(attempt=item["attempt"])
                    cells = set()
                    for identifier in records.values_list("action_id", flat=True):
                        if identifier:
                            cells.update(action_cells(identifier))
                    return cells

                key = ("node", run, item.get("node"), item.get("scope_id"), item.get("attempt"))
                yield item, ("error",), resolved(key, node_cells)
    inferences = [*value.get("requests", []), *value.get("inferences", [])]
    if "request_key" in value and "status" in value:
        inferences.append(value)
    for item in inferences:
        if not (item.get("input") or item.get("result")):
            continue
        identifier = str(item.get("id"))
        cells = resolved(
            ("inference", identifier),
            lambda identifier=identifier: inference_sources(assignment, identifier=identifier),
        )
        yield item, ("input", "result"), cells
    for item in value.get("retained_artifacts", []):
        identifier = str(item.get("id", ""))

        def artifact_cells(identifier=identifier):
            artifact = context_artifact(assignment.project, f"research_artifact:{identifier}")
            return artifact_sources(artifact) if artifact else {"unresolved_evidence"}

        cells = resolved(("artifact", identifier), artifact_cells)
        yield item, ("title", "metadata"), cells
    # Retained user packets wrap the same reports sent as native tool results.
    for key in ("state_update", "observations", "verified_facts", "serving", "flow_runs"):
        yield from report_fields(assignment, value.get(key), seen=seen, cache=cache)


def report_sources(assignment, value, *, seen=None):
    return set().union(*(cells for _, _, cells in report_fields(assignment, value, seen=seen)))


def review_sources(assignment, value, *, seen=None):
    seen = set() if seen is None else seen
    cells, references, inferences = set(), set(), set()

    def collect(item):
        if isinstance(item, list):
            for child in item:
                collect(child)
        elif isinstance(item, dict):
            if isinstance(item.get("kind"), str) and item["kind"] in {"action", "artifact"}:
                reference(item.get("id"))
            for key, child in item.items():
                if key == "source_cells" and isinstance(child, list):
                    cells.update(research_notes.source_identifiers(child))
                elif (
                    key
                    in {
                        "cell",
                        "source_cell",
                        "prepared_cell",
                        "artifact_cell",
                    }
                    and isinstance(child, str)
                    and child
                ):
                    cells.add(child)
                elif key in {"full_receipt", "receipt", "artifact", "action"}:
                    reference(child)
                elif key == "inference":
                    reference(child, inferences)
                collect(child)
            if "request_key" in item and "status" in item:
                reference(item.get("id"), inferences)

    def reference(value, target=references):
        try:
            target.add(UUID(str(value)))
        except ValueError:
            return

    collect(value)
    if len(references) + len(inferences) > 200:
        return cells | {"unresolved_evidence"}
    for identifier in inferences:
        cells.update(inference_sources(assignment, identifier=identifier))
    for action in ResearchAction.objects.filter(
        pk__in=references, agent__assignment__project=assignment.project
    ).select_related("agent__assignment"):
        cells.update(action_sources(assignment, action, seen=seen))
    for artifact in ResearchArtifact.objects.filter(
        pk__in=references, assignment__project=assignment.project
    ).select_related("action__agent__assignment"):
        cells.update(artifact_sources(artifact))
    return cells


def project_report(assignment, value, *, boundary=None):
    return visible(assignment, value, boundary=boundary)


def report_artifact_sources(artifact):
    action = artifact.action
    if action.tool == "flow_receipt" and artifact.metadata.get("flow_run"):
        return report_sources(action.agent.assignment, action.arguments)
    if not (
        action.tool == "finish"
        and artifact.metadata.get("generated_from") == "verified_platform_records"
        and artifact.metadata.get("source_path") == "platform://research/verified-record"
    ):
        return set()
    # Historical manifests must follow their saved report, not today's mutable facts.
    from overbae.services import research

    try:
        report = json.loads(research.artifact_bytes(artifact, limit=64 * 1024 * 1024))
    except (InputValidationError, OSError, ValueError):
        return {"unresolved_evidence"}
    return report_sources(action.agent.assignment, report)


CONTEXT_AUTHORED_FIELDS = {
    **research_training_evidence.FIELDS,
    **research_context_authorship.FIELDS,
}


CONTEXT_EXECUTION_FIELDS = {
    **research_context_authorship.FIELDS,
    **research_training_evidence.FIELDS,
    "component_execution": ("receipt", "outputs", "error"),
    "node_execution": ("error",),
    "research_action": ("error",),
}


def context_authored_sources(project, reference, *, captured=None, seen=None):
    if reference.partition(":")[0] in research_training_evidence.FIELDS:
        return research_training_evidence.record_sources(
            project, reference, captured=captured, seen=seen
        )
    return research_context_authorship.context_record_sources(project, reference, seen=seen)


def context_authored_metadata(reference, facts):
    if reference.partition(":")[0] in research_training_evidence.FIELDS:
        return research_training_evidence.record_metadata(reference, facts)
    return research_context_authorship.context_record_metadata(reference, facts)


def context_authored_paths(reference, facts):
    def changed(original, projected, path=()):
        if isinstance(original, dict) and isinstance(projected, dict):
            for key, value in original.items():
                if key not in projected:
                    if value not in (None, "", {}, []):
                        yield (*path, key)
                else:
                    yield from changed(value, projected[key], (*path, key))
        elif (
            isinstance(original, list)
            and isinstance(projected, list)
            and len(original) == len(projected)
        ):
            for index, (value, retained) in enumerate(zip(original, projected, strict=True)):
                yield from changed(value, retained, (*path, str(index)))
        elif original != projected and original not in (None, "", {}, []):
            yield path

    return list(changed(facts, context_authored_metadata(reference, facts)))


def context_identity_sources(project, value, *, seen=None):
    sources = research_training_evidence.identity_sources(project, value, seen=seen)
    identity = value.get("node", value)
    reference = identity.get("reference", "") if isinstance(identity, dict) else ""
    if reference.startswith("experiment_asset:") and identity.get("label") not in {
        None,
        "experiment_asset",
        f"experiment_asset {reference.partition(':')[2]}",
    }:
        sources |= context_authored_sources(project, reference, seen=seen)
    if reference.startswith("transformation:") and identity.get("label") not in {
        None,
        "transformation",
        f"transformation {reference.partition(':')[2]}",
    }:
        pipeline = research_context_authorship.resolve(project, reference)
        sources |= (
            research_context_authorship.record_fields(pipeline, "transformation", seen).get(
                ("name",), set()
            )
            if pipeline
            else {"unresolved_evidence"}
        )
    return sources


def context_page_receipt(project, reference, facts, page_fingerprint):
    return signing.dumps(
        {
            "reference": reference,
            "page": page_fingerprint,
            "cells": sorted(context_authored_sources(project, reference, captured=facts)),
        },
        salt="research-context-read",
    )


def context_page_sources(reference, page_fingerprint, proof):
    try:
        receipt = signing.loads(proof.get("source_receipt", ""), salt="research-context-read")
    except (signing.BadSignature, TypeError, ValueError):
        return {"unresolved_evidence"}
    if receipt.get("reference") != reference or receipt.get("page") != page_fingerprint:
        return {"unresolved_evidence"}
    return set(receipt["cells"])


def context_execution_action(project, reference):
    kind, _, identifier = reference.partition(":")
    try:
        identifier = UUID(identifier)
    except ValueError:
        return None
    if kind == "research_action":
        return (
            ResearchAction.objects.filter(pk=identifier, agent__assignment__project=project)
            .select_related("agent__assignment")
            .first()
        )
    model = {
        "component_execution": ComponentExecution,
        "node_execution": ExperimentNodeExecution,
    }.get(kind)
    if model is None:
        return None
    record = (
        model.objects.filter(pk=identifier, action__agent__assignment__project=project)
        .select_related("action__agent__assignment")
        .first()
    )
    return record.action if record else None


def context_execution_sources(assignment, value, *, seen=None):
    identity = value.get("node", value)
    reference = identity.get("reference") if isinstance(identity, dict) else None
    if not isinstance(reference, str):
        return set()
    fields = CONTEXT_EXECUTION_FIELDS.get(reference.partition(":")[0])
    if not fields:
        return set()
    if isinstance(value.get("facts"), dict):
        facts = value["facts"]
        if facts.get("access") == "sealed_data" or not any(facts.get(key) for key in fields):
            return set()
        if reference.partition(":")[0] in CONTEXT_AUTHORED_FIELDS and not context_authored_paths(
            reference, facts
        ):
            return set()
    elif "content" in value:
        proof = value.get("execution_read")
        if isinstance(proof, dict):
            page = {key: child for key, child in value.items() if key != "execution_read"}
            if (
                proof.get("reference") != reference
                or proof.get("page_fingerprint") != context_graph.fingerprint(page)
                or not isinstance(proof.get("disclosed"), bool)
            ):
                return {"unresolved_evidence"}
            if not proof["disclosed"]:
                return set()
        elif str(value.get("path", "")).split("/")[1:2] in [
            ["state"],
            ["expires_at"],
            ["created_at"],
            ["completed_at"],
            ["started_at"],
        ]:
            return set()
    else:
        return set()
    if reference.partition(":")[0] in CONTEXT_AUTHORED_FIELDS:
        if "content" in value:
            proof = value.get("execution_read", {})
            return context_page_sources(reference, proof.get("page_fingerprint"), proof)
        return context_authored_sources(
            assignment.project, reference, captured=value.get("facts"), seen=seen
        )
    action = context_execution_action(assignment.project, reference)
    return action_sources(assignment, action, seen=seen) if action else {"unresolved_evidence"}


def context_execution_metadata(value):
    if not isinstance(value.get("facts"), dict):
        return {"node": value.get("node", {}), "access": "sealed_data"}
    facts = value["facts"]
    identity = value.get("node", value)
    reference = identity["reference"]
    if reference.partition(":")[0] in CONTEXT_AUTHORED_FIELDS:
        return {**value, "facts": context_authored_metadata(reference, facts)}
    fields = CONTEXT_EXECUTION_FIELDS[reference.partition(":")[0]]
    return {
        **value,
        "facts": {
            **{key: child for key, child in facts.items() if key not in fields},
            "access": "sealed_data",
            **(
                {"error": "Details of held-out source rows are unavailable."}
                if facts.get("error")
                else {}
            ),
        },
    }


def context_artifact(project, reference):
    kind, _, identifier = reference.partition(":")
    if kind != "research_artifact":
        return None
    try:
        identifier = UUID(identifier)
    except ValueError:
        return None
    return (
        ResearchArtifact.objects.filter(pk=identifier, assignment__project=project)
        .select_related("action__agent__assignment")
        .first()
    )


def context_artifact_sources(assignment, value):
    identity = value.get("node", value)
    reference = identity.get("reference") if isinstance(identity, dict) else None
    if not isinstance(reference, str) or not reference.startswith("research_artifact:"):
        return set()
    facts = value.get("facts")
    if value.get("access") == "sealed_data" or (
        isinstance(facts, dict) and facts.get("access") == "sealed_data"
    ):
        return set()
    title = identity.get("label") not in {
        None,
        "research_artifact",
        f"research_artifact {reference.partition(':')[2]}",
    }
    if (
        not title
        and "content" not in value
        and not (isinstance(facts, dict) and (facts.get("title") or facts.get("metadata")))
    ):
        return set()
    artifact = context_artifact(assignment.project, reference)
    return artifact_sources(artifact) if artifact else {"unresolved_evidence"}


def context_artifact_metadata(value):
    identity = value.get("node", value)
    if "node" in value:
        return {"node": {**identity, "label": "research_artifact"}, "access": "sealed_data"}
    projected = {**value, "label": "research_artifact", "access": "sealed_data"}
    if isinstance(value.get("facts"), dict):
        projected["facts"] = {
            **{
                key: child
                for key, child in value["facts"].items()
                if key in {"kind", "sha256", "size", "created_at"}
            },
            "access": "sealed_data",
        }
    return projected


def context_snapshot(snapshot, *, assignment=None):
    if assignment is not None and snapshot.project_id != assignment.project_id:
        raise InputValidationError("The context snapshot is unavailable in this project")
    result = deepcopy(snapshot.manifest)
    return visible(assignment, result) if assignment is not None else result


def action_sources(assignment, action, *, seen=None):
    if (
        action.tool == "explore_context"
        and action.arguments.get("operation") == "read"
        and action.arguments.get("reference", "").partition(":")[0] in CONTEXT_AUTHORED_FIELDS
        and "missing" not in action.result
    ):
        return context_execution_sources(
            assignment, action.result, seen=seen
        ) | context_identity_sources(assignment.project, action.result, seen=seen)
    if action.tool == "model":
        return research_notes.saved_sources(action.arguments)
    authored = research_notes.retained_sources(action, "authoring_sources") or set()
    return authored | action_dependencies(assignment, action, seen=seen)


def action_dependencies(assignment, action, *, seen=None):
    seen = set() if seen is None else seen
    if action.pk in seen:
        return set()
    if len(seen) >= 200:
        return {"unresolved_evidence"}
    seen.add(action.pk)
    if action.tool == "message_agent":
        if not action.result.get("event"):
            return {"unresolved_evidence"}
        return research_notes.message_sources(assignment, action.result)
    if action.tool == "inbox":
        message_records = {}
        return set().union(
            *(
                research_notes.message_sources(assignment, item, cache=message_records)
                for item in action.result.get("messages", [])
            )
        )
    if action.tool == "remember" or (
        action.tool == "manage_agent" and action.arguments.get("operation") == "resume"
    ):
        provenance = action.result.get("notes_provenance", {})
        if not isinstance(provenance, dict) or not provenance.get("note_receipt"):
            return {"unresolved_evidence"}
    if action.tool == "review" and action.arguments.get("operation") == "facts":
        return report_sources(assignment, action.result, seen=seen)
    if action.tool == "review_model" and isinstance(
        action.arguments.get("evidence_source_cells"), list
    ):
        # The projected packet can retain sealed identities without their source bytes.
        # Its saved subject still resolves independently, including historical empty hints.
        return set(action.arguments["evidence_source_cells"]) | review_sources(
            assignment, action.arguments.get("subject", {}), seen=seen
        )
    if action.tool in {"review", "review_model"}:
        return set(action.arguments.get("source_cells", [])) | review_sources(
            assignment, {"arguments": action.arguments, "result": action.result}, seen=seen
        )
    if action.tool == "flow_receipt":
        return report_sources(assignment, action.arguments, seen=seen)
    if action.tool == "serving":
        cells = report_sources(assignment, action.result, seen=seen)
        if action.arguments.get("operation") == "infer":
            cells.update(inference_sources(assignment, request_key=f"research:{action.pk}"))
        return cells
    cells = workspace_sources(action) if action.tool == "workspace" else set()
    if action.tool == "retain_artifact":
        cells.update(
            research_notes.saved_sources(
                {"source_cells": action.result.get("authored_source_cells")}
            )
        )
    if action.tool == "finish":
        cells.update(research_notes.saved_sources(action.result))
    if action.tool == "delegate":
        receipt = action.agent.assignment.events.filter(
            kind="delegated", payload__writer=str(action.pk)
        ).first()
        cells.update(
            research_notes.saved_sources(receipt.payload) if receipt else research_notes.UNRESOLVED
        )
    if action.tool == "component":
        execution = (
            ComponentExecution.objects.filter(action=action).select_related("component").first()
        )
        request = execution.request if execution else action.arguments
        cells.update(input_sources(assignment.project, action.experiment_inputs))
        cells.update(input_sources(assignment.project, request.get("inputs", {})))
        if execution and execution.error:
            cells.update(research_context_authorship.asset_use_sources(execution.component))
    if action.tool == "artifact":
        artifact = (
            ResearchArtifact.objects.filter(action=action, assignment__project=assignment.project)
            .select_related("action__agent__assignment")
            .first()
        )
        if artifact:
            cells.update(artifact_sources(artifact))
    references = []

    def collect(value):
        if isinstance(value, dict):
            cells.update(research_notes.context_identity_sources(assignment, value))
            cells.update(context_execution_sources(assignment, value, seen=seen))
            cells.update(context_identity_sources(assignment.project, value, seen=seen))
            cells.update(research_context_authorship.identity_sources(assignment.project, value))
            cells.update(
                research_training_evidence.packet_dependencies(assignment.project, value, seen=seen)
            )
            cells.update(context_artifact_sources(assignment, value))
            if (
                isinstance(value.get("kind"), str)
                and value["kind"] in {"action", "artifact"}
                and value.get("id")
            ):
                references.append(value["id"])
            for key, child in value.items():
                if key in {"full_receipt", "receipt"} and isinstance(child, str):
                    references.append(child)
                if key == "source_cells" and isinstance(child, list):
                    cells.update(research_notes.source_identifiers(child))
                if key in {"cell", "source_cell", "prepared_cell", "artifact_cell"} and isinstance(
                    child, str
                ):
                    cells.add(child)
                if key == "reference" and isinstance(child, str) and child.startswith("cell:"):
                    cells.add(child.removeprefix("cell:"))
                collect(child)
        elif isinstance(value, list):
            for child in value:
                collect(child)

    collect(action.arguments)
    result = action.result
    if action.tool == "inspect_agent" and isinstance(result, dict) and result.get("notes") == "":
        # Only delivered note text carries its author's source dependencies.
        result = {key: value for key, value in result.items() if key != "notes_provenance"}
    collect(result)
    arguments = action.arguments.get("arguments", {})
    reference = action.arguments.get("reference", "")
    if (
        action.tool == "explore_context"
        and action.arguments.get("operation") == "read"
        and reference.startswith("research_agent:")
    ):
        cells.update(research_notes.context_sources(assignment, action))
    if action.tool == "explore_context" and reference.startswith("training_plan:"):
        try:
            identifier = UUID(reference.removeprefix("training_plan:"))
        except ValueError:
            pass
        else:
            cells.update(
                str(identifier)
                for identifier in TrainingPlan.objects.filter(
                    pk=identifier, project=assignment.project
                ).values_list("source_cell_id", flat=True)
            )
    if action.tool == "platform" and action.arguments.get("name") == "get_job":
        model = {
            "dataset_pipeline": DatasetPipelineRun,
            "data_partition": DataPartitionPlan,
            "training_plan": TrainingPlan,
        }.get(arguments.get("kind"))
        try:
            identifier = UUID(str(arguments.get("id")))
        except ValueError:
            identifier = None
        if model and identifier:
            scope = (
                {"dataset__project": assignment.project}
                if model is DatasetPipelineRun
                else {"project": assignment.project}
            )
            record = model.objects.filter(pk=identifier, **scope).first()
            if record:
                cells.add(
                    str(record.source_id if model is DatasetPipelineRun else record.source_cell_id)
                )
    if action.tool == "explore_context" and reference.startswith("research_artifact:"):
        references.append(reference.removeprefix("research_artifact:"))
    if action.tool == "fetch_artifact":
        references.append(action.arguments.get("artifact"))
    if action.tool == "retain_artifact":
        cells.update(workspace_sources(action))
    if action.tool == "inspect_action":
        references.append(action.arguments.get("action"))
    if action.tool in {"history", "inspect_agent"} and isinstance(action.result, dict):
        references.extend(
            item.get("receipt") or item.get("id")
            for item in action.result.get("actions", [])
            if isinstance(item, dict)
        )
    identifiers = []
    for value in references:
        try:
            identifiers.append(UUID(str(value)))
        except ValueError:
            continue
    for retained in ResearchAction.objects.filter(
        pk__in=identifiers, agent__assignment__project=assignment.project
    ):
        cells.update(action_sources(assignment, retained, seen=seen))
    for artifact in ResearchArtifact.objects.filter(
        pk__in=identifiers, assignment__project=assignment.project
    ).select_related("action__agent__assignment"):
        cells.update(artifact_sources(artifact))
    return cells


def action_arguments(assignment, action, *, boundary=None):
    # Archived requests can contain source-derived findings and executable literals.
    from overbae.services.research_tools import source_boundary, sources_permitted

    boundary = boundary or source_boundary(assignment)
    _, denied, _, _ = boundary
    cells = action_sources(assignment, action)
    authored_note = action.tool in {"remember", "delegate", "message_agent"} or (
        action.tool == "manage_agent" and action.arguments.get("operation") == "resume"
    )
    if not (
        (denied and cells & (denied | {"unresolved_evidence"}))
        or (authored_note and not sources_permitted(assignment, cells, boundary=boundary))
    ):
        return action.arguments
    names = {
        "operation",
        "name",
        "kind",
        "id",
        "action",
        "artifact",
        "agent",
        "reference",
        "cell",
        "source_cell",
        "source_fingerprint",
        "outcome",
        "execution",
    }
    result = {key: value for key, value in action.arguments.items() if key in names}
    if isinstance(action.arguments.get("arguments"), dict):
        result["arguments"] = {
            key: value
            for key, value in action.arguments["arguments"].items()
            if key in names - {"name"}
        }
    return {**result, "access": "sealed_data"}


def helper_result(assignment, result, *, boundary=None):
    try:
        identifier = UUID(str(result.get("handoff")))
    except (AttributeError, ValueError):
        return visible(assignment, result, boundary=boundary)
    handoff = ResearchAction.objects.filter(
        pk=identifier, tool="finish", agent__assignment=assignment
    ).first()
    return (
        action_result(assignment, handoff, boundary=boundary)
        if handoff
        else visible(assignment, result, boundary=boundary)
    )


def matches_context_search(node, query):
    return (
        not query
        or node.get("source", {}).get("id") == query
        or query.casefold() in node.get("label", "").casefold()
    )


def action_result(assignment, action, *, boundary=None):
    # The tool dispatcher and model history both consume this projection.
    from overbae.services.research_tools import (
        SealedSourceError,
        readable_input,
        sealed_view,
        source_boundary,
        source_cell,
        sources_permitted,
    )

    boundary = boundary or source_boundary(assignment)
    _, denied, _, _ = boundary
    if action.tool == "explore_context" and action.state == "completed":
        # The catalogue imports the compiler, which imports this evidence projection.
        from overbae.services import research_catalogue

        contract = research_catalogue.contract_request(Explore.model_validate(action.arguments))
        if contract is not None:
            # Platform schemas carry no dataset bytes; rebuild instead of trusting saved payloads.
            return research_catalogue.contracts(action.agent, contract)
    if action.tool == "inspect_source" and action.state == "completed":
        try:
            cell = source_cell(assignment, action.arguments.get("cell"), boundary=boundary)
            if action.result.get("access") in {"sealed", "sealed_data", "metadata_only"}:
                return readable_input(cell, details=False) | {
                    "read": {"tool": "inspect_source", "cell": str(cell.pk)}
                }
        except SealedSourceError as sealed:
            return sealed_view(assignment, sealed.cell)
        except InputValidationError:
            pass
    if action.tool in {"asset", "experiment"}:
        return visible(
            assignment,
            research_context_authorship.project_action(assignment, action, action.result),
            boundary=boundary,
        )
    if (
        action.tool == "explore_context"
        and action.arguments.get("operation") == "read"
        and action.arguments.get("reference", "").startswith("research_agent:")
        and not sources_permitted(
            assignment, research_notes.context_sources(assignment, action), boundary=boundary
        )
    ):
        return {"receipt": str(action.pk), "state": action.state, "access": "sealed_data"}
    if action.tool == "explore_context" and action.arguments.get("operation") == "search":
        # Native context queries use this projection for their retained responses.
        from overbae.services import context_query

        result = visible(assignment, action.result, boundary=boundary)
        query = action.arguments.get("query", "")
        if query and isinstance(result.get("nodes"), list):
            verified = context_query.verified_search_page(
                assignment.project, action.arguments, action.result
            )
            original = {node["reference"]: node for node in action.result["nodes"]}
            selected = [
                node
                for node in result["nodes"]
                if node.get("source", {}).get("id") == query
                or verified
                and original.get(node["reference"], {}).get("label") == node.get("label")
                and matches_context_search(node, query)
            ]
            if not verified or len(selected) != len(result["nodes"]):
                result = {**result, "nodes": selected, "next_cursor": None}
        result.pop("search_receipt", None)
        return result
    if action.tool == "explore_context" and (
        (
            action.arguments.get("operation") == "read"
            and action.arguments.get("reference", "").partition(":")[0] in CONTEXT_AUTHORED_FIELDS
        )
        or action.arguments.get("operation") == "traverse"
        or (
            action.state == "completed"
            and action.arguments.get("operation") == "read"
            and str(action.arguments.get("reference", "")).startswith("research_artifact:")
            and action.result.get("node", {}).get("reference") == action.arguments["reference"]
        )
    ):
        # Graph reads disclose the retained entity, not the reader's earlier observations.
        return visible(assignment, action.result, boundary=boundary)
    if action.tool == "message_agent":
        return research_notes.project_message(assignment, action.result, boundary=boundary)
    if action.tool == "serving" or (
        action.tool == "review" and action.arguments.get("operation") == "facts"
    ):
        return project_report(assignment, action.result, boundary=boundary)
    source_reader = action.tool in {
        "model",
        "remember",
        "manage_agent",
        "review",
        "review_model",
        "delegate",
        "artifact",
        "component",
        "flow_receipt",
        "platform",
        "inspect_source",
        "explore_context",
        "inspect_action",
        "history",
        "inspect_agent",
        "workspace",
        "finish",
        "retain_artifact",
        "fetch_artifact",
    }
    if (
        source_reader
        and denied
        and action_sources(assignment, action) & (denied | {"unresolved_evidence"})
    ):
        result = {"receipt": str(action.pk), "state": action.state, "access": "sealed_data"}
        stored = action.result if isinstance(action.result, dict) else {}
        if action.tool == "inspect_agent":
            result.update(
                {
                    key: stored[key]
                    for key in ("agent", "id", "parent", "role", "state")
                    if key in stored
                }
            )
            result["result"] = helper_result(
                assignment, stored.get("result", {}), boundary=boundary
            )
            handoff = stored.get("handoff", {})
            result["handoff"] = {
                key: handoff[key] for key in ("handoff", "state") if key in handoff
            }
            records = {
                str(item.pk): item
                for item in ResearchAction.objects.filter(
                    pk__in=[entry["id"] for entry in stored.get("actions", []) if entry.get("id")],
                    agent__assignment=assignment,
                )
            }
            result["actions"] = [
                {
                    "id": str(retained.pk),
                    "tool": retained.tool,
                    "state": retained.state,
                    "result": action_result(assignment, retained, boundary=boundary),
                }
                for entry in stored.get("actions", [])
                if (retained := records.get(str(entry.get("id"))))
            ]
        elif action.tool == "component":
            result.update(
                {key: stored[key] for key in ("execution", "component", "state") if key in stored}
            )
        elif action.tool in {"review", "review_model"}:
            result.update(accepted=False, state="insufficient", error="source_access_changed")
        elif action.tool == "workspace":
            result.update(
                {key: stored[key] for key in ("state", "exit_code", "timed_out") if key in stored}
            )
        elif action.tool == "remember":
            result.update({key: stored[key] for key in ("saved",) if key in stored})
        elif action.tool == "manage_agent":
            result.update({key: stored[key] for key in ("agent", "state") if key in stored})
        elif action.tool == "finish":
            result.update({key: stored[key] for key in ("handoff", "outcome") if key in stored})
        elif action.tool in {"retain_artifact", "artifact"}:
            result.update(
                {
                    key: stored[key]
                    for key in ("id", "kind", "sha256", "bytes", "agent")
                    if key in stored
                }
            )
        if action.tool == "platform" and action.arguments.get("name") == "get_job":
            result.update({key: stored[key] for key in ("id", "kind", "status") if key in stored})
        for key in ("workflow", "run", "progress"):
            record = stored.get(key)
            if isinstance(record, dict):
                result[key] = {
                    name: record[name]
                    for name in (
                        "id",
                        "kind",
                        "state",
                        "source_cell",
                        "source_fingerprint",
                        "output_cell",
                        "recipe",
                        "members",
                    )
                    if name in record
                }
                if key == "progress" and "bindings" in record:
                    result[key]["bindings"] = training_plans.public_bindings(record["bindings"])
        if stored.get("error"):
            result["error"] = "Details of held-out source rows are unavailable."
        return result
    return visible(assignment, action.result, boundary=boundary)


def visible(assignment, value, *, boundary=None):
    # Context and tool dispatch use this projector after resolving source permissions.
    from overbae.services.research_tools import source_boundary, sources_permitted

    boundary = boundary or source_boundary(assignment)
    _, denied, hashes, _ = boundary
    projected = deepcopy(value)
    changed = False
    if denied:
        for item, fields, cells in report_fields(assignment, projected):
            if cells & (denied | {"unresolved_evidence"}):
                for field in fields:
                    if field == "error":
                        item[field] = "Details of held-out source rows are unavailable."
                    else:
                        item.pop(field, None)
                item["access"] = "sealed_data"
                changed = True
    if changed and isinstance(projected, dict):
        projected["access"] = "sealed_data"
    reviews = {}
    message_records = {}
    source_permissions = {}
    artifact_permissions = {}

    def permitted_sources(cells):
        return sources_permitted(assignment, cells, boundary=boundary, cache=source_permissions)

    def permitted_artifact(item):
        identity = item.get("node", item)
        reference = identity.get("reference", "")
        if reference not in artifact_permissions:
            artifact = context_artifact(assignment.project, reference)
            artifact_permissions[reference] = bool(
                artifact and artifacts(assignment).filter(pk=artifact.pk).exists()
            )
        return artifact_permissions[reference]

    def permitted_context(item, cells):
        identity = item.get("node", item)
        reference = identity.get("reference", "") if isinstance(identity, dict) else ""
        if reference.partition(":")[0] in research_context_authorship.FIELDS:
            return research_context_authorship.context_permitted(assignment, reference, cells)
        if permitted_sources(cells):
            return True
        action = context_execution_action(assignment.project, reference)
        if action is None or action.tool != "component":
            return False
        execution = (
            ComponentExecution.objects.filter(action=action).select_related("component").first()
        )
        if execution is None or not execution.error:
            return False
        asset_cells = research_context_authorship.asset_use_sources(execution.component)
        authored = research_notes.retained_sources(action, "authoring_sources")
        inputs = input_sources(assignment.project, action.experiment_inputs) | input_sources(
            assignment.project, execution.request.get("inputs", {})
        )
        return (
            permitted_sources(
                inputs | (authored if authored is not None else {"unresolved_evidence"})
            )
            and permitted_sources(cells - asset_cells)
            and research_context_authorship.context_permitted(
                assignment, f"experiment_asset:{execution.component_id}", asset_cells
            )
        )

    def redact(item):
        if isinstance(item, dict):
            identity = item.get("node", item)
            reference = identity.get("reference", "") if isinstance(identity, dict) else ""
            facts = item.get("facts")
            if (
                reference.startswith("cell:")
                and isinstance(facts, dict)
                and facts.get("access") not in {"sealed", "metadata_only", "sealed_data"}
                and not permitted_sources({reference.removeprefix("cell:")})
            ):
                item = {
                    **item,
                    "facts": {
                        **{
                            key: child
                            for key, child in facts.items()
                            if key
                            in {
                                "state",
                                "status",
                                "is_baseline",
                                "source_type",
                                "fingerprint",
                                "rows",
                            }
                        },
                        "access": "sealed_data",
                    },
                }
                if reference.removeprefix("cell:") in denied or facts.get("fingerprint") in hashes:
                    if "node" in item:
                        item["node"] = {**identity, "label": "cell"}
                    else:
                        item["label"] = "cell"
            item = research_training_evidence.project_packets(
                assignment.project, item, permitted_sources
            )
            if not permitted_context(item, context_identity_sources(assignment.project, item)):
                identity = item.get("node", item)
                identity["label"] = identity["reference"].partition(":")[0]
            artifact_cells = context_artifact_sources(assignment, item)
            if artifact_cells and (
                (denied and artifact_cells & (denied | {"unresolved_evidence"}))
                or (not permitted_sources(artifact_cells) and not permitted_artifact(item))
            ):
                item = context_artifact_metadata(item)
            if not permitted_context(item, context_execution_sources(assignment, item)):
                item = context_execution_metadata(item)
            if not permitted_sources(research_notes.context_identity_sources(assignment, item)):
                item = {**item, "label": "research_agent"}
            if isinstance(item.get("context_delegation"), dict):
                retained = research_notes.context_delegation_receipt(
                    assignment, item["context_delegation"]
                )
                if retained is None or not permitted_sources(retained[1]):
                    item = {**item, "task": "", "work_order": {}, "access": "sealed_data"}
            if isinstance(item.get("delegation_provenance"), dict):
                item = research_notes.project_delegation(assignment, item, boundary=boundary)
            if {"event", "sender", "recipient", "message"} <= item.keys():
                item = research_notes.project_message(
                    assignment, item, boundary=boundary, cache=message_records
                )
            if isinstance(item.get("working_notes"), dict):
                item["working_notes"] = research_notes.project(
                    assignment, item["working_notes"], boundary=boundary
                )
            if isinstance(item.get("notes"), str) and (
                "notes_provenance" in item or "work_order" in item
            ):
                note = research_notes.project(
                    assignment,
                    {**item.get("notes_provenance", {}), "text": item["notes"]},
                    boundary=boundary,
                )
                item["notes"] = note["text"]
                item["notes_provenance"] = {
                    key: value for key, value in note.items() if key != "text"
                }
            # Review summaries are copied into state and reports with their retained receipt.
            reference = item.get("receipt")
            if denied and isinstance(reference, str):
                if reference not in reviews:
                    try:
                        identifier = UUID(reference)
                    except ValueError:
                        review = None
                    else:
                        review = (
                            ResearchAction.objects.filter(
                                pk=identifier,
                                tool__in={"review", "review_model"},
                                agent__assignment__project=assignment.project,
                            )
                            .select_related("agent__assignment")
                            .first()
                        )
                    reviews[reference] = bool(
                        review
                        and action_sources(assignment, review) & (denied | {"unresolved_evidence"})
                    )
                if reviews[reference]:
                    return {
                        "receipt": reference,
                        "accepted": False,
                        "state": "insufficient",
                        "access": "sealed_data",
                        "error": "source_access_changed",
                    }
            identifiers = [item.get(key) for key in ("cell", "source_cell", "prepared_cell")]
            fingerprints = [item.get(key) for key in ("fingerprint", "source_fingerprint")]
            row_details = (
                bool(
                    {"profile", "source_columns", "examples", "row_format", "originals"}
                    & item.keys()
                )
                or isinstance(item.get("rows"), list)
                or bool(item.get("error"))
                or item.get("access") in {"readable", "platform_only", "metadata_only", "sealed"}
            )
            if row_details and (
                any(
                    isinstance(identifier, str) and identifier in denied
                    for identifier in identifiers
                )
                or any(
                    isinstance(identity, str) and identity in hashes for identity in fingerprints
                )
            ):
                kept = {
                    **{
                        key: item[key]
                        for key in (
                            "id",
                            "cell",
                            "source_cell",
                            "fingerprint",
                            "source_fingerprint",
                            "state",
                            "kind",
                            "role",
                            "dataset",
                            "row_count",
                        )
                        if key in item
                    },
                    "access": "sealed_data",
                }
                if item.get("access") in {"platform_only", "metadata_only", "sealed"}:
                    kept["access"] = item["access"]
                    if item.get("reason") in {
                        "source_access_denied",
                        "unresolved_source_provenance",
                    }:
                        kept["reason"] = item["reason"]
                    if item["access"] == "platform_only" and "schema" in item:
                        kept["schema"] = item["schema"]
                    if "readable_partitions" in item:
                        kept["readable_partitions"] = redact(item["readable_partitions"])
                    if "unavailable_partitions" in item:
                        kept["unavailable_partitions"] = redact(item["unavailable_partitions"])
                return kept
            return {
                key: (
                    [
                        {
                            **record,
                            "result": helper_result(
                                assignment, record.get("result", {}), boundary=boundary
                            ),
                        }
                        if isinstance(record, dict)
                        else redact(record)
                        for record in child
                    ]
                    if key == "helpers" and isinstance(child, list)
                    else redact(child)
                )
                for key, child in item.items()
            }
        if isinstance(item, list):
            return [redact(child) for child in item]
        return item

    projected = research_context_authorship.project_packets(
        assignment, projected, permitted_sources
    )
    return redact(projected)
