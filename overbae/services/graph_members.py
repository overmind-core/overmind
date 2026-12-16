from uuid import UUID

from overbae.core.errors import InputValidationError
from overbae.models import Cell, EvalRun, FinetuningJob, NativeEvaluationPlan
from overbae.services import context_graph, context_query

MEMBERS = {
    "cell": ("schema_field", "declares_field", "columns"),
    "evaluation_run": ("evaluator_revision", "graded_with", "matrix"),
}


PARENTS = {member: parent for parent, (member, _, _) in MEMBERS.items()}


def navigation(reference):
    kind = reference.partition(":")[0]
    if kind == "agent_artifact":
        return {
            "manifest_read": {
                "operation": "inspect_agent_artifact",
                "parameters": {"artifact": reference.partition(":")[2]},
            }
        }
    if kind == "native_evaluation":
        return {
            "manifest_read": {
                "operation": "resolve_resource",
                "parameters": {"reference": reference},
            }
        }
    if kind not in MEMBERS:
        return {}
    member, relationship, _ = MEMBERS[kind]
    return {
        **({"resource_type": "dataset_version"} if kind == "cell" else {}),
        "manifest_read": {
            "operation": "traverse_platform_graph",
            "parameters": {"reference": reference, "kind": member, "relationship": relationship},
        },
    }


def comparison_manifest(project, reference):
    plan = (
        NativeEvaluationPlan.objects.filter(
            project=project, pk=reference.partition(":")[2], deleted_at__isnull=True
        )
        .only("config", "final_cell_id", "calibration_cell_id")
        .first()
    )
    if not plan:
        return None
    arms = [arm for arm in plan.config.get("participants", []) if isinstance(arm, dict)]
    job_ids = set()
    for arm in arms:
        try:
            job_ids.add(UUID(str(arm.get("job"))))
        except ValueError:
            continue
    jobs = set(
        map(
            str,
            FinetuningJob.objects.filter(project=project, pk__in=job_ids).values_list(
                "pk", flat=True
            ),
        )
    )
    cells = {
        role: str(cell)
        for role, cell in (("final", plan.final_cell_id), ("calibration", plan.calibration_cell_id))
        if cell
    }
    visible = set(
        map(
            str,
            Cell.objects.filter(dataset__project=project, pk__in=cells.values()).values_list(
                "pk", flat=True
            ),
        )
    )
    sealed = context_graph.sealed(project)
    return {
        "participants": [
            {
                **{key: arm[key] for key in ("key", "kind", "model") if key in arm},
                **(
                    {"training_run": "training_run:" + arm["job"]}
                    if isinstance(arm.get("job"), str) and arm["job"] in jobs
                    else {}
                ),
            }
            for arm in arms
        ],
        # Frozen suite commitments identify the scored input without exposing any held-out rows.
        "suites": {
            role: {
                "cell": "cell:" + cell,
                "sealed": cell in sealed,
                **(
                    {"fingerprint_of": "pinned dataset version bytes"}
                    if suite.get("fingerprint")
                    else {}
                ),
                **{key: suite[key] for key in ("rows", "fingerprint") if key in suite},
            }
            for role, suite in (plan.config.get("suites") or {}).items()
            if isinstance(suite, dict)
            and (cell := cells.get(role)) in visible
            and cell == suite.get("cell")
        },
    }


def manifest(project, reference):
    root, _, locator = reference.partition(":")
    parent = PARENTS.get(root, root)
    field = MEMBERS[parent][2]
    identifier, _, digest = locator.partition("/")
    try:
        pk = UUID(identifier)
    except ValueError as error:
        raise InputValidationError("Use the recorded graph member reference") from error
    sealed = context_graph.sealed(project)
    rows = (
        Cell.objects.filter(dataset__project=project).exclude(pk__in=sealed)
        if parent == "cell"
        else EvalRun.objects.filter(project=project).exclude(cell_id__in=sealed)
    )
    values = rows.filter(pk=pk).values_list(field, flat=True).first() or []
    return root, parent, pk, digest, values


def resolve(project, reference, *, grading_definition):
    kind, parent, pk, digest, values = manifest(project, reference)
    for entry in values:
        if isinstance(entry, dict) and context_graph.fingerprint(entry) == digest:
            node = {
                "reference": reference,
                "resource_type": kind,
                "fingerprint": digest,
                "label": entry.get("name"),
                "type": entry.get("type"),
                "authority": "recorded",
            }
            if kind == "evaluator_revision" and grading_definition:
                node["definition"] = context_graph.public_facts(entry)
            return {
                "nodes": [node],
                "edges": [
                    {
                        "source": f"{parent}:{pk}",
                        "target": reference,
                        "relationship": MEMBERS[parent][1],
                        "evidence": "source_manifest",
                    }
                ],
                "next_offset": None,
            }
    raise InputValidationError("This manifest member is unavailable in the selected project")


def traverse(project, request):
    root, parent, pk, digest, values = manifest(project, request.reference)
    member, relation, _ = MEMBERS[parent]
    reverse = root == member
    if (
        reverse
        and request.direction == "outgoing"
        or not reverse
        and request.direction == "incoming"
        or request.relationship
        and request.relationship != relation
        or request.kind
        and request.kind != (parent if reverse else member)
    ):
        return {"edges": [], "next_cursor": None}
    edges = {}
    for entry in values:
        if not isinstance(entry, dict):
            continue
        version = context_graph.fingerprint(entry)
        if reverse and version != digest:
            continue
        edges[version] = {
            "source": f"{parent}:{pk}",
            "target": f"{member}:{pk}/{version}",
            "relationship": relation,
            "evidence": "source_manifest",
            "name": entry.get("name"),
            "type": entry.get("type"),
            "fingerprint": version,
        }
    position = context_query.decode_cursor(project, request)
    keys = sorted(k for k in edges if position is None or k > position)
    return {
        "edges": [edges[k] for k in keys[: request.limit]],
        "next_cursor": context_query.encode_cursor(project, request, keys[request.limit - 1])
        if len(keys) > request.limit
        else None,
    }
