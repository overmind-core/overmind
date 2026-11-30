from django.utils import timezone

from modal_shared.training_control import limits
from overbae.core.errors import InputValidationError
from overbae.models import FinetuningJob, TrainingExecution, TrainingProgram
from overbae.services import training_agent, training_execution, training_provider
from overbae.services.context_graph import fingerprint


def author(job):
    trial = getattr(job, "trial", None)
    if trial and trial.proposal.get("program"):
        program = TrainingProgram.objects.select_related("context").get(
            pk=trial.proposal["program"], project_id=job.project_id, context=trial.campaign.context
        )
        if program.manifest["runtime"] != trial.campaign.runtime or program.manifest.get(
            "parameters"
        ):
            raise InputValidationError(
                "The retained program does not match the admitted training recipe"
            )
        return program
    if trial and trial.proposal.get("procedure", "platform") == "platform":
        return training_execution.retain_program(
            job.project,
            context=trial.campaign.context,
            **training_execution.engine_program(
                trial.campaign.runtime, job.hyperparameters.get("objective", "sft")
            ),
        )
    policy = (job.hyperparameters or {}).get("execution_limits")
    try:
        limits(policy)
    except ValueError as exc:
        raise InputValidationError(str(exc)) from exc
    key = "setup:" + fingerprint(
        {"configuration": job.requested_configuration, "preparation": str(job.preparation_id)}
    )
    episode = training_agent.enqueue(job, reason="setup", request_key=key)
    for attempt in range(2):
        if episode.state != "failed":
            break
        if not episode.result.get("rejected_proposal"):
            break
        episode = training_agent.enqueue(
            job,
            reason="setup",
            request_key=f"{key}:repair:{attempt + 1}",
            evidence={
                "invalid_proposal": {
                    "proposal": episode.result["rejected_proposal"],
                    "error": episode.error,
                    "instruction": "Correct the rejected program contract while preserving the requested procedure and frozen inputs.",
                }
            },
        )
    if episode.state == "failed":
        raise InputValidationError(
            "Training program authoring failed; inspect the retained agent episode"
        )
    if episode.state == "cancelled":
        raise InputValidationError("Training program authoring was cancelled")
    if episode.state != "completed":
        # Tasks import this service at module initialization.
        from overbae.tasks.training_agent import run_episode

        run_episode.delay(str(episode.pk))
        return None
    return TrainingProgram.objects.select_related("context").get(
        pk=episode.result["program"], project_id=job.project_id
    )


def submit(job, *, run_id, environment, gpu_type, gpu_count):
    environment = dict(environment)
    for name, target in (
        ("head_width", "DECISION_HEAD_WIDTH"),
        ("head_learning_rate", "DECISION_HEAD_LEARNING_RATE"),
    ):
        if name in job.hyperparameters:
            environment[target] = str(job.hyperparameters[name])
    program = author(job)
    if program is None:
        raise InputValidationError("The retained training program is not ready")
    configuration = {
        **job.hyperparameters,
        **program.manifest["parameters"],
        "learning_rate": float(environment["LEARNING_RATE"]),
        "max_grad_norm": program.manifest["parameters"].get(
            "max_grad_norm", job.hyperparameters.get("max_grad_norm", 1.0)
        ),
    }
    execution = training_execution.begin(
        job,
        program=program,
        context=program.context,
        request_key=f"launch:{program.fingerprint}",
        configuration=configuration,
        limits=job.hyperparameters["execution_limits"],
    )
    staged = training_provider.stage(
        execution,
        run_id=run_id,
        engine_environment=environment,
        gpu_type=gpu_type,
        gpu_count=gpu_count,
    )
    # Submission service imports the runner that delegates here.
    from overbae.services import training_submission

    training_submission.dispatching(job, run_id)
    training_provider.launch(execution, staged)
    return f"training:{execution.pk}"


def execution_for(remote_id):
    return TrainingExecution.objects.select_related("program", "job__cell", "job__project").get(
        pk=remote_id.split(":", 1)[1]
    )


def poll(remote_id):
    # The runner owns the normalized provider snapshot contract.
    from overbae.services.finetuning_runner import PollSnapshot

    execution = execution_for(remote_id)
    if not execution.job.is_terminal and execution.generation > 1 and not execution.submission:
        parent = execution.job.executions.get(generation=execution.generation - 1)
        start_successor(execution, parent)
        execution.refresh_from_db()
    execution = training_provider.poll(execution)
    next_execution, recovering = (
        (None, False) if execution.job.is_terminal else recover_execution(execution)
    )
    if next_execution:
        return poll(f"training:{next_execution.pk}")
    if recovering:
        return PollSnapshot(
            state="running",
            phase="reviewing_recovery",
            stage="reviewing_recovery",
            diagnostics={"execution": str(execution.pk)},
        )
    metrics = list(
        reversed(execution.observations.filter(kind="metrics").order_by("-sequence")[:2000])
    )
    checks = list(
        reversed(execution.observations.filter(kind="validation").order_by("-sequence")[:2000])
    )
    terminal = execution.observations.filter(kind="state").order_by("-sequence").first()
    latest = metrics[-1] if metrics else None
    total_steps = training_execution.reported_total_steps(execution)
    losses = [
        {"step": event.step, "train_loss": event.payload["loss"]}
        for event in metrics
        if event.payload.get("loss") is not None
    ]
    state = (
        (
            "cancelled"
            if execution.controls.filter(operation="stop", origin="user").exists()
            else "failed"
        )
        if execution.state == "stopped"
        else execution.state
        if execution.state in {"succeeded", "failed"}
        else "running"
    )
    artifact = execution.submission.get("published_artifact")
    monitoring = training_provider.monitoring(execution)
    publication_error = ""
    if execution.job.is_terminal:
        training_provider.settle_publication(execution)
        state = execution.job.status
    if state == "succeeded" and not artifact:
        try:
            artifact = (
                training_provider.settle_publication(execution)
                if execution.job.is_terminal
                else training_provider.publish(execution)
            )
        except InputValidationError:
            execution.refresh_from_db(fields=["submission"])
            publication = execution.submission.get("publication", {})
            if publication.get("state") != "failed":
                raise
            publication_error = (
                publication.get("error") or "Artifact publication exceeded its deadline"
            )
            state = "failed"
        else:
            if not artifact:
                state = "running"
    usages = []
    for attempt in execution.job.executions.all():
        measurement = (
            attempt.observations.filter(kind="heartbeat", payload__has_key="compute_usage")
            .order_by("-sequence")
            .first()
        )
        if measurement:
            usages.append(measurement.payload["compute_usage"])
    return PollSnapshot(
        state=state,
        phase="qualifying" if execution.qualification["state"] == "pending" else execution.state,
        stage="publishing_artifact"
        if execution.state == "succeeded" and not artifact
        else execution.state,
        step=latest.step if latest else None,
        trained_steps=latest.step if latest else None,
        total_steps=total_steps if type(total_steps) is int and total_steps > 0 else None,
        train_loss=latest.payload.get("loss") if latest else None,
        eval_loss=checks[-1].payload["metrics"].get("eval_loss") if checks else None,
        loss_series=losses,
        metrics_history=[{"step": event.step, **event.payload} for event in metrics[-2000:]],
        learning_rate_series=[
            {"step": e.step, "value": e.payload["learning_rate"]}
            for e in metrics
            if e.payload.get("learning_rate") is not None
        ],
        grad_norm_series=[
            {"step": e.step, "value": e.payload["grad_norm"]}
            for e in metrics
            if e.payload.get("grad_norm") is not None
        ],
        current_epoch=latest.payload.get("epoch") if latest else None,
        eval_history=[{"step": event.step, **event.payload["metrics"]} for event in checks[-2000:]],
        output_model_name=f"modal/{execution.submission['run_id']}/final" if artifact else "",
        diagnostics={
            "execution": str(execution.pk),
            "qualification": execution.qualification,
            "configuration_revision": execution.revision,
        },
        error=publication_error
        or (
            terminal.payload.get("error")
            or "Training stopped before a qualified artifact was produced"
            if terminal
            else "Training provider exited before completion"
        )
        if state == "failed"
        else "",
        raw={
            "native_artifact": artifact or {},
            "training_execution": str(execution.pk),
            "run_id": execution.submission.get("run_id"),
            "meta": {"compute_usage": usages},
            "monitoring": monitoring,
            "checkpoint_selection": monitoring.get("selected_checkpoint"),
        },
    )


def cancel(remote_id):
    execution = execution_for(remote_id)
    training_provider.request_publication_stop(execution)
    if execution.state in {"failed", "stopped", "succeeded"}:
        return None
    return training_execution.request_control(
        execution,
        request_key="user-stop",
        expected_revision=execution.revision,
        operation="stop",
        arguments={},
        origin="user",
        reason="Stop requested by user",
    )


def recover(job):
    execution = job.executions.select_related("program").order_by("-generation").first()
    if execution is None:
        return False
    execution = training_provider.reconcile(execution)
    if execution.provider_id:
        # Submission service imports this module through the provider runner.
        from overbae.services import training_submission

        training_submission.acknowledge(job, f"training:{execution.pk}")
        type(job).objects.filter(pk=job.pk, status="submission_unknown").update(
            status="running", error_message="", updated_at=timezone.now()
        )
        job.refresh_from_db()
    return True


def recover_execution(execution):
    if execution.state not in {"failed", "stopped"} or not execution.submission.get(
        "exit_confirmed_at"
    ):
        return None, False
    job = execution.job
    if (
        job.status == "cancelled"
        or execution.controls.filter(operation="stop", origin="user").exists()
        or getattr(job, "trial", None) is not None
        and execution.controls.filter(
            operation="stop", origin="agent", verification__recovery_checkpoint__isnull=True
        ).exists()
        or job.agent_runs.filter(
            execution=execution, state="completed", result__action="stop"
        ).exists()
    ):
        return None, False
    next_execution = (
        job.executions.filter(generation__gt=execution.generation).order_by("generation").first()
    )
    if next_execution:
        start_successor(next_execution, execution)
        return next_execution, False
    if execution.generation >= 3:
        return None, False
    rollback = (
        job.agent_runs.filter(execution=execution, state="completed", result__action="rollback")
        .order_by("-created_at")
        .first()
    )
    recovery_control = (
        execution.controls.filter(
            origin="agent",
            operation="stop",
            verification__recovery_checkpoint__isnull=False,
        )
        .order_by("-created_at")
        .first()
    )
    if recovery_control and recovery_control.state != "applied":
        recovery_control.verification = {
            **recovery_control.verification,
            "state": "measured",
            "outcome": "inconclusive",
            "reason": "Recovery stop was not acknowledged; no alternate checkpoint was resumed",
        }
        recovery_control.save(update_fields=["verification"])
        return None, False
    checkpoints = job.retained_checkpoints.filter(
        attempt=execution.generation, state="available", verification__full_state_retained=True
    ).order_by("-step", "-created_at")
    selected_checkpoint = (
        recovery_control.verification["recovery_checkpoint"]
        if recovery_control
        else rollback.result["checkpoint"]
        if rollback
        else None
    )
    checkpoint = (
        checkpoints.filter(pk=selected_checkpoint, verification__retention="immutable").first()
        if selected_checkpoint
        else checkpoints.first()
    )
    if checkpoint is None:
        return (None, False) if selected_checkpoint else repair_execution(execution)
    if checkpoint.step >= checkpoint.manifest["receipt"].get("total_steps", checkpoint.step):
        return None, False
    available = training_provider.remaining_allowance(job)
    if available["max_seconds"] < 60 or (
        available["max_cost_usd"] is not None and available["max_cost_usd"] <= 0
    ):
        if recovery_control:
            recovery_control.verification = {
                **recovery_control.verification,
                "state": "measured",
                "outcome": "inconclusive",
                "reason": "The original trial has insufficient remaining recovery allowance",
            }
            recovery_control.save(update_fields=["verification"])
        return None, False
    if recovery_control:
        successor = training_execution.begin(
            job,
            program=execution.program,
            context=execution.context,
            request_key=f"recovery:{execution.pk}",
            configuration=checkpoint.manifest["receipt"]["configuration"],
            limits=execution.limits,
            recovery_checkpoint=checkpoint,
        )
        start_successor(successor, execution)
        successor.refresh_from_db()
        return successor, False
    terminal = execution.observations.filter(kind="state").order_by("-sequence").first()
    health = execution.observations.filter(kind="health").order_by("-sequence").first()
    episode = rollback or job.agent_runs.filter(request_key=f"recovery:{execution.pk}").first()
    episode = episode or training_agent.enqueue(
        job,
        execution=execution,
        reason="recovery",
        request_key=f"recovery:{execution.pk}",
        evidence={
            f"checkpoint:{checkpoint.pk}": checkpoint.manifest,
            "failure": {
                "state": execution.state,
                "provider_exit": execution.submission["exit_code"],
                "runtime_result": terminal.payload if terminal else None,
                "health": health.payload if health else None,
                "qualification": execution.qualification,
            },
            "remaining_allowance": available,
        },
    )
    if episode.state in {"queued", "running"}:
        return None, True
    if episode.state != "completed" or episode.result.get("action") not in {"resume", "rollback"}:
        return None, False
    successor = training_execution.begin(
        job,
        program=execution.program,
        context=episode.context,
        request_key=f"recovery:{execution.pk}",
        configuration=checkpoint.manifest["receipt"]["configuration"],
        limits=execution.limits,
        recovery_checkpoint=checkpoint,
    )
    start_successor(successor, execution)
    successor.refresh_from_db()
    return successor, False


def start_successor(successor, parent):
    FinetuningJob.objects.filter(pk=successor.job_id).update(
        remote_job_id=f"training:{successor.pk}"
    )
    if successor.submission:
        training_provider.reconcile(successor)
        return
    saved = parent.submission
    environment = dict(saved["engine_environment"])
    for name, value in successor.program.manifest["parameters"].items():
        environment[name.upper()] = str(value)
    staged = training_provider.stage(
        successor,
        run_id=saved["run_id"],
        engine_environment=environment,
        gpu_type=saved["gpu_type"],
        gpu_count=saved["gpu_count"],
    )
    training_provider.launch(successor, staged)


def repair_execution(execution):
    if not training_agent.program_repair_allowed(execution.job):
        return None, False
    if execution.observations.filter(kind="metrics").exists():
        return None, False
    available = training_provider.remaining_allowance(execution.job)
    if available["max_seconds"] < 60 or (
        available["max_cost_usd"] is not None and available["max_cost_usd"] <= 0
    ):
        return None, False
    original = execution.job.executions.select_related("program").earliest("generation").program
    episode = execution.job.agent_runs.filter(request_key=f"repair:{execution.pk}").first()
    episode = episode or training_agent.enqueue(
        execution.job,
        execution=execution,
        reason="repair",
        request_key=f"repair:{execution.pk}",
        evidence={
            "original_program": {"files": original.files, "manifest": original.manifest},
            "failed_program": execution.program.files,
            "qualification_failure": execution.qualification,
            "failure": training_provider.failure_evidence(execution),
            "remaining_allowance": available,
        },
    )
    if episode.state in {"queued", "running"}:
        return None, True
    if episode.state != "completed":
        return None, False
    program = TrainingProgram.objects.get(
        pk=episode.result["program"], project_id=execution.job.project_id
    )
    successor = training_execution.begin(
        execution.job,
        program=program,
        context=episode.context,
        request_key=f"repair:{execution.pk}",
        configuration={**execution.configuration, **program.manifest["parameters"]},
        limits=execution.limits,
    )
    start_successor(successor, execution)
    successor.refresh_from_db()
    return successor, False


def effective_parameters(job):
    program = author(job)
    if program is None:
        raise InputValidationError("Training program authoring has not completed")
    return {**job.hyperparameters, **program.manifest["parameters"]}
