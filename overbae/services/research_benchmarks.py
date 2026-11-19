from datetime import datetime, timedelta

from django.db import transaction
from django.utils import timezone

from overbae.core.errors import InputValidationError
from overbae.modal.model_registry import get_model_config_any_backend
from overbae.models import Cell, ExperimentAsset, NativeEvaluationPlan, ResearchAssignment
from overbae.services import (
    context_graph,
    native_evaluation,
    research,
    research_evidence,
    training_provider,
)
from overbae.services.decision_providers import catalog, qualify_participants


def candidate_identity(participant):
    return context_graph.fingerprint(
        {k: v for k, v in participant.items() if k not in {"key", "name"}}
    )


def plans(assignment, *, observe=False):
    owners = [str(assignment.pk)]
    if observe:
        owners.extend(
            str(key) for key in research_evidence.flows(assignment).values_list("pk", flat=True)
        )
    return NativeEvaluationPlan.objects.filter(
        project=assignment.project, config__research__assignment__in=owners
    )


def report_summary(results):
    return {
        "participants": [
            {
                **participant,
                "benchmarks": results.get("comparisons", {})
                .get(participant["key"], {})
                .get("raw", {})
                .get("candidate", {})
                .get("benchmarks", {}),
                "paired": results.get("comparisons", {})
                .get(participant["key"], {})
                .get("raw", {})
                .get("paired"),
                "predictions_sha256": results.get("comparisons", {})
                .get(participant["key"], {})
                .get("raw", {})
                .get("candidate", {})
                .get("predictions_sha256"),
            }
            for participant in results.get("participants", [])
        ],
        **{key: results.get(key) for key in ("completion", "limitations", "report")},
    }


def score_reports(plan, binding):
    reports = []
    for participant in plan.results.get("participants", []):
        modes = plan.results.get("comparisons", {}).get(participant["key"], {})
        for mode, comparison in modes.items():
            candidate = comparison.get("candidate", {})
            for name, card in candidate.get("benchmarks", {}).items():
                report = {
                    **binding,
                    "participant": participant,
                    "benchmark": name,
                    "calibration": mode,
                    "protocol": context_graph.fingerprint(
                        {"protocol": binding["protocol"], "benchmark": name, "calibration": mode}
                    ),
                    "report": {
                        **card,
                        "completion": plan.results.get("completion", {}),
                        "predictions_sha256": candidate.get("predictions_sha256"),
                    },
                }
                reports.append({**report, "fingerprint": context_graph.fingerprint(report)})
    return reports


def compact_costs(costs):
    if isinstance(costs, dict):
        return {key: compact_costs(value) for key, value in costs.items() if key != "rate_card"}
    if isinstance(costs, list):
        return [compact_costs(value) for value in costs]
    return costs


def describe(plan, *, detail=True):
    return {
        "id": str(plan.pk),
        "state": plan.state,
        "phase": plan.config.get("purpose", "final"),
        "cell": str(plan.final_cell_id),
        "participants": plan.config["participants"],
        "baseline": plan.config["baseline"],
        "protocol": plan.config.get("protocol"),
        "generation": plan.config.get("generation"),
        "inference": plan.config.get("inference"),
        "suites": plan.config.get("suites"),
        "results": plan.results if detail else report_summary(plan.results),
        "costs": native_evaluation.cost_record(plan)
        if detail
        else compact_costs(native_evaluation.cost_record(plan)),
        "error": plan.error,
        "stages": {
            key: {k: value.get(k) for k in ("state", "error", "id")}
            for key, value in plan.calls.items()
        },
    }


def active(plan):
    return plan.state not in {"completed", "failed", "paused", "cancelled"} or any(
        call.get("lease") or call.get("state") in {"submitting", "running", "submission_unknown"}
        for call in plan.calls.values()
    )


def pending(assignment):
    return any(active(plan) for plan in plans(assignment))


def reconcile(assignment, *, cancelling=False):
    for plan in plans(assignment):
        expired = datetime.fromisoformat(plan.config["research"]["deadline"]) <= timezone.now()
        if active(plan) and (cancelling or expired):
            native_evaluation.cancel(plan)


@transaction.atomic
def invoke(action, request):
    # Research tools own source admission and import this native service for dispatch.
    from overbae.services.research_tools import lock_selection, owned_work, source_cell

    agent, assignment = action.agent, action.agent.assignment
    if request.operation == "catalog":
        models = []
        for option in catalog(assignment.project):
            if option["kind"] != "foundation":
                continue
            config = get_model_config_any_backend(option["id"])
            models.append(
                {
                    "model": option["id"],
                    "name": option["name"],
                    "kind": "foundation",
                    "parameters_b": config["total_params_b"],
                    "context_length": config["finetuning"]["context_length"],
                    "protocols": ["decision", "rouge", "tool_calls"],
                }
            )
        return {
            "provider": "Modal",
            "models": sorted(models, key=lambda item: (item["parameters_b"], item["model"])),
            "checkpoints": "Verified project candidates use kind=trained and their retained job identity.",
        }
    participants = [p.model_dump(mode="json", exclude_none=True) for p in request.participants]
    generation = request.generation.model_dump(mode="json") if request.generation else None
    owned = plans(assignment)
    if request.operation == "inspect":
        owned = plans(assignment, observe=True)
        if request.evaluation:
            owned = owned.filter(pk=request.evaluation)
            if not owned.exists():
                raise InputValidationError(
                    "Select a benchmark owned by this assignment or its executed flows"
                )
        return [describe(plan, detail=request.detail) for plan in owned]
    if agent.parent_id:
        raise InputValidationError("Only the research owner may launch or stop benchmarks")
    assignment = ResearchAssignment.objects.select_for_update().get(pk=assignment.pk)
    if request.operation == "stop":
        plan = owned.filter(pk=request.evaluation).first()
        if plan is None:
            raise InputValidationError("Select an evaluation owned by this assignment")
        native_evaluation.cancel(plan)
        return describe(plan)
    prior = owned.filter(request_key=f"research:{action.pk}").first()
    if prior:
        return describe(prior)
    if assignment.result.get("selection_locked") and request.phase == "development":
        raise InputValidationError("Development is closed after final selection")
    if not participants or any(p.get("kind") == "external" for p in participants):
        raise InputValidationError("Choose one to four native model participants")
    jobs = {str(j) for j in assignment.campaigns.values_list("trials__job_id", flat=True) if j}
    for asset in ExperimentAsset.objects.filter(
        project=assignment.project, kind="candidate", definition__kind="checkpoint"
    ):
        binding = asset.definition["checkpoint"]
        if research_evidence.verified_model(assignment.project, binding):
            jobs.add(str(binding["job"]))
    if any(p.get("job") and str(p["job"]) not in jobs for p in participants):
        raise InputValidationError(
            "Trained participants must be owned by this assignment or published as verified project candidates"
        )
    if request.phase == "development":
        cell = source_cell(assignment, request.cell)
    else:
        _, partitions = owned_work(assignment)
        finals = (
            {
                str(c)
                for c in partitions.filter(members__role="final").values_list(
                    "members__cell_id", flat=True
                )
            }
            | {str(c) for c in assignment.campaigns.values_list("final_cell_id", flat=True)}
            | set(assignment.specification.get("sealed_cells", []))
        )
        if str(request.cell) not in finals or request.cell is None:
            raise InputValidationError("Final comparison requires an owned sealed final cell")
        if (
            owned.filter(final_cell_id=request.cell)
            .exclude(config__purpose="development", config__purpose__isnull=False)
            .exists()
        ):
            raise InputValidationError("This sealed comparison has already been admitted")
        if assignment.campaigns.filter(
            final_cell_id=request.cell, evaluation__isnull=False
        ).exists():
            raise InputValidationError("This sealed comparison has already been admitted")
        cell = Cell.objects.select_related("dataset").get(
            pk=request.cell, dataset__project=assignment.project
        )
        qualified = qualify_participants(
            assignment.project, participants, tool_calls=generation is not None
        )
        developed = {
            candidate_identity(p)
            for previous in owned.filter(state="completed", config__purpose="development")
            for p in previous.config["participants"]
        }
        for participant in qualified:
            measured_training = (
                participant["kind"] == "trained"
                and not participant.get("instructions")
                and assignment.campaigns.filter(
                    trials__job_id=participant.get("job"),
                    trials__job__validation_runs__state="completed",
                    trials__job__validation_runs__stream="development",
                ).exists()
            )
            if candidate_identity(participant) not in developed and not measured_training:
                raise InputValidationError(
                    "Every final candidate must have retained development measurements before selection"
                )
        lock_selection(assignment)
    remaining = int((assignment.deadline - timezone.now()).total_seconds())
    if remaining < 180:
        raise InputValidationError("The assignment has insufficient time for a native benchmark")
    requested_seconds = request.max_seconds
    request = request.model_copy(update={"max_seconds": min(request.max_seconds, remaining)})
    allocation = research.claim(
        agent,
        f"benchmark:{action.pk}",
        "benchmark_allocation",
        request.model_dump(mode="json"),
    )
    if allocation.state == "denied":
        raise InputValidationError(allocation.result["error"])
    plan = native_evaluation.create_plan(
        assignment.project,
        name=request.name,
        request_key=f"research:{action.pk}",
        final_cell=cell,
        participants=participants,
        baseline=request.baseline,
        inference=request.inference.model_dump(),
        generation=generation,
        purpose=request.phase,
        triggered_by=assignment.created_by,
    )
    leases = {
        stage: training_provider.compute_allowance(
            {"max_seconds": seconds, "max_cost_usd": None},
            gpu_type="H100",
            gpu_count=gpus,
        )
        for stage, seconds, gpus in (
            ("prepare", min(300, request.max_seconds // 3), 0),
            ("predict", request.max_seconds * 2 // 3, 1),
        )
    }
    stages = {
        "prepare": len(native_evaluation.preparation_groups(plan)),
        "predict": len(plan.config["participants"]),
    }
    allocation.reservation_usd = research.number(
        sum(
            lease["seconds"] * lease["compute_usd_per_second"] * stages[stage]
            for stage, lease in leases.items()
        )
    )
    allocation.save(update_fields=["reservation_usd"])
    plan.config = {
        **plan.config,
        "resource_leases": leases,
        "research": {
            "assignment": str(assignment.pk),
            "allocation": str(allocation.pk),
            "deadline": min(
                assignment.deadline, timezone.now() + timedelta(seconds=request.max_seconds)
            ).isoformat(),
            "requested_seconds": requested_seconds,
            "admitted_seconds": request.max_seconds,
        },
    }
    if request.phase == "final":
        bindings = {}
        selected_jobs = {
            str(job)
            for job in assignment.campaigns.filter(final_cell=cell, state="selected").values_list(
                "selected_trial__job_id", flat=True
            )
        }
        included_jobs = {
            p.get("job") for p in plan.config["participants"] if p["kind"] == "trained"
        }
        if selected_jobs - included_jobs:
            raise InputValidationError(
                "Include every selected candidate bound to this final cell in one frozen comparison"
            )
        for participant in plan.config["participants"]:
            if participant["kind"] != "trained":
                continue
            campaigns = assignment.campaigns.select_for_update().filter(
                selected_trial__job_id=participant.get("job"), final_cell=cell
            )
            for campaign in campaigns:
                if campaign.state != "selected" or campaign.evaluation_id:
                    raise InputValidationError(
                        "Qualify each selected campaign once through its frozen comparison"
                    )
                if campaign.specification.get("qualification") != generation:
                    raise InputValidationError("Use the campaign's declared qualification protocol")
                if (campaign.deadline - timezone.now()).total_seconds() < request.max_seconds:
                    raise InputValidationError(
                        "The benchmark exceeds the remaining campaign deadline"
                    )
                campaign.evaluation = plan
                campaign.state = "evaluating"
                campaign.save(update_fields=["evaluation", "state"])
                bindings[str(campaign.pk)] = participant["key"]
        plan.config["research"]["campaigns"] = bindings
    plan.save(update_fields=["config"])
    native_evaluation.launch(plan, user=assignment.created_by)
    research.complete(allocation, {"evaluation": str(plan.pk)})
    return describe(plan)
