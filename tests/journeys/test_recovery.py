import json
import multiprocessing
import os
import uuid
from collections import Counter

import pytest
import redis

from overbae.celery import app
from overbae.tasks.research import reconcile
from overbae.tasks.utils.task_lock import acquire_task_lock, with_task_lock

from .conftest import GOOD_REPLY
from .otlp import Trace, score_history, trace_spans
from .stack import drain, drain_scoring, settle

pytestmark = pytest.mark.covers("recovery")


def test_research_reconciliation_skips_an_overlapping_scheduler_tick(settings):
    settings.CELERY_BROKER_URL = os.environ["TEST_REDIS_URL"]
    with acquire_task_lock("research_reconcile", timeout=60, renew=True) as held:
        assert held
        assert reconcile() == {"status": "skipped", "reason": "previous_task_still_running"}


def test_evidence_collection_for_a_missing_training_job_stops(worker, fake_modal):
    app.send_task("overbae.tasks.finetuning.collect_training_evidence", args=[str(uuid.uuid4())])
    drain(worker)
    assert not fake_modal.log


def test_a_task_lock_expires_on_its_timeout_and_releases_after_the_task(settings):
    settings.CELERY_BROKER_URL = os.environ["TEST_REDIS_URL"]
    client = redis.from_url(os.environ["TEST_REDIS_URL"])
    key = "celery:lock:journey_expiring_lock"
    client.delete(key)

    @with_task_lock(lock_name="journey_expiring_lock", timeout=7)
    def held_ttl():
        return client.ttl(key)

    assert 0 < held_ttl() <= 7
    assert client.ttl(key) == -2


def _hold_and_die(name: str) -> None:
    with acquire_task_lock(name, timeout=2, renew=True):
        os._exit(0)


def _server_ms(client) -> int:
    seconds, microseconds = client.time()
    return seconds * 1000 + microseconds // 1000


def test_a_renewed_lock_holds_while_its_holder_runs_and_frees_soon_after_it_dies(settings, worker):
    settings.CELERY_BROKER_URL = os.environ["TEST_REDIS_URL"]
    name = "journey_renewed_lock"
    client = redis.from_url(os.environ["TEST_REDIS_URL"])
    key = f"celery:lock:{name}"
    client.delete(key)

    with acquire_task_lock(name, timeout=2, renew=True) as held:
        assert held
        first_expiry = client.pexpiretime(key)
        settle(worker, lambda: _server_ms(client) > first_expiry, timeout=10)
        with acquire_task_lock(name, timeout=2) as rival:
            assert not rival
    with acquire_task_lock(name, timeout=2) as after_release:
        assert after_release

    killed = multiprocessing.get_context("fork").Process(target=_hold_and_die, args=(name,))
    killed.start()
    killed.join(10)
    with acquire_task_lock(name, timeout=2) as while_dead_lease_runs:
        assert not while_dead_lease_runs
    settle(worker, lambda: not client.exists(key), timeout=5)
    with acquire_task_lock(name, timeout=2) as after_lease:
        assert after_lease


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
