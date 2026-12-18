"""Verify paired model results against a frozen product cohort."""

import json
import math
from collections import Counter

from overbae.core import model_registry
from overbae.core.errors import InputValidationError
from overbae.innermind.metrics import grade_validity, mean_of
from overbae.models import (
    AgentAction,
    AgentWorkflowInvocation,
    Cell,
    DataPartitionMember,
    EvalRun,
    EvalSet,
    PredictionEvaluation,
    ResearchAction,
    WorkshopAction,
)
from overbae.services import context_graph, experiment_assets, research_experiments
from overbae.services.agents import receipts
from overbae.services.datasets import lineage, preparation, rows


def catalogue_route(identifier):
    # Only an exact registered name can stand for its provider route. Dated releases stay distinct.
    entry = model_registry.MODELS_BY_NAME.get(identifier)
    return entry.slug if entry and entry.slug else identifier


def observed_baseline(task, workload):
    source = receipts.evidence_source(
        task, receipts.accessible(task, workload, operation="inspect_workload")
    )
    if (
        task.grant.get("operations") is not None
        and "inspect_workload" not in task.grant["operations"]
    ):
        raise InputValidationError("The workload source is outside the current grant")
    return source, baseline_from(source)


def baseline_from(source):
    population = source.retained.get("requests", [])
    routes = source.result.get("requests_by_served_model", {})
    if (
        not source.result.get("request_count")
        and population
        and source.result.get("trace_baseline_model")
    ):
        model = source.result["trace_baseline_model"]
        if not source.result.get("stage") or source.result.get("trace_baseline_basis") not in {
            "role_operation_provider",
            "provider_response",
        }:
            raise InputValidationError(
                "Tagged model calls describe a stage. Select an observed provider stage or read request delivery attribution."
            )
        return model
    if not source.result.get("baseline_verified") or len(routes) != 1 or not population:
        raise InputValidationError(
            "A complete single-route cohort with verified serving receipts is required"
        )
    (incumbent,) = routes
    return incumbent


def model_captures(cell):
    return AgentAction.objects.filter(
        run__task__project_id=cell.dataset.project_id,
        operation="capture_selection",
        state="succeeded",
        result__state="captured",
        result__cell=str(cell.pk),
        result__fingerprint=cell.fingerprint,
        result__plan__has_key="model_actions",
    )


def authorized_capture(cell):
    return (
        model_captures(cell).exists()
        or WorkshopAction.objects.filter(
            task__project_id=cell.dataset.project_id,
            name="capture_workload_cases",
            state="completed",
            result__cell=str(cell.pk),
            result__fingerprint=cell.fingerprint,
            receipt__dataset=str(cell.dataset_id),
            receipt__has_key="model_actions",
        ).exists()
    )


def capture_baseline(task, cell):
    try:
        origin = trace_source(cell) if cell.position else cell
        plan = model_captures(origin).values_list("result__plan", flat=True).first()
        if not plan or not plan.get("selection"):
            return None
        sources = plan.get("selections") or [plan["selection"]]
        models = {catalogue_route(observed_baseline(task, source)[1]) for source in sources}
    except InputValidationError:
        return None
    return next(iter(models)) if len(models) == 1 else None


def trace_source(cell):
    if cell.position == 0 and (cell.dataset.source_kind == "traces" or authorized_capture(cell)):
        return cell
    ancestry = preparation.lineage(cell)
    roots = ancestry["source_cells"]
    if (
        ancestry["status"] == "resolved_links"
        and len(roots) == 1
        and roots[0]["certainty"] == "retained"
    ):
        root = (
            Cell.objects.select_related("dataset")
            .filter(
                pk=roots[0]["cell"],
                dataset__project_id=cell.dataset.project_id,
                position=0,
                state="ok",
                fingerprint=roots[0]["fingerprint"],
            )
            .first()
        )
        if root is not None and (root.dataset.source_kind == "traces" or authorized_capture(root)):
            return root
    raise InputValidationError(
        "The held-out cases need verified ancestry to original product traces"
    )


def observed_cases(member, population):
    origin = trace_source(member.plan.source_cell)
    cell = member.cell
    counts = Counter(r["trace_id"] for r in population)
    calls = {(r["trace_id"], r["action"]) for r in population if "action" in r}
    invocation_sessions = {r["action"]: r["assignment"] for r in population if "assignment" in r}
    frozen_inputs = {}
    if calls and not authorized_capture(origin):
        raise InputValidationError(
            "Capture the role-scoped model calls before partitioning their inputs"
        )
    sessions = set()
    cases = []
    try:
        rows.verify(cell)
        rows.verify(origin)
        original = {
            (r.source_trace_id, r.extra["conversation_id"])
            for r in rows.iter_rows(origin)
            if isinstance(r.extra.get("conversation_id"), str)
        }
        if calls:
            frozen_inputs = {
                (r.source_trace_id, r.extra.get("source_model_action")): context_graph.fingerprint(
                    r.input
                )
                for r in rows.iter_rows(origin)
            }
        for row, keys in zip(rows.iter_rows(cell), lineage.stream(cell), strict=True):
            if calls:
                action_id = row.extra.get("source_model_action")
                key = (row.source_trace_id, action_id)
                session = row.extra.get("conversation_id")
                if (
                    key not in calls
                    or key not in frozen_inputs
                    or frozen_inputs[key] != context_graph.fingerprint(row.input)
                    or (key[0], session) not in original
                    or not session
                    or session in sessions
                    or ("conversation_id", json.dumps(session)) not in keys
                    or session != invocation_sessions.get(action_id)
                ):
                    raise InputValidationError(
                        "Each scoped case needs its original input and distinct observed assignment"
                    )
                sessions.add(session)
                cases.append(
                    {
                        "index": row.index,
                        "trace_id": key[0],
                        "session": session,
                        "model_action": action_id,
                    }
                )
                continue
            traces = {value for key, value in keys if key == "trace_id"}
            groups = {value for key, value in keys if key == "conversation_id"}
            if len(traces) != 1 or len(groups) != 1:
                raise InputValidationError("Each held-out case needs one source trace and session")
            trace = json.loads(traces.pop())
            session = json.loads(groups.pop())
            if (
                not isinstance(trace, str)
                or not isinstance(session, str)
                or not session
                or (trace, session) not in original
                or counts[trace] != 1
                or session in sessions
                or (row.source_trace_id and row.source_trace_id != trace)
                or (row.extra.get("conversation_id") and row.extra["conversation_id"] != session)
            ):
                raise InputValidationError(
                    "The case does not resolve to a distinct observed product session"
                )
            sessions.add(session)
            cases.append({"index": row.index, "trace_id": trace, "session": session})
    except InputValidationError:
        raise
    except (OSError, rows.RowStoreError, ValueError) as error:
        raise InputValidationError(
            "The source or held-out dataset bytes could not be verified"
        ) from error
    return cases


def held_out_member(project, cell_id):
    member = (
        DataPartitionMember.objects.select_related("plan__source_cell__dataset", "cell__dataset")
        .filter(
            plan__project=project,
            plan__state="completed",
            role__in=["calibration", "final"],
            cell_id=cell_id,
        )
        .first()
    )
    if not member or member.plan.source_fingerprint != member.plan.source_cell.fingerprint:
        raise InputValidationError(
            "Choose a held-out partition with its original source fingerprint. "
            "Use partition_dataset on the captured, graded source with group_by including conversation_id, "
            "and select its calibration member for repeatable development comparisons. "
            "Retain the original request and grading target."
        )
    if member.plan.report.get("overlap", {}).get("content_and_declared_groups") != 0:
        raise InputValidationError("Missing verified partition overlap check")
    if not member.plan.report.get("assignments_sha256"):
        raise InputValidationError("The partition is missing its immutable assignment manifest")
    return member


def comparison_partition(project, cell_id):
    try:
        member = held_out_member(project, cell_id)
    except InputValidationError as error:
        return {"eligible": False, "reason": str(error.detail)}
    return {
        "eligible": True,
        "role": member.role,
        "partition": str(member.plan_id),
        "requires": "Verify all cases against the observed workload.",
    }


def cohort(task, cell_id, population):
    member = held_out_member(task.project, cell_id)
    cases = observed_cases(member, population)
    if not cases:
        raise InputValidationError("The held-out comparison has no cases")
    return member, cases


def prepare(task, revision, parameters, workload, minimum_gain):
    source, incumbent = observed_baseline(task, workload)
    population = source.retained["requests"]
    document = research_experiments.inline_models(revision.document)
    if any(
        n["kind"] not in {"data", "model", "suite", "predict", "evaluate", "compare"}
        for n in document["nodes"]
    ):
        raise InputValidationError("The scoped comparison supports prediction and grading only")
    models = [
        experiment_assets.get(task.project, n["config"]["model"]["asset"], "candidate")
        for n in document["nodes"]
        if n["kind"] == "predict" and n["config"].get("model", {}).get("asset")
    ]
    by_route = {
        catalogue_route(m.definition.get("model")): m
        for m in models
        if m.definition.get("kind") == "catalogue"
    }
    if len(models) != 2 or len(by_route) != 2 or catalogue_route(incumbent) not in by_route:
        raise InputValidationError(
            f"Expected the observed incumbent {incumbent} and one distinct catalogue challenger. "
            f"The selected revision has {len(models)} candidates with routes {sorted(by_route)}."
        )
    suites = [
        experiment_assets.get(task.project, n["config"]["asset"], "suite")
        for n in document["nodes"]
        if n["kind"] == "suite" and n["config"].get("asset")
    ]
    if len(suites) != 1:
        raise InputValidationError("Choose a comparison with one pinned grading suite")
    capability = source.result.get("capability")
    suite = (
        EvalSet.objects.filter(project=task.project, pk=suites[0].definition["eval_set"])
        .select_related("capability")
        .first()
    )
    if (
        not capability
        or not suite
        or not suite.capability_id
        or capability not in {str(suite.capability_id), suite.capability.slug}
        or suite.matrix_snapshot() != suites[0].definition["matrix"]
    ):
        raise InputValidationError(
            "The pinned grading suite must measure the selected product capability"
        )
    member, cases = cohort(task, parameters.get("cell"), population)
    cell = member.cell
    (challenger,) = set(by_route) - {catalogue_route(incumbent)}
    by_route[incumbent] = by_route.pop(catalogue_route(incumbent))
    spec = {
        "workload_action": str(source.pk),
        "baseline_basis": "request_boundary"
        if source.result.get("baseline_verified")
        else source.result.get("trace_baseline_basis"),
        "population": context_graph.fingerprint(population),
        "service": source.result["service"],
        "stage": source.result["stage"],
        "capability": capability,
        "start": source.result["start"],
        "end": source.result["end"],
        "incumbent": incumbent,
        "challenger": challenger,
        "candidates": {route: str(asset.pk) for route, asset in by_route.items()},
        "revision": str(revision.pk),
        "definition": revision.fingerprint,
        "cell": str(cell.pk),
        "cell_fingerprint": cell.fingerprint,
        "partition": str(member.plan_id),
        "partition_manifest": member.plan.report["assignments_sha256"],
        "cases": context_graph.fingerprint(cases),
        "case_count": len(cases),
        "suite": suites[0].fingerprint,
        "metric": "mean_paired_score",
        "minimum_gain": minimum_gain,
        "interval": "paired_hoeffding_95",
    }
    return {**spec, "fingerprint": context_graph.fingerprint(spec)}


def inconclusive(reason):
    return {"verdict": "inconclusive", "reason": reason}


def verdict(invocation):
    spec = invocation.plan.get("product_protocol")
    if not spec:
        return inconclusive(
            "No product cohort and comparison protocol were frozen before execution"
        )
    if not invocation.execution_id or invocation.execution.state != "completed":
        return inconclusive("The approved comparison has no completed execution")
    protocol = {k: v for k, v in spec.items() if k != "fingerprint"}
    if context_graph.fingerprint(protocol) != spec["fingerprint"] or spec["revision"] != str(
        invocation.revision_id
    ):
        return inconclusive("The protocol differs from the pinned workflow")
    runs = list(
        PredictionEvaluation.objects.filter(
            assignment=invocation.execution, run__project_id=invocation.task.project_id
        ).select_related("run", "suite", "prediction_set__cell", "prediction_set__candidate")
    )
    if len(runs) != 2:
        return inconclusive("Two evaluation runs from the approved execution are required")
    measured = {}
    references = {}
    actions = ResearchAction.objects.filter(
        agent__assignment=invocation.execution, tool="prediction_model"
    )
    calls = {
        str(pk): (state, (usage or {}).get("served_model"), arguments.get("attempt"))
        for pk, state, usage, arguments in actions.values_list("pk", "state", "usage", "arguments")
    }
    for evaluation in runs:
        pred = evaluation.prediction_set
        route = next(
            (
                route
                for route, asset in spec["candidates"].items()
                if asset == str(pred.candidate_id)
            ),
            None,
        )
        if (
            route is None
            or catalogue_route(pred.candidate.definition.get("model")) != catalogue_route(route)
            or str(pred.cell_id) != spec["cell"]
            or pred.cell.fingerprint != spec["cell_fingerprint"]
            or evaluation.suite.fingerprint != spec["suite"]
            or evaluation.run.status != "completed"
            or pred.state != "completed"
        ):
            return inconclusive(
                "Candidate, dataset, grader or completion differs from the approved protocol"
            )
        scores = dict(evaluation.run.scores.values_list("source_id", "score"))
        if (
            evaluation.run.rows.filter(degraded=True).exists()
            or evaluation.run.rows.exclude(error="", score_error="").exists()
        ):
            return inconclusive("A measured case has an execution or grading error")
        values = {}
        for row in pred.rows.prefetch_related("attempts"):
            completed = [a for a in row.attempts.all() if a.state == "completed"]
            score = scores.get(f"{pred.cell_id}:{row.index}")
            if (
                len(completed) != 1
                or row.state != "completed"
                or score is None
                or not 0 <= score <= 1
            ):
                return inconclusive("Missing complete paired predictions and bounded grader scores")
            attempt = completed[0]
            ids = attempt.receipt.get("model_actions", [])
            if not ids or any(calls.get(i) != ("completed", route, str(attempt.pk)) for i in ids):
                return inconclusive("The provider receipts do not verify the frozen served route")
            values[(row.index, row.input_digest)] = score
        measured[route] = values
        references[route] = str(evaluation.run_id)
    baseline = measured.get(spec["incumbent"], {})
    candidate = measured.get(spec["challenger"], {})
    if not baseline or baseline.keys() != candidate.keys() or len(baseline) != spec["case_count"]:
        return inconclusive("The approved cases did not produce complete matching input pairs")
    return paired_verdict(spec, baseline, candidate, references)


def paired_verdict(spec, baseline, candidate, references):
    delta = sum(candidate[k] - baseline[k] for k in baseline) / len(baseline)
    # Each independent session contributes one paired difference in [-1, 1].
    radius = math.sqrt(2 * math.log(40) / len(baseline))
    lower, upper = max(-1, delta - radius), min(1, delta + radius)
    return {
        "verdict": "improved" if lower > spec["minimum_gain"] else "inconclusive",
        "scope": "held_out_sessions",
        "service": spec["service"],
        "stage": spec["stage"],
        "capability": spec["capability"],
        "incumbent": spec["incumbent"],
        "challenger": spec["challenger"],
        "cell": spec["cell"],
        "paired_cases": len(baseline),
        "mean_difference": delta,
        "interval_95": [lower, upper],
        "minimum_gain": spec["minimum_gain"],
        "protocol": spec["fingerprint"],
        "evaluation_runs": references,
    }


def native_history(project):
    return (
        AgentAction.objects.filter(
            run__task__project=project,
            operation="evaluate",
            result__plan__has_key="product_protocol",
        )
        .exclude(result__has_key="owner")
        .select_related("run")
    )


def check_native_protocol(action, project, *, consumer=None):
    spec = action.result.get("plan", {}).get("product_protocol")
    if not spec or context_graph.fingerprint(
        {k: v for k, v in spec.items() if k != "fingerprint"}
    ) != spec.get("fingerprint"):
        raise InputValidationError("The retained comparison protocol cannot be verified")
    source = (
        AgentAction.objects.select_related("run__task")
        .filter(
            pk=spec.get("workload_action"),
            run__task__project=project,
            operation="inspect_workload",
            state="succeeded",
        )
        .first()
    )
    if source is None:
        raise InputValidationError("The pinned workload evidence is unavailable")
    if consumer:
        receipts.reachable(consumer, source.pk)
        names = consumer.grant.get("operations")
        if "read" not in consumer.grant.get("families", ()) or (
            names is not None and "inspect_workload" not in names
        ):
            raise InputValidationError("The pinned workload is outside the current read scope")
    population = source.retained.get("requests", [])
    if (
        context_graph.fingerprint(population) != spec.get("population")
        or catalogue_route(baseline_from(source)) != spec.get("incumbent")
        or any(
            source.result.get(key) != spec.get(key)
            for key in ("service", "stage", "capability", "start", "end")
        )
    ):
        raise InputValidationError("The comparison differs from its pinned workload")
    member, cases = cohort(action.run.task, spec["cell"], population)
    if (
        str(member.plan_id) != spec.get("partition")
        or member.plan.report.get("assignments_sha256") != spec.get("partition_manifest")
        or member.cell.fingerprint != spec.get("cell_fingerprint")
        or context_graph.fingerprint(cases) != spec.get("cases")
        or len(cases) != spec.get("case_count")
    ):
        raise InputValidationError("The comparison differs from its pinned held-out cases")
    return spec


def native_verdict(action, project, *, consumer=None):
    result = action.result
    if not result.get("group") or result.get("state") != "completed":
        return inconclusive("The reviewed evaluation jobs have not completed")
    try:
        check_native_protocol(action, project, consumer=consumer)
    except InputValidationError as error:
        return inconclusive(str(error))
    records = list(
        EvalRun.objects.filter(
            project=project,
            group=result["group"],
            request_key=f"agent-evaluation:{result.get('owner', action.pk)}",
        ).prefetch_related("rows", "scores")
    )
    if {str(r.pk) for r in records} != set(result["runs"]):
        return inconclusive("The reviewed jobs could not all be verified")
    return direct_verdict(result["plan"], records)


def historical_verdict(task, fingerprint):
    if (
        task.grant.get("operations") is not None
        and "inspect_product_comparisons" not in task.grant["operations"]
    ):
        raise InputValidationError("Comparison history is outside the task grant")
    action = (
        native_history(task.project)
        .filter(result__state="completed", result__plan__product_protocol__fingerprint=fingerprint)
        .order_by("-finished_at", "-pk")
        .first()
    )
    if action:
        protocol = action.result["plan"]["product_protocol"]
        return {
            **native_verdict(action, task.project),
            "basis": "prior_execution",
            "action": str(action.pk),
            "protocol": fingerprint,
            "start": protocol["start"],
            "end": protocol["end"],
        }
    matches = list(
        AgentWorkflowInvocation.objects.select_related("task", "execution", "revision").filter(
            task__project_id=task.project_id, plan__product_protocol__fingerprint=fingerprint
        )[:2]
    )
    if len(matches) != 1:
        return inconclusive(
            "The requested historical protocol does not resolve to one project invocation"
        )
    invocation = matches[0]
    protocol = invocation.plan["product_protocol"]
    return {
        **verdict(invocation),
        "basis": "prior_execution",
        "invocation": str(invocation.pk),
        "protocol": fingerprint,
        "start": protocol.get("start"),
        "end": protocol.get("end"),
    }


def direct_protocol(
    task,
    *,
    source,
    cell,
    suite,
    models,
    minimum_gain,
    max_items,
    generation_strategy="replay",
    grading_reference="expected_output",
    rubric_model="",
):
    routes = [catalogue_route(model) for model in models]
    capability = source.result.get("capability")
    role_scoped = source.result.get("trace_baseline_basis") == "role_operation_provider"
    if role_scoped and generation_strategy != "single_completion":
        raise InputValidationError("Use a single completion to compare the same role and operation")
    if not role_scoped and (
        not suite.capability_id
        or capability
        not in {
            str(suite.capability_id),
            suite.capability.slug,
        }
    ):
        raise InputValidationError("The grading suite must cover the observed capability")
    member, cases = cohort(task, cell.pk, source.retained["requests"])
    if len(cases) > max_items:
        raise InputValidationError("The approved row budget must cover every held-out case")
    spec = {
        **({"rubric_model": rubric_model} if rubric_model else {}),
        "workload_action": str(source.pk),
        "baseline_basis": "request_boundary"
        if source.result.get("baseline_verified")
        else source.result.get("trace_baseline_basis"),
        "population": context_graph.fingerprint(source.retained["requests"]),
        "service": source.result["service"],
        "stage": source.result["stage"],
        **(
            {"grading_reference": grading_reference}
            if grading_reference != "expected_output"
            else {}
        ),
        **({"generation_strategy": generation_strategy} if generation_strategy != "replay" else {}),
        "capability": capability,
        "start": source.result["start"],
        "end": source.result["end"],
        "incumbent": routes[0],
        "challenger": routes[1],
        "cell": str(cell.pk),
        "cell_fingerprint": cell.fingerprint,
        "partition": str(member.plan_id),
        "partition_manifest": member.plan.report["assignments_sha256"],
        "cases": context_graph.fingerprint(cases),
        "case_count": len(cases),
        "suite": context_graph.fingerprint(suite.matrix_snapshot()),
        "minimum_gain": minimum_gain,
        "metric": "mean_paired_score",
        "interval": "paired_hoeffding_95",
    }
    return {**spec, "fingerprint": context_graph.fingerprint(spec)}


def direct_verdict(plan, runs):
    spec = plan["product_protocol"]
    if len(runs) != 2 or {r.status for r in runs} != {"completed"}:
        return inconclusive("Two completed evaluation jobs are required")
    scores, references = {}, {}
    serving_judges = set()
    for run in runs:
        target = catalogue_route(run.model_name)
        if (
            target not in {spec["incumbent"], spec["challenger"]}
            or target in scores
            or (run.params or {}).get("grading_reference", "expected_output")
            != spec.get("grading_reference", "expected_output")
            or str(run.cell_id) != spec["cell"]
            or context_graph.fingerprint(run.matrix) != spec["suite"]
        ):
            return inconclusive(
                "The completed jobs differ from the reviewed data, models or criteria"
            )
        indexed = {}
        for row in run.rows.all():
            served = row.metadata.get("served_models", [])
            if (
                row.state != "done"
                or row.error
                or row.score_error
                or row.degraded
                or len(served) != row.metadata.get("steps")
                or not served
                or any(not model or catalogue_route(model) != target for model in served)
            ):
                return inconclusive("A held-out case lacks a successful, verified serving receipt")
            indexed[f"{run.cell_id}:{row.row_index}"] = row.row_index
        values = {}
        for retained in run.scores.all():
            source_id, score, metrics = retained.source_id, retained.score, retained.metrics
            if not metrics or set(metrics) != {row["name"] for row in run.matrix}:
                return inconclusive("The reviewed case lacks a required criterion score")
            if any(grade_validity(metric) != "verified" for metric in metrics.values()):
                return inconclusive(
                    "A criterion score cannot be verified from retained grading evidence"
                )
            measured = mean_of(metric["score"] for metric in metrics.values())
            if score is None or not math.isclose(score, measured, abs_tol=1e-6):
                return inconclusive(
                    "The case score differs from the mean of its frozen criterion scores"
                )
            if rubric_model := spec.get("rubric_model"):
                if run.judge_context.get("rubric_model") != rubric_model:
                    return inconclusive(
                        "The pinned judge or criterion coverage differs from the protocol"
                    )
                for metric in metrics.values():
                    grader = metric.get("grader") or {}
                    if (
                        metric.get("score") is None
                        or metric.get("error")
                        or grader.get("requested_model") != rubric_model
                        or not grader.get("served_model")
                    ):
                        return inconclusive(
                            "A required criterion lacks a measured grade from the pinned judge"
                        )
                    serving_judges.add(grader["served_model"])
            values[source_id] = score

        if (
            len(values) != spec["case_count"]
            or values.keys() != indexed.keys()
            or any(v is None or not 0 <= v <= 1 for v in values.values())
        ):
            return inconclusive("The reviewed cases lack complete bounded grader scores")
        scores[target], references[target] = values, str(run.pk)
    baseline, candidate = scores[spec["incumbent"]], scores[spec["challenger"]]
    if baseline.keys() != candidate.keys():
        return inconclusive("The jobs scored different cases")
    if len(serving_judges) > 1:
        return inconclusive(
            "The provider reported different grading models across the paired cases"
        )
    return paired_verdict(spec, baseline, candidate, references)
