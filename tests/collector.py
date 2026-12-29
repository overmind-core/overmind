import gzip
import json
import os
import re
import secrets
import subprocess
import sys
import time
from contextlib import contextmanager

import httpx
from django.conf import settings
from django.db import connection
from factories import make_connector as create_connector
from factories import make_project as create_project
from factories import make_user

from overbae.models import ProjectMembership, TelemetryInbox
from overbae.services import otel_collector


@contextmanager
def collector_server(*, llm_url=None, clerk_url=None):
    name = "overmind-collector-test-" + secrets.token_hex(6)
    database = connection.settings_dict
    host = "host.docker.internal"
    listen, live = "0.0.0.0:4318", "0.0.0.0:4317"
    network = ["--add-host", "host.docker.internal:host-gateway", "-p", "127.0.0.1::4318"]
    if sys.platform == "linux":
        # Per-test bridge interfaces abort concurrent Chromium requests with ERR_NETWORK_CHANGED.
        listen = live = "127.0.0.1:0"
        host = "127.0.0.1"
        network = ["--network", "host"]
    env = {
        **os.environ,
        "DATABASE_URL": (
            f"postgresql://{database['USER']}:{database['PASSWORD']}"
            f"@{host}:{database['PORT'] or 5432}/{database['NAME']}"
        ),
        "OTEL_LISTEN_ADDR": listen,
        "OTEL_LIVE_ADDR": live,
        "DJANGO_SECRET_KEY": settings.SECRET_KEY,
        "OPENROUTER_BASE_URL": (llm_url or "").replace("127.0.0.1", host),
        "OPENROUTER_API_KEY": "sk-test" if llm_url else "",
        "CLERK_API_SECRET_KEY": "sk_test_clerk" if clerk_url else "",
        "CLERK_API_URL": (clerk_url or "").replace("127.0.0.1", host),
        "CLERK_AUTHORIZED_PARTIES": "http://localhost:5173",
    }
    # The list of the files that an earlier collector had in its own /data.
    with connection.cursor() as cursor:
        cursor.execute("DROP SCHEMA IF EXISTS telemetry CASCADE")
    subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "-d",
            "--name",
            name,
            *network,
            "--tmpfs",
            "/data",
            # As in the deployment: the home is an empty volume.
            "--tmpfs",
            "/tmp",
            "-e",
            "HOME=/tmp",
            "-e",
            "DATABASE_URL",
            "-e",
            "DJANGO_SECRET_KEY",
            "-e",
            "DATA_DIR=/data",
            "-e",
            "OTEL_LISTEN_ADDR",
            "-e",
            "OTEL_LIVE_ADDR",
            "-e",
            "RUST_LOG=info",
            "-e",
            "NO_COLOR=1",
            "-e",
            "OPENROUTER_BASE_URL",
            "-e",
            "OPENROUTER_API_KEY",
            "-e",
            "CLERK_API_SECRET_KEY",
            "-e",
            "CLERK_API_URL",
            "-e",
            "CLERK_AUTHORIZED_PARTIES",
            "-e",
            "AUTH_REQUIRED=true",
            os.environ.get("COLLECTOR_TEST_IMAGE", "overmind-collector-test"),
        ],
        env=env,
        check=True,
        capture_output=True,
    )
    try:
        deadline = time.monotonic() + 30
        if sys.platform == "linux":
            while True:
                logs = subprocess.run(
                    ["docker", "logs", name], check=True, capture_output=True, text=True
                )
                bound = re.search(r"addr=(127\.0\.0\.1:\d+)", logs.stdout + logs.stderr)
                if bound:
                    address = bound[1]
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError("The test collector did not report its listening address.")
                time.sleep(0.1)
        else:
            address = subprocess.run(
                ["docker", "port", name, "4318/tcp"], check=True, capture_output=True, text=True
            ).stdout.strip()
        url = "http://" + address
        while True:
            try:
                if httpx.get(url + "/healthz", timeout=1).status_code == 200:
                    break
            except httpx.TransportError:
                pass
            if time.monotonic() >= deadline:
                raise RuntimeError("The test collector did not start.")
            time.sleep(0.1)
        yield url
    finally:
        subprocess.run(["docker", "rm", "-f", name], check=False, capture_output=True)


def store_spans(project, *spans, scored_at=None):
    """Put spans, with the scores in their ``eval_attributes``, in the project's trace store."""
    if project.owner_id is None:
        project.owner = make_user()
        project.save(update_fields=["owner"])
    ProjectMembership.objects.get_or_create(project=project, user=project.owner)
    receipt = otel_collector.ingest_spans(
        project.id, [{**vars(span), "capability_id": span.capability_id} for span in spans]
    )
    at_ms = int((scored_at or time.time()) * 1000)
    if scores := [score for span in spans for score in _score_records(span, at_ms)]:
        body = json.dumps(scores).encode()
        receipt = TelemetryInbox.objects.create(
            project_id=project.id,
            kind=TelemetryInbox.Kind.SCORES,
            payload=gzip.compress(body),
            bytes=len(body),
            received_at_ms=at_ms,
        ).pk
    otel_collector.wait_until_stored(project.id, str(receipt))


def _score_records(span, at_ms):
    """The rows that the collector writes once it has scored the span, and for a root its trace."""
    scored = dict(span.eval_attributes or {})
    trajectory = scored.pop("trajectory", None)
    row = {
        "trace_id": span.trace_id,
        "span_id": span.span_id,
        "start_ns": span.start_time_ns,
        "is_root": span.parent_span_id is None,
        "capability_id": span.capability_id and str(span.capability_id),
        "score": None,
        "passed": None,
        "metrics": {},
        "reason": "",
        "fingerprint": "",
        "span_count": None,
        "created_at_ms": at_ms,
    }
    if scored:
        yield {**row, "score": scored.get("score"), "metrics": scored.get("metrics") or {}}
    if trajectory is not None:
        shown = {key: trajectory.get(key) for key in ("score", "passed", "span_count")}
        reason, metrics = trajectory.get("reason", ""), trajectory.get("metrics") or {}
        yield {**row, **shown, "span_id": None, "metrics": metrics, "reason": reason}


def make_project(**kwargs):
    if "member" not in kwargs:
        kwargs["member"] = make_user()
    return create_project(**kwargs)


def make_connector(*args, **kwargs):
    if "project" not in kwargs:
        kwargs["project"] = make_project()
    return create_connector(*args, **kwargs)


def stored_spans(project):
    """Every span of the project's trace store, once nothing that was received waits for it."""
    waiting = TelemetryInbox.objects.filter(project_id=project.pk, error="")
    deadline = time.monotonic() + 30
    while waiting.exists():
        assert time.monotonic() < deadline, "The test collector does not store what it received."
        time.sleep(0.05)
    ids, token = [], ""
    while True:
        page = otel_collector.list_trace_page(
            project.pk, filters={}, page_size=500, page_token=token, all_spans=True
        )
        ids += [row["span"]["traceId"] for row in page.get("rows") or []]
        token = page.get("nextPageToken") or ""
        if not token:
            break
    return [
        span for spans in otel_collector.fetch_traces(project.pk, ids).values() for span in spans
    ]
