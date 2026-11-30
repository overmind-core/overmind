import hashlib
import json
from copy import deepcopy
from uuid import UUID

from django.utils import timezone

from modal_shared.decisions import DECISION_OBJECTIVES
from overbae.models import (
    ExperimentNodeExecution,
    FinetuningJob,
    ResearchAction,
    ResearchExperimentRevision,
    TrainingAgentRun,
    TrainingCampaign,
    TrainingCampaignDecision,
    TrainingControl,
    TrainingExecution,
    TrainingExperiment,
    TrainingInvestigation,
    TrainingPlan,
    TrainingPreparation,
    TrainingProgram,
    TrainingTrial,
)
from overbae.services import context_graph, research_context_authorship, research_notes

FIELDS = {
    "training_plan": ("name", "specification"),
    "training_experiment": ("name", "purpose", "variants"),
    "training_preparation": ("report", "error"),
    "training_campaign": ("specification", "result", "engineering_outcome"),
    "training_campaign_decision": ("result", "error", "result__diagnostic__outcome"),
    "training_investigation": ("hypothesis", "result"),
    "training_trial": ("proposal", "error"),
    "training_run": ("name", "use_case", "error"),
    "training_agent_run": ("result", "error"),
    "training_program": ("manifest", "files", "file", "inventory"),
    "training_execution": ("qualification", "files", "events", "error"),
    "training_control": ("reason", "receipt", "verification"),
}
UNRESOLVED = {"unresolved_evidence"}
ERROR = "Details of held-out source rows are unavailable."
MODELS = {
    "training_plan": (TrainingPlan, "project"),
    "training_experiment": (TrainingExperiment, "project"),
    "training_preparation": (TrainingPreparation, "cell__dataset__project"),
    "training_campaign": (TrainingCampaign, "project"),
    "training_campaign_decision": (TrainingCampaignDecision, "campaign__project"),
    "training_investigation": (TrainingInvestigation, "campaign__project"),
    "training_trial": (TrainingTrial, "campaign__project"),
    "training_run": (FinetuningJob, "project"),
    "training_agent_run": (TrainingAgentRun, "job__project"),
    "training_program": (TrainingProgram, "project"),
    "training_execution": (TrainingExecution, "job__project"),
    "training_control": (TrainingControl, "execution__job__project"),
}


def selected(value, keys):
    return (
        {key: child for key, child in value.items() if key in keys}
        if isinstance(value, dict)
        else {}
    )


def proposal_metadata(value):
    return selected(
        value,
        {
            "base_model",
            "hyperparameters",
            "procedure",
            "program",
            "parent_trial",
            "initialization",
            "allocation_usd",
            "max_seconds",
        },
    )


def diagnostic_metadata(value):
    result = selected(
        value,
        {
            "program_identity",
            "reservation_usd",
            "rate_card",
            "scope",
            "submission",
            "recovery",
        },
    )
    if isinstance(value, dict) and "outcome" in value:
        result["outcome"] = selected(value["outcome"], {"state", "exit_code"})
    if isinstance(value, dict) and "request" in value:
        result["request"] = selected(value["request"], {"max_seconds"})
    return result


def decision_metadata(value):
    result = selected(
        value,
        {
            "action",
            "accepted",
            "trial",
            "program",
            "fingerprint",
            "control",
            "control_id",
            "checkpoint",
            "value",
            "investigation",
            "inspection_reused",
            "verification_metric",
        },
    )
    if not isinstance(value, dict):
        return result
    if isinstance(value.get("proposal"), dict):
        result["proposal"] = proposal_metadata(value["proposal"])
    if isinstance(value.get("diagnostic"), dict):
        result["diagnostic"] = diagnostic_metadata(value["diagnostic"])
    if isinstance(value.get("inspection"), dict):
        inspection = value["inspection"]
        result["inspection"] = {
            **selected(inspection, {"reference", "request"}),
            "result": selected(
                inspection.get("result"),
                {
                    "cell",
                    "fingerprint",
                    "offset",
                    "limit",
                    "total",
                    "next_offset",
                    "truncated",
                },
            ),
        }
    if isinstance(value.get("conclusion"), dict):
        result["conclusion"] = selected(value["conclusion"], {"outcome"})
    return result


def record_metadata(reference, facts):
    kind = reference.partition(":")[0]
    result = deepcopy(facts)
    for field in FIELDS.get(kind, ()):
        if field not in result:
            continue
        value = result.pop(field)
        if field == "error" and value:
            result[field] = ERROR
        elif kind == "training_preparation" and field == "report":
            result[field] = selected(
                value,
                {
                    "ready",
                    "rows",
                    "tokens",
                    "supervised_tokens",
                    "supervised_decisions",
                    "max_tokens",
                    "incompatible_rows",
                    "retryable",
                    "progress",
                },
            )
        elif kind in {"training_campaign_decision", "training_agent_run"} and field == "result":
            result[field] = decision_metadata(value)
        elif field == "result__diagnostic__outcome":
            result[field] = selected(value, {"state", "exit_code"})
        elif kind == "training_experiment" and field == "variants":
            result[field] = [
                selected(
                    variant,
                    {
                        "base_model",
                        "cell",
                        "development_cell",
                        "hyperparameters",
                    },
                )
                for variant in value
            ]
        elif kind == "training_investigation" and field == "result":
            result[field] = selected(value, {"outcome", "evidence", "basis"})
        elif kind == "training_trial" and field == "proposal":
            result[field] = proposal_metadata(value)
        elif kind == "training_program" and field == "manifest":
            result[field] = selected(value, {"runtime", "objective", "controls", "parameters"})
        elif field == "specification":
            result[field] = {
                key: child
                for key, child in value.items()
                if key
                not in {
                    "task",
                    "name",
                    "description",
                    "hypothesis",
                    "rationale",
                    "implementation",
                }
            }
        elif kind == "training_campaign" and field == "result":
            result[field] = selected(
                value,
                {
                    "selected_trial",
                    "selected_checkpoint",
                    "selected_job",
                    "stopped_reason",
                    "limitation",
                    "state",
                    "status",
                },
            )
        elif kind == "training_campaign" and field == "engineering_outcome":
            result[field] = {key: child for key, child in value.items() if key != "objective"}
        elif kind == "training_control" and field == "verification":
            result[field] = {
                key: child
                for key, child in value.items()
                if key
                not in {
                    "expected_effect",
                    "error",
                    "reason",
                    "observations",
                }
            }
        elif kind == "training_control" and field == "receipt":
            result[field] = selected(
                value,
                {
                    "state",
                    "operation",
                    "revision",
                    "sequence",
                    "applied",
                    "applied_at",
                    "acknowledged_at",
                    "expected_revision",
                    "value",
                },
            )
    return {**result, "access": "sealed_data"}


def protected_paths(reference, facts, prefix=()):
    masked = record_metadata(reference, facts)

    def changed(original, projected, path):
        if isinstance(original, dict) and isinstance(projected, dict):
            for key, child in original.items():
                if key not in projected:
                    if child not in (None, "", {}, []):
                        yield (*path, key)
                else:
                    yield from changed(child, projected[key], (*path, key))
        elif original != projected and original not in (None, "", {}, []):
            yield path

    return list(changed(facts, masked, prefix))


def record(project, reference):
    kind, _, identifier = reference.partition(":")
    if kind not in MODELS:
        return None
    try:
        identifier = UUID(identifier)
    except (ValueError, TypeError):
        return None
    model, scope = MODELS[kind]
    return model.objects.filter(pk=identifier, **{scope: project}).first()


def action_sources(project, identifier, *, seen):
    try:
        identifier = UUID(str(identifier))
    except (ValueError, TypeError):
        return UNRESOLVED
    action = (
        ResearchAction.objects.filter(
            pk=identifier,
            agent__assignment__project=project,
        )
        .select_related("agent__assignment")
        .first()
    )
    if action is None:
        return UNRESOLVED
    authored = research_notes.retained_sources(action, "authoring_sources")
    workspace = research_notes.retained_sources(action, "workspace_inputs")
    return (authored | (workspace or set())) if authored is not None else UNRESOLVED


def flow_program_sources(program, trial, *, seen):
    try:
        identifier = UUID(trial.request_key.removeprefix("flow-trial:"))
    except ValueError:
        return UNRESOLVED
    action = (
        ResearchAction.objects.filter(
            pk=identifier,
            agent__assignment__project_id=program.project_id,
            tool="training",
            experiment_revision__isnull=False,
        )
        .select_related("experiment_revision__experiment")
        .first()
    )
    if action is None or action.result.get("id") != str(trial.campaign_id):
        return UNRESOLVED
    binding = action.experiment_inputs.get("program", {})
    if binding.get("files") != program.files or binding.get("manifest") != program.manifest:
        return UNRESOLVED
    receipt = ExperimentNodeExecution.objects.filter(action=action).select_related("scope").first()
    if receipt is None:
        return UNRESOLVED
    edge = next(
        (
            edge
            for edge in receipt.scope.document["edges"]
            if edge["target"] == receipt.node and edge["input"] == "program"
        ),
        None,
    )
    if edge is None:
        return UNRESOLVED
    source = next(
        (
            node
            for node in receipt.scope.document["nodes"]
            if node["id"] == edge["source"] and node["kind"] == "program"
        ),
        None,
    )
    if source is None or binding != {
        "kind": "program",
        **source["config"],
        "fingerprint": context_graph.fingerprint(source["config"]),
    }:
        return UNRESOLVED
    ancestry, scope = [], receipt.scope
    while scope.parent_id:
        parent = ExperimentNodeExecution.objects.select_related("scope").get(pk=scope.parent_id)
        ancestry.append(parent.node)
        scope = parent.scope
    revision = action.experiment_revision
    document, prefix = revision.document, ("document",)
    for name in reversed(ancestry):
        index = next((i for i, node in enumerate(document["nodes"]) if node["id"] == name), None)
        if index is None:
            return UNRESOLVED
        config = document["nodes"][index]["config"]
        if isinstance(config.get("recipe"), dict):
            document = config["recipe"]
            prefix += ("nodes", index, "config", "recipe")
        else:
            revision = (
                ResearchExperimentRevision.objects.filter(
                    experiment__project_id=program.project_id,
                    experiment_id=config.get("experiment"),
                    number=config.get("revision"),
                )
                .select_related("experiment")
                .first()
            )
            if revision is None:
                return UNRESOLVED
            document, prefix = revision.document, ("document",)
    index = next(
        (i for i, node in enumerate(document["nodes"]) if node["id"] == source["id"]), None
    )
    if index is None or document["nodes"][index]["config"] != source["config"]:
        return UNRESOLVED
    fields = research_context_authorship.record_fields(revision, "experiment_revision", seen)
    return fields.get(prefix + ("nodes", index, "config", "files"), UNRESOLVED)


def input_sources(project, value, *, seen=None):
    if not isinstance(value, dict):
        return UNRESOLVED
    receipt = value.get("disclosure_sources")
    if (
        isinstance(receipt, dict)
        and isinstance(receipt.get("cells"), list)
        and receipt.get("packet")
    ):
        return set(receipt["cells"])
    if value.get("research_action"):
        return action_sources(project, value["research_action"], seen=seen)
    # Historical planner calls retained the complete request. Historical Training-agent
    # calls retained a snapshot, but not which facts survived the packet budget.
    if not {"campaign", "training_data", "development_data", "context"} <= value.keys():
        return UNRESOLVED
    return packet_sources(project, value, seen=seen)


def packet_sources(project, value, *, seen=None):
    # Research evidence imports Training's source definitions.
    from overbae.services import research_evidence

    seen = set(seen or ())
    cells = set()
    for field in ("training_data", "development_data"):
        data = value.get(field)
        if isinstance(data, dict) and any(
            data.get(key)
            for key in (
                "examples",
                "raw_example",
                "common_options",
                "target_mass",
            )
        ):
            reference = data.get("reference", "")
            cells.update(
                {reference.removeprefix("cell:")} if reference.startswith("cell:") else UNRESOLVED
            )
    for node in value.get("context", {}).get("nodes", []):
        reference = node.get("reference", "")
        kind = reference.partition(":")[0]
        facts = node.get("facts", {})
        cells.update(research_evidence.context_identity_sources(project, node, seen=seen))
        if facts.get("access") == "sealed_data":
            continue
        if kind in FIELDS and protected_paths(reference, facts):
            cells.update(record_sources(project, reference, captured=facts, seen=seen))
        elif kind == "cell" and any(
            facts.get(key) for key in ("stats", "parameters", "profile", "examples")
        ):
            cells.add(reference.removeprefix("cell:"))
        elif kind == "research_artifact":
            artifact = research_evidence.context_artifact(project, reference)
            cells.update(research_evidence.artifact_sources(artifact) if artifact else UNRESOLVED)
        elif (
            kind in research_evidence.CONTEXT_AUTHORED_FIELDS
            and research_evidence.context_authored_paths(reference, facts)
        ):
            cells.update(
                research_evidence.context_authored_sources(
                    project, reference, captured=facts, seen=seen
                )
            )
        elif kind in research_evidence.CONTEXT_EXECUTION_FIELDS and any(
            facts.get(key) for key in research_evidence.CONTEXT_EXECUTION_FIELDS[kind]
        ):
            action = research_evidence.context_execution_action(project, reference)
            cells.update(
                research_evidence.action_sources(action.agent.assignment, action, seen=seen)
                if action
                else UNRESOLVED
            )
        elif kind == "research_agent" and (facts.get("notes") or facts.get("task")):
            cells.update(UNRESOLVED)
    cells.update(packet_dependencies(project, value, seen=seen))
    return cells


def record_sources(project, reference, *, captured=None, seen=None):
    seen = set(seen or ())
    if reference in seen or len(seen) > 64:
        return UNRESOLVED
    seen.add(reference)
    obj = record(project, reference)
    if obj is None:
        return UNRESOLVED
    kind = reference.partition(":")[0]
    if captured is not None:
        for field in FIELDS[kind]:
            if field not in captured or not hasattr(obj, field):
                continue
            value = captured[field]
            expected = getattr(obj, field)
            if field == "result" and set(value) == {"diagnostic"}:
                value = {
                    "diagnostic": {
                        key: child
                        for key, child in value["diagnostic"].items()
                        if key not in {"id", "reference", "state", "access"}
                    }
                }
                expected = {"diagnostic": expected.get("diagnostic", {})}
            if value not in (None, "", {}, []) and context_graph.fingerprint(
                value
            ) != context_graph.fingerprint(expected):
                return UNRESOLVED
    if kind == "training_preparation":
        signature = hashlib.sha256(json.dumps(obj.config, sort_keys=True).encode()).hexdigest()
        if signature != obj.signature or str(obj.cell_id) != obj.config.get("cell"):
            return UNRESOLVED
        return {obj.config[key] for key in ("cell", "validation_cell") if obj.config.get(key)}
    if kind in {"training_campaign_decision", "training_agent_run"}:
        cells = input_sources(project, obj.input, seen=seen)
        if kind == "training_campaign_decision":
            submission = (obj.result.get("diagnostic") or {}).get("submission", {})
            cells |= {
                binding["cell"]
                for binding in submission.get("inputs", {}).values()
                if binding.get("cell")
            }
        return cells
    if kind == "training_trial":
        origin, _, identifier = obj.request_key.partition(":")
        if origin == "decision" and identifier.isdecimal():
            episode = TrainingCampaignDecision.objects.filter(
                campaign_id=obj.campaign_id,
                revision=int(identifier),
                result__trial=str(obj.pk),
            ).first()
            return (
                record_sources(project, f"training_campaign_decision:{episode.pk}", seen=seen)
                if episode
                else UNRESOLVED
            )
        if origin in {"research", "flow-trial"}:
            return action_sources(project, identifier, seen=seen)
        return UNRESOLVED
    if kind == "training_investigation":
        origin, _, revision = obj.request_key.partition(":")
        if origin != "decision" or not revision.isdecimal():
            return UNRESOLVED
        episodes = TrainingCampaignDecision.objects.filter(campaign_id=obj.campaign_id)
        author = episodes.filter(revision=int(revision)).first()
        if author is None or author.result.get("hypothesis") != obj.hypothesis:
            return UNRESOLVED
        cells = record_sources(project, f"training_campaign_decision:{author.pk}", seen=seen)
        if obj.result and (captured is None or captured.get("result")):
            authors = list(
                episodes.filter(result__investigation=str(obj.pk), result__action="conclude")
            )
            matched = [
                episode
                for episode in authors
                if all(
                    obj.result.get(key) == child
                    for key, child in episode.result.get("conclusion", {}).items()
                )
                and episode.result.get("conclusion")
            ]
            if len(matched) != 1:
                return cells | UNRESOLVED
            cells |= record_sources(
                project, f"training_campaign_decision:{matched[0].pk}", seen=seen
            )
        return cells
    if kind == "training_run":
        trial = TrainingTrial.objects.filter(job=obj).first()
        if trial:
            return record_sources(project, f"training_trial:{trial.pk}", seen=seen)
        if obj.group_id:
            return record_sources(project, f"training_experiment:{obj.group_id}", seen=seen)
        if obj.request_key and obj.request_key.startswith("research:"):
            return action_sources(project, obj.request_key.removeprefix("research:"), seen=seen)
        return set()
    if kind == "training_control":
        origin, _, identifier = obj.request_key.partition(":")
        owner = {"campaign": "training_campaign_decision", "agent": "training_agent_run"}.get(
            origin
        )
        if owner:
            episode = record(project, f"{owner}:{identifier}")
            key = "control_id" if origin == "campaign" else "control"
            if episode and episode.result.get(key) == str(obj.pk):
                expected = episode.result.get("rationale", "")
                expected = expected[:4000] if origin == "campaign" else expected
                if obj.reason != expected:
                    return UNRESOLVED
                return record_sources(project, f"{owner}:{identifier}", seen=seen)
            return UNRESOLVED
        if obj.origin in {"guard", "user"}:
            return set()
        return UNRESOLVED
    if kind == "training_program":
        if captured is not None and captured.get("experiment"):
            execution = record(project, f"training_execution:{captured.get('training_execution')}")
            if (
                execution is None
                or execution.program_id != obj.pk
                or captured.get("training_program") != str(obj.pk)
                or not context_graph.source_matches(captured, obj.files, obj.manifest)
            ):
                return UNRESOLVED
        # Execution services import this projection through provider admission.
        from overbae.services import training_execution

        if obj.manifest.get("objective") in {"sft", *DECISION_OBJECTIVES}:
            engine = training_execution.engine_program(
                obj.manifest.get("runtime"), obj.manifest["objective"]
            )
            if obj.files == engine["files"] and obj.manifest == engine["manifest"]:
                return set()
        authors = list(
            TrainingAgentRun.objects.filter(job__project=project, result__program=str(obj.pk))
        )
        actions = list(
            ResearchAction.objects.filter(
                agent__assignment__project=project,
                tool="training",
                arguments__operation="program",
                result__program=str(obj.pk),
            ).select_related("agent__assignment")
        )
        flow_trials = list(
            TrainingTrial.objects.filter(
                campaign__project=project,
                campaign__context_id=obj.context_id,
                proposal__program=str(obj.pk),
                request_key__startswith="flow-trial:",
            ).select_related("campaign")
        )
        if not authors and not actions and not flow_trials:
            return UNRESOLVED
        return set().union(
            *(
                record_sources(project, f"training_agent_run:{author.pk}", seen=seen)
                for author in authors
            ),
            *(action_sources(project, action.pk, seen=seen) for action in actions),
            *(flow_program_sources(obj, trial, seen=seen) for trial in flow_trials),
        )
    if kind == "training_execution":
        cells = record_sources(project, f"training_program:{obj.program_id}", seen=seen)
        preparation = obj.submission.get("preparation")
        if isinstance(preparation, dict) and preparation.get("id"):
            cells |= record_sources(project, f"training_preparation:{preparation['id']}", seen=seen)
        # Qualification and runtime diagnostics also inspect the admitted data, retained
        # in the execution configuration; the job's mutable current cell is not evidence.
        for key in ("cell", "validation_cell"):
            binding = obj.configuration.get(key)
            if isinstance(binding, str):
                cells.add(binding)
        return cells
    if kind in {"training_campaign", "training_experiment", "training_plan"}:
        if obj.request_key.startswith("research:"):
            return action_sources(project, obj.request_key.removeprefix("research:"), seen=seen)
        # Direct campaign admission is user configuration. Native model-authored
        # campaigns always carry their Research action's reserved request key.
        return set()
    return UNRESOLVED


def identity_sources(project, value, *, seen=None):
    identity = value.get("node", value)
    reference = identity.get("reference", "") if isinstance(identity, dict) else ""
    kind = reference.partition(":")[0]
    if kind not in {
        "training_investigation",
        "training_run",
        "training_experiment",
        "training_plan",
    }:
        return set()
    if identity.get("label") in {None, kind, f"{kind} {reference.partition(':')[2]}"}:
        return set()
    return record_sources(project, reference, seen=seen)


def experiment_source_reference(project, value):
    if not (
        isinstance(value, dict)
        and value.get("kind") == "training"
        and value.get("experiment")
        and isinstance(value.get("revision"), int)
        and {"files", "file", "inventory", "manifest"} & value.keys()
    ):
        return None
    if value.get("training_program") or value.get("training_execution"):
        return f"training_program:{value.get('training_program', 'unresolved')}"
    revision = ResearchExperimentRevision.objects.filter(
        experiment_id=value["experiment"],
        experiment__project=project,
        number=value["revision"],
    ).first()
    if revision:
        for _, path, _value in research_context_authorship.document_fields(revision.document):
            if path[-2:] != ("config", "files"):
                continue
            owner = research_context_authorship.at(revision.document, path[:-2])
            if owner.get("id") == value.get("owner") and owner.get("kind") == "program":
                return None
    # A default engine template has no authored source. Historical custom packets
    # lack the original execution identity and must not bind to a later run.
    manifest = value.get("manifest", {})
    if (
        isinstance(manifest, dict)
        and isinstance(manifest.get("objective"), str)
        and manifest["objective"] in {"sft", *DECISION_OBJECTIVES}
    ):
        from overbae.services import training_execution  # Execution imports source admission.

        engine = training_execution.engine_program(manifest.get("runtime"), manifest["objective"])
        if context_graph.source_matches(value, engine["files"], engine["manifest"]):
            return None
    return "training_program:unresolved"


def packet_records(project, value):
    if not isinstance(value, dict):
        return
    if reference := experiment_source_reference(project, value):
        yield reference, value
    if {"id", "config", "report"} <= value.keys():
        yield f"training_preparation:{value['id']}", value
    if {"id", "purpose", "variants"} <= value.keys():
        yield f"training_experiment:{value['id']}", value
    if {"id", "specification", "bindings", "design_identity"} <= value.keys():
        yield f"training_plan:{value['id']}", value
    job = value.get("training_job")
    if isinstance(job, dict) and job.get("id"):
        yield f"training_run:{job['id']}", job
    campaign = value.get("campaign")
    if isinstance(campaign, dict) and {"id", "specification", "trials"} <= campaign.keys():
        yield f"training_campaign:{campaign['id']}", campaign
        for field, kind in (
            ("investigations", "training_investigation"),
            ("trials", "training_trial"),
        ):
            for item in campaign.get(field, []):
                if item.get("id"):
                    yield f"{kind}:{item['id']}", item
                    preparation = item.get("preparation")
                    if isinstance(preparation, dict) and preparation.get("id"):
                        yield f"training_preparation:{preparation['id']}", preparation
        latest = campaign.get("latest_decision")
        if isinstance(latest, dict) and latest.get("id"):
            yield f"training_campaign_decision:{latest['id']}", latest
        for diagnostic in campaign.get("diagnostics", []):
            if diagnostic.get("id"):
                yield (
                    f"training_campaign_decision:{diagnostic['id']}",
                    {"result": {"diagnostic": diagnostic}},
                )
        for intervention in campaign.get("engineering_outcome", {}).get("interventions", []):
            if intervention.get("control"):
                yield f"training_control:{intervention['control']}", intervention
    for comparison in value.get("comparisons") or []:
        if isinstance(comparison, dict):
            yield from packet_records(project, {"campaign": comparison})
    observation = value.get("observation", {})
    if isinstance(observation, dict):
        for container in (observation, observation.get("identities", {})):
            for diagnostic in container.get("diagnostics", []):
                if diagnostic.get("id"):
                    yield f"training_campaign_decision:{diagnostic['id']}", diagnostic
    for item in value.get("previous_decisions", []):
        if item.get("id"):
            yield f"training_campaign_decision:{item['id']}", item
        elif item.get("result") or item.get("error"):
            identifier = campaign.get("id") if isinstance(campaign, dict) else None
            try:
                identifier = UUID(str(identifier))
            except ValueError:
                identifier = None
            episode = (
                TrainingCampaignDecision.objects.filter(
                    campaign_id=identifier,
                    campaign__project=project,
                    revision=item.get("revision"),
                ).first()
                if identifier
                else None
            )
            yield f"training_campaign_decision:{episode.pk if episode else 'unresolved'}", item
    for item in value.get("executions", []):
        if item.get("execution"):
            yield f"training_execution:{item['execution']}", item
        for control in item.get("controls", []):
            if control.get("id"):
                yield f"training_control:{control['id']}", control
        for repair in item.get("repairs", []):
            yield f"training_agent_run:{repair.get('id', 'unresolved')}", repair
    for failure in value.get("failures", []):
        if failure.get("job"):
            yield f"training_run:{failure['job']}", failure


def packet_dependencies(project, value, *, seen=None):
    cells = set()
    for reference, facts in packet_records(project, value):
        if facts.get("access") != "sealed_data" and protected_paths(reference, facts):
            cells |= record_sources(project, reference, captured=facts, seen=seen)
    return cells


def project_packets(project, value, permitted_sources):
    for reference, facts in packet_records(project, value):
        if protected_paths(reference, facts) and not permitted_sources(
            record_sources(project, reference, captured=facts)
        ):
            projected = record_metadata(reference, facts)
            if (
                reference.startswith("training_campaign_decision:")
                and "id" not in facts
                and "diagnostic" in facts.get("result", {})
            ):
                target = facts["result"]["diagnostic"]
                metadata = {
                    **selected(target, {"id", "reference", "state"}),
                    **projected["result"]["diagnostic"],
                    "access": "sealed_data",
                }
                target.clear()
                target.update(metadata)
            else:
                facts.clear()
                facts.update(projected)
    return value


def capture_sources(project, packet, *, extra=()):
    return {
        "packet": context_graph.fingerprint(packet),
        "cells": sorted(packet_sources(project, packet) | set(extra)),
    }


def retain_model_sources(episode, project, packet, *, extra=()):
    values = {
        **episode.input,
        "disclosure_sources": capture_sources(project, packet, extra=extra),
    }
    claimed = (
        type(episode)
        .objects.filter(
            pk=episode.pk,
            lease=episode.lease,
            state="running",
            lease_expires_at__gt=timezone.now(),
        )
        .exclude(input__has_key="disclosure_sources")
        .update(input=values)
    )
    if claimed:
        episode.input = values
    return bool(claimed)


def require_program(job, program):
    # Research tools and source admission import the Training provider.
    from overbae.services import research_tools, training_sources

    sources = record_sources(job.project, f"training_program:{program.pk}")
    trial = (
        TrainingTrial.objects.select_related("campaign__research_assignment")
        .filter(job=job)
        .first()
    )
    parent = trial.campaign.research_assignment if trial else None
    if parent is not None:
        permitted = research_tools.sources_permitted(parent, sources)
    else:
        _, denied, _, _ = research_tools.project_source_boundary(job.project)
        permitted = not denied or not bool(sources & (denied | UNRESOLVED))
    if not permitted:
        raise training_sources.InputAccessChangedError()


def training_observation(value):
    campaign = value.get("campaign", value)
    # Runtime manifests must not hide checkpoint identities or invert score attribution.
    summary = {
        key: campaign[key]
        for key in (
            "id",
            "state",
            "result",
            "engineering_outcome",
            "final_evaluation_bound",
            "evaluation",
            "allowance",
            "selected_trial",
            "deadline",
        )
        if key in campaign
    } | {
        "trials": [
            {
                key: trial[key]
                for key in (
                    "id",
                    "job",
                    "status",
                    "error",
                    "preparation",
                    "development",
                    "selection",
                    "cost",
                )
                if key in trial
            }
            for trial in campaign["trials"]
        ],
    }
    if "campaign" in value:
        return {
            "campaign": summary,
            "executions": [
                {
                    key: item
                    for key, item in execution.items()
                    if key not in {"files", "qualification"}
                }
                for execution in value.get("executions", [])
            ],
        } | {
            key: value[key]
            for key in (
                "failures",
                "previous_decisions",
                "final_qualification",
                "evidence_references",
            )
            if key in value
        }
    return summary
