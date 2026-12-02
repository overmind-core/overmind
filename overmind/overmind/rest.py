"""The REST API as the CLI's record commands call it, and how they print results and refusals."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any, NoReturn

import requests
import typer

from overmind.config import load
from overmind.transfer_connection import resolve_transfer_connection

ApiKey = Annotated[str, typer.Option("--api-key", envvar="OVERMIND_API_KEY", show_default=False)]
ApiUrl = Annotated[str, typer.Option("--api-url", envvar="OVERMIND_API_URL")]
ConfigPath = Annotated[Path, typer.Option("--path", help="Path to overmind.toml")]
AsJson = Annotated[bool, typer.Option("--json", help="Print machine-readable output")]
ProjectId = Annotated[str, typer.Option("--project-id", help="Defaults to overmind.toml's project")]


class CommandError(Exception):
    def __init__(self, message: str, code: str = "request_failed"):
        super().__init__(message)
        self.code = code


class Api:
    """The API with the CLI's key. Redirects are refused, so the key never reaches another host."""

    def __init__(self, api_key: str, api_url: str, path: Path):
        self.config = load(path) if path.exists() else None
        key, url = resolve_transfer_connection(api_key, api_url, self.config)
        self.base = url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({"X-Api-Key": key})

    def project(self, given: str) -> str:
        project = given.strip() or (self.config.project_id.strip() if self.config else "")
        if not project:
            raise CommandError("Pass --project-id or run in a folder with overmind.toml.", "project_required")
        return project

    def call(self, method: str, path: str, **kwargs) -> Any:
        try:
            response = self.session.request(method, self.base + path, timeout=60, allow_redirects=False, **kwargs)
        except requests.RequestException:
            raise CommandError("The API connection failed.", "connection_unavailable") from None
        if 200 <= response.status_code < 300:
            try:
                return response.json() if response.content else {}
            except ValueError:
                raise CommandError("The API returned a response that is not JSON.", "invalid_response") from None
        status = response.status_code
        code = {400: "refused", 401: "authentication_failed", 403: "permission_denied", 404: "not_found"}
        if 300 <= status < 400:
            raise CommandError("The API redirected; the key was not sent on.", "redirect_refused")
        raise CommandError(
            refusal(response) or f"The API returned HTTP {status}.",
            code.get(status, "refused" if status == 409 else "http_error"),
        )


def refusal(response: requests.Response) -> str:
    """The platform's authored reason for a refused request, as the Console shows it."""
    if response.status_code not in (400, 403, 409):
        return ""
    try:
        body = response.json()
    except ValueError:
        return ""
    if not isinstance(body, dict):
        return ""
    parts = []
    for field, value in body.items():
        texts = value if isinstance(value, list) else [value]
        joined = " ".join(text for text in texts if isinstance(text, str))
        if joined and field != "code":
            parts.append(joined if field == "detail" else f"{field}: {joined}")
    return " ".join(parts)[:2000]


def emit(result: Any, text: str, as_json: bool) -> None:
    typer.echo(json.dumps(result, ensure_ascii=False) if as_json else text)


def fail(exc: Exception, as_json: bool) -> NoReturn:
    code = exc.code if isinstance(exc, CommandError) else "local_configuration"
    record = {"code": code, "message": str(exc)}
    typer.echo(json.dumps({"error": record}) if as_json else record["message"], err=not as_json)
    raise typer.Exit(1) from None
