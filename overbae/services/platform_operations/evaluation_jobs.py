import json
from types import SimpleNamespace
from typing import Literal

from pydantic import Field
from rest_framework.exceptions import ValidationError

from overbae.api.credit_gate import PaymentRequired, require_credits
from overbae.api.eval_serializers import EvalRunCreateSerializer
from overbae.core.errors import InputValidationError
from overbae.core.model_registry import default_judge_model
from overbae.innermind import comparison, runs
from overbae.innermind.metrics import grade_validity
from overbae.models import AgentAction, Cell, EvalRun, EvalRunRow, EvalScore
from overbae.services import context_graph
from overbae.services.agents import budgets, findings, product_comparisons, tasks, trace_payloads
from overbae.services.agents.contracts import NativeObservation
from overbae.services.datasets import partition_plans, use
from overbae.services.datasets import rows as row_store
from overbae.services.platform_operations import lifecycle as native_lifecycle
from overbae.services.platform_operations.contracts import (
    ActionID,
    Arguments,
    Caller,
    CellID,
    EvaluationRunID,
    EvaluationSetID,
    NativeRecord,
    Operation,
    Result,
)
from overbae.services.platform_operations.records import cell_read

EVALUATION = NativeRecord(EvalRun, "eval_run", "agent-evaluation:")


class Evaluate(Arguments):
    name: str = Field(min_length=1, max_length=200)
    cell: CellID = Field(
        description="Immutable dataset version. To grade recorded replies, use input and output. For supervised generation supply expected_output. For unlabelled requests, criteria_only grades a single completion against self-contained criteria."
    )
    eval_set: EvaluationSetID
    replicate: int = Field(
        default=1, ge=1, description="Keep 1 unless an independent repeat is explicitly requested."
    )
    models: list[str] = Field(
        default_factory=list,
        max_length=8,
        description="Models to score. A workload receipt identifies the observed incumbent regardless of list order. A verified captured workload also supplies the comparison reference when its incumbent is among the targets. For other datasets the first target is the comparison reference. Empty grades recorded outputs.",
    )
    workload: ActionID | None = Field(
        default=None,
        description="For a product improvement verdict, cite the verified inspect_workload receipt and select its baseline and a held-out dataset.",
    )
    generation_strategy: Literal["replay", "single_completion"] = Field(
        default="replay",
        description="Use single_completion to grade the next response or tool call without executing tools. Use replay to grade the final outcome against recorded tool results.",
    )
    grading_reference: Literal["expected_output", "criteria_only"] = Field(
        default="expected_output",
        description="Use criteria_only for an unlabelled pre-response messages dataset, single_completion and frozen LLM criteria answerable from the request, declared tools and output alone.",
    )
    output_tokens: int | None = Field(
        default=None,
        ge=1,
        le=1_000_000,
        description="Output-token ceiling per generated call, including reasoning. Increase it when a previous comparison truncated a response.",
    )
    minimum_gain: float = Field(default=0, ge=0, le=1, allow_inf_nan=False)
    max_items: int = Field(ge=1, le=10000)
    judge_model: str = Field(default="", max_length=255)


class EvaluationPlan(Result):
    plan: dict


class ScorePage(Arguments):
    run: EvaluationRunID
    view: Literal["detail", "group", "coverage"] = Field(
        default="detail",
        description="Use group for compact case scores and served model IDs across every participant on the same pinned dataset. Use detail for one run's grading evidence and coverage for missing cases, criteria and linked repairs.",
    )
    criteria_offset: int | None = Field(
        default=None,
        ge=0,
        description="Read the grading predicates frozen at run creation, starting at this criterion offset. Uses limit for page size.",
    )
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=100)


class Scores(Result):
    run: str
    reference: str
    mode: str
    requested_model: str | None
    group: str
    eval_set: str | None
    criteria_fingerprint: str
    fingerprint: str
    cell: str
    state: str
    score_summary: dict
    participants: list[dict]
    read_group: dict
    rows: list[dict]
    next_offset: int | None


def scores(caller, args):
    run = (
        EvalRun.objects.select_related("cell", "model_ref")
        .filter(project=caller.project, pk=args.run)
        .first()
    )
    if run is None or run.cell is None:
        raise InputValidationError("Select an evaluation run with a pinned version in this project")
    partition_plans.refuse_sealed([run.cell])
    peers = (
        EvalRun.objects.filter(project=caller.project, group=run.group, cell=run.cell)
        .select_related("model_ref", "cell__dataset")
        .order_by("created_at", "pk")
    )
    if args.view == "coverage":
        rows, next_offset = coverage_rows(peers, args)
    elif args.view == "group":
        rows, next_offset = group_score_rows(run.cell_id, peers, args)
    else:
        rows, next_offset = detailed_score_rows(run, args)
    return {
        "run": str(run.pk),
        "reference": EVALUATION.reference(run.pk),
        "mode": run.mode,
        "requested_model": (run.resolved_model or None)
        if run.mode == EvalRun.Mode.GENERATE
        else None,
        "group": str(run.group),
        "eval_set": str(run.eval_set_id) if run.eval_set_id else None,
        "read_group": {"run": str(run.pk), "view": "group", "limit": args.limit},
        "read_criteria": {"run": str(run.pk), "criteria_offset": 0, "limit": min(args.limit, 10)},
        **(
            {
                "grading_criteria": run.matrix[
                    args.criteria_offset : args.criteria_offset + args.limit
                ],
                "next_criteria_offset": (
                    args.criteria_offset + args.limit
                    if args.criteria_offset + args.limit < len(run.matrix)
                    else None
                ),
            }
            if args.criteria_offset is not None
            else {}
        ),
        "criteria_fingerprint": context_graph.fingerprint(run.matrix),
        "grading": {
            "generation_strategy": (run.params or {}).get("generation_strategy", "replay")
            if run.mode == EvalRun.Mode.GENERATE
            else None,
            "expected_output": use.generation_readiness(run.cell),
            "comparison_partition": product_comparisons.comparison_partition(
                caller.project, run.cell_id
            ),
            "reference": (run.params or {}).get("grading_reference", "expected_output"),
            "method": "categorical_rubric" if run.judge_context.get("rubric_model") else "matrix",
            "rubric_model": run.judge_context.get("rubric_model"),
        },
        "fingerprint": run.cell.fingerprint,
        "cell": str(run.cell_id),
        "state": run.status,
        "score_summary": {key: (run.summary or {}).get(key) for key in ("rows", "scored", "score")},
        "participants": [
            {
                "reference": EVALUATION.reference(peer.pk),
                "mode": peer.mode,
                "requested_model": peer.resolved_model
                if peer.mode == EvalRun.Mode.GENERATE
                else None,
                "state": peer.status,
                "selection_basis": "retained_rows_only"
                if (peer.max_items or 0 < peer.sampling < 1)
                and peer.selected_indices is None
                and not peer.repair_source_id
                else "pinned",
                "score": comparison.headline(peer.summary),
                "criteria_fingerprint": context_graph.fingerprint(peer.matrix),
                "scored": (peer.summary or {}).get("scored"),
            }
            for peer in peers
        ],
        "rows": rows,
        "next_offset": next_offset,
    }


def missing_criteria(run, metrics):
    return [
        criterion
        for criterion in run.matrix
        if grade_validity(metrics.get(criterion["name"], {})) in {"invalid", "unscored"}
    ]


def check_scores(caller, action, request):
    return findings.check_current_read(caller, action, request, scores)


def expected_indices(run):
    if run.repair_source_id:
        return (run.repair_row,)
    if not run.max_items and not 0 < run.sampling < 1:
        return range(run.cell.rows)
    if run.selected_indices is not None:
        return set(run.selected_indices)
    # Historical sampled runs witness only the rows actually retained at admission.
    return set(run.rows.values_list("row_index", flat=True))


def coverage_rows(peers, args):
    peers = list(peers)
    expected = {peer.pk: expected_indices(peer) for peer in peers}
    cases = (
        range(max((len(v) for v in expected.values()), default=0))
        if all(isinstance(v, range) for v in expected.values())
        else sorted(set().union(*expected.values()))
    )
    page = cases[args.offset : args.offset + args.limit]
    rows = {idx: {} for idx in page}
    for peer in peers:
        observed = {row.row_index: row for row in peer.rows.filter(row_index__in=page)}
        scores = dict(
            peer.scores.filter(source_id__in=[f"{peer.cell_id}:{idx}" for idx in page]).values_list(
                "source_id", "metrics"
            )
        )
        repairs = {
            r.repair_row: r
            for r in peer.repairs.filter(repair_row__in=page).prefetch_related("scores")
        }

        for idx in page:
            if idx not in expected[peer.pk]:
                continue
            row = observed.get(idx)
            missing = missing_criteria(peer, scores.get(f"{peer.cell_id}:{idx}", {}))
            status = (
                "complete"
                if not missing
                else (
                    "missing_prediction"
                    if not row or row.output is None or row.degraded or row.error
                    else "missing_grade"
                )
            )
            repair = repairs.get(idx)
            repaired = set()
            if repair and repair.status == EvalRun.Status.COMPLETED:
                for result in repair.scores.all():
                    repaired.update(
                        k
                        for k, v in result.metrics.items()
                        if grade_validity(v) not in {"invalid", "unscored"}
                    )
            rows[idx][EVALUATION.reference(peer.pk)] = {
                "state": status,
                "error": trace_payloads.scrub(
                    (row.error or row.score_error or row.degraded_reason)[:300]
                )
                if row and missing
                else None,
                "expected_criteria": len(peer.matrix),
                "missing_criteria": [c["name"] for c in missing],
                "repair": EVALUATION.reference(repair.pk) if repair else None,
                "effective_missing_criteria": [
                    c["name"] for c in missing if c["name"] not in repaired
                ],
            }
    return [
        {
            "row_index": idx,
            "participants": arms,
            "effectively_paired": len(arms) == len(peers)
            and all(
                arm["expected_criteria"] and not arm["effective_missing_criteria"]
                for arm in arms.values()
            ),
            "fully_paired": len(arms) == len(peers)
            and all(
                arm["expected_criteria"] and arm["state"] == "complete" for arm in arms.values()
            ),
        }
        for idx, arms in rows.items()
    ], (args.offset + len(page) if args.offset + len(page) < len(cases) else None)


class RepairCells(Arguments):
    run: EvaluationRunID
    row_index: int = Field(ge=0)
    mode: Literal["regrade", "regenerate_missing"] = "regrade"


def repair_plan(caller, args):
    run = (
        EvalRun.objects.select_related("cell__dataset")
        .filter(pk=args.run, project=caller.project)
        .first()
    )
    if not run or not run.cell_id or run.repair_source_id or run.status not in EvalRun.TERMINAL:
        raise InputValidationError("Select an original terminal evaluation with a pinned version")
    partition_plans.refuse_sealed([run.cell])
    if args.row_index not in expected_indices(run):
        raise InputValidationError("The row is outside the frozen evaluation selection")
    prediction = run.rows.filter(row_index=args.row_index).first()
    metrics = (
        run.scores.filter(source_id=f"{run.cell_id}:{args.row_index}")
        .values_list("metrics", flat=True)
        .first()
        or {}
    )
    criteria = missing_criteria(run, metrics)
    if not criteria:
        raise InputValidationError("Every criterion already has a score")
    usable = (
        prediction is not None
        and prediction.output is not None
        and not prediction.degraded
        and not prediction.error
    )
    if args.mode == "regrade" and not usable:
        raise InputValidationError("No usable retained prediction for this row")
    if args.mode == "regenerate_missing" and (usable or run.mode != EvalRun.Mode.GENERATE):
        raise InputValidationError("Only a missing generated prediction may be regenerated")
    plan = {
        "run": str(run.pk),
        "cell": str(run.cell_id),
        "cell_fingerprint": run.cell.fingerprint,
        "row_index": args.row_index,
        "mode": args.mode,
        "criteria": criteria,
        "generation_fingerprint": context_graph.fingerprint(
            [run.resolved_model, run.params, run.mode]
        ),
        "judge_fingerprint": context_graph.fingerprint(run.judge_context),
        "prediction_fingerprint": context_graph.fingerprint(prediction.output) if usable else None,
    }
    return {"plan": {**plan, "fingerprint": context_graph.fingerprint(plan)}}


def start_repair(action):
    task = action.run.task
    tasks.require_active(task)
    budgets.require_compute_allowance(task, action)
    if (
        task.grant.get("operations") is not None
        and action.operation not in task.grant["operations"]
    ):
        raise InputValidationError("Evaluation repair authority has ended")
    args = RepairCells.model_validate(action.arguments["validated_parameters"])
    source = (
        EvalRun.objects.select_for_update(of=("self",))
        .select_related("project", "dataset", "cell", "model_ref", "eval_set")
        .get(project=task.project, pk=args.run)
    )
    plan = repair_plan(Caller(task.project, task.event.created_at, task=task), args)["plan"]
    if plan != action.result["plan"]:
        raise InputValidationError("Evaluation evidence changed after the repair proposal")
    repair = source.repairs.filter(repair_row=args.row_index).first()
    reused = repair is not None
    if repair is None:
        try:
            row_store.verify(source.cell)
        except row_store.RowStoreError as exc:
            raise InputValidationError("The exact evaluation source is unavailable") from exc
        try:
            require_credits(task.project)
            repair = runs.repair_row(
                source,
                args.row_index,
                regenerate=args.mode == "regenerate_missing",
                request_key=EVALUATION.request_key(action.pk),
                user=task.created_by,
                matrix=plan["criteria"],
            )
        except (PaymentRequired, runs.RunError) as exc:
            raise InputValidationError(
                "Repair admission failed under the current evaluation contract"
            ) from exc
    action.result = {
        **action.result,
        "state": "submitted",
        "group": str(repair.group),
        "runs": [str(repair.pk)],
    }
    action.save(update_fields=["result"])

    if reused and (repair.request_key or "").startswith(EVALUATION.request_prefix):
        owner = AgentAction.objects.get(
            pk=repair.request_key[len(EVALUATION.request_prefix) :],
            run__task__project_id=task.project_id,
        )
        action.native_owner_id = owner.native_owner_id or owner.pk
    native_lifecycle.bind(action, observer=reused)


def group_score_rows(cell_id, peers, args):
    participants = {peer.pk: peer for peer in peers}
    source = EvalRunRow.objects.filter(run_id__in=participants)
    page = list(
        source.order_by("row_index")
        .values_list("row_index", flat=True)
        .distinct()[args.offset : args.offset + args.limit + 1]
    )
    indices = page[: args.limit]
    keys = {index: f"{cell_id}:{index}" for index in indices}
    scores = {
        (pk, key): score
        for pk, key, score in EvalScore.objects.filter(
            run_id__in=participants, source_id__in=keys.values()
        ).values_list("run_id", "source_id", "score")
    }
    rows = {index: {} for index in indices}
    for pk, index, state, served in source.filter(row_index__in=indices).values_list(
        "run_id", "row_index", "state", "metadata__served_models"
    ):
        rows[index][EVALUATION.reference(pk)] = {
            "state": state,
            "score": scores.get((pk, keys[index])),
            "served_models": served if participants[pk].mode == EvalRun.Mode.GENERATE else None,
        }
    return [
        {"row_index": index, "participants": arms} for index, arms in rows.items()
    ], args.offset + args.limit if len(page) > args.limit else None


def detailed_score_rows(run, args):
    page = list(
        run.rows.order_by("row_index").values(
            "row_index",
            "state",
            "source_trace_id",
            "metadata__served_models",
            "metadata__steps",
            "error",
            "score_error",
            "degraded",
            "degraded_reason",
        )[args.offset : args.offset + args.limit + 1]
    )
    members = {f"{run.cell_id}:{r['row_index']}": r for r in page[: args.limit]}
    measured = {
        key: {
            "score": score,
            "metrics": {
                name: {
                    "score": metric.get("score"),
                    "error": trace_payloads.scrub((metric.get("error") or "")[:300]),
                    "verdict": metric.get("verdict"),
                    "grade_validity": grade_validity(metric),
                    "reason": trace_payloads.scrub((metric.get("reason") or "")[:500]),
                    **({"grader": metric["grader"]} if metric.get("grader") else {}),
                }
                for name, metric in metrics.items()
            },
        }
        for key, score, metrics in run.scores.filter(source_id__in=members).values_list(
            "source_id", "score", "metrics"
        )
    }
    rows = [
        {
            **{k: row[k] for k in ("row_index", "state", "source_trace_id", "degraded")},
            "error": trace_payloads.scrub((row["error"] or "")[:300]),
            "score_error": trace_payloads.scrub((row["score_error"] or "")[:300]),
            "served_models": row["metadata__served_models"]
            if run.mode == EvalRun.Mode.GENERATE
            else None,
            "generation_steps": row["metadata__steps"]
            if run.mode == EvalRun.Mode.GENERATE
            else None,
            "degraded_reason": trace_payloads.scrub((row["degraded_reason"] or "")[:300]),
            **measured.get(key, {"score": None, "metrics": {}}),
        }
        for key, row in members.items()
    ]
    return rows, args.offset + args.limit if len(page) > args.limit else None


def definition(task, action, args):
    if (
        len(args.models) > 1
        and task.grant.get("deliverable") == "product_verdict"
        and not args.workload
    ):
        raise InputValidationError(
            "Supply the verified workload receipt before comparing models for a product verdict"
        )
    cell = (
        Cell.objects.select_related("dataset")
        .filter(pk=args.cell, dataset__project_id=task.project_id, state="ok")
        .first()
    )
    if cell is None:
        raise InputValidationError("Select an available dataset version in this project")
    partition_plans.refuse_sealed([cell])
    if len({product_comparisons.catalogue_route(model) for model in args.models}) != len(
        args.models
    ):
        raise InputValidationError("Select distinct evaluation targets")
    if args.output_tokens is not None and not args.models:
        raise InputValidationError("An output token limit requires model targets")
    if args.generation_strategy != "replay" and not args.models:
        raise InputValidationError("A generation strategy requires model targets")
    if args.grading_reference == "criteria_only" and not args.models:
        raise InputValidationError("Criteria-only generation requires model targets")
    targets = args.models
    workload_source = None
    captured_reference = None
    if args.workload:
        workload_source, observed = product_comparisons.observed_baseline(task, args.workload)
        baseline = product_comparisons.catalogue_route(observed)
        routes = [product_comparisons.catalogue_route(model) for model in targets]
        if len(routes) != 2 or len(set(routes)) != 2 or baseline not in routes:
            raise InputValidationError("Select the observed incumbent and one distinct challenger")
        targets = sorted(
            targets, key=lambda model: product_comparisons.catalogue_route(model) != baseline
        )
    elif len(targets) > 1:
        observed = product_comparisons.capture_baseline(task, cell)
        if observed in {product_comparisons.catalogue_route(model) for model in targets}:
            captured_reference = observed
            targets = sorted(
                targets, key=lambda model: product_comparisons.catalogue_route(model) != observed
            )
    params = (
        {"params": {"generation_strategy": args.generation_strategy}}
        if args.generation_strategy != "replay"
        else {}
    )
    if args.grading_reference == "criteria_only":
        params.setdefault("params", {})["grading_reference"] = args.grading_reference
    payload = {
        "project": str(task.project_id),
        "name": args.name,
        "eval_set": str(args.eval_set),
        "dataset": str(cell.dataset_id),
        "cell": str(cell.pk),
        "max_items": args.max_items,
        "judge_model": args.judge_model
        or (default_judge_model() if args.grading_reference == "criteria_only" else ""),
        "targets": [
            {
                "mode": "generate",
                "model_name": model,
                "label": model,
                "is_baseline": i == 0,
                **params,
                **({"output_tokens": args.output_tokens} if args.output_tokens else {}),
            }
            for i, model in enumerate(targets)
        ]
        or [{"mode": "recorded", "label": "Recorded outputs"}],
    }
    serializer = EvalRunCreateSerializer(
        data={**payload, "request_key": EVALUATION.request_key(action.pk)},
        context={"request": SimpleNamespace(user=task.created_by)},
    )
    if not serializer.is_valid():
        if "dataset" in serializer.errors and args.models:
            supervised = use.generation_readiness(cell)
            remedy = (
                "This cell supports expected_output. Keep the original grading reference for matched comparisons."
                if args.grading_reference == "criteria_only" and supervised["ok"]
                else "Inspect this cell with inspect_dataset_contract consumer=model_eval. If no compatible version exists, request Data preparation."
            )
            raise InputValidationError(
                f"Dataset rejected for {args.grading_reference}: {str(serializer.errors['dataset'][0])[:900]}. {remedy}"
            )
        raise InputValidationError(
            "Evaluation request rejected: "
            + json.dumps(serializer.errors, ensure_ascii=False)[:1500]
        )
    matrix = serializer.matrix()
    if not matrix:
        raise InputValidationError("The grading suite has no enabled criteria")
    plan = {
        "request": payload,
        "cell_fingerprint": cell.fingerprint,
        "criteria_fingerprint": context_graph.fingerprint(matrix),
    }
    if captured_reference:
        plan["comparison_reference"] = {"model": captured_reference, "basis": "captured_workload"}
    if workload_source is not None:
        plan["product_protocol"] = product_comparisons.direct_protocol(
            task,
            source=workload_source,
            cell=cell,
            suite=serializer.validated_data["eval_set"],
            models=targets,
            minimum_gain=args.minimum_gain,
            max_items=args.max_items,
            generation_strategy=args.generation_strategy,
            grading_reference=args.grading_reference,
            rubric_model=payload["judge_model"]
            if args.grading_reference == "criteria_only"
            else "",
        )
    if args.replicate != 1:
        plan["replicate"] = args.replicate
    return serializer, {**plan, "fingerprint": context_graph.fingerprint(plan)}, matrix


def propose(caller, args):
    _, plan, _ = definition(caller.task, caller.action, args)
    return {"plan": plan}


def execution_identity(plan):
    return context_graph.fingerprint(
        {
            **{k: v for k, v in plan.items() if k not in {"request", "fingerprint"}},
            "request": {k: v for k, v in plan["request"].items() if k != "name"},
        }
    )


def start(action):
    task = action.run.task
    tasks.require_active(task)
    budgets.require_compute_allowance(task, action)
    allowed = task.grant.get("operations")
    if allowed is not None and action.operation not in allowed:
        raise InputValidationError("Evaluation authority has ended")
    args = Evaluate.model_validate(action.arguments["validated_parameters"])
    serializer, plan, matrix = definition(task, action, args)
    if plan != action.result["plan"]:
        raise InputValidationError("The dataset or evaluator changed after this proposal")
    # commit_action serializes admissions under the project lock.
    identity = execution_identity(plan)
    candidates = (
        AgentAction.objects.filter(
            run__task__objective_record_id=task.objective_record_id,
            operation="evaluate",
            result__plan__cell_fingerprint=plan["cell_fingerprint"],
            result__plan__criteria_fingerprint=plan["criteria_fingerprint"],
            result__has_key="group",
        )
        .exclude(pk=action.pk)
        .only("id", "result")
        .order_by("created_at")
    )
    prior = next(
        (entry for entry in candidates if execution_identity(entry.result["plan"]) == identity),
        None,
    )
    if prior:
        action.native_owner_id = prior.native_owner_id or prior.pk
        dispatch = {
            "owner": prior.result.get("owner", str(prior.pk)),
            "group": prior.result["group"],
            "runs": prior.result["runs"],
        }
    else:
        try:
            created = serializer.save(
                gate=require_credits, triggered_by=task.created_by, expected_matrix=matrix
            )
        except (PaymentRequired, ValidationError, runs.RunError) as exc:
            raise InputValidationError(
                "The evaluation could not be admitted under the current configuration and credit balance"
            ) from exc
        dispatch = {"group": str(created["group"]), "runs": [str(r.pk) for r in created["runs"]]}
    action.result = {
        **action.result,
        "state": "submitted",
        **dispatch,
    }
    action.save(update_fields=["result"])


def owned(action):
    return EvalRun.objects.filter(
        project_id=action.run.task.project_id,
        group=action.result["group"],
        pk__in=action.result["runs"],
    )


def observed_records(action):
    query = owned(action).select_related("cell", "model_ref").order_by("pk")
    if "product_protocol" in action.result["plan"]:
        query = query.prefetch_related("rows", "scores")
    return list(query)


def settle(action):
    return observe_evaluation(action, observed_records(action))


def observe_evaluation(action, records):
    if any(r.status not in EvalRun.TERMINAL for r in records):
        return NativeObservation(state="running")
    if records and any(record.status == EvalRun.Status.CANCELLED for record in records):
        return NativeObservation(
            state="cancelled",
            cancellation_acknowledged=True,
            result={
                "state": "cancelled",
                "cancellation": {
                    "scope": "dispatch_and_publication",
                    "runs": [{"id": str(record.pk), "state": record.status} for record in records],
                },
            },
        )
    completed = (
        bool(records)
        and {str(r.pk) for r in records} == set(action.result["runs"])
        and all(r.status == EvalRun.Status.COMPLETED for r in records)
    )
    result = dict(action.result)
    if completed and action.operation == "repair_evaluation_cells":
        for record in records:
            metrics = (
                record.scores.filter(source_id=f"{record.cell_id}:{record.repair_row}")
                .values_list("metrics", flat=True)
                .first()
                or {}
            )
            missing = missing_criteria(record, metrics)
            if missing:
                completed = False
                result["missing_criteria"] = [criterion["name"] for criterion in missing]
    baseline = next((r for r in records if r.is_baseline), None)
    result = {
        **result,
        "state": "completed" if completed else "failed",
        "jobs": [
            {
                "run": str(r.pk),
                "target": r.label,
                "score": comparison.headline(r.summary),
                "rows": (r.summary or {}).get("rows"),
                "scored": (r.summary or {}).get("scored"),
                "state": r.status,
            }
            for r in records
        ],
        "comparisons": [
            comparison.compare(baseline, r)
            for r in records
            if completed and baseline and r.pk != baseline.pk
        ],
    }
    if "product_protocol" in action.result["plan"]:
        result["product_verdict"] = product_comparisons.direct_verdict(
            action.result["plan"], records
        )
    return NativeObservation(state="succeeded" if completed else "failed", result=result)


def cancel(action):
    for run in owned(action).exclude(status__in=EvalRun.TERMINAL):
        runs.cancel(run)
    return settle(action)


def outputs(result):
    jobs = result.get("jobs") or []
    if (
        result.get("state") == "completed"
        and jobs
        and all(
            j.get("score") is not None and j.get("rows") and j["rows"] == j.get("scored")
            for j in jobs
        )
    ):
        return {"execution": [EVALUATION.reference(pk) for pk in result["runs"]]}
    return {}


def check_acceptance(caller, action, request):
    records = observed_records(action)
    return check_evaluation_output(
        caller, action, request, records, observe_evaluation(action, records)
    )


def check_evaluation_output(caller, action, request, records, observed):
    evidence = outputs(observed.result)
    if request.validator == "product.comparison.v1":
        findings.require_read_scope(caller)
        findings.native_evidence(action, identity=evaluation_identity(action, records))
        if action.native_state != "succeeded" or observed.state != "succeeded" or not evidence:
            return findings.unavailable(
                "execution_incomplete", "The comparison lacks complete scored outputs"
            )
        product_comparisons.check_native_protocol(action, caller.project, consumer=caller.task)
        verdict = observed.result.get("product_verdict", {})
        if not verdict.get("paired_cases"):
            return findings.unavailable(
                "comparison_unavailable",
                verdict.get("reason", "The comparison has no verified paired cases"),
            )
        protocol = action.result["plan"]["product_protocol"]["fingerprint"]
        if request.validator_parameters.protocol_fingerprint not in (None, protocol):
            return findings.unavailable(
                "wrong_protocol", "The evidence uses a different comparison protocol"
            )
        if request.validator_parameters.require_improvement and verdict["verdict"] != "improved":
            return findings.CheckedEvidence(
                status="rejected",
                reasons=[
                    findings.AcceptanceReason(
                        code="improvement_unproven",
                        detail="The comparison did not establish an improvement",
                    )
                ],
            )
        reference = f"action:{action.pk}"
        return findings.CheckedEvidence(
            status="accepted",
            outputs=[reference],
            source_stamps=[
                findings.SourceStamp(
                    reference=reference,
                    fingerprint=context_graph.fingerprint(
                        {"protocol": protocol, "verdict": verdict}
                    ),
                )
            ],
            measurements=verdict,
        )
    return findings.completed_native(
        caller, action, request, observed, evidence, identity=evaluation_identity(action, records)
    )


def inspect_output(caller, action, reference):
    records = observed_records(action)
    observed = observe_evaluation(action, records)
    product = reference == f"action:{action.pk}"
    validator = "product.comparison.v1" if product else "execution.completed.v1"
    selection = findings.OutputSelection(
        validator=validator, references=[reference], validity="revalidate"
    )
    checked = check_evaluation_output(caller, action, selection, records, observed)
    if product:
        projection = {
            "protocol": action.result["plan"].get("product_protocol"),
            "verdict": observed.result.get("product_verdict"),
        }
    else:
        job = next(
            (
                item
                for item in observed.result.get("jobs", [])
                if reference == f"evaluation_run:{item['run']}"
            ),
            None,
        )
        if job is None:
            raise InputValidationError("Select one exact evaluated run")
        record = next(item for item in records if str(item.pk) == job["run"])
        projection = {
            **job,
            "source": str(record.cell_id),
            "source_fingerprint": record.cell.fingerprint if record.cell_id else None,
            "criteria": record.matrix,
            "protocol_fingerprint": action.result["plan"]
            .get("product_protocol", {})
            .get("fingerprint"),
        }
    return findings.inspected_output(reference, checked, projection)


def native_identity(action):
    return evaluation_identity(action, observed_records(action))


def evaluation_identity(action, records):
    if {str(row.pk) for row in records} != set(action.result["runs"]):
        raise InputValidationError("The retained evaluation participants are unavailable")
    return [
        native_lifecycle.reference(
            "evaluation_run",
            row,
            {
                "project": row.project_id,
                "request_fingerprint": row.request_fingerprint,
                "dataset": row.dataset_id,
                "cell": row.cell_id,
                "cell_fingerprint": row.cell.fingerprint if row.cell_id else None,
                "mode": row.mode,
                "judge_model": row.judge_model,
                "model_configuration": {
                    key: getattr(row.model_ref, key)
                    for key in ("provider", "model_id", "base_url", "api_key_ref", "params")
                }
                if row.model_ref_id
                else None,
                "model_ref": row.model_ref_id,
                "model_name": row.model_name,
                "params": row.params,
                "matrix": row.matrix,
                "judge_context": row.judge_context,
                "max_items": row.max_items,
                "sampling": row.sampling,
                "repair_source": row.repair_source_id,
                "repair_row": row.repair_row,
                "selected_indices": row.selected_indices,
                "group": row.group,
                "is_baseline": row.is_baseline,
            },
            request_key=row.request_key,
        )
        for row in records
    ]


OPERATIONS = (
    Operation(
        "repair_evaluation_cells",
        "Repair missing grades for one frozen participant and case. Regrade the retained prediction by default. Regenerating a missing prediction is an explicit compute operation. Original rows and scores remain immutable.",
        RepairCells,
        repair_plan,
        EvaluationPlan,
        "propose",
        "bot",
        start_action=start_repair,
        execution="async",
        native_identity=native_identity,
        acceptance_validators=("execution.completed.v1",),
        check_acceptance=check_acceptance,
        inspect_output=inspect_output,
        cancellation="cooperative",
        settle_action=settle,
        completion_event=True,
        cancel_action=cancel,
        output_kinds=("execution",),
        outputs=outputs,
        native_record=EVALUATION,
        receipt_fields=("state", "group", "runs", "jobs"),
        evidence_fields=("state", "group", "jobs"),
    ),
    Operation(
        "inspect_evaluation_scores",
        "Find saved results with read_project_records kind=evaluation_run, query=<candidate model ID>. Reuse matching cases and criteria unless a fresh run was requested. Use view=group to compare every participant by case with provider identities and criteria fingerprints. Use view=coverage for expected cases, missing criteria and linked repairs. The detailed view includes grading evidence. Recorded outputs have no generation attribution.",
        ScorePage,
        scores,
        Scores,
        project_saved_read=cell_read,
        acceptance_validators=("receipt.read.v1",),
        check_acceptance=check_scores,
        inspection_stamps=findings.read_inspection_stamps,
        receipt_fields=(
            "run",
            "reference",
            "cell",
            "fingerprint",
            "mode",
            "requested_model",
            "group",
            "eval_set",
            "read_criteria",
            "read_group",
            "grading_criteria",
            "next_criteria_offset",
            "criteria_fingerprint",
            "grading",
            "state",
            "score_summary",
            "participants",
            "next_offset",
        ),
        evidence_fields=(
            "reference",
            "requested_model",
            "group",
            "cell",
            "criteria_fingerprint",
            "state",
            "score_summary",
        ),
        receipt_collection="rows",
    ),
    Operation(
        "evaluate",
        "Reuse the grading reference and strategy from inspect_evaluation_scores for matched cases. With workload, require comparison_partition.eligible and matching sessions first. For new cells check inspect_dataset_contract consumer=model_eval. Use expected_output for supervised rows. Only use criteria_only with criteria_eval.ok, single_completion and a self-contained rubric.",
        Evaluate,
        propose,
        EvaluationPlan,
        "propose",
        "bot",
        receipt_fields=("state", "decision", "group", "runs", "jobs", "comparisons"),
        evidence_fields=("state", "group", "jobs", "comparisons"),
        start_action=start,
        execution="async",
        native_identity=native_identity,
        acceptance_validators=("execution.completed.v1", "product.comparison.v1"),
        check_acceptance=check_acceptance,
        inspect_output=inspect_output,
        cancellation="cooperative",
        output_kinds=("execution",),
        outputs=outputs,
        native_record=EVALUATION,
        settle_action=settle,
        completion_event=True,
        cancel_action=cancel,
    ),
)


def require_authority(run):
    if not (run.request_key or "").startswith(EVALUATION.request_prefix):
        return
    action = (
        AgentAction.objects.select_related("run__task")
        .filter(
            pk=run.request_key[len(EVALUATION.request_prefix) :],
            run__task__project_id=run.project_id,
            operation__in=["evaluate", "repair_evaluation_cells"],
        )
        .first()
    )
    if action is None:
        raise InputValidationError("The evaluation's retained owner is unavailable")
    native_lifecycle.require_authority(
        action, {"kind": "evaluation_run", "id": str(run.pk), "request_key": run.request_key}
    )
