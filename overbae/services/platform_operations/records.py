import json
import re
from enum import Enum
from typing import NotRequired
from uuid import UUID

from django.db.models import Case, Count, F, Q, When
from pydantic import ConfigDict, Field, model_validator
from typing_extensions import TypedDict

from overbae.core.errors import InputValidationError
from overbae.models import Cell, ConnectorSyncRun, DataPartitionMember
from overbae.services import context_graph, graph_members, graph_memory
from overbae.services.agents import tasks
from overbae.services.platform_operations.contracts import Arguments, Operation, Result

# These are queryable public facts. Expanding a graph model must not expand this read grant.
FIELDS = {
    "capability": ("name", "model", "status", "entrypoint_fn"),
    "dataset": ("name", "source_kind", "state", "capability_id", "active_id"),
    "cell": ("title", "position", "state", "fingerprint", "rows", "dataset_id"),
    "transformation_run": (
        "mode",
        "state",
        "dataset_id",
        "source_id",
        "artifact_id",
        "output_id",
        "updated_at",
    ),
    "data_profile": ("task_type", "task_type_source", "sample_count", "extracted_at"),
    "evaluation_set": ("name", "capability_id"),
    "evaluator": ("name", "type", "enabled", "span_type"),
    "evaluation_run": (
        "name",
        "status",
        "is_baseline",
        "mode",
        "model_name",
        "model_ref_id",
        "cell_id",
        "eval_set_id",
        "group",
        "completed_at",
    ),
    "training_run": (
        "name",
        "base_model",
        "status",
        "output_model_name",
        "artifact_identity",
        "cell_id",
        "validation_cell_id",
        "eval_cell_id",
        "started_at",
        "completed_at",
    ),
    "native_evaluation": ("name", "state", "job_id"),
    "checkpoint": ("state", "step", "attempt", "selected", "identity", "job_id"),
    "training_preparation": ("state", "signature", "cell_id", "validation_cell_id"),
    "model": ("label", "provider", "model_id"),
    "deployment": ("model_id", "status", "base_model_id", "gpu_type", "is_lora"),
    "inference_request": ("state", "deployment_id", "error_code", "completed_at"),
    "activation": ("stage", "generation", "started_at", "completed_at"),
    "connector_sync": (
        "status",
        "mode",
        "started_at",
        "finished_at",
        "traces_seen",
        "spans_created",
        "spans_skipped",
        "counts_status",
    ),
    "agent_task": ("state", "completed_at"),
    "agent_artifact": ("name", "kind", "media_type", "sha256", "size", "created_at"),
    "bot": ("name", "enabled", "specialty", "goal"),
}
Kind = Enum("RecordKind", {k: k for k in FIELDS}, type=str)
LABELS = {"name", "label", "title", "model_id", "model_name"}


class RecordQuery(Arguments):
    model_config = ConfigDict(json_schema_extra={"x-readable-fields": FIELDS})

    kind: Kind | None = None
    reference: str = Field(
        default="",
        max_length=304,
        description="Typed reference returned by a record or relationship. Supply it alone for exact lookup.",
    )
    id: UUID | None = Field(default=None, description="Exact record ID within kind and project.")
    query: str = Field(
        default="",
        max_length=250,
        description="Substring of the public name, title, label or model ID.",
    )
    states: list[str] = Field(
        default_factory=list,
        max_length=32,
        description="Include these exact lifecycle states. An unfiltered page reports state_counts.",
    )
    exclude_states: list[str] = Field(
        default_factory=list,
        max_length=32,
        description="Exclude these exact lifecycle states, for example terminal states.",
    )
    fields: list[str] = Field(
        default_factory=list,
        max_length=16,
        description="Select public facts. id and reference are always returned. state selects the lifecycle field under its recorded name.",
    )
    after_id: UUID | None = Field(
        default=None,
        description="Pass next_after_id with the same selection to continue in ascending ID order.",
    )
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=10, ge=1, le=50)

    @model_validator(mode="before")
    @classmethod
    def normalize_kind(cls, value):
        if isinstance(value, dict) and value.get("kind"):
            return {**value, "kind": context_graph.canonical_kind(value["kind"])}
        return value

    @model_validator(mode="after")
    def exact_or_search(self):
        if self.reference:
            if (
                self.kind
                or self.id
                or self.query
                or self.offset
                or self.states
                or self.exclude_states
                or self.after_id
            ):
                raise ValueError("Supply a reference alone for exact lookup")
            self.target()
        elif not self.kind:
            if not self.query.strip():
                raise ValueError(
                    "Supply a record kind, typed reference, or project-wide label search"
                )
            if self.id or self.states or self.exclude_states or self.after_id or self.fields:
                raise ValueError("Select a kind for field selection or lifecycle filtering")
        if self.after_id and self.offset:
            raise ValueError("Use one pagination mechanism")
        if self.states and self.exclude_states:
            raise ValueError("Choose states or exclude_states")
        if self.id and (
            self.query or self.offset or self.after_id or self.states or self.exclude_states
        ):
            raise ValueError("Request the exact ID separately from a search or offset")
        return self

    def target(self):
        if self.reference:
            kind, _, identifier = context_graph.canonical_record_reference(
                self.reference
            ).partition(":")
            if kind in graph_members.PARENTS:
                raise ValueError("Open this manifest member with resolve_resource(reference)")
            if kind == "checkpoint" and re.fullmatch(r"[0-9a-f]{64}", identifier):
                return Kind(kind), identifier
            try:
                return Kind(kind), UUID(identifier)
            except ValueError as error:
                raise ValueError("Use a supported kind:UUID record reference") from error
        return self.kind, self.id


class RecordItem(TypedDict):
    reference: str
    id: str
    facts: dict
    related: dict[str, str]
    source_version: NotRequired[dict]
    active_version: NotRequired[dict]
    manifest_read: NotRequired[dict]
    resource_type: NotRequired[str]


class RecordPage(Result):
    kind: Kind | None
    total: int
    state_counts: dict[str, int]
    unavailable_fields: list[str] = Field(default_factory=list)
    records: list[RecordItem]
    next_after_id: str | None
    selection: dict
    next_offset: int | None


def visible(caller, kind, *, identifiers=None, query=None):
    kind = context_graph.canonical_kind(kind)
    _, _, rows = context_graph.source_rows(context_graph.BY_KIND[kind], caller.project)
    if identifiers is not None:
        rows = rows.filter(pk__in=identifiers)
    if kind == "agent_artifact":
        from overbae.services.platform_operations import workspaces  # Artifacts use record readers.

        rows = rows.filter(owner_action__native_state="succeeded")
        if query:
            rows = rows.filter(name__icontains=query)
        if caller.task:
            from overbae.services.agents import receipts  # Receipt reads use record visibility.

            rows = rows.filter(owner_action__in=receipts.reachable_actions(caller.task))
        allowed = []
        for identifier in rows.values_list("pk", flat=True).iterator():
            try:
                workspaces.artifact_bytes(caller, identifier, proof_only=True)
            except (InputValidationError, OSError):
                continue
            allowed.append(identifier)
        return rows.filter(pk__in=allowed)
    if kind in {"cell", "training_preparation", "evaluation_run", "dataset", "data_profile"}:
        sealed = context_graph.sealed(caller.project)
        if kind == "cell":
            rows = rows.filter(state="ok").exclude(pk__in=sealed)
        elif kind in {"training_preparation", "evaluation_run"}:
            rows = rows.exclude(cell_id__in=sealed)
        elif sealed:
            _, _, cells = context_graph.source_rows(context_graph.BY_KIND["cell"], caller.project)
            parent_ids = cells.filter(pk__in=sealed).values("dataset_id")
            rows = rows.exclude(**{"pk__in" if kind == "dataset" else "dataset_id__in": parent_ids})
    elif kind == "transformation_run":
        hidden = context_graph.sealed(caller.project)
        rows = rows.exclude(
            Q(source_id__in=hidden) | Q(artifact_id__in=hidden) | Q(output_id__in=hidden)
        )
    elif kind == "bot":
        rows = rows.filter(enabled=True)
        if caller.task:
            rows = rows.filter(pk__in=tasks.delegation_targets(caller.task).values("pk"))
    elif kind == "agent_task" and caller.task:
        rows = rows.filter(pk=caller.task.pk)
    elif kind == "training_run":
        rows = rows.annotate(artifact_identity=F("result__artifact_identity"))
    return rows


def artifact_page(caller, page):
    references = {node["reference"] for node in page.get("nodes", [])} | {
        edge[key] for edge in page.get("edges", []) for key in ("source", "target")
    }
    artifacts = {ref for ref in references if ref.startswith("agent_artifact:")}
    if not artifacts:
        return page
    visible_ids = set(
        map(
            str,
            visible(
                caller, "agent_artifact", identifiers=[ref.partition(":")[2] for ref in artifacts]
            ).values_list("pk", flat=True),
        )
    )
    hidden = {ref for ref in artifacts if ref.partition(":")[2] not in visible_ids}
    return {
        **page,
        **(
            {"nodes": [node for node in page["nodes"] if node["reference"] not in hidden]}
            if "nodes" in page
            else {}
        ),
        **(
            {
                "edges": [
                    edge
                    for edge in page["edges"]
                    if not hidden.intersection((edge["source"], edge["target"]))
                ]
            }
            if "edges" in page
            else {}
        ),
    }


def checkpoint_rows(caller, digest, *, job=None):
    rows = visible(caller, "checkpoint").filter(identity=digest, state="available")
    if job:
        rows = rows.filter(job_id=job)
    if rows.exists():
        return "checkpoint", rows
    rows = visible(caller, "training_run").filter(status="succeeded", artifact_identity=digest)
    return "training_run", rows.filter(pk=job) if job else rows


def resource_reference(caller, reference, *, job=None):
    reference = context_graph.canonical_record_reference(reference)
    kind, _, identifier = reference.partition(":")
    if kind != "checkpoint" or not re.fullmatch(r"[0-9a-f]{64}", identifier):
        return reference
    kind, rows = checkpoint_rows(caller, identifier, job=job)
    matches = list(rows.values_list("pk", flat=True)[:2])
    if len(matches) != 1:
        raise InputValidationError(
            "Checkpoint unavailable or ambiguous. Use the originating training receipt."
        )
    return f"{kind}:{matches[0]}"


def visible_outputs(caller, outputs, *, job=None):
    from overbae.services.agents import receipts
    from overbae.services.platform_operations import (
        OPERATIONS,
        graph,
    )  # Output checkers reuse record reads.

    requested = {}
    groups = {}
    result = {}
    for kind, refs in outputs.items():
        for ref in refs:
            try:
                domain, _, pk = resource_reference(caller, ref, job=job).partition(":")
            except InputValidationError:
                continue
            if domain == "graph_interpretation":
                if graph.visible_interpretation(caller, ref):
                    result.setdefault(kind, []).append(ref)
                continue
            if domain == "action":
                try:
                    action = receipts.readable(caller, UUID(pk))
                    operation = OPERATIONS.get(action.operation)
                    if operation and operation.inspect_output:
                        operation.inspect_output(caller, action, ref)
                        result.setdefault(kind, []).append(ref)
                except (InputValidationError, ValueError):
                    pass
                continue
            if domain not in FIELDS:
                continue
            try:
                identifier = UUID(pk)
            except ValueError:
                continue
            groups.setdefault(domain, set()).add(identifier)
            requested.setdefault(kind, []).append((domain, identifier, ref))
    allowed = {
        domain: set(visible(caller, domain, identifiers=ids).values_list("pk", flat=True))
        for domain, ids in groups.items()
    }
    for kind, entries in requested.items():
        refs = [ref for domain, pk, ref in entries if pk in allowed[domain]]
        if refs:
            result.setdefault(kind, []).extend(refs)
    return result


def require_output_access(source_caller, receiver, actions, reference):
    from overbae.services.agents import receipts
    from overbae.services.platform_operations import OPERATIONS  # Registry includes this reader.

    if visible_outputs(source_caller, {"artifact": [reference]}) != {"artifact": [reference]}:
        raise InputValidationError("The accepted artifact is unavailable to the controller")
    producers = []
    for identifier in actions:
        action = receipts.reachable(source_caller.task, identifier)
        operation = OPERATIONS.get(action.operation)
        if (
            operation
            and operation.outputs
            and reference in operation.outputs(action.result).get("artifact", [])
        ):
            producers.append((operation, action))
    if not producers:
        raise InputValidationError("The accepted artifact has no accessible producing receipt")
    for operation, action in producers:
        missing = operation.missing_output_readers(receiver, action)
        if missing:
            raise InputValidationError(
                "The receiving assignment cannot read this artifact's sources; required operations: "
                + ", ".join(missing)
            )


def shared_action_outputs(caller, operation, action):
    return shared_action_outputs_with_readers(caller, operation, action)[0]


def shared_action_outputs_with_readers(caller, operation, action):
    if not operation.outputs:
        return {}, []
    readers = operation.output_readers(action)
    if operation.missing_output_readers(caller, action, readers=readers):
        return {}, []
    job = action.result.get("job") if operation.name == "train_model" else None
    from overbae.services.agents import receipts  # Receipt readers use record visibility.

    outputs = operation.outputs(action.result)
    allowed = receipts.bound_outputs(caller.task, action.pk)
    if allowed is not None:
        outputs = {key: [ref for ref in refs if ref in allowed] for key, refs in outputs.items()}
    return visible_outputs(caller, outputs, job=job), readers


def checked_action_outputs(caller, operation, action):
    from overbae.services.agents import findings  # Evidence validators use record visibility.

    if (
        not operation.outputs
        or not operation.check_acceptance
        or operation.missing_output_readers(caller, action)
    ):
        return {}
    outputs = operation.outputs(action.result)
    for kind, references in outputs.items():
        validator = findings.DEFAULT_VALIDATORS.get(kind)
        if validator not in operation.acceptance_validators:
            return {}
        checked = findings.check_operation(
            caller,
            operation,
            action,
            findings.OutputSelection(
                validator=validator, references=references, validity="pinned_snapshot"
            ),
        )
        if checked.status != "accepted" or set(checked.outputs) != set(references):
            return {}
    return outputs


def dataset_versions(caller, datasets, cells):
    # Resolve source identity independently of the mutable notebook selection.
    # Each partition member lands in its own dataset. Follow visible members back to
    # the notebook that published the split, even on a development-only link.
    member_sources = DataPartitionMember.objects.filter(
        plan__project=caller.project,
        plan__state="completed",
        plan__source_fingerprint=F("plan__source_cell__fingerprint"),
        plan__source_cell_id__in=cells.values("pk"),
        cell_id__in=cells.filter(dataset_id__in=datasets).values("pk"),
        role__in=("train", "development"),
    ).values_list("plan__source_cell__dataset_id", flat=True)
    datasets = datasets.union(member_sources)
    versions = list(
        Cell.objects.filter(pk__in=cells.values("pk"), dataset_id__in=datasets)
        .exclude(fingerprint="")
        .only(
            "id",
            "dataset_id",
            "title",
            "position",
            "fingerprint",
            "input_fingerprint",
            "rows",
            "intent_report",
        )
        .order_by("position", "dataset_id")
    )
    if not versions:
        return []
    ids = {row.pk for row in versions}
    parents = {
        output: (str(run), str(source))
        for run, source, output in visible(caller, "transformation_run")
        .filter(
            state="completed",
            mode="publish",
            source_id__in=ids,
            output_id__in=ids,
            source_fingerprint=F("source__fingerprint"),
        )
        .order_by("created_at")
        .values_list("pk", "source_id", "output_id")
    }
    partitions = {}
    members = (
        DataPartitionMember.objects.filter(
            plan__project=caller.project,
            plan__state="completed",
            plan__source_cell_id__in=ids,
            plan__source_fingerprint=F("plan__source_cell__fingerprint"),
            cell_id__in=cells.values("pk"),
            role__in=("train", "development"),
        )
        .select_related("cell", "plan")
        .only("role", "plan__source_cell_id", "plan__report", "cell__rows", "cell__fingerprint")
        .order_by("-plan__created_at", "role")
    )
    roles = {}
    for member in members:
        plan = member.plan
        roles[member.cell_id] = {
            "role": member.role,
            "partition": str(plan.pk),
            "parent_cell": str(plan.source_cell_id),
        }
        partitions.setdefault(plan.source_cell_id, {}).setdefault(
            str(plan.pk),
            {
                "counts": plan.report.get("counts"),
                "overlap": plan.report.get("overlap"),
                "members": {},
            },
        )["members"][member.role] = {
            "cell": str(member.cell_id),
            "fingerprint": member.cell.fingerprint,
            "rows": member.cell.rows,
        }
    result = {}
    for row in versions:
        item = {
            "cell": str(row.pk),
            "fingerprint": row.fingerprint,
            "rows": row.rows,
            "title": row.title,
            "fits": [kind for kind, fit in row.fit().items() if fit["ok"]],
        }
        if row.pk in roles:
            item.update(roles[row.pk])
        if row.is_source:
            result[row.dataset_id] = {
                "dataset": str(row.dataset_id),
                "source": item,
                "versions": [],
            }
        elif row.dataset_id in result:
            if row.pk in parents:
                item["publication"], item["parent_cell"] = parents[row.pk]
            elif row.input_fingerprint:
                item["input_fingerprint"] = row.input_fingerprint
            result[row.dataset_id]["versions"].append(item)
        if row.pk in partitions:
            item["partitions"] = dict(list(partitions[row.pk].items())[:4])
            item["partition_count"] = len(partitions[row.pk])
    for dataset in result.values():
        derived = dataset["versions"]
        derived.reverse()
        derived.sort(key=lambda version: "partitions" not in version)
        dataset["derived_count"] = len(derived)
        del derived[12:]
    return list(result.values())


def output_partitions(caller, outputs):
    cells = {UUID(ref[5:]) for ref in outputs.get("artifact", ()) if ref.startswith("cell:")}
    if not cells:
        return []
    permitted = visible(caller, "cell").values("pk")
    publications = visible(caller, "transformation_run").filter(state="completed", mode="publish")
    frontier = {(cell, cell) for cell in cells}
    visited = set()
    result = []
    while frontier:
        current = {version for _, version in frontier}
        members = {}
        for cell, role, plan in (
            DataPartitionMember.objects.filter(
                cell_id__in=current, plan__project=caller.project, plan__state="completed"
            )
            .order_by("plan_id", "role")
            .values_list("cell_id", "role", "plan_id")
        ):
            members.setdefault(cell, []).append((role, plan))
        sources = {}
        for output, source in publications.filter(
            output_id__in=current, source_id__in=permitted
        ).values_list("output_id", "source_id"):
            sources.setdefault(output, set()).add(source)
        for original, version in sorted(frontier):
            for role, plan in members.get(version, []):
                result.append(
                    {
                        "cell": str(original),
                        "role": role,
                        "partition": str(plan),
                        **({"source_cell": str(version)} if original != version else {}),
                    }
                )
        visited.update(frontier)
        frontier = {
            (original, source)
            for original, version in frontier
            for source in sources.get(version, ())
        } - visited
    return result


def items(caller, rows, kind, fields=None):
    if fields is None:
        fields = FIELDS[kind]
    if kind == "connector_sync":
        selected = list(
            rows.values("pk", *(name for name in fields if name != "counts_status"), "result")
        )
        for row in selected:
            row.update(
                ConnectorSyncRun.project_counts(
                    row.pop("result"),
                    {
                        key: row[key]
                        for key in ("traces_seen", "spans_created", "spans_skipped")
                        if key in row
                    },
                )
            )
    else:
        selected = list(rows.values("pk", *fields))
    related = {}
    versions = {}
    sources = {}
    if kind == "dataset" and "active_id" in fields and selected:
        # Dataset.active_cell falls back to the latest successful version if no selection stands.
        candidates = visible(caller, "cell").filter(dataset_id__in=[row["pk"] for row in selected])
        cells = candidates.order_by(
            "dataset_id", Case(When(pk=F("dataset__active_id"), then=0), default=1), "-position"
        ).distinct("dataset_id")

        def summaries(query):
            return {
                dataset: {
                    "reference": f"cell:{pk}",
                    "title": title,
                    "rows": count,
                    "fingerprint": fingerprint,
                }
                for dataset, pk, title, count, fingerprint in query.values_list(
                    "dataset_id", "pk", "title", "rows", "fingerprint"
                )
            }

        sources = summaries(candidates.filter(position=0))
        versions = summaries(cells)
    for field in rows.model._meta.concrete_fields:
        if field.attname not in fields or not field.is_relation:
            continue
        target = context_graph.BY_MODEL.get(field.related_model._meta.model_name)
        if target and target.kind in FIELDS:
            ids = {row[field.attname] for row in selected if row[field.attname] is not None}
            if not ids:
                continue
            if kind == "dataset" and field.attname == "active_id":
                related["active_id"] = {
                    row["active_id"]: version["reference"]
                    for row in selected
                    if (version := versions.get(row["pk"]))
                    and version["reference"] == f"cell:{row['active_id']}"
                }
                continue
            permitted = visible(caller, target.kind).filter(pk__in=ids).values_list("pk", flat=True)
            related[field.attname] = {pk: f"{target.kind}:{pk}" for pk in permitted}
    return json.loads(
        context_graph.canonical(
            [
                {
                    "reference": f"{kind}:{row['pk']}",
                    **graph_members.navigation(f"{kind}:{row['pk']}"),
                    "id": str(row["pk"]),
                    **({"source_version": sources[row["pk"]]} if row["pk"] in sources else {}),
                    **({"active_version": versions[row["pk"]]} if row["pk"] in versions else {}),
                    "facts": {
                        name: row[name]
                        for name in fields
                        if name not in related or row[name] is None or row[name] in related[name]
                    },
                    "related": {
                        name: refs[row[name]] for name, refs in related.items() if row[name] in refs
                    },
                }
                for row in selected
            ]
        )
    )


def selected(caller, args, *, identifiers=None):
    target, identifier = args.target()
    kind = target.value
    rows = visible(
        caller,
        kind,
        identifiers=[identifier] if identifier and kind != "checkpoint" else identifiers,
        query=args.query,
    )
    if kind == "checkpoint" and isinstance(identifier, str):
        kind, rows = checkpoint_rows(caller, identifier)
    elif identifier:
        rows = rows.filter(pk=identifier)
    if args.query:
        labels = [key for key in FIELDS[kind] if key in LABELS]
        if not labels:
            raise InputValidationError(
                "This record kind has no searchable label. List it or select an ID."
            )
        rows = rows.filter(
            Q.create([(f"{label}__icontains", args.query) for label in labels], connector=Q.OR)
        )
    state_field = next((key for key in ("state", "status", "stage") if key in FIELDS[kind]), None)
    aliases = {
        field.name: field.attname
        for field in rows.model._meta.concrete_fields
        if field.is_relation and field.attname in FIELDS[kind]
    }
    if state_field:
        aliases["state"] = state_field
    fields = (
        tuple(
            dict.fromkeys(
                aliases.get(field, field)
                for field in args.fields
                if field not in {"id", "reference"}
            )
        )
        if args.fields
        else FIELDS[kind]
    )
    unavailable = [field for field in fields if field not in FIELDS[kind]]
    fields = tuple(field for field in fields if field in FIELDS[kind])
    if unavailable and not fields:
        raise InputValidationError(f"Choose public fields for {kind}: {', '.join(FIELDS[kind])}")
    if values := args.states or args.exclude_states:
        if not state_field:
            raise InputValidationError("This record kind has no lifecycle state")
        choices = dict(rows.model._meta.get_field(state_field).flatchoices)
        if choices and set(values) - choices.keys():
            raise InputValidationError(f"Choose a recorded lifecycle value: {', '.join(choices)}")
        predicate = Q(**{f"{state_field}__in": values})
        rows = rows.filter(predicate if args.states else ~predicate)
    return kind, rows, state_field, fields, unavailable


def coverage(rows, state_field):
    if state_field:
        counts = dict(rows.order_by().values_list(state_field).annotate(n=Count("pk")))
        return {"total": sum(counts.values()), "state_counts": counts}
    return {"total": rows.count(), "state_counts": {}}


def search_labels(caller, args):
    records = []
    total = 0
    for kind, fields in FIELDS.items():
        labels = LABELS.intersection(fields)
        if not labels:
            continue
        _, rows, _, _, _ = selected(caller, args.model_copy(update={"kind": Kind(kind)}))
        count = rows.count()
        start = max(0, args.offset - total)
        available = args.limit - len(records)
        if start < count and available:
            records.extend(
                items(caller, rows.order_by("pk")[start : start + available], kind, sorted(labels))
            )
        total += count
    end = args.offset + len(records)
    return {
        "kind": None,
        "records": records,
        "total": total,
        "state_counts": {},
        "next_after_id": None,
        "next_offset": end if end < total else None,
        "selection": args.model_dump(mode="json", exclude_defaults=True),
    }


def read(caller, args):
    if args.query and not args.kind:
        return search_labels(caller, args)
    kind, rows, state_field, fields, unavailable = selected(caller, args)
    counts = coverage(rows, state_field)
    if args.after_id:
        rows = rows.filter(pk__gt=args.after_id)
    end = args.offset + args.limit
    page = items(caller, rows.order_by("pk")[args.offset : end + 1], kind, fields)
    more = len(page) > args.limit
    return {
        "kind": Kind(kind),
        **counts,
        **({"unavailable_fields": unavailable} if unavailable else {}),
        "records": page[: args.limit],
        "next_after_id": page[args.limit - 1]["id"] if more else None,
        "next_offset": end if more and not args.after_id else None,
        "selection": args.model_dump(mode="json", exclude_defaults=True),
    }


def reopen(caller, result, offset=0, limit=50, *, history=False):
    kind = result["kind"]
    if kind is None:
        args = RecordQuery.model_validate(result["selection"])
        # A prior search contributes its visible matches. Only a live read can claim current coverage.
        current = {"selection": result["selection"]} if history else search_labels(caller, args)
        retained = result["records"][offset : offset + limit]
        by_kind = {}
        for record in retained:
            domain = record["reference"].partition(":")[0]
            by_kind.setdefault(domain, []).append(record["id"])
        refreshed = {}
        for domain, ids in by_kind.items():
            _, rows, _, _, _ = selected(
                caller, args.model_copy(update={"kind": Kind(domain)}), identifiers=ids
            )
            fields = sorted(LABELS.intersection(FIELDS[domain]))
            refreshed.update((row["reference"], row) for row in items(caller, rows, domain, fields))
        current["records"] = [
            refreshed[row["reference"]] for row in retained if row["reference"] in refreshed
        ]
        current["next_receipt_offset"] = (
            offset + limit if offset + limit < len(result["records"]) else None
        )
        return current
    saved = result["records"]
    scope = {"next_offset": result["next_offset"]}
    if "selection" in result:
        args = RecordQuery.model_validate(result["selection"])
        _, rows, state_field, fields, unavailable = selected(caller, args)
        if unavailable:
            scope["unavailable_fields"] = unavailable
        scope.update(coverage(rows, state_field))
        boundary = saved[-1]["id"] if saved else None
        scope["next_after_id"] = None
        scope["next_offset"] = None
        if boundary and rows.filter(pk__gt=boundary).exists():
            if rows.filter(pk=boundary).exists():
                scope["next_after_id"] = boundary
            if not args.after_id or scope["next_after_id"] is None:
                scope["next_offset"] = rows.filter(pk__lte=boundary).count()
        elif not boundary and not args.after_id and scope["total"] > args.offset:
            scope["next_offset"] = args.offset
    else:
        rows, fields = visible(caller, kind), None
    retained = {item["id"]: item for item in saved[offset : offset + limit]}
    ids = list(retained)
    current = {r["id"]: r for r in items(caller, rows.filter(pk__in=ids), kind, fields)}
    return {
        "kind": kind,
        **scope,
        "records": [
            {k: v for k, v in current[i].items() if k in retained[i]} for i in ids if i in current
        ],
        "next_receipt_offset": offset + limit if offset + limit < len(saved) else None,
    }


def saved_page(caller, result):
    fresh = reopen(caller, result)
    fresh.pop("next_receipt_offset")
    return {**result, **fresh}


def check_read(caller, action, request):
    from overbae.services import platform_operations  # The registry imports records.
    from overbae.services.agents import findings, receipts

    operation = platform_operations.OPERATIONS["read_project_records"]
    if not operation.allowed(caller):
        return findings.unavailable("source_unavailable", "The record read is no longer authorized")
    current = saved_page(caller, action.result)
    observed = action.result
    if {item["reference"] for item in current["records"]} != {
        item["reference"] for item in observed["records"]
    }:
        return findings.unavailable("source_unavailable", "A retained record is no longer visible")
    if request.validity == "revalidate" and not receipts.confirms_observation(current, observed):
        return findings.unavailable(
            "source_changed", "The visible record population or its retained facts changed"
        )
    reference = f"action:{action.pk}"
    return findings.CheckedEvidence(
        status="accepted",
        outputs=[reference],
        source_stamps=[
            findings.SourceStamp(
                reference=reference,
                fingerprint=findings.read_stamp(action),
            )
        ],
        measurements={"records": len(observed["records"]), "total": observed["total"]},
    )


def inspection_stamps(action, presented):
    from overbae.services.agents import findings, receipts  # Registry imports records.

    facts = {key: value for key, value in action.result.items() if key != "selection"}
    if receipts.confirms_observation(presented, facts):
        return {f"action:{action.pk}": findings.read_stamp(action)}
    return {}


def cell_read(caller, result):
    rows = visible(caller, "cell").filter(pk=result["cell"])
    if result.get("fingerprint"):
        rows = rows.filter(fingerprint=result["fingerprint"])
    return result if rows.exists() else {"unavailable": True}


def bind_source(caller, reference):
    from overbae.services.platform_operations import graph  # The graph reads native records.

    kind, identifier = RecordQuery(reference=resource_reference(caller, reference)).target()
    reference = f"{kind.value}:{identifier}"
    if not graph.citation_visible(caller, reference):
        raise InputValidationError("Source binding is unavailable to this task")
    node = graph_memory.observed_nodes(caller.project, [reference]).get(reference)
    if node is None or node.exposure != "metadata":
        raise InputValidationError("Source binding is unavailable to this task")
    kind = kind.value
    _, relations, query = context_graph.source_rows(context_graph.BY_KIND[kind], caller.project)
    row = query.filter(pk=identifier).first()
    if row is None:
        raise InputValidationError("Source binding is unavailable to this task")
    related = [
        f"{context_graph.BY_MODEL[field.related_model._meta.model_name].kind}:{row[field.attname]}"
        for field in relations
        if row[field.attname] is not None
    ]
    related.extend(link["reference"] for link in context_graph.record_links(kind, row))
    return {
        "reference": reference,
        "readback": {"operation": "read_project_records", "parameters": {"reference": reference}},
        "related": related,
    }


OPERATIONS = (
    Operation(
        "read_project_records",
        "Read current project records, by typed reference, ID, label, or lifecycle states. Supply query alone to search public names across record kinds, then reopen the returned reference. For inventory audits use state_counts, then states or exclude_states with fields; total covers the full matching selection. Pass a related reference back verbatim. Returns typed references and declared facts for capabilities, datasets and cells, evaluations, training runs and checkpoints, models and deployments, connector sync runs and agents. A cell identifies a dataset version. Start from source_version. The active_version is the notebook selection. Follow manifest_read for embedded definitions. Unavailable fields describe this projection. Follow typed references to resolve supporting records.",
        RecordQuery,
        read,
        RecordPage,
        source_kinds=tuple(name for name in FIELDS if name != "agent_artifact"),
        bind_source=bind_source,
        project_saved_read=saved_page,
        acceptance_validators=("receipt.read.v1",),
        check_acceptance=check_read,
        inspection_stamps=inspection_stamps,
        receipt_fields=(
            "kind",
            "total",
            "state_counts",
            "unavailable_fields",
            "next_offset",
            "next_after_id",
        ),
        receipt_collection="records",
    ),
)
