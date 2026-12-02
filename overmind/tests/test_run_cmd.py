from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from typer.testing import CliRunner

from overmind.__main__ import app

pytestmark = pytest.mark.covers("cli-contract")

ROWS = [{"source_row": 0, "input": "hi"}, {"source_row": 1, "input": "boom"}]


@pytest.fixture
def server():
    received: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def _reply(self, status, body):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == "/api/experiment-steps/step/rows/":
                return self._reply(200, {"label": "main", "rows": ROWS})
            return self._reply(404, {})

        def do_POST(self):
            length = int(self.headers["Content-Length"])
            received.append({"key": self.headers["X-Api-Key"], **json.loads(self.rfile.read(length))})
            return self._reply(201, {"run": "import-1"})

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", received
    httpd.shutdown()


def test_run_answers_each_row_where_the_code_lives_and_sends_only_outputs(server, tmp_path, monkeypatch):
    url, received = server
    (tmp_path / "agent.py").write_text(
        "def answer(row):\n    if row['input'] == 'boom':\n        raise RuntimeError('no')\n    return row['input'] + '!'\n"
    )
    monkeypatch.chdir(tmp_path)
    args = ["run", "--step", "step", "--entry", "agent:answer", "--api-url", url, "--api-key", "k", "--json"]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout.splitlines()[-1])["answered"] == 1
    (sent,) = received
    # The failed row stays unmeasured; no code or file leaves the machine.
    assert sent["key"] == "k" and sent["outputs"] == [{"source_row": 0, "output": "hi!"}]
    assert set(sent["repository"]) == {"remote", "commit", "dirty"}


def test_run_names_an_older_server_instead_of_failing_unclearly(server, tmp_path, monkeypatch):
    url, _ = server
    (tmp_path / "agent.py").write_text("def answer(row):\n    return 1\n")
    monkeypatch.chdir(tmp_path)
    args = ["run", "--step", "gone", "--entry", "agent:answer", "--api-url", url, "--api-key", "k"]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 1
    assert "12.3.0" in result.output
