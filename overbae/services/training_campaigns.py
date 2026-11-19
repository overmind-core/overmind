import math
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import modal
from django.db import transaction
from django.utils import timezone
from pydantic import ValidationError as ContractError

from modal_shared.decisions import DECISION_OBJECTIVES
from modal_shared.training_control import default_limits
from overbae.api.serializers import FinetuningJobSerializer
from overbae.core.errors import InputValidationError
from overbae.modal.model_registry import get_model_config_any_backend
from overbae.modal.training_type import training_context_length
from overbae.models import (
    Cell,
    Project,
    ResearchAction,
    TrainingCampaign,
    TrainingControl,
    TrainingProgram,
    TrainingTrial,
)
from overbae.services import (
    context_graph,
    generation_evaluation,
    native_evaluation,
    training_cancellation,
    training_provider,
    training_release,
)
from overbae.services.compute_costs import training_cost
from overbae.services.datasets import use
from overbae.services.finetuning_policy import validate_requested_context_length
from overbae.services.training_campaign_contract import (
    CampaignRequest,
    TrainingRecipe,
    TrialProposal,
)
from overbae.services.training_contract import dataset_objective

TERMINAL_JOBS = {"succeeded", "failed", "cancelled"}


def decimal(value):
    return Decimal(str(value))


@transaction.atomic
def create(project, *, user, **values):
    try:
        contract = CampaignRequest.model_validate(values)
    except ContractError as exc:
        raise InputValidationError(str(exc)) from exc
    request = contract.model_dump(mode="json")
    request["fixed_recipe"] = contract.fixed_recipe.model_dump(
        mode="json", exclude_none=True, exclude_unset=True
    )
    request["defaults"] = contract.defaults.model_dump(mode="json", exclude_none=True)
    try:
        TrainingRecipe.model_validate(request["defaults"])
    except ContractError as exc:
        raise InputValidationError(str(exc)) from exc
    identity = context_graph.fingerprint(request)
    Project.objects.select_for_update().get(pk=project.pk)
    prior = TrainingCampaign.objects.filter(
        project=project, request_key=request["request_key"]
    ).first()
    if prior:
        if prior.fingerprint != identity:
            raise InputValidationError("This key identifies a different training campaign")
        return prior
    if (
        request["budget"]["max_cost_usd"] is not None
        and request["budget"]["evaluation_reserve_usd"] >= request["budget"]["max_cost_usd"]
    ):
        raise InputValidationError("Reserve room for both training and evaluation")
    cells = {}
    for role in ("train", "development"):
        cell = (
            Cell.objects.select_related("dataset")
            .filter(pk=request[f"{role}_cell"], dataset__project=project)
            .first()
        )
        if cell is None:
            raise InputValidationError(
                "Select retained training and development data in this project"
            )
        use.check(cell.dataset, role, cell=cell, verify=False)
        use.freeze(cell)
        cells[role] = cell
    if cells["train"].pk == cells["development"].pk:
        raise InputValidationError("Training and development inputs must be distinct")
    if dataset_objective(cells["train"]) != dataset_objective(cells["development"]):
        raise InputValidationError("Training and development contracts must agree")
    final = None
    if request["final_cell"]:
        final = (
            Cell.objects.select_related("dataset")
            .filter(pk=request["final_cell"], dataset__project=project)
            .first()
        )
        if final is None or final.pk in {cell.pk for cell in cells.values()}:
            raise InputValidationError("Select separate final evaluation data in this project")
        if dataset_objective(cells["train"]) in DECISION_OBJECTIVES:
            use.check(final.dataset, "eval", cell=final, verify=False)
        else:
            generation_evaluation.check_cell(final)
        use.freeze(final)
        if dataset_objective(cells["train"]) not in DECISION_OBJECTIVES:
            qualification = request.get("qualification") or request["defaults"].get(
                "monitoring", {}
            ).get("generation")
            if not qualification:
                raise InputValidationError(
                    "Declare chat final qualification before training: tool_calls or rouge with max_new_tokens"
                )
            request["qualification"] = qualification
    context_graph.refresh_operational(project, additional_sealed_cells=[final.pk] if final else [])
    snapshot = context_graph.capture(
        project,
        roots=[f"cell:{cell.pk}" for cell in cells.values()],
        purpose="training",
        request_key=f"campaign:{request['request_key']}",
    )
    return TrainingCampaign.objects.create(
        project=project,
        created_by=user,
        request_key=request["request_key"],
        fingerprint=identity,
        context=snapshot,
        final_cell=final,
        runtime=training_release.current(),
        specification={
            **{key: value for key, value in request.items() if key != "final_cell"},
            "inputs": {
                role: {"cell": str(cell.pk), "fingerprint": cell.fingerprint}
                for role, cell in cells.items()
            },
        },
        deadline=timezone.now() + timedelta(seconds=request["budget"]["max_seconds"]),
    )


def allowance(campaign):
    policy = campaign.specification["budget"]
    trials = sum(
        (
            trial.settled_cost_usd if trial.settled_cost_usd is not None else trial.reservation_usd
            for trial in campaign.trials.all()
        ),
        Decimal(0),
    )
    decisions = Decimal(0)
    for decision in campaign.decisions.all():
        measured = decision.usage.get("response_cost")
        decisions += (
            decimal(measured)
            if (type(measured) in {float, int} and math.isfinite(measured) and measured >= 0)
            else decision.reservation_usd
        )
        decisions += decimal((decision.result.get("diagnostic") or {}).get("reservation_usd", 0))
    reserved = decimal(policy["evaluation_reserve_usd"]) * (
        1 + len(campaign.result.get("previous_evaluations", []))
    )
    remaining_seconds = max(0, (campaign.deadline - timezone.now()).total_seconds())
    evaluation_seconds = min(600, policy["max_seconds"] // 4) if campaign.final_cell_id else 0
    return {
        "available_usd": float(
            max(Decimal(0), decimal(policy["max_cost_usd"]) - trials - decisions - reserved)
        )
        if policy["max_cost_usd"] is not None and not campaign.research_assignment_id
        else None,
        "trial_commitment_usd": float(trials),
        "decision_commitment_usd": float(decisions),
        "evaluation_reserve_usd": float(reserved),
        "remaining_seconds": remaining_seconds,
        "remaining_trial_seconds": max(0, remaining_seconds - evaluation_seconds),
        "evaluation_reserve_seconds": evaluation_seconds,
        "remaining_trials": max(0, policy["max_trials"] - campaign.trials.count()),
        "basis": "allocations remain committed until complete cost receipts exist",
    }


def validate_fixed(recipe, fixed, path="recipe"):
    for name, expected in fixed.items():
        observed = recipe.get(name)
        if isinstance(expected, dict) and isinstance(observed, dict):
            validate_fixed(observed, expected, f"{path}.{name}")
        elif observed != expected:
            raise InputValidationError(f"Explicit constraint {path}.{name} cannot change")


@transaction.atomic
def propose(campaign, *, proposal, request_key, up_to=False):
    try:
        parsed = TrialProposal.model_validate(proposal)
    except ContractError as exc:
        raise InputValidationError(str(exc)) from exc
    proposal = parsed.model_dump(mode="json")
    proposal["hyperparameters"] = parsed.hyperparameters.model_dump(
        exclude_unset=True, by_alias=True
    )
    identity = context_graph.fingerprint(proposal)
    campaign = (
        TrainingCampaign.objects.select_for_update()
        .select_related("project", "created_by")
        .get(pk=campaign.pk)
    )
    prior = campaign.trials.filter(request_key=request_key).first()
    if prior:
        if prior.fingerprint != identity:
            raise InputValidationError("This key identifies a different training trial")
        return prior
    if campaign.state != "running" or timezone.now() >= campaign.deadline:
        raise InputValidationError("This campaign is no longer admitting trials")
    if campaign.trials.exclude(job__status__in=TERMINAL_JOBS).count() >= campaign.specification[
        "budget"
    ].get("max_concurrent_trials", 2):
        raise InputValidationError("The active trial concurrency allowance is exhausted")
    available = allowance(campaign)
    allocation = None if campaign.research_assignment_id else proposal["allocation_usd"]
    if available["available_usd"] is not None:
        if allocation is None:
            allocation = available["available_usd"]
        elif up_to:
            allocation = min(allocation, available["available_usd"])
    if (
        not available["remaining_trials"]
        or allocation is not None
        and allocation <= 0
        or available["available_usd"] is not None
        and allocation > available["available_usd"]
        or available["remaining_trial_seconds"] < 60
    ):
        raise InputValidationError("Trial execution limits are exhausted")
    spec = campaign.specification
    if proposal.get("program"):
        program = TrainingProgram.objects.filter(
            pk=proposal["program"], project=campaign.project, context=campaign.context
        ).first()
        if program is None or program.manifest["runtime"] != campaign.runtime:
            raise InputValidationError(
                "The program must bind this campaign's retained context and runtime"
            )
        if program.manifest.get("parameters"):
            raise InputValidationError(
                "Set recipe parameters in the trial; a retained research program cannot override them"
            )
    if proposal["base_model"] not in spec["allowed_models"]:
        raise InputValidationError("Select a model from the campaign's permitted catalogue")
    if (
        proposal["parent_trial"]
        and not campaign.trials.filter(pk=proposal["parent_trial"]).exists()
    ):
        raise InputValidationError("The parent trial must belong to this campaign")
    try:
        hp = TrainingRecipe.resolve(spec["defaults"], proposal["hyperparameters"])
    except ContractError as exc:
        raise InputValidationError(str(exc)) from exc
    if "context_length" in hp:
        model = get_model_config_any_backend(proposal["base_model"])
        kind = "full" if hp.get("training_type", {}).get("type") == "Full" else "lora"
        validate_requested_context_length(
            hp["context_length"], model_max=training_context_length(model, kind)
        )
    if proposal["initialization"] != "base":
        parent = campaign.trials.select_related("job").filter(pk=proposal["parent_trial"]).first()
        if parent is None or parent.job.status != "succeeded":
            raise InputValidationError("Weight transfer requires a successful parent trial")
        if (
            proposal["initialization"] == "parent_encoder"
            and dataset_objective(parent.job.cell) not in DECISION_OBJECTIVES
        ):
            raise InputValidationError("Chat transfer requires the complete adapter")
        if parent.job.base_model != proposal["base_model"] or parent.job.hyperparameters.get(
            "training_type"
        ) != hp.get("training_type"):
            raise InputValidationError(
                "Weight transfer requires matching base and adapter architecture"
            )
        if not (parent.job.result or {}).get("artifact_identity"):
            raise InputValidationError("Weight transfer requires a verified parent artifact")
        if proposal["initialization"] == "parent_weights" and parent.job.hyperparameters.get(
            "head_width"
        ) != hp.get("head_width"):
            raise InputValidationError(
                "Transferring the full head requires a matching head architecture"
            )
    validate_fixed(
        {"base_model": proposal["base_model"], "hyperparameters": hp}, spec["fixed_recipe"]
    )
    # Plans choose freely before preparation; execution cannot silently revise their recipe.
    execution_seconds = min(proposal["max_seconds"], int(available["remaining_trial_seconds"]))
    hp["execution_limits"] = {
        **default_limits(),
        "max_seconds": execution_seconds,
        "max_cost_usd": allocation,
    }
    hp["runtime_limit_seconds"] = execution_seconds
    cells = {}
    for role, binding in spec["inputs"].items():
        cell = Cell.objects.select_related("dataset").get(
            pk=binding["cell"], dataset__project=campaign.project
        )
        if cell.fingerprint != binding["fingerprint"]:
            raise InputValidationError("The frozen campaign input changed")
        cells[role] = cell
    payload = {
        "project": str(campaign.project_id),
        "name": proposal["name"],
        "dataset": str(cells["train"].dataset_id),
        "cell": str(cells["train"].pk),
        "validation_dataset": str(cells["development"].dataset_id),
        "validation_cell": str(cells["development"].pk),
        "validation_enabled": True,
        "base_model": proposal["base_model"],
        "hyperparameters": hp,
        "eval_model_before": False,
        "eval_model_after": False,
        "eval_incumbent_before": False,
        "eval_incumbent_after": False,
        "request_key": f"campaign:{campaign.pk}:{campaign.trials.count()}",
    }
    serializer = FinetuningJobSerializer(
        data=payload,
        context={
            "request": SimpleNamespace(user=campaign.created_by),
            "training_runtime": campaign.runtime,
            "verify_source_files": False,
        },
    )
    serializer.is_valid(raise_exception=True)
    validate_fixed(
        {
            "base_model": serializer.validated_data["base_model"],
            "hyperparameters": serializer.validated_data["hyperparameters"],
        },
        spec["fixed_recipe"],
    )
    job = serializer.save(
        triggered_by=campaign.created_by,
        use_case=(spec["task"] + "\nTraining hypothesis: " + proposal["rationale"]),
    )
    return TrainingTrial.objects.create(
        campaign=campaign,
        job=job,
        request_key=request_key,
        fingerprint=identity,
        proposal=proposal,
        reservation_usd=decimal(allocation or 0),
    )


def development_evidence(trial):
    checks = trial.job.validation_runs.filter(stream="development", state="completed")
    evidence = []
    for check in checks.order_by("step", "created_at"):
        coverage = check.coverage
        expected = coverage.get("expected")
        scored = coverage.get("scored", coverage.get("evaluated"))
        if not check.receipt_fingerprint or not expected or expected != scored:
            continue
        evidence.append(
            {
                "reference": f"development:{check.pk}",
                "step": check.step,
                "attempt": check.attempt,
                "metrics": check.metrics,
                "coverage": coverage,
                "sample_fingerprint": check.sample_fingerprint,
                "receipt": check.receipt_fingerprint,
            }
        )
    return evidence


def selection_evidence(trial, metric):
    result = trial.job.result or {}
    checkpoint = trial.job.retained_checkpoints.filter(
        key=result.get("checkpoint_selection"),
        state="available",
        verification__reload_verified=True,
    ).first()
    evidence = {
        "eligible": False,
        "artifact_identity": result.get("artifact_identity"),
        "checkpoint": None,
        "metric": metric,
        "value": None,
        "development": None,
        "reason": "No available reload-verified published checkpoint",
    }
    if checkpoint is None:
        return evidence
    evidence["checkpoint"] = {
        "key": checkpoint.key,
        "identity": checkpoint.identity,
        "step": checkpoint.step,
        "attempt": checkpoint.attempt,
        "verification": checkpoint.verification,
    }
    evidence["reason"] = "No complete finite development measurement for the published checkpoint"
    for check in reversed(development_evidence(trial)):
        if (check["step"], check["attempt"]) != (checkpoint.step, checkpoint.attempt):
            continue
        value = check["metrics"]
        for part in metric.strip("/").split("/"):
            value = value.get(part) if isinstance(value, dict) else None
        if (
            metric.strip("/").startswith("generation/")
            and check["metrics"].get("generation", {}).get("coverage") != 1
        ):
            continue
        if type(value) in {int, float} and math.isfinite(value):
            evidence.update(
                eligible=trial.job.status == "succeeded",
                value=value,
                development=check,
                reason=None if trial.job.status == "succeeded" else "Training has not succeeded",
            )
            break
    return evidence


def selection_value(trial, metric):
    evidence = selection_evidence(trial, metric)
    return evidence["value"] if evidence["eligible"] else None


@transaction.atomic
def finish(campaign):
    campaign = TrainingCampaign.objects.select_for_update().get(pk=campaign.pk)
    if campaign.state != "running":
        return campaign
    if campaign.decisions.filter(state="executing").exists():
        raise InputValidationError("Reconcile the active diagnostic before finishing the campaign")
    if campaign.trials.exclude(job__status__in=TERMINAL_JOBS).exists():
        raise InputValidationError("Reconcile the active trial before finishing the campaign")
    candidates = []
    for trial in (
        campaign.trials.filter(job__status="succeeded").select_related("job").order_by("created_at")
    ):
        value = selection_value(trial, campaign.specification["metric"])
        if value is not None:
            candidates.append((value, trial))
    if candidates:
        choose = min if campaign.specification["direction"] == "minimize" else max
        selected = select(campaign, trial_id=choose(candidates, key=lambda pair: pair[0])[1].pk)
        selected.result = {
            **selected.result,
            "selection": "best_verified_development_checkpoint",
            "unresolved_investigations": [
                str(identifier)
                for identifier in campaign.investigations.filter(state="open").values_list(
                    "pk", flat=True
                )
            ],
        }
        selected.save(update_fields=["result"])
        return selected
    campaign.state = "exhausted"
    campaign.completed_at = timezone.now()
    campaign.save(update_fields=["state", "completed_at"])
    return campaign


@transaction.atomic
def select(campaign, *, trial_id):
    campaign = TrainingCampaign.objects.select_for_update().get(pk=campaign.pk)
    if str(campaign.selected_trial_id) == str(trial_id) and campaign.state in {
        "selected",
        "evaluating",
        "completed",
    }:
        return campaign
    if campaign.state != "running":
        raise InputValidationError(
            f"Selection requires a running campaign; this campaign is {campaign.state}. "
            "Its retained checkpoints and measurements remain readable with inspect. "
            "Repeating select cannot reopen it."
        )
    if campaign.trials.exclude(job__status__in=TERMINAL_JOBS).exists():
        raise InputValidationError(
            "Selection requires settled trials; wait for the active trial to finish."
        )
    if campaign.decisions.filter(state="executing").exists():
        raise InputValidationError(
            "Selection requires the executing diagnostic to settle; inspect its receipt first."
        )
    trial = campaign.trials.select_related("job").filter(pk=trial_id).first()
    if trial is None or trial.job.status != "succeeded" or not development_evidence(trial):
        raise InputValidationError("Select a successful trial with complete development evidence")
    if selection_value(trial, campaign.specification["metric"]) is None:
        raise InputValidationError(
            "The published checkpoint has no finite measurement of the campaign metric"
        )
    campaign.selected_trial = trial
    campaign.state = "selected"
    campaign.save(update_fields=["selected_trial", "state"])
    return campaign


@transaction.atomic
def qualify(campaign, *, retry=False):
    campaign = (
        TrainingCampaign.objects.select_for_update(of=("self",))
        .select_related("project", "created_by", "selected_trial__job", "final_cell__dataset")
        .get(pk=campaign.pk)
    )
    if retry and campaign.state in {"failed", "stopped"} and campaign.evaluation_id:
        prior = campaign.evaluation
        if (
            prior.state not in {"failed", "cancelled"}
            or not campaign.selected_trial_id
            or any(
                call.get("lease") or call.get("state") not in {"completed", "failed", "cancelled"}
                for call in prior.calls.values()
            )
        ):
            raise InputValidationError("Settle the prior qualification before retrying")
        if (
            allowance(campaign)["available_usd"] is not None
            and allowance(campaign)["available_usd"]
            < campaign.specification["budget"]["evaluation_reserve_usd"]
        ):
            raise InputValidationError("No budget remains for another qualification attempt")
        for stage, call in prior.calls.items():
            if call.get("id") and not call.get("cancelled_at"):
                modal.FunctionCall.from_id(call["id"]).cancel(terminate_containers=True)
                prior.calls[stage] = {
                    **call,
                    "cancelled_at": timezone.now().isoformat(),
                    "retry_cleanup": True,
                }
        prior.save(update_fields=["calls"])
        campaign.result = {
            **campaign.result,
            "previous_evaluations": [
                *campaign.result.get("previous_evaluations", []),
                {
                    "id": str(prior.pk),
                    "state": prior.state,
                    "retained_at": timezone.now().isoformat(),
                },
            ],
        }
        campaign.state = "selected"
        campaign.completed_at = None
        campaign.save(update_fields=["result", "state", "completed_at"])
    if campaign.state != "selected" or campaign.final_cell_id is None:
        return campaign
    if campaign.research_assignment_id and not campaign.research_assignment.result.get(
        "selection_locked"
    ):
        return campaign
    job = campaign.selected_trial.job
    plan = native_evaluation.create_plan(
        campaign.project,
        name=f"Campaign {campaign.pk} final qualification",
        request_key=f"campaign:{campaign.pk}:final:{len(campaign.result.get('previous_evaluations', []))}",
        final_cell=campaign.final_cell,
        participants=[
            {"key": "base", "name": "Unchanged base", "kind": "foundation", "job": str(job.pk)},
            {
                "key": "selected",
                "name": "Selected candidate",
                "kind": "trained",
                "job": str(job.pk),
            },
        ],
        baseline="base",
        triggered_by=campaign.created_by,
        generation=(
            campaign.specification.get("qualification")
            or job.hyperparameters.get("monitoring", {}).get("generation")
        )
        if dataset_objective(job.cell) not in DECISION_OBJECTIVES
        else None,
    )
    remaining = int((campaign.deadline - timezone.now()).total_seconds())
    if remaining < 180:
        raise InputValidationError(
            "Campaign deadline leaves insufficient time for final qualification"
        )
    reserve = (
        campaign.specification["budget"]["evaluation_reserve_usd"]
        if allowance(campaign)["available_usd"] is not None
        else None
    )
    preparation_seconds = min(300, max(60, remaining // 5))
    leases = {
        stage: training_provider.compute_allowance(
            {
                "max_seconds": seconds,
                "max_cost_usd": reserve * fraction if reserve is not None else None,
            },
            gpu_type="H100",
            gpu_count=gpus,
        )
        for stage, seconds, fraction, gpus in (
            ("prepare", preparation_seconds, 0.1, 0),
            ("predict", min(86400, (remaining - preparation_seconds) // 2), 0.45, 1),
        )
    }
    plan.config = {**plan.config, "resource_leases": leases}
    plan.save(update_fields=["config"])
    campaign.evaluation = plan
    campaign.state = "evaluating"
    campaign.save(update_fields=["evaluation", "state"])
    native_evaluation.launch(plan, user=campaign.created_by)
    return campaign


def stop(campaign):
    with transaction.atomic():
        campaign = TrainingCampaign.objects.select_for_update().get(pk=campaign.pk)
        if campaign.state in {"completed", "failed", "stopped", "exhausted"}:
            settle_unstarted(campaign)
            return campaign
        campaign.state = "stopping"
        campaign.save(update_fields=["state"])
        settle_unstarted(campaign)
    for trial in campaign.trials.exclude(job__status__in=TERMINAL_JOBS).select_related("job"):
        training_cancellation.cancel(trial.job)
    if campaign.evaluation_id:
        native_evaluation.cancel(campaign.evaluation)
    return campaign


def settle_unstarted(campaign):
    if (
        campaign.state in {"stopping", "stopped"}
        and not campaign.trials.exists()
        and not campaign.decisions.exists()
        and campaign.evaluation_id is None
    ):
        ResearchAction.objects.filter(
            agent__assignment_id=campaign.research_assignment_id,
            tool="campaign_allocation",
            result__campaign=str(campaign.pk),
            cost_usd__isnull=True,
        ).update(cost_usd=0)


def engineering_outcome(campaign):
    interventions = []
    for control in (
        TrainingControl.objects.filter(execution__job__trial__campaign=campaign, origin="agent")
        .select_related("execution__job")
        .order_by("created_at")
    ):
        measured = control.verification or {}
        interventions.append(
            {
                "job": str(control.execution.job_id),
                "control": str(control.pk),
                "action": control.operation,
                "reason": control.reason,
                "applied": control.state == "applied",
                "metric": measured.get("metric"),
                "before": measured.get("before"),
                "after": measured.get("after"),
                "outcome": measured.get("outcome", "unmeasured"),
                "evidence": measured.get("evidence", []),
                "incumbent_comparison": measured.get("incumbent_comparison"),
                "causal_benefit": measured.get("causal_benefit", "unmeasured"),
            }
        )
    return {
        "objective": campaign.specification["task"],
        "metric": campaign.specification["metric"],
        "direction": campaign.specification["direction"],
        "interventions": interventions,
        "selected": selection_evidence(campaign.selected_trial, campaign.specification["metric"])
        if campaign.selected_trial_id
        else None,
        "final_qualification": campaign.result.get("qualification"),
        "basis": "Measured intervention effects and independently qualified selected artifact; no inferred improvement",
    }


def describe(campaign):
    return {
        "id": str(campaign.pk),
        "project": str(campaign.project_id),
        "state": campaign.state,
        "result": campaign.result,
        "engineering_outcome": engineering_outcome(campaign),
        "specification": campaign.specification,
        "final_evaluation_bound": campaign.final_cell_id is not None,
        "runtime": campaign.runtime,
        "context": str(campaign.context_id),
        "evaluation": str(campaign.evaluation_id) if campaign.evaluation_id else None,
        "allowance": allowance(campaign),
        "selected_trial": str(campaign.selected_trial_id) if campaign.selected_trial_id else None,
        "investigations": list(
            campaign.investigations.order_by("created_at").values(
                "id", "state", "hypothesis", "evidence", "result", "created_at", "completed_at"
            )
        ),
        "latest_decision": campaign.decisions.order_by("-revision")
        .values("id", "revision", "state", "result", "error", "created_at", "completed_at")
        .first(),
        "diagnostics": [
            {
                "id": str(decision.pk),
                "reference": f"diagnostic:{decision.revision}",
                "state": decision.state,
                **decision.result["diagnostic"],
            }
            for decision in campaign.decisions.exclude(result__diagnostic=None).order_by("revision")
            if decision.result.get("diagnostic")
        ],
        "created_at": campaign.created_at.isoformat(),
        "deadline": campaign.deadline.isoformat(),
        "trials": [
            {
                "id": str(trial.pk),
                "job": str(trial.job_id),
                "status": trial.job.status,
                "proposal": trial.proposal,
                "development": development_evidence(trial),
                "selection": selection_evidence(trial, campaign.specification["metric"]),
                "accepted_recipe": trial.job.hyperparameters,
                "effective_configuration": trial.job.effective_configuration,
                "error": trial.job.error_message,
                "preparation": {
                    "id": str(trial.job.preparation_id),
                    "state": trial.job.preparation.state,
                    "error": trial.job.preparation.error,
                    "retryable": bool(trial.job.preparation.report.get("retryable")),
                }
                if trial.job.preparation_id
                else None,
                "reservation_usd": float(trial.reservation_usd),
                "cost": training_cost(trial.job),
                "agent_usage": list(
                    trial.job.agent_runs.values("reason", "state", "usage", "error")
                ),
                "created_at": trial.job.created_at.isoformat(),
                "completed_at": trial.job.completed_at.isoformat()
                if trial.job.completed_at
                else None,
            }
            for trial in campaign.trials.select_related("job__preparation").order_by("created_at")
        ],
    }
