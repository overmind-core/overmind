"""Replay a data migration on a scratch Postgres database.

pytest runs with --nomigrations, so a data migration that rewrites rows ships with
a replay test that migrates to the parent, writes rows, migrates to the target and
reads them back. Delete the replay test once a published release has applied the
migration.

Replaying history from an empty database takes minutes, and every replay test
repeats it. The session migrates each recorded parent once and later tests clone
that database.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
import time
import traceback
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import psycopg2
from django.apps import apps
from django.db import connections
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.test import override_settings

_LOCK = 814231773
_NODE = re.compile(r"""\(\s*["']([a-zA-Z0-9_.]+)["']\s*,\s*["']([0-9]{4}_[a-z0-9_]+)["']\s*\)""")
_thread: threading.Thread | None = None


def _signature() -> str:
    digest = hashlib.sha256()
    paths = []
    for config in apps.get_app_configs():
        folder = Path(config.path) / "migrations"
        if folder.is_dir():
            paths.extend(folder.glob("*.py"))
    for path in sorted(paths):
        digest.update(path.read_bytes())
    return digest.hexdigest()[:12]


def _cache(signature: str) -> Path:
    path = Path(tempfile.gettempdir()) / "overmind-migcache" / signature
    path.mkdir(parents=True, exist_ok=True)
    return path


def _write_json(path: Path, payload: dict) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload))
    os.replace(temporary, path)


def _read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def _key(target: tuple[tuple[str, str], ...]) -> str:
    return json.dumps(target, separators=(",", ":"))


def _admin(settings: dict):
    admin = psycopg2.connect(
        dbname="postgres",
        user=settings["USER"],
        password=settings["PASSWORD"],
        host=settings["HOST"],
        port=settings["PORT"],
    )
    admin.autocommit = True
    return admin


def _exists(admin, name: str) -> bool:
    cursor = admin.cursor()
    cursor.execute("SELECT 1 FROM pg_database WHERE datname = %s", [name])
    return cursor.fetchone() is not None


def _drop(admin, name: str) -> None:
    admin.cursor().execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _disconnect(admin, name: str) -> None:
    admin.cursor().execute(
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
        "WHERE datname = %s AND pid <> pg_backend_pid()",
        [name],
    )


def _create_db(admin, name: str) -> None:
    admin.cursor().execute(f'CREATE DATABASE "{name}"')


def _clone_db(admin, source: str, dest: str) -> None:
    for _attempt in range(8):
        _disconnect(admin, source)
        try:
            admin.cursor().execute(f'CREATE DATABASE "{dest}" TEMPLATE "{source}"')
            return
        except psycopg2.Error as exc:
            if "being accessed" not in str(exc):
                raise
            time.sleep(0.2)
    _disconnect(admin, source)
    admin.cursor().execute(f'CREATE DATABASE "{dest}" TEMPLATE "{source}"')


def _lookup(signature: str, key: str, admin=None) -> str | None:
    registry = _read_json(_cache(signature) / "templates.json") or {}
    name = registry.get(key)
    if name and admin is not None and not _exists(admin, name):
        return None
    return name


def _record(signature: str, key: str, name: str) -> None:
    path = _cache(signature) / "templates.json"
    registry = _read_json(path) or {}
    registry[key] = name
    _write_json(path, registry)


def _template_name(signature: str, key: str) -> str:
    digest = hashlib.sha256(key.encode()).hexdigest()[:12]
    return f"mig_{signature}_{digest}"


def _plan(loader: MigrationLoader, target: tuple[tuple[str, str], ...]) -> tuple:
    seen = set()
    plan = []
    for node in target:
        for item in loader.graph.forwards_plan(node):
            if item not in seen:
                seen.add(item)
                plan.append(item)
    return tuple(plan)


def _open(settings: dict, name: str) -> DatabaseWrapper:
    database = DatabaseWrapper({**settings, "NAME": name}, alias="default")
    connections["default"] = database
    return database


def _ancestor(admin, loader, signature, plan):
    registry = _read_json(_cache(signature) / "templates.json") or {}
    best_name = None
    best_plan: tuple = ()
    for key, name in registry.items():
        if not _exists(admin, name):
            continue
        target = tuple(tuple(node) for node in json.loads(key))
        candidate = _plan(loader, target)
        if (
            len(candidate) < len(plan)
            and plan[: len(candidate)] == candidate
            and len(candidate) > len(best_plan)
        ):
            best_name = name
            best_plan = candidate
    return best_name, best_plan


def _rebase(admin, settings, build, database, source, source_plan):
    if database is not None:
        database.close()
    if build is not None:
        _drop(admin, build)
    build = f"migbuild_{uuid.uuid4().hex[:12]}"
    if source is None:
        _create_db(admin, build)
        source_plan = ()
    else:
        _clone_db(admin, source, build)
    return build, _open(settings, build), source_plan


def _build_unlocked(admin, settings, targets, signature) -> None:
    build = None
    database = None
    try:
        pending = [target for target in targets if _lookup(signature, _key(target), admin) is None]
        if not pending:
            return
        probe = f"migbuild_{uuid.uuid4().hex[:12]}"
        _create_db(admin, probe)
        build = probe
        database = _open(settings, probe)
        loader = MigrationLoader(database, ignore_no_migrations=True)
        ordered = sorted(targets, key=lambda target: len(_plan(loader, target)))
        build_plan: tuple = ()
        for target in ordered:
            key = _key(target)
            if _lookup(signature, key, admin):
                continue
            plan = _plan(loader, target)
            ancestor, ancestor_plan = _ancestor(admin, loader, signature, plan)
            if ancestor and len(ancestor_plan) > len(build_plan):
                build, database, build_plan = _rebase(
                    admin, settings, build, database, ancestor, ancestor_plan
                )
                loader = MigrationLoader(database, ignore_no_migrations=True)
            elif build_plan and plan[: len(build_plan)] != build_plan:
                build, database, build_plan = _rebase(admin, settings, build, database, None, ())
                loader = MigrationLoader(database, ignore_no_migrations=True)
            if plan[: len(build_plan)] != build_plan:
                raise RuntimeError(f"migration history cannot reach {target}")
            MigrationExecutor(database).migrate(list(target))
            database.close()
            database = None
            template = _template_name(signature, key)
            if not _exists(admin, template):
                _clone_db(admin, build, template)
            _record(signature, key, template)
            database = _open(settings, build)
            loader = MigrationLoader(database, ignore_no_migrations=True)
            build_plan = plan
    finally:
        if database is not None:
            database.close()
        if build is not None:
            _drop(admin, build)


def _drop_stale(admin, signature: str) -> None:
    cursor = admin.cursor()
    cursor.execute("SELECT datname FROM pg_database WHERE datname LIKE 'mig\\_%'")
    prefix = f"mig_{signature}_"
    for (name,) in cursor.fetchall():
        if not name.startswith(prefix):
            _drop(admin, name)
    cursor.execute(
        "SELECT datname FROM pg_database WHERE datname LIKE 'migbuild\\_%' "
        "AND NOT EXISTS (SELECT 1 FROM pg_stat_activity a WHERE a.datname = pg_database.datname)"
    )
    for (name,) in cursor.fetchall():
        _drop(admin, name)


def _targets_in(files: list[Path]) -> list[tuple[tuple[str, str], ...]]:
    # `before = [("app", "migration")]` is the parent each replay test migrates to.
    found = []
    seen = set()
    for path in files:
        for block in re.finditer(r"before = \[(.*?)\]", path.read_text(), re.S):
            nodes = tuple(_NODE.findall(block.group(1)))
            if nodes and nodes not in seen:
                seen.add(nodes)
                found.append(nodes)
    return found


def _replay_files(config) -> list[Path]:
    root = Path(__file__).resolve().parent
    replay = [
        path for path in sorted(root.glob("test_*.py")) if "scratch_database" in path.read_text()
    ]
    args = [arg.split("::", 1)[0] for arg in config.args]
    if not args:
        return replay
    chosen = []
    broad = False
    for arg in args:
        path = Path(arg)
        if not path.is_absolute():
            path = Path.cwd() / path
        if path.is_dir() and (root == path.resolve() or root.is_relative_to(path.resolve())):
            broad = True
        else:
            candidate = path.resolve()
            chosen.extend(
                replay_path for replay_path in replay if candidate == replay_path.resolve()
            )
    return replay if broad else chosen


def _poll(admin, signature: str, key: str, timeout: float) -> str | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = _lookup(signature, key, admin)
        if found:
            return found
        status = _read_json(_cache(signature) / "status.json") or {}
        if status.get("state") in {"failed", "done"}:
            return None
        time.sleep(0.25)
    return None


def _template_database(settings: dict, target: tuple[tuple[str, str], ...]) -> str | None:
    signature = _signature()
    key = _key(target)
    admin = _admin(settings)
    try:
        found = _lookup(signature, key, admin)
        if found:
            return found
        status = _read_json(_cache(signature) / "status.json") or {}
        if status.get("state") == "running" and key in status.get("planned", []):
            found = _poll(admin, signature, key, timeout=1200)
            if found:
                return found
            status = _read_json(_cache(signature) / "status.json") or {}
        if status.get("state") == "running":
            deadline = time.monotonic() + 1200
            while time.monotonic() < deadline:
                current = _read_json(_cache(signature) / "status.json") or {}
                if current.get("state") != "running":
                    break
                time.sleep(0.25)
            found = _lookup(signature, key, admin)
            if found:
                return found
        cursor = admin.cursor()
        cursor.execute("SELECT pg_advisory_lock(%s)", [_LOCK])
        try:
            found = _lookup(signature, key, admin)
            if found:
                return found
            _build_unlocked(admin, settings, [target], signature)
            return _lookup(signature, key, admin)
        finally:
            cursor.execute("SELECT pg_advisory_unlock(%s)", [_LOCK])
    finally:
        admin.close()


def _prebuild(settings: dict, targets, signature: str) -> None:
    admin = _admin(settings)
    try:
        cursor = admin.cursor()
        cursor.execute("SELECT pg_advisory_lock(%s)", [_LOCK])
        try:
            _drop_stale(admin, signature)
            _build_unlocked(admin, settings, targets, signature)
        finally:
            cursor.execute("SELECT pg_advisory_unlock(%s)", [_LOCK])
    finally:
        admin.close()


def start_template_build(config) -> None:
    """Migrate recorded parents on a background thread before workers run those tests."""
    global _thread
    if getattr(config.option, "collectonly", False) or _thread is not None:
        return
    files = _replay_files(config)
    targets = _targets_in(files)
    if not targets:
        return
    signature = _signature()
    _write_json(
        _cache(signature) / "status.json",
        {"state": "running", "planned": [_key(target) for target in targets]},
    )

    def run() -> None:
        from pytest_django.plugin import blocking_manager_key

        blocker = config.stash[blocking_manager_key]
        status = _cache(signature) / "status.json"
        try:
            with blocker.unblock(), override_settings(MIGRATION_MODULES={}):
                settings = connections["default"].settings_dict.copy()
                _prebuild(settings, targets, signature)
            _write_json(status, {"state": "done"})
        except Exception:
            _write_json(status, {"state": "failed", "error": traceback.format_exc()})

    _thread = threading.Thread(target=run, name="migration-templates")
    _thread.start()


def finish_template_build() -> None:
    if _thread is not None:
        _thread.join()


@contextmanager
def scratch_database(django_db_blocker, at=None) -> Iterator[DatabaseWrapper]:
    """Swap a scratch database in as `default`. `at` clones one already migrated there."""
    settings = connections["default"].settings_dict.copy()
    name = f"migration_{uuid.uuid4().hex[:12]}"
    admin = _admin(settings)
    original = connections["default"]
    try:
        with django_db_blocker.unblock(), override_settings(MIGRATION_MODULES={}):
            target = tuple(tuple(node) for node in at) if at else None
            template = _template_database(settings, target) if target else None
            if template:
                _clone_db(admin, template, name)
            else:
                _create_db(admin, name)
            database = _open(settings, name)
            try:
                yield database
            finally:
                database.close()
                connections["default"] = original
    finally:
        _drop(admin, name)
        admin.close()
