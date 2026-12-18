from copy import deepcopy
from typing import Literal

from pydantic import Field
from rest_framework.exceptions import ValidationError

from modal_shared.decisions import DECISION_OBJECTIVES
from overbae.api.credit_gate import PaymentRequired, require_credits
from overbae.core.errors import DatasetError, InputValidationError
from overbae.models import (
    AgentAction,
    Cell,
    FinetuningJob,
    NativeEvaluationPlan,
)
from overbae.services import (
    context_graph,
    decision_providers,
    native_evaluation,
    research_evidence,
    research_model_catalog,
    training_cancellation,
    training_release,
)
from overbae.services.agents import budgets, findings, product_comparisons, tasks
from overbae.services.agents.contracts import NativeObservation
from overbae.services.agents.decisions import dispatch_authority
from overbae.services.datasets import lineage, partition_plans, rows, store, use
from overbae.services.finetuning_mcp import launch_finetune
from overbae.services.platform_operations import lifecycle as native_lifecycle
from overbae.services.platform_operations import records
from overbae.services.platform_operations.contracts import (
    ActionID,
    Arguments,
    CellID,
    NativeRecord,
    Operation,
    Result,
    TrainingRunID,
)
from overbae.services.recommendation import estimate_for_hyperparams
from overbae.services.training_contract import dataset_objective
from overbae.services.training_experiments import verified_output

TRAINING = NativeRecord(FinetuningJob, "finetune_job", "agent-training:")
CHECKPOINT = NativeRecord(NativeEvaluationPlan, "native_evaluation", "agent-checkpoint:")


class Train(Arguments):
    cell: CellID = Field(description="Published training dataset version")
    base_model: str = Field(
        min_length=1,
        max_length=255,
        description="Trainable catalogue ID used to initialize the candidate. The production comparison target is recorded separately by benchmark_checkpoint. Honor an explicitly requested foundation.",
    )
    epochs: int = Field(
        ge=1,
        le=10,
        description="Choose training exposure for the measured failure population, including synthetic variants.",
    )
    method: Literal["lora", "full"] = Field(
        default="lora",
        description="Training method supported by the chosen foundation and objective. Compare estimates against the independent evidence available.",
    )
    scale_rationale: str = Field(
        default="",
        max_length=1200,
        description="Measured failure scope, controls, label source and why this foundation and training exposure fit it.",
    )

    name: str = Field(min_length=1, max_length=200)


class TrainingProposal(Result):
    plan: dict


def training_population(cell):
    sessions, traces = set(), set()
    for keys in lineage.stream(cell):
        for key, value in keys:
            if key == "conversation_id":
                sessions.add(value)
            elif key == "trace_id":
                traces.add(value)
    fields = {column["name"] for column in cell.columns}
    generated = None
    if "synthetic" in fields:
        generated = 0
        for row in store.iter_rows(rows.frame_path(cell), columns=["synthetic"]):
            if type(row.get("synthetic")) is not bool:
                generated = None
                break
            generated += int(row["synthetic"])
    return {
        "rows": cell.rows,
        "linked_sessions": len(sessions),
        "linked_traces": len(traces),
        "declared_synthetic_rows": generated,
        **({"supervision": supervision} if (supervision := use.decision_supervision(cell)) else {}),
    }


def definition(project, args):
    cell = (
        Cell.objects.select_related("dataset")
        .filter(pk=args.cell, dataset__project=project, state="ok")
        .first()
    )
    if cell is None or not cell.fits("train")[0]:
        raise InputValidationError("Select a published training version in this project")
    partition_plans.refuse_sealed([cell])
    try:
        use.require_training_partition(cell)
    except DatasetError as exc:
        raise InputValidationError(str(exc)) from exc
    recipe = {
        "n_epochs": args.epochs,
        "training_type": {"type": "Lora" if args.method == "lora" else "Full"},
        **(
            {"pre_training_baseline": False}
            if dataset_objective(cell) in DECISION_OBJECTIVES
            else {}
        ),
    }
    try:
        estimate = estimate_for_hyperparams(
            str(cell.dataset_id),
            cell=cell,
            base_model=args.base_model,
            n_epochs=args.epochs,
            use_lora=args.method == "lora",
            validation_enabled=False,
            hyperparameters=recipe,
        )
        release = training_release.current()
    except ValueError as exc:
        raise InputValidationError(str(exc)) from exc
    plan = {
        "cell": str(cell.pk),
        "fingerprint_source": cell.fingerprint,
        "dataset": str(cell.dataset_id),
        "objective": dataset_objective(cell),
        "training_population": training_population(cell),
        "scale_rationale": args.scale_rationale,
        "model": args.base_model,
        "name": args.name,
        "recipe": recipe,
        "runtime": release,
        "estimate": estimate.get("cost_estimate"),
        "forecast": estimate.get("forecast"),
        "cost_coverage": "Training estimate only. Storage and evaluation are separate.",
    }
    return cell, {**plan, "fingerprint": context_graph.fingerprint(plan)}


def propose(caller, args):
    _, plan = definition(caller.project, args)
    return {"plan": plan}


def check_proposal(caller, action, request):
    from overbae.services.platform_operations import OPERATIONS  # Registry includes training.

    return findings.check_boundary(caller, OPERATIONS[action.operation], action, request)


def proposal_identity(plan):
    # A price refresh changes the observation time even when every rate is identical.
    terms = deepcopy(plan)
    terms.pop("fingerprint", None)
    forecast = terms.get("forecast") or {}
    if card := forecast.get("rate_card"):
        card.pop("fetched_at", None)
    return context_graph.fingerprint(terms)


def start(action):
    task = action.run.task
    tasks.require_active(task)
    budgets.require_compute_allowance(task, action)
    if (allowed := task.grant.get("operations")) is not None and action.operation not in allowed:
        raise InputValidationError("Training authority has ended")
    args = Train.model_validate(action.arguments["validated_parameters"])
    cell, plan = definition(task.project, args)
    if plan != action.result["plan"]:
        raise InputValidationError("Training data, quote or runtime changed. Request a fresh plan.")
    try:
        job = launch_finetune(
            user=task.created_by,
            project=task.project,
            admit_new_training=lambda: require_credits(task.project),
            request_key=TRAINING.request_key(action.pk),
            dataset=cell.dataset,
            cell=cell,
            capability=None,
            eval_dataset=None,
            eval_set=None,
            base_model=args.base_model,
            hyperparameters=plan["recipe"],
            name=args.name,
            use_case=task.objective,
            validation_enabled=False,
            validation_split_ratio=0.2,
            validation_dataset=None,
            split_method="random",
            group_id=str(action.pk),
            eval_incumbent_before=False,
            eval_model_before=False,
            eval_model_after=False,
            decision_job=plan["objective"] in DECISION_OBJECTIVES,
        )
    except (PaymentRequired, ValidationError) as exc:
        raise InputValidationError(f"Training admission refused: {exc.detail}") from exc
    action.result = {**action.result, "job": str(job.pk), "state": "submitted"}
    action.save(update_fields=["result"])


def require_submission_authority(job):
    prefix = TRAINING.request_prefix
    if not (job.request_key or "").startswith(prefix):
        return
    action = (
        AgentAction.objects.select_related("run__task")
        .filter(
            dispatch_authority(),
            pk=job.request_key[len(prefix) :],
            operation="train_model",
            run__task__project_id=job.project_id,
        )
        .first()
    )
    if action is None or action.result.get("job") != str(job.pk):
        raise InputValidationError("The training job has no active agent approval")
    task = action.run.task
    native_lifecycle.require_authority(
        action, {"kind": "training_run", "id": str(job.pk), "request_key": job.request_key}
    )
    if (allowed := task.grant.get("operations")) is not None and action.operation not in allowed:
        raise InputValidationError("Training authority has ended")
    requested_context = (
        job.requested_configuration.get("configuration", {})
        .get("hyperparameters", {})
        .get("context_length")
    )
    context = job.hyperparameters.get("context_length")
    if context != requested_context:
        preparation = job.preparation
        if (
            preparation is None
            or preparation.state != "ready"
            or preparation.cell_id != job.cell_id
            or preparation.validation_cell_id
            != (job.validation_cell_id if job.validation_enabled else None)
            or preparation.config.get("model") != job.base_model
            or preparation.config.get("context_length") != context
            or preparation.config.get("runtime") != training_release.for_job(job)
        ):
            raise InputValidationError("Training context differs from its authorized preparation")
    if training_release.for_job(job) != action.result["plan"]["runtime"]:
        raise InputValidationError("Training release differs from the approved plan")


def owned(action):
    return FinetuningJob.objects.select_related("cell", "validation_cell", "eval_cell").get(
        pk=action.result["job"],
        project_id=action.run.task.project_id,
        request_key=TRAINING.request_key(action.pk),
    )


def settle(action):
    return observe_training(action, owned(action))


def observe_training(action, job):
    if not job.is_terminal:
        return NativeObservation(state="running")
    if job.status == "cancelled":
        receipt = (
            job.events.filter(data__has_key="cancellation_acknowledged")
            .order_by("created_at")
            .last()
        )
        acknowledged = (
            receipt.data.get("cancellation_acknowledged")
            if receipt and receipt.data.get("provider_call_id") == (job.remote_job_id or None)
            else None
        )
        return NativeObservation(
            state="cancelled" if acknowledged is True else "cancel_requested",
            cancellation_acknowledged=acknowledged,
            result={"state": "cancelled" if acknowledged is True else "cancel_requested"},
        )
    artifact = None
    if job.status == "succeeded" and verified_output(job):
        if job.hyperparameters.get("objective") in DECISION_OBJECTIVES:
            artifact = {
                "kind": "model",
                "job": str(job.pk),
                "model": job.base_model,
                "fingerprint": job.result["artifact_identity"],
            }
        else:
            artifact = research_evidence.model_publication(job)
    return NativeObservation(
        state="succeeded" if artifact else "failed",
        result={**action.result, "state": job.status, "checkpoint": artifact},
    )


def cancel(action):
    training_cancellation.cancel(owned(action))
    return settle(action)


def training_outputs(result):
    if result.get("checkpoint"):
        return {
            "artifact": ["checkpoint:" + result["checkpoint"]["fingerprint"]],
            "execution": [TRAINING.reference(result["job"])],
        }
    return {}


def comparison_outputs(result):
    if result.get("state") == "completed":
        return {"execution": ["native_evaluation:" + result["evaluation"]]}
    return {}


def check_training(caller, action, request):
    job = owned(action)
    return check_training_output(caller, action, request, job, observe_training(action, job))


def check_training_output(caller, action, request, job, observed):
    checkpoint = observed.result.get("checkpoint")
    if not checkpoint or checkpoint != action.result.get("checkpoint"):
        return findings.unavailable(
            "checkpoint_unavailable", "The retained checkpoint no longer verifies"
        )
    evidence = training_outputs(observed.result)
    if records.visible_outputs(caller, evidence, job=action.result["job"]) != evidence:
        return findings.unavailable(
            "output_unavailable", "The exact training outputs are unavailable"
        )
    stamps = {
        f"checkpoint:{checkpoint['fingerprint']}": context_graph.fingerprint(
            {"job": str(job.pk), "checkpoint": checkpoint}
        )
    }
    return findings.completed_native(
        caller, action, request, observed, evidence, stamps=stamps, identity=training_identity(job)
    )


def inspect_training_output(caller, action, reference):
    job = owned(action)
    observed = observe_training(action, job)
    evidence = training_outputs(observed.result)
    kind = next((key for key, refs in evidence.items() if reference in refs), None)
    if kind is None:
        raise InputValidationError("The exact training output is unavailable")
    selection = findings.OutputSelection(
        validator=findings.DEFAULT_VALIDATORS[kind], references=[reference], validity="revalidate"
    )
    checked = check_training_output(caller, action, selection, job, observed)
    checkpoint = observed.result["checkpoint"]
    return findings.inspected_output(
        reference,
        checked,
        {
            "job": str(job.pk),
            "state": job.status,
            "base_model": job.base_model,
            "source": cell_identity(job.cell),
            "validation": cell_identity(job.validation_cell),
            "checkpoint": {
                key: checkpoint[key]
                for key in ("kind", "job", "model", "fingerprint")
                if key in checkpoint
            },
            "reload_verification": {
                key: job.result.get("reload_verification", {})[key]
                for key in ("decisions", "max_absolute_error", "tolerance")
                if key in job.result.get("reload_verification", {})
            },
        },
    )


class TrainingModels(Result):
    models: list[dict]
    total: int
    next_offset: int | None


def search_training_models(caller, args):
    page = research_model_catalog.discover(args)
    return {
        "trainable_models": [
            {
                "model": entry["model"],
                "parameters_b": entry["parameters_b"],
                "method_context_tokens": entry["training"]["method_context_tokens"],
            }
            for entry in page["models"]
            if entry["training"]["available"]
        ],
        **page,
        "filters": args.model_dump(exclude={"offset", "limit"}),
    }


def cell_identity(cell):
    return {"id": str(cell.pk), "fingerprint": cell.fingerprint} if cell else None


def native_identity(action):
    return training_identity(owned(action))


def training_identity(job):
    return [
        native_lifecycle.reference(
            "training_run",
            job,
            {
                "project": job.project_id,
                "requested": job.requested_configuration,
                "dataset": job.dataset_id,
                "cell": cell_identity(job.cell),
                "validation_dataset": job.validation_dataset_id,
                "validation_cell": cell_identity(job.validation_cell),
                "eval_dataset": job.eval_dataset_id,
                "eval_cell": cell_identity(job.eval_cell),
                "group": job.group_id,
                "base_model": job.base_model,
                "provider": job.provider,
                "recipe": {
                    key: value
                    for key, value in job.hyperparameters.items()
                    if key != "context_length"
                },
                "validation_enabled": job.validation_enabled,
                "validation_split_ratio": job.validation_split_ratio,
                "split_method": job.split_method,
                "supervision_enabled": job.supervision_enabled,
                "eval_set": job.eval_set_id,
                "eval_judge_model": job.eval_judge_model,
                "benchmark_models": job.benchmark_models,
                "eval_incumbent_before": job.eval_incumbent_before,
                "eval_incumbent_after": job.eval_incumbent_after,
                "eval_model_before": job.eval_model_before,
                "eval_model_after": job.eval_model_after,
            },
            request_key=job.request_key,
        )
    ]


def comparison_identity(action):
    return comparison_plan_identity(owned_comparison(action))


def comparison_plan_identity(plan):
    keys = {
        "purpose",
        "runtime",
        "suites",
        "participants",
        "baseline",
        "inference",
        "calibration_method",
        "temperatures",
        "bootstrap_samples",
        "seed",
        "logarithm_floor",
        "contamination_limits",
        "reuse",
    }
    jobs = FinetuningJob.objects.filter(
        project_id=plan.project_id,
        pk__in=[item["job"] for item in native_evaluation.participants(plan) if item.get("job")],
    ).order_by("pk")
    return [
        native_lifecycle.reference(
            "native_evaluation",
            plan,
            {
                "project": plan.project_id,
                "job": plan.job_id,
                "final_cell": cell_identity(plan.final_cell),
                "calibration_cell": cell_identity(plan.calibration_cell),
                "config": {key: value for key, value in plan.config.items() if key in keys},
                "checkpoints": [
                    {
                        "id": str(job.pk),
                        "base_model": job.base_model,
                        "artifact": job.result.get("artifact_identity"),
                        "provider_handle": job.remote_job_id,
                    }
                    for job in jobs
                ],
            },
            request_key=plan.request_key,
        )
    ]


OPERATIONS = (
    Operation(
        "estimate_training_plan",
        "Measure the pinned training population and estimate a candidate model and epoch count before allocating compute. Counts linked source sessions separately from synthetic rows. Compare estimates across compatible recipes.",
        Train,
        propose,
        TrainingProposal,
        proposal_identity=proposal_identity,
        proposal_source=lambda plan: f"cell:{plan['cell']}",
        check_acceptance=check_proposal,
        acceptance_validators=("proposal.pinned.v1",),
        evidence_fields=("plan",),
    ),
    Operation(
        "search_training_models",
        "Find candidate foundations by training objective, tool support and available methods. A name search covers that family only. Omit the name to discover compatible alternatives when the production route is inference-only.",
        research_model_catalog.Catalog,
        search_training_models,
        TrainingModels,
        evidence_fields=("filters", "total", "trainable_models"),
        receipt_fields=("filters", "total", "trainable_models", "next_offset"),
        receipt_collection="models",
    ),
    Operation(
        "train_model",
        "Propose fine-tuning on a published training version with a catalogue-supported method. Returns the pinned recipe, runtime and estimated training cost. Authorized execution returns its retained checkpoint.",
        Train,
        propose,
        TrainingProposal,
        "propose",
        "bot",
        start_action=start,
        proposal_identity=proposal_identity,
        execution="async",
        native_identity=native_identity,
        acceptance_validators=("artifact.retained.v1", "execution.completed.v1"),
        check_acceptance=check_training,
        inspect_output=inspect_training_output,
        cancellation="physical",
        receipt_fields=("job", "state", "checkpoint"),
        artifact_fields=("checkpoint", "job"),
        output_kinds=("artifact", "execution"),
        outputs=training_outputs,
        native_record=TRAINING,
        settle_action=settle,
        completion_event=True,
        cancel_action=cancel,
    ),
)


class CheckpointBenchmark(Arguments):
    workload: ActionID | None = Field(
        default=None,
        description="Verified workload receipt identifying the serving incumbent for a product comparison",
    )
    job: TrainingRunID = Field(description="Completed native decision training job in this project")
    held_out_cell: CellID = Field(description="Frozen, labeled native decision evaluation version")


def comparison_inputs(task, args):
    job = (
        FinetuningJob.objects.select_related("cell__dataset", "validation_cell__dataset")
        .filter(pk=args.job, project_id=task.project_id, status=FinetuningJob.Status.SUCCEEDED)
        .first()
    )
    cell = (
        Cell.objects.select_related("dataset")
        .filter(pk=args.held_out_cell, dataset__project_id=task.project_id, state="ok")
        .first()
    )
    if (
        job is None
        or job.cell is None
        or job.hyperparameters.get("objective") not in DECISION_OBJECTIVES
        or not verified_output(job)
    ):
        raise InputValidationError(
            "Select a completed decision training job with verified reload evidence"
        )
    if cell is None or not cell.rows:
        raise InputValidationError("Select a nonempty held-out evaluation version in this project")
    native_evaluation.check_suite(cell, "final")
    overlap = rows.contamination(job.cell, cell)
    if overlap["overlap_count"]:
        raise InputValidationError("The proposed held-out cases overlap the training data")
    if job.validation_cell_id and rows.contamination(job.validation_cell, cell)["overlap_count"]:
        raise InputValidationError("The held-out cases overlap the development data")
    participants = [
        {"key": "base", "name": "Starting model", "kind": "foundation", "job": str(job.pk)},
        {
            "key": "candidate",
            "name": "Trained checkpoint",
            "kind": "trained",
            "job": str(job.pk),
        },
    ]
    baseline = "base"
    if args.workload:
        source, incumbent = product_comparisons.observed_baseline(task, args.workload)
        member, _ = product_comparisons.cohort(task, cell.pk, source.retained["requests"])
        if member.role != "final":
            raise InputValidationError("Select an independent final partition for this workload")
        route = product_comparisons.catalogue_route(incumbent)
        if route != product_comparisons.catalogue_route(job.base_model):
            baseline = "incumbent"
            participants.append(
                {"key": baseline, "name": "Observed incumbent", "kind": "external", "model": route}
            )
    elif task.grant.get("deliverable") == "product_verdict":
        raise InputValidationError("Supply a verified workload receipt for the product incumbent")
    decision_providers.qualify_participants(task.project, participants)
    plan = {
        "job": str(job.pk),
        "base_model": job.base_model,
        "baseline": baseline,
        "participants": participants,
        "workload": str(args.workload) if args.workload else None,
        "checkpoint": job.result["artifact_identity"],
        "train_cell": str(job.cell_id),
        "train_fingerprint": job.cell.fingerprint,
        "held_out_cell": str(cell.pk),
        "held_out_fingerprint": cell.fingerprint,
        "cases": cell.rows,
        "runtime": native_evaluation.runtime(),
        "cost_coverage": "Native evaluation compute has no enforceable price ceiling.",
    }
    return job, cell, {**plan, "fingerprint": context_graph.fingerprint(plan)}


def propose_comparison(caller, args):
    _, _, plan = comparison_inputs(caller.task, args)
    return {"plan": plan}


def start_comparison(action):
    task = action.run.task
    tasks.require_active(task)
    budgets.require_compute_allowance(task, action)
    if (allowed := task.grant.get("operations")) is not None and action.operation not in allowed:
        raise InputValidationError("Checkpoint evaluation authority has ended")
    args = CheckpointBenchmark.model_validate(action.arguments["validated_parameters"])
    job, cell, protocol = comparison_inputs(task, args)
    if protocol != action.result["plan"]:
        raise InputValidationError("The approved checkpoint comparison changed")
    require_credits(task.project)
    plan = native_evaluation.create_plan(
        task.project,
        name=f"{job.name} held-out comparison",
        request_key=CHECKPOINT.request_key(action.pk),
        final_cell=cell,
        baseline=protocol["baseline"],
        triggered_by=task.created_by,
        pinned_runtime=protocol["runtime"],
        participants=protocol["participants"],
    )
    action.result = {**action.result, "evaluation": str(plan.pk), "state": "submitted"}
    action.save(update_fields=["result"])
    native_lifecycle.bind(action)
    native_evaluation.launch(plan, user=task.created_by)


def owned_comparison(action):
    return NativeEvaluationPlan.objects.select_related("final_cell", "calibration_cell").get(
        project_id=action.run.task.project_id,
        pk=action.result["evaluation"],
        request_key=CHECKPOINT.request_key(action.pk),
    )


def settle_comparison(action):
    return observe_comparison(action, owned_comparison(action))


def observe_comparison(action, plan):
    if plan.state in {"cancelling", "cancelled"}:
        acknowledged = native_evaluation.execution_resolved(plan)
        return NativeObservation(
            state="cancelled" if acknowledged else "cancel_requested",
            cancellation_acknowledged=acknowledged,
            result={"state": "cancelled" if acknowledged else "cancel_requested"},
        )
    if plan.state not in {"failed", "cancelled", "completed"}:
        return NativeObservation(state="running")
    if not native_evaluation.execution_resolved(plan):
        return NativeObservation(
            state="submission_unknown", result={**action.result, "state": plan.state}
        )
    result = {**action.result, "state": plan.state}
    if plan.state == "completed":
        result["comparison"] = plan.results.get("comparisons", {}).get("candidate", {}).get("raw")
        result["coverage"] = plan.results.get("completion", {}).get("coverage", {}).get("final", {})
        benchmarks = (result["comparison"] or {}).get("benchmarks", {})
        if (
            not benchmarks
            or any(
                not b.get("expected") or b.get("paired_decisions") != b["expected"]
                for b in benchmarks.values()
            )
            or any(
                not (counts := result["coverage"].get(arm["key"], {})).get("expected")
                or counts.get("scored") != counts["expected"]
                for arm in native_evaluation.participants(plan)
            )
        ):
            result["state"] = "failed"
    return NativeObservation(
        state="succeeded" if result["state"] == "completed" else "failed", result=result
    )


def cancel_comparison(action):
    native_evaluation.request_cancel(owned_comparison(action), user=action.run.task.created_by)
    return settle_comparison(action)


def check_comparison(caller, action, request):
    plan = owned_comparison(action)
    return check_comparison_output(caller, action, request, plan, observe_comparison(action, plan))


def check_comparison_output(caller, action, request, plan, observed):
    evidence = comparison_outputs(observed.result)
    if records.visible_outputs(caller, evidence) != evidence:
        return findings.unavailable(
            "output_unavailable", "The checkpoint comparison is unavailable"
        )
    return findings.completed_native(
        caller, action, request, observed, evidence, identity=comparison_plan_identity(plan)
    )


def inspect_comparison_output(caller, action, reference):
    plan = owned_comparison(action)
    if reference != f"native_evaluation:{plan.pk}":
        raise InputValidationError("Select the exact checkpoint comparison")
    observed = observe_comparison(action, plan)
    selection = findings.OutputSelection(
        validator="execution.completed.v1", references=[reference], validity="revalidate"
    )
    checked = check_comparison_output(caller, action, selection, plan, observed)
    return findings.inspected_output(
        reference,
        checked,
        {
            "evaluation": str(plan.pk),
            "state": observed.result.get("state"),
            "comparison": observed.result.get("comparison"),
            "coverage": observed.result.get("coverage"),
        },
    )


def require_comparison_authority(plan):
    prefix = CHECKPOINT.request_prefix
    if not plan.request_key.startswith(prefix):
        return
    action = (
        AgentAction.objects.select_related("run__task")
        .filter(
            dispatch_authority(),
            pk=plan.request_key[len(prefix) :],
            operation="benchmark_checkpoint",
            run__task__project_id=plan.project_id,
        )
        .first()
    )
    if action is None or action.result.get("evaluation") != str(plan.pk):
        raise InputValidationError("Checkpoint evaluation approval is unavailable")
    task = action.run.task
    native_lifecycle.require_authority(
        action, {"kind": "native_evaluation", "id": str(plan.pk), "request_key": plan.request_key}
    )
    if (allowed := task.grant.get("operations")) is not None and action.operation not in allowed:
        raise InputValidationError("Checkpoint evaluation authority has ended")


OPERATIONS += (
    Operation(
        "benchmark_checkpoint",
        "Benchmark a verified native decision checkpoint and its unchanged base on identical held-out cases. Requires compute authority.",
        CheckpointBenchmark,
        propose_comparison,
        TrainingProposal,
        "propose",
        "bot",
        start_action=start_comparison,
        execution="async",
        native_identity=comparison_identity,
        acceptance_validators=("execution.completed.v1",),
        check_acceptance=check_comparison,
        inspect_output=inspect_comparison_output,
        cancellation="physical",
        output_kinds=("execution",),
        outputs=comparison_outputs,
        native_record=CHECKPOINT,
        settle_action=settle_comparison,
        cancel_action=cancel_comparison,
        receipt_fields=("state", "evaluation", "comparison", "coverage"),
    ),
)
