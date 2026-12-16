from collections import defaultdict

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Max, Q

from overbae.core.errors import InputValidationError
from overbae.models import (
    Cell,
    ContextChange,
    ContextInterpretation,
    ContextSnapshot,
    DatasetPipelineRun,
    EvalRun,
    EvalRunRow,
    EvalScore,
    Project,
)
from overbae.services import context_graph


def observed_nodes(project, references, *, lock=False):
    groups = defaultdict(set)
    for reference in references:
        kind, separator, identity = context_graph.canonical_record_reference(reference).partition(
            ":"
        )
        if not separator or kind not in context_graph.BY_KIND:
            raise InputValidationError("Use a typed project record reference")
        groups[kind].add(identity)
    try:
        if lock:
            for kind, ids in sorted(groups.items()):
                _, _, rows = context_graph.source_rows(context_graph.BY_KIND[kind], project)
                list(
                    rows.filter(pk__in=ids)
                    .order_by("pk")
                    .select_for_update(of=("self",))
                    .values_list("pk", flat=True)
                )
        nodes = context_graph.source_nodes(project, groups)
    except (ValidationError, ValueError, OverflowError) as error:
        raise InputValidationError("Invalid project record reference") from error
    hidden = context_graph.sealed(project)
    unavailable = set()
    if hidden:
        unavailable.update(
            f"dataset:{pk}"
            for pk in Cell.objects.filter(pk__in=hidden, dataset__project=project).values_list(
                "dataset_id", flat=True
            )
        )
        if "transformation_run" in groups:
            unavailable.update(
                f"transformation_run:{pk}"
                for pk in DatasetPipelineRun.objects.filter(
                    dataset__project=project, pk__in=groups["transformation_run"]
                )
                .filter(
                    Q(source_id__in=hidden) | Q(artifact_id__in=hidden) | Q(output_id__in=hidden)
                )
                .values_list("pk", flat=True)
            )
        held_runs = EvalRun.objects.filter(project=project, cell_id__in=hidden)
        for domain, records in {
            "evaluation_run": held_runs,
            "evaluation_case": EvalRunRow.objects.filter(run__in=held_runs),
            "evaluation_score": EvalScore.objects.filter(project=project, run__in=held_runs),
        }.items():
            if domain in groups:
                unavailable.update(
                    f"{domain}:{pk}"
                    for pk in records.filter(pk__in=groups[domain]).values_list("pk", flat=True)
                )
    return {
        context_graph.reference(node): node
        for node in nodes.values()
        if context_graph.reference(node) not in unavailable
    }


def latest_changes(project, references):
    return dict(
        ContextChange.objects.filter(project=project, reference__in=references)
        .values("reference")
        .annotate(last=Max("pk"))
        .values_list("reference", "last")
    )


def allowed_evidence(node, inspection=False):
    return (
        node.exposure == "metadata" or inspection and node.exposure == "evaluation"
    ) and node.kind not in {
        "research_agent",
        "research_artifact",
        "experiment_revision",
        "training_investigation",
    }


def snapshot_citations(project, identifiers):
    return {
        str(snapshot.pk): {
            context_graph.canonical_record_reference(node["reference"]): node["fingerprint"]
            for node in snapshot.manifest["nodes"]
        }
        for snapshot in ContextSnapshot.objects.filter(project=project, pk__in=identifiers)
        if context_graph.fingerprint(snapshot.manifest) == snapshot.fingerprint
    }


@transaction.atomic
def publish(
    project,
    user,
    *,
    subject,
    claim,
    limitations,
    evidence,
    request_key,
    supersedes=None,
    action=None,
    visible=None,
):
    Project.objects.lock(project.pk)
    subject = context_graph.canonical_record_reference(subject)
    citations = {
        context_graph.canonical_record_reference(c["reference"]): c["fingerprint"] for c in evidence
    }
    pins = {
        context_graph.canonical_record_reference(c["reference"]): str(c["snapshot"])
        for c in evidence
        if c.get("snapshot")
    }
    if (
        not claim.strip()
        or not citations
        or subject not in citations
        or len(citations) != len(evidence)
    ):
        raise InputValidationError(
            "Cite each record once, including the subject, and supply a claim"
        )
    previous = ContextInterpretation.objects.filter(
        project=project, request_key=request_key
    ).first()
    if previous:
        if (
            previous.author_id != user.pk
            or previous.source_action_id != (action.pk if action else None)
            or str(previous.supersedes_id) != str(supersedes)
            or previous.subject != subject
            or previous.claim != claim
            or previous.limitations != limitations
            or {r: v["snapshot"] for r, v in previous.evidence.items() if v.get("snapshot")} != pins
            or {r: v["fingerprint"] for r, v in previous.evidence.items()} != citations
        ):
            raise InputValidationError("This request key identifies a different interpretation")
        return previous
    if (
        supersedes
        and not ContextInterpretation.objects.filter(
            project=project, pk=supersedes, author=user, subject=subject, replacement__isnull=True
        ).exists()
    ):
        raise InputValidationError(
            "Select a current interpretation you authored on the same subject"
        )
    nodes = observed_nodes(project, citations, lock=True)
    revisions = latest_changes(project, citations)
    retained = snapshot_citations(project, set(pins.values()))
    if not all(
        r in nodes
        and allowed_evidence(nodes[r], inspection=action is None)
        and (visible is None or visible(r))
        and (retained.get(pins[r], {}).get(r) if r in pins else nodes[r].fingerprint) == fp
        for r, fp in citations.items()
    ):
        raise InputValidationError("A cited record is unavailable or its fingerprint has changed")
    return ContextInterpretation.objects.create(
        project=project,
        author=user,
        source_action=action,
        supersedes_id=supersedes,
        request_key=request_key,
        subject=subject,
        claim=claim,
        limitations=limitations,
        evidence={
            r: {
                "fingerprint": fp,
                "last_change": revisions.get(r),
                **({"snapshot": pins[r]} if r in pins else {}),
            }
            for r, fp in citations.items()
        },
    )


def interpretation_entries(
    project, records, *, inspection=False, visible=None, publication_visible=None
):
    references = {ref for row in records for ref in row.evidence}
    nodes = observed_nodes(project, references) if references else {}
    revisions = latest_changes(project, references)
    pins = snapshot_citations(
        project,
        {
            value["snapshot"]
            for row in records
            for value in row.evidence.values()
            if value.get("snapshot")
        },
    )
    entries = []
    for row in records:
        if (
            not all(
                ref in nodes
                and allowed_evidence(nodes[ref], inspection=inspection)
                and (visible is None or visible(ref))
                and (
                    not version.get("snapshot")
                    or pins.get(version["snapshot"], {}).get(ref) == version["fingerprint"]
                )
                for ref, version in row.evidence.items()
            )
            or row.source_action_id
            and (
                not publication_visible(row)
                if publication_visible
                else visible and not visible(f"action:{row.source_action_id}")
            )
        ):
            continue
        stale = any(
            nodes[ref].fingerprint != version["fingerprint"]
            or revisions.get(ref) != version["last_change"]
            for ref, version in row.evidence.items()
            if not version.get("snapshot")
        )
        entries.append(
            {
                "id": str(row.pk),
                "reference": f"graph_interpretation:{row.pk}",
                "subject": row.subject,
                "author": str(row.author_id),
                "claim": row.claim,
                "limitations": row.limitations,
                "evidence": row.evidence,
                "current_evidence": all(
                    nodes[ref].fingerprint == version["fingerprint"]
                    and revisions.get(ref) == version["last_change"]
                    for ref, version in row.evidence.items()
                ),
                "status": "superseded"
                if getattr(row, "replacement", None)
                else "needs_review"
                if stale
                else "current",
                "supersedes": str(row.supersedes_id) if row.supersedes_id else None,
                "source_action": str(row.source_action_id) if row.source_action_id else None,
                "created_at": row.created_at.isoformat(),
            }
        )
    return entries


def interpretations(
    project, subject, offset, limit, *, inspection=False, visible=None, publication_visible=None
):
    records = list(
        ContextInterpretation.objects.filter(project=project, subject=subject)
        .select_related("replacement")
        .order_by("created_at", "pk")[offset : offset + limit + 1]
    )
    entries = interpretation_entries(
        project,
        records[:limit],
        inspection=inspection,
        visible=visible,
        publication_visible=publication_visible,
    )
    return {"entries": entries, "next_offset": offset + limit if len(records) > limit else None}


def history(project, reference, offset, limit):
    rows = list(
        ContextChange.objects.filter(project=project, reference=reference)
        .order_by("id")
        .values("id", "operation", "previous", "revision", "fields", "observed_at")[
            offset : offset + limit + 1
        ]
    )
    page = rows[:limit]
    if page:
        nodes = observed_nodes(project, [reference])
        if reference in nodes and allowed_evidence(nodes[reference]):
            # Historical relationship endpoints are resolved under the current project scope.
            source = context_graph.BY_KIND[nodes[reference].kind]
            _, relations, _ = context_graph.source_rows(source, project)
            targets = {
                f.attname: context_graph.BY_MODEL[f.related_model._meta.model_name].kind
                for f in relations
            }
            stored = ContextChange.objects.filter(pk__in=[r["id"] for r in page]).in_bulk()
            links = {
                f"{targets[key]}:{value}"
                for event in stored.values()
                for part in (event.before, event.after)
                for key, value in part.items()
                if key in targets and value is not None
            }
            permitted = observed_nodes(project, links) if links else {}
            for entry in page:
                event = stored[entry["id"]]
                for side, values in (("before", event.before), ("after", event.after)):
                    entry[side] = {
                        k: v
                        for k, v in values.items()
                        if k not in targets
                        or v is None
                        or f"{targets[k]}:{v}" in permitted
                        and allowed_evidence(permitted[f"{targets[k]}:{v}"])
                    }
    return {
        "entries": page,
        "next_offset": offset + limit if len(rows) > limit else None,
        "coverage": "committed database changes since graph journal installation",
    }


@transaction.atomic
def project_pending(limit=128):
    events = list(
        ContextChange.objects.select_for_update(skip_locked=True, of=("self",))
        .filter(pending=True)
        .order_by("id")
        .values_list("pk", "project_id", "reference")[:limit]
    )
    projects = defaultdict(lambda: defaultdict(set))
    for _, project_id, reference in events:
        kind, _, identity = reference.partition(":")
        if kind in context_graph.BY_KIND:
            projects[project_id][kind].add(identity)
    for project_id, subjects in sorted(projects.items()):
        project = Project.objects.get(pk=project_id)
        endpoints = defaultdict(set)
        for kind, ids in subjects.items():
            endpoints[kind].update(ids)
            source = context_graph.BY_KIND[kind]
            _, relations, rows = context_graph.source_rows(source, project)
            for row in rows.filter(pk__in=ids):
                for field in relations:
                    if row[field.attname] is not None:
                        target = context_graph.BY_MODEL[field.related_model._meta.model_name]
                        endpoints[target.kind].add(str(row[field.attname]))
                for link in context_graph.record_links(kind, row):
                    target, _, identity = link["reference"].partition(":")
                    endpoints[target].add(identity)
        context_graph.refresh(project, kinds=endpoints, object_ids=endpoints)
    ContextChange.objects.filter(pk__in=[pk for pk, _, _ in events]).update(pending=False)
    return len(events)
