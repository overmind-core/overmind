import json

from django.db import transaction
from django.utils import timezone
from pydantic import ValidationError
from rest_framework.exceptions import ValidationError as ServiceValidationError

from overbae.core.errors import InputValidationError
from overbae.models import (
    DataPartitionPlan,
    DatasetPipelineRun,
    ExperimentNodeExecution,
    NativeEvaluationPlan,
    ResearchAction,
    TrainingCampaign,
)
from overbae.services import (
    context_graph,
    experiment_artifacts,
    experiment_native,
    experiment_native_contract,
    research,
    research_benchmarks,
    research_evidence,
    research_serving,
    research_workspace,
    serving_lease,
    training_campaigns,
)
from overbae.services.datasets.rows import RowStoreError
from overbae.services.experiment_catalog import resolved
from overbae.services.experiment_interfaces import bound_arguments
from overbae.services.experiment_settings import benchmark_participants


def submit(agent, revision, node, inputs, *, key):
    # The domain dispatcher imports experiment services for agent-authored operations.
    from overbae.services import experiment_preflight, research_tools

    payload = arguments(node, inputs)
    if node["operation"]["tool"] == "workspace":
        payload["code"] = experiment_artifacts.execution_code(payload["code"], key)
    previous = agent.actions.filter(request_key=key).exclude(state="pending").first()
    if previous is not None:
        receipt = research.claim(agent, key, node["operation"]["tool"], payload)
        if (
            receipt.experiment_revision_id != revision.pk
            or receipt.experiment_node != node["id"]
            or receipt.experiment_inputs != inputs
        ):
            raise InputValidationError("This request key already binds a different node execution")
        return receipt
    experiment_preflight.validate_resolved(agent.assignment.project, node, inputs)
    validate_native_bindings(agent.assignment, node["operation"]["tool"], payload, inputs)
    receipt = research.claim(agent, key, node["operation"]["tool"], payload)
    with transaction.atomic():
        receipt = (
            ResearchAction.objects.select_for_update()
            .select_related("agent__assignment")
            .get(pk=receipt.pk)
        )
        if receipt.state != "pending":
            return receipt
        receipt.experiment_revision = revision
        receipt.experiment_node = node["id"]
        receipt.experiment_inputs = inputs
        receipt.state = "running"
        receipt.started_at = timezone.now()
        receipt.save(
            update_fields=[
                "experiment_revision",
                "experiment_node",
                "experiment_inputs",
                "state",
                "started_at",
            ]
        )
    try:
        result = invoke_native(receipt)
    except (InputValidationError, ValidationError, ValueError, RowStoreError) as exc:
        research.complete(receipt, research_tools.argument_failure(exc), state="failed", cost=0)
        raise
    except Exception:
        research.complete(
            receipt, {"error": "Node operation outcome requires reconciliation"}, state="unknown"
        )
        raise
    else:
        research.complete(receipt, result, cost=0)
    return receipt


def invoke_native(action, *, workspace=None):
    # The native dispatcher imports graph execution for experiment tools.
    from overbae.services import research_tools

    if action.tool == "workspace":
        for value in action.experiment_inputs.values():
            for binding in value if isinstance(value, list) else [value]:
                if binding.get("artifact"):
                    research_workspace.stage_artifact(
                        action.agent,
                        binding["artifact"],
                        fingerprint=binding["fingerprint"],
                        sandbox=workspace,
                    )
    return research_tools.invoke(action, workspace=workspace)


def cell_output(cell, *, sealed=False):
    return {
        "kind": "data",
        "cell": str(cell.pk),
        "dataset": str(cell.dataset_id),
        "fingerprint": cell.fingerprint,
        "sealed": sealed,
    }


def execution_result(action):
    if action.tool == "workspace":
        if action.result.get("state") == "completed" or action.result.get("timed_out"):
            return action.result
        status = (
            action.agent.actions.filter(
                tool="workspace",
                arguments__execution=str(action.pk),
                arguments__operation__in=["status", "interrupt"],
                state="completed",
            )
            .order_by("-created_at")
            .first()
        )
        if status:
            return status.result
    return action.result


def poll(action):
    if action.tool != "workspace" or action.arguments.get("operation") != "python":
        return
    if action.result.get("state") in {"completed", "failed"}:
        return
    sandbox = research_workspace.existing(action.agent)
    if sandbox is None:
        return
    result = research_workspace.rpc(sandbox, {"operation": "status", "execution": str(action.pk)})
    action.result = result
    action.save(update_fields=["result"])
    if result.get("state") == "completed":
        research_workspace.checkpoint(action.agent, sandbox, covered=str(action.pk))
    if result.get("state") in {"accepted", "running", "completed"} and action.state in {
        "unknown",
        "running",
    }:
        research.complete(action, result, cost=0)


def reconcile(action):
    # Domain admission persists its idempotent request before queuing provider work.
    from overbae.services import research_tools

    if action.state not in {"running", "unknown"}:
        return
    key = f"research:{action.pk}"
    project = action.agent.assignment.project
    record = None
    result = None
    replayable_admission = False
    workspace = None
    if action.tool == "component" and action.arguments.get("operation") == "run":
        from overbae.models import ComponentExecution
        from overbae.services import component_execution

        replayable_admission = True
        record = ComponentExecution.objects.filter(action=action).first()
        if record:
            result = component_execution.describe(record)
    if action.tool in {"prediction", "score"}:
        from overbae.models import PredictionEvaluation, PredictionSet
        from overbae.services import experiment_predictions, experiment_scoring

        replayable_admission = action.arguments.get("operation") == "run"
        if action.tool == "prediction":
            record = PredictionSet.objects.filter(project=project, request_key=key).first()
            if record:
                result = experiment_predictions.describe(record)
        else:
            record = (
                PredictionEvaluation.objects.filter(run__project=project, request_key=key)
                .select_related("run", "suite")
                .first()
            )
            if record:
                result = experiment_scoring.describe(record)
    if action.tool == "platform" and action.arguments.get("name") == "create_data_partition":
        replayable_admission = True
        record = DataPartitionPlan.objects.filter(project=project, request_key=key).first()
        if record:
            result = {"workflow": {"id": str(record.pk)}}
    elif action.tool == "platform" and action.arguments.get("name") == "run_dataset_pipeline":
        replayable_admission = True
        record = DatasetPipelineRun.objects.filter(
            dataset__project=project, request_key=key
        ).first()
        if record:
            result = {"run": {"id": str(record.pk)}}
    elif action.tool == "benchmark":
        replayable_admission = action.arguments.get("operation") == "run"
        record = research_benchmarks.plans(action.agent.assignment).filter(request_key=key).first()
        if record:
            result = research_benchmarks.describe(record)
    elif action.tool == "training" and action.arguments.get("operation") == "create":
        replayable_admission = True
        record = TrainingCampaign.objects.filter(
            research_assignment=action.agent.assignment, request_key=key
        ).first()
        if record:
            result = training_campaigns.describe(record)
    elif action.tool == "workspace" and action.arguments.get("operation") == "python":
        action.agent.refresh_from_db()
        # Submit deduplicates in the original kernel. A lost sandbox must not replay
        # an uncertain execution against an older filesystem snapshot.
        workspace = research_workspace.existing(action.agent)
        replayable_admission = not action.agent.workspace.get("sandbox") or workspace is not None
    if (
        action.tool == "platform"
        and action.arguments.get("name") in experiment_native_contract.WRITES
    ):
        replayable_admission = True
    if action.tool == "serving" and action.arguments.get("operation") == "infer":
        from overbae.models import InferenceRequest
        from overbae.services import inference_requests

        inference = InferenceRequest.objects.filter(project=project, request_key=key).first()
        if inference:
            result = inference_requests.describe(inference)
        else:
            replayable_admission = True
    if result is None and replayable_admission:
        ResearchAction.objects.filter(pk=action.pk, state="unknown").update(state="running")
        try:
            result = invoke_native(action, workspace=workspace)
        except (
            InputValidationError,
            ValidationError,
            ServiceValidationError,
            ValueError,
            RowStoreError,
        ) as exc:
            research.complete(action, research_tools.argument_failure(exc), state="failed", cost=0)
            return
    if result is not None:
        research.complete(action, result, cost=0)
    poll(action)


def observe(action):
    if action.state != "completed":
        return {"state": action.state, "outputs": {}}
    assignment = action.agent.assignment
    outputs = action.experiment_outputs
    result = execution_result(action)
    if action.tool == "workspace":
        if result.get("timed_out") or result.get("exit_code") not in {None, 0}:
            return {"state": "failed", "outputs": {}}
        state = result.get("state", "unknown")
        if state != "completed":
            return {"state": state, "outputs": {}}
        if result.get("exit_code") != 0:
            return {"state": "unverified", "outputs": {}}
        return {"state": "completed" if outputs else "awaiting_output", "outputs": outputs}
    if action.tool == "component":
        if action.arguments.get("operation") == "run":
            from overbae.models import ComponentExecution
            from overbae.services import component_execution

            result = component_execution.describe(ComponentExecution.objects.get(action=action))
            if result["state"] == "unknown":
                result["state"] = "failed"
        return {
            "state": result.get("state", "unknown"),
            "outputs": result.get("outputs", {}),
            "error": result.get("error", ""),
        }
    if action.tool == "prediction":
        from overbae.services import (
            experiment_predictions,  # Prediction services use shared admission.
        )

        predictions = experiment_predictions.get(assignment.project, result.get("id"))
        return {
            "state": predictions.state,
            "outputs": {
                "predictions": {
                    "kind": "predictions",
                    "prediction_set": str(predictions.pk),
                    "candidate": str(predictions.candidate_id),
                    "cell": str(predictions.cell_id),
                    "fingerprint": predictions.fingerprint,
                }
            }
            if predictions.state == "completed"
            else {},
        }
    if action.tool == "score":
        from overbae.services import experiment_scoring  # Scoring uses the shared native services.

        evaluation = experiment_scoring.get(assignment.project, result.get("id"))
        report = experiment_scoring.describe(evaluation)
        return {
            "state": report["state"],
            "outputs": {
                "scores": {
                    "kind": "scores",
                    "evaluation": report["id"],
                    "report": report["report"],
                    "accepted": report["accepted"],
                    "fingerprint": report["fingerprint"],
                    "phase": "development",
                    "protocol": str(evaluation.suite_id),
                    "data": str(evaluation.prediction_set.cell_id),
                    "candidate": str(evaluation.prediction_set.candidate_id),
                    "model": {
                        "kind": "model",
                        "asset": str(evaluation.prediction_set.candidate_id),
                        "fingerprint": evaluation.prediction_set.candidate.fingerprint,
                    },
                }
            }
            if report["state"] == "completed"
            else {},
        }
    if action.tool == "platform":
        name = action.arguments.get("name")
        if name in experiment_native_contract.WRITES:
            return experiment_native.observe(action) or {"state": "unverified", "outputs": {}}
        if name == "run_dataset_pipeline":
            run = (
                DatasetPipelineRun.objects.filter(
                    pk=result.get("run", {}).get("id"),
                    dataset__project=assignment.project,
                    request_key=f"research:{action.pk}",
                )
                .select_related("output")
                .first()
            )
            if run:
                outputs = (
                    {"data": cell_output(run.output)}
                    if run.state == "completed" and run.output_id and run.mode == "publish"
                    else {}
                )
                return {
                    "state": run.state,
                    "outputs": outputs,
                    "error": run.error,
                }
        if name == "create_data_partition":
            plan = (
                DataPartitionPlan.objects.filter(
                    pk=result.get("workflow", {}).get("id"),
                    project=assignment.project,
                    request_key=f"research:{action.pk}",
                )
                .prefetch_related("members__cell")
                .first()
            )
            if plan:
                outputs = (
                    {
                        m.role: {
                            **cell_output(m.cell, sealed=m.role == "final"),
                            "partition": str(plan.pk),
                        }
                        for m in plan.members.all()
                    }
                    if plan.state == "completed"
                    else {}
                )
                return {"state": plan.state, "outputs": outputs, "error": plan.error}
    if action.tool == "benchmark":
        plan = (
            research_benchmarks.plans(assignment)
            .filter(pk=result.get("id"), request_key=f"research:{action.pk}")
            .first()
        )
        if plan:
            binding = {
                "kind": "scores",
                "evaluation": str(plan.pk),
                "data": str(plan.final_cell_id),
                "phase": plan.config.get("purpose"),
                "protocol": context_graph.fingerprint(
                    {
                        key: plan.config.get(key)
                        for key in (
                            "generation",
                            "calibration_method",
                            "temperatures",
                            "bootstrap_samples",
                            "seed",
                            "logarithm_floor",
                        )
                    }
                ),
            }
            return {
                "state": plan.state,
                "outputs": {
                    "scores": {
                        **binding,
                        "report": plan.results,
                        "reports": research_benchmarks.score_reports(plan, binding),
                        "fingerprint": context_graph.fingerprint(
                            {"config": plan.config, "results": plan.results}
                        ),
                    }
                }
                if plan.state == "completed"
                else {},
            }
    if action.tool == "training":
        identifier = action.arguments.get("campaign") or result.get("id")
        campaign = (
            research_evidence.campaigns(
                assignment, observe=action.arguments.get("operation") == "inspect"
            )
            .filter(pk=identifier)
            .select_related("selected_trial__job", "evaluation")
            .first()
            if identifier
            else None
        )
        if campaign:
            if action.arguments.get("operation") == "inspect":
                job_id = action.experiment_inputs.get("model", {}).get("job")
                trial = (
                    campaign.trials.filter(job_id=job_id, job__status="succeeded")
                    .select_related("job")
                    .first()
                )
                checks = (
                    list(
                        trial.job.validation_runs.filter(state="completed", stream="development")
                        .order_by("attempt", "step")
                        .values(
                            "id",
                            "attempt",
                            "step",
                            "metrics",
                            "coverage",
                            "receipt_fingerprint",
                            "policy_fingerprint",
                            "sample_fingerprint",
                        )
                    )
                    if trial
                    else []
                )
                if checks:
                    return {
                        "state": "completed",
                        "outputs": {
                            "scores": {
                                "kind": "scores",
                                "job": str(job_id),
                                "campaign": str(campaign.pk),
                                "checks": json.loads(context_graph.canonical(checks)),
                                "reports": [
                                    {
                                        "kind": "scores",
                                        "data": str(trial.job.validation_cell_id),
                                        "phase": "development",
                                        "job": str(job_id),
                                        "checkpoint": {
                                            "attempt": check["attempt"],
                                            "step": check["step"],
                                        },
                                        **(
                                            {"model": action.experiment_inputs["model"]}
                                            if all(
                                                action.experiment_inputs["model"]
                                                .get("checkpoint", {})
                                                .get(key)
                                                == check[key]
                                                for key in ("attempt", "step")
                                            )
                                            else {}
                                        ),
                                        "protocol": context_graph.fingerprint(
                                            {
                                                "policy": check["policy_fingerprint"],
                                                "sample": check["sample_fingerprint"],
                                            }
                                        )
                                        if check["policy_fingerprint"]
                                        and check["sample_fingerprint"]
                                        else None,
                                        "report": {
                                            **check["metrics"],
                                            "completion": {
                                                "status": "complete"
                                                if (
                                                    check["coverage"].get("expected", 0) > 0
                                                    and check["coverage"].get("scored")
                                                    == check["coverage"]["expected"]
                                                )
                                                else "incomplete"
                                            },
                                        },
                                        "fingerprint": check["receipt_fingerprint"],
                                    }
                                    for check in checks
                                ],
                                "fingerprint": context_graph.fingerprint(
                                    {"receipt": result, "inputs": action.experiment_inputs}
                                ),
                            }
                        },
                    }
                return {"state": "awaiting_output", "outputs": {}}
            if action.arguments.get("operation") == "qualify":
                evaluation_id = result.get("final_qualification", {}).get("id")
                evaluation = (
                    NativeEvaluationPlan.objects.filter(
                        pk=evaluation_id,
                        project=assignment.project,
                        request_key__startswith=f"campaign:{campaign.pk}:final:",
                    ).first()
                    if evaluation_id
                    else None
                )
                if evaluation and evaluation.state == "completed":
                    return {
                        "state": "completed",
                        "outputs": {
                            "scores": {
                                "kind": "scores",
                                "evaluation": str(evaluation.pk),
                                "campaign": str(campaign.pk),
                                "data": str(evaluation.final_cell_id),
                                "phase": "final",
                                "report": evaluation.results,
                                "protocol": context_graph.fingerprint(evaluation.config),
                                "fingerprint": context_graph.fingerprint(
                                    {
                                        "config": evaluation.config,
                                        "final_cell": str(evaluation.final_cell_id),
                                        "results": evaluation.results,
                                    }
                                ),
                            }
                        },
                    }
                return {"state": evaluation.state if evaluation else "queued", "outputs": {}}
            selected_trial = (
                result["campaign"].get("selected_trial")
                if action.arguments.get("operation") == "select"
                else None
            )
            if action.arguments.get("operation") == "select" and str(
                action.arguments.get("arguments", {}).get("trial")
            ) == str(selected_trial):
                trial = campaign.trials.select_related("job").filter(pk=selected_trial).first()
                if trial is None:
                    return {"state": "unverified", "outputs": {}}
                evidence = training_campaigns.selection_evidence(
                    trial, campaign.specification["metric"]
                )
                if evidence["eligible"]:
                    outputs = {
                        "model": {
                            "kind": "model",
                            "campaign": str(campaign.pk),
                            "job": str(trial.job_id),
                            "model": trial.job.base_model,
                            "fingerprint": evidence["checkpoint"]["identity"],
                            "checkpoint": evidence["checkpoint"],
                        }
                    }
                    return {"state": "completed", "outputs": outputs}
            return {
                "state": campaign.state
                if campaign.state not in {"selected", "completed"}
                else "awaiting_output",
                "outputs": {},
            }
    if action.tool == "serving":
        if action.arguments.get("operation") in {"infer", "stop"}:
            return experiment_native.observe_serving(action)
        campaign = (
            research_evidence.campaigns(assignment)
            .filter(pk=action.arguments.get("campaign"))
            .first()
        )
        submitted = (
            next(
                (
                    item
                    for item in result
                    if isinstance(item, dict)
                    and (
                        campaign
                        and campaign.selected_trial_id
                        and item.get("job") == str(campaign.selected_trial.job_id)
                        or item.get("deployment") == action.arguments.get("deployment")
                    )
                ),
                None,
            )
            if isinstance(result, list)
            else None
        )
        model = (
            research_serving.deployments(assignment).filter(pk=submitted["deployment"]).first()
            if submitted and submitted.get("deployment")
            else None
        )
        if model:
            lease = model.serving_runtime.get("lease", {})
            if submitted.get("generation") != str(model.deployment_generation) or submitted.get(
                "lease", {}
            ).get("allocation") != lease.get("allocation"):
                return {"state": "superseded", "outputs": {}}
            if model.status == "ready" and not serving_lease.closed(model):
                return {
                    "state": "completed",
                    "outputs": {
                        "deployment": {
                            "kind": "deployment",
                            "deployment": str(model.pk),
                            "job": str(model.finetuning_job_id),
                            "generation": str(model.deployment_generation),
                            "allocation": lease.get("allocation"),
                        }
                    },
                }
            return {
                "state": "expired" if serving_lease.closed(model) else model.status,
                "outputs": {},
            }
    return {"state": "recorded", "outputs": {}}


def arguments(node, inputs):
    operation = node["operation"]
    args = json.loads(json.dumps(operation["arguments"]))
    if operation["tool"] in {"prediction", "score", "component"}:
        if operation["tool"] == "prediction":
            bound = {"candidate": inputs["model"]["asset"], "cell": inputs["data"]["cell"]}
        elif operation["tool"] == "score":
            bound = {
                "prediction_set": inputs["predictions"]["prediction_set"],
                "suite": inputs["suite"]["asset"],
            }
        else:
            bound = {"inputs": inputs}
            if node["kind"] == "component":
                bound["component"] = node["config"]["asset"]
        for key, value in bound.items():
            if key in args and args[key] != value:
                raise InputValidationError(f"{key} must match its connected retained input")
            args[key] = value
        return args
    if operation["tool"] == "workspace":
        prefix = (
            "import json as _experiment_json\n"
            + f"inputs = _experiment_json.loads({context_graph.canonical(inputs)!r})\nparameters = _experiment_json.loads({context_graph.canonical(node['config'])!r})\n"
        )
        args["code"] = prefix + args["code"]
    elif operation["tool"] == "platform":
        for path, source in bound_arguments("platform", args["name"]).items():
            value = inputs
            for part in source.split("."):
                if not isinstance(value, dict) or part not in value:
                    raise InputValidationError(f"Connect a retained input providing {source}")
                value = value[part]
            native = args
            parts = path.split(".")
            for part in parts[:-1]:
                native = native.setdefault(part, {})
            key = parts[-1]
            if key in native and native[key] != value:
                raise InputValidationError(
                    f"Remove {path}; its value is bound by the connected input"
                )
            native[key] = value
    elif operation["tool"] == "training":
        native = args.setdefault("arguments", {})
        if args["operation"] == "create":
            model = inputs["model"]["model"]
            if native.get("allowed_models", [model]) != [model]:
                raise InputValidationError("Native training must use the connected model")
            native["allowed_models"] = [model]
            for port, key in (("data", "train_cell"), ("development", "development_cell")):
                if port not in inputs or "cell" not in inputs[port]:
                    raise InputValidationError(
                        "Native training requires published train and development inputs"
                    )
                if key in native and native[key] != inputs[port]["cell"]:
                    raise InputValidationError("Training data differs from the connected dataset")
                native[key] = inputs[port]["cell"]
            if inputs.get("final"):
                if not inputs["final"].get("sealed"):
                    raise InputValidationError(
                        "Final qualification requires a sealed dataset binding"
                    )
                if native.get("final_cell", inputs["final"]["cell"]) != inputs["final"]["cell"]:
                    raise InputValidationError(
                        "Final data differs from the connected sealed dataset"
                    )
                native["final_cell"] = inputs["final"]["cell"]
        elif args["operation"] in {"qualify", "inspect"}:
            campaign = inputs.get("model", {}).get("campaign")
            if not campaign or args.get("campaign") not in {None, campaign}:
                raise InputValidationError("Qualification must use the connected trained model")
            args["campaign"] = campaign
    elif operation["tool"] == "benchmark":
        cell = inputs.get("data", {}).get("cell")
        if not cell or args.get("cell") not in {None, cell}:
            raise InputValidationError("Benchmark data must match the connected dataset")
        args["cell"] = cell
        model = inputs.get("model", {})
        if model:
            if not args.get("participants"):
                args["baseline"] = "candidate"
            args["participants"] = benchmark_participants(args.get("participants", []), model)
    elif operation["tool"] == "serving":
        port, field = (
            ("deployment", "deployment")
            if args["operation"] in {"infer", "stop"}
            else ("model", "campaign")
        )
        value = inputs.get(port, {}).get(field)
        if not value or args.get(field) not in {None, value}:
            raise InputValidationError(f"Serving requires the connected {field}")
        args[field] = value
    return args


@transaction.atomic
def retain_outputs(action, bindings):
    action = (
        ResearchAction.objects.select_for_update(of=("self",))
        .select_related("agent__assignment", "experiment_revision")
        .get(pk=action.pk)
    )
    result = execution_result(action)
    if action.tool != "workspace":
        raise InputValidationError(
            "Native operations retain their outputs automatically. Inspect or execute the saved node "
            "to observe its current result; outputs is only for authored Python artifacts."
        )
    if (
        action.state != "completed"
        or result.get("state") != "completed"
        or result.get("exit_code") != 0
        or result.get("timed_out")
    ):
        raise InputValidationError(
            "Only a successful authored execution can bind retained artifacts"
        )
    execution = (
        ExperimentNodeExecution.objects.select_related("scope").filter(action=action).first()
    )
    document = execution.scope.document if execution else action.experiment_revision.document
    node = next(n for n in document["nodes"] if n["id"] == action.experiment_node)
    outputs = {}
    for port, identifier in bindings.items():
        kind = resolved(node).outputs.get(port)
        artifact = research.accessible_artifact(action.agent.assignment, identifier)
        accepted = {
            "data": {"data"},
            "model": {"model"},
            "predictions": {"data", "benchmark"},
            "scores": {"evaluation", "benchmark"},
        }
        if kind not in accepted or artifact.kind not in accepted[kind]:
            raise InputValidationError("The retained artifact type does not match the output port")
        if (
            artifact.agent_id != action.agent_id
            or action.started_at is None
            or artifact.created_at < action.started_at
        ):
            raise InputValidationError("Retain the output from this node's execution workspace")
        if artifact.metadata.get("producer_action") != str(action.pk) or artifact.metadata.get(
            "inputs_fingerprint"
        ) != context_graph.fingerprint(action.experiment_inputs):
            raise InputValidationError(
                "Output metadata must bind producer_action and inputs_fingerprint from execute"
            )
        outputs[port] = {
            "kind": kind,
            "artifact": str(artifact.pk),
            "fingerprint": artifact.sha256,
            "path": f"{research_workspace.ROOT}/inputs/artifacts/{artifact.pk}.bin",
            "verification": "retained_bytes",
        }
    if not outputs:
        raise InputValidationError("Bind at least one retained output")
    if action.experiment_outputs and action.experiment_outputs != outputs:
        raise InputValidationError("This execution already retained different outputs")
    action.experiment_outputs = outputs
    action.save(update_fields=["experiment_outputs"])
    return observe(action)


def validate_native_bindings(assignment, tool, args, inputs, *, project=None):
    if tool == "serving" and args.get("operation") in {"infer", "stop"}:
        binding = inputs.get("deployment", {})
        deployed = (
            research_serving.deployments(assignment).filter(pk=args.get("deployment")).first()
        )
        if (
            not deployed
            or binding.get("generation") != str(deployed.deployment_generation)
            or binding.get("allocation")
            != deployed.serving_runtime.get("lease", {}).get("allocation")
        ):
            raise InputValidationError("The connected deployment generation or allocation changed")
    model = inputs.get("model", {})
    if model.get("job") and not research_evidence.verified_model(
        project or assignment.project, model
    ):
        raise InputValidationError(
            "The connected checkpoint no longer matches its verified publication"
        )
    if (
        tool == "training"
        and args.get("operation") == "qualify"
        or tool == "serving"
        and args.get("operation") in {"deploy", "retry"}
    ) and not (
        research_evidence.campaigns(assignment)
        .filter(pk=args.get("campaign"), selected_trial__job_id=model.get("job"))
        .exists()
    ):
        raise InputValidationError(
            "The connected checkpoint must be the campaign's selected candidate"
        )
    if tool == "benchmark" and model:
        model = inputs.get("model", {})
        selected = args.get("participants", [])
        if model.get("job"):
            matches = any(
                str(p.get("job")) == model["job"] and p.get("kind") == "trained" for p in selected
            )
        else:
            matches = any(
                p.get("model") == model.get("model") and p.get("kind") == "foundation"
                for p in selected
            )
        if not matches:
            raise InputValidationError("The benchmark must include the connected model")
    if tool == "training" and args.get("operation") == "qualify" and inputs.get("data"):
        campaign = (
            research_evidence.campaigns(assignment)
            .select_related("final_cell")
            .filter(pk=args.get("campaign"))
            .first()
        )
        data = inputs["data"]
        if (
            campaign is None
            or campaign.final_cell_id is None
            or data.get("cell") != str(campaign.final_cell_id)
            or data.get("fingerprint") != campaign.final_cell.fingerprint
        ):
            raise InputValidationError(
                "Qualification requires the campaign's exact sealed final dataset version"
            )
    if tool == "training" and args.get("operation") == "inspect":
        campaign = (
            research_evidence.campaigns(assignment, observe=True)
            .filter(pk=args.get("campaign"))
            .first()
        )
        trial = (
            campaign.trials.select_related("job")
            .filter(job_id=inputs.get("model", {}).get("job"))
            .first()
            if campaign
            else None
        )
        if trial is None or (
            inputs.get("data") and inputs["data"].get("cell") != str(trial.job.validation_cell_id)
        ):
            raise InputValidationError(
                "Development measurement requires this run's retained trial and its exact development data"
            )
        selected = training_campaigns.selection_evidence(trial, campaign.specification["metric"])
        if (
            not selected["eligible"]
            or inputs["model"].get("fingerprint") != selected["checkpoint"]["identity"]
        ):
            raise InputValidationError(
                "Development measurement requires the connected verified checkpoint"
            )
    if (
        tool == "training"
        and args.get("campaign")
        and args["operation"] not in {"qualify", "inspect"}
    ):
        campaign = assignment.campaigns.filter(pk=args["campaign"]).first()
        if campaign is None:
            raise InputValidationError("Use this run's training campaign")
        bound = campaign.specification["inputs"]
        for port, role in (("data", "train"), ("development", "development")):
            if (
                inputs.get(port, {}).get("cell") != bound[role]["cell"]
                or inputs[port].get("fingerprint") != bound[role]["fingerprint"]
            ):
                raise InputValidationError(
                    "Campaign inputs differ from the connected dataset versions"
                )
        model = inputs["model"]["model"]
        if model not in campaign.specification["allowed_models"]:
            raise InputValidationError("Campaign model differs from the connected model")
        if (
            args["operation"] == "select"
            and not campaign.trials.filter(
                pk=args.get("arguments", {}).get("trial"), job__base_model=model
            ).exists()
        ):
            raise InputValidationError("Selected trial differs from the connected model")
        proposed = args.get("arguments", {}).get("base_model")
        if proposed and proposed != model:
            raise InputValidationError("Trial model differs from the connected model")
    if (
        tool == "serving"
        and args.get("deployment")
        and (
            not research_serving.deployments(assignment)
            .filter(
                pk=args["deployment"],
                finetuning_job_id=(inputs.get("model") or inputs.get("deployment", {})).get("job"),
            )
            .exists()
        )
    ):
        raise InputValidationError("Deployment differs from the connected model")


def has_unconfirmed_work(assignment):
    from overbae.models import ComponentExecution, PredictionAttempt

    return (
        experiment_native.pending(assignment)
        or ComponentExecution.objects.filter(
            action__agent__assignment=assignment, state__in=["queued", "running", "unknown"]
        ).exists()
        or PredictionAttempt.objects.filter(
            row__prediction_set__assignment=assignment, state__in=["queued", "running", "unknown"]
        ).exists()
    )
