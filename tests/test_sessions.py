"""Sessions: the traces that share one conversation ID, as the collector groups them."""

from __future__ import annotations

import pytest
from factories import make_capability, make_project, make_span

from collector import make_connector, store_spans, stored_spans
from overbae.models import ConnectorCredential
from overbae.services import otel_collector
from overbae.tasks import connector_sync

pytestmark = [pytest.mark.usefixtures("trace_collector"), pytest.mark.covers("otlp-ingest")]


def _trace(project, conversation, *, start=1_000, capability=None, evaluation=None) -> list:
    attributes = {"conversation.id": conversation}
    root = make_span(
        project,
        capability=capability,
        start_ns=start,
        end_time_ns=start + 1_000,
        attributes=dict(attributes),
        eval_attributes=evaluation or {},
    )
    child = make_span(
        project,
        trace_id=root.trace_id,
        parent_span_id=root.span_id,
        start_ns=start + 500,
        end_time_ns=start + 900,
        attributes={**attributes, "genai.total_tokens": 10, "genai.cost": 0.01},
    )
    return [root, child]


def test_a_session_sums_its_traces_in_its_own_project_only():
    project, other = make_project(), make_project()
    capability = make_capability(project)
    store_spans(
        project,
        *_trace(
            project,
            "shared",
            capability=capability,
            evaluation={"score": 0.9, "metrics": {}, "trajectory": {"score": 0.2}},
        ),
        *_trace(project, "shared", start=2_000, evaluation={"score": 0.4, "metrics": {}}),
        *_trace(project, "quiet"),
        make_span(project),
    )
    store_spans(other, *_trace(other, "shared"))

    sessions = {row["conversationId"]: row for row in otel_collector.list_sessions(project.pk)}

    assert set(sessions) == {"shared", "quiet"}
    shared = sessions["shared"]
    assert shared["capabilityId"] == str(capability.pk)
    assert (int(shared["traceCount"]), int(shared["spanCount"])) == (2, 4)
    assert (int(shared["startTimeNs"]), int(shared["endTimeNs"])) == (1_000, 3_000)
    assert int(shared["usage"]["totalTokens"]) == 20
    assert shared["usage"]["totalCost"] == pytest.approx(0.02)
    # A trace counts with its trajectory's score, else with its root's.
    assert shared["score"] == pytest.approx(0.3)
    assert "score" not in sessions["quiet"]
    (found,) = otel_collector.list_sessions(other.pk, conversation_id="shared")
    assert int(found["traceCount"]) == 1


def test_a_session_lists_a_trace_whose_root_does_not_name_it():
    project = make_project()
    root, child = _trace(project, "deep")
    root.attributes = {}
    # Older SDK builds send this key.
    child.attributes = {"overmind.conversation.id": "deep"}
    store_spans(project, root, child)
    (session,) = otel_collector.list_sessions(project.pk, conversation_id="deep")
    assert int(session["traceCount"]) == 1
    page = otel_collector.list_trace_page(project.pk, filters={"session": "deep"})
    assert [row["span"]["spanId"] for row in page["rows"]] == [root.span_id]


def test_an_imported_langfuse_session_groups_its_traces(scripted, slept):
    api = scripted("https://cloud.langfuse.com")
    credential = make_connector("langfuse", api_secret="sk")
    ConnectorCredential.objects.filter(pk=credential.pk).update(
        sync_cursor={"mode": "live"}, sync_status=ConnectorCredential.SyncStatus.LIVE
    )
    observations = [
        {
            "id": f"lf-{i}",
            "traceId": f"lf-{i}",
            "type": "SPAN",
            "name": f"t{i}",
            "startTime": "2026-07-01T00:00:00Z",
            "sessionId": "lf-sess",
            "isRootObservation": True,
        }
        for i in range(2)
    ]
    api.reply(json_body={"data": observations, "meta": {}})
    api.reply(json_body={"data": observations, "meta": {}})

    connector_sync.sync_connector_chunk(str(credential.pk))

    (session,) = otel_collector.list_sessions(credential.project_id, conversation_id="lf-sess")
    assert int(session["traceCount"]) == 2
    spans = stored_spans(credential.project)
    assert len(spans) == 2
    assert all(span.attributes["gen_ai.conversation.id"] == "lf-sess" for span in spans)
    assert all(span.service_name.startswith("langfuse/") for span in spans)
