import json
import uuid
from collections import Counter

import pytest

from overbae.jobs import enqueue
from overbae.tasks.finetuning import collect_training_evidence

from .conftest import GOOD_REPLY
from .otlp import Trace, score_history, trace_spans
from .stack import drain, drain_scoring

pytestmark = pytest.mark.covers("recovery")


def test_evidence_collection_for_a_missing_training_job_stops(worker, fake_modal):
    enqueue(collect_training_evidence, uuid.uuid4())
    drain(worker)
    assert not fake_modal.log


@pytest.fixture
def project(cli, mcp_for, rest_for, sample_agent, worker, judges, trace_collector):
    cli.scan(sample_agent)
    cli.sync(sample_agent)
    key = cli.project_key(sample_agent)
    return mcp_for(key), rest_for(key), key


def test_a_failing_judge_is_tried_three_times_then_scored_with_errors(
    project, live_api, worker, fake_llm
):
    mcp, rest, key = project
    project_id = mcp.project()["id"]
    fake_llm.fail(lambda request: request.url.rstrip("/").endswith("/systemone"))

    def attempts():
        return Counter(
            json.dumps(request.body, sort_keys=True)
            for request in fake_llm.requests
            if request.url.rstrip("/").endswith("/systemone")
        )

    trace = Trace(mcp.capability("answer")["id"], GOOD_REPLY, tools=[True])
    trace.send(live_api.url, key)
    drain_scoring(worker)
    judged = attempts()
    assert judged and set(judged.values()) == {3}

    root = trace_spans(rest, project_id, trace)[trace.root_id.hex()]
    attributes = root["eval_attributes"]
    assert {m["error"] for m in attributes["metrics"].values() if m["type"] == "llm"} == {
        "scoring failed after 3 attempts"
    }
    path_judge = attributes["trajectory"]["metrics"]["path_judge"]
    assert path_judge["error"] == "scoring failed after 3 attempts"
    assert {row["source_type"] for row in score_history(rest, project_id, trace)} == {
        "span",
        "trajectory",
    }

    trace.send(live_api.url, key)
    trace.add_tool(True)
    trace.send(live_api.url, key)
    drain_scoring(worker)
    later = attempts()
    assert all(later[evidence] == count for evidence, count in judged.items())
