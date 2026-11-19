import json
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from modal_shared.training_control import observation
from modal_shared.training_monitoring import fingerprint


class Journal:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / "events.sqlite3"
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS events (sequence INTEGER PRIMARY KEY AUTOINCREMENT, body TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS controls (id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, body TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'requested');
                CREATE TABLE IF NOT EXISTS facts (key TEXT PRIMARY KEY, body TEXT NOT NULL);
            """)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        try:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def emit(self, kind, payload, *, step=None, db=None):
        if db is None:
            with self.connect() as db:
                return self.emit(kind, payload, step=step, db=db)
        value = {
            "sequence": 1,
            "kind": kind,
            "step": step,
            "observed_at": datetime.now(UTC).isoformat(),
            "payload": payload,
        }
        observation(value)
        value.pop("sequence")
        body = json.dumps(value, allow_nan=False, separators=(",", ":"))
        if len(body.encode()) > 256 * 1024:
            raise ValueError("Training event exceeds 256 KiB")
        sequence = db.execute("INSERT INTO events(body) VALUES (?)", (body,)).lastrowid
        return {"sequence": sequence, **value}

    def events(self, after, limit=100):
        if type(after) is not int or after < 0 or not 1 <= limit <= 500:
            raise ValueError("Invalid event cursor or page size")
        with self.connect() as db:
            return [
                {"sequence": sequence, **json.loads(body)}
                for sequence, body in db.execute(
                    "SELECT sequence, body FROM events WHERE sequence > ? ORDER BY sequence LIMIT ?",
                    (after, limit),
                )
            ]

    def export(self):
        with self.connect() as db:
            events = [
                {"sequence": sequence, **json.loads(body)}
                for sequence, body in db.execute(
                    "SELECT sequence, body FROM events ORDER BY sequence"
                )
            ]
        staged = self.directory / "events.json.tmp"
        staged.write_text(json.dumps(events, allow_nan=False, separators=(",", ":")))
        staged.replace(self.directory / "events.json")

    def fact(self, name, *, db=None):
        if db is None:
            with self.connect() as db:
                return self.fact(name, db=db)
        row = db.execute("SELECT body FROM facts WHERE key=?", (name,)).fetchone()
        return json.loads(row[0]) if row else None

    def save_fact(self, name, value, *, db=None):
        if db is None:
            with self.connect() as db:
                return self.save_fact(name, value, db=db)
        db.execute(
            "INSERT INTO facts(key, body) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET body=excluded.body",
            (name, json.dumps(value, allow_nan=False)),
        )

    def receive(self, commands):
        if not isinstance(commands, list) or len(commands) > 100:
            raise ValueError("Supply at most 100 commands")
        with self.connect() as db:
            for command in commands:
                if not isinstance(command, dict) or set(command) != {
                    "id",
                    "generation",
                    "expected_revision",
                    "operation",
                    "arguments",
                    "fingerprint",
                }:
                    raise ValueError("Incomplete control envelope")
                existing = db.execute(
                    "SELECT body FROM controls WHERE id=?", (command["id"],)
                ).fetchone()
                if existing and fingerprint(json.loads(existing[0])) != fingerprint(command):
                    raise ValueError("A command cannot change after delivery")
                if not existing:
                    db.execute(
                        "INSERT INTO controls(id, fingerprint, body) VALUES (?, ?, ?)",
                        (command["id"], command["fingerprint"], json.dumps(command)),
                    )

    def pending(self):
        with self.connect() as db:
            commands = [
                json.loads(row[0])
                for row in db.execute(
                    "SELECT body FROM controls WHERE state='requested' ORDER BY rowid"
                )
            ]
        return sorted(commands, key=lambda command: command["operation"] != "stop")

    def acknowledge(self, command, payload, *, step, configuration, revision):
        with self.connect() as db:
            row = db.execute("SELECT state FROM controls WHERE id=?", (command["id"],)).fetchone()
            if not row or row[0] != "requested":
                return
            self.emit(
                "command",
                {
                    "id": command["id"],
                    "fingerprint": command["fingerprint"],
                    "generation": command["generation"],
                    "configuration": configuration,
                    "revision": revision,
                    "at_optimizer_boundary": True,
                    **payload,
                },
                step=step,
                db=db,
            )
            self.save_fact(
                "effective", {"configuration": configuration, "revision": revision}, db=db
            )
            if payload["state"] == "applied" and command["operation"] in {"stop", "finish"}:
                disposition = "stopped" if command["operation"] == "stop" else "finishing"
                self.save_fact(disposition, True, db=db)
            db.execute("UPDATE controls SET state=? WHERE id=?", (payload["state"], command["id"]))

    def halt(self, disposition, code, *, step, **details):
        if disposition not in {"stopped", "finishing"}:
            raise ValueError("Invalid training disposition")
        with self.connect() as db:
            if self.fact(disposition, db=db) is not True:
                self.save_fact(disposition, True, db=db)
                self.emit("health", {"code": code, **details}, step=step, db=db)

    def has_optimizer_loss(self):
        with self.connect() as db:
            return (
                db.execute(
                    "SELECT 1 FROM events WHERE json_extract(body, '$.kind') = 'metrics' "
                    "AND json_extract(body, '$.step') > 0 "
                    "AND json_type(body, '$.payload.loss') IN ('integer', 'real') LIMIT 1"
                ).fetchone()
                is not None
            )
