from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from typer.testing import CliRunner

from overmind.__main__ import app

pytestmark = pytest.mark.covers("cli-contract")

ROW = {
    "timestamp": "2026-12-02T10:00:00Z",
    "service": "evaluation",
    "cause_kind": "eval_run",
    "cause_id": "r1",
    "resource": "openrouter m",
    "quantity": "1.000000",
    "unit": "generation",
    "unit_credits": "0.2",
    "credits": "-0.2",
}


@pytest.fixture
def api():
    received: list[str] = []
    replies = {
        "/api/billing/account/": {"balance_credits": "-120.00", "spent_credits": "5120.00", "background_paused": True},
        "/api/billing/ledger/": {"count": 1, "results": [ROW]},
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            received.append(self.path)
            data = json.dumps(replies[self.path.split("?")[0]]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", received
    httpd.shutdown()


def run(url, *args):
    return CliRunner().invoke(app, ["credits", *args, "--api-url", url, "--api-key", "k"])


def test_balance_shows_a_negative_balance_and_the_pause(api):
    url, _ = api
    result = run(url, "balance")
    assert result.exit_code == 0, result.output
    assert "-120.00 credits; 5120.00 spent" in result.output
    assert "Paused: credits needed" in result.output


def test_usage_lists_cause_and_unit_price_with_the_filters_sent(api):
    url, received = api
    result = run(url, "usage", "--experiment", "e1", "--service", "evaluation")
    assert result.exit_code == 0, result.output
    assert "eval_run r1  openrouter m: 1.000000 generation x 0.2 credits  -0.2 credits" in result.output
    (path,) = received
    assert "experiment=e1" in path and "service=evaluation" in path and "usage=true" in path
