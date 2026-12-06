"""Which data a training record could disclose, and its projection for an agent that may not
read that data. Research evidence asks this module about training plans, experiments,
preparations, campaigns, campaign runs and training runs."""

import hashlib
import json
from copy import deepcopy
from uuid import UUID

from overbae.models import (
    FinetuningJob,
    ResearchAction,
    TrainingCampaign,
    TrainingExperiment,
    TrainingPlan,
    TrainingPreparation,
    TrainingTrial,
)
from overbae.services import context_graph, research_notes

FIELDS = {
    "training_plan": ("name", "specification"),
    "training_experiment": ("name", "purpose", "variants"),
    "training_preparation": ("report", "error"),
    "training_campaign": ("summary",),
    "training_trial": ("reason",),
    "training_run": ("name", "use_case", "error"),
}
UNRESOLVED = {"unresolved_evidence"}
ERROR = "Details of held-out source rows are unavailable."
MODELS = {
    "training_plan": (TrainingPlan, "project"),
    "training_experiment": (TrainingExperiment, "project"),
    "training_preparation": (TrainingPreparation, "cell__dataset__project"),
    "training_campaign": (TrainingCampaign, "project"),
    "training_trial": (TrainingTrial, "campaign__project"),
    "training_run": (FinetuningJob, "project"),
}
RESEARCH = "research:"


def selected(value, keys):
    return (
        {key: child for key, child in value.items() if key in keys}
        if isinstance(value, dict)
        else {}
    )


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
        elif kind == "training_experiment" and field == "variants":
            result[field] = [
                selected(variant, {"base_model", "cell", "development_cell", "hyperparameters"})
                for variant in value
            ]
        elif field == "specification":
            result[field] = {
                key: child
                for key, child in value.items()
                if key
                not in {"task", "name", "description", "hypothesis", "rationale", "implementation"}
            }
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


def action_sources(project, identifier):
    try:
        identifier = UUID(str(identifier))
    except (ValueError, TypeError):
        return UNRESOLVED
    action = (
        ResearchAction.objects.filter(pk=identifier, agent__assignment__project=project)
        .select_related("agent__assignment")
        .first()
    )
    if action is None:
        return UNRESOLVED
    authored = research_notes.retained_sources(action, "authoring_sources")
    workspace = research_notes.retained_sources(action, "workspace_inputs")
    return (authored | (workspace or set())) if authored is not None else UNRESOLVED


def research_action(request_key):
    """The research action a request key names: ``research:{action}`` from an agent tool, or
    ``research:{assignment}:{action}`` from a research training campaign."""
    if not request_key or not request_key.startswith(RESEARCH):
        return None
    return request_key.removeprefix(RESEARCH).rpartition(":")[2]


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
            if value not in (None, "", {}, []) and context_graph.fingerprint(
                value
            ) != context_graph.fingerprint(getattr(obj, field)):
                return UNRESOLVED
    if kind == "training_preparation":
        signature = hashlib.sha256(json.dumps(obj.config, sort_keys=True).encode()).hexdigest()
        if signature != obj.signature or str(obj.cell_id) != obj.config.get("cell"):
            return UNRESOLVED
        return {obj.config[key] for key in ("cell", "validation_cell") if obj.config.get(key)}
    if kind == "training_trial":
        return record_sources(project, f"training_campaign:{obj.campaign_id}", seen=seen)
    if kind == "training_run":
        trial = TrainingTrial.objects.filter(job=obj).first()
        if trial:
            return record_sources(project, f"training_trial:{trial.pk}", seen=seen)
        if obj.group_id:
            return record_sources(project, f"training_experiment:{obj.group_id}", seen=seen)
        action = research_action(obj.request_key)
        return action_sources(project, action) if action else set()
    # Campaigns, experiments and plans a person started are their configuration; one an
    # agent started carries its research action in the request key.
    action = research_action(obj.request_key)
    return action_sources(project, action) if action else set()


def identity_sources(project, value, *, seen=None):
    identity = value.get("node", value)
    reference = identity.get("reference", "") if isinstance(identity, dict) else ""
    kind = reference.partition(":")[0]
    if kind not in {"training_run", "training_experiment", "training_plan"}:
        return set()
    if identity.get("label") in {None, kind, f"{kind} {reference.partition(':')[2]}"}:
        return set()
    return record_sources(project, reference, seen=seen)


def packet_records(project, value):
    if not isinstance(value, dict):
        return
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
    if isinstance(campaign, dict) and {"id", "max_trials", "trials"} <= campaign.keys():
        yield f"training_campaign:{campaign['id']}", campaign
        for trial in campaign["trials"]:
            if trial.get("job"):
                yield f"training_run:{trial['job']}", trial
    for run in value.get("runs", []):
        if isinstance(run, dict) and run.get("job"):
            yield f"training_run:{run['job']}", run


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
            facts.clear()
            facts.update(projected)
    return value
