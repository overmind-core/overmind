import math

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from modal_shared.training_control import DEVELOPMENT_METRICS
from overbae.core.errors import InputValidationError
from overbae.models import FinetuningJob, TrainingAgentRun, TrainingControl, TrainingExecution
from overbae.services import research_wakes, training_agent, training_execution
from overbae.services.context_graph import fingerprint


def finite(value):
    return type(value) in {int, float} and math.isfinite(value)


def comparable(checks, metric):
    if len(checks) < 2:
        return False
    first = checks[0].payload
    return all(
        check.payload.get("sample_fingerprint") == first.get("sample_fingerprint")
        and check.payload.get("coverage") == first.get("coverage")
        and check.payload.get("configuration_revision") == first.get("configuration_revision")
        and first.get("sample_fingerprint")
        and check.payload.get("coverage", {}).get("complete") is True
        and finite(check.payload.get("metrics", {}).get(metric))
        for check in checks
    )


def development_checks(execution):
    return list(execution.observations.filter(kind="validation").order_by("sequence"))


def findings(execution, checks=None):
    groups = {}
    for check in development_checks(execution) if checks is None else checks:
        identity = fingerprint(
            {
                "sample": check.payload.get("sample_fingerprint"),
                "coverage": check.payload.get("coverage"),
            }
        )
        groups.setdefault(identity, []).append(check)
    return [finding for checks in groups.values() for finding in window_findings(execution, checks)]


def window_findings(execution, observations):
    metrics = {"cross_entropy", "eval_loss"}
    if execution.configuration.get("monitoring", {}).get("selection") == "generation":
        metrics.update({"generation/pass_rate", "generation/accuracy"})
    metrics.update(
        execution.controls.filter(verification__outcome="degraded").values_list(
            "verification__metric", flat=True
        )
    )
    return [
        finding
        for metric in sorted(metrics)
        for finding in metric_findings(execution, observations, metric)
    ]


def metric_findings(execution, observations, metric):
    checks = [check for check in observations if metric in check.payload.get("metrics", {})]
    findings = []
    direction = DEVELOPMENT_METRICS[metric]
    sign = 1 if direction == "minimize" else -1
    floor = 0.05 if metric.startswith("generation/") else 1e-8
    if len(checks) >= 4 and comparable(checks[-4:], metric):
        latest = checks[-1]
        history = [c for c in checks if comparable([c, latest], metric)]
        best = min(history[:-2], key=lambda c: sign * c.payload["metrics"][metric])
        before = best.payload["metrics"][metric]
        threshold = max(abs(before) * 0.05, floor)
        if all(sign * (c.payload["metrics"][metric] - before) > threshold for c in checks[-2:]):
            findings.append(
                {
                    "code": "persistent_development_regression",
                    "metric": metric,
                    "direction": direction,
                    "evidence": [f"event:{c.sequence}" for c in [best, *checks[-2:]]],
                    "interpretation": "Two comparable checks deteriorated beyond the noise allowance; cause is unproven",
                }
            )
    if len(checks) >= 3 and comparable(checks[-2:], metric):
        latest = checks[-1]
        revision = latest.payload.get("configuration_revision")
        transition = (
            execution.controls.filter(state="applied", receipt__payload__revision=revision)
            .order_by("-created_at")
            .first()
        )
        baseline = next(
            (
                c
                for c in reversed(checks[:-2])
                if c.payload.get("configuration_revision")
                == (transition.expected_revision if transition else None)
                and c.payload.get("sample_fingerprint") == latest.payload.get("sample_fingerprint")
                and c.payload.get("coverage") == latest.payload.get("coverage")
                and finite(c.payload.get("metrics", {}).get(metric))
            ),
            None,
        )
        if transition and baseline:
            before = baseline.payload["metrics"][metric]
            if all(
                sign * (c.payload["metrics"][metric] - before) > max(abs(before) * 0.05, floor)
                for c in checks[-2:]
            ):
                findings.append(
                    {
                        "code": "configuration_transition_regression",
                        "metric": metric,
                        "direction": direction,
                        "control": str(transition.pk),
                        "evidence": [f"event:{c.sequence}" for c in [baseline, *checks[-2:]]],
                        "interpretation": "Same-sample regression after an acknowledged configuration change; causal diagnosis requires evidence",
                    }
                )
    for control in execution.controls.filter(
        verification__outcome="degraded", verification__metric=metric
    ):
        if not checks or any(
            int(reference.split(":", 1)[1]) > checks[-1].sequence
            for reference in control.verification.get("evidence", [])
            if reference.startswith("event:")
        ):
            continue
        findings.append(
            {
                "code": "intervention_degraded_development_metric",
                "evidence": control.verification["evidence"],
                "control": str(control.pk),
                "verification": control.verification,
            }
        )
    return findings


@transaction.atomic
def verify_controls(execution):
    execution = TrainingExecution.objects.select_for_update().get(pk=execution.pk)
    for control in TrainingControl.objects.filter(
        execution__job=execution.job,
        verification__state="pending",
    ).select_related("execution"):
        baseline = control.verification
        if control.state in {"rejected", "superseded"}:
            control.verification = {
                **baseline,
                "state": "measured",
                "outcome": "inconclusive",
                "reason": "The requested intervention was not applied",
            }
            control.save(update_fields=["verification"])
            research_wakes.training(execution.job_id)
            continue
        if control.state != "applied":
            continue
        measured_execution = control.execution
        metric = baseline["metric"]
        required = baseline.get("checks_required", 3)
        if baseline.get("recovery_checkpoint"):
            measured_execution = (
                execution.job.executions.filter(
                    recovery_checkpoint_id=baseline["recovery_checkpoint"],
                    generation__gt=control.execution.generation,
                )
                .order_by("generation")
                .first()
            )
            if measured_execution is None:
                if (
                    execution.job.status in {"failed", "cancelled", "succeeded", "deploying"}
                    or control.execution.controls.filter(operation="stop", origin="user").exists()
                ):
                    control.verification = {
                        **baseline,
                        "state": "measured",
                        "outcome": "inconclusive",
                        "reason": "Recovery ended before a successor could be measured",
                    }
                    control.save(update_fields=["verification"])
                    research_wakes.training(execution.job_id)
                continue
            restored_step = max(
                baseline["recovery_step"],
                measured_execution.qualification.get("evidence", {})
                .get("optimizer", {})
                .get("optimizer_steps", baseline["recovery_step"]),
            )
            observations = measured_execution.observations.filter(
                step__gt=restored_step,
                payload__configuration_revision=baseline["recovery_revision"],
            )
        else:
            observations = measured_execution.observations.filter(
                sequence__gt=baseline["after_sequence"],
                payload__configuration_revision=control.receipt["payload"]["revision"],
            )
        checks = list(
            observations.filter(
                kind="validation",
                payload__sample_fingerprint=baseline["sample_fingerprint"],
                payload__coverage=baseline["coverage"],
                payload__metrics__has_key=metric,
            ).order_by("sequence")[:required]
        )
        if len(checks) < required or not comparable(checks, metric):
            if measured_execution.state in {"succeeded", "failed", "stopped"} or (
                measured_execution.revision
                > baseline.get("recovery_revision", control.receipt["payload"]["revision"])
            ):
                control.verification = {
                    **baseline,
                    "state": "measured",
                    "outcome": "inconclusive",
                    "reason": "The execution ended or changed revision before enough comparable checks",
                    "evidence": [f"event:{check.sequence}" for check in checks],
                }
                control.save(update_fields=["verification"])
                research_wakes.training(execution.job_id)
            continue
        if (
            checks[0].payload["sample_fingerprint"] != baseline["sample_fingerprint"]
            or checks[0].payload["coverage"] != baseline["coverage"]
        ):
            continue
        measured = sum(check.payload["metrics"][metric] for check in checks) / len(checks)
        delta = measured - baseline["before"]
        direction = baseline["direction"]
        outcome = (
            "unchanged"
            if abs(delta) <= max(abs(baseline["before"]) * 0.02, 1e-8)
            else "improved"
            if (delta < 0) == (direction == "minimize")
            else "degraded"
        )
        control.verification = {
            **baseline,
            "state": "measured",
            "outcome": outcome,
            "after": measured,
            "delta": delta,
            "evidence": [f"event:{check.sequence}" for check in checks],
            "scope": "same development sample; observed association, not causal benefit or final generalisation",
        }
        incumbent = baseline.get("incumbent")
        if incumbent:
            margin = measured - incumbent["value"]
            control.verification["incumbent_comparison"] = {
                "delta": margin,
                "outcome": "parity"
                if abs(margin) <= max(abs(incumbent["value"]) * 0.02, 1e-8)
                else "better"
                if (margin < 0) == (direction == "minimize")
                else "worse",
            }
        control.verification["causal_benefit"] = "unmeasured"
        control.verification["measured_execution"] = str(measured_execution.pk)
        control.save(update_fields=["verification"])
        research_wakes.training(execution.job_id)


@transaction.atomic
def inspect(execution):
    # Agent admission and cancellation also take the job before its execution.
    FinetuningJob.objects.select_for_update().get(pk=execution.job_id)
    execution = (
        TrainingExecution.objects.select_for_update(of=("self",))
        .select_related("job")
        .get(pk=execution.pk)
    )
    verify_controls(execution)
    checks = development_checks(execution)
    current = findings(execution, checks)
    assessments = execution.monitoring.get("checkpoints", [])
    cursor = assessments[-1]["sequence"] if assessments else 0
    for index, check in enumerate(checks):
        if check.sequence > cursor:
            assessments.append(
                {
                    "sequence": check.sequence,
                    "step": check.step,
                    "observed_at": check.observed_at.isoformat(),
                    "coverage_complete": check.payload.get("coverage", {}).get("complete") is True,
                    "findings": findings(execution, checks[: index + 1]),
                }
            )
    campaign = getattr(execution.job, "trial", None)
    execution.monitoring = {
        **execution.monitoring,
        "owner": {"kind": "campaign", "id": str(campaign.campaign_id)}
        if campaign
        else {"kind": "training", "id": str(execution.job_id)},
        "observed_sequence": execution.observed_sequence,
        "last_checkpoint_sequence": checks[-1].sequence if checks else None,
        "checkpoints": assessments,
        "findings": current,
        "evidence_state": "available" if checks else "unmeasured",
    }
    execution.save(update_fields=["monitoring"])
    if execution.state in {"succeeded", "failed", "stopped"}:
        if campaign:
            execution.monitoring["final_assessment"] = {
                "state": "owned_by_campaign",
                "campaign": str(campaign.campaign_id),
            }
            execution.save(update_fields=["monitoring"])
            return None
        return final_assessment(execution, checks, current)
    if execution.state != "running":
        return None
    now = timezone.now()
    if (
        execution.started_at
        and (now - execution.started_at).total_seconds() >= execution.limits["max_seconds"]
    ):
        training_execution.request_control(
            execution,
            request_key="resource-time-limit",
            expected_revision=execution.revision,
            operation="stop",
            arguments={},
            origin="guard",
            reason="Execution reached its runtime allowance",
        )
        return None
    health = (
        execution.observations.filter(
            kind="health", payload__code__in=["nonfinite_metrics", "runtime_limit"]
        )
        .order_by("-sequence")
        .first()
    )
    if health:
        training_execution.request_control(
            execution,
            request_key=f"guard:{health.sequence}",
            expected_revision=execution.revision,
            operation="stop",
            arguments={},
            origin="guard",
            reason=health.payload["code"],
        )
        return None
    lease = execution.submission.get("allowance", {})
    submitted = execution.submission.get("intent_at")
    if submitted and lease.get("seconds") and not training_execution.optimizer_finished(execution):
        remaining = lease["seconds"] - (now - parse_datetime(submitted)).total_seconds()
        reserve = min(600, max(120, lease["seconds"] * 0.2))
        if (
            remaining <= reserve
            and "finish" in execution.program.manifest["controls"]
            and execution.configuration.get("monitoring", {}).get("selection")
            in {"development_loss", "generation"}
            and execution.observations.filter(
                kind="validation", step__gt=0, payload__coverage__complete=True
            ).exists()
        ):
            if (
                not execution.controls.filter(request_key="finish-before-resource-expiry").exists()
                and not execution.controls.filter(state="requested").exists()
            ):
                training_execution.request_control(
                    execution,
                    request_key="finish-before-resource-expiry",
                    expected_revision=execution.revision,
                    operation="finish",
                    arguments={},
                    origin="guard",
                    reason="Reserve the remaining compute lease for checkpoint reload and artifact publication",
                )
            return None
    if training_execution.optimizer_finished(execution):
        return None
    if getattr(execution.job, "trial", None):
        # Campaign owns scientific decisions; runtime guards above remain independent.
        return None
    applied = (
        execution.controls.filter(origin="agent")
        .exclude(state="rejected")
        .exclude(operation="stop")
        .count()
    )
    remaining_interventions = max(
        0,
        min(
            training_execution.autonomous_control_limit(execution) - applied,
            execution.limits["max_interventions"]
            - execution.controls.exclude(operation="stop").exclude(state="rejected").count(),
        ),
    )
    current = findings(execution)
    checks = development_checks(execution)
    review_limit = max(0, execution.limits["max_reviews"] - 1)
    if TrainingAgentRun.objects.filter(execution=execution).count() >= review_limit:
        execution.monitoring["review_limitation"] = "routine_review_allowance_exhausted"
        execution.save(update_fields=["monitoring"])
        return None
    if not current:
        return None
    if TrainingAgentRun.objects.filter(
        execution=execution, state__in=["queued", "running"]
    ).exists():
        return None
    last = TrainingAgentRun.objects.filter(execution=execution).order_by("-created_at").first()
    cursor = checks[-1].sequence if checks else execution.observed_sequence
    if (
        last
        and last.input.get("evidence", {}).get("trajectory", {}).get("last_sequence", 0) >= cursor
    ):
        return None
    if last:
        previous = last.input.get("evidence", {}).get("trajectory", {}).get("last_sequence", 0)
        if sum(c.sequence > previous for c in checks) < 2:
            return None
    if execution.controls.filter(operation="finish", state="applied").exists():
        return None
    evidence = evidence_packet(execution, current, checks, remaining_interventions, now)
    return training_agent.enqueue(
        execution.job,
        execution=execution,
        reason="review",
        request_key=f"review:{execution.generation}:{fingerprint(current)}",
        evidence=evidence,
    )


def evidence_packet(execution, current, checks, remaining_interventions, now):
    from overbae.services import training_campaigns  # Campaign decisions import this supervisor.

    cursor = checks[-1].sequence if checks else execution.observed_sequence
    identities = {reference for finding in current for reference in finding["evidence"]}
    evidence = {
        f"event:{item.sequence}": {"kind": item.kind, "step": item.step, **item.payload}
        for item in execution.observations.filter(
            sequence__in=[int(reference.split(":")[1]) for reference in identities]
        )
    }
    evidence["findings"] = current
    evidence["current_configuration"] = {
        "revision": execution.revision,
        "values": execution.configuration,
        "applied_controls": list(
            execution.controls.filter(state="applied")
            .order_by("created_at")
            .values("operation", "arguments", "receipt")
        ),
    }
    if execution.generation < 3:
        for checkpoint in execution.job.retained_checkpoints.filter(
            attempt=execution.generation,
            state="available",
            verification__full_state_retained=True,
            verification__retention="immutable",
            step__gt=0,
        ).order_by("-step")[:12]:
            evidence[f"checkpoint:{checkpoint.pk}"] = {
                "step": checkpoint.step,
                "identity": checkpoint.identity,
                "configuration": checkpoint.manifest["receipt"]["configuration"],
                "revision": checkpoint.manifest["receipt"]["revision"],
                "scope": "Exact-state rollback; preserves program, optimizer, scheduler, RNG and cursor",
            }
    evidence["trajectory"] = {
        "last_sequence": cursor,
        "max_steps": execution.configuration.get("max_steps"),
        "checks": [
            {"reference": f"event:{c.sequence}", "step": c.step, **c.payload} for c in checks
        ],
        "remaining_interventions": remaining_interventions,
        "remaining_seconds": max(
            0, execution.limits["max_seconds"] - (now - execution.started_at).total_seconds()
        )
        if execution.started_at
        else None,
    }
    evidence["trajectory"]["controls_pending"] = execution.controls.filter(
        state="requested"
    ).exists()
    evidence["trajectory"]["verification_pending"] = execution.controls.filter(
        state="applied", verification__state="pending"
    ).exists()
    evidence["execution"] = {
        "id": str(execution.pk),
        "generation": execution.generation,
        "state": execution.state,
        "observed_sequence": execution.observed_sequence,
        "completed_at": execution.completed_at.isoformat() if execution.completed_at else None,
        "optimizer_finished": training_execution.optimizer_finished(execution),
        "provider_exit": execution.submission.get("exit_code"),
        "user_stopped": execution.job.status == "cancelled"
        or execution.controls.filter(operation="stop", origin="user").exists(),
    }
    evidence["checkpoint_assessments"] = execution.monitoring.get("checkpoints", [])
    artifact = training_campaigns.published_checkpoint(execution.job)
    evidence["selected_artifact"] = artifact["checkpoint"] if artifact["eligible"] else None
    evidence["controls"] = list(
        execution.controls.order_by("created_at").values(
            "operation",
            "origin",
            "state",
            "arguments",
            "expected_revision",
            "receipt",
            "verification",
        )
    )
    evidence["terminal_events"] = [
        {"sequence": item.sequence, "kind": item.kind, **item.payload}
        for item in execution.observations.filter(kind__in=["state", "health"]).order_by(
            "-sequence"
        )[:12]
    ]
    return evidence


def final_assessment(execution, checks, current):
    from overbae.services import training_campaigns  # Campaign monitoring imports this supervisor.

    if (
        execution.state == "succeeded"
        and execution.job.status not in training_campaigns.TERMINAL_JOBS
    ):
        execution.monitoring["final_assessment"] = {"state": "waiting_for_publication"}
        execution.save(update_fields=["monitoring"])
        return None
    if execution.controls.filter(state="applied", verification__state="pending").exists():
        execution.monitoring["final_assessment"] = {"state": "waiting_for_verification"}
        execution.save(update_fields=["monitoring"])
        return None
    execution.trainingagentrun_set.filter(reason="review", state="queued").update(
        state="cancelled",
        completed_at=timezone.now(),
        error="Execution finished before live review; final assessment owns the outcome",
    )
    if execution.trainingagentrun_set.filter(state="running").exists():
        execution.monitoring["final_assessment"] = {"state": "waiting_for_review"}
        execution.save(update_fields=["monitoring"])
        return None
    episodes = TrainingAgentRun.objects.filter(execution=execution, reason="assessment")
    artifact = training_campaigns.published_checkpoint(execution.job)
    identity = fingerprint(
        [
            execution.state,
            "trained"
            if execution.job.status in training_campaigns.TRAINED
            else execution.job.status,
            artifact,
            [(check.step, check.payload) for check in checks],
            list(execution.controls.order_by("created_at").values("id", "state", "verification")),
        ]
    )
    request_key = f"assessment:{execution.generation}:{identity}"
    episode = episodes.filter(request_key=request_key).first()
    if episode is None:
        try:
            episode = training_agent.enqueue(
                execution.job,
                execution=execution,
                reason="assessment",
                request_key=request_key,
                evidence=evidence_packet(execution, current, checks, 0, timezone.now()),
            )
        except InputValidationError as exc:
            exhausted = execution.trainingagentrun_set.count() >= execution.limits["max_reviews"]
            execution.monitoring["final_assessment"] = {
                "state": "blocked",
                "error": str(exc),
                "reason": "review_allowance_exhausted" if exhausted else "assessment_not_admitted",
                "outcome": "inconclusive",
                "executed": False,
                "selected_artifact": artifact["checkpoint"] if artifact["eligible"] else None,
            }
            execution.save(update_fields=["monitoring"])
            return None
    execution.monitoring["final_assessment"] = {
        "id": str(episode.pk),
        "state": episode.state,
        "error": episode.error,
        "result": episode.result,
        "observed_sequence": execution.observed_sequence,
        "selected_artifact": artifact["checkpoint"] if artifact["eligible"] else None,
    }
    execution.save(update_fields=["monitoring"])
    return episode if episode.state == "queued" else None
