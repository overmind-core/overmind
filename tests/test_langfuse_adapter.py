import json
from datetime import UTC, datetime, timedelta

import pytest
import time_machine

from collector import make_connector
from overbae.services.connectors.langfuse.adapter import LangfuseAdapter
from overbae.services.connectors.langfuse.client import LangFuseError

pytestmark = [pytest.mark.usefixtures("trace_collector"), pytest.mark.covers("vendor-connectors")]

_START = datetime(2026, 8, 19, 12, 0, tzinfo=UTC)


@pytest.fixture
def api(scripted, slept):
    api = scripted("https://cloud.langfuse.com")
    api.reply(json_body={"data": [], "meta": {}})
    return api


@pytest.fixture
def clock():
    with time_machine.travel(datetime.now(UTC).replace(microsecond=0), tick=False) as traveller:
        yield traveller


def _adapter(**config) -> LangfuseAdapter:
    return LangfuseAdapter(
        make_connector("langfuse", source_project_id="src", api_secret="sk", **config)
    )


def _walk(adapter, clock, max_pages=10):
    state: dict = {}
    pages = []
    for _ in range(max_pages):
        page = adapter.fetch_page(state)
        pages.append(page)
        if page.done:
            break
        state = page.next_state
        clock.shift(timedelta(seconds=2))
    return pages


def test_backfill_covers_every_window_while_the_clock_moves(api, clock):
    pages = _walk(_adapter(lookback_days=5), clock)

    assert len(pages) == 5
    assert pages[-1].done is True
    for earlier, later in zip(pages[:-1], pages[1:], strict=True):
        assert later.window_to == earlier.window_from


def test_backfill_pins_its_anchor_in_the_cursor(api, clock):
    pages = _walk(_adapter(lookback_days=5), clock)

    anchor = pages[0].next_state["backfill_anchor"]
    assert all(p.next_state.get("backfill_anchor") == anchor for p in pages[:-1])
    assert pages[0].window_to.isoformat() == anchor


def test_backfill_uses_the_configured_bounds(api):
    start = datetime(2026, 8, 1, 12, tzinfo=UTC)
    end = start + timedelta(days=1)
    page = _adapter(lookback_days=30, backfill_from=start, backfill_to=end).fetch_page({})

    assert page.window_from == start
    assert page.window_to == end


def test_count_and_discovery_prefer_explicit_bounds(api):
    api.steps.clear()
    api.reply(json_body={"data": [{"isRootObservation": True, "count_count": 7}]})
    api.reply(json_body={"data": []})
    start = datetime(2026, 8, 1, tzinfo=UTC)
    end = start + timedelta(days=3)
    adapter = _adapter()

    adapter.count(lookback_days=30, window_from=start, window_to=end)
    adapter.sample_units(lookback_days=30, window_from=start, window_to=end)

    query = json.loads(api.calls[0].params["query"])
    assert query["fromTimestamp"].startswith("2026-08-01T00:00:00")
    assert query["toTimestamp"].startswith("2026-08-04T00:00:00")
    for call in api.calls[1:]:
        assert call.params["fromStartTime"].startswith("2026-08-01T00:00:00")
        assert call.params["toStartTime"].startswith("2026-08-04T00:00:00")


def test_live_pagination_pins_its_window_and_resumes(api, clock):
    start = datetime.now(UTC)

    def observation(oid, trace):
        return {
            "id": oid,
            "traceId": trace,
            "type": "SPAN",
            "name": oid,
            "startTime": start.isoformat(),
            "isRootObservation": True,
        }

    api.steps.clear()
    api.reply(json_body={"data": [observation("one", "t1")], "meta": {"cursor": "cursor-1"}})
    api.reply(json_body={"data": [observation("one", "t1")], "meta": {}})
    api.reply(json_body={"data": [observation("two", "t2")], "meta": {}})
    api.reply(json_body={"data": [observation("two", "t2")], "meta": {}})
    adapter = _adapter(capability_mapping={"source": "metadata", "key": "capability"})

    clock.shift(timedelta(minutes=1))
    first = adapter.fetch_page({"mode": "live", "watermark": start.isoformat()})
    clock.shift(timedelta(minutes=1))
    second = adapter.fetch_page(first.next_state)

    assert first.done is False
    assert first.next_state["next_cursor"] == "cursor-1"
    assert second.done is True
    assert second.next_state == {"mode": "live", "watermark": first.window_to.isoformat()}
    pages = [c.params for c in api.calls if "traceId" not in c.params]
    assert {(p["fromStartTime"], p["toStartTime"]) for p in pages} == {
        (
            (start - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            (start + timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
    }
    assert pages[1]["cursor"] == "cursor-1"
    assert all(c.params["expandMetadata"] == "capability" for c in api.calls)


def test_sampling_stops_before_reading_the_full_window(api):
    root = {
        "id": "root",
        "traceId": "t1",
        "type": "SPAN",
        "isRootObservation": True,
        "startTime": _START.isoformat(),
    }
    api.steps.clear()
    api.reply(json_body={"data": [root], "meta": {"cursor": "more"}})
    api.reply(json_body={"data": [root], "meta": {}})
    adapter = _adapter()
    units = adapter.sample_units(lookback_days=1, limit=1)
    assert len(units) == 1
    assert not any(call.params.get("cursor") for call in api.calls)


def test_backfill_checkpoints_inside_a_dense_window(api, clock):
    start = datetime.now(UTC)
    root = {
        "id": "root",
        "traceId": "t1",
        "type": "SPAN",
        "isRootObservation": True,
        "startTime": start.isoformat(),
    }
    api.steps.clear()
    api.reply(json_body={"data": [{"isRootObservation": True, "count_count": 1}]})
    api.reply(json_body={"data": [root], "meta": {"cursor": "more"}})
    api.reply(json_body={"data": [root], "meta": {}})
    adapter = _adapter(lookback_days=1)
    page = adapter.fetch_page({})
    assert not page.done
    assert page.next_state["next_cursor"] == "more"
    assert not any(call.params.get("cursor") for call in api.calls)
    api.steps.clear()
    api.reply(json_body={"data": [], "meta": {}})
    clock.shift(timedelta(minutes=1))
    final = adapter.fetch_page(page.next_state)
    assert final.done
    assert (final.window_from, final.window_to) == (page.window_from, page.window_to)
    assert api.calls[-1].params["cursor"] == "more"


def test_rate_limited_sampling_returns_without_background_retry_waits(api):
    api.steps.clear()
    api.reply(429, text="throttled", headers={"Retry-After": "60"})
    with pytest.raises(LangFuseError):
        _adapter().sample_units(lookback_days=1)
    assert len(api.calls) == 1


def test_backfill_watermark_stops_at_its_bound(api, clock):
    start = datetime.now(UTC)
    late = (start + timedelta(hours=2)).isoformat()
    api.reply(
        json_body={
            "data": [{"id": "o1", "traceId": "t1", "startTime": late, "name": "n", "type": "SPAN"}],
            "meta": {},
        }
    )
    adapter = _adapter()
    page = adapter.fetch_page({})
    while not page.done:
        page = adapter.fetch_page(page.next_state)
    assert page.next_state["watermark"] == start.isoformat()


def test_backfill_watermark_compares_instants_across_formats(api, clock):
    observed = (datetime.now(UTC) - timedelta(hours=1)).replace(microsecond=900500)
    later = observed.isoformat()
    earlier = observed.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    observation = {"id": "o1", "traceId": "t1", "startTime": earlier, "name": "n", "type": "SPAN"}
    api.reply(json_body={"data": [observation], "meta": {}})
    page = _adapter().fetch_page({"mode": "backfill", "watermark": later})
    assert page.next_state["watermark"] == later


def test_a_server_without_v2_imports_through_v1_with_no_estimate(scripted, slept, clock):
    api = scripted("https://cloud.langfuse.com")
    missing = {"status": 404, "text": "not found"}
    row = {"id": "o1", "traceId": "t1", "type": "SPAN", "startTime": "2026-08-19T11:00:00Z"}
    api.reply(**missing)
    api.reply(**missing)
    api.reply(json_body={"data": [row], "meta": {"page": 1, "totalPages": 2}})
    api.reply(json_body={"name": "n", "observations": [row]})
    credential = make_connector("langfuse", source_project_id="src", api_secret="sk")
    credential.api_version = "unknown"
    adapter = LangfuseAdapter(credential)
    assert adapter.count(lookback_days=1) is None
    page = adapter.fetch_page({})
    assert [unit.external_trace_id for unit in page.units] == ["t1"]
    assert page.next_state["next_cursor"] == "2"
    assert page.next_state["progress"]["total"] is None


def test_preview_stops_when_a_page_adds_no_new_trace(scripted, slept):
    api = scripted("https://cloud.langfuse.com")
    row = {"id": "o1", "traceId": "t1", "type": "SPAN", "startTime": "2026-08-19T11:00:00Z"}
    api.reply(json_body={"data": [row], "meta": {"cursor": "a"}})
    api.reply(json_body={"data": [row], "meta": {}})
    api.reply(json_body={"data": [row], "meta": {"cursor": "b"}})
    api.reply(json_body={"data": [row], "meta": {}})
    assert len(_adapter().sample_units(lookback_days=1, limit=10)) == 1
    assert len(api.calls) == 4
