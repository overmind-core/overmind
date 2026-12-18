from typing import Literal

from pydantic import Field

from overbae.core.errors import InputValidationError
from overbae.core.model_registry import library_models
from overbae.models import Cell, EvalSet, ManagedAgent
from overbae.services import context_graph
from overbae.services.agents import (
    signal_data,
    tasks,
)
from overbae.services.datasets.selection import MAX_TRACE_IDS
from overbae.services.platform_operations.contracts import ActionID, Arguments, Operation, Result


class Discovery(Arguments):
    collection: Literal["bots", "evaluation_sets", "dataset_versions", "models"] | None = Field(
        default=None, description="Return one collection in pages with exact IDs and names"
    )
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=12, ge=1, le=50)
    query: str = Field(
        default="",
        max_length=255,
        description="Filter the selected collection by name before paging.",
    )
    bot_name: str = Field(
        default="",
        max_length=255,
        description="Filter enabled bots by name and return only their IDs and roles.",
    )


class Selection(Arguments):
    model_actions: list[ActionID] | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        description="Exact observed call IDs on one or more role-scoped inspect_workload receipts. Combine selected failures and controls from the same scope and window. Captures the pre-response messages and tools as next-action cases.",
    )
    selection: ActionID = Field(
        description="Action ID from a trace selection, or inspect_trace_evidence with field=request_outcomes for request-level rows."
    )
    additional_selections: list[ActionID] = Field(default_factory=list, max_length=9)
    trace_ids: list[str] | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_TRACE_IDS,
        description="Optional exact members to retain from the authorized selections.",
    )


class Capture(Arguments):
    signal_event: str = Field(min_length=1, max_length=128)
    limit: int = Field(default=50, ge=1, le=100, strict=True)


def visible_ids(caller, collection, ids):
    if collection == "bots":
        available = (
            tasks.delegation_targets(caller.task)
            if caller.task
            else ManagedAgent.objects.filter(project=caller.project, enabled=True)
        )
    elif collection == "dataset_versions":
        available = Cell.objects.filter(dataset__project=caller.project, state="ok").exclude(
            pk__in=context_graph.sealed(caller.project)
        )
    else:
        available = EvalSet.objects.filter(project=caller.project)
    return set(map(str, available.filter(pk__in=ids).values_list("pk", flat=True)))


SCOPED_COLLECTIONS = ("bots", "evaluation_sets", "dataset_versions")


def visible_page(caller, page, authorized=None):
    filtered = dict(page)
    for key in SCOPED_COLLECTIONS:
        if entries := page.get(key):
            ids = (
                authorized.get(key, ())
                if authorized is not None
                else visible_ids(caller, key, [r["id"] for r in entries])
            )
            filtered[key] = [r for r in entries if r["id"] in ids]
    return filtered


def discover(caller, args):
    project = caller.project
    if args.query and not args.collection:
        raise InputValidationError("Select a collection to search by name")
    if args.collection:
        result = {name: [] for name in ("bots", "evaluation_sets", "dataset_versions", "models")}
        if args.collection == "bots":
            items = (
                tasks.delegation_targets(caller.task)
                .filter(name__icontains=args.bot_name)
                .filter(name__icontains=args.query)
                .order_by("name", "pk")
                .values_list("pk", "name", "goal", "specialty")
            )
        elif args.collection == "evaluation_sets":
            items = (
                EvalSet.objects.filter(project=project, name__icontains=args.query)
                .order_by("name", "pk")
                .values_list("pk", "name")
            )
        elif args.collection == "dataset_versions":
            items = (
                Cell.objects.filter(
                    dataset__project=project, state="ok", dataset__name__icontains=args.query
                )
                .exclude(pk__in=context_graph.sealed(project))
                .order_by("-created_at", "pk")
                .values_list(
                    "pk",
                    "dataset__name",
                    "fingerprint",
                    "title",
                    "rows",
                    "dataset__source_kind",
                    "position",
                )
            )
        else:
            items = [
                (m.slug, m.name)
                for m in library_models()
                if args.query.casefold() in m.name.casefold()
                or args.query.casefold() in m.slug.casefold()
            ]
        page = list(items[args.offset : args.offset + args.limit + 1])
        result[args.collection] = [
            {
                "id": str(row[0]),
                "name": row[1],
                **(
                    {"goal": row[2][:500], **({"specialty": row[3]} if row[3] else {})}
                    if args.collection == "bots"
                    else {}
                ),
                **(
                    {
                        "reference": f"cell:{row[0]}",
                        "fingerprint": row[2],
                        "title": row[3],
                        "rows": row[4],
                        "source_kind": row[5],
                        "position": row[6],
                    }
                    if args.collection == "dataset_versions"
                    else {}
                ),
            }
            for row in page[: args.limit]
        ]
        result["collection"] = args.collection
        result["offset"] = args.offset
        result["next_offset"] = args.offset + args.limit if len(page) > args.limit else None
        return result
    if args.bot_name:
        bots = (
            tasks.delegation_targets(caller.task)
            .filter(name__icontains=args.bot_name)
            .order_by("pk")
        )
        return {
            "bots": [
                {
                    "id": str(bot.pk),
                    "name": bot.name,
                    "goal": bot.goal,
                    **({"specialty": bot.specialty} if bot.specialty else {}),
                }
                for bot in bots[:100]
            ],
            "evaluation_sets": [],
            "dataset_versions": [],
            "models": [],
        }
    return {
        "evaluation_sets": [
            {"id": str(s.pk), "reference": f"evaluation_set:{s.pk}", "name": s.name}
            for s in EvalSet.objects.filter(project=project).order_by("pk")[:100]
        ],
        "bots": [
            {
                "id": str(b.pk),
                "reference": f"bot:{b.pk}",
                "name": b.name,
                "goal": b.goal,
                **({"specialty": b.specialty} if b.specialty else {}),
            }
            for b in tasks.delegation_targets(caller.task).order_by("created_at")[:100]
        ],
        "dataset_versions": [
            {
                "id": str(c.pk),
                "reference": f"cell:{c.pk}",
                "dataset": c.dataset.name,
                "title": c.title,
                "fingerprint": c.fingerprint,
            }
            for c in Cell.objects.filter(dataset__project=project, state="ok")
            .exclude(pk__in=context_graph.sealed(project))
            .select_related("dataset")
            .order_by("-created_at")[:50]
        ],
        "models": [{"id": m.slug, "name": m.name} for m in library_models()],
    }


def capture(caller, args):
    return signal_data.propose(caller.action, args.model_dump())


def capture_selection(caller, args):
    return signal_data.from_manifest(
        caller.action,
        args.selection,
        args.additional_selections,
        args.trace_ids,
        args.model_actions,
    )


class Inventory(Result):
    collection: str | None = None
    offset: int | None = None
    next_offset: int | None = None
    bots: list[dict]
    dataset_versions: list[dict]
    evaluation_sets: list[dict]
    models: list[dict]


class CapturePlan(Result):
    plan: dict


OPERATIONS = (
    Operation(
        "capture_selection",
        "Save a dataset from retained evidence. For a role-scoped workload, pass the returned selection and model_actions to capture exact next-action inputs and tool definitions. For a tool-outcome cohort, current_argument_checks supplies the source parameters for checking current parser behavior. When fit.criteria_eval.ok is true, use the returned evaluate parameters directly with models and a frozen rubric. A select_trace_cases or signal selection yields one row per trace. An inspect_trace_evidence request_outcomes receipt yields one row per completed request with its opening instructions, delivered response and provenance. Combine pages of the same kind from this task or an authorized handoff.",
        Selection,
        capture_selection,
        CapturePlan,
        "propose",
        "bot",
        start_action=signal_data.start,
        execution="async",
        native_identity=signal_data.native_identity,
        acceptance_validators=("artifact.retained.v1",),
        check_acceptance=signal_data.check_acceptance,
        authority_operations=signal_data.authority_operations,
        cancellation="unsupported",
        receipt_fields=(
            "state",
            "cell",
            "fingerprint",
            "selected",
            "rows",
            "fit",
            "current_argument_checks",
        ),
        settle_action=signal_data.settle,
        completion_event=True,
        artifact_fields=("cell", "state"),
        output_kinds=("artifact",),
        outputs=signal_data.outputs,
    ),
    Operation(
        "discover",
        "List project bots, their roles, datasets, evaluation sets and curated models. Use search_inference_models for current OpenRouter listings.",
        Discovery,
        discover,
        Inventory,
        project_saved_read=visible_page,
        audience="task",
    ),
    Operation(
        "capture_signal_traces",
        "Propose landing one signal's evidence into a versioned dataset; returns measured columns and row count after landing.",
        Capture,
        capture,
        CapturePlan,
        "propose",
        "bot",
        start_action=signal_data.start,
        execution="async",
        native_identity=signal_data.native_identity,
        acceptance_validators=("artifact.retained.v1",),
        check_acceptance=signal_data.check_acceptance,
        authority_operations=signal_data.authority_operations,
        cancellation="unsupported",
        receipt_fields=(
            "state",
            "cell",
            "fingerprint",
            "selected",
            "rows",
            "fit",
            "current_argument_checks",
        ),
        settle_action=signal_data.settle,
        completion_event=True,
        artifact_fields=("cell", "state"),
        output_kinds=("artifact",),
        outputs=signal_data.outputs,
    ),
)
