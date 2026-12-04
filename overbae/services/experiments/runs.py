"""Runs: review a plan, start, advance, stop and retry.

A run's state is its rows: each stage attempt is an ``ExperimentStep``. ``advance`` reads
them, starts every stage whose inputs arrived, reads the platform records running stages
wait on, and ends the run when nothing more can move. It holds a short lock, never a
transaction across tool calls, and any worker may advance any run: the beat reconciler
moves runs whose task was lost."""

import logging
from datetime import timedelta
from decimal import Decimal

from asgiref.sync import async_to_sync
from django.core.cache import cache
from django.db import transaction
from django.db.models import Max, Q
from django.utils import timezone

from overbae.core import telemetry
from overbae.core.errors import InputValidationError
from overbae.core.utils import fingerprint
from overbae.models import (
    AssistantInput,
    Capability,
    DeployedModel,
    Experiment,
    ExperimentRun,
    ExperimentStep,
)
from overbae.services import activity
from overbae.services.experiments import describe, failures, records, stages
from overbae.services.experiments import document as flow
from overbae.services.experiments.catalog import FLOWS, KINDS

logger = logging.getLogger(__name__)
State, Step = ExperimentRun.State, ExperimentStep.State
ACTIVE = (State.RUNNING, State.STOPPING)
ENDED = frozenset({Step.COMPLETED, Step.SKIPPED, Step.FAILED, Step.CANCELLED})
DEFAULT_HOURS = 24
MAX_HOURS = 7 * 24
# Longer than one advance: a worker lost mid-advance frees the run within this.
LOCK_SECONDS = 600
# Runs the agent may start, unattended, since a person last sent a message or started one.
AGENT_RUNS = 3
FAILED_JOBS = frozenset({"failed", "cancelled", "deleted", "submission_unknown"})
INPUTS = frozenset({"data", "model", "suite"})
CONTROL = frozenset({"condition", "join", "compare"})


def _settings(project, document: dict, parameters: dict) -> dict[str, dict]:
    """Each stage's settings with the run's parameters. A Transform's pipeline family is
    pinned to its newest revision, so its identity names the pipeline it runs."""
    out = {}
    for node in document["nodes"]:
        settings = flow.resolve(node["settings"], parameters)
        if node["kind"] == "transform":
            found = stages.pipeline(project, settings.get("pipeline"))
            if found is not None:
                settings = {**settings, "pipeline": str(found.pk)}
        out[node["id"]] = settings
    return out


def _identities(document: dict, settings: dict[str, dict]) -> dict[str, str]:
    """Each stage's identity: its kind and resolved settings, and those of what it reads."""
    out: dict[str, str] = {}
    for node in flow.order(document["nodes"]):
        inputs = {
            port: [out[flow.binding(ref)[0]] + "." + flow.binding(ref)[1] for ref in refs]
            for port, refs in node["inputs"].items()
        }
        out[node["id"]] = fingerprint([node["kind"], settings[node["id"]], inputs])
    return out


def _downstream(document: dict, starts) -> set[str]:
    found = set(starts)
    for node in flow.order(document["nodes"]):
        if any(source in found for source in flow.upstream(node)):
            found.add(node["id"])
    return found


def plan(
    experiment: Experiment, *, revision=None, parameters=None, reuse_run=None, rerun_from=()
) -> dict:
    """What a run of this revision would do, stage by stage, and the fingerprint a start
    must present to show it ran what was reviewed."""
    saved = records.revision(experiment, revision)
    if saved is None:
        raise InputValidationError("Save the flow before running it.")
    document = saved.document
    blocking = flow.problems(document)
    if blocking:
        listed = "; ".join(
            f"{item['node']}: {item['message']}" if item["node"] else item["message"]
            for item in blocking[:10]
        )
        raise InputValidationError(f"Finish the flow first. {listed}")
    values = flow.run_parameters(document, parameters or {})
    settings = _settings(experiment.project, document, values)
    flow.holdout(document, records.pinned_holdouts(document, settings))
    identities = _identities(document, settings)
    unknown = set(rerun_from) - {node["id"] for node in document["nodes"]}
    if unknown:
        raise InputValidationError(f"There is no stage {sorted(unknown)[0]} to rerun from.")
    forced = _downstream(document, rerun_from)
    earlier = {}
    if reuse_run is not None:
        prior = experiment.runs.filter(pk=reuse_run, parent=None).first()
        if prior is None:
            raise InputValidationError("The run to reuse is not a run of this experiment.")
        for step in prior.steps.filter(state=Step.COMPLETED).order_by("attempt"):
            earlier[step.node] = step
    entries = []
    for node in flow.order(document["nodes"]):
        kind = KINDS[node["kind"]]
        entry = {"node": node["id"], "kind": node["kind"], "title": node["title"]}
        prior = earlier.get(node["id"])
        if node["kind"] in INPUTS:
            entry |= {"action": "reference", "reason": "Reads a project record."}
        elif node["kind"] in CONTROL:
            entry |= {"action": "decide", "reason": "Decided from its inputs."}
        elif prior and node["id"] not in forced and prior.identity == identities[node["id"]]:
            entry |= {
                "action": "reuse",
                "reuse_step": str(prior.pk),
                "reason": f"Unchanged since run {prior.run.number}.",
            }
        else:
            entry |= {
                "action": "execute",
                "tool": kind.tool,
                "reason": "Forced to run again."
                if node["id"] in forced
                else "Changed or not run before."
                if reuse_run
                else "Runs.",
            }
            if node["kind"] in FLOWS:
                entry["flow"] = str(node["settings"].get("experiment") or "")
        entries.append(entry)
    executes = [entry for entry in entries if entry["action"] == "execute"]
    tools: dict[str, int] = {}
    for entry in executes:
        name = entry.get("tool") or ("child runs" if entry["kind"] in FLOWS else "")
        if name:
            tools[name] = tools.get(name, 0) + 1
    return {
        "revision": saved.number,
        "parameters": values,
        "entries": entries,
        "executions": len(executes),
        "reused": sum(entry["action"] == "reuse" for entry in entries),
        "resources": tools,
        "deadline_hours": DEFAULT_HOURS,
        # No estimate is measured for a whole flow: the Console shows it as unavailable.
        "cost": None,
        "fingerprint": fingerprint(
            {"revision": saved.pk, "parameters": values, "entries": entries}
        ),
    }


def _agent_budget(experiment: Experiment) -> None:
    """The agent starts at most AGENT_RUNS runs per person's message or trigger send, and
    none past a trigger's spend cap while no person is in the loop."""
    thread = getattr(experiment, "assistant_thread", None)
    asked = (
        thread.inputs.filter(
            origin__in=[AssistantInput.Origin.USER, AssistantInput.Origin.TRIGGER]
        ).order_by("-created_at")
        if thread
        else AssistantInput.objects.none()
    ).first()
    person = (
        experiment.runs.filter(parent=None, origin__in=["console", "mcp"])
        .order_by("-created_at")
        .values_list("created_at", flat=True)
        .first()
    )
    since = max(filter(None, (asked and asked.created_at, person)), default=None)
    started = experiment.runs.filter(parent=None, origin=ExperimentRun.Origin.ASSISTANT)
    if since is not None:
        started = started.filter(created_at__gt=since)
    if started.count() >= AGENT_RUNS:
        raise InputValidationError(
            f"The agent started {AGENT_RUNS} runs since a person last asked: ask the user "
            "before starting another."
        )
    if asked is not None and asked.origin == AssistantInput.Origin.USER:
        return
    for trigger in experiment.triggers.filter(deleted_at=None, max_spend_credits__isnull=False):
        spent = Decimal(str(describe.spend(experiment, since=trigger.created_at)["spent_credits"]))
        if spent >= trigger.max_spend_credits:
            raise InputValidationError(
                f"The trigger's spend cap of {trigger.max_spend_credits} credits is reached "
                f"({spent:.2f} charged). Ask the user before starting another run."
            )


def start(
    experiment: Experiment,
    user,
    *,
    origin: str,
    revision=None,
    parameters=None,
    plan_fingerprint=None,
    reuse_run=None,
    rerun_from=(),
    request_key="",
    max_hours=None,
) -> ExperimentRun:
    """Start a run. With ``plan_fingerprint``, only if the plan is still the one reviewed.
    The same request key with the same request returns the first run."""
    request = {
        "origin": origin,
        "revision": revision,
        "parameters": parameters or {},
        "plan": plan_fingerprint,
        "reuse_run": str(reuse_run or ""),
        "rerun_from": list(rerun_from),
    }
    prior = _replay(experiment, request_key, request)
    if prior is not None:
        return prior
    reviewed = plan(
        experiment,
        revision=revision,
        parameters=parameters,
        reuse_run=reuse_run,
        rerun_from=rerun_from,
    )
    if plan_fingerprint and plan_fingerprint != reviewed["fingerprint"]:
        raise InputValidationError("The plan changed since it was reviewed. Review the run again.")
    hours = max_hours or DEFAULT_HOURS
    if not 1 <= hours <= MAX_HOURS:
        raise InputValidationError(f"A run lasts 1 to {MAX_HOURS} hours.")
    with transaction.atomic():
        # A delete holds this lock while it stops running runs; a start waiting on it must see it.
        if (
            not Experiment.objects.select_for_update()
            .filter(pk=experiment.pk, deleted_at=None)
            .exists()
        ):
            raise InputValidationError("The experiment was deleted.")
        prior = _replay(experiment, request_key, request)
        if prior is not None:
            return prior
        if origin == ExperimentRun.Origin.ASSISTANT:
            _agent_budget(experiment)
        run = ExperimentRun.objects.create(
            experiment=experiment,
            revision=records.revision(experiment, reviewed["revision"]),
            number=_next_number(experiment),
            parameters=reviewed["parameters"],
            origin=origin,
            plan=reviewed["fingerprint"],
            reuse_run_id=reuse_run,
            rerun_from=list(rerun_from),
            request_key=request_key,
            created_by=user,
            deadline=timezone.now() + timedelta(hours=hours),
            result={"plan": reviewed["entries"]},
        )
        records.log(
            experiment,
            "run_started",
            {"run": run.number, "origin": origin, "revision": reviewed["revision"]},
            run=run,
        )
        activity.experiment_run_started(run, user)
        wake(run)
    return run


def _replay(experiment, request_key: str, request: dict) -> ExperimentRun | None:
    """The run this request key started, when the request matches what that run recorded."""
    if not request_key:
        return None
    prior = experiment.runs.select_related("revision").filter(request_key=request_key).first()
    if prior is None:
        return None
    try:
        values = flow.run_parameters(prior.revision.document, request["parameters"])
    except InputValidationError:
        values = None
    if (
        request["origin"] != prior.origin
        or request["revision"] not in (None, prior.revision.number)
        or values != prior.parameters
        or request["plan"] not in (None, "", prior.plan)
        or request["reuse_run"] != str(prior.reuse_run_id or "")
        or request["rerun_from"] != prior.rerun_from
    ):
        raise InputValidationError("This request key identifies a different run.")
    return prior


def _next_number(experiment) -> int:
    return (experiment.runs.aggregate(last=Max("number"))["last"] or 0) + 1


def wake(run, countdown=None) -> None:
    from overbae.tasks.experiments import advance_run  # lazy: tasks import this module

    run_id = str(run.pk)
    transaction.on_commit(lambda: advance_run.apply_async((run_id,), countdown=countdown))


def stop(run: ExperimentRun) -> ExperimentRun:
    """Stop the run and the work its stages started, at its next advance."""
    if ExperimentRun.objects.filter(pk=run.pk, state=State.RUNNING).update(state=State.STOPPING):
        records.changed(run.experiment_id, "experiment")
        wake(run)
    run.refresh_from_db()
    return run


def retry(run: ExperimentRun, user) -> ExperimentRun:
    """Run the failed and cancelled stages of an ended run again; completed stages keep
    their outputs."""
    if run.state not in (State.UNMET, State.STOPPED) or run.parent_id:
        raise InputValidationError("Only an incomplete or stopped run is retried.")
    with transaction.atomic():
        held = ExperimentRun.objects.select_for_update().get(pk=run.pk)
        if held.state not in (State.UNMET, State.STOPPED):
            raise InputValidationError("The run changed. Load it again.")
        retried = []
        for step in _latest(held).values():
            if step.state in (Step.FAILED, Step.CANCELLED):
                ExperimentStep.objects.create(run=held, node=step.node, attempt=step.attempt + 1)
                retried.append(step.node)
        held.state, held.ended_at = State.RUNNING, None
        held.deadline = max(held.deadline, timezone.now() + timedelta(hours=DEFAULT_HOURS))
        held.result = {key: value for key, value in held.result.items() if key == "plan"}
        held.save(update_fields=["state", "ended_at", "deadline", "result"])
        activity.update_task(held.experiment.project_id, "experiment_run", held.pk, "running")
        records.log(
            held.experiment,
            "run_retried",
            {"run": held.number, "stages": retried, "user": user.pk},
            run=held,
        )
        wake(held)
    held.refresh_from_db()
    return held


def _latest(run) -> dict[str, ExperimentStep]:
    latest: dict[str, ExperimentStep] = {}
    for step in run.steps.order_by("attempt"):
        latest[step.node] = step
    return latest


def advance(run_id) -> None:
    """Move the run as far as it can go now. A second advance of the same run while one
    holds it asks the holder to go round once more, and returns."""
    key, again = f"experiment-run:{run_id}", f"experiment-run:{run_id}:again"
    asked = False
    while True:
        if not cache.add(key, 1, LOCK_SECONDS):
            if asked:
                return
            # The holder reads the flag after it lets go, and goes round once more: a child
            # run that ended, or a stop, during its advance is not left for the reconciler.
            # One more try covers a holder that let go before the flag was set.
            cache.set(again, 1, LOCK_SECONDS)
            asked = True
            continue
        asked = False
        try:
            cache.delete(again)
            _advance(run_id)
        finally:
            cache.delete(key)
        if not cache.get(again):
            return


def _context(run):
    from overbae.services.mcp.context import (  # lazy: MCP stack
        EXPERIMENT,
        MCPContext,
        PlatformCredential,
    )

    project = run.experiment.project
    if not project.memberships.filter(user=run.created_by).exists():
        return None
    return MCPContext(
        user=run.created_by,
        token=PlatformCredential(project.pk),
        project=project,
        client_name=EXPERIMENT,
        experiment=run.experiment,
    )


def _invoker(context, step: ExperimentStep, calls: list):
    from overbae.services.mcp.catalog import CATALOG  # lazy: the catalog loads every tool

    def invoke(name: str, arguments: dict) -> dict:
        definition = CATALOG.get(name).definition
        if not definition.read_only and "request_key" not in arguments:
            # One stage attempt is one request: a retried advance gets the first receipt.
            arguments = {**arguments, "request_key": f"experiment:{step.pk}:{name}"}
        result = async_to_sync(CATALOG.invoke)(name, arguments, context)
        content = result.structuredContent or {}
        if name != "get_job":
            calls.append(
                {
                    "tool": name,
                    "ok": not result.isError,
                    "summary": str(content.get("summary") or _error(content))[:300],
                }
            )
        if result.isError:
            error = content.get("error")
            code = error.get("code") if isinstance(error, dict) else None
            raise stages.StageFailedError(_error(content), failures.tool_error(code))
        return content

    return invoke


def _error(content: dict) -> str:
    error = content.get("error")
    if isinstance(error, dict):
        return str(error.get("message") or error.get("code") or "The call failed.")
    return str(error or "The call failed.")


def _advance(run_id) -> None:
    run = (
        ExperimentRun.objects.select_related("experiment__project", "revision", "created_by")
        .filter(pk=run_id)
        .first()
    )
    if run is None or run.state not in ACTIVE:
        return
    if run.state == State.RUNNING and timezone.now() > run.deadline:
        hours = round((run.deadline - run.created_at).total_seconds() / 3600)
        _halt(run, f"Reached its time limit of {hours} hours.", "timeout")
        return
    if run.state == State.STOPPING:
        _halt(run, "Stopped.", "stopped")
        return
    context = _context(run)
    if context is None:
        _halt(run, "The person who started it left the project.", "admission_denied")
        return
    document = run.revision.document
    nodes = flow.order(document["nodes"])
    settings = _settings(run.experiment.project, document, run.parameters)
    identities = _identities(document, settings)
    while _pass(run, nodes, settings, identities, context):
        pass
    ExperimentRun.objects.filter(pk=run.pk).update(checked_at=timezone.now())
    _settle(run, nodes)


def _pass(run, nodes, settings, identities, context) -> bool:
    """Start or read each stage once. True when something changed."""
    latest = _latest(run)
    status: dict[str, str] = {}
    moved = False
    for node in nodes:
        step = latest.get(node["id"])
        if step is not None and step.state in ENDED:
            status[node["id"]] = step.state
            continue
        if step is not None and step.state == Step.RUNNING:
            moved |= _observe(run, step, node, settings[node["id"]], context)
            status[node["id"]] = step.state
            continue
        gathered = _gather(node, latest, status)
        if gathered in ("waiting", "blocked"):
            status[node["id"]] = gathered
            continue
        step = step or ExperimentStep(run=run, node=node["id"], attempt=_attempt(run, node))
        if gathered == "skipped":
            _save(step, state=Step.SKIPPED, error="Its branch was not taken.")
        elif not _begin(
            run, step, node, gathered, settings[node["id"]], identities[node["id"]], context
        ):
            # A stop was accepted: the advance it woke halts the run.
            return False
        latest[node["id"]] = step
        status[node["id"]] = step.state
        moved = True
    return moved


def _attempt(run, node) -> int:
    last = run.steps.filter(node=node["id"]).aggregate(last=Max("attempt"))["last"]
    return (last or 0) + 1


def _gather(node, latest, status):
    """The values bound to each input port, or why the stage cannot start yet:
    waiting (an upstream stage runs), blocked (one failed) or skipped (a branch not taken)."""
    inputs, skipped_ports = {}, []
    many = {port.name for port in KINDS[node["kind"]].inputs if port.many}
    for port, refs in node["inputs"].items():
        values = []
        for ref in refs:
            source, output = flow.binding(ref)
            state = status.get(source)
            if state in ("waiting", Step.RUNNING, Step.PENDING, None):
                return "waiting"
            if state in ("blocked", Step.FAILED, Step.CANCELLED):
                return "blocked"
            value = latest[source].outputs.get(output) if state == Step.COMPLETED else None
            if value is not None:
                values.append(value)
        if not values:
            skipped_ports.append(port)
            continue
        inputs[port] = values if port in many else values[0]
    if skipped_ports and node["kind"] != "join":
        return "skipped"
    if node["kind"] == "join" and not inputs:
        return "skipped"
    return inputs


def _save(step: ExperimentStep, *, failure=None, action=None, **values) -> None:
    """``failure`` is the class of a stage that did not complete; ``action`` the receipt
    it ended on, when that is not its first."""
    now = timezone.now()
    for key, value in values.items():
        setattr(step, key, value)
    if step.started_at is None:
        step.started_at = now
    if step.state in ENDED:
        step.ended_at = now
        step.report = failures.report(
            step, {"code": failure} if isinstance(failure, str) else failure, action
        )
    step.save()
    records.changed(step.run.experiment_id, "experiment")


def _begin(run, step, node, inputs, settings, identity, context) -> bool:
    """Start the stage. False when the run no longer admits a stage."""
    step.inputs, step.identity = inputs, identity
    reuse = next(
        (
            entry.get("reuse_step")
            for entry in run.result.get("plan", [])
            if entry["node"] == node["id"] and entry["action"] == "reuse"
        ),
        None,
    )
    earlier = (
        ExperimentStep.objects.filter(pk=reuse).first() if reuse and step.attempt == 1 else None
    )
    if earlier is not None:
        _save(step, state=Step.COMPLETED, outputs=earlier.outputs, reused_from=earlier)
        return True
    with transaction.atomic():
        # Holds the row ``stop`` updates: a stop either lands first and nothing starts, or
        # after, and the halt it wakes reads this stage as running.
        held = ExperimentRun.objects.select_for_update().filter(pk=run.pk, state=State.RUNNING)
        if not held.exists():
            return False
        _save(step, state=Step.RUNNING)
    if node["kind"] in FLOWS:
        _start_flow(run, step, node, settings)
    else:
        _dispatch(run, step, node, settings, context)
    return True


def _dispatch(run, step, node, settings, context) -> None:
    """Call the stage's tool. A stage whose worker was lost before it saved its receipts is
    dispatched again: the attempt's request keys return the work it already started."""
    calls: list = []
    stage = stages.Stage(
        project=run.experiment.project,
        step_id=str(step.pk),
        node=node,
        settings=settings,
        inputs=step.inputs,
        invoke=_invoker(context, step, calls),
        label=f"{run.experiment.name} · {node['title']}",
    )
    try:
        outcome = stages.START[node["kind"]](stage)
    except stages.StageFailedError as exc:
        failure = exc.failure or "invalid_configuration"
        _save(step, state=Step.FAILED, error=exc.message, calls=calls, failure=failure)
        _logged(run, step, node)
        return
    except Exception:
        logger.exception("experiment stage %s of run %s failed to start", node["id"], run.pk)
        telemetry.report_failure("Experiment stage failed to start", run_id=run.pk)
        _save(
            step,
            state=Step.FAILED,
            error="The stage failed to start.",
            calls=calls,
            failure="operation_failed",
        )
        _logged(run, step, node)
        return
    if isinstance(outcome, stages.Done):
        _save(step, state=Step.COMPLETED, outputs=outcome.outputs, calls=calls)
    elif not outcome.receipts:
        _save(
            step,
            state=Step.FAILED,
            error="The stage started no platform work.",
            calls=calls,
            failure="output_contract",
        )
    else:
        _save(step, receipts=outcome.receipts, calls=calls)
    _logged(run, step, node)


def _logged(run, step, node) -> None:
    records.log(
        run.experiment,
        f"step_{step.state}",
        {"run": run.number, "node": node["id"], "attempt": step.attempt, "error": step.error},
        run=run,
    )


def _observe(run, step, node, settings, context) -> bool:
    """Read the records a running stage waits on. True when the stage moved."""
    if node["kind"] in FLOWS:
        if not step.children.exists() and not (node["kind"] == "map" and step.calls):
            # Its worker was lost before the first child run was created.
            _start_flow(run, step, node, settings)
            return True
        try:
            return _observe_flow(run, step, node, settings)
        except (stages.StageFailedError, InputValidationError) as exc:
            message = getattr(exc, "message", None) or getattr(exc, "detail", str(exc))
            failure = getattr(exc, "failure", None) or "invalid_configuration"
            _save(step, state=Step.FAILED, error=message, failure=failure)
            _logged(run, step, node)
            return True
    if not step.receipts:
        _dispatch(run, step, node, settings, context)
        return True
    if any(receipt["kind"] == stages.SYSTEM_OUTPUTS for receipt in step.receipts):
        # Your system has not sent its outputs; their import replaces this receipt.
        return False
    calls = list(step.calls)
    invoke = _invoker(context, step, calls)
    jobs = []
    try:
        for receipt in step.receipts:
            job = invoke("get_job", {"kind": receipt["kind"], "id": receipt["id"], "view": "full"})
            jobs.append(job)
    except stages.StageFailedError as exc:
        # The record it waits on could not be read, so its outcome is not known.
        _save(step, state=Step.FAILED, error=exc.message, failure="outcome_unknown")
        _logged(run, step, node)
        return True
    receipts = [
        {**r, "status": job.get("status")} for r, job in zip(step.receipts, jobs, strict=True)
    ]
    failed = next(
        (
            (receipt, job)
            for receipt, job in zip(receipts, jobs, strict=True)
            if job.get("status") in FAILED_JOBS
        ),
        None,
    )
    if failed is not None:
        receipt, job = failed
        reason = job.get("job_error") or f"{job.get('label') or job['kind']} {job['status']}."
        _save(
            step,
            state=Step.FAILED,
            error=str(reason)[:1000],
            receipts=receipts,
            failure=failures.failed_job(job),
            action=receipt,
        )
        _logged(run, step, node)
        return True
    if not all(job.get("status") in stages.SUCCEEDED for job in jobs):
        if receipts != step.receipts:
            _save(step, receipts=receipts)
        return False
    stage = stages.Stage(
        project=run.experiment.project,
        step_id=str(step.pk),
        node=node,
        settings=settings,
        inputs=step.inputs,
        invoke=invoke,
        label=f"{run.experiment.name} · {node['title']}",
    )
    try:
        outcome = stages.FINISH[node["kind"]](stage, jobs)
        _save(step, state=Step.COMPLETED, outputs=outcome.outputs, receipts=receipts, calls=calls)
    except stages.StageFailedError as exc:
        _save(
            step,
            state=Step.FAILED,
            error=exc.message,
            receipts=receipts,
            calls=calls,
            failure=exc.failure or "output_contract",
        )
    _logged(run, step, node)
    return True


# Variants, subflow and iterate run a saved flow as child runs of their step.


def _flow_revision(run, node, settings):
    target = Experiment.objects.filter(
        project=run.experiment.project_id, pk=settings.get("experiment"), deleted_at=None
    ).first()
    if target is None:
        raise stages.StageFailedError("The experiment it runs is not one of this project's.")
    ancestor, running = run, {run.experiment_id}
    while ancestor.parent_id:
        ancestor = ExperimentRun.objects.get(steps=ancestor.parent_id)
        running.add(ancestor.experiment_id)
    if target.pk in running:
        raise stages.StageFailedError("A flow cannot run itself or a flow that runs it.")
    revision = records.revision(target, settings.get("revision"))
    if revision is None:
        raise stages.StageFailedError("The experiment it runs has no saved revision.")
    return target, revision


def _child_parameters(revision, step, extra: dict, carried=None) -> dict:
    """The child flow's parameters: the stage's own, then each bound input passed to a
    parameter of the same name, then what the previous iteration carried."""
    declared = {p["name"]: p for p in revision.document["parameters"]}
    values = {key: value for key, value in extra.items() if key in declared}
    for port, value in {**step.inputs, **(carried or {})}.items():
        value = value[0] if isinstance(value, list) else value
        if port in declared:
            values[port] = value.get("cell", value) if declared[port]["type"] == "data" else value
    return values


def _child(run, step, target, revision, parameters, label) -> ExperimentRun:
    child_plan = plan(target, revision=revision.number, parameters=parameters)
    with transaction.atomic():
        Experiment.objects.select_for_update().filter(pk=target.pk).exists()
        child = ExperimentRun.objects.create(
            experiment=target,
            revision=revision,
            parent=step,
            number=_next_number(target),
            parameters=child_plan["parameters"],
            origin=ExperimentRun.Origin.STAGE,
            plan=child_plan["fingerprint"],
            created_by=run.created_by,
            deadline=run.deadline,
            result={"plan": child_plan["entries"], "label": label},
        )
        wake(child)
    return child


def _start_flow(run, step, node, settings) -> None:
    try:
        target, revision = _flow_revision(run, node, settings)
        if node["kind"] == "map":
            candidates = settings.get("candidates") or []
            if not 1 <= len(candidates) <= 32:
                raise stages.StageFailedError("Variants runs 1 to 32 candidates.")
            _save(step, calls=[{"candidates": candidates}])
            _fill_variants(run, step, settings, target, revision)
        else:
            parameters = _child_parameters(revision, step, settings.get("parameters") or {})
            _child(run, step, target, revision, parameters, node["title"])
    except (stages.StageFailedError, InputValidationError) as exc:
        message = getattr(exc, "message", None) or getattr(exc, "detail", str(exc))
        failure = getattr(exc, "failure", None) or "invalid_configuration"
        _save(step, state=Step.FAILED, error=message, failure=failure)
    _logged(run, step, node)


def _fill_variants(run, step, settings, target, revision) -> None:
    candidates = step.calls[0]["candidates"]
    started = step.children.count()
    running = step.children.filter(state__in=ACTIVE).count()
    limit = max(1, min(4, settings.get("concurrency") or 2))
    for candidate in candidates[started : started + max(0, limit - running)]:
        name = str(candidate.get("name") or f"Candidate {started + 1}")
        parameters = _child_parameters(revision, step, candidate.get("parameters") or {})
        _child(run, step, target, revision, parameters, name)
        started += 1


def _child_outputs(child: ExperimentRun) -> dict:
    """A child's retained outputs by port type: the first of each type it declared."""
    out: dict = {}
    for item in child.result.get("outputs", []):
        if item.get("value") is not None:
            out.setdefault(item["type"], item["value"])
    return out


def _observe_flow(run, step, node, settings) -> bool:
    children = list(step.children.order_by("number"))
    if any(child.state in ACTIVE for child in children):
        if node["kind"] == "map":
            target, revision = _flow_revision(run, node, settings)
            _fill_variants(run, step, settings, target, revision)
        return False
    if node["kind"] == "map":
        total = len(step.calls[0]["candidates"])
        if len(children) < total:
            target, revision = _flow_revision(run, node, settings)
            _fill_variants(run, step, settings, target, revision)
            return False
        variants, found = [], []
        for child in children:
            outputs = _child_outputs(child)
            label = child.result.get("label")
            variants.append({"name": label, "run": str(child.pk), "state": child.state})
            for candidate in stages.candidates(outputs.get("scores")):
                found.append({**candidate, "label": label})
        complete = all(child.state == State.COMPLETED for child in children)
        scores = {"source": {"kind": "experiment_step", "id": str(step.pk)}, "candidates": found}
        report = {"variants": variants, "complete": complete}
        _save(step, state=Step.COMPLETED, outputs={"scores": scores, "variants": report})
        _logged(run, step, node)
        return True
    last = children[-1]
    if last.state != State.COMPLETED:
        _save(
            step,
            state=Step.FAILED,
            error=f"Its run ended {last.get_state_display().lower()}.",
            failure="stopped" if last.state == State.STOPPED else "child_run_failed",
        )
        _logged(run, step, node)
        return True
    outputs = _child_outputs(last)
    if node["kind"] == "iterate":
        until = settings.get("until") or {}
        met = [stages.holds(c, until) for c in stages.candidates(outputs.get("scores"))]
        limit = settings.get("max_iterations")
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 20:
            limit = 3
        if not (met and all(met)) and len(children) < limit:
            target, revision = _flow_revision(run, node, settings)
            carried = {key: value for key, value in outputs.items() if key in ("data", "model")}
            parameters = _child_parameters(
                revision, step, settings.get("parameters") or {}, carried
            )
            _child(run, step, target, revision, parameters, f"Iteration {len(children) + 1}")
            return False
        outputs = {**outputs, "iterations": len(children), "met": bool(met and all(met))}
    _save(
        step,
        state=Step.COMPLETED,
        outputs={k: v for k, v in outputs.items() if k in ("data", "model", "scores")},
    )
    _logged(run, step, node)
    return True


def _settle(run, nodes) -> None:
    """End the run once no stage runs and none can start."""
    latest = _latest(run)
    if any(step.state in (Step.RUNNING, Step.PENDING) for step in latest.values()):
        return
    if len(latest) == len(nodes) and all(
        step.state in (Step.COMPLETED, Step.SKIPPED) for step in latest.values()
    ):
        _end(run, State.COMPLETED, "", (State.RUNNING,))
        return
    failed = [step.node for step in latest.values() if step.state in (Step.FAILED, Step.CANCELLED)]
    if failed:
        reason = f"Stages that did not finish: {', '.join(failed)}."
        _end(run, State.UNMET, reason, (State.RUNNING,))


def _halt(run, reason: str, failure: str) -> None:
    """Stop the work each running stage started, then end the run."""
    context = _context(run)
    for step in _latest(run).values():
        if step.state not in (Step.RUNNING, Step.PENDING):
            continue
        notes = []
        for child in step.children.filter(state__in=ACTIVE):
            stop(child)
        for receipt in step.receipts:
            if context is None:
                notes.append(f"{receipt['kind']} {receipt['id']} was not stopped.")
                continue
            cancel = stages.CANCEL.get(receipt["kind"])
            if cancel is None:
                notes.append(f"{receipt['kind']} {receipt['id']} cannot be stopped and continues.")
                continue
            tool, argument = cancel
            try:
                _invoker(context, step, list(step.calls))(tool, {argument: receipt["id"]})
            except stages.StageFailedError as exc:
                notes.append(f"Stopping {receipt['kind']} {receipt['id']} failed: {exc.message}")
        _save(step, state=Step.CANCELLED, error=" ".join([reason, *notes]), failure=failure)
    _end(run, State.STOPPED, reason, ACTIVE)


def _end(run, state: str, reason: str, current) -> None:
    """End the run if it is still in one of the ``current`` states: normal settlement
    loses to a stop accepted meanwhile."""
    latest = _latest(run)
    document = run.revision.document
    types = {
        (node["id"], port.name): port.type
        for node in document["nodes"]
        for port in KINDS[node["kind"]].outputs
    }
    outputs = [
        {
            **item,
            "type": types[(item["node"], item["port"])],
            "value": latest[item["node"]].outputs.get(item["port"])
            if item["node"] in latest
            else None,
        }
        for item in document["outputs"]
    ]
    ended_at, result = timezone.now(), {**run.result, "outputs": outputs, "reason": reason}
    if not ExperimentRun.objects.filter(pk=run.pk, state__in=current).update(
        state=state, ended_at=ended_at, result=result
    ):
        return
    # The transition written, not a reload: a retry may already have reopened the run.
    run.state, run.ended_at, run.result = state, ended_at, result
    records.log(
        run.experiment, "run_ended", {"run": run.number, "state": state, "reason": reason}, run=run
    )
    if run.origin == ExperimentRun.Origin.ASSISTANT:
        _stop_deployments(run)
    if not run.parent_id:
        activity.update_task(
            run.experiment.project_id,
            "experiment_run",
            run.pk,
            {State.COMPLETED: "completed", State.UNMET: "failed"}.get(state, "cancelled"),
        )
    if run.parent_id:
        wake(run.parent.run)
        return
    from overbae.services.experiments import operator  # lazy: the assistant imports runs

    operator.run_ended(run)


def _stop_deployments(run) -> None:
    """A deployment the agent's run brought up served its evaluation: it stops with the run,
    child runs included. One that served before the run, or that a capability now uses or
    rolls back to, stays."""
    from overbae.services.inference_client import get_inference_client  # lazy: network client

    receipts = ExperimentStep.objects.filter(run__in=records.run_tree([run.pk])).values_list(
        "receipts", flat=True
    )
    named = [r["id"] for found in receipts for r in found if r.get("kind") == "deployment"]
    used = Capability.objects.filter(
        Q(active_model__in=named) | Q(previous_active_model__in=named)
    ).values_list("active_model", "previous_active_model")
    kept = {pk for pair in used for pk in pair if pk}
    started = DeployedModel.objects.filter(pk__in=named).filter(
        Q(created_at__gte=run.created_at) | Q(deployed_at__gte=run.created_at)
    )
    for deployed in started.exclude(pk__in=kept):
        try:
            get_inference_client().delete_model(deployed.model_id)
        except Exception:
            logger.exception("deployment %s of run %s did not stop", deployed.pk, run.pk)


def due() -> list[str]:
    """Runs a lost task left moving: the reconciler advances each."""
    stale = timezone.now() - timedelta(seconds=30)
    return [
        str(pk)
        for pk in ExperimentRun.objects.filter(state__in=ACTIVE)
        .exclude(checked_at__gt=stale)
        .values_list("pk", flat=True)
    ]
