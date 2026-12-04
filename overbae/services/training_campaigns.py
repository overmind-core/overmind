import math
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import modal
from django.db import models, transaction
from django.utils import timezone
from pydantic import ValidationError as ContractError

from modal_shared.decisions import DECISION_OBJECTIVES
from modal_shared.training_control import default_limits
from overbae.api.serializers import FinetuningJobSerializer
from overbae.core.errors import DatasetError, InputValidationError
from overbae.modal.model_registry import get_model_config_any_backend
from overbae.modal.training_type import training_context_length
from overbae.models import (
    Cell,
    FinetuningJob,
    Project,
    ProjectMembership,
    ResearchAction,
    ResearchAssignment,
    TrainingCampaign,
    TrainingControl,
    TrainingExecution,
    TrainingPreparation,
    TrainingProgram,
    TrainingTrial,
)
from overbae.services import (
    context_graph,
    generation_evaluation,
    native_evaluation,
    training_cancellation,
    training_monitoring,
    training_preparation,
    training_provider,
    training_release,
    training_sources,
)
from overbae.services.compute_costs import training_cost
from overbae.services.datasets import use
from overbae.services.evaluation_contract import InferenceSettings
from overbae.services.finetuning_policy import validate_requested_context_length
from overbae.services.training_campaign_contract import (
    CampaignRequest,
    CampaignSupervision,
    TrainingRecipe,
    TrialProposal,
)
from overbae.services.training_contract import dataset_objective

# Deployment holds a succeeded job in "deploying" until the model serves. Its training is
# over, so a campaign settles, selects and qualifies without waiting for that.
TRAINED = {"succeeded", "deploying"}
TERMINAL_JOBS = {*TRAINED, "failed", "cancelled"}


def qualification_protocol(campaign, retained=None):
    job = campaign.selected_trial.job
    generation = (
        (
            campaign.specification.get("qualification")
            or job.hyperparameters.get("monitoring", {}).get("generation")
        )
        if dataset_objective(job.cell) not in DECISION_OBJECTIVES
        else None
    )
    if retained:
        if retained.get("generation") != generation:
            raise InputValidationError(
                "Qualification generation settings differ from the frozen protocol"
            )
        return {"generation": None, **retained}
    return {
        "generation": generation,
        "baseline": "base",
        "inference": InferenceSettings().model_dump(mode="json"),
        "bootstrap_samples": 1000,
        "seed": 73491,
        "runtime": native_evaluation.runtime(),
    }


def supervision(campaign):
    return CampaignSupervision.model_validate(
        campaign.specification.get("supervision", {})
    ).model_dump()


def validate_principal(campaign):
    if not ProjectMembership.objects.filter(
        project_id=campaign.project_id,
        project__is_active=True,
        user_id=campaign.created_by_id,
        user__is_active=True,
    ).exists():
        raise InputValidationError("Campaign execution authority was revoked")


def require_readable_inputs(campaign):
    if campaign.research_assignment_id:
        # Research's dispatcher imports campaign admission.
        from overbae.services.research_tools import sources_permitted

        cells = {
            campaign.specification["inputs"][role]["cell"] for role in ("train", "development")
        }
        if not sources_permitted(campaign.research_assignment, cells):
            raise training_sources.InputAccessChangedError()


@transaction.atomic
def record_input_access_change(campaign, error):
    current = TrainingCampaign.objects.select_for_update().get(pk=campaign.pk)
    current.result = {
        **current.result,
        "stopped_reason": error.reason,
        "error": str(error),
    }
    current.save(update_fields=["result"])


def validate_mutation(campaign, *, family="train"):
    validate_authority(campaign, family=family, continuation=False)
    require_readable_inputs(campaign)


def validate_continuation(campaign, *, family="train"):
    validate_authority(campaign, family=family, continuation=True)
    if family != "read":
        require_readable_inputs(campaign)


def validate_authority(campaign, *, family, continuation):
    if campaign.state != "running" or campaign.deadline <= timezone.now():
        raise InputValidationError("This campaign no longer admits scientific actions")
    validate_principal(campaign)
    if campaign.research_assignment_id:
        from overbae.services import (
            execution_mandates,
        )  # Research contracts import campaign contracts.

        authorize = (
            execution_mandates.require_continuation if continuation else execution_mandates.require
        )
        authorize(campaign.research_assignment, family)


def reconcilable(campaigns=None):
    campaigns = TrainingCampaign.objects.all() if campaigns is None else campaigns
    return campaigns.filter(
        models.Q(state__in=["running", "selected", "evaluating", "stopping"])
        | models.Q(decisions__state="running", decisions__lease_expires_at__lte=timezone.now())
    ).distinct()


@transaction.atomic
def retire_expired_decisions(campaign):
    campaign = TrainingCampaign.objects.select_for_update().get(pk=campaign.pk)
    now = timezone.now()
    for decision in campaign.decisions.select_for_update().filter(
        state="running", lease_expires_at__lte=now
    ):
        decision.state = "failed"
        decision.error = "Planner lease expired; usage remains reserved"
        decision.result = {**decision.result, "reason": "lease_expired"}
        decision.completed_at = now
        decision.save(update_fields=["state", "error", "result", "completed_at"])


def unsettled(campaign, *, decision=None):
    active = campaign.decisions.filter(state="running", lease_expires_at__gt=timezone.now())
    if decision:
        active = active.exclude(pk=decision.pk)
    return (
        pending_preparations(TrainingCampaign.objects.filter(pk=campaign.pk)).exists()
        or pending_publications(TrainingCampaign.objects.filter(pk=campaign.pk)).exists()
        or active.exists()
        or campaign.decisions.filter(state="executing").exists()
        or campaign.trials.exclude(job__status__in=TERMINAL_JOBS).exists()
        or pending_controls(TrainingCampaign.objects.filter(pk=campaign.pk)).exists()
    )


def pending_controls(campaigns):
    return TrainingControl.objects.filter(execution__job__trial__campaign__in=campaigns).filter(
        (
            models.Q(state="requested")
            & ~models.Q(
                execution__state__in=["succeeded", "failed", "stopped"],
                execution__job__status__in=TERMINAL_JOBS,
            )
        )
        | models.Q(state="applied", verification__state="pending")
    )


def pending_publications(campaigns):
    return training_provider.pending_publications(
        TrainingExecution.objects.filter(job__trial__campaign__in=campaigns)
    )


def pending_preparations(campaigns):
    jobs = FinetuningJob.objects.filter(trial__campaign__in=campaigns)
    job_ids = [str(identifier) for identifier in jobs.values_list("pk", flat=True)]
    return training_preparation.pending(
        TrainingPreparation.objects.filter(training_jobs__in=jobs).filter(
            models.Q(submission__consumers__has_any_keys=job_ids)
            | models.Q(submission__historical=True)
            | models.Q(
                submission__attempt__isnull=True,
                training_jobs__in=jobs.exclude(status__in=TERMINAL_JOBS),
            )
        )
    )


def pending_work(assignments):
    campaigns = TrainingCampaign.objects.filter(research_assignment_id__in=assignments)
    return (
        pending_controls(campaigns).exists()
        or campaigns.filter(state__in=["evaluating", "stopping"]).exists()
        or campaigns.filter(decisions__state__in=["running", "executing"]).exists()
        or TrainingTrial.objects.filter(campaign__in=campaigns)
        .exclude(job__status__in=TERMINAL_JOBS)
        .exists()
        or pending_preparations(campaigns).exists()
        or pending_publications(campaigns).exists()
    )


def require_settled(campaign, *, decision=None):
    if unsettled(campaign, decision=decision):
        raise InputValidationError(
            "Settle trials, decisions, diagnostics and control verification before selection"
        )


def decimal(value):
    return Decimal(str(value))


@transaction.atomic
def create(
    project, *, user, research_assignment=None, decision_agent=None, supervision=None, **values
):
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
        if (
            supervision is not None
            and prior.specification.get("supervision")
            != CampaignSupervision.model_validate(supervision).model_dump()
        ):
            raise InputValidationError("This key has a different supervision mandate")
        if prior.research_assignment_id != getattr(
            research_assignment, "pk", None
        ) or prior.decision_agent_id != getattr(decision_agent, "pk", None):
            raise InputValidationError("This key has a different campaign owner")
        return prior
    policy = CampaignSupervision.model_validate(supervision or {}).model_dump()
    if decision_agent is not None and (
        research_assignment is None
        or decision_agent.assignment_id != research_assignment.pk
        or decision_agent.parent_id
    ):
        raise InputValidationError("Campaign ownership requires its assignment's research lead")
    if research_assignment is not None and research_assignment.project_id != project.pk:
        raise InputValidationError("The campaign assignment belongs to another project")
    if research_assignment:
        from overbae.services import execution_mandates  # Research contracts include campaigns.

        mandate = execution_mandates.require(research_assignment, "train")
        restrictions = mandate["constraints"]
        if restrictions.get("campaigns_only"):
            raise InputValidationError("This mandate only supervises already admitted campaigns")
        if restrictions.get("allowed_models") and not set(request["allowed_models"]) <= set(
            restrictions["allowed_models"]
        ):
            raise InputValidationError("The campaign broadens the admitted model selection")
        request["fixed_recipe"] = execution_mandates.constraints(
            restrictions.get("fixed_recipe", {}), request["fixed_recipe"]
        )
    if policy["scope"] == "trial" and (
        request["budget"]["max_trials"] != 1 or request["budget"]["max_concurrent_trials"] != 1
    ):
        raise InputValidationError("A saved training stage admits one configured trial")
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
        if research_assignment:
            execution_mandates.require_cell(mandate, cell, assignment=research_assignment)
        try:
            use.check(cell.dataset, role, cell=cell, verify=False)
        except DatasetError as exc:
            raise InputValidationError(exc.detail) from exc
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
        if research_assignment and str(final.pk) not in research_assignment.specification.get(
            "sealed_cells", []
        ):
            execution_mandates.require_cell(mandate, final, assignment=research_assignment)
        use.check_held_out(cells["train"], final)
        if dataset_objective(cells["train"]) in DECISION_OBJECTIVES:
            use.check(final.dataset, "eval", cell=final, verify=False)
        else:
            generation_evaluation.check_cell(final)
            generation_evaluation.check_models(request["allowed_models"])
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
    roots = [f"cell:{cell.pk}" for cell in cells.values()]
    context_graph.observe(project, roots=roots, additional_sealed_cells=[final.pk] if final else [])
    snapshot = context_graph.capture(
        project,
        roots=roots,
        purpose="training",
        request_key=f"campaign:{request['request_key']}",
    )
    return TrainingCampaign.objects.create(
        project=project,
        research_assignment=research_assignment,
        decision_owner="research" if decision_agent else "planner",
        decision_agent=decision_agent,
        created_by=user,
        request_key=request["request_key"],
        fingerprint=identity,
        context=snapshot,
        final_cell=final,
        runtime=training_release.current(),
        specification={
            "supervision": policy,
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
def propose(campaign, *, proposal, request_key, up_to=False, seed_action=None):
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
        TrainingCampaign.objects.select_for_update(of=("self",))
        .select_related("project", "created_by")
        .get(pk=campaign.pk)
    )
    prior = campaign.trials.filter(request_key=request_key).first()
    if prior:
        if prior.fingerprint != identity:
            raise InputValidationError("This key identifies a different training trial")
        return prior
    validate_mutation(campaign)
    policy = supervision(campaign)
    if policy["scope"] == "trial" and (
        seed_action is None
        or seed_action.agent.assignment_id != campaign.research_assignment_id
        or not seed_action.experiment_revision_id
        or seed_action.result.get("id") != str(campaign.pk)
    ):
        raise InputValidationError("Only the saved training stage may admit its configured trial")
    if policy["authority"] != "act":
        raise InputValidationError("Observation authority cannot admit training trials")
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
        if parent is None or parent.job.status not in TRAINED:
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


def published_checkpoint(job):
    result = job.result or {}
    checkpoint = job.retained_checkpoints.filter(
        key=result.get("checkpoint_selection"),
        state="available",
        verification__reload_verified=True,
    ).first()
    evidence = {
        "eligible": False,
        "artifact_identity": result.get("artifact_identity"),
        "checkpoint": None,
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
    evidence.update(
        eligible=job.status in TRAINED,
        reason=None if job.status in TRAINED else "Training has not succeeded",
    )
    return evidence


def model_handoff(job):
    proof = published_checkpoint(job)
    result = {**proof, "state": "waiting", "assessment": None}
    if job.status not in TERMINAL_JOBS:
        return {**result, "reason": "training_active"}
    if not proof["eligible"]:
        return {**result, "state": "unavailable", "reason": "checkpoint_unverified"}
    if (
        TrainingControl.objects.filter(execution__job=job)
        .filter(
            models.Q(state="requested") | models.Q(state="applied", verification__state="pending")
        )
        .exists()
    ):
        return {**result, "reason": "control_verification_pending"}
    trial = TrainingTrial.objects.select_related("campaign").filter(job=job).first()
    if trial:
        campaign = trial.campaign
        result["assessment"] = {"state": campaign.state, "result": campaign.result}
        if campaign.state in {"running", "stopping"} or unsettled(campaign):
            return {**result, "reason": "campaign_assessment_pending"}
        if campaign.state not in {"selected", "evaluating", "completed"} or (
            campaign.selected_trial_id != trial.pk
        ):
            return {**result, "state": "unavailable", "reason": "campaign_not_selected"}
    else:
        execution = job.executions.order_by("generation").last()
        if execution is None:
            return {**result, "state": "unavailable", "reason": "supervision_unavailable"}
        assessment = execution.monitoring.get("final_assessment", {})
        result["assessment"] = assessment
        if assessment.get("state") in {"blocked", "failed", "cancelled"}:
            return {**result, "state": "unavailable", "reason": "assessment_unavailable"}
        if assessment.get("state") != "completed":
            return {**result, "reason": "assessment_pending"}
    return {**result, "state": "ready", "reason": None}


def selection_evidence(trial, metric):
    evidence = published_checkpoint(trial.job) | {
        "metric": metric,
        "value": None,
        "development": None,
    }
    if not evidence["eligible"]:
        return evidence
    evidence["eligible"] = False
    checkpoint = evidence["checkpoint"]
    evidence["reason"] = "No complete finite development measurement for the published checkpoint"
    for check in reversed(development_evidence(trial)):
        if (check["step"], check["attempt"]) != (checkpoint["step"], checkpoint["attempt"]):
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
                eligible=trial.job.status in TRAINED,
                value=value,
                development=check,
                reason=None if trial.job.status in TRAINED else "Training has not succeeded",
            )
            break
    return evidence


def selection_value(trial, metric):
    evidence = selection_evidence(trial, metric)
    return evidence["value"] if evidence["eligible"] else None


def selection_comparison(trial, evidence):
    check = trial.job.validation_runs.get(pk=evidence["development"]["reference"].partition(":")[2])
    policy = trial.job.hyperparameters.get("monitoring") or {}
    generation = evidence["metric"].strip("/").startswith("generation/")
    sample = (
        check.facts.get("generation_sample_fingerprint") if generation else check.sample_fingerprint
    )
    measurement = check.facts.get("measurement")
    source_membership = generation or measurement == "native_probabilities"
    comparison_sample = (
        training_monitoring.probe_membership(
            trial.job,
            "generation" if generation else "development",
            sample_fingerprint=sample,
        )
        if source_membership
        else sample
    )
    evaluator = {
        "measurement": measurement,
        "version": policy.get("version"),
        "generation": {
            key: value for key, value in (policy.get("generation") or {}).items() if key != "sample"
        }
        if generation
        else None,
    }
    basis = {
        "data": trial.campaign.specification["inputs"]["development"]["fingerprint"],
        "sample": comparison_sample,
        "metric": evidence["metric"].strip("/"),
        "evaluator": evaluator,
    }
    missing = [key for key in ("data", "sample") if not basis[key]]
    if source_membership and not comparison_sample:
        missing.append("sample_membership")
    if not evaluator["measurement"] or evaluator["version"] is None:
        missing.append("evaluator")
    if generation and not evaluator["generation"]:
        missing.append("generation_protocol")
    # Validate each check against its own admitted policy; cadence is not a comparison axis.
    if not policy or check.policy_fingerprint != context_graph.fingerprint(policy):
        missing.append("retained_policy_binding")
    return {
        "trial": str(trial.pk),
        "checkpoint": evidence["checkpoint"]["identity"],
        "measurement": evidence["development"]["reference"],
        "sample_fingerprint": sample,
        "basis": basis,
        "missing": missing,
    }


@transaction.atomic
def finish(campaign, *, decision=None):
    campaign = TrainingCampaign.objects.select_for_update().get(pk=campaign.pk)
    retire_expired_decisions(campaign)
    if campaign.state != "running":
        return campaign
    require_settled(campaign, decision=decision)
    if campaign.decisions.filter(state="executing").exists():
        raise InputValidationError("Reconcile the active diagnostic before finishing the campaign")
    if campaign.trials.exclude(job__status__in=TERMINAL_JOBS).exists():
        raise InputValidationError("Reconcile the active trial before finishing the campaign")
    candidates = []
    for trial in (
        campaign.trials.filter(job__status__in=TRAINED).select_related("job").order_by("created_at")
    ):
        selected = selection_evidence(trial, campaign.specification["metric"])
        if selected["eligible"]:
            candidates.append((selected["value"], trial, selected))
    if len(candidates) > 1:
        comparisons = [selection_comparison(trial, evidence) for _, trial, evidence in candidates]
        if (
            any(item["missing"] for item in comparisons)
            or len({context_graph.fingerprint(item["basis"]) for item in comparisons}) != 1
        ):
            campaign.result = {
                **campaign.result,
                "selection": "insufficient_comparison_evidence",
                "limitation": "incomparable_development_measurements",
                "selection_comparisons": comparisons,
            }
            campaign.state = "exhausted"
            campaign.completed_at = timezone.now()
            campaign.save(update_fields=["result", "state", "completed_at"])
            return campaign
    if candidates:
        choose = min if campaign.specification["direction"] == "minimize" else max
        selected = select(
            campaign, trial_id=choose(candidates, key=lambda pair: pair[0])[1].pk, decision=decision
        )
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
def select(campaign, *, trial_id, decision=None):
    campaign = TrainingCampaign.objects.select_for_update().get(pk=campaign.pk)
    retire_expired_decisions(campaign)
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
    require_settled(campaign, decision=decision)
    if campaign.trials.exclude(job__status__in=TERMINAL_JOBS).exists():
        raise InputValidationError(
            "Selection requires settled trials; wait for the active trial to finish."
        )
    if campaign.decisions.filter(state="executing").exists():
        raise InputValidationError(
            "Selection requires the executing diagnostic to settle; inspect its receipt first."
        )
    trial = campaign.trials.select_related("job").filter(pk=trial_id).first()
    if trial is None or trial.job.status not in TRAINED or not development_evidence(trial):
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
def qualify(campaign, *, retry=False, actor_assignment=None, actor_action=None):
    from overbae.services import (  # Research owns final admission.
        execution_mandates,
        research_evidence,
        research_science,
        research_team,
    )

    actor = actor_assignment or campaign.research_assignment
    frozen = None
    if actor:
        research_science.experiment_for(actor, lock=True)
        execution_mandates.lock_parents(actor)
        ResearchAssignment.objects.select_for_update().get(pk=actor.pk)
    if actor_action:
        research_team.current_turn(actor_action.agent)
    campaign = (
        TrainingCampaign.objects.select_for_update(of=("self",))
        .select_related("project", "created_by", "selected_trial__job", "final_cell__dataset")
        .get(pk=campaign.pk)
    )
    if campaign.state in {"evaluating", "completed"} and not retry:
        return campaign
    if (
        retry
        and campaign.evaluation_id
        and not campaign.evaluation.request_key.startswith(f"campaign:{campaign.pk}:final:")
    ):
        raise InputValidationError(
            "Resume the retained shared benchmark; a campaign retry cannot replace its frozen comparison"
        )
    validate_principal(campaign)
    if supervision(campaign)["authority"] != "act":
        raise InputValidationError("Observation authority cannot start qualification")
    if actor:
        if (
            actor.project_id != campaign.project_id
            or campaign.research_assignment_id not in research_evidence.investigation(actor)
        ):
            raise InputValidationError("Qualification must remain in its admitted experiment")
        execution_mandates.require(actor, "qualify")
        frozen = research_science.freeze(
            actor,
            action=actor_action,
            qualification="campaigns",
            **research_science.campaign_manifest(actor),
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
    retained_protocol = (
        next(
            (
                item["protocol"]
                for item in frozen["qualifications"]["campaigns"]["protocol"]
                if item["campaign"] == str(campaign.pk)
            ),
            None,
        )
        if frozen
        else campaign.evaluation.config
        if campaign.evaluation_id
        else None
    )
    protocol = qualification_protocol(campaign, retained_protocol)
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
        baseline=protocol["baseline"],
        triggered_by=campaign.created_by,
        generation=protocol["generation"],
        inference=protocol["inference"],
        bootstrap_samples=protocol["bootstrap_samples"],
        seed=protocol["seed"],
        pinned_runtime=protocol["runtime"],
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


def settle_qualification(campaign):
    """Close a campaign whose final evaluation has ended: completed when the evaluation
    covered what it was to score, failed otherwise. Any other campaign is returned as it is."""
    with transaction.atomic():
        campaign = (
            TrainingCampaign.objects.select_for_update(of=("self",))
            .select_related("evaluation")
            .get(pk=campaign.pk)
        )
        if campaign.state != "evaluating" or campaign.evaluation.state not in {
            "completed",
            "failed",
            "cancelled",
        }:
            return campaign
        completion = campaign.evaluation.results.get("completion", {})
        qualified = (
            campaign.evaluation.state == "completed" and completion.get("status") == "complete"
        )
        campaign.state = "completed" if qualified else "failed"
        campaign.completed_at = timezone.now()
        campaign.result = {
            **campaign.result,
            "evaluation": str(campaign.evaluation_id),
            "evaluation_state": campaign.evaluation.state,
            "qualification": {"phase": "final", **completion},
        }
        campaign.save(update_fields=["state", "result", "completed_at"])
    return campaign


def stop(campaign, *, actor=None):
    from overbae.services import research_team  # Native tools share campaign cancellation.

    with transaction.atomic():
        if actor is not None:
            research_team.current_turn(actor)
        campaign = TrainingCampaign.objects.select_for_update().get(pk=campaign.pk)
        campaign.decisions.filter(state="running").update(
            state="cancelled", completed_at=timezone.now()
        )
        if campaign.state in {"completed", "failed", "stopped", "exhausted"}:
            settle_unstarted(campaign)
        else:
            campaign.state = "stopping"
            campaign.save(update_fields=["state"])
        settle_unstarted(campaign)
    for trial in campaign.trials.select_related("job"):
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
        "decision_owner": campaign.decision_owner,
        "decision_agent": str(campaign.decision_agent_id) if campaign.decision_agent_id else None,
        "supervision": supervision(campaign),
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
        "decisions": list(
            campaign.decisions.order_by("revision").values(
                "id", "revision", "state", "result", "error", "created_at", "completed_at"
            )
        ),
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
