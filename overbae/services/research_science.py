import json

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from overbae.core.errors import InputValidationError
from overbae.models import (
    ComponentExecution,
    DatasetPipelineRun,
    ExperimentNodeExecution,
    ExperimentScope,
    NativeEvaluationPlan,
    PredictionEvaluation,
    PredictionSet,
    ResearchAction,
    ResearchAssignment,
    ResearchExperiment,
    TrainingCampaign,
    WorkshopTask,
)
from overbae.services import (
    context_graph,
    execution_mandates,
    research_effects,
    research_evidence,
    research_questions,
    research_requests,
    research_workshop,
    training_campaigns,
)
from overbae.services.judging.decisions import decision_question
from overbae.services.research_errors import ToolStateError


def experiment_for(assignment, *, lock=False):
    identifier = (
        assignment.experiment_revision.experiment_id
        if assignment.experiment_revision_id
        else assignment.execution_mandate.get("experiment")
    )
    query = ResearchExperiment.objects.select_for_update() if lock else ResearchExperiment.objects
    return (
        query.filter(pk=identifier, project_id=assignment.project_id).first()
        if identifier
        else None
    )


def require_adaptive(assignment):
    experiment = experiment_for(assignment)
    if assignment.result.get("selection_locked") or experiment and experiment.scientific_lock:
        raise InputValidationError(
            "Final qualification has frozen this experiment's scientific selection"
        )


def controller_chain(assignment, receipt=None):
    owners, nodes, actions = {assignment.pk}, set(), set()
    current = assignment
    if receipt is None:
        receipt = (
            ExperimentNodeExecution.objects.filter(
                execution_id=assignment.pk, action__state__in=["pending", "running"]
            )
            .select_related("action", "scope__parent")
            .filter(
                Q(action__arguments__phase="final")
                | Q(action__tool="training", action__arguments__operation="qualify")
            )
            .first()
        )
    while True:
        while receipt:
            nodes.add(receipt.pk)
            if receipt.action_id:
                actions.add(receipt.action_id)
            receipt = receipt.scope.parent
        task = current.specification.get("task", {})
        parent_id = task.get("flow_run") or task.get("controller_assignment")
        if not parent_id or str(parent_id) in {str(key) for key in owners}:
            break
        parent = ResearchAssignment.objects.filter(pk=parent_id, project=assignment.project).first()
        if parent is None:
            break
        if task.get("flow_run"):
            receipt = (
                ExperimentNodeExecution.objects.select_related("scope__parent")
                .filter(
                    execution_id=parent.pk,
                    action__result__assignment=str(current.pk),
                    node=task.get("node"),
                )
                .first()
            )
            if receipt is None or current.request_key != f"flow-research:{receipt.pk}":
                break
        else:
            action = ResearchAction.objects.filter(
                pk=task.get("controller_action"), agent__assignment=parent
            ).first()
            if action is None:
                break
            actions.add(action.pk)
        owners.add(parent.pk)
        current = parent
    return owners, nodes, actions


def post_qualification(node_receipt, qualifiers):
    if node_receipt.state != "pending" or node_receipt.action_id:
        return False
    document = node_receipt.scope.document
    downstream = {item.node for item in qualifiers if item.scope_id == node_receipt.scope_id}
    for _ in document["nodes"]:
        discovered = {edge["target"] for edge in document["edges"] if edge["source"] in downstream}
        if discovered <= downstream:
            break
        downstream |= discovered
    if node_receipt.node not in downstream:
        return False
    node = next(item for item in document["nodes"] if item["id"] == node_receipt.node)
    return node["kind"] in {
        "publish",
        "inference",
        "performance",
        "verify_deployment",
        "condition",
        "join",
        "compare",
        "stop",
    }


def pending(assignment, receipt=None):
    # Qualification waits on sibling work, never the controllers waiting for itself.
    from overbae.services.experiment_execution import has_unconfirmed_work
    from overbae.services.research_tools import owned_work

    owners = research_evidence.investigation(assignment)
    experiment = experiment_for(assignment)
    if (
        experiment
        and research_effects.pending_pipelines(
            DatasetPipelineRun.objects.filter(
                dataset__project=assignment.project,
                specification__context__experiment=str(experiment.pk),
                mode="preview",
            )
        ).exists()
    ):
        return True
    controllers, ancestors, controller_actions = controller_chain(assignment, receipt)
    qualifiers = [
        node
        for node in ExperimentNodeExecution.objects.filter(execution_id__in=owners).select_related(
            "scope"
        )
        if any(
            item["id"] == node.node and item["kind"] == "qualify"
            for item in node.scope.document["nodes"]
        )
    ]
    for campaign in TrainingCampaign.objects.filter(research_assignment_id__in=owners):
        if campaign.state == "running" or training_campaigns.unsettled(campaign):
            return True
    for node_receipt in (
        ExperimentNodeExecution.objects.filter(
            execution_id__in=owners, state__in=["pending", "running", "waiting"]
        )
        .exclude(pk__in=ancestors)
        .select_related("scope")
    ):
        if post_qualification(node_receipt, qualifiers):
            continue
        node = next(
            (n for n in node_receipt.scope.document["nodes"] if n["id"] == node_receipt.node), {}
        )
        if (
            node.get("kind") in {"subflow", "map", "iterate"}
            and ExperimentScope.objects.filter(parent=node_receipt).exists()
        ):
            continue
        if node.get("kind") not in {"qualify"}:
            return True
    development = NativeEvaluationPlan.objects.filter(
        project=assignment.project,
        config__research__assignment__in=[str(key) for key in owners],
        config__purpose="development",
    )
    if (
        development.exclude(state__in=["completed", "failed", "cancelled"]).exists()
        or research_effects.pending_calls(development).exists()
    ):
        return True
    if (
        PredictionSet.objects.filter(
            assignment_id__in=owners, state__in=["pending", "running"]
        ).exists()
        or PredictionEvaluation.objects.filter(
            assignment_id__in=owners, run__status__in=["pending", "running"]
        ).exists()
        or ComponentExecution.objects.filter(
            action__agent__assignment_id__in=owners, state__in=["queued", "running"]
        ).exists()
        or WorkshopTask.objects.filter(parent_assignment_id__in=owners)
        .exclude(state__in=["completed", "failed", "cancelled", "exhausted"])
        .exists()
        or research_workshop.pending_effects(owners)
    ):
        return True
    for owner in ResearchAssignment.objects.filter(pk__in=owners):
        if has_unconfirmed_work(owner):
            return True
        pipelines, partitions = owned_work(owner)
        if (
            research_effects.pending_pipelines(pipelines).exists()
            or partitions.filter(state__in=["queued", "running"]).exists()
        ):
            return True
    for action in (
        ResearchAction.objects.filter(
            agent__assignment_id__in=owners, state__in=["pending", "running", "unknown"]
        )
        .exclude(pk__in=controller_actions)
        .values("tool", "arguments")
    ):
        if execution_mandates.operation_family(action["tool"], action["arguments"]) in {
            "prepare",
            "train",
            "evaluate",
            "serve",
        }:
            return True
    if ResearchAction.objects.filter(
        agent__assignment_id__in=owners, tool="model", state="running"
    ).exists():
        return True
    return (
        ResearchAction.objects.filter(
            agent__assignment_id__in=owners,
            tool="workspace",
            arguments__operation="python",
            result__state__in=["accepted", "running"],
        )
        .exclude(agent__workspace__has_key="stopped_at")
        .exists()
    )


def campaign_manifest(assignment):
    candidates, sealed, protocols = [], {}, []
    experiment = experiment_for(assignment)
    existing = (
        experiment.scientific_lock if experiment else assignment.result.get("scientific_lock", {})
    )
    pinned = {
        item["campaign"]: item["protocol"]
        for item in existing.get("qualifications", {}).get("campaigns", {}).get("protocol", [])
    }
    for campaign in (
        TrainingCampaign.objects.filter(
            research_assignment_id__in=research_evidence.investigation(assignment),
            selected_trial__isnull=False,
            final_cell__isnull=False,
        )
        .select_related("selected_trial__job__cell__dataset", "final_cell")
        .order_by("pk")
    ):
        evidence = training_campaigns.selection_evidence(
            campaign.selected_trial, campaign.specification["metric"]
        )
        if not evidence["eligible"]:
            raise InputValidationError(
                "Every final candidate requires retained eligible development evidence"
            )
        candidates.append(
            {
                "campaign": str(campaign.pk),
                "trial": str(campaign.selected_trial_id),
                "checkpoint": evidence["checkpoint"]["identity"],
            }
        )
        sealed[str(campaign.final_cell_id)] = {
            "cell": str(campaign.final_cell_id),
            "fingerprint": campaign.final_cell.fingerprint,
        }
        protocols.append(
            {
                "campaign": str(campaign.pk),
                "protocol": training_campaigns.qualification_protocol(
                    campaign, pinned.get(str(campaign.pk))
                ),
            }
        )
    return {
        "candidates": candidates,
        "sealed": [sealed[key] for key in sorted(sealed)],
        "protocol": protocols,
    }


def qualification_key(action):
    receipt = ExperimentNodeExecution.objects.filter(action=action).first() if action else None
    return f"node:{receipt.pk}" if receipt else f"action:{action.pk}" if action else "selection"


def retained_qualification(assignment, action):
    experiment = experiment_for(assignment)
    frozen = (
        experiment.scientific_lock
        if experiment
        else ResearchAssignment.objects.get(pk=assignment.pk).result.get("scientific_lock", {})
    )
    return (frozen or {}).get("qualifications", {}).get(qualification_key(action))


@transaction.atomic
def freeze(
    assignment,
    *,
    candidates=(),
    sealed=(),
    protocol=None,
    development=(),
    action=None,
    qualification="selection",
):
    experiment = experiment_for(assignment, lock=True)
    assignment = ResearchAssignment.objects.select_for_update().get(pk=assignment.pk)
    receipt = (
        ExperimentNodeExecution.objects.select_related("scope__parent", "action")
        .filter(action=action)
        .first()
        if action
        else None
    )
    key = qualification if qualification != "selection" else qualification_key(action)
    if pending(assignment, receipt):
        raise InputValidationError(
            "Settle all adaptive work in this experiment before qualification"
        )
    existing = (
        experiment.scientific_lock if experiment else assignment.result.get("scientific_lock")
    )
    requested = json.loads(
        context_graph.canonical(
            {
                "candidates": list(candidates),
                "sealed": list(sealed),
                "protocol": protocol,
                "development": list(development),
            }
        )
    )
    if existing:
        retained = existing.get("qualifications", {}).get(key)
        if retained != requested:
            raise InputValidationError(
                "Qualification must retain its frozen candidate, input, development evidence and protocol identities"
            )
    else:
        qualifications = qualification_manifest(assignment)
        if key in qualifications and qualifications[key] != requested:
            raise InputValidationError("Qualification differs from its admitted flow definition")
        qualifications[key] = requested
        qualifications = dict(sorted(qualifications.items()))
        manifest = []
        for campaign in TrainingCampaign.objects.filter(
            research_assignment_id__in=research_evidence.investigation(assignment)
        ).prefetch_related("trials__job"):
            for trial in campaign.trials.all():
                evidence = training_campaigns.selection_evidence(
                    trial, campaign.specification["metric"]
                )
                if evidence["eligible"]:
                    manifest.append(
                        {"trial": str(trial.pk), "campaign": str(campaign.pk), **evidence}
                    )
        existing = json.loads(
            context_graph.canonical(
                {
                    "run": str(assignment.pk),
                    "candidates": list(candidates),
                    "eligible": manifest,
                    "sealed": list(sealed),
                    "protocol": protocol,
                    "qualifications": qualifications,
                    "at": timezone.now().isoformat(),
                }
            )
        )
        if experiment:
            experiment.scientific_lock = existing
            experiment.save(update_fields=["scientific_lock"])
    assignment.result = {
        **assignment.result,
        "selection_locked": existing["at"],
        "scientific_lock": existing,
    }
    assignment.save(update_fields=["result"])
    for other in (
        ResearchAssignment.objects.select_for_update()
        .filter(pk__in=research_evidence.investigation(assignment))
        .exclude(pk=assignment.pk)
        .order_by("pk")
    ):
        other.result = {**other.result, "selection_locked": existing["at"]}
        other.save(update_fields=["result"])
    return existing


def qualification_manifest(assignment):
    # These resolvers read retained inputs; advancing the graph here would admit effects.
    from overbae.services import experiment_engine, experiment_execution, research_benchmarks
    from overbae.services.research_contract import Benchmark

    qualifications = {}
    training_cells, benchmark_cells = set(), []
    campaigns = campaign_manifest(assignment)
    if campaigns["candidates"]:
        qualifications["campaigns"] = {**campaigns, "development": []}
    owners = research_evidence.investigation(assignment)
    seen = set()
    for node_receipt in (
        ExperimentNodeExecution.objects.filter(execution_id__in=owners)
        .select_related("scope__execution__assignment", "action")
        .order_by("scope_id", "node", "-attempt")
    ):
        identity = (node_receipt.scope_id, node_receipt.node)
        if identity in seen:
            continue
        seen.add(identity)
        if node_receipt.state in {"skipped", "cancelled"}:
            continue
        node = next(
            item for item in node_receipt.scope.document["nodes"] if item["id"] == node_receipt.node
        )
        operation = node.get("operation") or {}
        arguments = operation.get("arguments", {})
        is_training = (
            operation.get("tool") == "training" and arguments.get("operation") == "qualify"
        )
        if not is_training and (
            operation.get("tool") != "benchmark" or arguments.get("phase") != "final"
        ):
            continue
        inputs = experiment_engine.inputs_for(
            node_receipt.scope, node, experiment_engine.latest_nodes(node_receipt.scope)
        )
        if is_training:
            campaign_id = inputs.get("model", {}).get("campaign")
            campaign = (
                TrainingCampaign.objects.filter(
                    pk=campaign_id, research_assignment_id__in=owners
                ).first()
                if campaign_id
                else None
            )
            if campaign and campaign.final_cell_id:
                training_cells.add(str(campaign.final_cell_id))
            continue
        request = Benchmark.model_validate(experiment_execution.arguments(node, inputs))
        benchmark_cells.append(str(request.cell))
        qualifications[f"node:{node_receipt.pk}"] = research_benchmarks.qualification_descriptor(
            node_receipt.scope.execution.assignment, request
        )
    if training_cells.intersection(benchmark_cells) or len(set(benchmark_cells)) != len(
        benchmark_cells
    ):
        raise InputValidationError(
            "A sealed input cannot admit both a shared benchmark and another qualification"
        )
    return qualifications


def development_evidence(assignment, reference):
    kind, _, identifier = reference.partition(":")
    owners = research_evidence.investigation(assignment)
    if kind == "run":
        run = ResearchAssignment.objects.filter(
            pk=identifier, pk__in=owners, execution__isnull=False
        ).first()
        if run is None or run.state not in {
            "completed",
            "unmet",
            "blocked",
            "cancelled",
            "exhausted",
        }:
            raise InputValidationError("Cite a settled run from this experiment")
        if run.result.get("selection_locked") or final_evidence(run.result.get("outputs", {})):
            raise InputValidationError("Final qualification cannot guide adaptive continuation")

        def measured(value):
            if isinstance(value, dict):
                if (
                    value.get("phase") == "development"
                    and value.get("protocol")
                    and value.get("sample_manifest")
                    and isinstance(value.get("report"), dict)
                ):
                    return True
                return any(measured(child) for child in value.values())
            return isinstance(value, list) and any(measured(child) for child in value)

        measured_nodes = []
        for node in run.execution.nodes.filter(state="completed").select_related(
            "action", "scope", "reused_from__action"
        ):
            seen = set()
            while node.reused_from_id and node.pk not in seen:
                seen.add(node.pk)
                node = node.reused_from
            measured_nodes.append(node)
        preparation = any(
            node.action_id
            and node.action.tool == "platform"
            and node.action.arguments.get("name")
            in {"create_data_partition", "run_dataset_pipeline", "prepare_dataset"}
            and node.outputs
            for node in measured_nodes
        )
        if (
            not run.result.get("failed_nodes")
            and not preparation
            and not any(measured(node.outputs) for node in measured_nodes)
        ):
            raise InputValidationError("The run has no retained measurement or failure evidence")
        return {"reference": reference, "fingerprint": context_graph.fingerprint(run.result)}
    if kind == "evaluation":
        plan = NativeEvaluationPlan.objects.filter(
            pk=identifier,
            project=assignment.project,
            state__in=["completed", "failed"],
            config__research__assignment__in=[str(value) for value in owners],
            config__purpose="development",
        ).first()
        if plan is None:
            raise InputValidationError("Cite a settled development evaluation from this experiment")
        return {"reference": reference, "fingerprint": context_graph.fingerprint(plan.results)}
    if kind == "comparison":
        node = (
            ExperimentNodeExecution.objects.filter(
                pk=identifier, execution_id__in=owners, state="completed"
            )
            .select_related("scope")
            .first()
        )
        definition = (
            next((item for item in node.scope.document["nodes"] if item["id"] == node.node), {})
            if node
            else {}
        )
        scores = node.outputs.get("scores", {}) if node else {}
        if definition.get("kind") != "compare" or final_evidence(scores):
            raise InputValidationError("Cite a retained development comparison")
        return {
            "reference": reference,
            "fingerprint": context_graph.fingerprint(scores),
            "accepted": bool(
                scores.get("selected")
                and scores.get("coverage", {}).get("complete")
                and scores.get("policy")
            ),
        }
    if kind == "action":
        action = ResearchAction.objects.filter(
            pk=identifier,
            agent__assignment_id__in=owners,
        ).first()
        reason = (
            "unavailable"
            if action is None
            else "not_measurement"
            if action.tool not in {"benchmark", "score", "compare", "flow_receipt"}
            else "unsettled"
            if action.state != "completed"
            else "final_evidence"
            if final_evidence(action.arguments) or final_evidence(action.result)
            else None
        )
        if reason:
            raise ToolStateError(
                "Cite retained development measurements",
                details={
                    "reference": reference,
                    "reason": reason,
                    "accepted_reference_kinds": ["run", "evaluation", "comparison", "action"],
                    "requirement": (
                        "Use a settled development measurement or a settled failed run from "
                        "this experiment. Training and inspection receipts are not measurements. "
                        "An ordinary authorized measurement does not require this decision."
                    ),
                },
            )
        from overbae.services import (
            experiment_execution,  # Execution dispatch imports scientific admission.
        )

        observed = experiment_execution.observe(action)
        if final_evidence(observed):
            raise ToolStateError(
                "Final qualification cannot guide adaptive continuation",
                details={"reference": reference, "reason": "final_evidence"},
            )
        if not observed or observed["state"] not in {"completed", "failed"}:
            raise ToolStateError(
                "A launch receipt is not settled development evidence",
                details={
                    "reference": reference,
                    "reason": "unsettled",
                    "recovery": "Observe the admitted measurement until it settles; do not resubmit it.",
                },
            )
        return {"reference": reference, "fingerprint": context_graph.fingerprint(observed)}
    raise InputValidationError(
        "Evidence must name a retained run, evaluation or measurement action"
    )


def final_evidence(value):
    if isinstance(value, dict):
        return (
            value.get("phase") == "final"
            or value.get("purpose") == "final"
            or value.get("access") in {"final_data", "final_results"}
            or any(final_evidence(child) for child in value.values())
        )
    return isinstance(value, list) and any(final_evidence(child) for child in value)


def decision_state(action, request, *, lock=False):
    assignment = ResearchAssignment.objects.select_related(
        "project", "created_by", "experiment_revision"
    ).get(pk=action.agent.assignment_id)
    execution_mandates.require(assignment, "author")
    experiment = experiment_for(assignment, lock=lock)
    if experiment is None:
        raise InputValidationError("Scientific decisions belong to an admitted experiment")
    parent = ResearchAssignment.objects.filter(
        pk=request.parent_run,
        project=assignment.project,
        experiment_revision__experiment=experiment,
        execution__isnull=False,
    ).first()
    if parent is None:
        raise InputValidationError("Select a parent run from this experiment")
    if request.expected_revision != experiment.version:
        raise ToolStateError(
            "The scientific decision refers to a stale experiment revision",
            details={
                "reason": "stale_revision",
                "experiment": str(experiment.pk),
                "supplied_revision": request.expected_revision,
                "current_revision": experiment.version,
                "recovery": "Inspect the current experiment and reconsider the decision before retrying.",
            },
        )
    if request.outcome in {"investigate", "continue", "satisfied"}:
        require_adaptive(assignment)
    evidence = [development_evidence(assignment, ref) for ref in request.evidence]
    if request.outcome in {"investigate", "continue", "satisfied"} and not evidence:
        raise InputValidationError("This scientific outcome requires measured evidence")
    if request.outcome == "satisfied":
        accepted = any(item.get("accepted") for item in evidence)
        if not accepted:
            raise InputValidationError("Satisfied requires an accepted comparison receipt")
    return assignment, experiment, evidence


def acceptance_requests(assignment):
    requests, seen = [], set()
    while assignment is not None:
        if assignment.pk in seen:
            raise InputValidationError("The controlling scientific request forms a cycle")
        seen.add(assignment.pk)
        if assignment.user_messages.filter(state="pending").exists() or research_questions.pending(
            assignment
        ):
            raise InputValidationError(
                "Address the pending user follow-up before declaring satisfaction"
            )
        requests.append(
            {
                "assignment": str(assignment.pk),
                "objective": assignment.specification.get("objective", ""),
                "acceptance": assignment.specification.get("acceptance", []),
                "constraints": assignment.specification.get("constraints", {}),
                "instructions": assignment.specification.get("task", {}).get("instructions", ""),
                "request": research_requests.for_assignment(assignment)
                or {"amendments": research_requests.amendments(assignment)},
            }
        )
        assignment = execution_mandates.parent_assignment(assignment)
    return requests


def satisfaction_evidence(assignment, experiment, request, evidence):
    revision = experiment.revisions.get(number=experiment.version)
    comparisons = [
        {
            "reference": item["reference"],
            "fingerprint": item["fingerprint"],
            "outputs": ExperimentNodeExecution.objects.get(
                pk=item["reference"].partition(":")[2]
            ).outputs,
        }
        for item in evidence
        if item["reference"].startswith("comparison:")
    ]
    return {
        "objective": assignment.specification["objective"],
        "acceptance": assignment.specification.get("acceptance", {}),
        "constraints": assignment.specification.get("constraints", {}),
        "experiment_objective": experiment.objective,
        "requests": acceptance_requests(assignment),
        "revision": {
            "number": revision.number,
            "fingerprint": revision.fingerprint,
            "document": revision.document,
        },
        "decision": request.model_dump(mode="json"),
        "evidence_identities": evidence,
        "comparisons": comparisons,
    }


def record(action, request):
    # The independent review may call a provider; hold the experiment lock only for revalidation.
    from overbae.services import research_acceptance

    assignment, experiment, evidence = decision_state(action, request)
    review, reviewed = None, None
    if request.outcome == "satisfied":
        reviewed = satisfaction_evidence(assignment, experiment, request, evidence)
        review = research_acceptance.assessment(
            action.agent,
            {
                "scientific_outcome": "satisfied",
                "experiment": str(experiment.pk),
                "parent_run": str(request.parent_run),
                "revision": request.expected_revision,
            },
            reviewed,
            {
                "declared_acceptance": decision_question(
                    "Do these exact development comparisons establish every declared acceptance requirement "
                    "for the selected candidate, including subgroup minima and regression constraints? "
                    "The assignment, experiment and user requests are authoritative; apply later user amendments "
                    "to earlier instructions. An agent's criterion cannot weaken them. "
                    "Aggregate improvement does not compensate for a failed subgroup requirement. "
                    "Missing required evidence is insufficient. Selecting the baseline is acceptable only "
                    "when it independently meets the declared goal."
                )
            },
        )
        if not review.get("accepted"):
            raise InputValidationError(
                "The retained comparison does not satisfy the declared acceptance requirements"
            )
    with transaction.atomic():
        assignment, experiment, evidence = decision_state(action, request, lock=True)
        if reviewed is not None and context_graph.fingerprint(
            satisfaction_evidence(assignment, experiment, request, evidence)
        ) != context_graph.fingerprint(reviewed):
            raise InputValidationError("The scientific evidence changed during acceptance review")
        return {
            **request.model_dump(mode="json"),
            "experiment": str(experiment.pk),
            "evidence_identities": evidence,
            **(
                {
                    "acceptance": {
                        "receipt": review["receipt"],
                        "evidence_fingerprint": context_graph.fingerprint(reviewed),
                    }
                }
                if review
                else {}
            ),
        }


def admit(experiment, *, controller, admission, revision, execution_fingerprint):
    if experiment.scientific_lock:
        raise InputValidationError("Final qualification has frozen this experiment")
    prior = ResearchAssignment.objects.filter(
        experiment_revision__experiment=experiment, execution__isnull=False
    )
    if not controller:
        return admission or {"kind": "configured_rerun" if prior.exists() else "initial"}
    assignment = controller.agent.assignment
    require_adaptive(assignment)
    if not prior.exists() and (not admission or admission.get("kind") == "initial"):
        return {"kind": "initial"}
    previous = prior.select_related("execution").order_by("-created_at", "-pk").first()
    prior_ids = [str(value) for value in prior.values_list("pk", flat=True)]
    if (
        previous is not None
        and (not admission or admission.get("kind") in {"initial", "configured_rerun"})
        and previous.state == "unmet"
        and not prior.exclude(state="unmet").exists()
        and not prior.filter(execution__lease__isnull=False).exists()
        and previous.execution.nodes.filter(state="failed").exists()
        and not ExperimentNodeExecution.objects.filter(
            execution_id__in=prior_ids, action__isnull=False
        ).exists()
        and not ResearchAction.objects.filter(agent__assignment__in=prior).exists()
        and not ResearchAssignment.objects.filter(project_id=experiment.project_id)
        .filter(
            Q(specification__task__flow_run__in=prior_ids)
            | Q(specification__task__controller_assignment__in=prior_ids)
        )
        .exists()
        and not research_effects.pending(prior)
    ):
        return {
            "kind": "configured_rerun",
            "prior_run": str(previous.pk),
            "reason": "pre_execution_correction",
            "previous_fingerprint": previous.execution.fingerprint,
            "execution_fingerprint": execution_fingerprint,
        }
    if not admission or admission.get("kind") != "adaptive":
        raise InputValidationError(
            "A previously executed flow requires a retained scientific decision"
        )
    decision = ResearchAction.objects.filter(
        Q(agent__assignment__experiment_revision__experiment=experiment)
        | Q(agent__assignment__execution_mandate__experiment=str(experiment.pk)),
        pk=admission.get("decision"),
        agent__assignment__project_id=experiment.project_id,
        tool="experiment_decision",
        state="completed",
    ).first()
    if (
        decision is None
        or decision.result.get("outcome") not in {"investigate", "continue"}
        or decision.result.get("parent_run") != admission.get("parent_run")
    ):
        raise InputValidationError("The continuation decision does not match this run admission")
    if (
        decision.result.get("expected_revision") != experiment.version
        or revision != experiment.version
    ):
        raise ToolStateError(
            "The flow changed after its continuation decision was recorded",
            details={
                "reason": "stale_decision_revision",
                "decision": str(decision.pk),
                "decision_revision": decision.result.get("expected_revision"),
                "run_revision": revision,
                "current_revision": experiment.version,
                "recovery": (
                    "Reconsider the evidence and saved change, record a new decision for the "
                    "current revision, then run that revision without further edits."
                ),
            },
        )
    evidence = [development_evidence(assignment, ref) for ref in decision.result["evidence"]]
    if evidence != decision.result.get("evidence_identities"):
        raise InputValidationError(
            "The retained decision's development evidence changed; record a new decision"
        )
    return {**admission, "decision_fingerprint": decision.fingerprint, "revision": revision}
