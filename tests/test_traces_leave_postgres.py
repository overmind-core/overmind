"""Traces that Postgres still holds move to the collector before their tables may go."""

import time
import uuid

import pytest
from django.core.management import CommandError, call_command
from django.db.migrations.executor import MigrationExecutor
from django.test import override_settings
from django.utils import timezone
from factories import make_project, make_user
from migration_replay import scratch_database

from collector import collector_server
from overbae.models import Capability, TraceDay
from overbae.services import otel_collector
from overbae.services.trace_usage import trace_receipt, trace_totals

pytestmark = pytest.mark.covers("migrations")

BEFORE = [("overbae", "0098_drop_celery_state")]
AFTER = [("overbae", "0099_traces_in_the_collector")]


def _hold_traces(apps):
    """One scored trace of a session, with a signal, as the old release wrote them."""

    def create(model, **fields):
        return apps.get_model("overbae", model).objects.create(**fields)

    project = make_project(member=make_user())
    capability = create("Capability", project_id=project.pk, name="Triage", slug="triage")
    conversation = create("Conversation", project_id=project.pk, external_id="conv-1")
    common = {
        "project_id": project.pk,
        "trace_id": "a" * 32,
        "capability_id": capability.pk,
        "conversation_id": conversation.pk,
    }
    create(
        "Span",
        span_id="1" * 16,
        name="run",
        span_type="entry_point",
        start_time_ns=1_000,
        end_time_ns=9_000,
        attributes={"overmind.input": "Refund order 42"},
        eval_attributes={
            "score": 0.9,
            "metrics": {"Tone": {"type": "llm", "score": 0.9, "reason": "Polite."}},
            "trajectory": {"score": 0.7, "span_count": 2, "metrics": {}},
        },
        feedback_score={"correctness": 1.0},
        **common,
    )
    create(
        "Span",
        span_id="2" * 16,
        parent_span_id="1" * 16,
        name="chat",
        start_time_ns=2_000,
        end_time_ns=3_000,
        usage={"genai.total_tokens": 12},
        **common,
    )
    create(
        "SignalEvent",
        project_id=project.pk,
        signal_type="errors",
        trace_id="a" * 32,
        message="1 of 2 spans errored",
        dedupe_key="errors:1",
    )
    create("SignalSubscription", project_id=project.pk, signal_type="errors", enabled=False)
    create(
        "ContextNode",
        project_id=project.pk,
        kind="span",
        object_id="1" * 16,
        label="run",
        fingerprint="f",
        generation=1,
        observed_at=timezone.now(),
    )
    return project.pk, capability.pk


def _tables(database) -> set[str]:
    return set(database.introspection.table_names())


def test_the_collector_copies_every_trace_before_the_tables_go(django_db_blocker):
    with scratch_database(django_db_blocker) as database:
        executor = MigrationExecutor(database)
        project_id, capability_id = _hold_traces(executor.migrate(BEFORE).apps)
        executor = MigrationExecutor(database)
        apps = executor.migrate(AFTER).apps
        assert "overbae_span" in _tables(database)
        assert not apps.get_model("overbae", "ContextNode").objects.exists()
        # The columns that stay for the old release do not stop a new row.
        Capability.objects.create(project_id=project_id, name="New", slug="new")
        with pytest.raises(CommandError, match="has not started"):
            call_command("drop_postgres_traces", drop=True)

        with collector_server() as url, override_settings(OTEL_URL=url):
            _wait_for(database, spans=2)
            root, child = otel_collector.fetch_traces(project_id, ["a" * 32])["a" * 32]
            assert (root.name, root.capability_id) == ("run", capability_id)
            assert root.attributes["overmind.input"] == "Refund order 42"
            assert root.attributes["overmind.feedback.correctness"] == 1.0
            assert root.eval_attributes["score"] == 0.9
            assert root.eval_attributes["metrics"]["Tone"]["reason"] == "Polite."
            assert root.eval_attributes["trajectory"]["score"] == 0.7
            assert child.parent_span_id == root.span_id
            assert trace_totals(trace_receipt([root, child]))["total_tokens"] == 12
            (session,) = otel_collector.list_sessions(project_id)
            assert session["conversationId"] == "conv-1"
            events = otel_collector.list_signal_events(project_id, pageSize=10)["events"]
            assert [event["message"] for event in events] == ["1 of 2 spans errored"]
            day = TraceDay.objects.get(project_id=project_id)
            assert (day.spans, day.traces) == (2, 1)

        with database.cursor() as cursor:
            # The old release wrote once more after the copy.
            cursor.execute(
                "CREATE TEMPORARY TABLE late AS SELECT * FROM overbae_span WHERE name = 'chat'"
            )
            cursor.execute("UPDATE late SET span_id = %s", [uuid.uuid4().hex[:16]])
            cursor.execute("INSERT INTO overbae_span SELECT * FROM late")
        with pytest.raises(CommandError, match=f"{project_id}: 3 spans here, 2 copied"):
            call_command("drop_postgres_traces", drop=True)
        # The next start of the collector copies it too.
        with collector_server():
            _wait_for(database, spans=3)
        call_command("drop_postgres_traces")
        assert "overbae_span" in _tables(database)
        call_command("drop_postgres_traces", drop=True)
        assert not _tables(database) & {
            "overbae_span",
            "overbae_conversation",
            "overbae_signalevent",
            "overbae_signalsubscription",
            "overbae_spanbackfill",
        }
        assert Capability.objects.get(pk=capability_id).name == "Triage"


def _wait_for(database, spans: int) -> None:
    """Until the collector's receipt counts this many spans."""
    deadline = time.monotonic() + 30
    copied = None
    while copied != spans:
        assert time.monotonic() < deadline, f"the collector copied {copied} spans"
        time.sleep(0.2)
        if "overbae_spanbackfill" in _tables(database):
            with database.cursor() as cursor:
                cursor.execute("SELECT sum(spans) FROM overbae_spanbackfill")
                copied = cursor.fetchone()[0]
