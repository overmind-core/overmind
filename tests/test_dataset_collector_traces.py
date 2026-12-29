"""Creating and landing trace datasets when traces live in the OTel collector."""

from __future__ import annotations

import json
import uuid

import httpx
import pytest
from django.test import override_settings
from factories import make_project, make_user

from overbae.models import Capability, Dataset, ProjectMembership
from overbae.services import otel_collector
from overbae.services.datasets import land, selection
from overbae.tasks.connector_sync import upsert_spans

pytestmark = [pytest.mark.django_db, pytest.mark.covers("data-logic")]

COLLECTOR = "http://collector.test"


def _json_response(body: dict, status: int = 200) -> tuple[int, dict, bytes]:
    return (status, {"content-type": "application/json"}, json.dumps(body).encode())


def _chat_span(trace_id: str) -> dict:
    def message(role, text):
        return json.dumps([{"role": role, "parts": [{"type": "text", "content": text}]}])

    return {
        "spanId": trace_id[:16],
        "traceId": trace_id,
        "name": "answer",
        "startTimeNs": "1700000000000000000",
        "endTimeNs": "1700000001000000000",
        "attributes": {
            "gen_ai.input.messages": message("user", "hi"),
            "gen_ai.output.messages": message("assistant", trace_id),
        },
        "spanType": "llm_call",
    }


@override_settings(OTEL_URL=COLLECTOR)
def test_a_large_import_continues_where_the_last_answer_stopped(scripted):
    project = make_project(member=make_user())
    ids = [uuid.uuid4().hex for _ in range(5)]
    missing = uuid.uuid4().hex
    asked = [*ids[:3], missing, *ids[3:]]

    def answer(call):
        covered = call.json["traceIds"][:2]
        spans = [_chat_span(tid) for tid in covered if tid != missing]
        return _json_response({"spans": spans, "idsRead": len(covered)})

    api = scripted(COLLECTOR).then(answer)

    done: list[int] = []
    rows = land.iter_trace_rows(project.id, asked, on_progress=done.append)
    first = next(rows)
    # The next answer is not read before the rows of this one are used.
    assert len(api.calls) == 1
    landed = [first, *rows]

    assert [row["trace_id"] for row in landed] == ids
    assert [row["messages"][-1]["content"] for row in landed] == ids
    assert [call.json["traceIds"] for call in api.calls] == [asked, asked[2:], asked[4:]]
    assert done == [len(asked)]


@override_settings(OTEL_URL=COLLECTOR)
def test_filter_selection_translates_filters_exclusions_limit_and_pagination(scripted):
    user = make_user()
    project = make_project(owner=user)
    ProjectMembership.objects.get_or_create(project=project, user=user)
    capability = Capability.objects.create(project=project, name="A", slug="a")
    t1, t2, t3 = uuid.uuid4().hex, uuid.uuid4().hex, uuid.uuid4().hex

    def handle(call):
        if call.url.endswith("/ListTraces"):
            return _json_response(
                {"rows": [{"span": {"traceId": t1}}], "totalCount": "9", "traceCount": "3"}
            )
        if not call.json["pageToken"]:
            return _json_response({"traceIds": [t1], "nextPageToken": "2"})
        return _json_response({"traceIds": [t3]})

    api = scripted(COLLECTOR).then(handle)

    source = selection.TraceSource.parse(
        {
            "filters": {
                "has_error": "true",
                "received_at__gte": "2026-12-01T00:00:00Z",
                "model": "openai/gpt-5-mini",
            },
            "search": "agent",
            "ordering": "duration_ns",
            "exclude_trace_ids": [t2],
            "limit": 2,
        }
    )
    assert source.count(project.id) == 2
    (counted,) = api.calls
    list_body = counted.json
    assert list_body["excludeTraceIds"] == [t2]
    assert list_body["hasError"] is True
    assert list_body["model"] == "openai/gpt-5-mini"
    assert list_body["nameContains"] == "agent"
    assert list_body["orderBy"] == "ORDER_FIELD_DURATION"
    assert list_body["ascending"] is True
    assert int(list_body["receivedAtMsGte"]) > 0
    assert "startTimeNsGte" not in list_body

    assert list(source.iter_trace_ids(project.id)) == [t1, t3]
    assert [call.json["pageSize"] for call in api.calls[1:]] == [2, 1]

    by_capability = selection.TraceSource.parse(
        {"filters": {"capability": str(capability.id), "unbound": "false", "kind": "3"}}
    )
    assert by_capability.count(project.id) == 3
    list_body = api.calls[-1].json
    assert list_body["capabilityId"] == str(capability.id)
    assert (list_body["allSpans"], list_body["unboundOnly"], list_body["spanKind"]) == (
        True,
        False,
        3,
    )
    assert list(by_capability.iter_trace_ids(project.id)) == [t1, t3]

    other_project = selection.TraceSource.parse({"filters": {"project": str(uuid.uuid4())}})
    assert other_project.count(project.id) == 0

    with pytest.raises(selection.TraceSourceError):
        selection.TraceSource.parse({"filters": {"received_at__gte": "yesterday"}}).count(
            project.id
        )


@override_settings(OTEL_URL=COLLECTOR)
def test_collector_errors_surface_as_trace_source_and_land_errors(scripted):
    project = make_project()
    scripted(COLLECTOR).fail(httpx.ConnectError("collector down"))

    source = selection.TraceSource.parse({"trace_ids": [uuid.uuid4().hex]})
    with pytest.raises(selection.TraceSourceError, match="unreachable"):
        source.count(project.id)

    dataset = Dataset.objects.create(project=project, name="broken")
    with pytest.raises(land.LandError, match="unreachable"):
        land.land_traces(dataset, {"trace_ids": [uuid.uuid4().hex]})


@override_settings(OTEL_URL=COLLECTOR)
def test_a_collector_that_asks_for_another_try_is_no_incident(scripted, caplog):
    project = make_project(member=make_user())
    wait = "The earlier traces of this project are being moved. Try again later."
    api = scripted(COLLECTOR).reply(503, json_body={"code": "unavailable", "message": wait})
    api.reply(500, text="broken")
    source = selection.TraceSource.parse({"filters": {"has_error": "true"}})
    with pytest.raises(selection.TraceSourceError, match=wait):
        source.count(project.id)
    with pytest.raises(selection.TraceSourceError, match="HTTP 500"):
        source.count(project.id)
    collector = [r.levelname for r in caplog.records if r.name.endswith("otel_collector")]
    assert collector == ["WARNING", "ERROR"]


@override_settings(OTEL_URL=COLLECTOR)
def test_a_trace_without_a_root_says_why_it_has_no_score(scripted):
    project = make_project(member=make_user())
    spans = [
        {"spanId": name, "traceId": "t", "parentSpanId": parent, "startTimeNs": str(start)}
        for name, parent, start in (("child", "top", 1), ("top", "gone", 2), ("late", "gone", 3))
    ]
    reason = {"traceId": "t", "sourceId": "t", "sourceType": "trajectory", "reason": "No root."}
    api = scripted(COLLECTOR)
    api.reply(json_body={"spans": spans, "scores": [reason], "idsRead": 1})
    found = otel_collector.fetch_traces(project.id, ["t"])["t"]
    said = {span.span_id: (span.eval_attributes or {}).get("trajectory") for span in found}
    assert said["top"]["reason"] == "No root." and not (said["child"] or said["late"])


@override_settings(OTEL_URL=COLLECTOR)
def test_an_import_waits_until_its_last_export_is_stored(scripted, slept):
    project = make_project(member=make_user())
    api = scripted(COLLECTOR)
    for receipt in ("7", "8"):
        api.reply(json_body={}, headers={"x-overmind-receipt": receipt})
    api.reply(503).reply(json_body={})
    upsert_spans(
        project,
        [
            {"span_id": f"{n:016x}", "trace_id": f"{n:032x}", "start_time_ns": 1, "end_time_ns": 2}
            for n in range(501)
        ],
    )
    assert [call.headers.get("x-overmind-after") for call in api.calls] == [None, None, "8", "8"]
