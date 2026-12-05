from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from typer.testing import CliRunner

from overmind import experiment_cmd
from overmind.__main__ import app

pytestmark = pytest.mark.covers("cli-contract")

EXPERIMENT = {"id": "e1", "name": "Refunds", "revision": 1, "version": 1, "problems": [], "thread": "t1"}
REFUSED = {"detail": ["train: hyperparameters has no setting training_type."]}


@pytest.fixture
def api():
    """A scripted API: each route replies from its queue; every request is recorded."""
    routes: dict[tuple[str, str], list[tuple[int, dict]]] = {}
    received: list[tuple[str, str, dict]] = []

    class Handler(BaseHTTPRequestHandler):
        def _serve(self, method):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length)) if length else {}
            path = self.path.split("?")[0]
            received.append((method, self.path, body))
            queue = routes.get((method, path)) or [(404, {})]
            status, reply = queue.pop(0) if len(queue) > 1 else queue[0]
            if status == 0:  # The reply is lost: the connection closes without one.
                self.close_connection = True
                return
            data = json.dumps(reply).encode()
            self.send_response(status)
            if status == 302:
                self.send_header("Location", "http://elsewhere.invalid/")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self._serve("GET")

        def do_POST(self):
            self._serve("POST")

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", routes, received
    httpd.shutdown()


def invoke(url, *args):
    result = CliRunner().invoke(app, [*args, "--api-url", url, "--api-key", "k", "--json"])
    return result, json.loads(result.stdout.splitlines()[-1])


def test_create_saves_the_flow_file_and_shows_the_platforms_refusal(api, tmp_path):
    url, routes, received = api
    flow = {"nodes": [{"id": "train", "kind": "train", "settings": {"hyperparameters": {"epochs": 2}}}]}
    (tmp_path / "flow.json").write_text(json.dumps(flow))
    routes[("POST", "/api/research-experiments/")] = [(201, EXPERIMENT)]
    args = ["experiment", "create", "--flow", str(tmp_path / "flow.json"), "--project-id", "p1", "--request-key", "r"]
    result, created = invoke(url, *args)
    assert result.exit_code == 0, result.output
    assert created["version"] == 1
    assert len(received) == 1
    assert received[0][2] == {
        "project": "p1",
        "name": "Experiment",
        "objective": "Define an experiment",
        "cells": [],
        "document": flow,
        "request_key": "r",
    }

    routes[("POST", "/api/research-experiments/")] = [(400, REFUSED)]
    result, refused = invoke(url, *args)
    assert result.exit_code == 1
    assert refused["error"]["code"] == "refused"
    assert "train: hyperparameters has no setting training_type." in refused["error"]["message"]

    routes[("POST", "/api/research-experiments/")] = [(403, {"detail": "This API key is read-only."})]
    result, forbidden = invoke(url, *args)
    assert "This API key is read-only." in forbidden["error"]["message"]

    routes[("POST", "/api/research-experiments/")] = [(0, {})]
    result, lost = invoke(url, *args)
    assert lost["error"]["code"] == "connection_unavailable"


def test_start_runs_the_reviewed_plan_and_watch_exits_with_the_runs_outcome(api, monkeypatch):
    url, routes, received = api
    monkeypatch.setattr(experiment_cmd.time, "sleep", lambda _seconds: None)
    plan = {"entries": [], "executions": 1, "reused": 0, "cost_usd": None, "node_attempts": 1, "fingerprint": "f1"}
    run = {"id": "r1", "number": 1, "state": "running", "reason": "", "steps": []}
    step = {"action": "s1", "node": "train", "result": {}, "state": "running"}
    routes[("GET", "/api/research-experiments/e1/")] = [(200, EXPERIMENT)]
    routes[("POST", "/api/research-experiments/e1/plan/")] = [(200, plan)]
    routes[("POST", "/api/research-experiments/e1/run/")] = [
        (201, {"record": {"runs": [{**run, "request_key": "start-1"}]}})
    ]
    routes[("GET", "/api/research-assignments/r1/")] = [
        (200, {**run, "record": {"flow": {"nodes": [step]}}}),
        (
            200,
            {
                **run,
                "state": "unmet",
                "record": {"flow": {"nodes": [{**step, "state": "failed", "result": {"error": "No GPU."}}]}},
            },
        ),
    ]

    result, ended = invoke(
        url,
        "experiment",
        "start",
        "e1",
        "--param",
        "epochs=2",
        "--param",
        "name=a",
        "--max-hours",
        "2",
        "--request-key",
        "start-1",
        "--watch",
    )

    assert result.exit_code == 1
    assert ended["state"] == "unmet"
    _, (_, _, planned), (_, _, started), *_ = received
    assert planned["parameters"] == {"epochs": 2, "name": "a"}
    assert started["budget"] == {"max_seconds": 7200}
    assert started["plan_fingerprint"] == "f1" and started["parameters"] == planned["parameters"]
    observed = CliRunner().invoke(app, ["experiment", "status", "r1", "--watch", "--api-url", url, "--api-key", "k"])
    assert observed.exit_code == 1 and "No GPU." in observed.stdout


def test_a_message_reaches_the_experiments_conversation_and_redirects_keep_the_key(api):
    url, routes, received = api
    routes[("GET", "/api/research-experiments/e1/")] = [(200, EXPERIMENT)]
    routes[("POST", "/api/research-experiments/e1/messages/")] = [(202, {"id": "m1", "state": "queued"})]

    result, sent = invoke(url, "experiment", "message", "e1", "Add a holdout")

    assert result.exit_code == 0, result.output
    assert sent["state"] == "queued"
    assert received[-1][2]["text"] == "Add a holdout"

    routes[("GET", "/api/research-assignments/r1/")] = [(302, {})]
    result, refused = invoke(url, "experiment", "status", "r1")
    assert result.exit_code == 1 and refused["error"]["code"] == "redirect_refused"
    assert received[-1][1] == "/api/research-assignments/r1/"


def test_dataset_list_and_show_read_the_projects_datasets(api):
    url, routes, received = api
    dataset = {"id": "d1", "name": "Refunds", "intent": "eval", "state": "idle", "active_version": "1", "rows": 60}
    routes[("GET", "/api/datasets/")] = [(200, {"results": [dataset], "next": None})]
    cells = [{"id": "c1", "version": "1", "state": "ok", "rows": 60}]
    routes[("GET", "/api/datasets/d1/")] = [(200, {**dataset, "active_cell": "c1", "cells": cells})]

    result, listed = invoke(url, "dataset", "list", "--project-id", "p1", "--intent", "eval")
    assert result.exit_code == 0, result.output
    assert listed["results"] == [dataset]
    assert received[-1][1] == "/api/datasets/?project=p1&page=1&page_size=100&intent=eval"

    result = CliRunner().invoke(app, ["dataset", "show", "d1", "--api-url", url, "--api-key", "k"])
    assert result.exit_code == 0, result.output
    assert "c1  ok  60 rows  active" in result.stdout


def test_plan_displays_research_node_dispositions(api):
    url, routes, received = api
    routes[("GET", "/api/research-experiments/e1/")] = [(200, EXPERIMENT)]
    routes[("POST", "/api/research-experiments/e1/plan/")] = [
        (
            200,
            {
                "entries": [{"node": "train", "disposition": "execute", "reason": "New execution"}],
                "cost_usd": None,
                "node_attempts": 1,
                "fingerprint": "f1",
            },
        )
    ]
    result = CliRunner().invoke(app, ["experiment", "plan", "e1", "--api-url", url, "--api-key", "k"])
    assert result.exit_code == 0, result.output
    assert "execute" in result.stdout and "cost unknown" in result.stdout
    assert received[-1][2] == {"revision": 1, "parameters": {}}


def test_show_json_returns_the_requested_revision_document(api):
    url, routes, _ = api
    old = {"nodes": [{"id": "source", "kind": "data"}]}
    latest = {"nodes": [{"id": "new", "kind": "data"}]}
    routes[("GET", "/api/research-experiments/e1/")] = [
        (
            200,
            {
                **EXPERIMENT,
                "version": 2,
                "record": {
                    "document": latest,
                    "revisions": [
                        {"number": 1, "document": old, "node_identities": {"source": "old"}},
                        {"number": 2, "document": latest, "node_identities": {"new": "latest"}},
                    ],
                },
            },
        )
    ]
    result, found = invoke(url, "experiment", "show", "e1", "--revision", "1")
    assert result.exit_code == 0, result.output
    assert found["revision"] == 1 and found["version"] == 2
    assert found["record"]["document"] == old
    assert found["record"]["node_identities"] == {"source": "old"}
