import math
from datetime import datetime, timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from overbae.core.errors import InputValidationError
from overbae.core.model_registry import decision_models, openrouter_configured
from overbae.models import (
    Cell,
    FinetuningJob,
    NativeEvaluationPlan,
    TrainingCampaign,
    TrainingTrial,
)
from overbae.services import (
    context_graph,
    native_evaluation,
    research,
    research_evidence,
    research_science,
    research_team,
    training_campaigns,
    training_provider,
)
from overbae.services.decision_providers import (
    catalog,
    openrouter_models,
    qualify_participants,
)


def candidate_identity(participant):
    return context_graph.fingerprint(
        {k: v for k, v in participant.items() if k not in {"key", "name"}}
    )


def qualification_descriptor(assignment, request, *, retained=None):
    generation = request.generation.model_dump(mode="json") if request.generation else None
    qualified = qualify_participants(
        assignment.project,
        [p.model_dump(mode="json", exclude_none=True) for p in request.participants],
        tool_calls=generation is not None,
    )
    cell = Cell.objects.filter(pk=request.cell, dataset__project=assignment.project).first()
    if cell is None:
        raise InputValidationError("The pinned final input is unavailable")
    developed = {}
    for previous in NativeEvaluationPlan.objects.filter(
        project=assignment.project,
        state="completed",
        config__purpose="development",
        config__research__assignment__in=[
            str(key) for key in research_evidence.investigation(assignment)
        ],
    ).order_by("created_at", "pk"):
        if previous.results.get("completion", {}).get("status") != "complete":
            continue
        configured = {candidate_identity(p) for p in previous.config.get("participants", [])}
        for participant in previous.results.get("participants", []):
            identity = candidate_identity(participant)
            candidate = (
                previous.results.get("comparisons", {})
                .get(participant["key"], {})
                .get("raw", {})
                .get("candidate", {})
            )
            cards = candidate.get("benchmarks", {})

            def finite_metric(value):
                if isinstance(value, dict):
                    return any(finite_metric(child) for child in value.values())
                return type(value) in {int, float} and math.isfinite(value)

            if (
                identity in configured
                and cards
                and candidate.get("suite_manifest_sha256")
                and candidate.get("predictions_sha256")
                and all(
                    card.get("expected", 0) > 0
                    and card.get("scored") == card["expected"]
                    and finite_metric(card.get("metrics", {}))
                    for card in cards.values()
                )
            ):
                developed[identity] = {
                    "evaluation": str(previous.pk),
                    "candidate": identity,
                    "sample_manifest": candidate["suite_manifest_sha256"],
                    "predictions": candidate["predictions_sha256"],
                    "fingerprint": context_graph.fingerprint([previous.config, previous.results]),
                }
                prediction = previous.calls.get(f"final_{participant['key']}", {})
                if prediction.get("state") == "completed":
                    developed[identity]["artifact_identity"] = prediction.get("receipt", {}).get(
                        "artifact_identity"
                    )
    candidates, evidence = [], []
    for participant in sorted(qualified, key=lambda item: item["kind"] != "trained"):
        identity = candidate_identity(participant)
        proof, checkpoint = developed.get(identity), None
        baseline_identity = None
        if participant["kind"] == "trained":
            trial = (
                TrainingTrial.objects.select_related("job", "campaign")
                .filter(job_id=participant["job"], campaign__project=assignment.project)
                .first()
            )
            selected = (
                training_campaigns.selection_evidence(trial, trial.campaign.specification["metric"])
                if trial
                else None
            )
            job = FinetuningJob.objects.filter(
                project=assignment.project, pk=participant["job"]
            ).first()
            published = training_campaigns.published_checkpoint(job) if job else None
            if published and published["eligible"]:
                checkpoint = published["checkpoint"]["identity"]
                if proof is not None and (
                    not published["artifact_identity"]
                    or proof.get("artifact_identity") != published["artifact_identity"]
                ):
                    proof = None
                if (
                    selected
                    and selected["eligible"]
                    and not participant.get("instructions")
                    and proof is None
                ):
                    proof = {
                        "trial": str(trial.pk),
                        "checkpoint": checkpoint,
                        "fingerprint": context_graph.fingerprint(selected),
                    }
            if checkpoint is None:
                raise InputValidationError(
                    "Final trained candidates require exact eligible checkpoint evidence"
                )
        if (
            proof is None
            and participant["kind"] == "foundation"
            and participant["key"] == request.baseline
            and participant.get("job")
            and not participant.get("instructions")
        ):
            companion = next(
                (
                    candidate
                    for candidate in candidates
                    if candidate["participant"]["kind"] == "trained"
                    and candidate["participant"].get("job") == participant["job"]
                ),
                None,
            )
            if companion:
                baseline_identity = {
                    "kind": "unchanged_job_base",
                    "job": participant["job"],
                    "model": participant["model"],
                    "companion_checkpoint": companion["checkpoint"],
                    "companion_identity": companion["identity"],
                }
        if proof is None and baseline_identity is None:
            raise InputValidationError(
                "Every final candidate must have complete retained development measurements before selection"
            )
        candidate = {"participant": participant, "identity": identity, "checkpoint": checkpoint}
        if baseline_identity:
            candidate["baseline_identity"] = baseline_identity
        candidates.append(candidate)
        if proof is not None:
            evidence.append(proof)
    return {
        "candidates": candidates,
        "sealed": [{"cell": str(cell.pk), "fingerprint": cell.fingerprint}],
        "protocol": {
            "generation": generation,
            "baseline": request.baseline,
            "inference": request.inference.model_dump(mode="json"),
            "bootstrap_samples": 1000,
            "seed": 73491,
            "runtime": retained["protocol"]["runtime"] if retained else native_evaluation.runtime(),
        },
        "development": evidence,
    }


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


CATALOG_PAGE = 40
_METRIC_FIELDS = ("mean", "interval_95", "decisions", "groups")
_CARD_FIELDS = (
    "scored",
    "expected",
    "coverage",
    "missing_predictions",
    "invalid_predictions",
    "incompatible_predictions",
    "macro_f1",
    "expected_top1_ece",
)


def recorded_api_cost(plan, participant):
    """What the evaluation requests recorded, without a rate card or a pricing refresh."""
    usages = [
        attempt.get("usage", {})
        for row in plan.requests.filter(participant=participant)
        for attempt in (row.attempts or [{"usage": row.usage}])
    ]
    return {
        "recorded_evaluation_api_usd": sum(usage.get("response_cost") or 0 for usage in usages),
        "unknown_api_attempts": sum(usage.get("response_cost") is None for usage in usages),
    }


def measurements(plan):
    """Scores a completed benchmark recorded, without curves or provider receipts."""
    if plan.state != "completed" or not isinstance(plan.results, dict):
        return []
    owner = str((plan.config.get("research") or {}).get("assignment") or "")
    completion = plan.results.get("completion") or {}
    rows = []
    for participant in plan.results.get("participants") or []:
        if not isinstance(participant, dict):
            continue
        modes = plan.results.get("comparisons", {}).get(participant.get("key"), {})
        if not isinstance(modes, dict):
            continue
        spent = recorded_api_cost(plan, participant.get("key"))
        for mode, comparison in modes.items():
            candidate = (comparison or {}).get("candidate") or {}
            for name, card in (candidate.get("benchmarks") or {}).items():
                if not isinstance(card, dict):
                    continue
                metrics = card.get("metrics") if isinstance(card.get("metrics"), dict) else {}
                rows.append(
                    {
                        "run": owner,
                        "evaluation": str(plan.pk),
                        "phase": plan.config.get("purpose"),
                        "benchmark": name,
                        "calibration": mode,
                        "participant": {
                            key: participant.get(key) for key in ("key", "name", "model")
                        },
                        "completion": completion.get("status"),
                        "metrics": {
                            metric: {key: value[key] for key in _METRIC_FIELDS if key in value}
                            for metric, value in metrics.items()
                            if isinstance(value, dict)
                        },
                        **{key: card[key] for key in _CARD_FIELDS if key in card},
                        **{
                            key: spent[key]
                            for key in (
                                "recorded_evaluation_api_usd",
                                "unknown_api_attempts",
                            )
                            if key in spent
                        },
                    }
                )
    return rows


def score_reports(plan, binding):
    reports = []
    participants = plan.results.get("participants", [])
    baseline = next(
        (item for item in participants if item["key"] == plan.config.get("baseline")), None
    )
    for participant in participants:
        modes = plan.results.get("comparisons", {}).get(participant["key"], {})
        for mode, comparison in modes.items():
            candidate = comparison.get("candidate", {})
            cards = candidate.get("benchmarks", {})
            if not cards:
                continue
            single = len(cards) == 1
            name = next(iter(cards)) if single else None
            card = (
                cards[name]
                if single
                else {
                    "benchmarks": cards,
                    "macro_across_benchmarks": candidate.get("macro_across_benchmarks", {}),
                }
            )
            paired = comparison.get("benchmarks", {}).get(name, {}) if single else {}
            paired_metrics = {}
            for benchmark, measurements in comparison.get("benchmarks", {}).items():
                for metric, values in measurements.get("metrics", {}).items():
                    path = (
                        f"/report/metrics/{metric}/mean"
                        if single
                        else f"/report/benchmarks/{benchmark}/metrics/{metric}/mean"
                    )
                    paired_metrics[path] = {
                        "difference": values.get("candidate_minus_baseline"),
                        "interval_95": values.get("interval_95"),
                        "paired_decisions": measurements.get("paired_decisions"),
                        "expected": measurements.get("expected"),
                    }
            report = {
                **binding,
                "candidate_identity": candidate_identity(participant),
                "participant": participant,
                "benchmark": name,
                "calibration": mode,
                "protocol": context_graph.fingerprint(
                    {
                        "protocol": binding["protocol"],
                        "benchmark": name,
                        "calibration": mode,
                        "scorer": comparison.get("scorer"),
                        **({"benchmarks": sorted(cards)} if not single else {}),
                    }
                ),
                "sample_manifest": candidate.get("suite_manifest_sha256"),
                "evidence": {
                    "evaluation": str(plan.pk),
                    "predictions": candidate.get("predictions_sha256"),
                    "sample_manifest": candidate.get("suite_manifest_sha256"),
                    "benchmarks": {
                        benchmark: {
                            key: value.get(key)
                            for key in (
                                "scored",
                                "expected",
                                "missing_predictions",
                                "invalid_predictions",
                            )
                        }
                        for benchmark, value in cards.items()
                    },
                },
                "paired_comparison": {
                    "baseline": candidate_identity(baseline) if baseline else None,
                    "baseline_predictions": comparison.get("baseline", {}).get(
                        "predictions_sha256"
                    ),
                    "candidate_predictions": candidate.get("predictions_sha256"),
                    "sample_manifest": candidate.get("suite_manifest_sha256"),
                    "paired_sha256": comparison.get("paired_sha256"),
                    "paired_decisions": paired.get("paired_decisions"),
                    "expected": paired.get("expected"),
                    "metrics": paired_metrics,
                },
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
    return (
        plan.state not in {"completed", "failed", "paused", "cancelled"}
        or any(
            call.get("lease")
            or call.get("state") in {"submitting", "running", "submission_unknown"}
            for call in plan.calls.values()
        )
        or plan.requests.filter(state__in=["submitting", "running", "submission_unknown"]).exists()
    )


def pending(assignment):
    return any(active(plan) for plan in plans(assignment))


def reconcile(assignment, *, cancelling=False):
    for plan in plans(assignment):
        expired = datetime.fromisoformat(plan.config["research"]["deadline"]) <= timezone.now()
        if active(plan) and (cancelling or expired):
            native_evaluation.cancel(plan)


def owned_campaigns(assignment):
    return TrainingCampaign.objects.filter(project=assignment.project).filter(
        Q(research_assignment_id__in=research_evidence.owners(assignment))
        | Q(pk__in=research_evidence.campaigns(assignment).values("pk"))
    )


def admitted_jobs(assignment):
    return {
        str(job.pk)
        for job in FinetuningJob.objects.filter(project=assignment.project).prefetch_related(
            "retained_checkpoints"
        )
        if training_campaigns.published_checkpoint(job)["eligible"]
    }


def invoke(action, request):
    agent, assignment = action.agent, action.agent.assignment
    if request.operation == "catalog":
        jobs = admitted_jobs(assignment)
        checkpoints = [
            {
                "job": option["id"],
                "name": option["name"],
                "model": option["model"],
                "admission": "eligible"
                if option["id"] in jobs
                else "requires_verified_published_checkpoint",
                "qualification": option["qualification"],
                "participant": {
                    "key": "candidate",
                    "name": option["name"] or option["model"],
                    "kind": "trained",
                    "job": option["id"],
                },
            }
            for option in catalog(assignment.project)
            if option["kind"] == "trained"
        ]
        wanted = request.search.strip().lower()
        models = [
            {
                "model": model.slug,
                "name": model.name,
                "kind": "external",
                "probabilities": "native",
            }
            for model in decision_models()
        ] + [
            {
                "model": model["id"],
                "name": model["name"],
                "kind": "external",
                "probabilities": "answer_token",
                "context_length": model["context_length"],
                "usd_per_million_tokens": {
                    "prompt": model["prompt_price"],
                    "completion": model["completion_price"],
                },
            }
            for model in openrouter_models()
        ]
        models = [
            model
            for model in models
            if wanted in model["model"].lower() or wanted in model["name"].lower()
        ]
        page = slice(request.offset, request.offset + CATALOG_PAGE)
        return {
            "provider": "OpenRouter",
            "provider_configured": openrouter_configured(),
            "models": models[page],
            "models_total": len(models),
            "checkpoints": checkpoints[page],
            "checkpoints_total": len(checkpoints),
            "next_offset": request.offset + CATALOG_PAGE
            if max(len(models), len(checkpoints)) > request.offset + CATALOG_PAGE
            else None,
            "participant_contract": (
                "Participants are OpenRouter models (kind=external, model=<id>) and this "
                "project's trained checkpoints (kind=trained, job=<id>). Only OpenRouter models "
                "that report token probabilities are listed, because decisions are scored by "
                "accuracy and cross-entropy. Training catalogue models are not participants."
            ),
        }
    participants = [p.model_dump(mode="json", exclude_none=True) for p in request.participants]
    generation = request.generation.model_dump(mode="json") if request.generation else None
    owned = plans(assignment)
    if request.operation == "inspect":
        owned = plans(assignment, observe=True)
        if request.evaluation:
            owned = NativeEvaluationPlan.objects.filter(
                pk=request.evaluation,
                project=assignment.project,
            )
            if not owned.exists():
                raise InputValidationError("The requested benchmark is unavailable in this project")
        return research_evidence.visible(
            assignment, [describe(plan, detail=request.detail) for plan in owned]
        )
    if agent.parent_id:
        raise InputValidationError("Only the research owner may launch or stop benchmarks")
    if request.operation == "stop":
        plan = owned.filter(pk=request.evaluation).first()
        if plan is None:
            raise InputValidationError("Select an evaluation owned by this assignment")
        native_evaluation.cancel(plan, actor=agent)
        return describe(plan)
    return create(action, request, participants, generation)


@transaction.atomic
def create(action, request, participants, generation):
    # Research tools own source admission and import this native service for dispatch.
    from overbae.services.research_tools import experiment_partitions, source_cell

    agent, assignment = action.agent, action.agent.assignment
    research_science.experiment_for(assignment, lock=True)
    assignment = research_team.current_turn(agent).assignment
    owned = plans(assignment)
    prior = owned.filter(request_key=f"research:{action.pk}").first()
    if prior:
        return describe(prior)
    research_team.admit_mutation(agent)
    if assignment.result.get("selection_locked") and request.phase == "development":
        raise InputValidationError("Development is closed after final selection")
    if not participants:
        raise InputValidationError("Choose OpenRouter models or verified trained checkpoints")
    if any(p.get("kind") == "external" for p in participants) and not openrouter_configured():
        raise InputValidationError(
            "OpenRouter is not configured on this deployment, so its models cannot run. "
            "Tell the user; do not substitute another model."
        )
    jobs = admitted_jobs(assignment)
    if any(p.get("job") and str(p["job"]) not in jobs for p in participants):
        raise InputValidationError(
            "Job participants require a succeeded, reload-verified published checkpoint in this project"
        )
    if request.phase == "development":
        cell = source_cell(assignment, request.cell)
    else:
        # A later run of the experiment compares the models an earlier run trained, on the
        # final split an earlier run made.
        partitions = experiment_partitions(assignment)
        campaigns = research_evidence.experiment_campaigns(assignment)
        finals = (
            {
                str(c)
                for c in partitions.filter(members__role="final").values_list(
                    "members__cell_id", flat=True
                )
            }
            | {str(c) for c in campaigns.values_list("final_cell_id", flat=True)}
            | set(assignment.specification.get("sealed_cells", []))
        )
        if str(request.cell) not in finals or request.cell is None:
            raise InputValidationError(
                "Final comparison requires a sealed final cell from this experiment: a "
                "partition's final member, a campaign's final dataset or an admitted sealed cell"
            )
        if (
            NativeEvaluationPlan.objects.filter(
                project=assignment.project,
                config__research__assignment__in=[
                    str(key) for key in research_evidence.investigation(assignment)
                ],
                final_cell_id=request.cell,
            )
            .exclude(config__purpose="development", config__purpose__isnull=False)
            .exists()
        ):
            raise InputValidationError("This sealed comparison has already been admitted")
        if campaigns.filter(final_cell_id=request.cell, evaluation__isnull=False).exists():
            raise InputValidationError("This sealed comparison has already been admitted")
        cell = Cell.objects.select_related("dataset").get(
            pk=request.cell, dataset__project=assignment.project
        )
        descriptor = qualification_descriptor(
            assignment,
            request,
            retained=research_science.retained_qualification(assignment, action),
        )
        research_science.freeze(assignment, action=action, **descriptor)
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
        pinned_runtime=descriptor["protocol"]["runtime"] if request.phase == "final" else None,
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
        "predict": sum(p["kind"] != "external" for p in plan.config["participants"]),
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
        admitted_campaigns = TrainingCampaign.objects.filter(
            research_assignment_id__in=research_evidence.investigation(assignment),
            project=assignment.project,
        )
        selected_jobs = {
            str(job)
            for job in admitted_campaigns.filter(final_cell=cell, state="selected").values_list(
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
            campaigns = admitted_campaigns.select_for_update().filter(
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
