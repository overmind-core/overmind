"""``overmind experiment``: create, plan, start, watch and stop experiments from scripts."""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Annotated, Any

import typer

from overmind.config import DEFAULT_PATH
from overmind.rest import Api, ApiKey, ApiUrl, AsJson, CommandError, ConfigPath, ProjectId, emit, fail

experiment_app = typer.Typer(help="Create, plan, start, watch and stop experiments.", no_args_is_help=True)

ENDED = {"completed", "unmet", "stopped"}
Params = Annotated[
    list[str] | None,
    typer.Option("--param", help="A run parameter as name=value; the value is read as JSON when it parses."),
]


def _parameters(given: list[str] | None) -> dict[str, Any]:
    values = {}
    for item in given or []:
        name, sep, raw = item.partition("=")
        if not sep or not name:
            raise CommandError(f"Write --param as name=value, not {item!r}.", "invalid_parameter")
        try:
            values[name] = json.loads(raw)
        except ValueError:
            values[name] = raw
    return values


def _flow(path: Path) -> dict:
    try:
        document = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise CommandError(f"Cannot read the flow file {path}: {exc}", "invalid_flow") from None
    if not isinstance(document, dict):
        raise CommandError("The flow file holds one JSON object: {parameters, outputs, nodes}.", "invalid_flow")
    return document


def _plan_text(plan: dict) -> str:
    lines = [f"{entry['node']:<20} {entry['action']:<10} {entry['reason']}" for entry in plan["entries"]]
    cost = "unknown" if plan.get("cost") is None else f"${plan['cost']:.2f}"
    lines.append(f"{plan['executions']} to run, {plan['reused']} reused, cost {cost}. Plan {plan['fingerprint']}")
    return "\n".join(lines)


def _run_text(run: dict) -> str:
    lines = [f"Run {run['number']} ({run['id']}): {run['state']}{' — ' + run['reason'] if run.get('reason') else ''}"]
    for step in run.get("steps", []):
        error = f" — {step['error']}" if step.get("error") else ""
        lines.append(f"  {step['node']:<20} {step['state']}{error}")
    return "\n".join(lines)


@experiment_app.command("list")
def list_experiments(
    search: Annotated[str, typer.Option("--search", help="Words the name contains")] = "",
    offset: Annotated[int, typer.Option("--offset", min=0)] = 0,
    project_id: ProjectId = "",
    api_key: ApiKey = "",
    api_url: ApiUrl = "",
    path: ConfigPath = DEFAULT_PATH,
    as_json: AsJson = False,
) -> None:
    """List the project's experiments, newest change first, 50 from --offset."""
    try:
        api = Api(api_key, api_url, path)
        params = {"project": api.project(project_id), "search": search, "offset": offset}
        found = api.call("GET", "/api/experiments/", params=params)
    except (CommandError, OSError, ValueError) as exc:
        fail(exc, as_json)
    rows = [
        f"{item['id']}  {item['name']}  v{item['version']}  "
        + (f"run {item['last_run']['number']} {item['last_run']['state']}" if item.get("last_run") else "no runs")
        for item in found
    ]
    emit(found, "\n".join(rows) or "No experiments.", as_json)


@experiment_app.command("show")
def show(
    experiment: Annotated[str, typer.Argument(help="Experiment id")],
    revision: Annotated[int | None, typer.Option("--revision", min=1, help="Defaults to the newest")] = None,
    api_key: ApiKey = "",
    api_url: ApiUrl = "",
    path: ConfigPath = DEFAULT_PATH,
    as_json: AsJson = False,
) -> None:
    """Show an experiment: its flow, what a run still needs, and its runs."""
    try:
        api = Api(api_key, api_url, path)
        params = {"revision": revision} if revision else None
        found = api.call("GET", f"/api/experiments/{experiment}/", params=params)
    except (CommandError, OSError, ValueError) as exc:
        fail(exc, as_json)
    lines = [f"{found['name']} ({found['id']}), revision {found['revision']} of {found['version']}"]
    lines += [f"  {node['id']:<20} {node['kind']}" for node in found["document"]["nodes"]]
    lines += [f"Needs: {item['node'] + ': ' if item['node'] else ''}{item['message']}" for item in found["problems"]]
    lines += [f"Run {run['number']} ({run['id']}): {run['state']}" for run in found["run_list"][:5]]
    emit(found, "\n".join(lines), as_json)


@experiment_app.command("create")
def create(
    flow: Annotated[Path | None, typer.Option("--flow", help="A flow document: {parameters, outputs, nodes}")] = None,
    name: Annotated[str, typer.Option("--name")] = "",
    objective: Annotated[str, typer.Option("--objective")] = "",
    request_key: Annotated[str, typer.Option("--request-key", help="Repeat it to retry without a duplicate")] = "",
    project_id: ProjectId = "",
    api_key: ApiKey = "",
    api_url: ApiUrl = "",
    path: ConfigPath = DEFAULT_PATH,
    as_json: AsJson = False,
) -> None:
    """Create an experiment and save the flow file as its first revision."""
    try:
        document = _flow(flow) if flow else None
        api = Api(api_key, api_url, path)
        key = request_key or str(uuid.uuid4())
        body = {"project": api.project(project_id), "name": name, "objective": objective, "request_key": key}
        found = api.call("POST", "/api/experiments/", json=body)
        if document is not None:
            revise = {"document": document, "expected_version": 0, "request_key": f"{key}:flow"}
            try:
                found = api.call("POST", f"/api/experiments/{found['id']}/revise/", json=revise)
            except CommandError as exc:
                if exc.code == "connection_unavailable":
                    raise CommandError(
                        f"Created experiment {found['id']}; its flow save was not confirmed: {exc} "
                        f"Run overmind experiment show {found['id']} before revising it.",
                        exc.code,
                    ) from None
                raise CommandError(
                    f"Created experiment {found['id']} without a flow: {exc} "
                    f"Fix the file and run overmind experiment revise {found['id']} --flow {flow}.",
                    exc.code,
                ) from None
    except (CommandError, OSError, ValueError) as exc:
        fail(exc, as_json)
    emit(found, f"Created {found['name']} ({found['id']}), revision {found['revision']}.", as_json)


@experiment_app.command("revise")
def revise(
    experiment: Annotated[str, typer.Argument(help="Experiment id")],
    flow: Annotated[Path, typer.Option("--flow", help="The whole flow document to save")],
    expected_version: Annotated[
        int | None,
        typer.Option("--expected-version", min=0, help="Refuse the save when a newer revision exists"),
    ] = None,
    request_key: Annotated[str, typer.Option("--request-key")] = "",
    api_key: ApiKey = "",
    api_url: ApiUrl = "",
    path: ConfigPath = DEFAULT_PATH,
    as_json: AsJson = False,
) -> None:
    """Save the flow file as the experiment's next revision."""
    try:
        document = _flow(flow)
        api = Api(api_key, api_url, path)
        if expected_version is None:
            expected_version = api.call("GET", f"/api/experiments/{experiment}/")["version"]
        body = {
            "document": document,
            "expected_version": expected_version,
            "request_key": request_key or str(uuid.uuid4()),
        }
        found = api.call("POST", f"/api/experiments/{experiment}/revise/", json=body)
    except (CommandError, OSError, ValueError) as exc:
        fail(exc, as_json)
    needs = len(found["problems"])
    emit(found, f"Saved revision {found['revision']}." + (f" A run needs {needs} more." if needs else ""), as_json)


def _options(revision: int | None, params: list[str] | None, reuse_run: str) -> dict:
    return {"revision": revision, "parameters": _parameters(params), "reuse_run": reuse_run or None}


@experiment_app.command("plan")
def plan(
    experiment: Annotated[str, typer.Argument(help="Experiment id")],
    param: Params = None,
    revision: Annotated[int | None, typer.Option("--revision", min=1)] = None,
    reuse_run: Annotated[str, typer.Option("--reuse-run", help="Reuse this run's unchanged stages")] = "",
    api_key: ApiKey = "",
    api_url: ApiUrl = "",
    path: ConfigPath = DEFAULT_PATH,
    as_json: AsJson = False,
) -> None:
    """Show what a run would do, stage by stage, and the plan fingerprint start takes."""
    try:
        api = Api(api_key, api_url, path)
        found = api.call("POST", f"/api/experiments/{experiment}/plan/", json=_options(revision, param, reuse_run))
    except (CommandError, OSError, ValueError) as exc:
        fail(exc, as_json)
    emit(found, _plan_text(found), as_json)


@experiment_app.command("start")
def start(
    experiment: Annotated[str, typer.Argument(help="Experiment id")],
    plan_fingerprint: Annotated[
        str, typer.Option("--plan", help="The reviewed plan's fingerprint; a changed plan is refused")
    ] = "",
    param: Params = None,
    revision: Annotated[int | None, typer.Option("--revision", min=1)] = None,
    reuse_run: Annotated[str, typer.Option("--reuse-run")] = "",
    max_hours: Annotated[int | None, typer.Option("--max-hours", min=1, max=168)] = None,
    request_key: Annotated[str, typer.Option("--request-key", help="Repeat it to retry without a second run")] = "",
    watch: Annotated[bool, typer.Option("--watch", help="Wait until the run ends")] = False,
    interval: Annotated[float, typer.Option("--interval", min=1.0)] = 10.0,
    api_key: ApiKey = "",
    api_url: ApiUrl = "",
    path: ConfigPath = DEFAULT_PATH,
    as_json: AsJson = False,
) -> None:
    """Start a run. Runs start paid work; review it first with plan and pass its --plan."""
    try:
        api = Api(api_key, api_url, path)
        options = _options(revision, param, reuse_run)
        fingerprint = (
            plan_fingerprint or api.call("POST", f"/api/experiments/{experiment}/plan/", json=options)["fingerprint"]
        )
        body = {**options, "plan": fingerprint, "request_key": request_key or str(uuid.uuid4()), "max_hours": max_hours}
        run = api.call("POST", f"/api/experiments/{experiment}/run/", json=body)
    except (CommandError, OSError, ValueError) as exc:
        fail(exc, as_json)
    if watch:
        _watch(api, run["id"], interval, as_json)
        return
    emit(run, f"Started run {run['number']} ({run['id']}).", as_json)


def _watch(api: Api, run_id: str, interval: float, as_json: bool) -> None:
    seen: dict[str, str] = {}
    try:
        while True:
            run = api.call("GET", f"/api/experiment-runs/{run_id}/")
            for step in run["steps"]:
                if not as_json and seen.get(step["id"]) != step["state"]:
                    typer.echo(
                        f"{step['node']:<20} {step['state']}{' — ' + step['error'] if step.get('error') else ''}"
                    )
                seen[step["id"]] = step["state"]
            if run["state"] in ENDED:
                break
            time.sleep(interval)
    except (CommandError, OSError, ValueError) as exc:
        fail(exc, as_json)
    emit(run, f"Run {run['number']} {run['state']}{': ' + run['reason'] if run.get('reason') else '.'}", as_json)
    if run["state"] != "completed":
        raise typer.Exit(1)


@experiment_app.command("status")
def status(
    run: Annotated[str, typer.Argument(help="Run id")],
    watch: Annotated[bool, typer.Option("--watch", help="Wait until the run ends; exit 1 unless it completed")] = False,
    interval: Annotated[float, typer.Option("--interval", min=1.0)] = 10.0,
    api_key: ApiKey = "",
    api_url: ApiUrl = "",
    path: ConfigPath = DEFAULT_PATH,
    as_json: AsJson = False,
) -> None:
    """Show a run and each stage's state."""
    try:
        api = Api(api_key, api_url, path)
        if watch:
            _watch(api, run, interval, as_json)
            return
        found = api.call("GET", f"/api/experiment-runs/{run}/")
    except (CommandError, OSError, ValueError) as exc:
        fail(exc, as_json)
    emit(found, _run_text(found), as_json)


@experiment_app.command("stop")
def stop(
    run: Annotated[str, typer.Argument(help="Run id")],
    api_key: ApiKey = "",
    api_url: ApiUrl = "",
    path: ConfigPath = DEFAULT_PATH,
    as_json: AsJson = False,
) -> None:
    """Stop a run: each running stage's work is cancelled at its next check."""
    try:
        found = Api(api_key, api_url, path).call("POST", f"/api/experiment-runs/{run}/stop/")
    except (CommandError, OSError, ValueError) as exc:
        fail(exc, as_json)
    emit(found, f"Run {found['number']} {found['state']}.", as_json)


@experiment_app.command("message")
def message(
    experiment: Annotated[str, typer.Argument(help="Experiment id")],
    text: Annotated[str, typer.Argument(help="The message to the experiment's agent")],
    request_key: Annotated[str, typer.Option("--request-key")] = "",
    api_key: ApiKey = "",
    api_url: ApiUrl = "",
    path: ConfigPath = DEFAULT_PATH,
    as_json: AsJson = False,
) -> None:
    """Send a message to the experiment's agent; it replies in the Console conversation."""
    try:
        api = Api(api_key, api_url, path)
        thread = api.call("GET", f"/api/experiments/{experiment}/")["thread"]
        body = {"text": text, "request_key": request_key or str(uuid.uuid4())}
        sent = api.call("POST", f"/api/assistant-threads/{thread}/messages/", json=body)
    except (CommandError, OSError, ValueError) as exc:
        fail(exc, as_json)
    emit(sent, "Sent. The agent replies in the experiment's conversation.", as_json)
