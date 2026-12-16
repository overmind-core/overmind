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

from overbae.models import ProjectMembership, Span
from overbae.services import otel_collector


@contextmanager
def collector_server(*, llm_url=None):
    name = "overmind-collector-test-" + secrets.token_hex(6)
    database = connection.settings_dict
    host = "host.docker.internal"
    listen = "0.0.0.0:4318"
    network = ["--add-host", "host.docker.internal:host-gateway", "-p", "127.0.0.1::4318"]
    if sys.platform == "linux":
        # Per-test bridge interfaces abort concurrent Chromium requests with ERR_NETWORK_CHANGED.
        listen = "127.0.0.1:0"
        host = "127.0.0.1"
        network = ["--network", "host"]
    env = {
        **os.environ,
        "DATABASE_URL": (
            f"postgresql://{database['USER']}:{database['PASSWORD']}"
            f"@{host}:{database['PORT'] or 5432}/{database['NAME']}"
        ),
        "OTEL_LISTEN_ADDR": listen,
        "DJANGO_SECRET_KEY": settings.SECRET_KEY,
        "OPENROUTER_BASE_URL": (llm_url or "").replace("127.0.0.1", host),
        "OPENROUTER_API_KEY": "sk-test" if llm_url else "",
        "EVALS_ENABLED": "true" if llm_url else "false",
    }
    subprocess.run(
        [
            "docker",
            "run",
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
            while True:
                port = subprocess.run(
                    ["docker", "port", name, "4318/tcp"], capture_output=True, text=True
                )
                if port.returncode == 0 and port.stdout.strip():
                    address = port.stdout.strip()
                    break
                state = subprocess.check_output(
                    [
                        "docker",
                        "inspect",
                        "--format",
                        "{{.State.Status}} ({{.State.ExitCode}})",
                        name,
                    ],
                    text=True,
                ).strip()
                if state.startswith(("exited", "dead")) or time.monotonic() >= deadline:
                    raise RuntimeError(
                        f"Collector port unavailable: {state}: {port.stderr.strip()}"
                    )
                time.sleep(0.1)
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


def seed_trace_rows(project):
    if project.owner_id is None:
        project.owner = make_user()
        project.save(update_fields=["owner"])
    ProjectMembership.objects.get_or_create(project=project, user=project.owner)
    spans = list(Span.objects.filter(project=project).select_related("conversation"))
    records, scores = [], []
    for span in spans:
        record = {field.name: getattr(span, field.attname) for field in Span._meta.fields}
        record["capability_id"] = span.capability_id
        attrs = {**(span.usage or {}), **(span.attributes or {})}
        if span.conversation_id:
            attrs["gen_ai.conversation.id"] = span.conversation.external_id
        record["attributes"] = attrs
        records.append(record)
        for source_type, source_id, evaluation in (
            ("span", span.span_id, span.eval_attributes),
            (
                "trajectory",
                span.span_id if span.parent_span_id else span.trace_id,
                (span.eval_attributes or {}).get("trajectory", {}),
            ),
        ):
            if evaluation:
                scores.append(
                    {
                        "sourceType": source_type,
                        "sourceId": source_id,
                        "traceId": span.trace_id,
                        "rootSpanId": span.span_id,
                        "score": evaluation.get("score"),
                        "metricsJson": json.dumps(evaluation.get("metrics", {})),
                    }
                )
    otel_collector.ingest_spans(project.id, records)
    if scores:
        otel_collector.import_demo_state(project.id, scores, [])


def make_project(**kwargs):
    if "member" not in kwargs:
        kwargs["member"] = make_user()
    return create_project(**kwargs)


def make_connector(*args, **kwargs):
    if "project" not in kwargs:
        kwargs["project"] = make_project()
    return create_connector(*args, **kwargs)


def stored_spans(project):
    return list(otel_collector.iter_spans(project.pk))
