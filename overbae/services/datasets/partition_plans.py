import json
import tempfile
import uuid
from pathlib import Path

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from overbae.core.errors import DatasetError, InputValidationError
from overbae.models import (
    Cell,
    DataPartitionMember,
    DataPartitionPlan,
    Dataset,
    Project,
    ResearchAction,
    WorkshopTask,
)
from overbae.services import research_wakes
from overbae.services.datasets import (
    heartbeat,
    land,
    lineage,
    partition_assignment,
    paths,
    preparation,
    rows,
    store,
    transform_compiler,
    use,
)
from overbae.services.datasets.examples import native_decision, prepare_native_record
from overbae.services.datasets.partition_assignment import validate_recipe


@transaction.atomic
def request_plan(project, *, name, request_key, source_cell, recipe):
    if source_cell.dataset.project_id != project.pk:
        raise InputValidationError("The source must belong to this project")
    recipe = validate_recipe(recipe)
    Project.objects.select_for_update().get(pk=project.pk)
    Dataset.objects.select_for_update().get(pk=source_cell.dataset_id)
    existing = DataPartitionPlan.objects.filter(project=project, request_key=request_key).first()
    if existing:
        if (
            existing.recipe != recipe
            or existing.source_cell_id != source_cell.pk
            or existing.name != name
        ):
            raise InputValidationError(
                "This request key already identifies a different partition plan"
            )
        return existing
    if request_key.startswith(("research:", "workshop:")):
        require_recipe(source_cell, recipe)
    rows.verify(source_cell)
    if not source_cell.ran or not source_cell.rows:
        raise InputValidationError("Partitioning requires a nonempty readable version")
    use.freeze(source_cell)
    return DataPartitionPlan.objects.create(
        project=project,
        name=name,
        request_key=request_key,
        source_cell=source_cell,
        source_fingerprint=source_cell.fingerprint,
        recipe=recipe,
    )


def verified_plan(cell, recipe, *, exclude_partition=None):
    candidates = (
        DataPartitionPlan.objects.filter(
            project_id=cell.dataset.project_id,
            source_cell__dataset__project_id=cell.dataset.project_id,
            source_fingerprint=cell.fingerprint,
            source_cell__fingerprint=F("source_fingerprint"),
            source_cell__state="ok",
            state="completed",
            recipe=recipe,
        )
        .exclude(pk=exclude_partition)
        .select_related("source_cell__dataset")
        .prefetch_related("members__cell__dataset")
        .order_by("created_at")[:100]
    )
    for candidate in candidates:
        members = list(candidate.members.all())
        if (
            {member.role for member in members} != recipe["fractions"].keys()
            or candidate.report.get("fingerprint") != cell.fingerprint
            or any(
                member.cell.dataset.project_id != cell.dataset.project_id
                or member.cell.rows != candidate.report.get("counts", {}).get(member.role)
                for member in members
            )
        ):
            continue
        try:
            rows.verify(candidate.source_cell)
            for member in members:
                rows.verify(member.cell)
            assignment = (
                paths.media_root() / "data-partitions" / str(candidate.pk) / "assignments.jsonl"
            )
            if store.file_sha256(assignment) != candidate.report.get("assignments_sha256"):
                continue
        except (DatasetError, OSError, ValueError, rows.RowStoreError):
            continue
        return candidate
    return None


def require_recipe(cell, recipe, *, exclude_partition=None):
    access = transform_compiler.source_access(cell, exclude_partition=exclude_partition)
    if not access:
        return
    if access != "sealed" and verified_plan(cell, recipe, exclude_partition=exclude_partition):
        return
    raise InputValidationError(
        "Held-out sources require an identical previously verified partition. "
        "Develop new partition recipes on readable training or development data."
    )


# Marks a row that an earlier partition of the same data holds out for final evaluation.
HELD = "_overmind_held_out"


def related_cells(cell):
    """Every version that holds this one's data: those a transformation connects to it,
    upstream or downstream, and those with the same bytes, as a file uploaded again has."""
    cells = Cell.objects.filter(dataset__project_id=cell.dataset.project_id)
    seen = frontier = {cell.pk}
    while frontier:
        copied = preparation.copied_source_edges(
            cell.dataset.project_id, frontier, both_directions=True
        )
        fingerprints = set(
            cells.filter(pk__in=frontier)
            .exclude(fingerprint="")
            .values_list("fingerprint", flat=True)
        )
        found = (
            set(cells.filter(fingerprint__in=fingerprints).values_list("pk", flat=True))
            | {child for parent, child in copied if parent in frontier}
            | {parent for parent, child in copied if child in frontier}
        )
        frontier = found - seen
        seen = seen | frontier
        if len(seen) > 2000:
            raise InputValidationError("This data's lineage exceeds the partition limit")
    return seen


def held_out_keys(plan):
    """Published final members stay sealed even when their plan never completes."""
    members = DataPartitionMember.objects.filter(
        plan__project_id=plan.project_id,
        plan__source_cell_id__in=related_cells(plan.source_cell),
        role="final",
    )
    keys = set()
    for member in members.select_related("cell__dataset"):
        if member.cell.dataset.project_id != plan.project_id:
            raise InputValidationError("A retained final member belongs to another project")
        rows.verify(member.cell)
        for row in lineage.stream(member.cell):
            keys |= row
    return keys


def assign(cell, recipe, destination, *, progress=None, held=frozenset()):
    """Assign the cell's rows to roles. A row that shares a key in ``held`` goes to final:
    what one partition sealed stays sealed in every later partition of the same data."""
    records = store.iter_rows(rows.frame_path(cell))
    inherited = 0
    if held:
        if "final" not in recipe["fractions"]:
            raise InputValidationError(
                "An earlier partition of this data holds rows out for final evaluation. "
                "Give this partition a final role."
            )

        def marked(source):
            nonlocal inherited
            for row, (_, keys) in zip(
                source, lineage.with_groups(cell, recipe["group_by"]), strict=True
            ):
                sealed = not keys.isdisjoint(held)
                inherited += sealed
                yield {**row, HELD: sealed}

        records = marked(records)
        recipe = {
            **recipe,
            "holdouts": [*recipe["holdouts"], {"field": HELD, "values": [True], "role": "final"}],
        }
    report = partition_assignment.assign(records, cell.rows, recipe, destination, progress=progress)
    return {**report, "inherited_final_rows": inherited}


def prepared_member_rows(source, role):
    for line in source:
        record = json.loads(line)
        decision = native_decision(record)
        if role in {"calibration", "final"} and decision is not None:
            # This is a lossless native wire projection; interpretation remains Workshop-owned.
            yield prepare_native_record(record, decision, "eval")
        else:
            yield record


def require_owner(plan):
    if not plan.request_key.startswith(("research:", "workshop:")):
        return
    # Research and Workshop admit partitions through this service.
    from overbae.services import execution_mandates, research_tools
    from overbae.services.workshop_agent import lifecycle

    if plan.source_cell.fingerprint != plan.source_fingerprint:
        raise InputValidationError("The retained partition source changed")
    # Retained members must not revoke this plan's original source authority.
    require_recipe(plan.source_cell, plan.recipe, exclude_partition=plan.pk)
    try:
        owner = uuid.UUID(plan.request_key.split(":")[1])
    except (ValueError, IndexError) as exc:
        raise InputValidationError("The partition's execution owner is invalid") from exc
    if plan.request_key.startswith("workshop:"):
        task = WorkshopTask.objects.filter(pk=owner, project_id=plan.project_id).first()
        if task is None:
            raise InputValidationError("The partition's Workshop owner is unavailable")
        lifecycle.mutation(task, continuation=True)
        lifecycle.source(task, plan.source_cell, platform_reads=True, continuation=True)
        return
    action = (
        ResearchAction.objects.select_related("agent__assignment")
        .filter(pk=owner, agent__assignment__project_id=plan.project_id, tool="platform")
        .first()
    )
    arguments = action.arguments.get("arguments", {}) if action else {}
    if (
        action is None
        or action.arguments.get("name") != "create_data_partition"
        or str(arguments.get("source_cell")) != str(plan.source_cell_id)
        or arguments.get("name") != plan.name
        or validate_recipe(arguments.get("recipe")) != plan.recipe
    ):
        raise InputValidationError("The partition differs from its admitted Research request")
    execution_mandates.require_action_continuation(action, "prepare")
    research_tools.source_cell(action.agent.assignment, plan.source_cell_id, platform_reads=True)


def build(plan_id, *, assignment_file=None):
    with transaction.atomic():
        plan = (
            DataPartitionPlan.objects.select_for_update(of=("self",))
            .select_related("source_cell__dataset", "project")
            .get(pk=plan_id)
        )
        if plan.state in {"completed", "cancelled"}:
            return
        taken = heartbeat.take(plan, running=plan.state == "running")
        if taken == "held":
            return
        if taken == "exhausted":
            plan.state, plan.error = "failed", heartbeat.STOPPED
            plan.save(update_fields=["state", "error", "attempt", "lease_until", "updated_at"])
            return
        plan.state, plan.error = "running", ""
        plan.save(
            update_fields=["state", "error", "attempt", "attempts", "lease_until", "updated_at"]
        )
    owned = DataPartitionPlan.objects.filter(pk=plan.pk, attempt=plan.attempt)
    beat = heartbeat.hold(owned, owner=f"partition plan {plan.pk}")

    def progress(stage, completed, total, **extra):
        if not DataPartitionPlan.objects.filter(pk=plan.pk, state="running").exists():
            raise InputValidationError("Partition construction was stopped")
        require_owner(plan)
        value = {
            "stage": stage,
            "completed": completed,
            "total": total,
            **extra,
            "updated_at": timezone.now().isoformat(),
        }
        owned.filter(state="running").update(report={"progress": value}, updated_at=timezone.now())
        return value

    try:
        progress("verifying", 0, plan.source_cell.rows)
        rows.verify(plan.source_cell)
        if plan.source_cell.fingerprint != plan.source_fingerprint:
            raise InputValidationError("The frozen partition source changed")
        directory = paths.media_root() / "data-partitions" / str(plan.id)
        directory.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=directory) as temporary:
            work = Path(temporary)

            if assignment_file is None:
                report = assign(
                    plan.source_cell,
                    plan.recipe,
                    work,
                    progress=progress,
                    held=held_out_keys(plan),
                )
            else:
                report = partition_assignment.verify(
                    store.iter_rows(rows.frame_path(plan.source_cell)),
                    plan.recipe,
                    assignment_file,
                )
                (work / "assignments.jsonl").write_bytes(assignment_file.read_bytes())
            progress("writing", 0, plan.source_cell.rows)
            streams = {
                role: (work / f"{role}.jsonl").open("w") for role in plan.recipe["fractions"]
            }
            inherited = {role: [] for role in plan.recipe["fractions"]}
            try:
                with (work / "assignments.jsonl").open() as assignments:
                    for index, (record, (_, keys), line) in enumerate(
                        zip(
                            store.iter_rows(rows.frame_path(plan.source_cell)),
                            lineage.with_groups(plan.source_cell, plan.recipe["group_by"]),
                            assignments,
                            strict=True,
                        )
                    ):
                        if index % 10000 == 0:
                            progress("writing", index, plan.source_cell.rows)
                        role = json.loads(line)["role"]
                        streams[role].write(json.dumps(record) + "\n")
                        inherited[role].append(keys)
            finally:
                for stream in streams.values():
                    stream.close()
            with transaction.atomic():
                # Related source aliases share final identities, so publication locks the project.
                Project.objects.select_for_update().get(pk=plan.project_id)
                current = (
                    DataPartitionPlan.objects.select_for_update(of=("self",))
                    .select_related("source_cell__dataset")
                    .get(pk=plan.pk)
                )
                if current.state != "running":
                    raise InputValidationError("Partition construction was stopped")
                require_owner(current)
                held = held_out_keys(current)
                if any(
                    not row_keys.isdisjoint(held)
                    for role, records in inherited.items()
                    if role != "final"
                    for row_keys in records
                ):
                    raise InputValidationError(
                        "Final row identities changed while this partition was prepared. "
                        "Rebuild the partition before publishing its members."
                    )
                for role in plan.recipe["fractions"]:
                    progress("preparing_member", 0, report["counts"][role], role=role)
                    existing = (
                        plan.members.select_related("cell__dataset").filter(role=role).first()
                    )
                    if existing:
                        rows.verify(existing.cell)
                        existing_keys = list(lineage.stream(existing.cell))
                        if len(existing_keys) != len(inherited[role]) or any(
                            not expected <= actual
                            or role != "final"
                            and not actual.isdisjoint(held)
                            for expected, actual in zip(inherited[role], existing_keys, strict=True)
                        ):
                            raise InputValidationError(
                                "A retained partition member differs from the prepared assignment"
                            )
                        continue
                    dataset_id = uuid.uuid5(plan.pk, role)
                    dataset, _ = Dataset.objects.get_or_create(
                        pk=dataset_id,
                        defaults={
                            "project": plan.project,
                            "name": f"{plan.name[: 252 - len(role)]} · {role}",
                            "brief": plan.source_cell.dataset.brief,
                            "intent": "eval" if role in {"calibration", "final"} else "train",
                            "state": Dataset.State.LANDING,
                        },
                    )
                    with (work / f"{role}.jsonl").open() as source:
                        land.commit(
                            dataset,
                            land.Landing(
                                prepared_member_rows(source, role),
                                inherited=inherited[role],
                                spec={
                                    "partition_plan": str(plan.pk),
                                    "role": role,
                                    "source_cell": str(plan.source_cell_id),
                                    "fingerprint": plan.source_fingerprint,
                                },
                            ),
                            infer_capability=False,
                        )
                    DataPartitionMember.objects.get_or_create(
                        plan=plan, role=role, defaults={"cell": dataset.active_cell}
                    )
                assignment_path = directory / "assignments.jsonl"
                (work / "assignments.jsonl").replace(assignment_path)
                report["assignments_sha256"] = store.file_sha256(assignment_path)
                report["fingerprint"] = plan.source_fingerprint
                report["progress"] = {
                    "stage": "completed",
                    "completed": plan.source_cell.rows,
                    "total": plan.source_cell.rows,
                    "updated_at": timezone.now().isoformat(),
                }
                require_owner(plan)
                if not owned.filter(state="running").update(
                    state="completed", report=report, error="", updated_at=timezone.now()
                ):
                    raise InputValidationError("Partition construction was stopped")
    except Exception as exc:
        owned.exclude(state="cancelled").update(
            state="failed", error=str(exc)[:1000], updated_at=timezone.now()
        )
    finally:
        beat.set()
        research_wakes.native_request(plan.request_key)


@transaction.atomic
def cancel(plan):
    current = (
        DataPartitionPlan.objects.select_for_update(of=("self",))
        .select_related("source_cell__dataset")
        .get(pk=plan.pk)
    )
    if current.state in {"queued", "running"}:
        current.state = "cancelled"
        current.save(update_fields=["state", "updated_at"])
    return current


def record_error(plan):
    if plan.error and transform_compiler.source_access(plan.source_cell):
        return "Partition construction did not complete. Details of held-out source rows are unavailable."
    return plan.error


def describe(plan):
    report = plan.report
    if transform_compiler.source_access(plan.source_cell):
        report = {key: value for key, value in report.items() if key != "strata"}
    return {
        "id": str(plan.pk),
        "project": str(plan.project_id),
        "name": plan.name,
        "source_cell": str(plan.source_cell_id),
        "recipe": plan.recipe,
        "report": report,
        "state": plan.state,
        "error": record_error(plan),
        "members": [
            {"role": member.role, "cell": use.describe(member.cell)}
            for member in plan.members.select_related("cell__dataset")
        ],
    }


def retry(plan):
    if not DataPartitionPlan.objects.filter(pk=plan.pk, state="failed").update(
        state="queued", error=""
    ):
        raise InputValidationError("Only failed partition construction can be retried")
