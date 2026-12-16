import json

import pytest

from overbae.models import AgentSubscription
from overbae.services.agents import triggers

from .conftest import GOOD_REPLY
from .otlp import Trace, score_history, trace_spans
from .stack import drain, drain_scoring

pytestmark = pytest.mark.covers("work-once")


@pytest.fixture
def project(cli, mcp_for, rest_for, sample_agent, worker, judges, trace_collector):
    cli.scan(sample_agent)
    cli.sync(sample_agent)
    key = cli.project_key(sample_agent)
    return mcp_for(key), rest_for(key), key


def test_scored_spans_trajectories_and_signal_events_are_not_duplicated(project, live_api, worker):
    mcp, rest, key = project
    project_id = mcp.project()["id"]
    headers = {"X-Project-Id": project_id}
    subscription = rest.request(
        "POST",
        "/api/agent-subscriptions/",
        json={
            "project": project_id,
            "name": "Tool failures",
            "source": "signal",
            "objective": "Inspect tool failures",
            "request_key": "tool-failure-trigger",
            "filters": {"signalType": "tool_errors"},
        },
    )
    subscription = AgentSubscription.objects.get(pk=subscription["id"])

    def signals():
        rest.request("POST", "/api.v1.SignalService/RunSignals", headers=headers, json={})
        return rest.request(
            "POST",
            "/api.v1.SignalService/ListSignalEvents",
            headers=headers,
            json={"signalType": "tool_errors"},
        )["events"]

    trace = Trace(mcp.capability("answer")["id"], GOOD_REPLY, tools=[True, False])
    trace.send(live_api.url, key)
    drain_scoring(worker)
    history = score_history(rest, project_id, trace)
    [event] = signals()
    assert event["traceId"] == trace.hex
    triggers.scan_signals(subscription)
    assert subscription.occurrences.get().source_id == event["id"]

    trace.send(live_api.url, key)
    trace.add_tool(True)
    trace.send(live_api.url, key)
    drain_scoring(worker)
    later = score_history(rest, project_id, trace)
    assert [row for row in later if row["source_id"] != trace.tools[-1][0].hex()] == history
    assert any(row["source_id"] == trace.tools[-1][0].hex() for row in later)
    spans = trace_spans(rest, project_id, trace)
    assert spans[trace.root_id.hex()]["eval_attributes"]["trajectory"]["span_count"] == 3
    assert [row["id"] for row in signals()] == [event["id"]]
    assert [row["id"] for row in signals()] == [event["id"]]
    subscription.refresh_from_db()
    triggers.scan_signals(subscription)
    assert subscription.occurrences.count() == 1


def test_cli_batch_lands_once_and_mcp_retains_all_sources(
    workshop, cli, sample_agent, worker, tmp_path
):
    paths = [tmp_path / "first.jsonl", tmp_path / "second.jsonl"]
    for index, path in enumerate(paths):
        path.write_text(json.dumps({"value": index}) + "\n")
    arguments = ["dataset", "upload", *(str(path) for path in paths), "--json"]
    uploaded = json.loads(cli.run(*arguments, cwd=sample_agent.repo))
    drain(worker)
    replay = json.loads(cli.run(*arguments, cwd=sample_agent.repo))
    assert replay["id"] == uploaded["id"]
    assert replay["transfer"]["id"] == uploaded["transfer"]["id"]
    inspected = workshop.call("inspect_dataset", {"dataset": uploaded["id"]})
    assert inspected["active"]["rows"] == 2
    assert inspected["cell_page"]["total"] == 1
    assert [source["filename"] for source in inspected["sources"]] == [path.name for path in paths]
    rows = workshop.call(
        "query_dataset",
        {"dataset": uploaded["id"], "sql": "SELECT value FROM t ORDER BY source_row"},
    )["rows"]
    assert rows == [{"value": 0}, {"value": 1}]
