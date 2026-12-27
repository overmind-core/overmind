"""How long anything we put on Modal stays there, and the sweep that enforces it.

A backend sweeps its own environment and says what is in use (``services/model_lifecycle.py``).
The shared dev environment has no permanent backend, so a daily workflow runs this file, which
goes by age alone::

    python overbae/modal/lifecycle.py --env overmind-dev [--apply]
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime

import modal

APP = "overmind-lifecycle"
GIB = 2**30
DAY = 86_400.0
# A sweep that would remove more than this is a mistake or a decision, so a person runs it.
LIMIT_GIB = 500

MAX_AGE_DAYS = {
    "base": 30,
    "scales": 30,
    "preparation": 30,
    "evaluation": 30,
    # No record names these: a script's folder, or what a deleted record left.
    "run": 14,
    "serving": 14,
    "staging": 1,
}
# GPU snapshots read a cache entry until the next deploy of the serving app discards them.
CACHE_GRACE_DAYS = 7
RELEASE_DAYS = 14
RELEASES_KEPT = 3
RELEASE = re.compile(r"(overmind-(?:sft|decision-serve|decision-eval))-[0-9a-f]{24}")
SERVING_APP = "overmind-inference"

# What a finished run no longer reads. ``final`` and ``merged`` are the model itself.
WORKING = re.compile(
    r"(data|val)\.jsonl|selected-(data|val)\.keys|recovery|checkpoints|qev-train|candidate"
    r"|monitoring-checkpoint-.+"
)


@dataclass(frozen=True)
class Keep:
    """What the database says about the items. ``runs`` maps a run to ``live``, ``failed``,
    ``finished`` or ``landed`` (served and archived); a run it does not name ages out."""

    bases: frozenset[str] = frozenset()
    serving: frozenset[str] = frozenset()
    # Serving copies whose model was archived or deleted: they go now, not when they age.
    released: frozenset[str] = frozenset()
    runs: Mapping[str, str] = field(default_factory=dict)
    preparations: frozenset[str] = frozenset()
    releases: frozenset[str] = frozenset()


def _name(item: dict) -> str:
    return item["path"].rsplit("/", 1)[-1]


def _run_removals(item: dict, state: str | None, expired: bool) -> list[dict]:
    if state == "live":
        return []
    if state == "failed" or (state is None and expired):
        return [item]
    if state is None:
        return []
    model = ("final", "merged") if state == "landed" else ()
    return [
        {**item, "path": f"{item['path']}/{part}", "bytes": size, "used_at": None}
        for part, size in item["parts"].items()
        if part in model or WORKING.fullmatch(part)
    ]


def plan(
    items: Iterable[dict],
    keep: Keep,
    *,
    now: float,
    serving_since: float | None,
    base_days: int = MAX_AGE_DAYS["base"],
) -> list[dict]:
    """The items, or parts of runs, that may go. ``serving_since``: when the serving app was
    last deployed; unknown keeps the whole cache."""
    items = list(items)

    def expired(item):
        days = base_days if item["kind"] == "base" else MAX_AGE_DAYS[item["kind"]]
        return now - item["used_at"] > days * DAY

    removals, drafts, bases = [], set(), set(keep.bases)
    # Serving copies first: one that stays keeps the base it names.
    for item in sorted(items, key=lambda item: item["kind"] != "serving"):
        kind, path, name = item["kind"], item["path"], _name(item)
        if kind == "serving":
            if path in keep.released or (path not in keep.serving and expired(item)):
                removals.append(item)
            else:
                bases.add(item.get("base", ""))
        elif kind == "base":
            if name not in bases and expired(item):
                removals.append(item)
            else:
                drafts.add(item["draft"])
        elif kind == "run":
            removals += _run_removals(item, keep.runs.get(name), expired(item))
        elif kind == "preparation":
            if name not in keep.preparations and expired(item):
                removals.append(item)
        elif kind == "cache":
            idle = now - item["used_at"] > CACHE_GRACE_DAYS * DAY
            if serving_since is not None and item["used_at"] < serving_since and idle:
                removals.append(item)
        elif kind != "draft" and expired(item):
            removals.append(item)
    return removals + [
        item for item in items if item["kind"] == "draft" and _name(item) not in drafts
    ]


def stale_releases(apps: Iterable[dict], keep: Keep, *, now: float) -> list[dict]:
    """Release apps nothing pins: not one of the newest of their family, and older than any
    run they could still be working on."""
    families: dict[str, list[dict]] = {}
    for app in apps:
        match = RELEASE.fullmatch(app["name"])
        if match and app["deployed"]:
            families.setdefault(match[1], []).append(app)
    stale = []
    for family in families.values():
        family.sort(key=lambda app: app["created_at"], reverse=True)
        stale += [
            app
            for app in family[RELEASES_KEPT:]
            if app["name"] not in keep.releases and now - app["created_at"] > RELEASE_DAYS * DAY
        ]
    return stale


def _modal(*arguments: str) -> str:
    # Modal's Python API has no public call that lists or stops an app.
    done = subprocess.run(  # noqa: S603
        ["modal", *arguments],  # noqa: S607
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if done.returncode:
        raise RuntimeError(f"modal {' '.join(arguments[:2])} failed: {done.stderr[-300:]}")
    return done.stdout


def _timestamp(value: str) -> float:
    return datetime.fromisoformat(value).timestamp()


def list_apps(environment: str) -> list[dict]:
    rows = json.loads(_modal("app", "list", "--env", environment, "--json"))
    return [
        {
            "id": row["app_id"],
            "name": row["description"],
            "deployed": row["state"] == "deployed",
            "created_at": _timestamp(row["created_at"]),
        }
        for row in rows
    ]


def serving_deployed_at(environment: str) -> float | None:
    history = json.loads(_modal("app", "history", SERVING_APP, "--env", environment, "--json"))
    return max((_timestamp(row["time_deployed"]) for row in history), default=None)


def stop_release(app: dict, environment: str) -> None:
    _modal("app", "stop", app["id"], "--env", environment, "--yes")


def _function(name: str, environment: str):
    return modal.Function.from_name(APP, name, environment_name=environment)


def inventory(environment: str) -> list[dict]:
    return _function("inventory", environment).remote()


def remove(removals: list[dict], environment: str) -> dict:
    wire = [
        {key: item.get(key) for key in ("volume", "path", "used_at", "repo")} for item in removals
    ]
    return _function("remove", environment).remote(wire)


def total_gib(removals: Iterable[dict]) -> float:
    return sum(item["bytes"] for item in removals) / GIB


def summary(removals: Iterable[dict]) -> dict[str, dict]:
    kinds: dict[str, dict] = {}
    for item in removals:
        row = kinds.setdefault(item["kind"], {"items": 0, "gib": 0.0})
        row["items"] += 1
        row["gib"] = round(row["gib"] + item["bytes"] / GIB, 2)
    return kinds


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--env", required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--limit-gib", type=float, default=LIMIT_GIB)
    options = parser.parse_args()
    now = time.time()
    removals = plan(
        inventory(options.env),
        Keep(),
        now=now,
        serving_since=serving_deployed_at(options.env),
        base_days=14,
    )
    releases = stale_releases(list_apps(options.env), Keep(), now=now)
    print(json.dumps({"remove": summary(removals), "stop_apps": len(releases)}, indent=2))
    for item in sorted(removals, key=lambda item: -item["bytes"])[:40]:
        print(f"{item['bytes'] / GIB:9.2f} GiB  {item['volume']}/{item['path']}")
    if not options.apply:
        return
    if total_gib(removals) > options.limit_gib:
        raise SystemExit(f"{total_gib(removals):.0f} GiB is over the limit; nothing was removed.")
    result = remove(removals, options.env)
    print(json.dumps({"freed_gib": result["bytes"] / GIB, "kept": result["kept"]}, indent=2))
    for app in releases:
        stop_release(app, options.env)


if __name__ == "__main__":
    main()
