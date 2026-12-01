"""Runs: review a plan, start, advance, stop and retry.

A run's state is its rows: each stage attempt is an ``ExperimentStep``. ``advance`` reads
them, starts every stage whose inputs arrived, reads the platform records running stages
wait on, and ends the run when nothing more can move. It holds a short lock, never a
transaction across tool calls, and any worker may advance any run: the beat reconciler
moves runs whose task was lost."""

import logging
from datetime import timedelta

from asgiref.sync import async_to_sync
from django.core.cache import cache
from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from overbae.core import telemetry
from overbae.core.errors import InputValidationError
from overbae.core.utils import fingerprint
from overbae.models import AssistantInput, Experiment, ExperimentRun, ExperimentStep
from overbae.services.experiments import document as flow
from overbae.services.experiments import records, stages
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
EXPERIMENT_CLIENT = "overmind experiment"


def _identities(document: dict, parameters: dict) -> dict[str, str]:
    """Each stage's identity: its kind and resolved settings, and those of what it reads."""
    out: dict[str, str] = {}
    for node in flow.order(document["nodes"]):
        inputs = {
            port: [out[flow.binding(ref)[0]] + "." + flow.binding(ref)[1] for ref in refs]
            for port, refs in node["inputs"].items()
        }
        settings = flow.resolve(node["settings"], parameters)
        out[node["id"]] = fingerprint([node["kind"], settings, inputs])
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
    identities = _identities(document, values)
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
    thread = getattr(experiment, "assistant_thread", None)
    since = (
        thread.inputs.filter(origin=AssistantInput.Origin.USER)
        .order_by("-created_at")
        .values_list("created_at", flat=True)
        .first()
        if thread
        else None
    )
    person = (
        experiment.runs.filter(parent=None, origin__in=["console", "mcp"])
        .order_by("-created_at")
        .values_list("created_at", flat=True)
        .first()
    )
    since = max(filter(None, (since, person)), default=None)
    started = experiment.runs.filter(parent=None, origin=ExperimentRun.Origin.ASSISTANT)
    if since is not None:
        started = started.filter(created_at__gt=since)
    if started.count() >= AGENT_RUNS:
        raise InputValidationError(
            f"The agent started {AGENT_RUNS} runs since a person last asked: ask the user "
            "before starting another."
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
    The same request key returns the first run."""
    if request_key:
        prior = experiment.runs.filter(request_key=request_key).first()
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
    if origin == ExperimentRun.Origin.ASSISTANT:
        _agent_budget(experiment)
    hours = max_hours or DEFAULT_HOURS
    if not 1 <= hours <= MAX_HOURS:
        raise InputValidationError(f"A run lasts 1 to {MAX_HOURS} hours.")
    with transaction.atomic():
        Experiment.objects.select_for_update().filter(pk=experiment.pk).exists()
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
        _wake(run)
    return run


def _next_number(experiment) -> int:
    return (experiment.runs.aggregate(last=Max("number"))["last"] or 0) + 1


def _wake(run, countdown=None) -> None:
    from overbae.tasks.experiments import advance_run  # lazy: tasks import this module

    run_id = str(run.pk)
    transaction.on_commit(lambda: advance_run.apply_async((run_id,), countdown=countdown))


def stop(run: ExperimentRun) -> ExperimentRun:
    """Stop the run and the work its stages started, at its next advance."""
    if ExperimentRun.objects.filter(pk=run.pk, state=State.RUNNING).update(state=State.STOPPING):
        records.changed(run.experiment_id, "experiment")
        _wake(run)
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
        records.log(
            held.experiment,
            "run_retried",
            {"run": held.number, "stages": retried, "user": user.pk},
            run=held,
        )
        _wake(held)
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
    if not cache.add(key, 1, LOCK_SECONDS):
        # The holder advances once more before it lets go: a child run that ended, or a
        # stop, during its advance is not left for the reconciler.
        cache.set(again, 1, LOCK_SECONDS)
        return
    try:
        while True:
            cache.delete(again)
            _advance(run_id)
            if not cache.get(again):
                break
    finally:
        cache.delete(key)


def _context(run):
    from overbae.services.mcp.context import MCPContext, PlatformCredential  # lazy: MCP stack

    project = run.experiment.project
    if not project.memberships.filter(user=run.created_by).exists():
        return None
    return MCPContext(
        user=run.created_by,
        token=PlatformCredential(project.pk),
        project=project,
        client_name=EXPERIMENT_CLIENT,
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
            raise stages.StageFailedError(_error(content))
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
        _halt(run, f"Reached its time limit of {hours} hours.")
        return
    if run.state == State.STOPPING:
        _halt(run, "Stopped.")
        return
    context = _context(run)
    if context is None:
        _halt(run, "The person who started it left the project.")
        return
    document = run.revision.document
    nodes = flow.order(document["nodes"])
    while _pass(run, nodes, context):
        pass
    ExperimentRun.objects.filter(pk=run.pk).update(checked_at=timezone.now())
    _settle(run, nodes)


def _pass(run, nodes, context) -> bool:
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
            moved |= _observe(run, step, node, context)
            status[node["id"]] = step.state
            continue
        gathered = _gather(node, latest, status)
        if gathered in ("waiting", "blocked"):
            status[node["id"]] = gathered
            continue
        step = step or ExperimentStep(run=run, node=node["id"], attempt=_attempt(run, node))
        if gathered == "skipped":
            _save(step, state=Step.SKIPPED, error="Its branch was not taken.")
        else:
            _begin(run, step, node, gathered, context)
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


def _save(step: ExperimentStep, **values) -> None:
    now = timezone.now()
    for key, value in values.items():
        setattr(step, key, value)
    if step.started_at is None:
        step.started_at = now
    if step.state in ENDED:
        step.ended_at = now
    step.save()
    records.changed(step.run.experiment_id, "experiment")


def _begin(run, step, node, inputs, context) -> None:
    settings = flow.resolve(node["settings"], run.parameters)
    identity = _identities(run.revision.document, run.parameters)[node["id"]]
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
        return
    _save(step, state=Step.RUNNING)
    if node["kind"] in FLOWS:
        _start_flow(run, step, node, settings)
        return
    calls: list = []
    stage = stages.Stage(
        project=run.experiment.project,
        step_id=str(step.pk),
        node=node,
        settings=settings,
        inputs=inputs,
        invoke=_invoker(context, step, calls),
        label=f"{run.experiment.name} · {node['title']}",
    )
    try:
        outcome = stages.START[node["kind"]](stage)
    except stages.StageFailedError as exc:
        _save(step, state=Step.FAILED, error=exc.message, calls=calls)
        _logged(run, step, node)
        return
    except Exception:
        logger.exception("experiment stage %s of run %s failed to start", node["id"], run.pk)
        telemetry.report_failure("Experiment stage failed to start", run_id=run.pk)
        _save(step, state=Step.FAILED, error="The stage failed to start.", calls=calls)
        _logged(run, step, node)
        return
    if isinstance(outcome, stages.Done):
        _save(step, state=Step.COMPLETED, outputs=outcome.outputs, calls=calls)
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


def _observe(run, step, node, context) -> bool:
    """Read the records a running stage waits on. True when the stage ended."""
    if node["kind"] in FLOWS:
        try:
            return _observe_flow(run, step, node)
        except (stages.StageFailedError, InputValidationError) as exc:
            message = getattr(exc, "message", None) or getattr(exc, "detail", str(exc))
            _save(step, state=Step.FAILED, error=message)
            _logged(run, step, node)
            return True
    calls = list(step.calls)
    invoke = _invoker(context, step, calls)
    jobs = []
    try:
        for receipt in step.receipts:
            job = invoke("get_job", {"kind": receipt["kind"], "id": receipt["id"], "view": "full"})
            jobs.append(job)
    except stages.StageFailedError as exc:
        _save(step, state=Step.FAILED, error=exc.message)
        _logged(run, step, node)
        return True
    receipts = [
        {**r, "status": job.get("status")} for r, job in zip(step.receipts, jobs, strict=True)
    ]
    failed = next((job for job in jobs if job.get("status") in FAILED_JOBS), None)
    if failed is not None:
        reason = (
            failed.get("job_error")
            or f"{failed.get('label') or failed['kind']} {failed['status']}."
        )
        _save(step, state=Step.FAILED, error=str(reason)[:1000], receipts=receipts)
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
        settings=flow.resolve(node["settings"], run.parameters),
        inputs=step.inputs,
        invoke=invoke,
        label=f"{run.experiment.name} · {node['title']}",
    )
    try:
        outcome = stages.FINISH[node["kind"]](stage, jobs)
        _save(step, state=Step.COMPLETED, outputs=outcome.outputs, receipts=receipts, calls=calls)
    except stages.StageFailedError as exc:
        _save(step, state=Step.FAILED, error=exc.message, receipts=receipts, calls=calls)
    _logged(run, step, node)
    return True


# Variants, subflow and iterate run a saved flow as child runs of their step.


def _flow_revision(run, node, settings):
    target = Experiment.objects.filter(
        project=run.experiment.project_id, pk=settings.get("experiment"), deleted_at=None
    ).first()
    if target is None:
        raise stages.StageFailedError("The experiment it runs is not one of this project's.")
    if target.pk == run.experiment_id:
        raise stages.StageFailedError("A flow cannot run itself as a stage.")
    revision = records.revision(target, settings.get("revision"))
    if revision is None:
        raise stages.StageFailedError("The experiment it runs has no saved revision.")
    return target, revision


def _child_parameters(revision, step, extra: dict) -> dict:
    """The child flow's parameters: the stage's own, and each bound input passed to a
    parameter of the same name."""
    declared = {p["name"]: p for p in revision.document["parameters"]}
    values = {key: value for key, value in extra.items() if key in declared}
    for port, value in step.inputs.items():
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
        _wake(child)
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
        _save(step, state=Step.FAILED, error=message)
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


def _observe_flow(run, step, node) -> bool:
    settings = flow.resolve(node["settings"], run.parameters)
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
        _save(step, state=Step.FAILED, error=f"Its run ended {last.get_state_display().lower()}.")
        _logged(run, step, node)
        return True
    outputs = _child_outputs(last)
    if node["kind"] == "iterate":
        until = settings.get("until") or {}
        met = [stages.holds(c, until) for c in stages.candidates(outputs.get("scores"))]
        if not (met and all(met)) and len(children) < (settings.get("max_iterations") or 3):
            target, revision = _flow_revision(run, node, settings)
            carried = {key: value for key, value in outputs.items() if key in ("data", "model")}
            parameters = _child_parameters(
                revision, step, {**(settings.get("parameters") or {}), **carried}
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
        _end(run, State.COMPLETED, "")
        return
    failed = [step.node for step in latest.values() if step.state in (Step.FAILED, Step.CANCELLED)]
    if failed:
        _end(run, State.UNMET, f"Stages that did not finish: {', '.join(failed)}.")


def _halt(run, reason: str) -> None:
    """Stop the work each running stage started, then end the run."""
    context = _context(run)
    for step in _latest(run).values():
        if step.state not in (Step.RUNNING, Step.PENDING):
            continue
        notes = []
        for child in step.children.filter(state__in=ACTIVE):
            stop(child)
        for receipt in step.receipts if context else []:
            cancel = stages.CANCEL.get(receipt["kind"])
            if cancel is None:
                notes.append(f"{receipt['kind']} {receipt['id']} cannot be stopped and continues.")
                continue
            tool, argument = cancel
            try:
                _invoker(context, step, list(step.calls))(tool, {argument: receipt["id"]})
            except stages.StageFailedError as exc:
                notes.append(f"Stopping {receipt['kind']} {receipt['id']} failed: {exc.message}")
        _save(step, state=Step.CANCELLED, error=" ".join([reason, *notes]))
    _end(run, State.STOPPED, reason)


def _end(run, state: str, reason: str) -> None:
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
    if not ExperimentRun.objects.filter(pk=run.pk, state__in=ACTIVE).update(
        state=state,
        ended_at=timezone.now(),
        result={**run.result, "outputs": outputs, "reason": reason},
    ):
        return
    run.refresh_from_db()
    records.log(
        run.experiment, "run_ended", {"run": run.number, "state": state, "reason": reason}, run=run
    )
    if run.parent_id:
        _wake(run.parent.run)
        return
    from overbae.services.experiments import operator  # lazy: the assistant imports runs

    operator.run_ended(run)


def due() -> list[str]:
    """Runs a lost task left moving: the reconciler advances each."""
    stale = timezone.now() - timedelta(seconds=30)
    return [
        str(pk)
        for pk in ExperimentRun.objects.filter(state__in=ACTIVE)
        .exclude(checked_at__gt=stale)
        .values_list("pk", flat=True)
    ]
