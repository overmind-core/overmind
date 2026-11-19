import hashlib
import json
from datetime import timedelta
from decimal import Decimal
from itertools import zip_longest
from types import SimpleNamespace

import pyarrow as pa
import pyarrow.parquet as pq
import tiktoken
from django.db import transaction
from django.utils import timezone

from overbae.core.errors import InputValidationError
from overbae.core.llms import call_llm, effective_max_tokens
from overbae.core.model_registry import TaskType, resolve_model
from overbae.models import (
    Cell,
    DatasetPipelineRun,
    InferenceRequest,
    ResearchAction,
    ResearchAgent,
    ResearchAssignment,
)
from overbae.services import (
    context_graph,
    experiment_native,
    model_catalog,
    research,
    research_benchmarks,
    research_continuity,
    research_evidence,
    research_experiments,
    research_serving,
    research_team,
    serving_lease,
    training_campaigns,
)
from overbae.services.compute_costs import training_cost
from overbae.services.datasets import pipeline_packages, rows, store
from overbae.services.judging.decisions import (
    EVIDENCE_INSTRUCTIONS,
    ResolvedChoices,
    decision_question,
    resolution_schema,
)
from overbae.services.research_contract import ServingExample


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


def facts(assignment):
    # Native flow execution shares acceptance services through research tools.
    from overbae.services import experiment_dispatch, research_tools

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
                    "published_checkpoint": training_campaigns.selection_evidence(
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
                "published_checkpoint": training_campaigns.selection_evidence(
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
    return {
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
        "discovery": discovery_facts(assignment),
        "input_partitions": research_tools.input_partitions(assignment),
        "benchmarks": [
            research_benchmarks.describe(p, detail=False)
            for p in research_benchmarks.plans(assignment, observe=True)
        ],
        "transformations": transformation_facts(assignment),
        "execution_failures": [
            {
                "receipt": str(action.pk),
                "at": action.completed_at.isoformat() if action.completed_at else None,
                "tool": action.tool,
                "operation": action.arguments.get("operation") or action.arguments.get("name"),
                "state": action.state,
                "error": action.result.get("error"),
            }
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
        "flow_runs": experiment_dispatch.observations(assignment, include_reports=True),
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
            research.artifact_record(a) for a in research_evidence.artifacts(assignment)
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
                agent__assignment=assignment,
                tool="serving",
                arguments__operation__in=["deploy", "retry", "stop"],
            ).order_by("created_at")
        ],
        "serving": [
            {
                "deployment": str(model.pk),
                "job": str(model.finetuning_job_id),
                "model_id": model.model_id,
                "checkpoint_hash": model.checkpoint_hash,
                "context_length": model.max_model_len,
                "inferences": [
                    {
                        "id": str(request.pk),
                        "state": request.state,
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
            for model in research_serving.deployments(assignment).order_by("pk")
        ],
    }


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


def transformation_facts(assignment):
    owners = [assignment.pk, *research_evidence.flows(assignment).values_list("pk", flat=True)]
    actions = ResearchAction.objects.filter(
        agent__assignment_id__in=owners,
        tool="platform",
        arguments__name="run_dataset_pipeline",
        state="completed",
    ).values_list("pk", flat=True)
    records = []
    for run in (
        DatasetPipelineRun.objects.filter(
            dataset__project=assignment.project,
            request_key__in=[f"research:{action}" for action in actions],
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


@transaction.atomic
def reserve_review(agent, identity, arguments, reservation, *, retry=False):
    ResearchAssignment.objects.select_for_update().get(pk=agent.assignment_id)
    owner = ResearchAgent.objects.select_for_update().get(pk=agent.pk)
    attempts = agent.actions.filter(request_key__startswith=f"acceptance:{identity}").order_by(
        "-created_at"
    )
    prior = attempts.first()
    if prior is not None:
        if prior.result.get("state") == "reviewed" or not retry:
            return prior, False
        if prior.state == "running":
            expired = (
                prior.started_at and prior.started_at + timedelta(seconds=150) < timezone.now()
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
def settle_review(action, result, usage, *, state="completed"):
    ResearchAssignment.objects.select_for_update().get(pk=action.agent.assignment_id)
    ResearchAgent.objects.select_for_update().get(pk=action.agent_id)
    action = ResearchAction.objects.select_for_update().get(pk=action.pk)
    if action.state != "running":
        result = action.result | {"late_review": result}
        state = action.state
    return research.complete(
        action, result, state=state, usage=usage, cost=usage.get("response_cost")
    )


def assessment(agent, subject, evidence, questions, *, retry=False):
    model = resolve_model(TaskType.JUDGE_SCORING)
    schema = resolution_schema(questions)
    payload = {"evidence": evidence, "questions": {k: q.model_dump() for k, q in questions.items()}}
    text = context_graph.canonical(payload)
    if len(text) > 240000:
        raise InputValidationError("Acceptance evidence exceeds the review limit; split the report")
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
        }
    )
    tokens = len(
        tiktoken.get_encoding("o200k_base").encode(
            text + system + schema.model_json_schema().__str__()
        )
    )
    quote = model_catalog.estimate_cost(
        model, int(tokens * 1.25) + 1024, effective_max_tokens(model, 2000)
    )
    if quote is None:
        raise InputValidationError("Acceptance reviewer pricing is unavailable")
    action, dispatch = reserve_review(
        agent,
        identity,
        {
            "subject": subject,
            "evidence": evidence,
            "questions": payload["questions"],
            "model": model,
        },
        quote * 1.1,
        retry=retry,
    )
    if not dispatch:
        return action.result | {
            "receipt": str(action.pk),
            "retry_available": action.state not in {"pending", "running"}
            and action.result.get("state") != "reviewed"
            and agent.actions.filter(request_key__startswith=f"acceptance:{identity}").count() < 3,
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
        )
        return action.result | {"receipt": str(action.pk)}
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
    action = settle_review(action, result, usage)
    return action.result | {"receipt": str(action.pk)}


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


def review_inference(agent, request, *, retry=False):
    if (
        request.project_id != agent.assignment.project_id
        or not research_serving.deployments(agent.assignment)
        .filter(pk=request.deployment_id)
        .exists()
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
            "objective": agent.assignment.specification["objective"],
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
                "Does this output fulfill the actual task and all supplied requirements? For a summary, require the central event, material contributing factors and reported outcome or concern when present. A factual headline that drops the task's essential meaning fails. Do not demand an outcome absent from the source, every minor detail, exact wording or arbitrary verbosity."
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


def check_training_data(agent, specification, cells):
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
    review = assessment(
        agent,
        {"training_data": {role: str(cell.pk) for role, cell in cells.items()}},
        {
            "objective": agent.assignment.specification["objective"],
            "task": specification["task"],
            "prepared_data": prepared,
            "transformations": transformation_facts(agent.assignment),
        },
        {
            "task_semantics": decision_question(
                "Do the prepared prediction questions, targets and inputs preserve the "
                "source's documented label subject and prediction-time meaning? Check the "
                "source briefs, transformation code and examples together. Fail for a "
                "different labelled subject, target-revealing or post-outcome features, "
                "or treating observed actions as verified success. Required unknown label "
                "semantics are insufficient. Do not demand correctness labels for an explicitly "
                "defined imitation task or reject an intentionally faulty training recipe; "
                "this gate checks data semantics, not whether training will improve quality."
            )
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
            {
                "objective": agent.assignment.specification["objective"],
                "working_brief": research_continuity.brief(agent),
                "definition": research_experiments.require_definition(agent.assignment, artifacts)
                if completion.delivery == "definition"
                else None,
                "acceptance": agent.assignment.specification["acceptance"],
                "current_budget": agent.assignment.specification["budget"],
                "work_resources": completion_resources(agent.assignment),
                "continuations": list(
                    agent.assignment.events.filter(kind__in=["resumed", "budget_amended"]).values(
                        "kind", "payload"
                    )
                ),
                "verified_records": facts(agent.assignment),
                "retained_deliverables": [research.artifact_record(a) for a in artifacts],
                # Native receipts are verified execution records, not authored narrative.
                "reports": [
                    report_evidence(a)
                    for a in artifacts
                    if a.kind == "report" and a.action.tool != "flow_receipt"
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
            },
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
                    {"accepted": False, "example": example["id"], "state": "insufficient"}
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
        for model in research_serving.deployments(agent.assignment):
            request = (
                InferenceRequest.objects.filter(deployment=model, payload__source="research")
                .order_by("-created_at")
                .first()
            )
            if request:
                reviews.append(review_inference(agent, request, retry=completion.retry))
            else:
                reviews.append(
                    {"accepted": False, "deployment": str(model.pk), "state": "insufficient"}
                )
    research.event(agent.assignment, "acceptance_review", {"reviews": reviews}, agent)
    if any(not review.get("accepted") for review in reviews):
        raise InputValidationError(
            "Completion acceptance failed; inspect the retained reviews and correct unsupported "
            "claims or outputs. Missing deliverables may be reported as unmet, but their factual "
            "summary must still match the records. " + context_graph.canonical(reviews)[:3500]
        )
    return reviews


def retain_manifest(action):
    data = (
        json.dumps(facts(action.agent.assignment), indent=2, ensure_ascii=False) + "\n"
    ).encode()
    return research.retain(
        action,
        SimpleNamespace(
            title="Verified research record",
            kind="report",
            path="platform://research/verified-record",
            metadata={"generated_from": "verified_platform_records"},
        ),
        data,
    )
