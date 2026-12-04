import math

from django.utils import timezone

from overbae.core.errors import InputValidationError
from overbae.models import TrainingControl, TrainingExecution, TrainingInvestigation
from overbae.services import training_execution, training_provider
from overbae.services.context_graph import fingerprint


def scientific_checks(job, execution):
    identities = set()

    def retain(attempt, step, sample, metrics, coverage, prefix=""):
        for metric, value in metrics.items():
            metric = prefix + metric
            if isinstance(value, dict):
                retain(attempt, step, sample, value, coverage, metric + "/")
            if type(value) in {int, float} and math.isfinite(value):
                identities.add(fingerprint([attempt, step, sample, metric, value, coverage]))

    if execution:
        for check in execution.observations.filter(kind="validation"):
            retain(
                execution.generation,
                check.step,
                check.payload.get("sample_fingerprint"),
                check.payload.get("metrics", {}),
                check.payload.get("coverage", {}),
            )
    for check in job.validation_runs.filter(stream="development", state="completed"):
        expected, scored = check.coverage.get("expected", 0), check.coverage.get("scored", 0)
        retain(
            check.attempt,
            check.step,
            check.sample_fingerprint,
            {key: value for key, value in check.metrics.items() if key != "generation"},
            {
                "expected": expected,
                "evaluated": scored,
                "complete": expected > 0 and scored == expected,
            },
        )
        generation = check.metrics.get("generation")
        if generation:
            expected, scored = generation["expected"], generation["scored"]
            retain(
                check.attempt,
                check.step,
                check.facts.get("generation_sample_fingerprint"),
                {
                    "generation/" + key: value
                    for key, value in generation.items()
                    if type(value) in {int, float} and math.isfinite(value)
                },
                {
                    "expected": expected,
                    "evaluated": scored,
                    "complete": expected > 0 and scored == expected,
                },
            )
    return sorted(identities)


def observation_state(campaign):
    state = []
    for trial in campaign.trials.select_related("job").order_by("created_at"):
        execution = trial.job.executions.order_by("generation").last()
        finalizing = (
            execution
            and trial.job.status not in {"succeeded", "deploying", "failed", "cancelled"}
            and (
                execution.state == "succeeded"
                or execution.state == "running"
                and training_execution.optimizer_finished(execution)
            )
        )
        observed = None
        if execution:
            observations = execution.observations.exclude(
                kind__in=[
                    "metrics",
                    "usage",
                    "heartbeat",
                    "checkpoint",
                    "qualification",
                    "health",
                    "validation",
                ]
            )
            if finalizing:
                observations = observations.exclude(kind="validation").exclude(
                    kind="state", payload__state="succeeded"
                )
            observed = observations.order_by("-sequence").values_list("sequence", flat=True).first()
        remaining = training_provider.remaining_compute_seconds(execution) if execution else None
        lease = execution.submission.get("allowance", {}).get("seconds") if execution else None
        budget_band = (
            (2 if remaining <= lease * 0.2 else 1 if remaining <= lease * 0.5 else 0)
            if remaining is not None and lease and not finalizing
            else None
        )
        state.append(
            {
                "trial": str(trial.pk),
                "status": trial.job.status,
                "execution": str(execution.pk) if execution else None,
                "state": "finalizing" if finalizing else execution.state if execution else None,
                "revision": execution.revision if execution else None,
                "controls": list(
                    TrainingControl.objects.filter(execution__job=trial.job)
                    .exclude(state="requested")
                    .order_by("created_at")
                    .values("id", "state", "verification")
                )
                if execution
                else [],
                "latest_observation_sequence": observed,
                "scientific_checks": [] if finalizing else scientific_checks(trial.job, execution),
                "development_receipts": list(
                    trial.job.validation_runs.filter(
                        stream="development", state__in=["completed", "failed", "interrupted"]
                    )
                    .order_by("pk")
                    .values("id", "state", "receipt_fingerprint", "sample_fingerprint")
                ),
                "health": training_execution.health_state(execution),
                "compute_budget_band": budget_band,
            }
        )
    diagnostics = list(
        campaign.decisions.filter(result__action="diagnose")
        .order_by("revision")
        .values("id", "revision", "state", "result__diagnostic__outcome")
    )
    return {
        "fingerprint": fingerprint(
            [
                [
                    {
                        **item,
                        "development_receipts": [
                            check
                            for check in item["development_receipts"]
                            if check["state"] != "completed"
                        ],
                    }
                    for item in state
                ],
                diagnostics,
            ]
        ),
        "trials": state,
        "diagnostics": diagnostics,
        "identities": {"trials": state, "diagnostics": diagnostics},
    }


def retain(campaign, episode, decision):
    if decision.hypothesis is not None and decision.investigation is not None:
        raise InputValidationError("Start one investigation or continue an existing one")
    if decision.investigation:
        investigation = campaign.investigations.filter(
            pk=decision.investigation, state="open"
        ).first()
        if investigation is None:
            raise InputValidationError("Select an open investigation in this campaign")
        return investigation
    if decision.hypothesis:
        return TrainingInvestigation.objects.create(
            campaign=campaign,
            request_key=f"decision:{episode.revision}",
            hypothesis=decision.hypothesis.model_dump(mode="json"),
            evidence=decision.evidence,
        )
    needs_hypothesis = (
        decision.action == "diagnose"
        or decision.action == "trial"
        and campaign.trials.exists()
        or decision.action == "control"
        and decision.control
        and decision.control.operation in {"set_learning_rate", "set_clip_norm", "rollback"}
    )
    if needs_hypothesis:
        raise InputValidationError(
            "An experiment requires an observation-linked hypothesis and comparison"
        )
    return None


def apply_control(campaign, episode, decision, investigation):
    request = decision.control
    if request is None:
        raise InputValidationError("A control decision requires a concrete control")
    execution = (
        TrainingExecution.objects.select_for_update()
        .filter(pk=request.execution, job__trial__campaign=campaign, state="running")
        .first()
    )
    captured = next(
        (
            item
            for item in episode.input["executions"]
            if item["execution"] == str(request.execution)
        ),
        None,
    )
    if (
        execution is None
        or captured is None
        or captured["configuration_revision"] != request.expected_revision
        or execution.revision != request.expected_revision
    ):
        raise InputValidationError("The control requires the observed execution and revision")
    verification = {}
    if request.checkpoint is not None and request.operation != "rollback":
        raise InputValidationError("Only rollback can select a checkpoint")
    if request.operation in {"set_learning_rate", "set_clip_norm", "rollback"}:
        metric = request.metric.removeprefix("/") if request.metric else None
        captured_checks = [
            check
            for check in captured["development_trajectory"]
            if metric in check["payload"].get("metrics", {})
        ]
        if not captured_checks:
            raise InputValidationError("An intervention requires an observed development check")
        reviewed = captured_checks[-1]
        reference = f"observation:{execution.pk}:{reviewed['sequence']}"
        if reference not in decision.evidence:
            raise InputValidationError(
                "Cite the observed development measurement for this intervention"
            )
        verification = training_execution.intervention_verification(
            execution,
            revision=request.expected_revision,
            metric=request.metric,
            expected_effect=investigation.hypothesis["prediction"],
            reviewed_sequence=reviewed["sequence"],
        )
        verification["reviewed_sequence"] = reviewed["sequence"]
        verification["investigation"] = str(investigation.pk)
        if request.operation == "rollback":
            if execution.controls.filter(state="requested").exists():
                raise InputValidationError("Wait for the pending control acknowledgement")
            checkpoint = execution.job.retained_checkpoints.filter(
                pk=request.checkpoint,
                attempt=execution.generation,
                state="available",
                verification__retention="immutable",
                verification__full_state_retained=True,
                verification__program=execution.program.fingerprint,
            ).first()
            if (
                checkpoint is None
                or f"checkpoint:{checkpoint.pk}" not in decision.evidence
                or execution.generation >= 3
                or request.value is not None
            ):
                raise InputValidationError(
                    "Rollback requires a cited immutable full-state checkpoint"
                )
            if not training_provider.recovery_allowance(execution)["can_start"]:
                raise InputValidationError(
                    "The trial has insufficient remaining recovery allowance"
                )
            verification.update(
                recovery_checkpoint=str(checkpoint.pk),
                recovery_step=checkpoint.step,
                recovery_revision=checkpoint.manifest["receipt"]["revision"],
            )
    elif request.value is not None:
        raise InputValidationError("This control does not take a parameter value")
    control = training_execution.request_control(
        execution,
        request_key=f"campaign:{episode.pk}",
        expected_revision=request.expected_revision,
        operation="stop" if request.operation in {"rollback", "cancel"} else request.operation,
        arguments={"value": request.value}
        if request.operation in {"set_learning_rate", "set_clip_norm"}
        else {},
        origin="agent",
        reason=decision.rationale[:4000],
    )
    if verification:
        control.verification = verification
        control.save(update_fields=["verification"])
    return control


def conclude(campaign, decision):
    conclusion = decision.conclusion
    if conclusion is None:
        raise InputValidationError("Conclude requires an investigation result")
    investigation = (
        campaign.investigations.select_for_update()
        .filter(pk=conclusion.investigation, state="open")
        .first()
    )
    if investigation is None:
        raise InputValidationError("Select an open investigation in this campaign")
    linked = campaign.decisions.filter(result__investigation=str(investigation.pk)).exclude(
        state="running"
    )
    if linked.filter(state="executing").exists():
        raise InputValidationError("The investigation is still collecting diagnostic evidence")
    controls = TrainingControl.objects.filter(
        execution__job__trial__campaign=campaign,
        verification__investigation=str(investigation.pk),
    )
    if controls.filter(verification__state="pending").exists():
        raise InputValidationError("The intervention is still awaiting comparable measurements")
    verification = (
        controls.order_by("-created_at", "-id").values_list("verification", flat=True).first()
    )
    if (
        conclusion.outcome == "supported"
        and verification
        and verification.get("outcome") == "inconclusive"
    ):
        raise InputValidationError(
            "The latest intervention verification is inconclusive; retain an inconclusive conclusion"
        )
    if (
        conclusion.outcome == "supported"
        and investigation.trials.exclude(
            job__status__in={"succeeded", "failed", "cancelled"}
        ).exists()
    ):
        raise InputValidationError("An active trial cannot establish a completed comparison")
    observed = [
        ref
        for ref in decision.evidence
        if ref.startswith(
            ("observation:", "development:", "diagnostic:", "inspection:", "control:")
        )
    ]
    if not observed:
        raise InputValidationError(
            "A conclusion requires measured evidence, not only a campaign or proposal"
        )
    # The model's interpretation remains distinct from independently computed measurements.
    investigation.result = {
        **conclusion.model_dump(mode="json"),
        "evidence": decision.evidence,
        "basis": "agent interpretation of retained evidence",
    }
    investigation.state = "resolved"
    investigation.completed_at = timezone.now()
    investigation.save(update_fields=["result", "state", "completed_at"])
    return investigation
