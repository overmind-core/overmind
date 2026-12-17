import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from agent_fixtures import decision_response
from django.db import close_old_connections
from django.utils import timezone
from mcp_fixtures import mcp_context

from overbae.models import AgentRun
from overbae.services.agents import objectives, reconciliation, runtime, tasks

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("recovery")]


def test_cyclic_provider_error_keeps_context_rejection_classifiable():
    wrapper, provider = RuntimeError("Transport wrapper"), RuntimeError("Provider rejection")
    wrapper.__cause__ = provider
    provider.__cause__ = wrapper
    provider.status_code = 400
    provider.body = {"code": "context_length_exceeded"}
    assert runtime.context_rejected(wrapper)
    provider.body = {"code": "invalid_request"}
    assert not runtime.context_rejected(wrapper)


def interrupted():
    ctx = mcp_context()
    task = tasks.submit_request(
        ctx.project, ctx.user, text="Inspect available agents", request_key="recover"
    )
    run = runtime.claim(task.pk)
    assert runtime.mark_calling(run)
    AgentRun.objects.filter(pk=run.pk).update(
        lease_until=timezone.now() - timedelta(seconds=1), recovery_after=timezone.now()
    )
    run.refresh_from_db()
    return task, run


def test_expired_call_cannot_be_bought_twice_before_reconciliation(fake_llm):
    task, run = interrupted()
    assert runtime.claim(task.pk) is None
    task.refresh_from_db()
    assert task.state == "blocked" and task.result["reason"] == "model_outcome_unknown"
    assert runtime.claim(task.pk) is None
    assert task.runs.get().pk == run.pk and not fake_llm.requests


def test_concurrent_recovery_admits_one_replacement_and_preserves_late_response(fake_llm):
    task, run = interrupted()

    def recover():
        close_old_connections()
        try:
            reconciliation.reconcile(run.pk)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(lambda _: recover(), range(2)))
    replacement = task.runs.get(replacement_of=run)
    assert task.runs.count() == 2
    assert not runtime.accept(
        run, decision_response(operation="finish", text="Late answer"), {"response_cost": 0.02}
    )
    runtime.apply(run)
    run.refresh_from_db()
    assert (
        json.loads(run.packet["late_response"]["tool_calls"][0]["function"]["arguments"])["text"]
        == "Late answer"
        and run.usage["response_cost"] == 0.02
    )
    assert not run.response
    assert not hasattr(run, "action")
    claimed = runtime.claim(task.pk)
    assert claimed.pk == replacement.pk and runtime.mark_calling(claimed)
    AgentRun.objects.filter(pk=replacement.pk).update(
        lease_until=timezone.now() - timedelta(seconds=1)
    )
    reconciliation.reconcile(replacement.pk)
    task.refresh_from_db()
    assert task.state == "blocked" and task.result["reason"] == "decision_recovery_exhausted"
    assert task.runs.count() == 2 and not fake_llm.requests


def test_retained_answer_is_applied_once_without_a_new_call(fake_llm):
    task, run = interrupted()
    assert runtime.accept(
        run,
        decision_response(operation="finish", text="No action requested"),
        {"response_cost": 0.01},
    )
    reconciliation.reconcile(run.pk)
    reconciliation.reconcile(run.pk)
    run.refresh_from_db()
    task.refresh_from_db()
    objective = task.objective_record
    assert run.action.operation == "finish"
    assert objective.state == "completed" and objective.outcome == "achieved"
    assert task.runs.count() == 1 and not fake_llm.requests
    event = objectives.record_input(
        objective, task=task, key="late", kind="native_settled", payload={"late": True}
    )
    assert objectives.admit_episode(objective, input_event=event) is None
    assert objective.tasks.count() == 1


def test_late_malformed_provider_answer_is_retained_without_decoding_or_dispatch(fake_llm):
    ctx = mcp_context()
    task = tasks.submit_request(ctx.project, ctx.user, text="Inspect", request_key="late-wire")

    def expire():
        close_old_connections()
        try:
            run = task.runs.get()
            AgentRun.objects.filter(pk=run.pk).update(
                lease_until=timezone.now() - timedelta(seconds=1), recovery_after=timezone.now()
            )
            reconciliation.reconcile(run.pk)
        finally:
            close_old_connections()

    def answer(request):
        with ThreadPoolExecutor(max_workers=1) as worker:
            worker.submit(expire).result()
        return "A late answer that is not JSON"

    fake_llm.on(lambda request: request.is_agent_turn, answer)
    runtime.advance(task.pk)
    original = task.runs.get(replacement_of__isnull=True)
    assert original.packet["late_response"] == "A late answer that is not JSON"
    assert not original.response and not hasattr(original, "action")
    assert task.runs.count() == 2 and len(fake_llm.requests) == 1


def test_recovery_rechecks_authority_after_inspection(fake_llm):
    task, run = interrupted()
    claimed = reconciliation.claim(run.pk)
    objectives.control(
        task.project,
        task.created_by,
        task.objective_record_id,
        "pause",
        expected_revision=1,
        request_key="pause",
    )
    assert reconciliation.commit(claimed, {"disposition": "missing_provider_request_id"}) is None
    run.refresh_from_db()
    assert run.state == "superseded" and task.runs.count() == 1
    assert not fake_llm.requests


def test_stale_prepared_packet_cannot_buy_a_call(fake_llm):
    ctx = mcp_context()
    task = tasks.submit_request(ctx.project, ctx.user, text="Inspect", request_key="stale")
    run = runtime.claim(task.pk)
    task.version += 1
    task.save(update_fields=["version"])
    assert not runtime.mark_calling(run)
    run.refresh_from_db()
    assert run.call_started_at is None and not run.packet.get("spend_hold")
    assert not fake_llm.requests


def test_reclaimed_decision_discards_the_old_attempts_metrics(fake_llm):
    ctx = mcp_context()
    task = tasks.submit_request(ctx.project, ctx.user, text="Inspect", request_key="stale-attempt")
    run = runtime.claim(task.pk)
    run.call_metrics["preparation"]["file_bytes"] = 77
    run.lease_until = timezone.now() - timedelta(seconds=1)
    run.save(update_fields=["lease_until", "call_metrics"])
    replacement = runtime.claim(task.pk)
    assert replacement.pk == run.pk and replacement.epoch != run.epoch
    assert not runtime.mark_calling(run)
    assert runtime.mark_calling(replacement)
    replacement.refresh_from_db()
    assert "file_bytes" not in replacement.call_metrics["preparation"]
    assert not fake_llm.requests


def test_recovery_cannot_replace_a_live_prepared_worker(fake_llm):
    ctx = mcp_context()
    task = tasks.submit_request(ctx.project, ctx.user, text="Inspect", request_key="live")
    run = runtime.claim(task.pk)
    assert reconciliation.claim(run.pk) is None
    assert runtime.mark_calling(run)
    assert reconciliation.claim(run.pk) is None
    assert task.runs.count() == 1


def test_schema_correction_preserves_consumed_unknown_replacement(fake_llm):
    task, run = interrupted()
    reconciliation.reconcile(run.pk)
    replacement = runtime.claim(task.pk)
    assert runtime.mark_calling(replacement)
    replacement.refresh_from_db()
    replacement.state = "invalid_response"
    replacement.save(update_fields=["state"])
    correction = runtime.claim(task.pk)
    assert runtime.mark_calling(correction)
    AgentRun.objects.filter(pk=correction.pk).update(
        lease_until=timezone.now() - timedelta(seconds=1)
    )
    reconciliation.reconcile(correction.pk)
    task.refresh_from_db()
    assert task.state == "blocked" and task.result["reason"] == "decision_recovery_exhausted"
    assert task.runs.count() == 3


def test_late_answer_survives_temporary_unknown_block(fake_llm):
    task, run = interrupted()
    claimed = reconciliation.claim(run.pk)
    task.state = "blocked"
    task.result = {"reason": "model_outcome_unknown"}
    task.save(update_fields=["state", "result"])
    assert runtime.accept(run, decision_response(operation="finish", text="Recovered"), {})
    recovered = reconciliation.commit(claimed, None)
    runtime.apply(AgentRun.objects.get(pk=recovered))
    task.refresh_from_db()
    assert task.state == "succeeded" and task.runs.count() == 1
