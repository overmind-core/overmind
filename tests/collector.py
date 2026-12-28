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

from overbae.models import ProjectMembership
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
        "EVALS_ENABLED": "true" if llm_url else "false",
        "CLERK_API_SECRET_KEY": "sk_test_clerk" if clerk_url else "",
        "CLERK_API_URL": (clerk_url or "").replace("127.0.0.1", host),
        "CLERK_AUTHORIZED_PARTIES": "http://localhost:5173",
    }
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
            "EVALS_ENABLED",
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
            "EVALS_INTERVAL_SECS=5",
            "-e",
            "AUTH_REQUIRED=true",
            "-e",
            "OTEL_INGEST_BUFFERED=false",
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
    otel_collector.ingest_spans(
        project.id, [{**vars(span), "capability_id": span.capability_id} for span in spans]
    )
    scored = [
        {
            "spanId": span.span_id,
            "traceId": span.trace_id,
            "evaluation": span.eval_attributes,
            "scoredAtMs": str(int((scored_at or time.time()) * 1000)),
        }
        for span in spans
        if span.eval_attributes
    ]
    if scored:
        otel_collector.import_history(project.id, evaluations=scored)


def make_project(**kwargs):
    if "member" not in kwargs:
        kwargs["member"] = make_user()
    return create_project(**kwargs)


def make_connector(*args, **kwargs):
    if "project" not in kwargs:
        kwargs["project"] = make_project()
    return create_connector(*args, **kwargs)


def stored_spans(project):
    """Every span of the project's trace store."""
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
