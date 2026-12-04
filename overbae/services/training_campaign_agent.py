import json
from contextlib import suppress
from datetime import timedelta
from itertools import islice

from django.db import transaction
from django.utils import timezone

from modal_shared.training_monitoring import DEFAULT_POLICY
from overbae.core.errors import InputValidationError
from overbae.core.llms import call_llm
from overbae.core.model_registry import TaskType, resolve_model
from overbae.modal.decision_catalog import models as decision_models
from overbae.modal.model_registry import get_all_models_by_backend, get_training_context_policy
from overbae.models import (
    BillingService,
    Cell,
    ResearchAssignment,
    TrainingCampaign,
    TrainingCampaignDecision,
    TrainingControl,
)
from overbae.services import (
    model_catalog,
    research_evidence,
    research_training_evidence,
    training_agent,
    training_campaigns,
    training_diagnostics,
    training_execution,
    training_investigations,
    training_monitoring,
    training_provider,
    training_sources,
)
from overbae.services.billing_ledger import charge_llm_usage, ensure_credits
from overbae.services.context_graph import canonical, fingerprint
from overbae.services.datasets import rows
from overbae.services.training_campaign_contract import (
    CampaignDecision,
    ResearchCampaignDecision,
    TrainingRecipe,
)

SYSTEM = """You are the accountable training engineer for this entire campaign, not one GPU run.
You observe running trials while they train. Each episode receives new retained observations,
development curves, acknowledged controls, verification results and your investigation history.
Use wait when healthy training should continue or a measurement is still pending. The harness wakes
you on new evidence; wait launches nothing. Do not intervene merely because a review occurred.
Interpret training loss alongside independent task-quality metrics, sample coverage, configuration,
class errors and the best eligible checkpoint. Improving loss alone is not evidence of a fault.
Investigations arise from observed uncertainty or failure, never a prearranged experiment schedule.
Before a diagnostic, a follow-up trial or numeric live control, provide hypothesis (question,
mechanism, plausible alternatives, measurable prediction, comparison, falsification and recovery)
or continue an open investigation by its id. Baseline setup needs no investigation. The comparison
must distinguish recovery from the immediate pre-change state, improvement over the incumbent and
benefit relative to an unchanged control. An association is not causal proof. Conclude investigations
using measured evidence; contradicted remedies require a next action, not a claim of success.
An inconclusive latest intervention verification cannot support a supported conclusion. Record
the limitation as inconclusive; initial reload and qualification checks are not fresh training
measurements and cannot satisfy the required post-intervention verification horizon.
Use control for an advertised safe-point operation on the observed execution and configuration
revision. An execution must be running and the action listed in available_controls. A qualifying,
queued or finalizing execution cannot accept these controls; wait for actual running observations.
Numeric changes require a finite complete development metric and enough remaining checks to verify
their effect. Cite the exact observation:<execution>:<sequence> reference of the last development
check in the execution's development_trajectory for numeric controls and rollback; a development
receipt id alone is not that reference. Compatible checks arriving during your decision advance
the verification baseline; changed sample/configuration or recovery to the observed incumbent
requires a fresh review. Do not stack unverified changes. Do not guess that a requested control ran:
read its receipt and subsequent measurements. evaluate requests a fresh task evaluation. finish
ends that trial gracefully and publishes its selected checkpoint; cancel terminates it without
publishing a selectable model. Neither ends
the campaign. If a remedy fails, inspect why and recover, test another bounded hypothesis or retain
the incumbent with an explicit limitation. Other trials and CPU probes may run concurrently within
the execution deadline and concurrency limit. Preserve a credible comparison and avoid redundant work.
rollback is one atomic recovery workflow: request it while the execution is running. The platform
stops the predecessor, confirms provider exit, restores the checkpoint and resumes training for you.
Do not cancel first: cancellation is terminal for that trial and makes rollback unavailable.
Supply control.checkpoint and cite its checkpoint reference, the current development observation,
and a recovery hypothesis. It restores the saved weights, optimizer, scheduler, RNG, cursor and
configuration, then requalifies and continues within the original trial's remaining allowance.
Restoring a learning rate alone cannot undo weight damage. Compare resumed task measurements to
both the damaged trajectory and the saved incumbent; a restored artifact alone is not recovery.
Use rollback only when advertised. Do not include checkpoint for other controls.
Use conclude to record an investigation outcome; then decide the next action. Finish the campaign
only after its work is terminal and its evidence supports the best feasible deliverable. Quality
parity with lower cost, faster recovery or reliable execution is a useful outcome when measured.
Own setup, executable training design, diagnosis, repair and successive experiments until the
development objective is met or further work is not justified within the cost and time allowance.
Optimize the declared development metric. Training/development membership and targets, explicit
fixed_recipe constraints, and the sealed final evaluator are immutable. Defaults are suggestions.
Choose the supported base model, head width/rate, batch, epochs/steps, learning rate, warmup, weight
decay, adapters and monitoring. Submit only executable fields from recipe_contract. Omit unchanged
fields to inherit campaign defaults; explicit null removes an inherited setting. Use n_epochs, not aliases. Runtime derives micro-batches and gradient accumulation from
batch_size. The platform owns the verified trainer, optimizer/scheduler implementation, dataset
loading, checkpointing, health guards and reload verification. Choose procedure=platform when its
recipe is appropriate. Choose procedure=authored with a concrete implementation hypothesis when
you need a different optimizer, scheduler, loss, sampling, diagnostics or training procedure. An
authoring episode receives your implementation instructions and the actual reference source, writes
retained Python, and executes that exact code through qualification and training. A wrapper alone
is not an algorithmic improvement. Do not encode unsupported implementation fields as recipe keys.
Use small informative experiments when necessary, but account for their full setup and evaluation
cost. You may revise the recipe and implementation between trials, including after failure. Inspect
retained runtime failures and previous source before deciding to retry. Never repeat a failed
implementation unchanged without evidence the failure was transient. Do not force script changes
when the verified trainer is already suitable. Early stopping and checkpoint selection are native
capabilities available to both platform and authored procedures.
Use measured startup and optimizer timing plus the actual compute lease when sizing experiments.
Qualification, loading and publication consume that lease too. A resource-guard finish can shorten
a trial below its planned steps; distinguish incomplete fitting from evidence against its recipe.
Each trial is immutable. Use complete comparable development curves, configuration, failures and
selection evidence to decide whether a changed recipe or compatible transfer branch is worthwhile.
A successful trial alone does not prove improvement. Do not increase capacity or training length
without a task or development-evidence rationale. Prefer the least expensive credible experiment.
Plan useful pilot and continuation experiments together when appropriate. Reuse compatible preparation and verified artifacts; avoid repeating work without a new hypothesis.
initialization=base starts fresh. parent_weights transfers a verified compatible adapter and head;
parent_encoder transfers its adapter and resets the head. Both reset optimizer/scheduler/RNG/cursor
and require the same base/adapter architecture. They are experimental branches, not exact recovery.
Keep max_seconds within proposal_allowance. Preparation, training and retries consume the trial execution window; leave time for final qualification. Cost accounting is automatic. Do not allocate money between stages or discuss internal allowances.
Return trial to run an evidence-led experiment or finish when further experiments are not justified.
Use inspect before a decision when you need more evidence. Data inspection pages through only train
or development rows (at most 20 per call). Program inspection reads a retained trial file with
character offset/limit; omit path to list filenames. Events inspection pages through retained runtime
events (at most 50 per call). Cite inspection:<revision> for returned evidence. Inspection consumes a
planning decision and model-call allowance but launches no compute. Never guess an omitted file's contents.
Development curves contain scalar metrics and the latest class-error summary. Use kind=development
with a trial id and check offset/limit to inspect the full retained class support and confusion matrices.
Runtime inspection reads the pinned trainer, batching, loss and monitoring sources before a trial;
use kind=runtime with no path for its catalogue. Supply query to search literal text across that
catalogue or a listed path: results give matching lines and character offsets. Search pages use
offset/limit as match indices (at most 20); reads without query use character offset/limit.
Locate the relevant entrypoints directly instead of reading every file from its beginning. The
author receives the complete pinned trainer and its dependencies, so the planner needs enough
evidence for the implementation hypothesis, not an exhaustive source review before delegation.
Use the actual batching and callback contracts when designing authored changes. A runtime version
mismatch is unavailable evidence, never permission to substitute different source.
Artifact inspection reads a bounded UTF-8 byte slice of a completed trial's retained diagnostic file
under workspace/, output/ or qualification/. Supply its exact path from the authored source or logs.
Use it to examine measured diagnostics before revising a procedure; authored measurements remain
claims to check against independent evaluation, not trusted proof of task quality.
Use diagnose for a small standalone CPU investigation before committing to GPU training. Supply
Python source that reads /evidence/train.jsonl and /evidence/development.jsonl (index, input,
expected_output, extra) and writes a JSON object to /output/result.json. The isolated pinned runtime
has no network, credentials, final data or base weights. It has two CPUs, 4 GiB memory and a hard
10-180 second limit. Inspect distribution, lengths, missing fields or error hypotheses; do not
train a deployable model there. Return a concrete hypothesis and duration. The complete CPU/memory
lease plus 25 percent overhead is reserved automatically at current provider rates before launch.
The result and errors return as diagnostic:<revision> evidence. Missing output is a failed probe.
Authored diagnostic findings need validation; they cannot qualify a model or override frozen labels.
Check a probe's extraction against raw_example and inspected rows. An all-empty/all-missing report
that contradicts visible populated records is a failed extraction, not a data-quality finding.
Repair and repeat the probe when needed; process exit zero alone does not meet the investigation goal.
Set fields for other actions to null: proposal for trial, inspection for inspect, diagnostic for
diagnose, control for control and conclusion for conclude. wait and finish have no action payload.
Finish does not discard a usable model: the platform deterministically selects the lowest/highest
(depending on the declared direction) finite development metric of eligible published checkpoints,
then independently qualifies it on the sealed final suite. Each trial's selection field explicitly
reports eligibility, checkpoint identity, reload proof, matching development receipt and any blocker.
For tool-use SFT, inspect kind=predictions with trial and check IDs to read retained development
generations, reference calls and parse/schema failures before changing the recipe. Tool-call
pass rate measures first-call prediction, not successful external tool execution. Use the literal
metric generation/pass_rate for live verification. Lower loss alone is not tool-quality improvement.
Do not request final data. Cite only supplied evidence identities. proposal is null for finish.
"""


def data_evidence(campaign, role="train"):
    training_campaigns.require_readable_inputs(campaign)
    cell = Cell.objects.select_related("dataset").get(
        pk=campaign.specification["inputs"][role]["cell"]
    )
    cache_key = f"{role}_data"
    retained = campaign.knowledge.get(cache_key)
    if retained and retained["fingerprint"] == cell.fingerprint:
        return retained
    examples, mass, lengths = [], {}, []
    raw_example, common_options = None, None
    for row in rows.iter_rows(cell):
        if raw_example is None:
            raw = {
                "index": row.index,
                "input": row.input,
                "expected_output": row.expected_output,
                "extra": row.extra,
            }
            raw_example = (
                raw
                if len(canonical(raw).encode()) <= 16000
                else {"omitted": "Use data inspection for this large record"}
            )
        decision = row.extra.get("decision") or (row.input or {}).get("decision") or {}
        if common_options is None:
            common_options = decision.get("options")
        if decision and len(examples) < 6:
            preview = (
                dict(decision)
                if decision
                else {"input": row.input, "expected_output": row.expected_output}
            )
            if common_options and preview.get("options") == common_options:
                preview.pop("options")
                probabilities = preview.pop("target_probabilities", None)
                preview["options_reference"] = "common_options"
                if probabilities is not None:
                    preview["nonzero_target_probabilities"] = {
                        label: probability
                        for label, probability in zip(common_options, probabilities, strict=True)
                        if probability
                    }
            encoded = canonical(preview)
            examples.append(
                {
                    "index": row.index,
                    "decision_json" if decision else "conversation_json": encoded[:4000],
                    "truncated": len(encoded) > 4000,
                }
            )
        lengths.append(len(str(decision.get("state", row.input))))
        for label, probability in zip(
            decision.get("options", []), decision.get("target_probabilities", []), strict=False
        ):
            mass[label] = mass.get(label, 0) + probability
    lengths.sort()
    result = {
        "reference": f"cell:{cell.pk}",
        "fingerprint": cell.fingerprint,
        "examples": examples,
        "raw_example": raw_example,
        "common_options": common_options,
        "target_mass": mass,
        "character_lengths": {"median": lengths[len(lengths) // 2], "max": lengths[-1]}
        if lengths
        else None,
    }
    campaign.knowledge = {**campaign.knowledge, cache_key: result}
    campaign.save(update_fields=["knowledge"])
    return result


def event_evidence(event):
    payload = dict(event["payload"])
    manifest_key = "manifest" if event["kind"] == "checkpoint" else "artifact"
    if event["kind"] in {"checkpoint", "state"} and manifest_key in payload:
        payload[manifest_key] = {
            "reference": "Inspect events for the complete retained artifact manifest"
        }
    return {**event, "payload": payload}


def decision_prompt(packet):
    stable = (
        "context",
        "training_data",
        "development_data",
        "context_policy",
        "recipe_contract",
        "monitoring_contract",
        "catalogue",
    )
    keys = [key for key in stable if key in packet]
    keys += sorted(set(packet) - set(keys))
    return "{" + ",".join(canonical(key) + ":" + canonical(packet[key]) for key in keys) + "}"


def execution_evidence(campaign):
    evidence = []
    remaining = 8000
    for trial in campaign.trials.select_related("job").order_by("-created_at"):
        execution = trial.job.executions.select_related("program").order_by("generation").last()
        if execution is None:
            continue
        checkpoints = list(
            trial.job.retained_checkpoints.filter(
                attempt=execution.generation,
                state="available",
                verification__retention="immutable",
                verification__full_state_retained=True,
                verification__program=execution.program.fingerprint,
            ).order_by("-step")[:12]
        )
        available_controls = (
            [
                "cancel" if operation == "stop" else operation
                for operation in execution.program.manifest.get("controls", [])
            ]
            if execution.state == "running" and not training_execution.optimizer_finished(execution)
            else []
        )
        recovery_allowance = training_provider.recovery_allowance(execution)
        if (
            available_controls
            and checkpoints
            and execution.generation < 3
            and recovery_allowance["can_start"]
        ):
            available_controls.append("rollback")
        first_step = execution.observations.filter(kind="metrics").order_by("sequence").first()
        last_step = execution.observations.filter(kind="metrics").order_by("sequence").last()
        files, omitted = {}, []
        for name, source in execution.program.files.items():
            if len(source.encode()) <= remaining:
                files[name] = source
                remaining -= len(source.encode())
            else:
                omitted.append(name)
        evidence.append(
            {
                "reference": f"trial:{trial.pk}",
                "execution": str(execution.pk),
                "state": execution.state,
                "configuration_revision": execution.revision,
                "current_configuration": execution.configuration,
                "controls_supported": [
                    "cancel" if operation == "stop" else operation
                    for operation in execution.program.manifest.get("controls", [])
                ],
                "available_controls": available_controls,
                "recovery_allowance": recovery_allowance,
                "checkpoints": [
                    {
                        "reference": f"checkpoint:{checkpoint.pk}",
                        "id": str(checkpoint.pk),
                        "step": checkpoint.step,
                        "configuration_fingerprint": checkpoint.verification["configuration"],
                        "restores": {
                            name: checkpoint.manifest["receipt"]["configuration"].get(name)
                            for name in ("learning_rate", "max_grad_norm")
                        },
                        "revision": checkpoint.manifest["receipt"]["revision"],
                    }
                    for checkpoint in checkpoints
                ],
                "restored_checkpoint": str(execution.recovery_checkpoint_id)
                if execution.recovery_checkpoint_id
                else None,
                "limits": execution.limits,
                "program_fingerprint": execution.program.fingerprint,
                "files": files,
                "omitted_files": omitted,
                "qualification": execution.qualification,
                "timing": {
                    "submitted_at": execution.submission.get("intent_at"),
                    "first_optimizer_observed_at": first_step.observed_at.isoformat()
                    if first_step
                    else None,
                    "last_optimizer_observed_at": last_step.observed_at.isoformat()
                    if last_step
                    else None,
                    "completed_at": execution.completed_at.isoformat()
                    if execution.completed_at
                    else None,
                    "observed_steps": last_step.step if last_step else None,
                    "compute_lease_seconds": execution.submission.get("allowance", {}).get(
                        "seconds"
                    ),
                    "compute_seconds_remaining": training_provider.remaining_compute_seconds(
                        execution
                    ),
                },
                "events": [
                    event_evidence(event)
                    for event in (
                        execution.observations.exclude(kind__in=["metrics", "usage", "heartbeat"])
                        .order_by("-sequence")
                        .values("sequence", "kind", "step", "payload")[:16]
                    )
                ],
                "training_trajectory": list(
                    execution.observations.filter(kind="metrics")
                    .order_by("-sequence")
                    .values("sequence", "step", "payload")[:6]
                )[::-1],
                "development_trajectory": list(
                    execution.observations.filter(kind="validation")
                    .order_by("sequence")
                    .values("sequence", "step", "observed_at", "received_at", "payload")
                )[-24:],
                "controls": list(
                    TrainingControl.objects.filter(execution__job=trial.job)
                    .order_by("created_at")
                    .values(
                        "id",
                        "execution_id",
                        "operation",
                        "origin",
                        "reason",
                        "arguments",
                        "state",
                        "receipt",
                        "verification",
                    )
                ),
                "repairs": list(
                    trial.job.agent_runs.filter(reason="repair").values(
                        "id", "state", "result", "error"
                    )
                ),
            }
        )
    return evidence


def class_errors(metrics):
    summaries = {}
    for identity, family in metrics.get("categorical_families", {}).items():
        options, support, matrix = (
            family.get("options", []),
            family.get("support", []),
            family.get("confusion_matrix", []),
        )
        if not options or len(options) != len(support) or len(matrix) != len(options):
            continue
        classes, errors = [], []
        for index, label in enumerate(options):
            if len(matrix[index]) != len(options):
                continue
            if support[index]:
                classes.append(
                    {
                        "label": label,
                        "support": support[index],
                        "recall": matrix[index][index] / support[index],
                    }
                )
            errors += [
                {"expected": label, "predicted": options[column], "count": count}
                for column, count in enumerate(matrix[index])
                if column != index and count
            ]
        summaries[identity] = {
            "scored": family.get("scored"),
            "classes": len(options),
            "observed_classes": len(classes),
            "lowest_recall": sorted(classes, key=lambda item: (item["recall"], -item["support"]))[
                :10
            ],
            "largest_confusions": sorted(errors, key=lambda item: -item["count"])[:10],
            "full_metrics": "Inspect development evidence for the complete matrix and class support",
        }
    return summaries


def campaign_evidence(campaign):
    result = training_campaigns.describe(campaign)
    result.pop("latest_decision")
    for trial in result["trials"]:
        if trial["development"]:
            trial["latest_class_errors"] = class_errors(trial["development"][-1]["metrics"])
        for check in trial["development"]:
            generation = check["metrics"].get("generation")
            check["metrics"] = {
                key: value
                for key, value in check["metrics"].items()
                if not isinstance(value, (dict, list))
            }
            if generation:
                check["metrics"]["generation"] = generation
        selection = trial["selection"]
        if selection.get("development"):
            selection["development"] = {
                key: value for key, value in selection["development"].items() if key != "metrics"
            }
    return result


def comparison_evidence(campaign):
    if campaign.research_assignment_id is None:
        return []
    comparisons = []
    siblings = TrainingCampaign.objects.filter(
        project_id=campaign.project_id, research_assignment_id=campaign.research_assignment_id
    ).exclude(pk=campaign.pk)
    for sibling in siblings.order_by("created_at"):
        trials = []
        for trial in sibling.trials.select_related("job").order_by("created_at"):
            checks = training_campaigns.development_evidence(trial)
            for check in checks:
                check["metrics"] = {
                    key: value
                    for key, value in check["metrics"].items()
                    if not isinstance(value, (dict, list)) or key == "generation"
                }
            trials.append(
                {
                    "id": str(trial.pk),
                    "status": trial.job.status,
                    "model": trial.job.base_model,
                    "accepted_recipe": trial.job.hyperparameters,
                    "development": checks,
                }
            )
        comparisons.append(
            {
                "reference": f"campaign:{sibling.pk}",
                "state": sibling.state,
                "inputs": {
                    role: sibling.specification["inputs"][role] for role in ("train", "development")
                },
                "metric": sibling.specification["metric"],
                "direction": sibling.specification["direction"],
                "trials": trials,
            }
        )
    return comparisons


def inspect_evidence(campaign, request):
    if request.kind == "runtime":
        return training_sources.inspect_runtime(
            campaign.runtime,
            path=request.path,
            offset=request.offset,
            limit=request.limit,
            query=request.query,
        )
    training_campaigns.require_readable_inputs(campaign)
    if request.query is not None:
        raise InputValidationError("Source queries are only available for runtime inspection")
    if request.kind == "predictions":
        trial = campaign.trials.select_related("job").filter(pk=request.trial).first()
        if trial is None or request.check is None:
            raise InputValidationError("Select a trial and development check in this campaign")
        return training_monitoring.examples(
            trial.job, request.check, offset=request.offset, limit=min(request.limit, 10)
        )
    if request.kind == "development":
        trial = campaign.trials.select_related("job").filter(pk=request.trial).first()
        if trial is None:
            raise InputValidationError("Select a retained trial in this campaign")
        checks = training_campaigns.development_evidence(trial)
        end = request.offset + min(request.limit, 4)
        return {
            "checks": checks[request.offset : end],
            "next_offset": end if end < len(checks) else None,
        }
    if request.kind == "data":
        binding = campaign.specification["inputs"][request.role]
        cell = Cell.objects.get(pk=binding["cell"], dataset__project=campaign.project)
        if cell.fingerprint != binding["fingerprint"]:
            raise InputValidationError("The frozen campaign input changed")
        selected = list(
            islice(rows.iter_rows(cell), request.offset, request.offset + min(request.limit, 20))
        )
        return {
            "cell": str(cell.pk),
            "fingerprint": cell.fingerprint,
            "offset": request.offset,
            "rows": [
                {
                    "index": row.index,
                    "input": row.input,
                    "expected_output": row.expected_output,
                    "extra": row.extra,
                }
                for row in selected
            ],
            "next_offset": request.offset + len(selected) if selected else None,
        }
    trial = campaign.trials.select_related("job").filter(pk=request.trial).first()
    if trial is None:
        raise InputValidationError("Inspect a retained trial in this campaign")
    execution = trial.job.executions.select_related("program").order_by("generation").last()
    if execution is None:
        raise InputValidationError("This trial has no execution evidence yet")
    if request.kind == "artifact":
        return training_provider.inspect_artifact(
            execution, path=request.path, offset=request.offset, limit=request.limit
        )
    if request.kind == "events":
        return {
            "execution": str(execution.pk),
            "events": list(
                execution.observations.order_by("sequence").values(
                    "sequence", "kind", "step", "payload"
                )[request.offset : request.offset + min(request.limit, 50)]
            ),
        }
    files = execution.program.files
    if request.path is None:
        return {
            "fingerprint": execution.program.fingerprint,
            "files": {k: len(v) for k, v in files.items()},
        }
    if request.path not in files:
        raise InputValidationError("Select a file from this retained program")
    source = files[request.path]
    end = request.offset + request.limit
    return {
        "fingerprint": execution.program.fingerprint,
        "path": request.path,
        "source": source[request.offset : end],
        "offset": request.offset,
        "next_offset": end if end < len(source) else None,
    }


def evidence_references(campaign, packet):
    references = [f"campaign:{campaign.pk}"]
    references += [node["reference"] for node in packet["context"]["nodes"]]
    references += [
        item["result"]["inspection"]["reference"]
        for item in packet["previous_decisions"]
        if item["result"].get("inspection")
    ]
    references += [
        f"diagnostic:{item['revision']}"
        for item in packet["previous_decisions"]
        if (item["result"].get("diagnostic") or {}).get("outcome")
    ]
    for trial in packet["campaign"]["trials"]:
        references += [f"trial:{trial['id']}"] + [
            check["reference"] for check in trial["development"]
        ]
    for comparison in packet.get("comparisons", []):
        references.append(comparison["reference"])
        for trial in comparison["trials"]:
            references += [f"trial:{trial['id']}"] + [
                check["reference"] for check in trial["development"]
            ]
    for execution in packet["executions"]:
        references += [
            f"observation:{execution['execution']}:{item['sequence']}"
            for item in execution["events"]
            + execution["development_trajectory"]
            + execution["training_trajectory"]
        ]
        references += [f"control:{item['id']}" for item in execution["controls"]]
        references += [item["reference"] for item in execution["checkpoints"]]
        if execution["restored_checkpoint"]:
            references.append(f"checkpoint:{execution['restored_checkpoint']}")
    references += [f"investigation:{item['id']}" for item in packet["campaign"]["investigations"]]
    return list(dict.fromkeys(references))


def observation_evidence(campaign, comparisons):
    observation = training_investigations.observation_state(campaign)
    return {
        "fingerprint": fingerprint([observation["fingerprint"], comparisons]),
        "identities": observation["identities"],
    }


@transaction.atomic
def claim(campaign):
    campaign = (
        TrainingCampaign.objects.select_for_update(of=("self",))
        .select_related("context", "created_by")
        .get(pk=campaign.pk)
    )
    if campaign.state != "running" or campaign.decision_owner != "planner":
        return None
    training_campaigns.retire_expired_decisions(campaign)
    policy = training_campaigns.supervision(campaign)
    if policy["scope"] == "trial" and not campaign.trials.exists():
        return None
    if (
        policy["authority"] == "observe"
        and campaign.trials.exists()
        and not training_campaigns.unsettled(campaign)
    ):
        training_campaigns.finish(campaign)
        return None
    try:
        training_campaigns.validate_mutation(campaign, family="read")
    except training_sources.InputAccessChangedError as exc:
        training_campaigns.record_input_access_change(campaign, exc)
        return None
    except InputValidationError:
        return None
    if campaign.decisions.filter(state="running").exists():
        return None
    work_pending = training_campaigns.unsettled(campaign)
    if (
        campaign.decisions.count() >= campaign.specification["budget"]["max_decisions"]
        or timezone.now() >= campaign.deadline
    ):
        campaign.result = {**campaign.result, "limitation": "decision_allowance_exhausted"}
        campaign.save(update_fields=["result"])
        if not work_pending:
            training_campaigns.finish(campaign)
        return None
    comparisons = comparison_evidence(campaign)
    observation = observation_evidence(campaign, comparisons)
    previous = campaign.decisions.order_by("-revision").first()
    if (
        previous
        and previous.state == "completed"
        and (
            previous.result.get("action") in {"wait", "control", "recommend"}
            or previous.result.get("inspection_reused")
        )
        and previous.input.get("observation", {}).get("fingerprint") == observation["fingerprint"]
    ):
        return None
    if (
        work_pending
        and campaign.trials.exclude(job__status__in=training_campaigns.TERMINAL_JOBS).count()
        >= campaign.specification["budget"]["max_concurrent_trials"]
        and previous
        and previous.state == "completed"
        and previous.result.get("action") in {"trial", "wait", "control"}
        and all(
            trial.job.status not in training_campaigns.TERMINAL_JOBS
            and not trial.job.executions.filter(
                observations__kind__in=["validation", "error"]
            ).exists()
            for trial in campaign.trials.select_related("job")
        )
        and not any(
            trial["health"]
            or trial["controls"]
            or trial["development_receipts"]
            or trial["compute_budget_band"] in {1, 2}
            for trial in observation["identities"]["trials"]
        )
        and not observation["identities"]["diagnostics"]
        and not any(
            trial["development"] or trial["status"] in training_campaigns.TERMINAL_JOBS
            for comparison in comparisons
            for trial in comparison["trials"]
        )
        and not campaign.decisions.filter(state="executing").exists()
    ):
        return None
    packet = {
        "supervision": policy,
        "available_actions": ["inspect", "diagnose", "control", "conclude", "wait", "finish"]
        + (["trial"] if policy["scope"] == "search" else []),
        "observation": observation,
        "campaign": campaign_evidence(campaign),
        "comparisons": comparisons,
        "context": training_agent.context_packet(
            campaign.context, assignment=campaign.research_assignment
        ),
        "training_data": data_evidence(campaign),
        "development_data": data_evidence(campaign, "development"),
        "executions": execution_evidence(campaign),
        "context_policy": get_training_context_policy("modal"),
        "recipe_contract": TrainingRecipe.model_json_schema(),
        "monitoring_contract": {
            "fields_and_defaults": DEFAULT_POLICY,
            "early_stopping": {"patience": 2, "min_delta": 0.001, "warmup_checks": 2},
        },
        "catalogue": {
            key: value
            for key, value in {**get_all_models_by_backend("modal"), **decision_models()}.items()
            if key in campaign.specification["allowed_models"]
        },
        "previous_decisions": list(
            campaign.decisions.order_by("revision").values("id", "revision", "result", "error")
        ),
    }
    if campaign.research_assignment_id:
        packet = research_evidence.visible(campaign.research_assignment, packet)
    packet["evidence_references"] = evidence_references(campaign, packet)
    model = resolve_model(TaskType.TRAINING_AGENT)
    output_tokens = 3000 if work_pending else 6000
    packet["max_output_tokens"] = output_tokens
    estimated = model_catalog.estimate_cost(
        model, len((SYSTEM + decision_prompt(packet)).encode()) + 16000, output_tokens
    )
    if estimated is None:
        raise InputValidationError("Planner pricing is unavailable")
    reserve = estimated * 1.1
    if (
        training_campaigns.allowance(campaign)["available_usd"] is not None
        and reserve > training_campaigns.allowance(campaign)["available_usd"]
    ):
        if not work_pending:
            training_campaigns.finish(campaign)
        return None
    available = training_campaigns.allowance(campaign)
    packet["proposal_allowance"] = {
        "max_seconds": max(0, int(available["remaining_trial_seconds"]) - 300),
    }
    if available["available_usd"] is not None:
        packet["proposal_allowance"].update(
            max_allocation_usd=max(0, available["available_usd"] - 2 * reserve),
            pending_decision_reserve_usd=reserve,
            selection_decision_reserve_usd=reserve,
        )
    return TrainingCampaignDecision.objects.create(
        campaign=campaign,
        revision=campaign.decisions.count() + 1,
        input=json.loads(canonical(packet)),
        reservation_usd=training_campaigns.decimal(reserve),
        model=model,
        lease_expires_at=timezone.now() + timedelta(seconds=300),
    )


@transaction.atomic
def accept(episode, result, usage, *, agent=None):
    lock_owner(episode.campaign_id)
    campaign = TrainingCampaign.objects.select_for_update().get(pk=episode.campaign_id)
    current = TrainingCampaignDecision.objects.select_for_update().get(pk=episode.pk)
    if (
        current.lease != episode.lease
        or current.state != "running"
        or current.lease_expires_at <= timezone.now()
        or campaign.state != "running"
    ):
        raise InputValidationError("This planner no longer owns its decision")
    if (
        campaign.decision_owner == "research"
        and campaign.decision_agent_id != getattr(agent, "pk", None)
    ) or (campaign.decision_owner == "planner" and agent is not None):
        raise InputValidationError("This decision belongs to another scientific owner")
    training_campaigns.validate_mutation(campaign, family="read")
    policy = training_campaigns.supervision(campaign)
    if policy["scope"] == "trial" and result.action == "trial":
        raise InputValidationError(
            "The campaign supervises its configured trial; amend the flow for another trial"
        )
    if result.action == "control" and result.control:
        if result.control.operation not in policy["controls"]:
            raise InputValidationError("The control is outside the supervision mandate")
        affected = {
            "set_learning_rate": ("learning_rate", "head_learning_rate"),
            "set_clip_norm": ("max_grad_norm",),
        }.get(result.control.operation, ())
        fixed = campaign.specification["fixed_recipe"].get("hyperparameters", {})
        if any(name in fixed and fixed[name] != result.control.value for name in affected):
            raise InputValidationError("The control conflicts with an explicit recipe constraint")
    if set(result.evidence) - set(current.input["evidence_references"]):
        allowed = current.input["evidence_references"]
        raise InputValidationError(
            "Planner must cite retained evidence using the exact prefixed references from "
            "training.inspect.evidence_references, not action IDs or bare trial IDs. "
            f"Available references: {', '.join(allowed[:20])}"
        )
    current.usage = usage
    current.save(update_fields=["usage"])
    saved = result.model_dump(mode="json")
    if policy["authority"] == "observe" and result.action in {"trial", "diagnose", "control"}:
        current.result = {
            "action": "recommend",
            "recommendation": saved,
            "observation": current.input.get("observation", {}),
        }
        current.state = "completed"
        current.completed_at = timezone.now()
        current.save(update_fields=["result", "state", "completed_at"])
        return current
    if result.action in {"trial", "diagnose", "control"}:
        training_campaigns.validate_mutation(campaign)
    for field, action in {
        "proposal": "trial",
        "inspection": "inspect",
        "diagnostic": "diagnose",
        "control": "control",
        "conclusion": "conclude",
    }.items():
        if getattr(result, field) is not None and result.action != action:
            raise InputValidationError(f"Only {action} can include {field}")
    investigation = training_investigations.retain(campaign, current, result)
    if investigation:
        saved["investigation"] = str(investigation.pk)
    if result.action == "inspect":
        if result.inspection is None or result.proposal is not None:
            raise InputValidationError("An inspection requires one read request and no trial")
        request = result.inspection.model_dump(mode="json")
        prior = (
            campaign.decisions.filter(
                state="completed",
                result__inspection__request=request,
                input__observation__fingerprint=current.input["observation"]["fingerprint"],
            )
            .exclude(pk=current.pk)
            .order_by("revision")
            .first()
        )
        if prior:
            saved["inspection"] = prior.result["inspection"]
            saved["inspection_reused"] = True
        else:
            observed = inspect_evidence(campaign, result.inspection)
            if len(canonical(observed).encode()) > 64000:
                raise InputValidationError("Inspection exceeds 64 KiB; request a smaller page")
            saved["inspection"] = {
                "reference": f"inspection:{current.revision}",
                "request": request,
                "result": observed,
            }
    elif result.inspection is not None:
        raise InputValidationError("Only inspect can include an inspection request")
    elif result.action == "diagnose":
        if result.diagnostic is None or result.proposal is not None:
            raise InputValidationError("A diagnostic requires one program and no training trial")
        saved["diagnostic"] = training_diagnostics.reserve(campaign, result.diagnostic)
    elif result.action == "trial":
        if result.proposal is None:
            raise InputValidationError("A trial decision requires one proposal")
        trial = training_campaigns.propose(
            campaign, proposal=result.proposal, request_key=f"decision:{current.revision}"
        )
        if investigation:
            trial.investigation = investigation
            trial.save(update_fields=["investigation"])
        saved["trial"] = str(trial.pk)
    elif result.action == "control":
        control = training_investigations.apply_control(campaign, current, result, investigation)
        saved["control_id"] = str(control.pk)
    elif result.action == "conclude":
        concluded = training_investigations.conclude(campaign, result)
        saved["investigation"] = str(concluded.pk)
    elif result.action == "wait":
        if not (
            campaign.decisions.filter(state="executing").exists()
            or campaign.trials.exclude(job__status__in=training_campaigns.TERMINAL_JOBS).exists()
        ):
            raise InputValidationError("Wait requires active work or pending observations")
    elif result.action == "finish":
        if result.proposal is not None:
            raise InputValidationError("Finish cannot start a trial")
        finished = training_campaigns.finish(campaign, decision=current)
        saved["selected_trial"] = (
            str(finished.selected_trial_id) if finished.selected_trial_id else None
        )
        saved["outcome"] = finished.state
    current.state = "executing" if result.action == "diagnose" else "completed"
    current.result = saved
    current.completed_at = timezone.now() if current.state == "completed" else None
    current.save(update_fields=["state", "result", "completed_at"])
    return current


def lock_owner(campaign_id):
    # Research admission imports campaigns; resolve the parent lock owners after import.
    from overbae.services import execution_mandates, research_science

    owner = TrainingCampaign.objects.select_related("research_assignment").get(pk=campaign_id)
    parent = owner.research_assignment
    if parent:
        research_science.experiment_for(parent, lock=True)
        with suppress(InputValidationError):
            execution_mandates.lock_parents(parent)
        ResearchAssignment.objects.select_for_update().get(pk=parent.pk)


@transaction.atomic
def authorize_model(episode):
    lock_owner(episode.campaign_id)
    campaign = TrainingCampaign.objects.select_for_update().get(pk=episode.campaign_id)
    current = TrainingCampaignDecision.objects.select_for_update().get(pk=episode.pk)
    if (
        current.lease != episode.lease
        or current.state != "running"
        or current.lease_expires_at <= timezone.now()
        or campaign.decision_owner != "planner"
    ):
        return False
    try:
        training_campaigns.validate_mutation(campaign, family="read")
    except InputValidationError as error:
        if isinstance(error, training_sources.InputAccessChangedError):
            training_campaigns.record_input_access_change(campaign, error)
        current.state = "cancelled"
        current.error = str(error)
        current.result = {
            **current.result,
            "reason": getattr(error, "reason", "execution_authority_unavailable"),
        }
        current.completed_at = timezone.now()
        current.save(update_fields=["state", "error", "result", "completed_at"])
        return False
    return True


def run(campaign, *, episode=None):
    episode = episode or claim(campaign)
    if episode is None:
        return None
    output, stats = None, {}
    try:
        ensure_credits(episode.campaign.created_by)
        if not authorize_model(episode):
            return None
        parent = episode.campaign.research_assignment
        if parent:
            parent.refresh_from_db()
        packet = {
            **{key: value for key, value in episode.input.items() if key != "disclosure_sources"},
            "context": training_agent.refresh_context_packet(
                episode.campaign.context, episode.input["context"], assignment=parent
            ),
        }
        if parent:
            packet = research_evidence.visible(parent, packet)
        if not research_training_evidence.retain_model_sources(episode, campaign.project, packet):
            return None
        prompt = decision_prompt(packet)
        output, stats = call_llm(
            prompt,
            system_prompt=SYSTEM,
            model=episode.model,
            response_format=ResearchCampaignDecision
            if campaign.research_assignment_id
            else CampaignDecision,
            max_tokens=episode.input["max_output_tokens"],
            request_kwargs={"max_tokens": episode.input["max_output_tokens"]},
            reasoning_effort="medium",
            max_attempts=1,
            retry_deadline=240,
        )
        stats = {key: value for key, value in stats.items() if key != "reasoning_content"}
        return accept(episode, CampaignDecision.model_validate_json(output), stats)
    except training_sources.InputAccessChangedError as exc:
        training_campaigns.record_input_access_change(episode.campaign, exc)
        TrainingCampaignDecision.objects.filter(
            pk=episode.pk, lease=episode.lease, state="running"
        ).update(
            state="cancelled",
            usage=stats,
            error=str(exc),
            result={
                "reason": exc.reason,
                **({"rejected_proposal": output} if output is not None else {}),
            },
            completed_at=timezone.now(),
        )
        return None
    except Exception as exc:
        stats = {
            key: value
            for key, value in getattr(exc, "stats", stats).items()
            if key != "reasoning_content"
        }
        TrainingCampaignDecision.objects.filter(
            pk=episode.pk, lease=episode.lease, state="running"
        ).update(
            state="failed",
            usage=stats,
            error=f"{type(exc).__name__}: {exc}",
            result={"rejected_proposal": output} if output is not None else {},
            completed_at=timezone.now(),
        )
        raise
    finally:
        if stats:
            # A cancelled lease still incurred usage even though its answer cannot act.
            TrainingCampaignDecision.objects.filter(pk=episode.pk, lease=episode.lease).update(
                usage=stats
            )
            charge_llm_usage(
                episode.campaign.created_by,
                stats,
                service=BillingService.FINETUNING_JOB,
                project_id=episode.campaign.project_id,
                idempotency_key=f"training-campaign-decision:{episode.pk}",
                metadata={"campaign": str(episode.campaign_id), "decision": str(episode.pk)},
            )
