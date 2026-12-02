"""``overmind run``: your own system answers an experiment's rows where it runs."""

from __future__ import annotations

import importlib
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Annotated, Any

import requests
import typer

from overmind.config import DEFAULT_PATH, load
from overmind.repository_snapshot import capture_repository_snapshot
from overmind.transfer_connection import TransferError, request_json, resolve_transfer_connection


def _entry(spec: str):
    module, _, name = spec.partition(":")
    if not module or not name:
        raise ValueError("Name the function as module:function, for example app.agent:answer.")
    sys.path.insert(0, str(Path.cwd()))
    function = getattr(importlib.import_module(module), name, None)
    if not callable(function):
        raise ValueError(f"{spec} is not a function.")
    return function


def run(
    step: Annotated[str, typer.Option("--step", help="The Your-system stage attempt to answer.")],
    entry: Annotated[str, typer.Option("--entry", help="module:function called with each row.")],
    concurrency: Annotated[int, typer.Option("--concurrency", min=1, max=32)] = 4,
    api_key: Annotated[str, typer.Option("--api-key", envvar="OVERMIND_API_KEY", show_default=False)] = "",
    api_url: Annotated[str, typer.Option("--api-url", envvar="OVERMIND_API_URL")] = "",
    path: Annotated[Path, typer.Option("--path")] = DEFAULT_PATH,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Answer an experiment's rows with your own function and send the outputs.

    The function receives each row as a dict and returns its output. The code stays here;
    Overmind receives the outputs and the commit that made them.
    """
    try:
        config = load(path) if path.exists() else None
        key, url = resolve_transfer_connection(api_key, api_url, config)
        function = _entry(entry)
        client = requests.Session()
        client.headers.update({"X-Api-Key": key})
        base = f"{url.rstrip('/')}/api/experiment-steps/{step}"
        try:
            asked = request_json(client, "GET", f"{base}/rows/", stage="system_rows")
        except TransferError as exc:
            if exc.code == "resource_not_found":
                raise TransferError(
                    "No Your-system stage with this id is waiting, or this key cannot read it. "
                    "Check the id on the stage card; the server needs MCP contract 12.3.0 or "
                    "later.",
                    code="server_too_old",
                ) from None
            raise

        def answer(row: dict[str, Any]) -> dict[str, Any] | None:
            try:
                return {"source_row": row["source_row"], "output": function(row)}
            except Exception as exc:  # noqa: BLE001 - a failed row stays unmeasured
                typer.echo(f"Row {row['source_row']} failed: {exc}", err=True)
                return None

        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            outputs = [found for found in pool.map(answer, asked["rows"]) if found is not None]
        if not outputs:
            raise TransferError("Every row failed; nothing was sent.", code="no_outputs")
        snapshot = capture_repository_snapshot(Path.cwd()) or {}
        repository = {
            "remote": snapshot.get("repository", ""),
            "commit": snapshot.get("commit", ""),
            "dirty": bool(snapshot.get("dirty")),
        }
        receipt = request_json(
            client,
            "POST",
            f"{base}/outputs/",
            stage="system_outputs",
            json={"outputs": outputs, "repository": repository},
        )
        result = {
            "import": receipt["run"],
            "answered": len(outputs),
            "rows": len(asked["rows"]),
            "commit": repository["commit"],
            "dirty": repository["dirty"],
        }
        typer.echo(
            json.dumps(result)
            if as_json
            else f"Sent {len(outputs)} of {len(asked['rows'])} outputs. The experiment scores them next."
        )
    except (TransferError, OSError, ValueError, ImportError) as exc:
        record = (
            exc.record() if isinstance(exc, TransferError) else {"code": "local_configuration", "message": str(exc)}
        )
        typer.echo(json.dumps({"error": record}) if as_json else record["message"], err=not as_json)
        raise typer.Exit(1) from None
