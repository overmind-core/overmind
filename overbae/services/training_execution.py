import ast
import json
import math
from pathlib import PurePosixPath

from django.db import models, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from modal_shared import training_control
from overbae.core.errors import InputValidationError
from overbae.models import (
    FinetuningJob,
    TrainingCheckpoint,
    TrainingControl,
    TrainingExecution,
    TrainingObservation,
    TrainingProgram,
    TrainingTrial,
)
from overbae.services import research_wakes
from overbae.services.context_graph import fingerprint


def key(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 128:
        raise InputValidationError("Supply a nonblank request key of at most 128 characters")
    return value


def verification_window(execution, step):
    total = execution.configuration.get("max_steps")
    policy = execution.configuration.get("monitoring", {})
    interval = policy.get("interval_steps")
    if type(total) is int and total > 0 and policy.get("mode", "adaptive") == "adaptive":
        maximum = policy.get("max_checks", 20)
        interval = max(1, total // min(6, maximum))
        remaining_checks = max(
            0,
            maximum
            - execution.observations.filter(kind="validation")
            .order_by()
            .values("step")
            .distinct()
            .count(),
        )
        return min(3, remaining_checks, max(0, (total - step - 1) // interval))
    if type(total) is int and total > 0 and type(interval) is int and interval > 0:
        return min(3, max(0, (total - step) // interval))
    return 3


def verification_observations(execution):
    latest = {}
    for observation in execution.observations.filter(kind="validation").order_by("-sequence"):
        for metric in observation.payload.get("metrics", {}):
            if metric in training_control.DEVELOPMENT_METRICS:
                latest.setdefault(metric, observation)
    return {
        metric: observation
        for metric, observation in latest.items()
        if observation.payload.get("coverage", {}).get("complete") is True
        and observation.payload.get("configuration_revision") == execution.revision
        and observation.payload.get("sample_fingerprint")
        and type(observation.payload["metrics"][metric]) in {int, float}
        and math.isfinite(observation.payload["metrics"][metric])
    }


def intervention_verification(
    execution, *, revision, metric, expected_effect, reviewed_sequence=None
):
    metric = metric.removeprefix("/") if isinstance(metric, str) else metric
    direction = training_control.DEVELOPMENT_METRICS.get(metric)
    baseline = (
        execution.observations.filter(kind="validation", payload__metrics__has_key=metric)
        .order_by("-sequence")
        .first()
    )
    if (
        not direction
        or not baseline
        or baseline.payload.get("coverage", {}).get("complete") is not True
        or baseline.payload.get("configuration_revision") != revision
        or not baseline.payload.get("sample_fingerprint")
    ):
        raise InputValidationError("An intervention requires a comparable development measurement")
    value = baseline.payload.get("metrics", {}).get(metric)
    if type(value) not in {float, int} or not math.isfinite(value):
        raise InputValidationError("The intervention verification metric has not been measured")
    latest_step = execution.observations.filter(kind="metrics").order_by("-sequence").first()
    checks_required = verification_window(
        execution, max(baseline.step, latest_step.step if latest_step else baseline.step)
    )
    if checks_required < 2 or not expected_effect.strip():
        raise InputValidationError(
            "An intervention needs an expected effect and two remaining development checks"
        )
    history = [
        item
        for item in execution.observations.filter(kind="validation")
        if item.payload.get("sample_fingerprint") == baseline.payload["sample_fingerprint"]
        and item.payload.get("coverage") == baseline.payload["coverage"]
        and type(item.payload.get("metrics", {}).get(metric)) in {float, int}
        and math.isfinite(item.payload["metrics"][metric])
    ]
    choose = min if direction == "minimize" else max
    incumbent = choose(history, key=lambda item: item.payload["metrics"][metric])
    if reviewed_sequence is not None:
        reviewed = (
            execution.observations.filter(
                kind="validation", sequence__lte=reviewed_sequence, payload__metrics__has_key=metric
            )
            .order_by("-sequence")
            .first()
        )
        if (
            not reviewed
            or reviewed.payload.get("sample_fingerprint") != baseline.payload["sample_fingerprint"]
            or reviewed.payload.get("coverage") != baseline.payload["coverage"]
            or reviewed.payload.get("configuration_revision") != revision
        ):
            raise InputValidationError("Development evidence changed; review it before intervening")
        reviewed_incumbent = choose(
            (item for item in history if item.sequence <= reviewed_sequence),
            key=lambda item: item.payload["metrics"][metric],
        )
        for check in execution.observations.filter(
            kind="validation",
            sequence__gt=reviewed_sequence,
        ).filter(
            models.Q(payload__metrics__has_key=metric)
            | models.Q(payload__sample_fingerprint=reviewed.payload["sample_fingerprint"])
        ):
            observed_value = check.payload.get("metrics", {}).get(metric)
            if (
                check.payload.get("sample_fingerprint") != reviewed.payload["sample_fingerprint"]
                or check.payload.get("coverage") != reviewed.payload["coverage"]
                or check.payload.get("configuration_revision") != revision
                or type(observed_value) not in {float, int}
                or not math.isfinite(observed_value)
            ):
                raise InputValidationError(
                    "Development evidence changed; review it before intervening"
                )
            previous = reviewed_incumbent.payload["metrics"][metric]
            if (
                observed_value <= previous
                if direction == "minimize"
                else observed_value >= previous
            ):
                raise InputValidationError(
                    "Development recovered to its incumbent; review it before intervening"
                )
    return {
        "state": "pending",
        "metric": metric,
        "direction": direction,
        "before": value,
        "sample_fingerprint": baseline.payload["sample_fingerprint"],
        "coverage": baseline.payload["coverage"],
        "after_sequence": baseline.sequence,
        **({"reviewed_sequence": reviewed_sequence} if reviewed_sequence is not None else {}),
        "checks_required": checks_required,
        "expected_effect": expected_effect,
        "incumbent": {
            "value": incumbent.payload["metrics"][metric],
            "sequence": incumbent.sequence,
            "step": incumbent.step,
        },
        "scope": "observed development change; causal benefit requires a matched control",
    }


def autonomous_control_limit(execution):
    if getattr(execution.job, "trial", None):
        return execution.limits["max_interventions"]
    return min(2, execution.limits["max_interventions"])


def validate_program(*, files, manifest):
    if not isinstance(files, dict) or not 1 <= len(files) <= 64:
        raise InputValidationError("A training program requires 1–64 source files")
    manifest = (
        {**manifest, "parameters": manifest.get("parameters", {})}
        if isinstance(manifest, dict)
        else manifest
    )
    if not isinstance(manifest, dict) or set(manifest) != {
        "entrypoint",
        "runtime",
        "objective",
        "controls",
        "parameters",
    }:
        raise InputValidationError(
            "Declare the program entrypoint, runtime, objective and supported controls"
        )
    if manifest["entrypoint"] not in files or not manifest["entrypoint"].endswith(".py"):
        raise InputValidationError("Program entrypoint must name a retained Python file")
    if not isinstance(manifest["controls"], list) or (
        set(manifest["controls"]) - training_control.OPERATIONS
        or "stop" not in manifest["controls"]
    ):
        raise InputValidationError(
            "Program controls must include stop and only supported operations"
        )
    if (
        not isinstance(manifest["runtime"], dict)
        or not manifest["runtime"].get("release")
        or not isinstance(manifest["objective"], str)
        or not manifest["objective"].strip()
    ):
        raise InputValidationError("Program execution contract is incomplete")
    size = 0
    for name, source in files.items():
        path = PurePosixPath(name)
        if path.is_absolute() or ".." in path.parts or str(path) != name or "\\" in name:
            raise InputValidationError("Program files must have canonical relative paths")
        if not isinstance(source, str) or "\x00" in source:
            raise InputValidationError("Program files must contain text")
        size += len(source.encode())
        if size > 2 * 1024 * 1024:
            raise InputValidationError("The program exceeds the 2 MiB source limit")
        if name.endswith(".py"):
            try:
                ast.parse(source, filename=name)
            except SyntaxError as exc:
                raise InputValidationError(
                    f"Invalid Python in {name} at line {exc.lineno}"
                ) from exc
    return manifest


def engine_program(runtime, objective):
    return {
        "files": {"train.py": "from training_runtime.engine import train\n\ntrain()\n"},
        "manifest": {
            "entrypoint": "train.py",
            "runtime": runtime,
            "objective": objective,
            "controls": [
                "stop",
                "finish",
                "checkpoint",
                "evaluate",
                "set_learning_rate",
                "set_clip_norm",
            ],
            "parameters": {},
        },
    }


def retain_program(project, *, context, files, manifest):
    if context.project_id != project.pk or context.purpose != "training":
        raise InputValidationError("A Training program requires this project's training context")
    manifest = validate_program(files=files, manifest=manifest)
    digest = fingerprint({"context": context.fingerprint, "files": files, "manifest": manifest})
    program, _ = TrainingProgram.objects.get_or_create(
        project=project,
        fingerprint=digest,
        defaults={"context": context, "files": files, "manifest": manifest},
    )
    return program


@transaction.atomic
def begin(
    job,
    *,
    program,
    context,
    request_key,
    configuration,
    limits,
    qualification=None,
    recovery_checkpoint=None,
):
    job = FinetuningJob.objects.select_for_update().get(pk=job.pk)
    key(request_key)
    training_control.limits(limits)
    if (
        program.project_id != job.project_id
        or context.project_id != job.project_id
        or context.purpose != "training"
    ):
        raise InputValidationError(
            "Execution references must belong to this project's Training context"
        )
    expected = {
        "program": program.fingerprint,
        "runtime": program.manifest["runtime"]["release"],
        "configuration": fingerprint(configuration),
        "data": job.cell.fingerprint if job.cell_id else None,
    }
    qualification = qualification or {"identity": expected, "state": "pending"}
    request = fingerprint(
        {
            "program": program.fingerprint,
            "context": context.fingerprint,
            "configuration": configuration,
            "limits": limits,
            "qualification": qualification,
            "checkpoint": str(recovery_checkpoint.pk) if recovery_checkpoint else None,
        }
    )
    existing = job.executions.filter(request_key=request_key).first()
    if existing:
        if existing.request_fingerprint != request:
            raise InputValidationError(
                "This execution request key belongs to another configuration"
            )
        return existing
    if job.executions.exclude(state__in=training_control.TERMINAL).exists():
        raise InputValidationError(
            "An execution is still active or awaiting provider reconciliation"
        )
    if job.status == "cancelled":
        raise InputValidationError("A cancelled job cannot start another execution")
    if (
        qualification.get("identity") != expected
        or qualification.get("state") not in {"pending", "passed"}
        or (qualification["state"] == "passed" and not qualification.get("evidence"))
    ):
        raise InputValidationError(
            "Execution requires passing qualification for the exact program, runtime, data and configuration"
        )
    if recovery_checkpoint:
        verification = recovery_checkpoint.verification
        if (
            recovery_checkpoint.job_id != job.pk
            or recovery_checkpoint.state != "available"
            or not verification.get("full_state_retained")
            or verification.get("program") != program.fingerprint
            or verification.get("configuration") != fingerprint(configuration)
            or verification.get("data") != expected["data"]
        ):
            raise InputValidationError(
                "Recovery requires a verified full-state checkpoint for this program and configuration"
            )
    previous = job.executions.order_by("-generation").first()
    return TrainingExecution.objects.create(
        monitoring={"state": "observing"},
        job=job,
        program=program,
        context=context,
        generation=previous.generation + 1 if previous else 1,
        request_key=request_key,
        request_fingerprint=request,
        configuration=configuration,
        limits=limits,
        qualification=qualification,
        recovery_checkpoint=recovery_checkpoint,
        revision=recovery_checkpoint.manifest["receipt"]["revision"] if recovery_checkpoint else 0,
        state="qualified" if qualification["state"] == "passed" else "qualifying",
    )


def reported_total_steps(execution):
    total = (
        execution.observations.filter(
            kind__in=["metrics", "checkpoint"], payload__has_key="total_steps"
        )
        .order_by("-sequence")
        .values_list("payload__total_steps", flat=True)
        .first()
    )
    return total if type(total) is int and total > 0 else None


def optimizer_finished(execution):
    if execution.controls.filter(operation="finish", state="applied").exists():
        return True
    checkpoint = execution.observations.filter(kind="checkpoint").order_by("-sequence").first()
    total = checkpoint.payload.get("total_steps") if checkpoint else None
    if type(total) is not int or total <= 0:
        total = execution.configuration.get("max_steps")
    if type(total) is not int or total <= 0:
        return False
    step = (
        execution.observations.filter(kind__in=["metrics", "validation", "checkpoint"])
        .order_by("-step")
        .values_list("step", flat=True)
        .first()
    )
    return step is not None and step >= total


@transaction.atomic
def request_control(
    execution, *, request_key, expected_revision, operation, arguments, origin, reason
):
    execution = TrainingExecution.objects.select_for_update().get(pk=execution.pk)
    key(request_key)
    if (
        origin not in {"user", "agent", "guard"}
        or not isinstance(reason, str)
        or not reason.strip()
        or len(reason) > 4000
    ):
        raise InputValidationError(
            "A control requires an origin and a reason of at most 4000 characters"
        )
    try:
        training_control.command(operation, arguments, execution.limits)
    except ValueError as exc:
        raise InputValidationError(str(exc)) from exc
    if operation == "stop":
        previous_stop = execution.controls.filter(
            operation="stop", origin=origin, request_key=request_key
        ).first()
        if (
            previous_stop
            and previous_stop.arguments == arguments
            and previous_stop.reason == reason
        ):
            return previous_stop
    digest = fingerprint(
        {
            "operation": operation,
            "arguments": arguments,
            "revision": expected_revision,
            "origin": origin,
            "reason": reason,
        }
    )
    previous = execution.controls.filter(request_key=request_key).first()
    if previous:
        if previous.fingerprint != digest:
            raise InputValidationError("This control request key belongs to a different action")
        return previous
    if execution.state in training_control.TERMINAL:
        raise InputValidationError("This execution has finished")
    if origin == "agent" and optimizer_finished(execution):
        raise InputValidationError("Optimizer steps have finished; the artifact is being finalized")
    if operation != "stop":
        if execution.state != "running" or execution.revision != expected_revision:
            raise InputValidationError("This control is stale or the execution is not running")
        if operation not in execution.program.manifest["controls"]:
            raise InputValidationError("This program does not support that control")
        if execution.controls.filter(operation="finish", state="applied").exists():
            raise InputValidationError("The selected model is being finalized")
        if operation == "finish" and (
            execution.configuration.get("monitoring", {}).get("selection")
            not in {"development_loss", "generation"}
            or not execution.observations.filter(
                kind="validation", payload__coverage__complete=True
            ).exists()
        ):
            raise InputValidationError(
                "Finishing requires measured development checkpoint selection"
            )
        if execution.controls.filter(state="requested").exists():
            raise InputValidationError("Wait for the pending control acknowledgement")
        if (
            origin == "agent"
            and operation in {"set_learning_rate", "set_clip_norm"}
            and TrainingControl.objects.filter(
                execution__job=execution.job, state="applied", verification__state="pending"
            ).exists()
        ):
            raise InputValidationError(
                "Measure the previous intervention before changing parameters again"
            )
        if origin == "agent" and execution.controls.filter(origin="agent").exclude(
            operation="stop"
        ).exclude(state="rejected").count() >= autonomous_control_limit(execution):
            raise InputValidationError("The autonomous correction allowance has been exhausted")
        if execution.controls.exclude(operation="stop").exclude(
            state="rejected"
        ).count() >= execution.limits["max_interventions"] and not (
            origin == "guard" and operation == "finish"
        ):
            raise InputValidationError("The execution intervention allowance has been exhausted")
    else:
        execution.controls.filter(state="requested").update(state="superseded")
        execution.state = "stopping"
        execution.save(update_fields=["state"])
    return TrainingControl.objects.create(
        execution=execution,
        request_key=request_key,
        fingerprint=digest,
        expected_revision=expected_revision,
        operation=operation,
        arguments=arguments,
        origin=origin,
        reason=reason,
    )


@transaction.atomic
def pending_controls(execution):
    from overbae.services import (
        training_campaigns,
        training_submission,  # Submission checks use campaign execution services.
    )

    execution = (
        TrainingExecution.objects.select_for_update(of=("self",))
        .select_related("job")
        .get(pk=execution.pk)
    )
    try:
        training_submission.require_authority(execution.job, family="read", continuation=True)
    except InputValidationError:
        execution.controls.filter(state="requested").exclude(operation="stop").update(
            state="superseded"
        )
        if execution.state not in {*training_control.TERMINAL, "stopping"}:
            request_control(
                execution,
                request_key="authority-revoked",
                expected_revision=execution.revision,
                operation="stop",
                arguments={},
                origin="guard",
                reason="Execution authority is no longer active",
            )
    else:
        scientific = list(
            execution.controls.filter(state="requested", origin="agent").exclude(operation="stop")
        )
        if scientific:
            allowed = set()
            try:
                training_submission.require_authority(execution.job, continuation=True)
                trial = (
                    TrainingTrial.objects.select_related("campaign")
                    .filter(job=execution.job)
                    .first()
                )
                if trial is None:
                    allowed = {control.operation for control in scientific}
                else:
                    policy = training_campaigns.supervision(trial.campaign)
                    if policy["authority"] == "act":
                        allowed = set(policy["controls"])
            except InputValidationError:
                pass
            for control in scientific:
                if control.operation not in allowed:
                    control.state = "superseded"
                    if not control.receipt:
                        control.receipt = {"not_applied": "scientific_authority_unavailable"}
                    control.save(update_fields=["state", "receipt"])
    return [
        {
            "id": str(control.pk),
            "generation": execution.generation,
            "expected_revision": control.expected_revision,
            "operation": control.operation,
            "arguments": control.arguments,
            "fingerprint": control.fingerprint,
        }
        for control in execution.controls.filter(state="requested").order_by("created_at", "id")
    ]


def acknowledge(execution, event):
    payload = event["payload"]
    control = execution.controls.filter(pk=payload.get("id")).first()
    if (
        not control
        or payload.get("fingerprint") != control.fingerprint
        or payload.get("generation") != execution.generation
    ):
        raise InputValidationError("Control acknowledgement does not match this execution")
    # A delivered change can have applied just before stop superseded its request.
    # Retain that receipt so the subsequent stop acknowledges the actual revision.
    if control.state not in {"requested", "superseded"}:
        raise InputValidationError("A control already has a terminal acknowledgement")
    state = payload.get("state")
    if state not in {"applied", "rejected"}:
        raise InputValidationError("Control acknowledgement must be applied or rejected")
    if state == "applied":
        if payload.get("at_optimizer_boundary") is not True or event["step"] is None:
            raise InputValidationError("Controls must acknowledge a completed optimizer boundary")
        if control.operation != "stop" and execution.revision != control.expected_revision:
            raise InputValidationError("Control acknowledgement targets a stale configuration")
        updated = training_control.apply_configuration(
            execution.configuration, control.operation, control.arguments
        )
        if (
            payload.get("configuration") != updated
            or payload.get("revision") != execution.revision + 1
        ):
            raise InputValidationError(
                "Applied controls must report the exact effective configuration and next revision"
            )
        execution.configuration = updated
        execution.revision += 1
        if control.operation == "stop":
            execution.state = "stopping"
    control.state = state
    control.receipt = event
    control.acknowledged_at = timezone.now()
    control.save(update_fields=["state", "receipt", "acknowledged_at"])


def health_state(execution):
    if execution is None:
        return {}
    latest, transition = None, None
    for sequence, payload in (
        execution.observations.filter(kind="health")
        .order_by("-sequence")
        .values_list("sequence", "payload")
        .iterator(chunk_size=100)
    ):
        state = payload if payload.get("code") != "healthy" else {}
        if latest is not None and state != latest:
            return {"sequence": transition, "state": latest}
        latest, transition = state, sequence
    return {"sequence": transition, "state": latest} if latest else {}


@transaction.atomic
def observe(execution, *, generation, events):
    execution = TrainingExecution.objects.select_for_update().get(pk=execution.pk)
    if execution.generation != generation or not isinstance(events, list) or len(events) > 500:
        raise InputValidationError("Supply up to 500 events for the exact execution generation")
    changed = False
    health = health_state(execution)
    for event in events:
        try:
            training_control.observation(event)
            digest = fingerprint(event)
            observed_at = parse_datetime(event["observed_at"])
            if observed_at is None or timezone.is_naive(observed_at):
                raise ValueError("Event observed_at must include its timezone")
            if len(json.dumps(event)) > 256 * 1024:
                raise ValueError("Training event exceeds 256 KiB")
        except (TypeError, ValueError) as exc:
            raise InputValidationError(str(exc)) from exc
        previous = execution.observations.filter(sequence=event["sequence"]).first()
        if previous:
            if previous.fingerprint != digest:
                raise InputValidationError("A retained event cannot change")
            continue
        if event["sequence"] != execution.observed_sequence + 1:
            raise InputValidationError(
                "Training events must be contiguous; replay from the last retained cursor"
            )
        if event["kind"] == "command":
            acknowledge(execution, event)
        elif event["kind"] == "usage":
            cost = event["payload"]["cost_usd"]
            if execution.cost_usd is not None and float(execution.cost_usd) > cost:
                raise InputValidationError("Cumulative measured cost cannot decrease")
            execution.cost_usd = cost
        elif event["kind"] == "checkpoint":
            receipt = event["payload"]
            manifest = receipt.get("manifest", {})
            path = PurePosixPath(receipt.get("path", ""))
            files = manifest.get("files", {})
            if (
                path.is_absolute()
                or ".." in path.parts
                or str(path) != receipt.get("path")
                or receipt.get("program") != execution.program.fingerprint
                or receipt.get("data") != execution.job.cell.fingerprint
                or receipt.get("configuration") != execution.configuration
                or receipt.get("revision") != execution.revision
                or receipt.get("step") != event["step"]
                or not {"optimizer.pt", "scheduler.pt", "trainer_state.json"}.issubset(files)
                or not any(name.startswith("rng_state") for name in files)
            ):
                raise InputValidationError(
                    "Checkpoint is missing exact full-state recovery identity"
                )
            checkpoint, created = TrainingCheckpoint.objects.get_or_create(
                job=execution.job,
                key=f"native:{execution.generation}:{event['step']}:{fingerprint(manifest)}",
                defaults={
                    "attempt": execution.generation,
                    "step": event["step"],
                    "state": "available",
                    "identity": fingerprint(manifest),
                    "manifest": {"execution": str(execution.pk), "receipt": receipt},
                    "verification": {
                        "full_state_retained": True,
                        "retention": receipt.get("retention", "rolling"),
                        "resume_verified": False,
                        "program": execution.program.fingerprint,
                        "configuration": fingerprint(execution.configuration),
                        "data": receipt["data"],
                    },
                },
            )
            if not created and checkpoint.manifest["receipt"] != receipt:
                raise InputValidationError("A retained checkpoint receipt cannot change")
        elif event["kind"] == "qualification":
            receipt = event["payload"]
            if (
                receipt.get("identity") != execution.qualification["identity"]
                or receipt.get("state") not in {"passed", "failed"}
                or not receipt.get("evidence")
                or execution.qualification["state"] != "pending"
            ):
                raise InputValidationError("Qualification does not match the retained execution")
            if execution.recovery_checkpoint_id and receipt["state"] == "passed":
                restored = receipt["evidence"].get("optimizer", {})
                checkpoint = execution.recovery_checkpoint
                if (
                    restored.get("checkpoint") != checkpoint.manifest["receipt"]["manifest"]
                    or restored.get("optimizer_verified") is not True
                    or restored.get("scheduler_verified") is not True
                    or restored.get("restored_step") != checkpoint.step
                    or restored.get("optimizer_steps", 0) <= checkpoint.step
                ):
                    raise InputValidationError(
                        "Recovery qualification did not restore and advance the retained checkpoint"
                    )
                checkpoint.verification = {
                    **checkpoint.verification,
                    "resume_verified": True,
                    "qualification_execution": str(execution.pk),
                    "receipt": restored,
                }
                checkpoint.save(update_fields=["verification"])
            execution.qualification = receipt
        elif event["kind"] == "state":
            state = event["payload"].get("state")
            if state not in {"running", *training_control.TERMINAL}:
                raise InputValidationError("Unknown observed execution state")
            if execution.state in training_control.TERMINAL and execution.state != state:
                raise InputValidationError("An execution cannot leave its terminal state")
            if state in {"running", "succeeded"} and execution.qualification["state"] != "passed":
                raise InputValidationError("Training cannot start before qualification passes")
            if state == "running" and execution.state == "stopping":
                state = "stopping"
            execution.state = state
            if state == "running" and execution.started_at is None:
                execution.started_at = observed_at
            if state in training_control.TERMINAL:
                execution.completed_at = observed_at
                execution.controls.filter(state="requested").update(state="superseded")
        TrainingObservation.objects.create(
            execution=execution,
            sequence=event["sequence"],
            kind=event["kind"],
            step=event["step"],
            fingerprint=digest,
            payload=event["payload"],
            observed_at=observed_at,
        )
        execution.observed_sequence = event["sequence"]
        changed |= event["kind"] in {"metrics", "checkpoint", "command", "validation", "state"}
    if optimizer_finished(execution):
        obsolete = execution.controls.filter(origin="agent", state="requested")
        stopping = obsolete.filter(operation="stop").exists()
        obsolete.update(
            state="superseded",
            receipt={
                "not_applied": "optimizer_finished",
                "observed_sequence": execution.observed_sequence,
            },
        )
        if (
            stopping
            and execution.state == "stopping"
            and not execution.controls.filter(
                operation="stop", state__in=["requested", "applied"]
            ).exists()
        ):
            execution.state = "running"
    execution.save(
        update_fields=[
            "observed_sequence",
            "revision",
            "configuration",
            "state",
            "cost_usd",
            "started_at",
            "completed_at",
            "qualification",
        ]
    )
    if (
        execution.cost_usd is not None
        and execution.limits["max_cost_usd"] is not None
        and float(execution.cost_usd) >= execution.limits["max_cost_usd"]
        and execution.state not in {*training_control.TERMINAL, "stopping"}
    ):
        request_control(
            execution,
            request_key="resource-cost-limit",
            expected_revision=execution.revision,
            operation="stop",
            arguments={},
            origin="guard",
            reason="Measured execution cost reached its allowance",
        )
        execution.refresh_from_db()
    if changed or health != health_state(execution):
        research_wakes.training(execution.job_id)
        # The task imports the supervisor, whose controls depend on this module.
        from overbae.tasks.training_agent import inspect_execution

        transaction.on_commit(lambda: inspect_execution.delay(str(execution.pk)))
    return execution
