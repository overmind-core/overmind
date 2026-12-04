"""MCP tools for experiments: the same services the Console and the experiment's own agent
call, so an external coding agent can create, edit, run, watch and steer an experiment."""

from __future__ import annotations

from asgiref.sync import sync_to_async
from django.db import transaction

from overbae.core.errors import InputValidationError
from overbae.models import Experiment, ExperimentRun
from overbae.services import billing_ledger, workspaces
from overbae.services.assistant import threads, tools, turn
from overbae.services.datasets import partition_plans
from overbae.services.entity_resolution import resolve_capability
from overbae.services.experiments import catalog, describe, records, runs, triggers
from overbae.services.experiments import document as flow
from overbae.services.mcp.context import ASSISTANT, MCPContext
from overbae.services.mcp.contracts.common import JobReceipt
from overbae.services.mcp.contracts.experiments import (
    ConfigureExperimentTriggerInput,
    ControlExperimentRunInput,
    CreateExperimentInput,
    DeleteExperimentInput,
    ExperimentContract,
    ExperimentOutput,
    ExperimentRunOutput,
    ExperimentTriggerOutput,
    InspectExperimentInput,
    InspectExperimentOutput,
    PlanExperimentRunOutput,
    ReviseExperimentInput,
    ReviseExperimentOutput,
    RunOptions,
    RunPythonInput,
    RunPythonOutput,
    SendExperimentMessageInput,
    SendExperimentMessageOutput,
    StartExperimentRunInput,
)
from overbae.services.mcp.errors import MCPError
from overbae.services.mcp.resources import resource_link


def _experiment(context: MCPContext, experiment_id) -> Experiment:
    found = Experiment.objects.filter(
        project=context.project, pk=experiment_id, deleted_at=None
    ).first()
    if found is None:
        raise MCPError("resource_not_found", "The experiment was not found in this project.")
    return found


def _run(context: MCPContext, run_id) -> ExperimentRun:
    found = (
        ExperimentRun.objects.select_related("experiment", "revision", "created_by")
        .filter(experiment__project=context.project, experiment__deleted_at=None, pk=run_id)
        .first()
    )
    if found is None:
        raise MCPError("resource_not_found", "The experiment run was not found in this project.")
    return found


def _contract(found: Experiment) -> ExperimentContract:
    values = describe.experiment(found)
    return ExperimentContract.model_validate(
        {
            **{key: value for key, value in values.items() if key != "project"},
            "created_at": found.created_at.isoformat(),
            "updated_at": found.updated_at.isoformat(),
        }
    )


def _links(found: Experiment) -> list[dict]:
    return [resource_link("experiments", str(found.pk), found.name[:160] or "Experiment")]


def _origin(context: MCPContext) -> str:
    return ExperimentRun.Origin.ASSISTANT if context.client_name == ASSISTANT else "mcp"


def _refused(exc: InputValidationError):
    if isinstance(exc, records.ProtectedSettingError):
        return MCPError("protected_setting", exc.detail)
    return MCPError("invalid_input", exc.detail)


def _receipt(run: ExperimentRun) -> JobReceipt:
    return JobReceipt(
        kind="experiment_run",
        id=str(run.pk),
        status=describe.job_status(run),
        resource=resource_link("jobs", f"experiment_run/{run.pk}", f"Run {run.number}"),
    )


def _create_sync(payload: CreateExperimentInput, context: MCPContext) -> ExperimentOutput:
    try:
        found = records.create(
            context.project,
            context.user,
            name=payload.name,
            objective=payload.objective,
            request_key=payload.request_key,
            document=payload.flow,
            agent=_origin(context) == ExperimentRun.Origin.ASSISTANT,
        )
        if payload.message.strip():
            with transaction.atomic():
                threads.send(
                    found.assistant_thread,
                    context.user,
                    request_key=f"create:{payload.request_key}",
                    text=payload.message,
                )
                turn.wake(found.assistant_thread)
    except InputValidationError as exc:
        raise _refused(exc) from None
    return ExperimentOutput(
        summary=f"Experiment {found.name[:200]} created.",
        experiment=_contract(found),
        resource_links=_links(found),
    )


def _inspect_sync(payload: InspectExperimentInput, context: MCPContext) -> InspectExperimentOutput:
    found = _experiment(context, payload.experiment)
    revision = records.revision(found, payload.revision)
    if payload.revision is not None and revision is None:
        raise MCPError("resource_not_found", "The experiment has no such revision.")
    document = revision.document if revision else flow.EMPTY
    listed = found.runs.filter(parent=None).select_related("revision").order_by("-number")[:20]
    selected = _run(context, payload.run) if payload.run else None
    if selected is not None and selected.experiment_id != found.pk:
        raise MCPError("invalid_input", "The run belongs to another experiment.")
    return InspectExperimentOutput(
        summary=f"{found.name[:160]}: revision {found.version}, {len(listed)} runs shown.",
        experiment=_contract(found),
        revision=revision.number if revision else 0,
        flow=document,
        problems=flow.problems(document),
        runs=[describe.summary(item) for item in listed],
        run=describe.run(selected) if selected else None,
        triggers=describe.triggers(found),
        notes=found.notes,
        spend=describe.spend(found),
        proposals=records.proposals(found),
        history=records.history(found, limit=20),
        catalog=catalog.describe() if payload.catalog else None,
        resource_links=_links(found),
    )


def _revise_sync(payload: ReviseExperimentInput, context: MCPContext) -> ReviseExperimentOutput:
    found = _experiment(context, payload.experiment)
    try:
        if payload.name is not None:
            found = records.rename(found, payload.name)
        if payload.notes is not None:
            found = records.write_notes(found, payload.notes)
        if payload.restore is not None:
            saved = records.restore(
                found,
                context.user,
                number=payload.restore,
                expected_version=payload.expected_version,
                request_key=payload.request_key,
                agent=_origin(context) == ExperimentRun.Origin.ASSISTANT,
            )
            found.refresh_from_db()
            return ReviseExperimentOutput(
                summary=f"Restored revision {payload.restore} as revision {saved.number}.",
                experiment=_contract(found),
                revision=saved.number,
                problems=flow.problems(saved.document),
                resource_links=_links(found),
            )
        if payload.flow is None and payload.changes is None:
            saved = records.revision(found)
            return ReviseExperimentOutput(
                summary="Saved the name." if payload.notes is None else "Saved the notes.",
                experiment=_contract(found),
                revision=found.version,
                problems=flow.problems(saved.document if saved else flow.EMPTY),
                resource_links=_links(found),
            )
        document = payload.flow
        if payload.changes is not None:
            base = (
                records.revision(found, payload.expected_version)
                if payload.expected_version
                else None
            )
            current = base.document if base else flow.EMPTY
            changes = [change.model_dump(exclude_none=True) for change in payload.changes]
            document = flow.apply(current, changes)
        saved = records.revise(
            found,
            context.user,
            document=document,
            expected_version=payload.expected_version,
            request_key=payload.request_key,
            agent=_origin(context) == ExperimentRun.Origin.ASSISTANT,
            note=payload.note,
        )
    except InputValidationError as exc:
        raise _refused(exc) from None
    found.refresh_from_db()
    return ReviseExperimentOutput(
        summary=f"Saved revision {saved.number}.",
        experiment=_contract(found),
        revision=saved.number,
        problems=flow.problems(saved.document),
        resource_links=_links(found),
    )


def _delete_sync(payload: DeleteExperimentInput, context: MCPContext) -> ExperimentOutput:
    found = _experiment(context, payload.experiment)
    records.delete(found)
    found.refresh_from_db()
    return ExperimentOutput(
        summary=f"Deleted {found.name[:200]}; its running runs were stopped.",
        experiment=_contract(found),
        resource_links=[],
    )


def _plan_sync(payload: RunOptions, context: MCPContext) -> PlanExperimentRunOutput:
    found = _experiment(context, payload.experiment)
    try:
        reviewed = runs.plan(
            found,
            revision=payload.revision,
            parameters=payload.parameters,
            reuse_run=payload.reuse_run,
            rerun_from=payload.rerun_from,
        )
    except InputValidationError as exc:
        raise _refused(exc) from None
    return PlanExperimentRunOutput(
        summary=f"{reviewed['executions']} stages run, {reviewed['reused']} reused.",
        plan=reviewed,
        resource_links=_links(found),
    )


def _run_output(run: ExperimentRun, summary: str) -> ExperimentRunOutput:
    receipt = _receipt(run)
    return ExperimentRunOutput(
        summary=summary,
        run=describe.run(run),
        job=receipt,
        resource_links=[receipt.resource, *_links(run.experiment)],
    )


def _start_sync(payload: StartExperimentRunInput, context: MCPContext) -> ExperimentRunOutput:
    found = _experiment(context, payload.experiment)
    try:
        run = runs.start(
            found,
            context.user,
            origin=_origin(context),
            revision=payload.revision,
            parameters=payload.parameters,
            plan_fingerprint=payload.plan,
            reuse_run=payload.reuse_run,
            rerun_from=payload.rerun_from,
            request_key=payload.request_key,
            max_hours=payload.max_hours,
        )
    except InputValidationError as exc:
        raise _refused(exc) from None
    return _run_output(run, f"Run {run.number} started. Poll get_job(kind=experiment_run).")


def _control_sync(payload: ControlExperimentRunInput, context: MCPContext) -> ExperimentRunOutput:
    run = _run(context, payload.run)
    if payload.action == "stop":
        run = runs.stop(run)
        return _run_output(run, f"Run {run.number} is {run.get_state_display().lower()}.")
    try:
        run = runs.retry(run, context.user)
    except InputValidationError as exc:
        raise _refused(exc) from None
    return _run_output(run, f"Run {run.number} retries its failed stages.")


def _trigger_sync(
    payload: ConfigureExperimentTriggerInput, context: MCPContext
) -> ExperimentTriggerOutput:
    found = _experiment(context, payload.experiment)
    if not payload.enabled:
        existing = found.triggers.filter(pk=payload.trigger, deleted_at=None).first()
        if existing is None:
            raise MCPError("resource_not_found", "The trigger was not found on this experiment.")
        triggers.remove(existing)
        return ExperimentTriggerOutput(
            summary="Trigger ended.",
            triggers=describe.triggers(found),
            resource_links=_links(found),
        )
    capability = None
    if payload.capability:
        capability, error = resolve_capability(context.project, payload.capability)
        if capability is None:
            raise MCPError("capability_not_found", error or "The capability was not found.")
    try:
        triggers.create(
            found,
            context.user,
            kind=payload.kind,
            instruction=payload.instruction,
            hours=payload.hours,
            max_sends=payload.max_sends,
            capability=capability.pk if capability else None,
            threshold=payload.threshold,
            max_spend_credits=payload.max_spend_credits,
        )
    except InputValidationError as exc:
        raise _refused(exc) from None
    return ExperimentTriggerOutput(
        summary="Trigger added.", triggers=describe.triggers(found), resource_links=_links(found)
    )


def _run_python_sync(payload: RunPythonInput, context: MCPContext) -> RunPythonOutput:
    """A coding agent explores the project's data in place: its own kernel in the
    experiment's workspace, offline, with the versions it names copied in read-only."""
    found = _experiment(context, payload.experiment)
    if not billing_ledger.can_spend(context.project.pk):
        raise MCPError("insufficient_credits", "Running code requires available credits.")
    versions = sorted({str(version) for version in payload.versions})
    try:
        run = tools.run_cell(
            context.project.pk,
            records.kernel(found),
            payload.code,
            versions,
            payload.timeout,
            lambda: True,
        )
    except partition_plans.SealedHoldoutError as exc:
        raise MCPError("holdout_sealed", exc.detail) from None
    except InputValidationError as exc:
        raise _refused(exc) from None
    except workspaces.WorkspaceUnavailableError as exc:
        raise MCPError("workspace_unavailable", str(exc)[:300], retryable=True) from None
    return RunPythonOutput(
        summary="The cell ran." if run.ok else "The cell failed.",
        ok=run.ok,
        output=run.output,
        error=run.error or None,
        truncated=run.truncated,
        note=run.restarted or None,
    )


def _send_sync(
    payload: SendExperimentMessageInput, context: MCPContext
) -> SendExperimentMessageOutput:
    found = _experiment(context, payload.experiment)
    if not payload.text.strip() and not payload.answer:
        raise MCPError("invalid_input", "Write a message or answer a question.")
    thread = found.assistant_thread
    try:
        with transaction.atomic():
            message = threads.send(
                thread,
                context.user,
                request_key=payload.request_key,
                text=payload.text,
                interaction=payload.answer,
            )
            turn.wake(thread)
    except InputValidationError as exc:
        raise _refused(exc) from None
    return SendExperimentMessageOutput(
        summary="Message queued for the experiment's agent.",
        message={"id": str(message.pk), "state": message.state, "position": message.position},
        resource_links=_links(found),
    )


def _async_handler(function):
    async def handler(payload, context):
        return await sync_to_async(function, thread_sensitive=True)(payload, context)

    return handler


TOOLS = (
    (
        "create_experiment",
        "Create experiment",
        "Create an experiment: a flow of stages with its own Console agent.",
        CreateExperimentInput,
        ExperimentOutput,
        _create_sync,
        False,
        # A message starts the experiment's agent, as send_experiment_message does.
        "overmind:train",
        "llm",
    ),
    (
        "inspect_experiment",
        "Inspect experiment",
        "Read an experiment's flow, what a run needs, runs and triggers; run adds its stage "
        "attempts; catalog adds stage kinds, ports and settings.",
        InspectExperimentInput,
        InspectExperimentOutput,
        _inspect_sync,
        True,
        "overmind:read",
        "free",
    ),
    (
        "revise_experiment",
        "Revise experiment",
        "Rename the experiment, or save the flow's next revision, whole or as stage edits on "
        "expected_version.",
        ReviseExperimentInput,
        ReviseExperimentOutput,
        _revise_sync,
        False,
        "overmind:data:write",
        "free",
    ),
    (
        "delete_experiment",
        "Delete experiment",
        "Delete an experiment: its running runs stop and its triggers end.",
        DeleteExperimentInput,
        ExperimentOutput,
        _delete_sync,
        False,
        "overmind:data:write",
        "free",
    ),
    (
        "plan_experiment_run",
        "Plan experiment run",
        "Review a run: each stage's action, the tools it calls and the plan fingerprint.",
        RunOptions,
        PlanExperimentRunOutput,
        _plan_sync,
        True,
        "overmind:read",
        "free",
    ),
    (
        "start_experiment_run",
        "Start experiment run",
        "Run a revision; its stages start paid jobs. plan refuses a changed plan. Poll "
        "get_job(kind=experiment_run).",
        StartExperimentRunInput,
        ExperimentRunOutput,
        _start_sync,
        False,
        "overmind:train",
        "gpu",
    ),
    (
        "control_experiment_run",
        "Control experiment run",
        "Stop a run and the work it started, or retry an ended run's failed stages.",
        ControlExperimentRunInput,
        ExperimentRunOutput,
        _control_sync,
        False,
        "overmind:train",
        "gpu",
    ),
    (
        "configure_experiment_trigger",
        "Configure experiment trigger",
        "Send an instruction to the experiment's agent every N hours or when failing traces "
        "reach a threshold; enabled false ends a trigger.",
        ConfigureExperimentTriggerInput,
        ExperimentTriggerOutput,
        _trigger_sync,
        False,
        "overmind:train",
        "free",
    ),
    (
        "run_python",
        "Run Python",
        "Run Python in your own kernel in the experiment's workspace: offline, state kept "
        "between calls, named dataset versions at data/<cell id>.parquet.",
        RunPythonInput,
        RunPythonOutput,
        _run_python_sync,
        False,
        "overmind:data:write",
        "compute",
    ),
    (
        "send_experiment_message",
        "Send experiment message",
        "Message the experiment's Console agent, or answer its question.",
        SendExperimentMessageInput,
        SendExperimentMessageOutput,
        _send_sync,
        False,
        "overmind:train",
        "llm",
    ),
)


def register_experiment_tools(catalog_registry) -> None:
    from overbae.services.mcp.catalog import ToolDefinition

    for name, title, text, inputs, outputs, function, read_only, scope, cost in TOOLS:
        catalog_registry.register(
            ToolDefinition(
                name=name,
                title=title,
                description=text,
                input_model=inputs,
                output_model=outputs,
                read_only=read_only,
                destructive=name == "delete_experiment",
                idempotent=name != "run_python",
                open_world=False,
                required_scopes=frozenset({scope}),
                cost_class=cost,
                async_mode="job"
                if name in ("start_experiment_run", "control_experiment_run")
                else "sync",
            ),
            _async_handler(function),
        )
