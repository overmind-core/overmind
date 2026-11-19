import hashlib
import io
import json
from datetime import timedelta
from pathlib import Path
from uuid import UUID

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from pydantic import ValidationError

from agent_runtime.tool_contract import ToolArgumentsError
from overbae.core.errors import InputValidationError
from overbae.models import (
    Cell,
    DataPartitionMember,
    DataPartitionPlan,
    DatasetPipelineRun,
    FinetuningJob,
    InferenceRequest,
    NativeEvaluationPlan,
    ResearchAgent,
    ResearchAssignment,
    TrainingCampaign,
    TrainingCampaignDecision,
    TrainingTrial,
)
from overbae.services import (
    context_graph,
    context_query,
    research,
    research_acceptance,
    research_benchmarks,
    research_catalogue,
    research_continuity,
    research_evidence,
    research_experiments,
    research_requests,
    research_services,
    research_serving,
    research_team,
    research_workshop,
    research_workspace,
    training_agent,
    training_campaign_agent,
    training_campaigns,
    training_execution,
    training_preparation,
    training_sources,
)
from overbae.services.datasets import (
    context,
    partition_plans,
    paths,
    pipeline_packages,
    preparation,
    rows,
    store,
    workbench,
)
from overbae.services.research_contract import TOOLS
from overbae.services.training_campaign_contract import (
    CampaignDecision,
    CampaignRequest,
)
from overbae.services.training_contract import dataset_objective
from overbae.tasks.context_graph import refresh_project
from overbae.tasks.training_preparation import inspect_preparation

PLATFORM_READS = set(research_services.READS)
PLATFORM_WRITES = set(research_services.WRITES)


def argument_failure(exc):
    if isinstance(exc, ToolArgumentsError):
        return {
            "error": str(exc),
            "type": "ToolArgumentsError",
            "details": exc.details,
            "recovery": "Correct the named fields using this tool's attached schema before retrying.",
        }
    validation = exc if isinstance(exc, ValidationError) else exc.__cause__
    if not isinstance(validation, ValidationError):
        return {"error": str(exc)[:2000], "type": type(exc).__name__}
    return {
        "error": "Invalid tool arguments",
        "type": "ValidationError",
        "details": [
            {"field": ".".join(map(str, item["loc"])), "message": item["msg"]}
            for item in validation.errors(include_input=False, include_url=False)[:20]
        ],
        "recovery": "Correct the named fields using this tool's attached schema before retrying.",
    }


def owned_work(assignment):
    keys = [
        f"research:{pk}" for pk in assignment.agents.values_list("actions__pk", flat=True) if pk
    ]
    owned_keys = Q(request_key__in=keys)
    for task in research_workshop.owned(assignment):
        owned_keys |= Q(request_key__startswith=f"resident:{task.pk}:")
    pipelines = DatasetPipelineRun.objects.filter(
        owned_keys, dataset__project=assignment.project
    ).select_related("output", "dataset")
    partitions = DataPartitionPlan.objects.filter(
        owned_keys, project=assignment.project
    ).prefetch_related("members__cell")
    return pipelines, partitions


def work_evidence(assignment):
    pipelines, partitions = owned_work(assignment)
    from overbae.services import component_execution, experiment_predictions, experiment_scoring

    return {
        "workshop": research_workshop.observations(assignment),
        "components": component_execution.observations(assignment),
        "predictions": experiment_predictions.observations(assignment),
        "scores": experiment_scoring.observations(assignment),
        "pipelines": [
            {
                "id": str(run.pk),
                "state": run.state,
                "error": run.error,
                "output": str(run.output_id) if run.output_id else None,
            }
            for run in pipelines
        ],
        "partitions": [
            {
                "id": str(plan.pk),
                "state": plan.state,
                "error": plan.error,
                "members": [{"role": m.role, "cell": str(m.cell_id)} for m in plan.members.all()],
            }
            for plan in partitions
        ],
    }


def stop_work(assignment):
    from overbae.innermind import runs
    from overbae.models import PredictionEvaluation, PredictionSet
    from overbae.services import (  # Native admission uses source_cell.
        component_execution,
        experiment_native,
        experiment_predictions,
    )

    research_workshop.cancel(assignment)
    experiment_native.cancel(assignment)
    component_execution.cancel(assignment)
    for predictions in PredictionSet.objects.filter(
        assignment=assignment, state__in=["pending", "running"]
    ):
        experiment_predictions.cancel(predictions)
    for evaluation in PredictionEvaluation.objects.filter(
        assignment=assignment, run__status__in=["pending", "running"]
    ).select_related("run"):
        runs.cancel(evaluation.run)
    pipelines, partitions = owned_work(assignment)
    for run in pipelines.exclude(state__in=["completed", "failed", "cancelled"]):
        workbench.cancel_run(assignment.project, run.pk)
    for plan in partitions.exclude(state__in=["completed", "failed", "cancelled"]):
        partition_plans.cancel(plan)


def source_lineage(cell):
    process = preparation.describe(cell.dataset, cell=cell, include_siblings=False)
    cells = {str(node["cell"].pk): node["cell"] for node in process["nodes"]}
    parents = {}
    for edge in process["edges"]:
        parents.setdefault(edge["target"], []).append(edge["source"])
    pending, visited = [str(cell.pk)], set()
    while pending:
        key = pending.pop()
        if key in visited:
            continue
        visited.add(key)
        pending.extend(parents.get(key, []))
    return [cells[key] for key in visited]


def sealed_cells(assignment):
    project = assignment.project
    sealed = set(assignment.specification.get("sealed_cells", []))
    for spec in ResearchAssignment.objects.filter(project=project).values_list(
        "specification", flat=True
    ):
        sealed.update(spec.get("sealed_cells", []))
    sealed.update(
        str(c)
        for c in DataPartitionMember.objects.filter(
            plan__project=project, role="final"
        ).values_list("cell_id", flat=True)
    )
    sealed.update(
        str(c)
        for c in FinetuningJob.objects.filter(project=project, eval_cell__isnull=False).values_list(
            "eval_cell_id", flat=True
        )
    )
    sealed.update(
        str(c)
        for c in TrainingCampaign.objects.filter(
            project=project, final_cell__isnull=False
        ).values_list("final_cell_id", flat=True)
    )
    sealed.update(
        str(c)
        for c in NativeEvaluationPlan.objects.filter(project=project)
        .exclude(config__purpose="development", config__purpose__isnull=False)
        .values_list("final_cell_id", flat=True)
        if c
    )
    return sealed


def denied_cells(assignment):
    project = assignment.project
    sealed = sealed_cells(assignment)
    denied = set(sealed)
    traced = set()
    for cell in Cell.objects.filter(pk__in=sealed, dataset__project=project).select_related(
        "dataset"
    ):
        if str(cell.pk) in traced:
            continue
        ancestors = {str(parent.pk) for parent in source_lineage(cell)}
        denied.update(ancestors)
        traced.update(ancestors)
        if len(denied) > 2000:
            raise InputValidationError("Research data lineage exceeds the inspection limit")
    return sealed, denied


def source_boundary(assignment):
    sealed, denied = denied_cells(assignment)
    fingerprints = dict(Cell.objects.filter(pk__in=denied).values_list("pk", "fingerprint"))
    return (
        sealed,
        denied,
        set(fingerprints.values()),
        {value for key, value in fingerprints.items() if str(key) in sealed},
    )


def source_cell(assignment, identifier, *, boundary=None):
    cell = (
        Cell.objects.select_related("dataset")
        .filter(pk=identifier, dataset__project=assignment.project, state="ok")
        .first()
    )
    if cell is None:
        raise InputValidationError("The source cell is unavailable in this project")
    sealed, denied, hashes, sealed_hashes = boundary or source_boundary(assignment)
    if str(cell.pk) in denied or cell.fingerprint in hashes:
        raise InputValidationError(
            "Sealed qualification data and its source ancestors are unavailable to research agents. "
            "Inspect context.input_partitions for readable training/development members and reuse "
            "their retained partition policy."
        )
    lineage = source_lineage(cell)
    visited = {current.pk for current in lineage}
    for current in lineage:
        if str(current.pk) in sealed or current.fingerprint in sealed_hashes:
            raise InputValidationError("A derived source includes sealed qualification data")
    roots = assignment.specification.get("context_roots", [])
    approved = [root for root in roots if root.startswith(("cell:", "dataset:"))]
    approved_hashes = approved_source_hashes(assignment)
    pipelines, partitions = owned_work(assignment)
    published = {run.output_id for run in pipelines.filter(state="completed")} | {
        member.cell_id
        for plan in partitions.filter(state="completed")
        for member in plan.members.all()
        if member.role != "final"
    }
    from overbae.services import experiment_native  # Native dataset imports use source admission.

    published.update(
        UUID(identifier) for identifier in experiment_native.published_cells(assignment)
    )
    published.update(research_workshop.published_cells(assignment))
    if (
        approved
        and f"cell:{cell.pk}" not in approved
        and f"dataset:{cell.dataset_id}" not in approved
        and cell.pk not in published
        and not any(f"cell:{identifier}" in approved for identifier in visited)
        and not any(current.fingerprint in approved_hashes for current in lineage)
    ):
        raise InputValidationError(
            "The source is outside this assignment's approved input identities"
        )
    return cell


def visible_context(assignment, request):
    if request.operation == "partitions":
        partitions = input_partitions(assignment)
        end = request.offset + request.limit
        return {
            "input_partitions": partitions[request.offset : end],
            "next_offset": end if end < len(partitions) else None,
        }
    sealed, denied = set(), set()
    if request.operation == "read" and request.reference.startswith("cell:"):
        sealed = sealed_cells(assignment)
        if request.reference.split(":", 1)[1] in sealed:
            denied = sealed
        else:
            sealed, denied = denied_cells(assignment)
    return context_query.execute(assignment.project, request, denied=denied, sealed=sealed)


def approved_source_hashes(assignment):
    roots = assignment.specification.get("context_roots", [])
    cells = [root.split(":", 1)[1] for root in roots if root.startswith("cell:")]
    return set(
        Cell.objects.filter(dataset__project=assignment.project, pk__in=cells)
        .exclude(fingerprint="")
        .values_list("fingerprint", flat=True)
    )


def input_partitions(assignment):
    result = []
    boundary = source_boundary(assignment)
    approved = {
        root
        for root in assignment.specification.get("context_roots", [])
        if root.startswith(("cell:", "dataset:"))
    }
    approved_hashes = approved_source_hashes(assignment)
    sources = {}
    plans = (
        DataPartitionPlan.objects.filter(project=assignment.project, state="completed")
        .select_related("source_cell__dataset")
        .prefetch_related("members__cell__dataset")
        .order_by("created_at", "pk")
    )
    for plan in plans:
        if plan.source_cell_id not in sources:
            sources[plan.source_cell_id] = {
                reference
                for cell in source_lineage(plan.source_cell)
                for reference in (f"cell:{cell.pk}", f"dataset:{cell.dataset_id}")
            }
        if (
            approved
            and not sources[plan.source_cell_id].intersection(approved)
            and not any(
                cell.fingerprint in approved_hashes for cell in source_lineage(plan.source_cell)
            )
        ):
            continue
        members = list(plan.members.all())
        readable = []
        for member in members:
            if member.role == "final":
                continue
            try:
                source_cell(assignment, member.cell_id, boundary=boundary)
            except InputValidationError:
                continue
            readable.append(str(member.cell_id))
        if not readable:
            continue
        result.append(
            {
                "partition": str(plan.pk),
                "name": plan.name,
                "source": {
                    "cell": str(plan.source_cell_id),
                    "fingerprint": plan.source_fingerprint,
                    "dataset": str(plan.source_cell.dataset_id),
                    "access": "metadata_only",
                },
                "recipe": plan.recipe,
                "members": [
                    {
                        "role": member.role,
                        "cell": str(member.cell_id),
                        "fingerprint": member.cell.fingerprint,
                        "access": "readable" if str(member.cell_id) in readable else "sealed",
                    }
                    for member in members
                ],
            }
        )
    return result


def plan_metadata_cells(assignment, args, partitions):
    if not args.get("partition"):
        return set()
    plan = (
        partitions.filter(pk=args["partition"], state="completed")
        .select_related("source_cell__dataset")
        .first()
    )
    if (
        plan is None
        or str(plan.source_cell_id) != args.get("prepared_cell")
        or plan.source_cell.fingerprint != plan.source_fingerprint
    ):
        raise InputValidationError("Bind this assignment's completed partition and exact source")
    sealed, _ = denied_cells(assignment)
    pending, allowed = [plan.source_cell], set()
    while pending:
        cell = pending.pop()
        if str(cell.pk) in allowed:
            continue
        if str(cell.pk) in sealed or not cell.frozen:
            raise InputValidationError("Training-plan metadata must refer to frozen source lineage")
        allowed.add(str(cell.pk))
        pending.extend(preparation.input_cells(cell))
        if len(allowed) > 2000:
            raise InputValidationError("Training-plan source lineage exceeds the binding limit")
    return allowed


def platform(action, request):
    if request.name not in research_services.OPERATIONS or not research_team.permits(
        action.agent, "platform", request.model_dump(mode="json")
    ):
        raise InputValidationError(
            "This platform operation is not available to this research agent"
        )
    contract, description = research_services.OPERATIONS[request.name]
    if request.describe:
        return {
            "name": request.name,
            "description": description,
            "input_schema": research_services.input_schema(request.name),
            "flow": research_catalogue.flow_contracts("platform", request.name),
        }
    if action.agent.assignment.result.get(
        "selection_locked"
    ) and request.name in PLATFORM_WRITES - {
        "export_data",
        "check_data",
        "verify_deployment",
        "measure_serving",
    }:
        raise InputValidationError(
            "Final qualification has locked this assignment's data and model selection"
        )
    args = dict(request.arguments)
    if "request_key" in contract.model_fields:
        args["request_key"] = f"research:{action.pk}"
    parsed = contract.model_validate(args)
    args = parsed.model_dump(mode="json", exclude_unset=True)
    assignment = action.agent.assignment
    pipelines, partitions = owned_work(assignment)
    job, dataset, source = None, None, None
    metadata_cells = (
        plan_metadata_cells(assignment, args, partitions)
        if request.name == "save_training_plan"
        else set()
    )
    if request.name == "get_job":
        kind, identifier = args.get("kind"), args.get("id")
        allowed_job = (
            kind == "finetune_job"
            and FinetuningJob.objects.filter(
                pk=identifier, trial__campaign__research_assignment=assignment
            ).exists()
            or kind == "native_evaluation"
            and assignment.campaigns.filter(evaluation_id=identifier).exists()
            or kind == "dataset_pipeline"
            and pipelines.filter(pk=identifier).exists()
            or kind == "data_partition"
            and partitions.filter(pk=identifier).exists()
        )
        if not allowed_job:
            raise InputValidationError(
                "Only this assignment's retained work receipts are available"
            )
    if args.get("job") or (request.name == "get_job" and args["kind"] == "finetune_job"):
        identifier = args.get("job") or args["id"]
        job = FinetuningJob.objects.filter(
            pk=identifier, trial__campaign__research_assignment=assignment
        ).first()
        if job is None:
            raise InputValidationError(
                "Only this assignment's training jobs are available through this tool"
            )
    for name in (
        "cell",
        "source_cell",
        "train_cell",
        "development_cell",
        "calibration_cell",
        "prepared_cell",
    ):
        if args.get(name):
            if name in {"source_cell", "prepared_cell"} and args[name] in metadata_cells:
                continue
            source = source_cell(assignment, args[name])
    for evidence in args.get("evidence", []):
        for identifier in evidence.get("cells", []):
            if evidence["kind"] == "audit" and identifier in metadata_cells:
                continue
            source_cell(assignment, identifier)
    if args.get("partition") and not partitions.filter(pk=args["partition"]).exists():
        raise InputValidationError("Select a partition created by this assignment")
    if args.get("dataset"):
        dataset = research_services.dataset(assignment.project, args["dataset"])
        pinned_destination = (
            request.name == "run_dataset_pipeline"
            and source is not None
            and source.dataset_id == dataset.pk
        )
        if not pinned_destination:
            selected = dataset.active_cell.pk if dataset.active_cell else None
            if selected is None:
                raise InputValidationError("Select a dataset with a readable source cell")
            source_cell(assignment, selected)
    result = research_services.invoke(
        request.name,
        parsed,
        assignment,
        dataset=dataset,
        job=job,
        pipeline_runs=pipelines,
        partitions=partitions,
        source=source,
        action=action,
    )
    if request.name == "inspect_dataset_workbench":
        for index, run in enumerate(result.get("runs", [])):
            try:
                source_cell(assignment, run["source_cell"])
            except InputValidationError:
                result["runs"][index] = {
                    "id": run["id"],
                    "state": run["state"],
                    "access": "restricted",
                }
    return result


def training(action, request):
    if not research_team.permits(action.agent, "training", request.model_dump()):
        raise InputValidationError(
            "Helpers return research evidence; the owner admits training work"
        )
    assignment = action.agent.assignment
    if (
        assignment.specification["constraints"].get("no_training")
        and request.operation not in {"inspect", "stop"}
        and not request.describe
    ):
        raise InputValidationError("This assignment forbids training work")
    if (
        assignment.result.get("selection_locked")
        and request.operation not in {"inspect", "qualify", "select", "stop"}
        and not request.describe
    ):
        raise InputValidationError(
            "Final qualification has locked this assignment's model selection"
        )
    if request.describe:
        return TOOLS["training"].payload_schema(request.operation)
    if request.operation == "create":
        args = dict(request.arguments)
        sealed = assignment.specification.get("sealed_cells", [])
        if sealed and str(args.get("final_cell")) not in sealed:
            raise InputValidationError("Select this assignment's admitted sealed final cell")
        args["request_key"] = f"research:{action.pk}"
        CampaignRequest.model_validate(args)
        cells = {
            role: source_cell(assignment, args.get(role))
            for role in ("train_cell", "development_cell")
        }
        research_acceptance.check_training_data(action.agent, args, cells)
        with transaction.atomic():
            reservation = research.claim(
                action.agent,
                f"campaign:{action.pk}",
                "campaign_allocation",
                args,
            )
            if reservation.state == "denied":
                raise InputValidationError(reservation.result["error"])
            args["budget"] = {
                **args["budget"],
                "max_cost_usd": None,
                "evaluation_reserve_usd": 0,
            }
            campaign = training_campaigns.create(
                assignment.project, user=assignment.created_by, **args
            )
            campaign.research_assignment = assignment
            campaign.save(update_fields=["research_assignment"])
            research.complete(reservation, {"campaign": str(campaign.pk)})
        return training_campaigns.describe(campaign)
    campaign = (
        research_evidence.campaigns(assignment, observe=request.operation in {"inspect", "runtime"})
        .filter(pk=request.campaign)
        .first()
    )
    if (
        campaign
        and campaign.research_assignment_id != assignment.pk
        and request.operation not in {"inspect", "runtime", "qualify"}
    ):
        raise InputValidationError(
            "Inherited evidence is read-only; create a new campaign to change the recipe"
        )
    if campaign is None:
        raise InputValidationError("This campaign does not belong to the research assignment")
    args = dict(request.arguments)
    if request.operation == "retry_preparation":
        trial = (
            campaign.trials.select_related("job__preparation").filter(pk=args.get("trial")).first()
        )
        if (
            trial is None
            or trial.job.status != "failed"
            or trial.job.remote_job_id
            or trial.job.preparation_id is None
        ):
            raise InputValidationError(
                "Retry preparation only for this campaign's failed, unsubmitted trial"
            )
        prep = trial.job.preparation
        previous = {"state": prep.state, "error": prep.error, "report": prep.report}
        prep = training_preparation.retry_preparation(prep)
        transaction.on_commit(lambda: inspect_preparation.delay(str(prep.pk)), robust=True)
        return {
            "preparation": str(prep.pk),
            "state": prep.state,
            "previous": previous,
            "trial": str(trial.pk),
            "trial_state": trial.job.status,
        }
    if (
        assignment.result.get("selection_locked")
        and request.operation == "select"
        and str(campaign.selected_trial_id) != str(args.get("trial"))
    ):
        raise InputValidationError(
            "Final qualification has locked this assignment's model selection"
        )
    if request.operation == "runtime":
        cell = Cell.objects.select_related("dataset").get(
            pk=campaign.specification["inputs"]["train"]["cell"]
        )
        sources = training_sources.authoring_sources(
            campaign.runtime, objective=dataset_objective(cell)
        )
        return research_workspace.stage(
            action.agent, f"runtime/{campaign.pk}.json", context_graph.canonical(sources).encode()
        )
    if request.operation == "program":
        content = json.loads(research_workspace.read(action.agent, args["path"]))
        cell = Cell.objects.select_related("dataset").get(
            pk=campaign.specification["inputs"]["train"]["cell"]
        )
        program = training_execution.retain_program(
            assignment.project,
            context=campaign.context,
            files=content["files"],
            manifest={
                "entrypoint": content["entrypoint"],
                "runtime": campaign.runtime,
                "objective": dataset_objective(cell),
                "controls": content["controls"],
                "parameters": {},
            },
        )
        research.event(
            assignment,
            "program_retained",
            {
                "program": str(program.pk),
                "campaign": str(campaign.pk),
                "fingerprint": program.fingerprint,
            },
            action.agent,
        )
        return {"program": str(program.pk), "fingerprint": program.fingerprint}
    if request.operation == "propose":
        if campaign.trials.exists():
            raise InputValidationError(
                "Use experiment with a measured hypothesis for follow-up trials"
            )
        trial = training_campaigns.propose(
            campaign, proposal=args, request_key=f"research:{action.pk}"
        )
        return {"trial": str(trial.pk), "job": str(trial.job_id), "campaign": str(campaign.pk)}
    if request.operation == "experiment":
        decision = CampaignDecision.model_validate(args)
        with transaction.atomic():
            campaign = TrainingCampaign.objects.select_for_update().get(pk=campaign.pk)
            old = campaign.decisions.filter(input__research_action=str(action.pk)).first()
            if old:
                return {"decision": str(old.pk), "state": old.state, "result": old.result}
            if campaign.decisions.count() >= campaign.specification["budget"]["max_decisions"]:
                raise InputValidationError("The campaign investigation allowance is exhausted")
            packet = campaign_packet(campaign)
            packet["research_action"] = str(action.pk)
            episode = TrainingCampaignDecision.objects.create(
                campaign=campaign,
                revision=campaign.decisions.count() + 1,
                input=json.loads(context_graph.canonical(packet)),
                reservation_usd=0,
                model=action.agent.model,
                lease_expires_at=timezone.now() + timedelta(seconds=300),
            )
            episode = training_campaign_agent.accept(
                episode,
                decision,
                {"response_cost": 0, "billing": "Research owner model call already charged"},
            )
        return {"decision": str(episode.pk), "state": episode.state, "result": episode.result}
    if request.operation == "select":
        training_campaigns.select(campaign, trial_id=args["trial"])
    elif request.operation == "qualify":
        if campaign.final_cell_id is None or campaign.selected_trial_id is None:
            raise InputValidationError(
                "Qualification requires a selected candidate and a sealed final dataset"
            )
        if campaign.state not in {"selected", "evaluating", "completed", "failed", "stopped"}:
            raise InputValidationError("Select an eligible candidate before final qualification")
        lock_selection(assignment)
        training_campaigns.qualify(campaign, retry=args.get("retry") is True)
    elif request.operation == "stop":
        training_campaigns.stop(campaign)
    return campaign_packet(campaign)


def campaign_packet(campaign):
    campaign.refresh_from_db()
    packet = {
        "failures": [
            {
                "trial": str(trial.pk),
                "job": str(trial.job_id),
                "status": trial.job.status,
                "error": trial.job.error_message,
            }
            for trial in campaign.trials.select_related("job").exclude(job__error_message="")
        ],
        "campaign": training_campaigns.describe(campaign),
        "comparisons": training_campaign_agent.comparison_evidence(campaign),
        "executions": training_campaign_agent.execution_evidence(campaign),
        "context": training_agent.context_packet(campaign.context),
        "previous_decisions": list(
            campaign.decisions.order_by("revision").values("revision", "result", "error")
        ),
    }
    if campaign.evaluation_id:
        evaluation = campaign.evaluation
        packet["final_qualification"] = {
            "id": str(evaluation.pk),
            "state": evaluation.state,
            "completion": evaluation.results.get("completion"),
            "comparisons": evaluation.results.get("comparisons"),
            "limitations": evaluation.results.get("limitations"),
            "error": evaluation.error,
            "stage_failures": [
                {"stage": stage, "state": call.get("state"), "error": call.get("error")}
                for stage, call in evaluation.calls.items()
                if call.get("error") or call.get("state") in {"failed", "cancelled"}
            ],
        }
    packet["evidence_references"] = training_campaign_agent.evidence_references(campaign, packet)
    return packet


@transaction.atomic
def lock_selection(assignment):
    assignment = ResearchAssignment.objects.select_for_update().get(pk=assignment.pk)
    if assignment.campaigns.filter(state="running").exists():
        raise InputValidationError("Select or stop all experiments before final qualification")
    if not assignment.result.get("selection_locked"):
        assignment.result = {
            **assignment.result,
            "selection_locked": timezone.now().isoformat(),
            "selected_trials": list(
                assignment.campaigns.filter(selected_trial__isnull=False).values_list(
                    "selected_trial_id", flat=True
                )
            ),
        }
        assignment.result = json.loads(context_graph.canonical(assignment.result))
        assignment.save(update_fields=["result"])
        research.event(assignment, "selection_locked", assignment.result)


def pending_work(assignment, agent=None):
    # Flow dispatch shares these native tools but owns its own continuation.
    from overbae.services import experiment_dispatch, experiment_native

    if research_workshop.pending(assignment):
        return True
    if experiment_native.pending(assignment):
        return True
    agents = assignment.agents.all()
    if agent is not None:
        agents = agents.filter(pk=agent.pk)
    for item in agents:
        if item.workspace.get("sandbox") and "stopped_at" not in item.workspace:
            sandbox = research_workspace.existing(item)
            if sandbox is None:
                continue
            health = research_workspace.rpc(sandbox, {"operation": "health"})
            if health.get("active"):
                return True
    if agent is None:
        from overbae.models import ComponentExecution, PredictionEvaluation, PredictionSet

        if ComponentExecution.objects.filter(
            action__agent__assignment=assignment, state__in=["queued", "running"]
        ).exists():
            return True
        if (
            PredictionSet.objects.filter(
                assignment=assignment, state__in=["pending", "running"]
            ).exists()
            or PredictionEvaluation.objects.filter(
                assignment=assignment, run__status__in=["pending", "running"]
            ).exists()
        ):
            return True
        if experiment_dispatch.owned(assignment).exclude(state__in=research.TERMINAL).exists():
            return True
        if research_serving.pending(assignment) or research_benchmarks.pending(assignment):
            return True
        pipelines, partitions = owned_work(assignment)
        if (
            pipelines.filter(state__in=["queued", "running"]).exists()
            or partitions.filter(state__in=["queued", "running"]).exists()
        ):
            return True
        return (
            assignment.campaigns.filter(state__in=["evaluating", "stopping"]).exists()
            or TrainingTrial.objects.filter(campaign__research_assignment=assignment)
            .exclude(job__status__in=training_campaigns.TERMINAL_JOBS)
            .exists()
            or assignment.campaigns.filter(decisions__state__in=["running", "executing"]).exists()
            or assignment.campaigns.filter(
                trials__job__preparation__state__in=["queued", "starting", "running"]
            ).exists()
        )
    return False


def require_empty_followup_queue(agent, assignment):
    if not agent.parent_id and assignment.user_messages.filter(state="pending").exists():
        raise InputValidationError(
            "A user follow-up is queued. Continue to the next turn and address it before finishing."
        )


def finish(action, request):
    agent, assignment = action.agent, action.agent.assignment
    scope = research_requests.current(agent)
    if scope and scope["mode"] == "edit":
        return research_requests.finish(action, request)
    require_empty_followup_queue(agent, assignment)
    fence = agent.lease
    handoff = research_team.prepare_handoff(action, request) if agent.parent_id else {}
    artifacts = list(
        research_evidence.artifacts(assignment)
        .filter(pk__in=request.artifacts)
        .select_related("action")
    )
    if len(artifacts) != len(set(request.artifacts)):
        raise InputValidationError(
            "Every deliverable must reference a retained assignment artifact"
        )
    selected = assignment.campaigns.filter(state="selected", final_cell__isnull=False)
    if not agent.parent_id and selected.exists():
        lock_selection(assignment)
        for campaign in selected:
            training_campaigns.qualify(campaign)
        raise InputValidationError(
            "Independent final qualification started for the locked models. Inspect its actual outcome before finishing; further training is closed for this assignment."
        )
    if pending_work(assignment, agent if agent.parent_id else None) or (
        not agent.parent_id and assignment.campaigns.filter(state="running").exists()
    ):
        raise InputValidationError(
            "Asynchronous work is still active; inspect or stop it before finishing"
        )
    if (
        agent.parent_id is None
        and assignment.agents.exclude(pk=agent.pk).exclude(state__in=research.TERMINAL).exists()
    ):
        raise InputValidationError(
            "Helpers are still active; collect their results before finishing"
        )
    if (
        request.outcome == "completed"
        and not agent.parent_id
        and not artifacts
        and not assignment.campaigns.filter(state="completed").exists()
    ):
        raise InputValidationError(
            "Completion requires actual retained deliverables or a qualified model"
        )
    reviews = []
    if not agent.parent_id and request.outcome == "completed":
        if research_team.unsettled_handoffs(assignment):
            raise InputValidationError(
                "Accept or explicitly reject submitted specialist handoffs before completing"
            )
        research_team.require_verification(assignment, artifacts, delivery=request.delivery)
    if not agent.parent_id:
        reviews = research_acceptance.check_completion(agent, artifacts, request)
    if not research_workspace.stop(agent):
        raise InputValidationError(
            "Workspace termination is still unconfirmed; inspect before finishing"
        )
    result = {**request.model_dump(mode="json"), **handoff}
    if not agent.parent_id:
        manifest = research_acceptance.retain_manifest(action)
        result["verified_record"] = research.artifact_record(manifest)
        result["acceptance_reviews"] = reviews
    with transaction.atomic():
        assignment = ResearchAssignment.objects.select_for_update().get(pk=assignment.pk)
        require_empty_followup_queue(agent, assignment)
        agent = research_team.transition(
            agent, fence=fence, state=request.outcome, result=result, completed_at=timezone.now()
        )
        if not agent.parent_id:
            assignment.state = request.outcome
            assignment.result = {
                **assignment.result,
                **agent.result,
                "qualification": "Verified record bindings and retained acceptance reviews; scope and limitations remain explicit",
            }
            assignment.completed_at = timezone.now()
            assignment.save(update_fields=["state", "result", "completed_at"])
            transaction.on_commit(
                lambda: refresh_project.delay(str(assignment.project_id)), robust=True
            )
    return agent.result


def invoke(action, *, workspace=None):
    action.refresh_from_db()
    request = TOOLS[action.tool].request.model_validate(action.arguments)
    agent = action.agent
    agent.refresh_from_db()
    assignment = agent.assignment
    if agent.state in research.TERMINAL or assignment.state != "running":
        raise InputValidationError("This agent no longer has execution authority")
    if action.state not in {"pending", "running"}:
        raise InputValidationError("This action has already settled")
    if not research_requests.permits(agent, action.tool, action.arguments):
        raise InputValidationError("This operation is outside the current request scope")
    if action.tool == "request_scope":
        return research_requests.select(action, request)
    if not research_team.permits(agent, action.tool, action.arguments):
        raise InputValidationError(
            "This operation belongs to the research lead; return evidence or a proposal"
        )
    if not research_team.ready(agent):
        raise InputValidationError(
            "Accepted predecessor handoffs are required before dependent work"
        )
    if assignment.experiment_revision_id and not hasattr(assignment, "execution"):
        starts_work = (
            (
                action.tool in {"prediction", "score", "component"}
                and action.arguments.get("operation") in {"run", "resume", "validate"}
            )
            or (
                action.tool == "platform"
                and action.arguments.get("name")
                in {
                    "run_dataset_pipeline",
                    "create_data_partition",
                    "import_traces",
                    "create_trace_dataset",
                    "check_data",
                    "export_data",
                    "verify_deployment",
                    "measure_serving",
                }
            )
            or (
                action.tool == "training"
                and action.arguments.get("operation")
                not in {"inspect", "runtime", "stop", "program"}
            )
            or (action.tool == "benchmark" and action.arguments.get("operation") == "run")
            or (
                action.tool == "serving"
                and action.arguments.get("operation") in {"deploy", "retry", "infer"}
            )
        )
        if starts_work and not action.arguments.get("describe"):
            raise InputValidationError(
                "Configure this operation on its saved experiment node and use experiment.run. "
                "The flow owns execution and retained outputs; use a Research node for adaptive work."
            )
    request = TOOLS[action.tool].parse(action.arguments)
    if action.tool in {"asset", "component", "prediction", "score"}:
        from overbae.services import experiment_asset_tools  # Asset executors use source admission.

        return experiment_asset_tools.invoke(action, request)
    if action.tool == "workshop":
        return research_workshop.invoke(action, request)
    if action.tool == "ask_user":
        from overbae.services import research_questions  # Questions share research tool ownership.

        return research_questions.ask(action, request)
    if action.tool == "experiment":
        return research_experiments.agent_operation(action, request)
    if action.tool == "review_handoff":
        return research_team.review_handoff(action, request)
    if action.tool == "inbox":
        if request.operation == "acknowledge":
            return research_team.acknowledge(agent, request.events)
        return research_team.inbox(agent, after=request.after, limit=request.limit)
    if action.tool == "review":
        if request.operation == "facts":
            return research_acceptance.facts(assignment)
        if request.operation == "data":
            artifact = research.accessible_artifact(assignment, request.artifact)
            return research_acceptance.review_data(assignment, artifact)
        if request.operation == "definition":
            artifact = research.accessible_artifact(assignment, request.artifact)
            return research_experiments.require_definition(assignment, [artifact])
        if request.operation == "report":
            return research_acceptance.review_report(
                agent,
                research.accessible_artifact(assignment, request.artifact),
                retry=request.retry,
            )
        inference = InferenceRequest.objects.filter(pk=request.inference).first()
        if inference is None:
            raise InputValidationError("Select an existing inference")
        return research_acceptance.review_inference(agent, inference, retry=request.retry)
    if action.tool == "explore_context":
        if request.operation == "contracts":
            return research_catalogue.contracts(agent, request)
        return visible_context(assignment, request)
    if action.tool == "history":
        return research_continuity.history(agent, request)
    if action.tool == "inspect_action":
        found = assignment.agents.filter(actions__pk=request.action).first()
        if found is None:
            raise InputValidationError("The action does not belong to this assignment")
        retained = found.actions.get(pk=request.action)
        text = context_graph.canonical(
            {
                "tool": retained.tool,
                "arguments": retained.arguments,
                "state": retained.state,
                "result": retained.result,
            }
        )
        return {
            "text": text[request.offset : request.offset + request.limit],
            "next_offset": request.offset + request.limit
            if len(text) > request.offset + request.limit
            else None,
        }
    if action.tool == "inspect_source":
        cell = source_cell(assignment, request.cell)
        originals = cell.dataset.source_spec.get("sources", []) if cell.position == 0 else []
        if request.original:
            original = next((item for item in originals if item["id"] == request.original), None)
            if original is None:
                raise InputValidationError(
                    "Select a retained original from this approved source cell"
                )
            path = paths.source_path(cell.dataset_id, request.original)
            with path.open("rb") as stream:
                data = stream.read(research_workspace.MAX_INPUT + 1)
            if hashlib.sha256(data).hexdigest() != request.original:
                raise InputValidationError("The retained original no longer matches its identity")
            return research_workspace.stage(
                agent, f"originals/{cell.pk}/{Path(original['filename']).name}", data
            )

        def records():
            rows.verify(cell)
            path = rows.frame_path(cell)
            return (
                store.iter_rows(path)
                if request.export
                else store.read_rows(
                    path,
                    list(range(request.offset, min(cell.rows, request.offset + request.limit))),
                )
            )

        if request.export:
            buffer = io.BytesIO()
            for record in records():
                buffer.write((context_graph.canonical(record) + "\n").encode())
                if buffer.tell() > research_workspace.MAX_INPUT:
                    raise InputValidationError(
                        "Source export exceeds the workspace transfer limit; select a bounded retained source"
                    )
            data = buffer.getvalue()
            digest = hashlib.sha256(data).hexdigest()
            return {
                **research_workspace.stage(agent, f"{cell.pk}/{digest}.jsonl", data),
                "cell": str(cell.pk),
                "fingerprint": cell.fingerprint,
            }
        page, page_size = [], 0
        for record in records():
            size = len(context_graph.canonical(record))
            # Keep whole records; a large requested page must not evict the working contracts.
            if page and page_size + size > 16000:
                break
            page.append(record)
            page_size += size
        next_offset = request.offset + len(page)
        return {
            "cell": str(cell.pk),
            "fingerprint": cell.fingerprint,
            "dataset": {
                "id": str(cell.dataset_id),
                "name": cell.dataset.name,
                "brief": cell.dataset.brief,
            },
            "schema": store.read_manifest(rows.frame_path(cell)),
            "partition": cell.dataset.source_spec.get("partition_plan"),
            "role": cell.dataset.source_spec.get("role"),
            "row_format": "Exact stored columns and values. JSONL export preserves these records; no consumer-specific fields are added.",
            "originals": originals,
            "rows": page,
            "next_offset": next_offset if next_offset < cell.rows else None,
        }
    if action.tool == "workspace":
        return research_workspace.execute(action, request, sandbox=workspace)
    if action.tool == "delegate":
        child = research.delegate(agent, request)
        return {"agent": str(child.pk), **research_team.record(child)}
    if action.tool == "message_agent":
        with transaction.atomic():
            ResearchAssignment.objects.select_for_update().get(pk=assignment.pk)
            previous = assignment.events.filter(
                kind="agent_message", payload__action=str(action.pk)
            ).first()
            if previous:
                return {"event": previous.pk, **previous.payload}
            recipient = assignment.agents.select_for_update().filter(pk=request.agent).first()
            if recipient is None or recipient.pk == agent.pk:
                raise InputValidationError("Choose another agent in this assignment")
            if not research_team.coordination(recipient)["message"]:
                return {
                    "delivery": "not_delivered",
                    "recipient": research_team.record(recipient),
                }
            artifacts = list(
                research_evidence.artifacts(assignment).filter(pk__in=request.artifacts)
            )
            if len(artifacts) != len(set(request.artifacts)):
                raise InputValidationError(
                    "Messages may cite only retained artifacts from this assignment"
                )
            payload = {
                "delivery": "queued",
                "action": str(action.pk),
                "sender": str(agent.pk),
                "recipient": str(recipient.pk),
                "message": request.message,
                "artifacts": [str(item.pk) for item in artifacts],
            }
            saved = research.event(assignment, "agent_message", payload, agent)
            return {"event": saved.pk, **payload}
    if action.tool == "manage_agent":
        child = assignment.agents.filter(pk=request.agent).first()
        cursor = child
        while cursor and cursor.parent_id and cursor.parent_id != agent.pk:
            cursor = cursor.parent
        if child is None or cursor is None or cursor.parent_id != agent.pk:
            raise InputValidationError("Only your descendant helpers can be managed")
        if request.operation == "resume":
            with transaction.atomic():
                ResearchAssignment.objects.select_for_update().get(pk=assignment.pk)
                child = ResearchAgent.objects.select_for_update().get(pk=child.pk)
                if blocker := research_team.resume_blocker(child):
                    raise InputValidationError(blocker)
                research_team.discard_pending_tools(child)
                child.notes += "\nOwner follow-up: " + request.reason
                if child.role == "evaluation":
                    child.result = {"previous_handoff": child.result.get("handoff")}
                child.state = "ready"
                child.lease = None
                child.lease_expires_at = None
                child.completed_at = None
                child.save(
                    update_fields=[
                        "notes",
                        "result",
                        "state",
                        "completed_at",
                        "lease",
                        "lease_expires_at",
                    ]
                )
        else:
            descendants = [child]
            for descendant in descendants:
                descendants.extend(descendant.children.all())
                if research_team.handoff_status(descendant)["state"] not in {
                    "accepted",
                    "rejected",
                }:
                    descendant = research_team.fence_stop(descendant)
                research_workspace.stop(descendant)
            child.refresh_from_db()
        research.event(
            assignment,
            "helper_" + request.operation,
            {"helper": str(child.pk), "reason": request.reason},
            agent,
        )
        return {"agent": str(child.pk), "state": child.state}
    if action.tool == "inspect_agent":
        child = assignment.agents.filter(pk=request.agent).first()
        if child is None:
            raise InputValidationError("The helper does not belong to this assignment")
        return {
            "agent": str(child.pk),
            **research_team.record(child),
            "notes": child.notes,
            "result": child.result,
            "actions": list(
                child.actions.order_by("created_at").values("id", "tool", "state", "result")[
                    request.after : request.after + 20
                ]
            ),
        }
    if action.tool == "remember":
        ResearchAgent.objects.filter(pk=agent.pk).update(notes=request.text)
        return {"saved": True}
    if action.tool == "retain_artifact":
        return research.artifact_record(
            research.retain(action, request, research_workspace.read(agent, request.path))
        )
    if action.tool == "fetch_artifact":
        return research_workspace.stage_artifact(agent, request.artifact)
    if action.tool == "platform":
        return platform(action, request)
    if action.tool == "retain_pipeline":
        if agent.parent_id:
            raise InputValidationError("Only the research owner may publish data transformations")
        if request.describe:
            return {
                **pipeline_packages.authoring_contract(),
                "consumers": context.CONSUMERS,
                "upload": 'retain_pipeline(path="pipeline.zip"); the path must be a ZIP file in your native workspace, not a directory.',
            }
        package = pipeline_packages.save(
            assignment.project,
            assignment.created_by,
            io.BytesIO(research_workspace.read(agent, request.path)),
        )
        return pipeline_packages.record(package)
    if action.tool == "serving":
        return research_serving.invoke(action, request)
    if action.tool == "benchmark":
        return research_benchmarks.invoke(action, request)
    if action.tool == "training":
        return training(action, request)
    if action.tool == "wait":
        from overbae.services.research_agent import (
            evidence,
            evidence_identity,
        )  # Tool execution is owned by this loop.

        model = (
            agent.actions.filter(tool="model", state="completed").order_by("-created_at").first()
        )
        messages = model.arguments.get("messages", []) if model else []
        observed = json.loads(messages[-1]["content"]) if messages else None
        wake = {
            "after": (timezone.now() + timedelta(seconds=request.seconds)).isoformat(),
            "reason": request.reason,
            # Anchor to what the model saw, so a completion during its call is not lost.
            "evidence": observed.get("observation_identity")
            if observed is not None
            else evidence_identity(evidence(agent)),
            "observed_by": str(model.pk) if model else None,
        }
        research_team.transition(agent, fence=agent.lease, state="waiting", wake=wake)
        return wake
    if action.tool == "finish":
        return finish(action, request)
    raise InputValidationError("Unknown research tool")
