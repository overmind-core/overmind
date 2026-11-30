import hashlib
import json
import re
from copy import deepcopy
from uuid import UUID

from django.db.models import Q

from overbae.migration_support import preparation_receipts

TERMINAL = {"completed", "unmet", "blocked", "cancelled", "exhausted"}
FAMILIES = {"read", "author", "prepare", "train", "evaluate", "serve", "qualify"}
CONTROLS = {
    "checkpoint",
    "evaluate",
    "finish",
    "cancel",
    "set_learning_rate",
    "set_clip_norm",
    "rollback",
}


def script_pending(receipt):
    return (
        bool(receipt.get("submission_started_at"))
        and receipt.get("submission_rejected") is not True
        and receipt.get("exit_code") is None
    )


def unknown_script_pending(row):
    return script_pending(row.receipt) or (
        row.state == "unknown"
        and row.receipt.get("exit_code") is None
        and row.receipt.get("submission_rejected") is not True
    )


def workshop_chat_sources(table, row, issues):
    attached = []
    for event in (
        table("WorkshopChatEvent")
        .filter(task_id=row.pk, key__startswith="user:", message__role="user")
        .order_by("pk")
    ):
        cells = event.message.get("cells", [])
        if not isinstance(cells, list):
            issues.append(
                {
                    "entity": str(row.pk),
                    "reason": "invalid_workshop_chat_source",
                    "event": str(event.pk),
                }
            )
            continue
        for item in cells:
            try:
                identifier, dataset = str(UUID(item["id"])), str(UUID(item["dataset"]))
                pin = item["fingerprint"]
                valid = (
                    isinstance(pin, str)
                    and bool(pin)
                    and table("Cell")
                    .filter(
                        pk=identifier,
                        dataset_id=dataset,
                        dataset__project_id=row.project_id,
                        fingerprint=pin,
                        state="ok",
                    )
                    .exists()
                )
            except (KeyError, TypeError, ValueError, AttributeError):
                valid = False
            if not valid:
                issues.append(
                    {
                        "entity": str(row.pk),
                        "reason": "invalid_workshop_chat_source",
                        "event": str(event.pk),
                    }
                )
                continue
            attached.append({"cell": identifier, "fingerprint": pin})
    return attached


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str, allow_nan=False)


def fingerprint(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def normalize(value):
    value = deepcopy(value)
    if (
        set(value) - {"authority", "families", "experiment", "sources", "constraints"}
        or not isinstance(value.get("constraints", {}), dict)
        or not isinstance(value.get("families"), list)
        or len(value["families"]) != len(set(value["families"]))
    ):
        raise ValueError("Invalid retained execution mandate shape")
    if (
        value.get("authority") not in {"act", "observe"}
        or not value.get("families")
        or not set(value["families"]) <= FAMILIES
        or value["authority"] == "observe"
        and set(value["families"]) - {"read", "author"}
    ):
        raise ValueError("Invalid retained execution mandate")
    if value.get("experiment"):
        UUID(value["experiment"])
    if len({(source["kind"], source["id"]) for source in value.get("sources", [])}) != len(
        value.get("sources", [])
    ):
        raise ValueError("Retained source grants must be distinct")
    for source in value.get("sources", []):
        UUID(source["id"])
        if (
            set(source) - {"kind", "id", "fingerprint", "descendants"}
            or type(source.get("descendants", False)) is not bool
            or source.get("fingerprint") is not None
            and not re.fullmatch(r"[a-f0-9]{64}", source["fingerprint"])
        ):
            raise ValueError("Invalid retained source identity")
        if source["kind"] not in {
            "cell",
            "artifact",
            "campaign",
            "dataset",
            "capability",
            "asset",
            "run",
            "connector",
        }:
            raise ValueError("Invalid retained source grant")
    if any(
        source["kind"] == "connector" and not source.get("fingerprint")
        for source in value.get("sources", [])
    ):
        raise ValueError("Connector source grants require a retained configuration pin")
    value["families"] = sorted(value["families"])
    value["sources"] = sorted(value.get("sources", []), key=lambda item: (item["kind"], item["id"]))
    value.setdefault("experiment", None)
    value.setdefault("constraints", {})
    for source in value["sources"]:
        source.setdefault("fingerprint", None)
        source.setdefault("descendants", False)
    return value


def preserves(parent, child):
    for key, value in parent.items():
        if key not in child:
            return False
        if isinstance(value, dict):
            if not isinstance(child[key], dict) or not preserves(value, child[key]):
                return False
        elif isinstance(value, list):
            if not isinstance(child[key], list) or not all(item in value for item in child[key]):
                return False
        elif child[key] != value:
            return False
    return True


def scope_preserved(table, parent, child, project, *, sources_admitted=False):
    if parent.get("experiment") and child.get("experiment") != parent["experiment"]:
        return False
    if not preserves(parent.get("constraints", {}), child.get("constraints", {})):
        return False
    if sources_admitted:
        return True

    def cell_allowed(identifier, pin, descendant=False, visited=None):
        visited = set() if visited is None else visited
        if identifier in visited or len(visited) > 2000:
            return False
        visited = visited | {identifier}
        cell = (
            table("Cell")
            .filter(pk=identifier, dataset__project_id=project, fingerprint=pin)
            .first()
        )
        if cell is None:
            return False
        for grant in parent["sources"]:
            if descendant and not grant["descendants"]:
                continue
            same = (
                grant["kind"] == "cell"
                and grant["id"] == identifier
                or grant["kind"] == "dataset"
                and grant["id"] == str(cell.dataset_id)
            )
            if same and grant["fingerprint"] in {None, pin}:
                return True
        inputs = []
        for member in (
            table("DataPartitionMember")
            .filter(cell_id=identifier, plan__project_id=project, plan__state="completed")
            .select_related("plan__source_cell")
        ):
            if member.plan.source_fingerprint == member.plan.source_cell.fingerprint:
                inputs.append((str(member.plan.source_cell_id), member.plan.source_fingerprint))
        for derivation in (
            table("DataExploration")
            .filter(
                project_id=project,
                output_dataset_id=cell.dataset_id,
                state="completed",
                kind="derive",
                report__output__id=identifier,
                report__output__fingerprint=pin,
            )
            .select_related("source_cell")
        ):
            if derivation.source_fingerprint == derivation.source_cell.fingerprint:
                inputs.append((str(derivation.source_cell_id), derivation.source_fingerprint))
        if cell.review.get("kind") == "attachment" and cell.input_fingerprint:
            parent_cell = (
                table("Cell")
                .filter(
                    dataset_id=cell.dataset_id,
                    position__lt=cell.position,
                    state="ok",
                    fingerprint=cell.input_fingerprint,
                )
                .order_by("-position")
                .first()
            )
            if parent_cell:
                inputs.append((str(parent_cell.pk), cell.input_fingerprint))
        for run in table("DatasetPipelineRun").filter(
            dataset__project_id=project, state="completed", mode="publish"
        ):
            for step in run.result.get("steps", []):
                if step.get("output_cell") == identifier and step.get("output_fingerprint") == pin:
                    inputs.extend(
                        (str(item["cell"]), item["fingerprint"]) for item in step.get("inputs", [])
                    )
        return bool(inputs) and all(
            cell_allowed(key, identity, True, visited) for key, identity in inputs
        )

    for source in child["sources"]:
        matching = next(
            (
                item
                for item in parent["sources"]
                if (item["kind"], item["id"]) == (source["kind"], source["id"])
            ),
            None,
        )
        if matching:
            if (
                matching["fingerprint"]
                and matching["fingerprint"] != source["fingerprint"]
                or source["descendants"]
                and not matching["descendants"]
            ):
                return False
        elif source["kind"] != "cell" or not cell_allowed(
            source["id"], source["fingerprint"], source["descendants"]
        ):
            return False
    return True


def imports_traces(document):
    for node in document.get("nodes", []):
        operation = node.get("operation") or {}
        if (
            operation.get("tool") == "platform"
            and operation.get("arguments", {}).get("name") == "import_traces"
        ):
            return True
        nested = node.get("config", {}).get("_definition")
        if node.get("kind") in {"subflow", "map", "iterate"} and nested and imports_traces(nested):
            return True
    return False


def retained_mandate(row, issues):
    try:
        mandate = normalize(row.execution_mandate)
    except (AttributeError, KeyError, TypeError, ValueError):
        issues.append({"entity": str(row.pk), "reason": "invalid_retained_execution_mandate"})
        return None
    if fingerprint(mandate) != row.mandate_fingerprint:
        issues.append({"entity": str(row.pk), "reason": "invalid_retained_mandate_fingerprint"})
        return None
    return mandate


def classify(apps, alias):
    def table(name):
        return apps.get_model("overbae", name).objects.using(alias)

    changes, issues = [], []
    assignments = {str(row.pk): row for row in table("ResearchAssignment").all()}
    actions = {
        str(row.pk): row
        for row in table("ResearchAction")
        .filter(tool__in=["training", "workshop", "experiment", "adaptive_research"])
        .select_related("agent")
        .only(
            "id",
            "agent__assignment_id",
            "agent__parent_id",
            "tool",
            "arguments",
            "result",
            "experiment_revision_id",
            "experiment_node",
        )
    }
    campaigns = list(table("TrainingCampaign").all())
    revisions = {
        str(row.pk): str(row.experiment_id) for row in table("ResearchExperimentRevision").all()
    }
    executions = {
        str(row.assignment_id): row
        for row in table("ExperimentExecution").select_related("revision")
    }
    snapshots = {
        str(row.pk): row.manifest
        for row in table("ContextSnapshot")
        .filter(pk__in=[row.context_id for row in assignments.values()])
        .only("pk", "manifest")
    }
    nodes = {str(row.pk): row for row in table("ExperimentNodeExecution").all()}
    roots = {}
    for agent in table("ResearchAgent").filter(parent_id=None):
        roots.setdefault(str(agent.assignment_id), []).append(agent.pk)
    experiments, parents = {}, {}
    for key, row in assignments.items():
        task = row.specification.get("task", {})
        experiments[key] = revisions.get(str(row.experiment_revision_id))
        parent = task.get("controller_assignment") or task.get("flow_run")
        if not parent:
            continue
        parent = str(parent)
        action = actions.get(str(task.get("controller_action")))
        if task.get("flow_run"):
            node = nodes.get(row.request_key.removeprefix("flow-research:"))
            action = actions.get(str(node.action_id)) if node else None
            valid = bool(
                node
                and str(node.execution_id) == parent
                and node.node == task.get("node")
                and action
                and action.tool == "adaptive_research"
                and action.result.get("assignment") == key
            )
        else:
            valid = bool(action and str(action.agent.assignment_id) == parent)
        if getattr(row, "execution_mandate", None):
            if (
                task.get("controller_assignment")
                and task.get("flow_run")
                or task.get("controller_action")
                and not task.get("controller_assignment")
            ):
                valid = False
            elif task.get("flow_run"):
                valid = bool(valid and str(action.agent.assignment_id) == parent)
            else:
                execution = executions.get(key)
                valid = bool(
                    valid
                    and action.tool == "experiment"
                    and action.agent.parent_id is None
                    and action.arguments.get("operation") in {"run", "define"}
                    and (
                        action.arguments.get("operation") != "define" or action.arguments.get("run")
                    )
                    and execution
                    and task.get("experiment") == str(execution.revision.experiment_id)
                    and task.get("revision") == execution.revision.number
                )
        if (
            parent not in assignments
            or assignments[parent].project_id != row.project_id
            or not valid
        ):
            issues.append({"entity": key, "reason": "invalid_controller_lineage"})
        else:
            parents[key] = parent
    for _ in assignments:
        changed = False
        for key, parent in parents.items():
            if not experiments[key] and experiments.get(parent):
                experiments[key], changed = experiments[parent], True
        if not changed:
            break

    def source_grants(row):
        manifest = snapshots.get(str(row.context_id), {})
        pinned = {
            str(node.get("reference")): node.get("facts", {}) for node in manifest.get("nodes", [])
        }
        sources = []
        for root in dict.fromkeys(row.specification.get("context_roots", [])):
            kind, _, identifier = root.partition(":")
            kind = "artifact" if kind == "research_artifact" else kind
            if kind not in {"cell", "artifact", "campaign", "dataset", "capability"}:
                continue
            facts = pinned.get(root, {})
            pin = (
                facts.get("fingerprint")
                if kind == "cell"
                else facts.get("sha256")
                if kind == "artifact"
                else None
            )
            if kind == "artifact" and not pin:
                pin = (
                    table("ResearchArtifact")
                    .filter(pk=identifier, assignment__project_id=row.project_id)
                    .values_list("sha256", flat=True)
                    .first()
                )
            sources.append(
                {"kind": kind, "id": identifier, "fingerprint": pin, "descendants": True}
            )
        return sources

    mandates, retained = {}, set()
    for key, row in assignments.items():
        if getattr(row, "execution_mandate", None):
            mandate = retained_mandate(row, issues)
            if mandate:
                retained.add(key)
            mandates[key] = mandate or {
                "authority": "observe",
                "families": ["read", "author"],
                "experiment": None,
                "sources": [],
                "constraints": {},
            }
            continue
        base = {
            "authority": "observe",
            "families": ["read", "author"],
            "experiment": experiments[key],
            "sources": source_grants(row),
            "constraints": row.specification.get("constraints", {}),
        }
        if row.state in TERMINAL:
            base["constraints"] = {**base["constraints"], "historical_no_resume": True}
        else:
            if key in executions and imports_traces(executions[key].document):
                issues.append({"entity": key, "reason": "active_import_source_authority_required"})
            mappings = list(
                table("ResearchEvent")
                .filter(assignment=row, kind="authority_preflight")
                .values_list("payload", flat=True)
            )
            if mappings:
                mapping = mappings[-1]
                payload = {
                    name: mapping.get(name)
                    for name in ("entity", "expected_fingerprint", "mandate", "operator")
                }
                valid = (
                    mapping.get("entity") == key
                    and mapping.get("expected_fingerprint") == row.fingerprint
                    and mapping.get("mapping_fingerprint") == fingerprint(payload)
                )
                valid &= (
                    table("ProjectMembership")
                    .filter(
                        project_id=row.project_id,
                        user_id=mapping.get("operator"),
                        user__is_active=True,
                    )
                    .exists()
                )
                valid &= all(item == mapping for item in mappings)
                if not valid:
                    issues.append(
                        {"entity": key, "reason": "stale_or_conflicting_preflight_mapping"}
                    )
                else:
                    mapped = normalize(mapping["mandate"])
                    if mapped.get("experiment") != experiments[key] or not scope_preserved(
                        table, base, mapped, row.project_id
                    ):
                        issues.append({"entity": key, "reason": "mapping_changes_retained_scope"})
                    base = mapped
            elif key in executions:
                families = {"read", "author"}
                adaptive = False

                def walk(value, families=families):
                    nonlocal adaptive
                    if isinstance(value, dict):
                        for node in value.get("nodes", []):
                            kind = node.get("kind")
                            adaptive |= kind == "research"
                            family = {
                                "train": "train",
                                "evaluate": "evaluate",
                                "predict": "evaluate",
                                "qualify": "qualify",
                                "inference": "serve",
                                "publish": "serve",
                                "verify_deployment": "serve",
                                "performance": "serve",
                                "split": "prepare",
                                "transform": "prepare",
                                "component": "prepare",
                                "ingest": "prepare",
                                "trace_dataset": "prepare",
                            }.get(kind)
                            if family:
                                families.add(family)
                        for child in value.values():
                            walk(child)
                    elif isinstance(value, list):
                        for child in value:
                            walk(child)

                walk(executions[key].document)
                if adaptive:
                    issues.append({"entity": key, "reason": "active_adaptive_mapping_required"})
                else:
                    base.update(authority="act", families=sorted(families))
            else:
                admitted = [
                    campaign
                    for campaign in campaigns
                    if str(campaign.research_assignment_id) == key
                ]
                proven = (
                    bool(admitted)
                    and len(roots.get(key, [])) == 1
                    and all(
                        campaign.request_key.startswith("research:")
                        and (action := actions.get(campaign.request_key.removeprefix("research:")))
                        and str(action.agent.assignment_id) == key
                        and action.tool == "training"
                        and action.arguments.get("operation") == "create"
                        and action.result.get("campaign") in {str(campaign.pk), None}
                        and campaign.project_id == row.project_id
                        for campaign in admitted
                    )
                )
                if proven:
                    base.update(authority="act", families=["read", "author", "train", "evaluate"])
                    if any(
                        campaign.final_cell_id or campaign.evaluation_id for campaign in admitted
                    ):
                        base["families"].append("qualify")
                    base["constraints"] = {**base["constraints"], "campaigns_only": True}
                    base["sources"] = [
                        *base["sources"],
                        *(
                            {
                                "kind": "campaign",
                                "id": str(campaign.pk),
                                "fingerprint": campaign.fingerprint,
                                "descendants": False,
                            }
                            for campaign in admitted
                        ),
                    ]
                else:
                    issues.append({"entity": key, "reason": "active_assignment_mapping_required"})
        base = normalize(base)
        if row.state not in TERMINAL and any(
            item["kind"] == "cell" and not item["fingerprint"] for item in base["sources"]
        ):
            issues.append({"entity": key, "reason": "missing_retained_source_pin"})
        mandates[key] = base
        changes.append(
            (
                "ResearchAssignment",
                row.pk,
                {"execution_mandate": base, "mandate_fingerprint": fingerprint(base)},
            )
        )
    for key, parent in parents.items():
        child, inherited = mandates[key], mandates[parent]
        if (
            child["authority"] == "act"
            and inherited["authority"] != "act"
            or not set(child["families"]) <= set(inherited["families"])
            or not scope_preserved(
                table,
                inherited,
                child,
                assignments[key].project_id,
                sources_admitted=key in retained and parent in retained,
            )
        ) and assignments[key].state not in TERMINAL:
            issues.append({"entity": key, "reason": "mapping_broadens_parent_authority"})

    for row in campaigns:
        action = (
            actions.get(row.request_key.removeprefix("research:"))
            if row.request_key.startswith("research:")
            else None
        )
        valid_action = bool(
            action
            and action.tool == "training"
            and action.arguments.get("operation") == "create"
            and action.agent.assignment_id == row.research_assignment_id
            and assignments[str(action.agent.assignment_id)].project_id == row.project_id
        )
        if (
            row.request_key.startswith("research:")
            and row.research_assignment_id
            and not valid_action
        ):
            issues.append({"entity": str(row.pk), "reason": "invalid_campaign_admission"})
        flow = bool(
            valid_action
            and action.experiment_revision_id
            and action.experiment_node
            and any(node.action_id == action.pk for node in nodes.values())
        )
        owner, agent = "planner", None
        if row.research_assignment_id and not flow:
            found = roots.get(str(row.research_assignment_id), [])
            if len(found) != 1:
                issues.append(
                    {
                        "entity": str(row.pk),
                        "reason": "direct_campaign_requires_unique_root",
                        "roots": len(found),
                    }
                )
            else:
                owner, agent = "research", found[0]
        specification = deepcopy(row.specification)
        if "supervision" not in specification:
            controls, authority = [], "observe" if flow else "act"
            active_search = not flow and row.state == "running"
            if active_search:
                manifests = list(
                    table("TrainingExecution")
                    .filter(job__trial__campaign=row)
                    .values_list("program__manifest", flat=True)
                )
                for program in manifests:
                    manifest = program or {}
                    if manifest.get("runtime") == row.runtime:
                        controls.extend(
                            "cancel" if item == "stop" else item
                            for item in manifest.get("controls", [])
                        )
                mapping = getattr(row, "authority_preflight", {})
                if mapping:
                    payload = {
                        name: mapping.get(name)
                        for name in ("entity", "expected_fingerprint", "mandate", "operator")
                    }
                    if (
                        mapping.get("entity") != str(row.pk)
                        or mapping.get("expected_fingerprint") != row.fingerprint
                        or mapping.get("mapping_fingerprint") != fingerprint(payload)
                        or not table("ProjectMembership")
                        .filter(
                            project_id=row.project_id,
                            user_id=mapping.get("operator"),
                            user__is_active=True,
                        )
                        .exists()
                    ):
                        issues.append({"entity": str(row.pk), "reason": "invalid_campaign_mapping"})
                    else:
                        mapped = normalize(mapping["mandate"])
                        requested = mapped.get("constraints", {}).get("training_controls", [])
                        if (
                            not isinstance(requested, list)
                            or any(item not in CONTROLS for item in requested)
                            or len(requested) != len(set(requested))
                        ):
                            issues.append(
                                {"entity": str(row.pk), "reason": "invalid_campaign_controls"}
                            )
                        elif controls and not set(requested) <= set(controls):
                            issues.append(
                                {
                                    "entity": str(row.pk),
                                    "reason": "campaign_mapping_broadens_runtime_controls",
                                }
                            )
                        else:
                            controls = requested
                            authority = mapped["authority"]
                fixed = specification.get("fixed_recipe", {}).get("hyperparameters", {})
                if "learning_rate" in fixed or "head_learning_rate" in fixed:
                    controls = [item for item in controls if item != "set_learning_rate"]
                if "max_grad_norm" in fixed:
                    controls = [item for item in controls if item != "set_clip_norm"]
                if not controls and not mapping:
                    issues.append(
                        {
                            "entity": str(row.pk),
                            "reason": "active_campaign_controls_mapping_required",
                        }
                    )
            specification["supervision"] = {
                "scope": "trial" if flow else "search",
                "authority": authority,
                "controls": sorted(set(controls)),
            }
        changes.append(
            (
                "TrainingCampaign",
                row.pk,
                {
                    "decision_owner": owner,
                    "decision_agent_id": agent,
                    "specification": specification,
                },
            )
        )

    for row in table("WorkshopTask").all():
        if getattr(row, "execution_mandate", None):
            mandate = retained_mandate(row, issues)
            parent_id = str(row.parent_assignment_id) if row.parent_assignment_id else None
            parent = assignments.get(parent_id)
            if parent_id and (
                parent is None
                or parent.project_id != row.project_id
                or parent.created_by_id != row.created_by_id
            ):
                issues.append({"entity": str(row.pk), "reason": "invalid_workshop_delegation"})
            if row.request_key.startswith("research:"):
                action = actions.get(row.request_key.removeprefix("research:"))
                if not (
                    parent
                    and action
                    and str(action.agent.assignment_id) == parent_id
                    and action.tool == "workshop"
                    and action.arguments.get("operation") == "prepare"
                ):
                    issues.append({"entity": str(row.pk), "reason": "invalid_workshop_delegation"})
            if parent and mandate:
                inherited = mandates[parent_id]
                if (
                    mandate["authority"] == "act"
                    and inherited["authority"] != "act"
                    or not set(mandate["families"]) <= set(inherited["families"])
                    or not scope_preserved(
                        table,
                        inherited,
                        mandate,
                        row.project_id,
                        sources_admitted=parent_id in retained,
                    )
                ):
                    issues.append(
                        {"entity": str(row.pk), "reason": "workshop_broadens_parent_sources"}
                    )
            continue
        action = (
            actions.get(row.request_key.removeprefix("research:"))
            if row.request_key.startswith("research:")
            else None
        )
        parent = None
        if row.request_key.startswith("research:"):
            if (
                not action
                or action.tool != "workshop"
                or action.arguments.get("operation") != "prepare"
                or assignments[str(action.agent.assignment_id)].project_id != row.project_id
            ):
                issues.append({"entity": str(row.pk), "reason": "invalid_workshop_delegation"})
            else:
                parent = str(action.agent.assignment_id)
        initial = (
            table("WorkshopAction")
            .filter(task_id=row.pk, sequence=0)
            .values_list("receipt", flat=True)
            .first()
            or {}
        )
        working = initial.get("input") or initial.get("source_cell") or {}
        if isinstance(working, str):
            pin = initial.get("source_fingerprint") or initial.get("fingerprint")
            working = {"cell": working, "fingerprint": pin}
        if row.state not in {"completed", "cancelled", "failed"} and not (
            working.get("cell")
            and working.get("fingerprint")
            and table("Cell")
            .filter(
                pk=working["cell"],
                fingerprint=working["fingerprint"],
                dataset__project_id=row.project_id,
            )
            .exists()
        ):
            issues.append({"entity": str(row.pk), "reason": "missing_workshop_working_source"})
        attached = workshop_chat_sources(table, row, issues)
        inputs = [working, *row.context_sources, *attached]
        sources = []
        for item in inputs:
            if isinstance(item, dict) and item.get("cell") and item.get("fingerprint"):
                sources.append(
                    {
                        "kind": "cell",
                        "id": str(item["cell"]),
                        "fingerprint": item["fingerprint"],
                        "descendants": True,
                    }
                )
        if not sources and row.state not in {"completed", "cancelled", "failed"}:
            issues.append({"entity": str(row.pk), "reason": "missing_workshop_admission_sources"})
        unique_sources = {}
        for source in sources:
            previous = unique_sources.get(source["id"])
            if previous and previous["fingerprint"] != source["fingerprint"]:
                issues.append(
                    {
                        "entity": str(row.pk),
                        "reason": "conflicting_workshop_source_fingerprints",
                        "cell": source["id"],
                    }
                )
            unique_sources[source["id"]] = source
        parent_mandate = mandates.get(parent)
        mandate = normalize(
            {
                "authority": parent_mandate["authority"] if parent_mandate else "act",
                "families": sorted(set(parent_mandate["families"]) & {"read", "author", "prepare"})
                if parent_mandate
                else ["read", "author", "prepare"],
                "experiment": parent_mandate["experiment"] if parent_mandate else None,
                "sources": list(unique_sources.values()),
                "constraints": parent_mandate["constraints"] if parent_mandate else {},
            }
        )
        if (
            parent_mandate
            and row.state not in {"completed", "cancelled", "failed"}
            and not scope_preserved(table, parent_mandate, mandate, row.project_id)
        ):
            issues.append({"entity": str(row.pk), "reason": "workshop_broadens_parent_sources"})
        changes.append(
            (
                "WorkshopTask",
                row.pk,
                {
                    "parent_assignment_id": parent,
                    "execution_mandate": mandate,
                    "mandate_fingerprint": fingerprint(mandate),
                },
            )
        )

    locked = {}
    for row in (
        table("NativeEvaluationPlan")
        .exclude(config__contains={"purpose": "development"})
        .order_by("created_at", "pk")
    ):
        assignment_id = str(row.config.get("research", {}).get("assignment") or "")
        if not assignment_id:
            campaign = next(
                (
                    item
                    for item in campaigns
                    if item.evaluation_id == row.pk
                    or any(
                        str(prior.get("id")) == str(row.pk)
                        for prior in item.result.get("previous_evaluations", [])
                    )
                ),
                None,
            )
            assignment_id = str(campaign.research_assignment_id) if campaign else ""
        experiment = experiments.get(assignment_id)
        if not experiment:
            continue
        suite = row.config.get("suites", {}).get("final", {})
        record = locked.setdefault(
            experiment,
            {
                "run": assignment_id,
                "candidates": row.config.get("participants", []),
                "eligible": None,
                "sealed": [suite] if suite else [],
                "protocol": {
                    name: row.config.get(name)
                    for name in (
                        "runtime",
                        "generation",
                        "inference",
                        "baseline",
                        "bootstrap_samples",
                        "seed",
                    )
                },
                "at": row.created_at.isoformat(),
                "historical_receipts": [],
            },
        )
        record["historical_receipts"].append(str(row.pk))
    for key, row in assignments.items():
        if (
            row.result.get("selection_locked")
            and experiments[key] not in locked
            and experiments[key]
        ):
            locked[experiments[key]] = {
                "run": key,
                "candidates": row.result.get("selected_trials"),
                "eligible": None,
                "sealed": [],
                "protocol": None,
                "at": str(row.result["selection_locked"]),
                "historical_receipts": [],
            }
    for experiment, record in locked.items():
        lineage = [key for key, value in experiments.items() if value == experiment]
        candidates, sealed, protocols = [], {}, []
        for campaign in sorted(
            (
                item
                for item in campaigns
                if str(item.research_assignment_id) in lineage
                and item.selected_trial_id
                and item.final_cell_id
            ),
            key=lambda item: str(item.pk),
        ):
            trial = table("TrainingTrial").select_related("job").get(pk=campaign.selected_trial_id)
            checkpoint = (
                table("TrainingCheckpoint")
                .filter(
                    job_id=trial.job_id,
                    key=trial.job.result.get("checkpoint_selection"),
                    state="available",
                    verification__reload_verified=True,
                )
                .first()
            )
            if checkpoint is None:
                if assignments[str(campaign.research_assignment_id)].state not in TERMINAL:
                    issues.append(
                        {
                            "entity": str(campaign.pk),
                            "reason": "qualification_missing_retained_checkpoint",
                        }
                    )
                continue
            cell = table("Cell").get(pk=campaign.final_cell_id)
            candidates.append(
                {
                    "campaign": str(campaign.pk),
                    "trial": str(trial.pk),
                    "checkpoint": checkpoint.identity,
                }
            )
            sealed[str(cell.pk)] = {"cell": str(cell.pk), "fingerprint": cell.fingerprint}
            evaluated = table("NativeEvaluationPlan").filter(pk=campaign.evaluation_id).first()
            names = ("generation", "baseline", "inference", "bootstrap_samples", "seed", "runtime")
            if evaluated and all(
                name in evaluated.config for name in names if name != "generation"
            ):
                protocol = {name: evaluated.config.get(name) for name in names}
            else:
                protocol = {"historical_protocol_unavailable": True}
                if assignments[str(campaign.research_assignment_id)].state not in TERMINAL:
                    issues.append(
                        {
                            "entity": str(campaign.pk),
                            "reason": "qualification_protocol_mapping_required",
                        }
                    )
            protocols.append({"campaign": str(campaign.pk), "protocol": protocol})
        record["qualifications"] = (
            {
                "campaigns": {
                    "candidates": candidates,
                    "sealed": [sealed[key] for key in sorted(sealed)],
                    "protocol": protocols,
                    "development": [],
                }
            }
            if candidates
            else {}
        )
        controllers, controller_actions = {record["run"]}, set()
        for receipt in (
            table("ExperimentNodeExecution")
            .filter(execution_id__in=lineage, state__in=["pending", "running", "waiting"])
            .select_related("scope", "action")
        ):
            node = next(
                item for item in receipt.scope.document["nodes"] if item["id"] == receipt.node
            )
            operation = node.get("operation") or {}
            if (
                operation.get("tool") == "benchmark"
                and operation.get("arguments", {}).get("phase") == "final"
                and not (
                    receipt.action_id
                    and table("NativeEvaluationPlan")
                    .filter(request_key=f"research:{receipt.action_id}")
                    .exists()
                )
            ):
                issues.append(
                    {
                        "entity": experiment,
                        "reason": "settle_pending_final_manifest_before_cutover",
                        "node": str(receipt.pk),
                    }
                )
        current = record["run"]
        while current in parents and parents[current] not in controllers:
            task = assignments[current].specification.get("task", {})
            if task.get("controller_action"):
                controller_actions.add(task["controller_action"])
            else:
                receipt = nodes.get(assignments[current].request_key.removeprefix("flow-research:"))
                if receipt and receipt.action_id:
                    controller_actions.add(str(receipt.action_id))
            current = parents[current]
            controllers.add(current)
        active = (
            table("TrainingTrial")
            .filter(campaign__research_assignment_id__in=lineage)
            .exclude(job__status__in=["succeeded", "failed", "cancelled"])
        )
        if active.exists():
            issues.append(
                {
                    "entity": experiment,
                    "reason": "qualification_overlaps_unsettled_training",
                    "jobs": [str(item) for item in active.values_list("job_id", flat=True)],
                }
            )
        if (
            table("ResearchAssignment")
            .filter(pk__in=lineage)
            .exclude(state__in=TERMINAL)
            .exclude(pk__in=controllers)
            .exists()
        ):
            issues.append(
                {"entity": experiment, "reason": "qualification_overlaps_active_assignment"}
            )
        owned_campaigns = table("TrainingCampaign").filter(research_assignment_id__in=lineage)
        publications = (
            table("TrainingExecution")
            .filter(
                job__trial__campaign__in=owned_campaigns,
                submission__has_key="publication",
                submission__publication__exit_confirmed_at__isnull=True,
            )
            .exclude(submission__has_key="published_artifact")
        )
        if publications.exists():
            issues.append(
                {
                    "entity": experiment,
                    "reason": "qualification_overlaps_training_publication",
                    "executions": [
                        str(value) for value in publications.values_list("pk", flat=True)
                    ],
                }
            )
        preparations = (
            table("TrainingPreparation")
            .filter(training_jobs__trial__campaign__in=owned_campaigns)
            .distinct()
        )
        unresolved_preparations = [
            str(prep.pk) for prep in preparations if preparation_receipts.pending(prep)
        ]
        if unresolved_preparations:
            issues.append(
                {
                    "entity": experiment,
                    "reason": "qualification_overlaps_training_preparation",
                    "preparations": unresolved_preparations,
                }
            )
        controls = (
            table("TrainingControl")
            .filter(execution__job__trial__campaign__in=owned_campaigns)
            .filter(
                Q(state="applied", verification__state="pending")
                | Q(state="requested")
                & ~Q(
                    execution__state__in=["succeeded", "failed", "stopped"],
                    execution__job__status__in=["succeeded", "failed", "cancelled"],
                )
            )
        )
        if (
            owned_campaigns.filter(state="running").exists()
            or table("TrainingCampaignDecision")
            .filter(campaign__in=owned_campaigns, state__in=["running", "executing"])
            .exists()
            or controls.exists()
        ):
            issues.append(
                {"entity": experiment, "reason": "qualification_overlaps_unsettled_campaign"}
            )
        development = table("NativeEvaluationPlan").filter(
            config__research__assignment__in=lineage, config__purpose="development"
        )
        if (
            any(
                plan.state not in {"completed", "failed", "cancelled"}
                or any(
                    stage.get("lease")
                    or stage.get("state") in {"submitting", "running", "submission_unknown"}
                    for stage in plan.calls.values()
                    if isinstance(stage, dict)
                )
                for plan in development
            )
            or table("DecisionProviderRequest")
            .filter(plan__in=development, state__in=["submitting", "running", "submission_unknown"])
            .exists()
        ):
            issues.append(
                {"entity": experiment, "reason": "qualification_overlaps_development_evaluation"}
            )
        workshop_ids = [
            identifier
            for model, identifier, values in changes
            if model == "WorkshopTask" and values["parent_assignment_id"] in lineage
        ]
        workshop_ids.extend(
            task.pk
            for task in table("WorkshopTask").all()
            if str(getattr(task, "parent_assignment_id", None)) in lineage
        )
        if (
            table("WorkshopTask")
            .filter(pk__in=workshop_ids)
            .filter(
                ~Q(state__in=["completed", "failed", "cancelled", "exhausted"])
                | (
                    (Q(workspace__creation_started=True) | Q(workspace__has_key="sandbox"))
                    & ~Q(workspace__has_key="stopped_at")
                )
            )
            .exists()
        ):
            issues.append({"entity": experiment, "reason": "qualification_overlaps_workshop"})
        if (
            table("PredictionSet")
            .filter(assignment_id__in=lineage, state__in=["pending", "running"])
            .exists()
            or table("PredictionEvaluation")
            .filter(assignment_id__in=lineage, run__status__in=["pending", "running"])
            .exists()
            or any(
                row.state in {"queued", "running"} or unknown_script_pending(row)
                for row in table("ComponentExecution").filter(
                    action__agent__assignment_id__in=lineage
                )
            )
            or any(
                row.state in {"queued", "running"} or unknown_script_pending(row)
                for row in table("PredictionAttempt").filter(
                    row__prediction_set__assignment_id__in=lineage
                )
            )
            or table("ResearchAction")
            .filter(
                agent__assignment_id__in=lineage,
                tool="prediction_model",
                state__in=["pending", "running", "unknown"],
            )
            .exists()
        ):
            issues.append({"entity": experiment, "reason": "qualification_overlaps_native_work"})
        adaptive_actions = (
            table("ResearchAction")
            .filter(agent__assignment_id__in=lineage)
            .exclude(pk__in=controller_actions)
        )
        if (
            adaptive_actions.filter(
                tool="workspace",
                arguments__operation="python",
                result__state__in=["accepted", "running"],
            ).exists()
            or table("ResearchAgent")
            .filter(assignment_id__in=lineage)
            .filter(
                (Q(workspace__creation_started=True) | Q(workspace__has_key="sandbox"))
                & ~Q(workspace__has_key="stopped_at")
            )
            .exists()
        ):
            issues.append({"entity": experiment, "reason": "qualification_overlaps_workspace"})
        for action in adaptive_actions.filter(state__in=["pending", "running", "unknown"]).only(
            "pk", "tool", "arguments", "state"
        ):
            operation = action.arguments.get("operation")
            if (
                action.arguments.get("phase") == "final"
                or action.tool == "training"
                and operation == "qualify"
            ):
                continue
            readonly = action.arguments.get("describe") or operation in {
                "inspect",
                "list",
                "catalog",
                "runtime",
                "source",
                "plan",
                "validate",
                "stop",
                "cancel",
            }
            if (
                not readonly
                and action.tool
                in {
                    "training",
                    "benchmark",
                    "prediction",
                    "score",
                    "component",
                    "workshop",
                    "workspace",
                    "platform",
                }
                or action.tool == "model"
                and action.state == "running"
            ):
                issues.append(
                    {
                        "entity": experiment,
                        "reason": "qualification_overlaps_adaptive_action",
                        "action": str(action.pk),
                    }
                )
        keys = [f"research:{key}" for key in adaptive_actions.values_list("pk", flat=True)]
        data_owner = Q(request_key__in=keys)
        for workshop_id in workshop_ids:
            data_owner |= Q(request_key__startswith=f"workshop:{workshop_id}:")
        pipelines = (
            table("DatasetPipelineRun")
            .filter(dataset__project_id=table("ResearchExperiment").get(pk=experiment).project_id)
            .filter(data_owner | Q(specification__context__assignment__in=lineage))
        )
        if (
            any(
                pipeline.state in {"queued", "running"}
                or any(script_pending(receipt) for receipt in pipeline.result.get("steps", []))
                or bool(pipeline.container_id and not pipeline.result.get("steps"))
                for pipeline in pipelines
            )
            or table("DataPartitionPlan")
            .filter(data_owner, state__in=["queued", "running"])
            .exists()
        ):
            issues.append({"entity": experiment, "reason": "qualification_overlaps_preparation"})
        changes.append(("ResearchExperiment", experiment, {"scientific_lock": record}))
    return changes, issues


def validate_settlement(apps, schema_editor):
    _, issues = classify(apps, schema_editor.connection.alias)
    settlement = [
        issue for issue in issues if issue["reason"].startswith("qualification_overlaps_")
    ]
    if settlement:
        raise RuntimeError(
            "Settle retained qualification effects before cutover: " + canonical(settlement)
        )


def apply(apps, schema_editor):
    changes, issues = classify(apps, schema_editor.connection.alias)
    if issues:
        raise RuntimeError("Research authority preflight failed: " + canonical(issues))
    for model, identifier, values in changes:
        apps.get_model("overbae", model).objects.using(schema_editor.connection.alias).filter(
            pk=identifier
        ).update(**values)


def irreversible(apps, schema_editor):
    raise RuntimeError(
        "Research authority records require a forward repair; reverse would erase retained authority"
    )


def backfill_triggers(apps, schema_editor):
    alias = schema_editor.connection.alias
    trigger_model = apps.get_model("overbae", "ResearchExperimentTrigger")
    mutation_model = apps.get_model("overbae", "ResearchTriggerMutation")
    for row in trigger_model.objects.using(alias).select_related("experiment").order_by("pk"):
        original = {
            "kind": row.kind,
            "instruction": row.instruction,
            "every_hours": row.every_hours,
            "max_sends": row.max_sends,
            "capability": str(row.capability_id) if row.capability_id else None,
            "threshold": row.threshold,
        }
        sources = []
        revision = (
            apps.get_model("overbae", "ResearchExperimentRevision")
            .objects.using(alias)
            .filter(experiment_id=row.experiment_id, number=row.experiment.version)
            .first()
        )
        if revision:
            for node in revision.document.get("nodes", []):
                if (
                    node["kind"] == "data"
                    and isinstance(node.get("config", {}).get("cell"), str)
                    and isinstance(node.get("config", {}).get("fingerprint"), str)
                ):
                    source = {
                        "kind": "cell",
                        "id": node["config"]["cell"],
                        "fingerprint": node["config"].get("fingerprint"),
                        "descendants": False,
                    }
                    if not any(item["id"] == source["id"] for item in sources):
                        sources.append(source)
        row.configuration = {
            "revision": "current",
            "assignment": None,
            "parameters": {},
            "event_parameters": {},
            "dataset": None,
            "event_name": None,
            "mandate": normalize(
                {
                    "authority": "observe",
                    "families": ["read", "author"],
                    "experiment": str(row.experiment_id),
                    "sources": sources,
                    "constraints": {},
                }
            ),
            "budget": {
                "max_seconds": 14400,
                "max_agents": 6,
                "max_concurrent_agents": 3,
                "max_depth": 1,
                "max_model_calls": 120,
                "workspace_seconds": 3600,
            },
        }
        row.version, row.target = 1, "investigate"
        row.source_state = {"effective_from": row.created_at.isoformat()}
        if row.enabled:
            row.enabled, row.note = False, "mandate_update_required"
        row.disabled_at = row.last_sent_at or row.created_at
        row.save(
            using=alias,
            update_fields=[
                "configuration",
                "version",
                "target",
                "source_state",
                "enabled",
                "note",
                "disabled_at",
            ],
        )
        response = json.loads(
            canonical(
                {
                    "id": str(row.pk),
                    "experiment": str(row.experiment_id),
                    "version": row.version,
                    **original,
                    "target": row.target,
                    "configuration": row.configuration,
                    "enabled": row.enabled,
                    "sends": row.sends,
                    "next_at": row.next_at,
                    "last_sent_at": row.last_sent_at,
                    "disabled_at": row.disabled_at,
                    "note": row.note,
                    "created_at": row.created_at,
                }
            )
        )
        mutation_model.objects.using(alias).create(
            experiment_id=row.experiment_id,
            trigger_id=row.pk,
            request_key=row.request_key,
            fingerprint=row.fingerprint,
            operation="create",
            input_schema="trigger-create-settings",
            canonical_input=original,
            expected_version=None,
            resulting_version=1,
            response=response,
        )


def repair_workshop_attachments(apps, schema_editor):
    alias = schema_editor.connection.alias

    def table(name):
        return apps.get_model("overbae", name).objects.using(alias)

    changes, issues = [], []
    for row in table("WorkshopTask").filter(
        pk__in=table("WorkshopChatEvent").filter(key__startswith="user:").values("task_id")
    ):
        attached = workshop_chat_sources(table, row, issues)
        if not attached:
            continue
        mandate = deepcopy(row.execution_mandate)
        sources = {
            item["id"]: item for item in mandate.get("sources", []) if item["kind"] == "cell"
        }
        for item in attached:
            if item["cell"] in sources:
                if sources[item["cell"]]["fingerprint"] != item["fingerprint"]:
                    issues.append(
                        {
                            "entity": str(row.pk),
                            "reason": "conflicting_workshop_source_fingerprints",
                        }
                    )
                continue
            mandate.setdefault("sources", []).append(
                {
                    "kind": "cell",
                    "id": item["cell"],
                    "fingerprint": item["fingerprint"],
                    "descendants": True,
                }
            )
            sources[item["cell"]] = mandate["sources"][-1]
        if mandate == row.execution_mandate:
            continue
        if row.parent_assignment_id and row.state not in {"completed", "failed", "cancelled"}:
            parent = table("ResearchAssignment").get(pk=row.parent_assignment_id)
            if not scope_preserved(table, parent.execution_mandate, mandate, row.project_id):
                issues.append({"entity": str(row.pk), "reason": "workshop_broadens_parent_sources"})
        normalized = normalize(mandate)
        changes.append((row.pk, normalized))
    if issues:
        raise RuntimeError("Workshop attachment preflight failed: " + canonical(issues))
    for identifier, mandate in changes:
        table("WorkshopTask").filter(pk=identifier).update(
            execution_mandate=mandate, mandate_fingerprint=fingerprint(mandate)
        )
