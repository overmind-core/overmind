"""Credit balance and usage, as the Console's billing settings show them. 100 credits = $1."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from overmind.config import DEFAULT_PATH
from overmind.rest import Api, ApiKey, ApiUrl, AsJson, CommandError, emit, fail

credits_app = typer.Typer(help="Read the account's credit balance and what each charge was for.")


@credits_app.command("balance")
def balance(
    api_key: ApiKey = "",
    api_url: ApiUrl = "",
    path: Annotated[Path, typer.Option("--path")] = DEFAULT_PATH,
    as_json: AsJson = False,
) -> None:
    """The balance, which can be negative, and the credits spent."""
    try:
        account = Api(api_key, api_url, path).call("GET", "/api/billing/account/")
    except (CommandError, ValueError) as exc:
        fail(exc, as_json)
    text = f"{account['balance_credits']} credits; {account['spent_credits']} spent"
    if account.get("background_paused"):
        text += "\nPaused: credits needed. Scoring, signals and scheduled work resume after a top-up."
    emit(account, text, as_json)


@credits_app.command("usage")
def usage(
    project_id: Annotated[str, typer.Option("--project-id", help="Only this project")] = "",
    experiment: Annotated[str, typer.Option("--experiment", help="Only this experiment")] = "",
    service: Annotated[str, typer.Option("--service", help="Only this service, such as evaluation")] = "",
    page: Annotated[int, typer.Option("--page", min=1)] = 1,
    api_key: ApiKey = "",
    api_url: ApiUrl = "",
    path: Annotated[Path, typer.Option("--path")] = DEFAULT_PATH,
    as_json: AsJson = False,
) -> None:
    """Each charge: when, what caused it, quantity times unit price, and credits."""
    query = {"usage": "true", "page": page, "project": project_id, "experiment": experiment, "service": service}
    try:
        rows = Api(api_key, api_url, path).call(
            "GET", "/api/billing/ledger/", params={key: value for key, value in query.items() if value}
        )
    except (CommandError, ValueError) as exc:
        fail(exc, as_json)
    lines = [
        "  ".join([
            row["timestamp"][:19],
            row["service"],
            f"{row['cause_kind']} {row['cause_id']}".strip() or "-",
            _priced(row),
            f"{row['credits']} credits",
        ])
        for row in rows["results"]
    ]
    text = "\n".join(lines) or "No charges."
    if rows.get("next"):
        options = {"--project-id": project_id, "--experiment": experiment, "--service": service}
        kept = "".join(f" {flag} {value}" for flag, value in options.items() if value)
        text += f"\nMore: overmind credits usage{kept} --page {page + 1}"
    emit(rows, text, as_json)


def _priced(row: dict) -> str:
    if row.get("quantity") is None or row.get("unit_credits") is None:
        return row.get("resource") or "-"
    return f"{row['resource']}: {row['quantity']} {row['unit']} x {row['unit_credits']} credits"
