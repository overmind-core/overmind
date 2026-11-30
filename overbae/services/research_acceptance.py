import hashlib
import json
import time
from contextlib import suppress
from datetime import timedelta
from decimal import Decimal
from itertools import zip_longest
from types import SimpleNamespace
from uuid import UUID

import pyarrow as pa
import pyarrow.parquet as pq
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from agent_runtime.observations import compact, observation
from overbae.core.errors import DatasetError, InputValidationError
from overbae.core.llms import call_llm, effective_max_tokens
from overbae.core.model_registry import TaskType, resolve_model
from overbae.models import (
    Cell,
    DataPartitionMember,
    DataPartitionPlan,
    DatasetPipelineRun,
    ExperimentNodeExecution,
    InferenceRequest,
    PredictionEvaluation,
    ResearchAction,
    ResearchAgent,
    ResearchAssignment,
)
from overbae.services import (
    context_graph,
    experiment_assets,
    experiment_native,
    experiment_scoring,
    model_catalog,
    research,
    research_benchmarks,
    research_continuity,
    research_effects,
    research_evidence,
    research_experiments,
    research_notes,
    research_requests,
    research_services,
    research_serving,
    research_team,
    research_workshop,
    serving_lease,
    training_campaigns,
)
from overbae.services.compute_costs import training_cost
from overbae.services.datasets import pipeline_packages, preparation, rows, store
from overbae.services.judging.decisions import (
    EVIDENCE_INSTRUCTIONS,
    ResolvedChoices,
    decision_question,
    resolution_schema,
)
from overbae.services.research_contract import ServingExample
from overbae.services.research_training_evidence import training_observation


def cell_record(cell):
    if cell is None:
        return None
    return {
        "id": str(cell.pk),
        "dataset": str(cell.dataset_id),
        "dataset_name": cell.dataset.name,
        "source_brief": cell.dataset.brief,
        "role": cell.dataset.source_spec.get("role"),
        "state": cell.state,
        "rows": cell.rows,
        "fingerprint": cell.fingerprint,
    }


def flow_run_facts(assignment):
    """Every flow run with its outputs. A run that reused a measurement repeats its report byte
    for byte, so each report is kept once, on the newest run that holds it."""
    # Flow dispatch consumes acceptance through the native tools.
    from overbae.services import experiment_dispatch

    runs = experiment_dispatch.observations(assignment, include_reports=True)
    newest = {}
    for run in reversed(runs):
        for binding in run["outputs"].values():
            if "report" not in binding:
                continue
            identity = context_graph.fingerprint(binding["report"])
            if identity in newest:
                del binding["report"]
                binding["report_retained_by_run"] = newest[identity]
            else:
                newest[identity] = run["run"]
    return runs


def execution_failure(assignment, action):
    projected = research_evidence.action_result(assignment, action)
    return {
        "receipt": str(action.pk),
        "at": action.completed_at.isoformat() if action.completed_at else None,
        "tool": action.tool,
        "operation": action.arguments.get("operation") or action.arguments.get("name"),
        "state": action.state,
        "error": projected.get("error"),
        **({"access": projected["access"]} if projected.get("access") == "sealed_data" else {}),
    }


def acceptance_artifacts(assignment):
    owners = research_evidence.owners(assignment)
    references = set()

    def reference(value):
        with suppress(ValueError, TypeError):
            references.add(UUID(str(value)))

    def collect(value):
        if isinstance(value, list):
            for item in value:
                collect(item)
        elif isinstance(value, dict):
            if value.get("kind") in ("artifact", "research_artifact"):
                reference(value.get("id"))
            for key, item in value.items():
                if key == "artifact":
                    reference(item)
                elif key in {"artifacts", "input_artifacts"} and isinstance(item, list):
                    for identifier in item:
                        reference(identifier)
                elif key == "context_roots" and isinstance(item, list):
                    for root in item:
                        if isinstance(root, str) and root.startswith(
                            ("artifact:", "research_artifact:")
                        ):
                            reference(root.split(":", 1)[1])
                collect(item)

    collect(assignment.specification)
    collect({"context_roots": assignment.context.roots})
    collect(assignment.execution_mandate)
    for work_order, result in ResearchAgent.objects.filter(assignment_id__in=owners).values_list(
        "work_order", "result"
    ):
        collect(work_order)
        collect(result)
    for inputs, outputs in ExperimentNodeExecution.objects.filter(
        execution__assignment_id__in=owners,
        execution__assignment__project=assignment.project,
    ).values_list("inputs", "outputs"):
        collect(inputs)
        collect(outputs)
    return (
        research_evidence.artifacts(assignment)
        .filter(Q(assignment_id__in=owners) | Q(pk__in=references))
        .order_by("created_at", "pk")
    )


def score_facts(assignment):
    return [
        {
            **experiment_scoring.describe(evaluation),
            "suite_definition": experiment_assets.describe(evaluation.suite),
            "cell": cell_record(evaluation.prediction_set.cell),
            "candidate": experiment_assets.describe(evaluation.prediction_set.candidate),
        }
        for evaluation in PredictionEvaluation.objects.filter(
            assignment_id__in=research_evidence.owners(assignment),
            assignment__project=assignment.project,
            prediction_set__project=assignment.project,
            suite__project=assignment.project,
        )
        .select_related(
            "run", "suite", "prediction_set__candidate", "prediction_set__cell__dataset"
        )
        .order_by("created_at", "pk")
    ]


def acceptance_partitions(assignment):
    # The renderer is shared with project-wide discovery; only review selects this scope.
    from overbae.services import research_tools

    owners = set(research_evidence.owners(assignment)) | set(
        research_evidence.flows(assignment).values_list("pk", flat=True)
    )
    assignments = ResearchAssignment.objects.filter(pk__in=owners, project=assignment.project)
    pipelines, owned = research_effects.owned_data(assignments)
    plans = set(owned.values_list("pk", flat=True))
    cells = set(pipelines.values_list("source_id", flat=True))

    def identifier(value, destination):
        with suppress(ValueError, TypeError):
            destination.add(UUID(str(value)))

    def collect(value, key=""):
        if isinstance(value, dict):
            if value.get("kind") == "cell":
                identifier(value.get("id"), cells)
            elif value.get("kind") == "partition":
                identifier(value.get("id"), plans)
            for name, child in value.items():
                collect(child, name)
        elif isinstance(value, list):
            for child in value:
                collect(child, key)
        elif isinstance(value, str):
            if key in {
                "cell",
                "source_cell",
                "train_cell",
                "development_cell",
                "final_cell",
                "source_cells",
                "sealed_cells",
            }:
                identifier(value, cells)
            if key in {"partition", "partition_id", "partition_plan"}:
                identifier(value, plans)
            kind, _, reference = value.partition(":")
            if kind == "cell":
                identifier(reference, cells)
            elif kind == "partition":
                identifier(reference, plans)

    for owner in assignments.select_related("context", "experiment_revision"):
        collect(owner.specification)
        collect(owner.execution_mandate)
        collect(owner.context.roots)
        if owner.experiment_revision_id:
            collect(owner.experiment_revision.document)
    if revision := research_experiments.current_revision(assignment):
        collect(revision.document)
    for arguments in ResearchAction.objects.filter(agent__assignment__in=assignments).values_list(
        "arguments", flat=True
    ):
        collect(arguments)
    for inputs, outputs in ExperimentNodeExecution.objects.filter(
        execution_id__in=owners
    ).values_list("inputs", "outputs"):
        collect(inputs)
        collect(outputs)
    for campaign in research_benchmarks.owned_campaigns(assignment):
        collect(campaign.specification)
        if campaign.final_cell_id:
            cells.add(campaign.final_cell_id)
    for plan in research_benchmarks.plans(assignment, observe=True):
        cells.add(plan.final_cell_id)
        if plan.calibration_cell_id:
            cells.add(plan.calibration_cell_id)
    cells.update(
        DataPartitionPlan.objects.filter(project=assignment.project, pk__in=plans).values_list(
            "source_cell_id", flat=True
        )
    )
    ancestors = set()
    diagnostics = []
    for cell in Cell.objects.filter(
        pk__in=cells, dataset__project=assignment.project
    ).select_related("dataset"):
        ancestors.add(cell.pk)
        try:
            process = preparation.describe(cell.dataset, cell=cell, include_siblings=False)
        except DatasetError as error:
            if error.code != "preparation_limit":
                raise
            diagnostics.append({"cell": str(cell.pk), "lineage": "incomplete", "error": str(error)})
            continue
        ancestors.update(node["cell"].pk for node in process["nodes"])
    plans.update(
        DataPartitionMember.objects.filter(
            cell_id__in=ancestors, plan__project=assignment.project
        ).values_list("plan_id", flat=True)
    )
    records = research_tools.input_partitions(assignment, plan_ids=plans, include_unavailable=True)
    records.extend(
        {"partition": str(plan.pk), "name": plan.name, "state": plan.state, "error": plan.error}
        for plan in DataPartitionPlan.objects.filter(project=assignment.project, pk__in=plans)
        .exclude(state="completed")
        .order_by("created_at", "pk")
    )
    return records + diagnostics


def facts(assignment):
    observed_at = (
        ResearchAction.objects.filter(agent__assignment=assignment, completed_at__isnull=False)
        .exclude(tool="review_model")
        .order_by("-completed_at")
        .values_list("completed_at", flat=True)
        .first()
    )
    campaigns = []
    for campaign in (
        research_evidence.campaigns(assignment, observe=True)
        .select_related(
            "selected_trial__job__cell__dataset",
            "selected_trial__job__validation_cell__dataset",
            "evaluation",
        )
        .order_by("pk")
    ):
        item = {
            "id": str(campaign.pk),
            "state": campaign.state,
            "task": campaign.specification.get("task"),
            "data": {
                **campaign.specification.get("inputs", {}),
                "final": str(campaign.final_cell_id) if campaign.final_cell_id else None,
            },
            "selected": None,
            "trials": [
                {
                    "trial": str(trial.pk),
                    "job": str(trial.job_id),
                    "state": trial.job.status,
                    "base_model": trial.job.base_model,
                    "train": cell_record(trial.job.cell),
                    "development": cell_record(trial.job.validation_cell),
                    "requested_training": trial.job.hyperparameters,
                    "training_trajectory": training_campaigns.development_evidence(trial),
                    "published_checkpoint": training_campaigns.published_checkpoint(trial.job),
                    "selection_evidence": training_campaigns.selection_evidence(
                        trial, campaign.specification["metric"]
                    ),
                    "error": trial.job.error_message,
                    "cost": training_cost(trial.job),
                }
                for trial in campaign.trials.select_related(
                    "job__cell__dataset", "job__validation_cell__dataset"
                ).order_by("created_at")
            ],
        }
        if campaign.selected_trial_id:
            trial = campaign.selected_trial
            job = trial.job
            item["selected"] = {
                "trial": str(trial.pk),
                "job": str(job.pk),
                "base_model": job.base_model,
                "train": cell_record(job.cell),
                "development": cell_record(job.validation_cell),
                "requested_training": job.hyperparameters,
                "executions": [
                    {
                        "id": str(execution.pk),
                        "state": execution.state,
                        "effective_training": execution.configuration,
                    }
                    for execution in job.executions.order_by("created_at")
                ],
                "artifact_identity": job.result.get("artifact_identity"),
                "checkpoint_selection": job.result.get("checkpoint_selection"),
                "published_checkpoint": training_campaigns.published_checkpoint(job),
                "selection_evidence": training_campaigns.selection_evidence(
                    trial, campaign.specification["metric"]
                ),
                "training_trajectory": training_campaigns.development_evidence(trial),
            }
        if campaign.evaluation_id:
            evaluation = campaign.evaluation
            item["final_qualification"] = {
                "id": str(evaluation.pk),
                "state": evaluation.state,
                "suites": evaluation.config.get("suites"),
                "inference": evaluation.config.get("inference"),
                "generation": evaluation.config.get("generation"),
                "completion": evaluation.results.get("completion"),
                "comparisons": evaluation.results.get("comparisons"),
            }
        campaigns.append(item)
    return research_evidence.project_report(
        assignment,
        {
            "assignment": str(assignment.pk),
            "timing": {
                "started_at": assignment.created_at.isoformat(),
                "through": observed_at.isoformat() if observed_at else None,
                "elapsed_seconds": (observed_at - assignment.created_at).total_seconds()
                if observed_at
                else None,
                "scope": "Assignment creation through last completed action; includes queues and recovery.",
            },
            # An assessment's own charge must not invalidate its reusable evidence identity.
            "costs": research.recorded_costs(assignment, include_reviews=False),
            "cost_snapshots": [
                {
                    "receipt": str(action["id"]),
                    "recorded_at": action["created_at"].isoformat(),
                    "costs": action["arguments__cost_snapshot"],
                }
                for action in ResearchAction.objects.filter(
                    agent__assignment=assignment,
                    tool="model",
                    arguments__cost_snapshot__as_of__isnull=False,
                )
                .order_by("-created_at")
                .values("id", "created_at", "arguments__cost_snapshot")[:20]
            ]
            + [
                {
                    "receipt": str(action["id"]),
                    "recorded_at": action["completed_at"].isoformat(),
                    "costs": action["result__costs"],
                }
                for action in ResearchAction.objects.filter(
                    agent__assignment=assignment,
                    tool="review",
                    arguments__operation="facts",
                    state="completed",
                    completed_at__isnull=False,
                    result__costs__isnull=False,
                )
                .order_by("-created_at")
                .values("id", "completed_at", "result__costs")[:20]
            ],
            "campaigns": campaigns,
            "scores": score_facts(assignment),
            "discovery": discovery_facts(assignment),
            "input_partitions": acceptance_partitions(assignment),
            "benchmarks": [
                research_benchmarks.describe(p, detail=False)
                for p in research_benchmarks.plans(assignment, observe=True)
            ],
            # What the trained-on data was made from is part of what a model's result means.
            "transformations": transformation_facts(
                assignment,
                [
                    source["cell"]
                    for campaign in campaigns
                    for source in campaign["data"].values()
                    if isinstance(source, dict) and source.get("cell")
                ],
            ),
            "execution_failures": [
                execution_failure(assignment, action)
                for action in ResearchAction.objects.filter(
                    agent__assignment=assignment,
                    tool__in=[
                        "platform",
                        "training",
                        "experiment",
                        "serving",
                        "benchmark",
                        "retain_pipeline",
                    ],
                    state__in=["failed", "denied", "unknown"],
                ).order_by("created_at")
            ],
            "flow_runs": flow_run_facts(assignment),
            "experiment_outputs": [
                {
                    key: node[key]
                    for key in ("node", "revision", "action", "state", "outputs", "current")
                }
                for node in research_experiments.run_record(assignment)["nodes"]
            ]
            if assignment.experiment_revision_id
            else [],
            "retained_artifacts": [
                research.artifact_record(a) for a in acceptance_artifacts(assignment)
            ],
            "independent_verifications": research_team.accepted_verifications(assignment),
            "inference_reviews": [
                {
                    "receipt": str(action.pk),
                    "created_at": action.created_at.isoformat(),
                    "state": action.state,
                    **{
                        key: action.result[key]
                        for key in ("subject", "accepted", "criteria")
                        if key in action.result
                    },
                }
                for action in ResearchAction.objects.filter(
                    agent__assignment=assignment,
                    tool="review_model",
                    arguments__subject__inference__isnull=False,
                ).order_by("created_at")
            ],
            "serving_lifecycle": [
                {
                    "receipt": str(action.pk),
                    "created_at": action.created_at.isoformat(),
                    "state": action.state,
                    "operation": action.arguments.get("operation"),
                    "deployment": action.arguments.get("deployment"),
                    "campaign": action.arguments.get("campaign"),
                }
                for action in ResearchAction.objects.filter(
                    agent__assignment_id__in=research_evidence.owners(assignment),
                    tool="serving",
                    arguments__operation__in=["deploy", "stop"],
                ).order_by("created_at")
            ],
            "serving": [
                {
                    "deployment": str(model.pk),
                    "job": str(model.finetuning_job_id),
                    "model_id": model.model_id,
                    "checkpoint_hash": model.checkpoint_hash,
                    "context_length": model.max_model_len,
                    "state": research_serving.state(model),
                    # How long it was to serve, counted from ready, and when it stopped.
                    "lease": {
                        key: model.serving_runtime["lease"].get(key)
                        for key in ("ttl_seconds", "deadline", "closed_at")
                    },
                    "inferences": [
                        {
                            "id": str(request.pk),
                            "state": request.state,
                            "input": request.payload.get("decisions")
                            or request.payload.get("messages"),
                            "generation": {
                                key: request.payload.get(key)
                                for key in (
                                    "max_tokens",
                                    "temperature",
                                    "chat_template_kwargs",
                                    "deployment_generation",
                                    "checkpoint_hash",
                                )
                            },
                            "result": request.result,
                        }
                        for request in InferenceRequest.objects.filter(
                            deployment=model, payload__source="research"
                        ).order_by("created_at")
                    ],
                }
                for model in research_serving.observed(assignment).order_by("pk")
            ],
        },
    )


def discovery_facts(assignment):
    records, seen = [], set()
    for action in ResearchAction.objects.filter(
        agent__assignment=assignment,
        state="completed",
        tool__in=["platform", "inspect_source"],
    ).order_by("-created_at", "-pk"):
        if action.arguments.get("describe"):
            continue
        if action.tool == "platform":
            if action.arguments.get("name") not in {
                "get_model_catalog",
            }:
                continue
            observed = action.result
        else:
            if not isinstance(action.result, dict) or "dataset" not in action.result:
                continue
            observed = {
                key: action.result.get(key)
                for key in ("cell", "fingerprint", "dataset", "schema", "partition", "role")
            }
            cell = (
                Cell.objects.select_related("dataset")
                .filter(
                    pk=observed["cell"],
                    fingerprint=observed["fingerprint"],
                    dataset__project=assignment.project,
                )
                .first()
            )
            observed["retained_cell"] = cell_record(cell)
        identity = context_graph.canonical([action.tool, action.arguments.get("name"), observed])
        if identity in seen:
            continue
        seen.add(identity)
        records.append(
            {
                "receipt": str(action.pk),
                "at": action.completed_at.isoformat() if action.completed_at else None,
                "tool": action.tool,
                "operation": action.arguments.get("name"),
                "observed": observed,
            }
        )
    return list(reversed(records))


def lineage(project, cells):
    """Completed pipeline runs that produced the cells with these identifiers or the versions
    they were cut from, oldest first. A partition is traced to its source and a published
    version to its run."""
    pending, seen, runs = [UUID(str(cell)) for cell in cells], set(), {}
    while pending and len(seen) < 32:
        identifier = pending.pop()
        if identifier in seen:
            continue
        seen.add(identifier)
        pending += DataPartitionMember.objects.filter(
            cell_id=identifier, plan__project=project, plan__state="completed"
        ).values_list("plan__source_cell_id", flat=True)
        for run in DatasetPipelineRun.objects.filter(
            output_id=identifier, dataset__project=project, state="completed"
        ):
            runs[run.pk] = run.created_at
            pending.append(run.source_id)
    return sorted(runs, key=runs.get)


def transformation_facts(assignment, cells=()):
    """The pipeline runs behind an investigation's data: those its flows ran and those that
    produced the cells with these identifiers, whoever ran them."""
    owners = research_evidence.owners(assignment)
    actions = ResearchAction.objects.filter(
        agent__assignment_id__in=owners,
        tool="platform",
        arguments__name__in=sorted(research_services.PIPELINE_RUNS),
        state="completed",
    ).values_list("pk", flat=True)
    records = []
    for run in (
        DatasetPipelineRun.objects.filter(
            Q(request_key__in=[f"research:{action}" for action in actions])
            | Q(pk__in=lineage(assignment.project, cells)),
            dataset__project=assignment.project,
        )
        .select_related("pipeline__package", "source__dataset", "output__dataset")
        .order_by("created_at")
    ):
        package = run.pipeline.package if run.pipeline_id else None
        record = {
            "run": str(run.pk),
            "state": run.state,
            "source": cell_record(run.source),
            "output": cell_record(run.output),
            "specification": run.specification,
            "package": pipeline_packages.record(package) if package else None,
        }
        if package:
            source = pipeline_packages.files(package)
            record["entrypoints"] = [
                {
                    "path": path,
                    "content": source[path][:16000],
                    "total_characters": len(source[path]),
                    "truncated": len(source[path]) > 16000,
                }
                for path in dict.fromkeys(step["entrypoint"] for step in package.manifest["steps"])
            ]
        records.append(record)
    return records


def example_input(assignment, identifier):
    # Source authority belongs to the tool surface, which invokes acceptance.
    from overbae.services.research_tools import source_cell

    examples = assignment.specification.get("acceptance", {}).get("serving_examples", [])
    example = next((item for item in examples if item["id"] == identifier), None)
    if example is None:
        raise InputValidationError("Select a frozen serving example from the acceptance contract")
    spec = ServingExample.model_validate(example)
    cell = source_cell(assignment, spec.cell)
    if cell.fingerprint != spec.cell_fingerprint:
        raise InputValidationError("The acceptance source fingerprint changed")
    try:
        rows.verify(cell)
    except rows.RowStoreError as exc:
        raise InputValidationError(str(exc)) from exc
    found = list(rows.rows(cell, [spec.row]))
    if len(found) != 1:
        raise InputValidationError("The required source row is unavailable")
    value = found[0].input
    for part in spec.input_path:
        if not isinstance(value, dict) or part not in value:
            raise InputValidationError("The serving example input path is unavailable")
        value = value[part]
    text = value if isinstance(value, str) else context_graph.canonical(value)
    if hashlib.sha256(text.encode()).hexdigest() != spec.input_sha256:
        raise InputValidationError("The acceptance input differs from its frozen bytes")
    return text, {
        **spec.model_dump(mode="json"),
        "cell_fingerprint": cell.fingerprint,
        "input_sha256": hashlib.sha256(text.encode()).hexdigest(),
    }


# The most evidence one review reads, in characters.
REVIEW_LIMIT = 240000
# A review still running after this long has lost its worker, and another may take it over.
REVIEW_LOST_AFTER = 150
# Long enough for a held review to settle or to be taken over.
REVIEW_WAIT = REVIEW_LOST_AFTER + 10


@transaction.atomic
def reserve_review(agent, identity, arguments, reservation, *, retry=False):
    from overbae.services import research_science  # Scientific admission retains model reviews.

    research_science.experiment_for(agent.assignment, lock=True)
    owner = research_team.current_turn(agent)
    attempts = agent.actions.filter(request_key__startswith=f"acceptance:{identity}").order_by(
        "-created_at"
    )
    # A flow run reviews under its own agent; identical evidence has one verdict whoever asks.
    settled = (
        ResearchAction.objects.filter(
            agent__assignment_id__in=research_evidence.investigation(agent.assignment),
            tool="review_model",
            request_key__startswith=f"acceptance:{identity}",
            result__state="reviewed",
        )
        .order_by("-created_at")
        .first()
    )
    if settled is not None:
        return settled, False
    prior = attempts.first()
    if prior is not None:
        if prior.result.get("state") == "reviewed" or not retry:
            return prior, False
        if prior.state == "running":
            expired = (
                prior.started_at
                and prior.started_at + timedelta(seconds=REVIEW_LOST_AFTER) < timezone.now()
            )
            same_owner = (
                prior.result.get("owner_lease") == str(owner.lease)
                and owner.lease_expires_at
                and owner.lease_expires_at > timezone.now()
            )
            if expired and not same_owner:
                research.complete(
                    prior,
                    {"accepted": False, "state": "insufficient", "reason": "review_worker_lost"},
                    state="unknown",
                )
        if prior.state in {"pending", "running"} or attempts.count() >= 3:
            return prior, False
    action = research.claim(
        agent,
        f"acceptance:{identity}" + (f":attempt:{attempts.count() + 1}" if prior else ""),
        "review_model",
        arguments | {"previous_review": str(prior.pk) if prior else None},
        reservation,
    )
    if action.state == "denied":
        return action, False
    action.state = "running"
    action.started_at = timezone.now()
    action.result = {"state": "reviewing", "owner_lease": str(owner.lease)}
    action.save(update_fields=["state", "started_at", "result"])
    return action, True


@transaction.atomic
def settle_review(action, result, usage, *, state="completed", trace_inputs=None):
    ResearchAssignment.objects.select_for_update().get(pk=action.agent.assignment_id)
    ResearchAgent.objects.select_for_update().get(pk=action.agent_id)
    action = ResearchAction.objects.select_for_update().get(pk=action.pk)
    if action.state != "running":
        result = action.result | {"late_review": result}
        state = action.state
    return research.complete(
        action,
        result,
        state=state,
        usage=usage,
        cost=usage.get("response_cost"),
        trace_inputs=trace_inputs,
    )


def assessment(agent, subject, evidence, questions, *, retry=False):
    # Native tool dispatch invokes acceptance; use its current source boundary.
    from overbae.services.research_tools import source_boundary

    model = resolve_model(TaskType.JUDGE_SCORING)
    schema = resolution_schema(questions)
    boundary = source_boundary(agent.assignment)
    _, denied, _, _ = boundary
    subject_sources = research_evidence.review_sources(agent.assignment, subject)
    if denied and subject_sources & (denied | {"unresolved_evidence"}):
        raise InputValidationError("The review subject's source is no longer available")
    evidence = research_evidence.project_report(agent.assignment, evidence, boundary=boundary)
    payload = {"evidence": evidence, "questions": {k: q.model_dump() for k, q in questions.items()}}
    text = context_graph.canonical(payload)
    if len(text) > REVIEW_LIMIT:
        raise InputValidationError("Acceptance evidence exceeds the review limit; split the report")
    evidence_source_cells = sorted(
        research_evidence.review_sources(agent.assignment, evidence) - denied
    )
    source_cells = sorted(subject_sources | set(evidence_source_cells))
    system = EVIDENCE_INSTRUCTIONS + (
        "Independently check each criterion. Do not accept a claim because its author says it "
        "passed or because an output has high ROUGE. Return every question ID, with pass, fail "
        "or insufficient and a concise evidence-based explanation. Do not rewrite the output."
        " For inference, assess the response to its generation messages and requirements, "
        "not whether that response completed the surrounding research workflow."
        " A cost explicitly reported as an earlier snapshot must match its retained cost_snapshot "
        "receipt, not today's larger ledger. Subsequent reporting/review charges do not invalidate "
        "that historical snapshot. An unqualified claim of final total cost still requires current "
        "complete accounting; reservations and unknown charges are not measured spend."
    )
    identity = context_graph.fingerprint(
        {
            "subject": subject,
            "payload": payload,
            "model": model,
            "system": system,
            "schema": schema.model_json_schema(),
            "source_cells": source_cells,
            "evidence_source_cells": evidence_source_cells,
        }
    )
    tokens = research_continuity.tokens(text + system + schema.model_json_schema().__str__())
    quote = model_catalog.estimate_cost(
        model, int(tokens * 1.25) + 1024, effective_max_tokens(model, 2000)
    )
    if quote is None:
        raise InputValidationError("Acceptance reviewer pricing is unavailable")
    arguments = {
        "subject": subject,
        "evidence": evidence,
        "questions": payload["questions"],
        "model": model,
        "source_cells": source_cells,
        "evidence_source_cells": evidence_source_cells,
    }
    action, dispatch = reserve_review(agent, identity, arguments, quote * 1.1, retry=retry)
    # A review another worker holds has no verdict yet. Wait for it; reserving again takes
    # over one whose worker was lost.
    deadline = time.monotonic() + REVIEW_WAIT
    while not dispatch and action.state in {"pending", "running"} and time.monotonic() < deadline:
        time.sleep(2)
        action, dispatch = reserve_review(agent, identity, arguments, quote * 1.1, retry=retry)
    if not dispatch:
        return research_evidence.action_result(agent.assignment, action) | {
            "receipt": str(action.pk),
            "retry_available": action.state not in {"pending", "running"}
            and action.result.get("state") != "reviewed"
            and agent.actions.filter(request_key__startswith=f"acceptance:{identity}").count() < 3,
        }
    trace_inputs = {
        "model": model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": text}],
        "response_schema": schema.model_json_schema(),
        "max_completion_tokens": 2000,
    }
    try:
        raw, usage = call_llm(
            text,
            system_prompt=system,
            model=model,
            response_format=schema,
            max_tokens=2000,
            retry_deadline=120,
            max_attempts=1,
        )
    except Exception as exc:
        usage = getattr(exc, "stats", {})
        action = settle_review(
            action,
            {
                "accepted": False,
                "state": "insufficient",
                "subject": subject,
                "error": type(exc).__name__,
            },
            state="unknown",
            usage=usage,
            trace_inputs=trace_inputs,
        )
        return research_evidence.action_result(agent.assignment, action) | {
            "receipt": str(action.pk)
        }
    try:
        answers = ResolvedChoices.model_validate_json(raw).answers
        complete = set(answers) == set(questions) and all(
            a.choice in {"pass", "fail", "insufficient"} for a in answers.values()
        )
    except ValueError:
        answers, complete = {}, False
    result = {
        "subject": subject,
        "evidence_fingerprint": identity,
        "accepted": complete and all(a.choice == "pass" for a in answers.values()),
        "state": "reviewed" if complete else "insufficient",
        "criteria": {k: a.model_dump() for k, a in answers.items()},
        "raw": raw,
        "model": model,
    }
    action = settle_review(action, result, usage, trace_inputs=trace_inputs)
    return research_evidence.action_result(agent.assignment, action) | {"receipt": str(action.pk)}


def report_evidence(artifact):
    if artifact.kind != "report":
        raise InputValidationError("Select a retained report")
    with artifact.file.open("rb") as stream:
        data = stream.read(100001)
    if len(data) > 100000 or hashlib.sha256(data).hexdigest() != artifact.sha256:
        raise InputValidationError("Report bytes are unavailable, too large or changed")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InputValidationError("Retain a UTF-8 report for factual review") from exc
    return {"artifact": str(artifact.pk), "sha256": artifact.sha256, "text": text}


def review_data(assignment, artifact):
    # Native tool dispatch imports acceptance; use its shared source-access boundary.
    from overbae.services.research_tools import source_cell

    metadata = artifact.metadata
    if artifact.kind != "data" or metadata.get("format") not in {"jsonl", "parquet"}:
        raise InputValidationError("Select a native JSONL or Parquet export with a pinned source")
    if not metadata.get("cell"):
        raise InputValidationError("The retained export has no source identity")
    source = source_cell(assignment, metadata["cell"])
    rows.verify(source)
    if metadata.get("cell") != str(source.pk) or metadata.get("fingerprint") != source.fingerprint:
        raise InputValidationError("The export source identity changed")
    missing = object()
    differences, total = [], 0
    try:
        with research.artifact_stream(artifact) as snapshot:
            exported = (
                (json.loads(line) for line in snapshot)
                if metadata["format"] == "jsonl"
                else (
                    record
                    for batch in pq.ParquetFile(snapshot).iter_batches(batch_size=4096)
                    for record in batch.to_pylist()
                )
            )
            for index, (expected, actual) in enumerate(
                zip_longest(store.iter_rows(rows.frame_path(source)), exported, fillvalue=missing)
            ):
                total += 1
                if (
                    expected is missing
                    or actual is missing
                    or context_graph.canonical(expected) != context_graph.canonical(actual)
                ) and len(differences) < 100:
                    differences.append(index)
    except (ValueError, UnicodeDecodeError, pa.ArrowException) as exc:
        raise InputValidationError(
            "Retained data cannot be decoded in its declared format"
        ) from exc
    return {
        "accepted": not differences,
        "state": "verified" if not differences else "failed",
        "subject": {"artifact": str(artifact.pk), "sha256": artifact.sha256},
        "source": {"cell": str(source.pk), "fingerprint": source.fingerprint},
        "checked_records": total,
        "first_mismatched_indices": differences,
        "scope": "Checksum, full record coverage, order and value fidelity; task semantics and model quality require separate review.",
    }


def review_report(agent, artifact, *, retry=False):
    if artifact.action.tool == "flow_receipt":
        expected = context_graph.canonical(artifact.action.arguments).encode()
        if research.artifact_bytes(artifact, limit=len(expected)) != expected:
            raise InputValidationError("The execution receipt differs from its retained record")
        return {
            "state": "verified",
            "accepted": True,
            "subject": {"artifact": str(artifact.pk), "sha256": artifact.sha256},
            "scope": "Execution receipt integrity; task and output verification remain separate",
            "criteria": {
                "record_fidelity": {
                    "choice": "pass",
                    "reasoning": "Exact bytes match the server-retained execution record.",
                }
            },
        }
    if artifact.action.tool == "platform" and artifact.action.arguments.get("name") == "check_data":
        # Tool dispatch imports acceptance; reuse its source-access boundary after initialization.
        from overbae.services.research_tools import source_cell

        source = source_cell(agent.assignment, artifact.metadata.get("cell"))
        if source.fingerprint != artifact.metadata.get("fingerprint"):
            raise InputValidationError(
                "The validation report source identity changed or is unavailable"
            )
        arguments = artifact.action.arguments.get("arguments", {})
        report = experiment_native.check_data(
            source, arguments.get("row_schema", {}), arguments.get("minimum_rows", 1)
        )
        expected = context_graph.canonical(report).encode()
        if research.artifact_bytes(artifact, limit=len(expected)) != expected:
            raise InputValidationError(
                "The validation report differs from its recomputed source check"
            )
        return {
            "state": "verified",
            "accepted": True,
            "subject": {"artifact": str(artifact.pk), "sha256": artifact.sha256},
            "source": {"cell": str(source.pk), "fingerprint": source.fingerprint},
            "report": report,
            "scope": "Recomputed native validation and exact report bytes; task semantics remain separate",
        }
    evidence = report_evidence(artifact)
    text = evidence.pop("text")
    return review_claims(agent, evidence, text, retry=retry)


def review_claims(agent, subject, text, *, retry=False):
    return assessment(
        agent,
        subject,
        {"report": text, "verified_facts": facts(agent.assignment)},
        {
            "record_fidelity": decision_question(
                "Does the report accurately describe the supplied verified records? Fail for "
                "incorrect IDs, dataset roles, counts, recipes, metric values or model identity. "
                "Training context length, final-evaluation context length, serving context length "
                "and generation output-token limits are different quantities. Explicitly unknown "
                "facts are acceptable; contradicted factual claims are not. Measured training "
                "claims require matching trial, checkpoint, sample and metric evidence, including "
                "failed or unselected trials. Missing evidence is insufficient, not a pass. "
                "Do not substitute training loss for development loss or endpoint measurements "
                "for the selected checkpoint. Ignore identifiers "
                "outside the manifest unless the report misattributes them to a verified record."
            )
        },
        retry=retry,
    )


def review_inference(agent, request, *, retry=False, quality=True):
    """Verify what a deployment answered. ``quality`` also has the answer judged against the
    requirements of a serving example; without one, how good a model's answers are is what
    its benchmark measures, and here only that it answered in full."""
    if (
        request.project_id != agent.assignment.project_id
        or not research_serving.observed(agent.assignment).filter(pk=request.deployment_id).exists()
    ):
        raise InputValidationError("Select an inference belonging to this research assignment")
    subject = {
        "inference": str(request.pk),
        "payload_sha256": context_graph.fingerprint(request.payload),
        "response_sha256": context_graph.fingerprint(request.result),
    }
    if request.deployment.inference_contract == "decision" and request.state == "succeeded":
        try:
            serving_lease.completion(
                request.result, request.deployment, request.payload["decisions"]
            )
        except (ValueError, TypeError, KeyError):
            return {
                "subject": subject,
                "accepted": False,
                "state": "insufficient",
                "reason": "Decision response does not match its checkpoint and input contract",
            }
        return {
            "subject": subject,
            "accepted": True,
            "state": "verified",
            "basis": "Checkpoint identity, input-only decisions, ordered options and normalized predictions verified. Task quality remains established only by the separate sealed qualification.",
        }
    if (
        request.state != "succeeded"
        or request.result.get("truncated")
        or not request.result.get("content")
    ):
        return {
            "subject": subject,
            "accepted": False,
            "state": "insufficient",
            "reason": "A complete successful response is required",
        }
    if not quality:
        return {
            "subject": subject,
            "accepted": True,
            "state": "verified",
            "basis": "The deployment returned a complete response. Its quality is not judged here.",
        }
    action = ResearchAction.objects.filter(
        agent__assignment=agent.assignment, tool="serving", result__id=str(request.pk)
    ).first()
    example = action.arguments.get("example") if action else None
    requirement = ""
    source = None
    if example:
        source, spec = example_input(agent.assignment, example)
        requirement = "\n".join(spec["requirements"])
        if request.payload.get("research_source") != spec:
            raise InputValidationError("The inference has no matching frozen source receipt")
        if request.payload["messages"][-1].get("content") != source:
            raise InputValidationError(
                "The inference does not contain the exact frozen example input"
            )
    return assessment(
        agent,
        subject,
        {
            # What the assignment was asked to do. The deployed model was not asked this: it
            # was sent the messages.
            "assignment_request": agent.assignment.specification["objective"],
            "requirements": requirement,
            "messages": request.payload["messages"],
            "source": source,
            "response": request.result["content"],
        },
        {
            "faithfulness": decision_question(
                "Is every material output claim supported by the supplied input? Preserve uncertainty and causal qualifiers. Do not invent outcomes, advice or facts. Omitted details affect task_completion, not faithfulness; assess only claims actually expressed here. Accept neutral paraphrases with the same meaning."
            ),
            "task_completion": decision_question(
                "The task is the request in the supplied messages, sent to a deployed model; assignment_request only says what work produced that model, and the output is not expected to perform or report that work. Does this output fulfill the actual task and all supplied requirements? For a summary, require the central event, material contributing factors and reported outcome or concern when present. A factual headline that drops the task's essential meaning fails. Do not demand an outcome absent from the source, every minor detail, exact wording or arbitrary verbosity."
            ),
        },
        retry=retry,
    )


def completion_resources(assignment):
    actions = list(
        ResearchAction.objects.filter(agent__assignment=assignment)
        .exclude(tool="review_model")
        .only("cost_usd", "reservation_usd", "tool", "state", "completed_at")
    )
    committed = sum(
        (a.cost_usd if a.cost_usd is not None else a.reservation_usd for a in actions),
        Decimal(0),
    )
    observed_at = max((a.completed_at for a in actions if a.completed_at), default=None)
    budget = assignment.specification["budget"]
    return {
        "as_of": observed_at.isoformat() if observed_at else None,
        "deadline": assignment.deadline.isoformat(),
        "work_committed_usd": str(committed),
        "model_calls_used": sum(a.tool == "model" and a.state != "denied" for a in actions),
        "limits": budget,
        "basis": "Operational spend or reservations at the last completed action. Acceptance-review charges are excluded so a review does not invalidate its own evidence. Costs are accounting only; execution enforces the deadline, call and concurrency limits.",
    }


REQUESTED_ROWS = (
    "This stage does not train on a partition's train output directly: a transformation "
    "selected or rewrote its training rows. The stage's title and notes say which arm of the "
    "request it is. Check only the transformation that produced this stage's train data from "
    "its source, against how the request says this arm's rows are chosen. An arm that is to "
    "train on all of the training rows: every source row must be kept. An arm that is to train "
    "on a random sample: the code must draw the sample with a random generator (a fixed seed is "
    "fine) from the training rows, at about the share the request states; a selection by sort "
    "order, by position or by a rule tied to the rows' content or identity is not a random "
    "sample. Fail a selection that differs in kind from the request, or that draws rows from "
    "outside the training partition. Pass when the request does not say how this arm's rows are "
    "chosen. The other arms, other transformations in the lineage and how the partition itself "
    "was cut are not this question's subject."
)


def check_training_data(agent, specification, cells):
    subject = {"training_data": {role: str(cell.pk) for role, cell in cells.items()}}
    accepted = (
        ResearchAction.objects.filter(
            agent__assignment_id__in=research_evidence.investigation(agent.assignment),
            tool="review_model",
            state="completed",
            arguments__subject=subject,
            arguments__evidence__task=specification["task"],
            result__state="reviewed",
            result__accepted=True,
        )
        .order_by("-created_at")
        .first()
    )
    if accepted is not None:
        # Cells are immutable: these exact rows were accepted for this exact task.
        return accepted.result | {"receipt": str(accepted.pk)}
    prepared = []
    for role, cell in cells.items():
        prepared.append(
            {
                "role": role,
                **cell_record(cell),
                "examples": [
                    {"input": row.input, "expected_output": row.expected_output, **row.extra}
                    for row in rows.rows(cell, list(range(min(3, cell.rows))))
                ],
            }
        )
    stage = specification.get("stage")
    # A partition's own train output is every training row. Rows a transformation chose are
    # also checked against what the request says that arm trains on, before a GPU is spent.
    chosen = (
        stage is not None
        and "train_cell" in cells
        and not DataPartitionMember.objects.filter(cell=cells["train_cell"]).exists()
    )
    review = assessment(
        agent,
        subject,
        {
            "objective": agent.assignment.specification["objective"],
            # What the user has said since, including answers to the agent's questions.
            "user_instructions": research_continuity.brief(agent)["user_instructions"],
            "task": specification["task"],
            **({"stage": stage} if chosen else {}),
            "prepared_data": prepared,
            "transformations": transformation_facts(
                agent.assignment, [cell.pk for cell in cells.values()]
            ),
        },
        {
            **({"requested_rows": decision_question(REQUESTED_ROWS)} if chosen else {}),
            "task_semantics": decision_question(
                "Do the prepared prediction questions, targets and inputs preserve the "
                "source's documented label subject and prediction-time meaning? Check the "
                "source briefs, transformation code and examples together. The user's "
                "objective and instructions are the authority for what is to be predicted: "
                "when they name the target and a source field carries that name or meaning, "
                "its subject is documented by that statement, and an empty source brief is "
                "not a reason to withhold a verdict. Fail for a "
                "different labelled subject, target-revealing or post-outcome features, "
                "or treating observed actions as verified success. Required unknown label "
                "semantics are insufficient. Do not demand correctness labels for an explicitly "
                "defined imitation task or reject an intentionally faulty training recipe; "
                "this gate checks data semantics, not whether training will improve quality."
            ),
        },
        retry=True,
    )
    if not review.get("accepted"):
        raise InputValidationError(
            "Training data review failed: "
            + context_graph.canonical(
                {key: review[key] for key in ("receipt", "criteria", "error") if key in review}
            )
        )
    return review


ANSWER_REVIEWS = {
    "analyse": (
        "Do the measured claims in the answer match the supplied read receipts, execution outputs, input "
        "records and the experiment's own records (flow, flow_runs, campaigns)? Fail for a "
        "count, rate, column, setting or state that contradicts them. A measured claim that "
        "appears in none of them is insufficient. Explicitly stated unknowns and clearly "
        "marked judgement are acceptable.",
        "Does the answer address what the user asked, within what the experiment's records and "
        "read-only analysis of the approved inputs can establish? Fail when a requested part is "
        "ignored or the answer "
        "claims work that was not performed. Do not require a transformation, a trained "
        "model, report artifact or a saved flow. Read-only status answers may rely on the supplied "
        "native inspection and context-graph receipts, including records from other assignments in this project.",
    ),
    "prepare": (
        "Do the measured claims in the answer match the Workshop's record and the rows that "
        "were read? Fail for a count, partition, field or value that contradicts them. A "
        "measured claim that appears in none of them is insufficient. The Workshop's own "
        "summary is its account of what it did and supports a claim that restates it. "
        "Explicitly stated unknowns and clearly marked judgement are acceptable.",
        "Does the answer report the prepared data the user asked for, as the Workshop's "
        "verified publication establishes it? Fail when it claims data that was not published "
        "or leaves out that a requested part was not produced. Do not require a trained model, "
        "an evaluation or a flow run.",
    ),
    "operate": (
        "Does the answer report what the supplied operation receipts and current states show? "
        "Fail a claim that something was stopped, is running or is serving when they show "
        "otherwise. A deployment whose state is closed serves nothing more. A stop that was "
        "requested and has not settled is reported as requested, not as finished.",
        "Does the answer do what the request asked of the running work: stop it, or report "
        "where it stands? Fail when the requested operation was not performed and the answer "
        "does not say so. Do not require a deliverable, a report, a review of earlier work or "
        "anything newly run.",
    ),
}


def operation_evidence(agent, scope):
    """What the agent did to running work in this request, and where that work stands."""
    # Flow dispatch consumes acceptance through the native tools.
    from overbae.services import experiment_dispatch

    actions = agent.actions.filter(
        created_at__gte=scope["started_at"], state="completed", tool__in=["serving", "training"]
    )
    return {
        "operations": [
            {
                "receipt": str(action.pk),
                "tool": action.tool,
                "operation": action.arguments.get("operation"),
                "result": compact(
                    research_evidence.action_result(agent.assignment, action),
                    text_limit=2000,
                    items=10,
                ),
            }
            for action in actions.order_by("-created_at")[:8]
        ],
        "deployments": [
            {
                "deployment": item["deployment"],
                "model": item["model_id"],
                "state": item["state"],
                "closed_at": item["lease"].get("closed_at"),
                "error": item["error"],
            }
            for item in research_serving.describe(agent.assignment)
        ],
        "campaigns": [
            {"campaign": str(campaign.pk), "state": campaign.state}
            for campaign in research_evidence.campaigns(agent.assignment, observe=True)
        ],
        # The lead is sent these states, so its answer may report them.
        "flow_runs": [
            {key: run[key] for key in ("run", "revision", "state")}
            for run in experiment_dispatch.observations(agent.assignment)
        ],
    }


def check_answer(agent, scope, completion, evidence, kind):
    """Review an answer against the records behind it. ``kind`` names what the answer rests
    on: analyse, prepare or operate. Returns the review; the caller decides what a rejection
    means for the request."""
    fidelity, coverage = ANSWER_REVIEWS[kind]
    questions = {
        "answer_fidelity": decision_question(
            fidelity
            + " User instruction history establishes provenance, not renewed requirements. "
            "A saved note receipt proves that text was retained, not that every claim in it is true; "
            "verify its claims against the other supplied records."
        )
    }
    if completion.outcome == "completed":
        questions["request_coverage"] = decision_question(
            coverage + " Choosing answer delivery cannot waive requested execution: missing "
            "requested training, preparation, evaluation or deployment fails coverage. A user "
            "request to execute a specific saved flow requires a completed run in "
            "saved_flow_delivery matching its requested revision, parameters, resolved inputs "
            "and declared outputs. The current revision need not be the requested revision. "
            "A flow chosen by the agent is not an additional user requirement: verified direct "
            "operations may satisfy the requested result while an earlier failed flow stays failed."
        )
    review = assessment(
        agent,
        {"request": scope["id"], "delivery": "answer"},
        {
            "request": scope["text"],
            "answer": completion.summary,
            "limitations": completion.limitations,
            "saved_flow_delivery": research_experiments.output_delivery(agent.assignment),
            **evidence,
        },
        questions,
        retry=completion.retry,
    )
    research.event(agent.assignment, "acceptance_review", {"reviews": [review]}, agent)
    return review


def experiment_evidence(agent):
    """The experiment's own records, which the lead is sent as its state and may report: the
    saved flow, each run of it with its stages, and the training those runs started."""
    # Flow dispatch consumes acceptance through the native tools.
    from overbae.services import experiment_dispatch, experiment_stages

    assignment = agent.assignment
    if not assignment.experiment_revision_id:
        return {}
    document = research_experiments.current_revision(assignment).document
    return compact(
        {
            "flow": experiment_stages.describe(document)["stages"],
            "flow_runs": [
                {key: run[key] for key in ("run", "revision", "state", "failed_nodes", "nodes")}
                for run in experiment_dispatch.observations(assignment)
            ],
            "campaigns": [
                {
                    "campaign": str(campaign.pk),
                    "state": campaign.state,
                    "trials": [
                        {
                            "job": str(trial.job_id),
                            "model": trial.job.base_model,
                            "state": trial.job.status,
                            "hyperparameters": trial.job.hyperparameters,
                            "requested_configuration": trial.job.requested_configuration,
                            "effective_configuration": trial.job.effective_configuration,
                            "checkpoint": training_campaigns.published_checkpoint(trial.job),
                        }
                        for trial in campaign.trials.select_related("job")
                    ],
                }
                for campaign in research_evidence.campaigns(assignment, observe=True)
            ],
        },
        text_limit=2000,
        items=40,
    )


def answer_evidence(agent, scope, inputs):
    """What the agent read and computed in this request, newest first, and the experiment's
    records it may report from."""
    agent.refresh_from_db(fields=["notes"])
    actions = agent.actions.filter(created_at__gte=scope["started_at"], state="completed")
    evidence = {
        **experiment_evidence(agent),
        "benchmarks": [
            research_benchmarks.describe(plan, detail=False)
            for plan in research_benchmarks.plans(agent.assignment, observe=True).order_by(
                "created_at", "pk"
            )
        ],
        "scores": score_facts(agent.assignment),
        "inputs": inputs,
        "user_instruction_history": research_requests.instruction_history(agent.assignment),
        "saved_notes": research_notes.record(agent),
        "workshop": research_workshop.observations(agent.assignment),
        "executions": [
            {
                "code": compact(
                    research_evidence.action_arguments(agent.assignment, action).get("code", ""),
                    text_limit=4000,
                )
            }
            | observation(
                research_evidence.action_result(agent.assignment, action),
                str(action.pk),
                tool="python",
            )
            for action in actions.filter(tool="workspace", arguments__operation="python").order_by(
                "-created_at"
            )[:12]
        ],
    }
    records, seen, size = [], set(), 0
    budget = max(0, min(80000, REVIEW_LIMIT // 2 - len(context_graph.canonical(evidence))))
    reads = (
        actions.filter(
            Q(tool="inspect_source")
            | Q(tool="explore_context", arguments__operation__in=["read", "search", "traverse"])
            | Q(tool__in=["training", "serving", "benchmark"], arguments__operation="inspect")
            | Q(tool="platform", arguments__name__in=research_services.READS)
        )
        .select_related("agent__assignment")
        .order_by("-created_at", "-pk")
    )
    for action in reads.iterator():
        arguments = research_evidence.action_arguments(agent.assignment, action)
        identity = context_graph.fingerprint([action.tool, arguments])
        if identity in seen:
            continue
        seen.add(identity)
        value = research_evidence.action_result(agent.assignment, action)
        if action.tool == "training" and "campaign" in value:
            value = training_observation(value)
        result = observation(
            value,
            str(action.pk),
            tool="read"
            if action.tool == "explore_context" and arguments.get("operation") == "read"
            else action.tool,
        )
        if action.tool == "training" and "campaign" in value:
            result["campaign_state"] = {
                key: value["campaign"][key]
                for key in ("id", "state", "selected_trial", "evaluation")
                if key in value["campaign"]
            }
            result["trial_states"] = [
                {key: trial[key] for key in ("id", "job", "status") if key in trial}
                | {
                    "preparation": {
                        key: trial["preparation"][key]
                        for key in ("id", "state")
                        if key in trial["preparation"]
                    }
                    if trial.get("preparation")
                    else None
                }
                for trial in value["campaign"]["trials"][:32]
            ]
            result["execution_states"] = [
                {
                    key: execution[key]
                    for key in ("reference", "execution", "state")
                    if key in execution
                }
                for execution in value.get("executions", [])[:32]
            ]
            result["omitted_trial_states"] = max(0, len(value["campaign"]["trials"]) - 32)
            result["omitted_execution_states"] = max(0, len(value.get("executions", [])) - 32)
        record = {
            "receipt": str(action.pk),
            "tool": action.tool,
            "arguments": arguments,
            "result": result,
        }
        length = len(context_graph.canonical(record))
        if size + length > budget:
            break
        records.append(record)
        size += length
    return {**evidence, "reads": records, "read_evidence_compacted": len(records) < reads.count()}


def fitted(evidence):
    """Completion evidence within the review limit. Records the platform assembled are cut back
    before a finish is refused for their size: a flow report's measurements stay in the
    campaign and benchmark records, and the newest cost snapshots supersede older ones."""
    if len(context_graph.canonical(evidence)) > REVIEW_LIMIT:
        records = evidence["verified_records"]
        for run in records["flow_runs"]:
            for binding in run["outputs"].values():
                binding.pop("report", None)
        records["cost_snapshots"] = sorted(
            records["cost_snapshots"], key=lambda item: item["recorded_at"], reverse=True
        )[:3]
    return evidence


REPLY = (
    "The summary is the reply the user reads. Check two things. First: where the summary says "
    "an evaluation, a comparison or a prediction was made, it gives the result: an "
    "evaluation's score with its sample size, each compared arm's score and their difference, "
    "a prediction's answer with its probability. Second: where the request explicitly asks to "
    'be told or shown a result ("tell me how well it does", "show me its prediction", "tell '
    "me the difference\"), the summary gives that result's value. A model's purpose stated "
    'in the request ("train a model to predict survival") is not a request to see a '
    "prediction. A result the request makes conditional on an outcome that did not occur "
    '("if it wins, deploy it and send it three requests", and it did not win) is not '
    "required: the summary says the condition was not met. Fail when either is missing. "
    "Pass otherwise; nothing else is required of the summary."
)


def check_reply(agent, completion):
    """Review the reply against the request alone. The records behind it are reviewed apart:
    a reviewer given both loses track of which text the user is sent."""
    scope = research_requests.current(agent)
    review = assessment(
        agent,
        {"assignment_reply": True},
        {
            "request": scope["text"] if scope else agent.assignment.specification["objective"],
            "summary": completion.summary,
        },
        {"reply_results": decision_question(REPLY)},
        retry=completion.retry,
    )
    research.event(agent.assignment, "acceptance_review", {"reviews": [review]}, agent)
    return review


def check_completion(agent, artifacts, completion):
    claims = completion.model_dump(mode="json", exclude={"retry"})
    questions = {
        "record_fidelity": decision_question(
            "Do the supplied report texts and completion claims accurately describe the "
            "verified records? Fail for incorrect IDs, dataset roles, counts, recipes, "
            "metric values or model identity. Training, evaluation and serving context "
            "lengths and generation output-token limits are distinct. Explicit unknowns "
            "are acceptable. Measured claims need attributed trial, checkpoint and sample "
            "evidence; missing evidence is insufficient, not a pass. Assess the exact "
            "supplied report bytes and claims, including unmet or blocked outcomes. "
            "Artifact metadata alone does not establish content fidelity. Earlier attempts and "
            "independent handoffs are immutable historical evidence about their identified "
            "candidates, not additional current completion claims. A corrected historical "
            "mistake does not fail this submission when the supplied reports and claims "
            "accurately identify the correction and the current deliverables are verified. "
            "Unresolved contradictions about the current candidate still fail."
        ),
    }
    if completion.outcome == "completed":
        questions["deliverable_coverage"] = decision_question(
            "Do the verified records and retained deliverables establish the requested task's "
            "completion and declared acceptance criteria? A truthful partial report does not "
            "satisfy missing model, deployment or evaluation requirements. Ignore self-reported "
            "success unsupported by records. Source-level response quality is checked separately. "
            "Do not require model training for a benchmark-only or feasibility task."
            " If the user explicitly requested execution of a particular saved flow, require "
            "a completed run in saved_flow_delivery matching the requested revision, parameters, "
            "resolved inputs and declared outputs; the current revision is not necessarily "
            "the requested revision. An implementation flow "
            "chosen by the agent is not an additional user requirement: completed native "
            "operations with exact input, checkpoint and evaluation identities may satisfy "
            "the request while an earlier failed flow remains failed. Never relabel that "
            "historical flow as completed."
            " Require only what the request asks for: a request to train and evaluate a model "
            "asks for no deployment and no example prediction. How the completion summary "
            "words its results is reviewed separately."
            " For delivery=definition, require an explicit edit/plan-only request in the "
            "current working brief. A saved definition cannot satisfy a request to execute, "
            "train, evaluate or deploy. Verify the requested changes against the exact before/after "
            "definitions; unrelated changes or missing required edits fail."
        )
        questions["task_semantics"] = decision_question(
            "Do the reported measurements and transformations match the requested task and "
            "retained source semantics? Distinguish source fields from runtime-added fields, "
            "and explicit missing values from unavailable evidence. Assess only semantics "
            "needed by the requested work; a descriptive coverage report does not require "
            "a prediction target or model-quality result. When targets, questions or "
            "prediction-time inputs are produced or used, verify their meaning: "
            "a label for a user request does not label an "
            "assistant response, and an observed action is not verified correctness. Reject "
            "target leakage, relabelled subjects or unsupported claims of ground truth. "
            "A transformation manifest's input_schema lists the source columns the "
            "transformation reads, which include the column its target is derived from; a "
            "model's inputs are the fields of each prepared example's state. Judge leakage "
            "from the prepared examples, never from input_schema. "
            "Accuracy cannot validate an incorrect target definition. Missing necessary "
            "semantic evidence is insufficient; do not infer it from a successful training run."
        )
    elif completion.outcome in {"unmet", "blocked"}:
        questions["stopping_basis"] = decision_question(
            "Is ending this investigation justified by the retained evidence and remaining "
            "resources? A measured negative comparison can answer a scientific comparison "
            "request. For a requested repair or deployment, one unsuccessful attempt is not "
            "a stopping reason while an identified, supported, affordable next action remains. "
            "Check the original objective and available input_partitions, not an agent-added "
            "requirement to use a particular historical split. An inaccessible historical split "
            "does not block an allowed experiment on readable training descendants. Reparable "
            "configuration or allocation errors are not unavailable data. "
            "Accept concrete unavailable prerequisites, exhausted resources, or evidence that "
            "remaining supported approaches cannot satisfy the objective. Do not demand "
            "fabricated labels, weakened acceptance or unbounded speculative experiments."
        )
    reviews = [
        assessment(
            agent,
            {"assignment_acceptance": True},
            fitted(
                {
                    "objective": agent.assignment.specification["objective"],
                    "working_brief": research_continuity.brief(agent),
                    "definition": research_experiments.require_definition(
                        agent.assignment, artifacts
                    )
                    if completion.delivery == "definition"
                    else None,
                    "acceptance": agent.assignment.specification["acceptance"],
                    "current_budget": agent.assignment.specification["budget"],
                    "work_resources": completion_resources(agent.assignment),
                    "continuations": list(
                        agent.assignment.events.filter(
                            kind__in=["resumed", "budget_amended"]
                        ).values("kind", "payload")
                    ),
                    "verified_records": facts(agent.assignment),
                    "user_instruction_history": research_requests.instruction_history(
                        agent.assignment
                    ),
                    "saved_flow_delivery": research_experiments.output_delivery(agent.assignment),
                    "retained_deliverables": [research.artifact_record(a) for a in artifacts],
                    # Native receipts and the platform's own record are verified execution
                    # records, not authored narrative.
                    "reports": [
                        report_evidence(a)
                        for a in artifacts
                        if a.kind == "report"
                        and a.action.tool != "flow_receipt"
                        and a.metadata.get("generated_from") != "verified_platform_records"
                    ],
                    "artifact_reviews": [
                        {
                            "receipt": str(action.pk),
                            "at": action.completed_at.isoformat(),
                            "subject": action.result.get("subject"),
                            "accepted": action.result.get("accepted"),
                            "criteria": action.result.get("criteria"),
                            "scope": "Review of the identified artifact bytes, not completion of the experiment.",
                        }
                        for action in ResearchAction.objects.filter(
                            agent__assignment=agent.assignment,
                            tool="review_model",
                            state="completed",
                            completed_at__isnull=False,
                            arguments__subject__artifact__in=[str(a.pk) for a in artifacts],
                        ).order_by("created_at")
                    ],
                    "completion_claims": claims,
                }
            ),
            questions,
            retry=completion.retry,
        )
    ]
    examples = agent.assignment.specification.get("acceptance", {}).get("serving_examples", [])
    if examples and completion.outcome == "completed":
        configurations = set()
        for example in examples:
            action = (
                ResearchAction.objects.filter(
                    agent__assignment=agent.assignment,
                    tool="serving",
                    arguments__operation="infer",
                    arguments__example=example["id"],
                    state="completed",
                )
                .order_by("-created_at")
                .first()
            )
            request = (
                InferenceRequest.objects.filter(pk=action.result.get("id")).first()
                if action
                else None
            )
            if request is None:
                reviews.append(
                    {
                        "accepted": False,
                        "example": example["id"],
                        "state": "insufficient",
                        "reason": "No completed inference names this serving example. Send it "
                        "with serving(operation=infer, example=...), then finish again.",
                    }
                )
            else:
                configurations.add(
                    context_graph.fingerprint(
                        {
                            "instructions": request.payload["messages"][:-1],
                            **{
                                key: request.payload.get(key)
                                for key in (
                                    "model_id",
                                    "checkpoint_hash",
                                    "max_model_len",
                                    "max_tokens",
                                    "temperature",
                                    "chat_template_kwargs",
                                )
                            },
                        }
                    )
                )
                reviews.append(review_inference(agent, request, retry=completion.retry))
        if len(configurations) > 1:
            reviews.append(
                {
                    "accepted": False,
                    "state": "inconsistent_configuration",
                    "reason": "All required examples must qualify the same model, instructions and generation settings",
                }
            )
    elif completion.outcome == "completed":
        for model in research_serving.observed(agent.assignment):
            sent = InferenceRequest.objects.filter(
                deployment=model, payload__source="research"
            ).order_by("-created_at")
            request = sent.filter(state="succeeded").first() or sent.first()
            if (request is None or request.state != "succeeded") and research_serving.state(
                model
            ) in {"closed", "failed", "deleting", "deleted"}:
                # A deployment that no longer serves and answered nothing delivers nothing: a
                # later one is reviewed on its own answer, and the records say what was served.
                continue
            if request:
                reviews.append(
                    review_inference(agent, request, retry=completion.retry, quality=False)
                )
            else:
                reviews.append(
                    {
                        "accepted": False,
                        "deployment": str(model.pk),
                        "state": "insufficient",
                        "reason": "This deployment has answered no request, so nothing shows it "
                        "serves. Send it one through an inference stage or "
                        "serving(operation=infer), then finish again.",
                    }
                )
    research.event(agent.assignment, "acceptance_review", {"reviews": reviews}, agent)
    return reviews


def retain_manifest(action):
    record = facts(action.agent.assignment)
    data = (json.dumps(record, indent=2, ensure_ascii=False) + "\n").encode()
    return research.retain(
        action,
        SimpleNamespace(
            title="Verified research record",
            kind="report",
            path="platform://research/verified-record",
            metadata={"generated_from": "verified_platform_records"},
        ),
        data,
        source_cells=research_evidence.report_sources(action.agent.assignment, record),
    )
