from typing import Literal

from django.db import connection
from django.db.migrations.recorder import MigrationRecorder
from django.db.models import Min
from pydantic import Field

from overbae.core.errors import InputValidationError
from overbae.models import AgentAction, ContextChange, ContextInterpretation
from overbae.services import (
    collector_graph,
    context_graph,
    context_query,
    graph_members,
    graph_memory,
)
from overbae.services.agents import findings, receipts
from overbae.services.graph_statements import GraphStatement
from overbae.services.otel_collector import CollectorError
from overbae.services.platform_operations import records
from overbae.services.platform_operations.contracts import Arguments, Caller, Operation, Result
from overbae.services.research_contract import Explore


class Neighborhood(Arguments):
    reference: str = Field(min_length=3, max_length=304)
    kind: str | None = Field(default=None, max_length=48)
    relationship: str | None = Field(default=None, max_length=64)
    direction: Literal["both", "incoming", "outgoing"] = "both"
    limit: int = Field(default=25, ge=1, le=50)
    cursor: str | None = Field(default=None, max_length=2000)


class Relationships(Result):
    edges: list[dict]
    next_cursor: str | None


def neighborhood(caller, args):
    parameters = args.model_dump(exclude_none=True)
    parameters["reference"] = records.resource_reference(caller, args.reference)
    if parameters["reference"].startswith("agent_artifact:") and not citation_visible(
        caller, parameters["reference"]
    ):
        raise InputValidationError("The artifact is unavailable")
    if args.kind:
        parameters["kind"] = context_graph.canonical_kind(args.kind)
    request = Explore(operation="traverse", **parameters)
    root_kind = request.reference.partition(":")[0]
    embedded = graph_members.MEMBERS.get(root_kind)
    if (
        root_kind in {m[0] for m in graph_members.MEMBERS.values()}
        or embedded
        and args.kind == embedded[0]
    ):
        return graph_members.traverse(caller.project, request)
    if (root_kind in {"evaluation_case", "capability"} or embedded) and not args.kind:
        source, cursor = context_query.decode_cursor(caller.project, request) or ("records", None)
        edges = []
        next_part = (source, cursor)
        if source == "records":
            page = context_query.execute(
                caller.project, request.model_copy(update={"cursor": cursor})
            )
            edges.extend(page["edges"])
            next_part = ("records", page["next_cursor"]) if page["next_cursor"] else ("extra", None)
        if next_part[0] == "extra" and len(edges) < request.limit:
            reader = graph_members.traverse if embedded else collector_graph.traverse
            part = request.model_copy(
                update={"cursor": next_part[1], "limit": request.limit - len(edges)}
            )
            try:
                page = reader(caller.project, part)
            except CollectorError:
                if not edges:
                    raise
                # Preserve successful local reads and carry the offline source in the continuation.
            else:
                edges.extend(page["edges"])
                next_part = ("extra", page["next_cursor"]) if page["next_cursor"] else None
        return {
            "edges": edges,
            "next_cursor": context_query.encode_cursor(caller.project, request, next_part)
            if next_part
            else None,
        }
    if (
        root_kind in collector_graph.KINDS
        or root_kind == "evaluation_case"
        and args.kind == "trace"
        or root_kind == "capability"
        and args.kind == "observed_span"
        or root_kind == "project"
        and args.kind in {"trace", "signal_event"}
    ):
        return collector_graph.traverse(caller.project, request)
    result = context_query.execute(caller.project, request)
    return {key: result[key] for key in ("edges", "next_cursor")}


def traverse(caller, args):
    page = records.artifact_page(caller, neighborhood(caller, args))
    return {**page, "selection": args.model_dump(mode="json")}


def reopen_neighborhood(caller, result):
    selection = result.get("selection")
    if not selection:
        return {"unavailable": True}
    try:
        current = traverse(caller, Neighborhood.model_validate(selection))
    except (CollectorError, InputValidationError):
        return {"unavailable": True}
    # A new neighbor may appear without invalidating any of the retained edges.
    if not {context_graph.canonical(edge) for edge in result["edges"]}.issubset(
        {context_graph.canonical(edge) for edge in current["edges"]}
    ):
        return {"unavailable": True}
    return result


class Subject(Arguments):
    reference: str = Field(min_length=3, max_length=304)
    view: Literal["history", "interpretations"] = "history"
    limit: int = Field(default=25, ge=1, le=50)
    offset: int = Field(default=0, ge=0)


class MemoryPage(Result):
    entries: list[dict]
    next_offset: int | None


def provenance_visible(caller, reference):
    try:
        findings.require_read_scope(caller)
        identifier = reference.partition(":")[2]
        if caller.task:
            receipts.reachable(caller.task, identifier)
        else:
            receipts.readable(caller, identifier)
    except InputValidationError:
        return False
    return True


def citation_visible(caller, reference, *, visited=frozenset()):
    from overbae.services.platform_operations import resources  # Registry includes graph reads.

    kind, _, identifier = reference.partition(":")
    if kind != "action":
        return (
            kind not in records.FIELDS
            or records.visible(caller, kind, identifiers=[identifier]).exists()
        )
    seen = set(visited)
    while identifier not in seen and len(seen) < 32:
        seen.add(identifier)
        try:
            action = (
                receipts.reachable(caller.task, identifier)
                if caller.task
                else receipts.readable(caller, identifier)
            )
            if action.operation == "publish_graph_interpretation":
                retained_interpretation(caller, action, visited=seen)
            else:
                resources.shared_receipt_outputs(caller, action)
        except InputValidationError:
            return False
        if action.operation != "inspect_receipt":
            return True
        identifier = action.result.get("id")
        if not identifier:
            break
    return False


def memory(caller, args):
    reference = records.resource_reference(caller, args.reference)
    if reference.startswith("agent_artifact:") and not citation_visible(caller, reference):
        raise InputValidationError("The artifact is unavailable")
    if args.view == "interpretations":
        page = graph_memory.interpretations(
            caller.project,
            reference,
            args.offset,
            args.limit,
            inspection=caller.task is None,
            visible=lambda ref: citation_visible(caller, ref),
            publication_visible=lambda row: publication_visible(caller, row),
        )
    else:
        page = graph_memory.history(caller.project, reference, args.offset, args.limit)
    return {**page, "selection": args.model_dump(mode="json")}


def reopen_memory(caller, result):
    if "selection" not in result:
        return {"unavailable": True}
    selection = Subject.model_validate(result["selection"])
    page = MemoryPage.model_validate(memory(caller, selection)).model_dump(
        mode="json", exclude_unset=True
    )
    if page != result:
        return {"unavailable": True}
    return result


class Inventory(Arguments):
    kind: str | None = Field(default=None, max_length=48)
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=25, ge=1, le=50)


class InventoryPage(Result):
    entries: list[dict]
    next_offset: int | None


def inventory_page(caller, args):
    kinds = {
        k: source for k, source in context_graph.BY_KIND.items() if k not in {"span", "signal"}
    }
    if args.kind is None:
        names = sorted([*kinds, "trace", "signal_event"])
        page = names[args.offset : args.offset + args.limit]
        return {
            "entries": [
                {
                    "kind": k,
                    "source": kinds[k].model if k in kinds else "collector",
                    "history": "transaction journal" if k in kinds else "retained source",
                }
                for k in page
            ],
            "next_offset": args.offset + args.limit
            if len(names) > args.offset + args.limit
            else None,
        }
    kind = context_graph.canonical_kind(args.kind)
    if kind in {"trace", "signal_event"}:
        return {
            "entries": [],
            "next_offset": None,
            "source": "collector",
            "read": {
                "operation": "traverse_platform_graph",
                "parameters": {
                    "reference": f"project:{caller.project.pk}",
                    "kind": kind,
                    "limit": args.limit,
                },
            },
        }
    if kind not in kinds:
        raise InputValidationError("Select a kind from the platform inventory")
    _, _, rows = context_graph.source_rows(kinds[kind], caller.project)
    if caller.task and kind in records.FIELDS:
        rows = records.visible(caller, kind)
    total = rows.count()
    ids = list(rows.values_list("pk", flat=True)[args.offset : args.offset + args.limit + 1])
    changes = ContextChange.objects.filter(project=caller.project, reference__startswith=kind + ":")
    migration = (
        "0122_platform_integrations"
        if kind
        in {"connector", "connector_config", "dataset_import", "slack_connection", "mcp_connection"}
        else "0120_platform_source_history"
    )
    since = (
        MigrationRecorder.Migration.objects.filter(app="overbae", name=migration)
        .values_list("applied", flat=True)
        .first()
        if MigrationRecorder(connection).has_table()
        else None
    )
    return {
        "entries": [{"reference": f"{kind}:{pk}"} for pk in ids[: args.limit]],
        "source": kinds[kind].model,
        "total": total,
        "journal_installed_at": since,
        "oldest_pending_change": changes.filter(pending=True).aggregate(oldest=Min("observed_at"))[
            "oldest"
        ],
        "next_offset": args.offset + args.limit if len(ids) > args.limit else None,
    }


def inventory(caller, args):
    return {**inventory_page(caller, args), "selection": args.model_dump(mode="json")}


def reopen_inventory(caller, result):
    if not result.get("selection"):
        return {"unavailable": True}
    page = inventory_page(caller, Inventory.model_validate(result["selection"]))
    if page["entries"] != result["entries"] or page.get("total") != result.get("total"):
        return {"unavailable": True}
    return result


class Publication(GraphStatement, Arguments):
    pass


class Published(Result):
    plan: dict
    interpretation: str | None = None


def draft(caller, args):
    statement = args.model_dump(mode="json")
    return {
        "plan": {
            "subject": statement["subject"],
            "fingerprint": context_graph.fingerprint(statement),
        }
    }


def save(action):
    task = action.run.task
    parameters = action.arguments["validated_parameters"]
    statement = Publication.model_validate(parameters).model_dump(mode="json")
    if context_graph.fingerprint(statement) != action.result["plan"]["fingerprint"]:
        raise InputValidationError("The cited interpretation changed after admission")
    item = graph_memory.publish(
        task.project,
        task.created_by,
        action=action,
        request_key=str(action.pk),
        visible=lambda ref: citation_visible(
            Caller(task.project, task.event.created_at, task=task), ref
        ),
        **statement,
    )
    action.result.update(interpretation=str(item.pk), state="completed")
    action.save(update_fields=["result"])


def outputs(result):
    identifier = result.get("interpretation")
    return {"artifact": [f"graph_interpretation:{identifier}"]} if identifier else {}


def publication_visible(caller, row, action=None):
    if not provenance_visible(caller, f"action:{row.source_action_id}"):
        return False
    if action is None:
        action = (
            AgentAction.objects.select_related("run__task")
            .filter(
                pk=row.source_action_id,
                run__task__project=caller.project,
            )
            .first()
        )
    if (
        action is None
        or action.state != "succeeded"
        or action.operation != "publish_graph_interpretation"
        or str(row.pk) != action.result.get("interpretation")
        or row.source_action_id != action.pk
        or row.author_id != action.run.task.created_by_id
        or row.request_key != str(action.pk)
        or row.project_id != caller.project.pk
    ):
        return False
    try:
        statement = Publication.model_validate(action.arguments["validated_parameters"])
    except (KeyError, TypeError, ValueError):
        return False
    return not (
        context_graph.fingerprint(statement.model_dump(mode="json"))
        != action.result.get("plan", {}).get("fingerprint")
        or row.subject != context_graph.canonical_record_reference(statement.subject)
        or row.claim != statement.claim
        or row.limitations != statement.limitations
        or row.supersedes_id != statement.supersedes
        or {ref: value["fingerprint"] for ref, value in row.evidence.items()}
        != {
            context_graph.canonical_record_reference(c.reference): c.fingerprint
            for c in statement.evidence
        }
        or {ref: value["snapshot"] for ref, value in row.evidence.items() if value.get("snapshot")}
        != {
            context_graph.canonical_record_reference(c.reference): str(c.snapshot)
            for c in statement.evidence
            if c.snapshot
        }
    )


def retained_interpretation(caller, action, *, visited=frozenset()):
    findings.require_read_scope(caller)
    row = (
        ContextInterpretation.objects.select_related("replacement")
        .filter(
            project=caller.project,
            pk=action.result.get("interpretation"),
            source_action=action,
            author_id=action.run.task.created_by_id,
            request_key=str(action.pk),
        )
        .first()
    )
    if row is None:
        raise InputValidationError("The retained interpretation is unavailable")
    entries = graph_memory.interpretation_entries(
        caller.project,
        [row],
        inspection=caller.task is None,
        visible=lambda ref: citation_visible(caller, ref, visited=visited),
        publication_visible=lambda row: publication_visible(caller, row, action),
    )
    if not entries:
        raise InputValidationError("The interpretation evidence is unavailable")
    return entries[0]


def check_interpretation(action, request, entry):
    if request.validity == "revalidate" and (
        entry["status"] != "current" or not entry["current_evidence"]
    ):
        return findings.unavailable("stale_interpretation", "The interpretation requires review")
    stamp = context_graph.fingerprint(
        {key: value for key, value in entry.items() if key not in {"status", "current_evidence"}}
    )
    return findings.certify_outputs(
        action, request, outputs(action.result), {entry["reference"]: stamp}
    )


def check_acceptance(caller, action, request):
    return check_interpretation(action, request, retained_interpretation(caller, action))


def inspect_output(caller, action, reference):
    entry = retained_interpretation(caller, action)
    selection = findings.OutputSelection(
        validator="artifact.retained.v1", references=[reference], validity="pinned_snapshot"
    )
    return findings.inspected_output(
        reference, check_interpretation(action, selection, entry), entry
    )


def visible_interpretation(caller, reference):
    row = ContextInterpretation.objects.filter(
        project=caller.project, pk=reference.partition(":")[2], source_action__isnull=False
    ).first()
    if row is None:
        return False
    action = AgentAction.objects.select_related("run__task").get(pk=row.source_action_id)
    try:
        return retained_interpretation(caller, action)["reference"] == reference
    except InputValidationError:
        return False


OPERATIONS = (
    Operation(
        "publish_graph_interpretation",
        "Publish an evidence-linked interpretation on a platform subject. Cite the record fingerprints and update a prior claim with supersedes.",
        Publication,
        draft,
        Published,
        "author",
        "bot",
        start_action=save,
        receipt_fields=("interpretation",),
        outputs=outputs,
        acceptance_validators=("artifact.retained.v1",),
        check_acceptance=check_acceptance,
        inspect_output=inspect_output,
    ),
    Operation(
        "inspect_platform_inventory",
        "Discover platform entity kinds, authoritative records, journal coverage and projection lag without invoking an agent.",
        Inventory,
        inventory,
        InventoryPage,
        project_saved_read=reopen_inventory,
        receipt_collection="entries",
        receipt_fields=("total", "journal_installed_at", "oldest_pending_change", "read"),
    ),
    Operation(
        "traverse_platform_graph",
        "Follow recorded relationships in either direction. Page edges independently. From project:<id> select kind trace or signal_event to enter the live collector, then follow its typed references.",
        Neighborhood,
        traverse,
        Relationships,
        project_saved_read=reopen_neighborhood,
        receipt_collection="edges",
    ),
    Operation(
        "inspect_graph_memory",
        "Read a subject's transactional change history or discover evidence-linked interpretations and their review status.",
        Subject,
        memory,
        MemoryPage,
        project_saved_read=reopen_memory,
        receipt_collection="entries",
    ),
)
