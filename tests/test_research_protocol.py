import io
import json
import time
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
from threading import Event, Lock
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import modal
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection, transaction
from django.utils import timezone
from test_experiment_engine import checkpoint_schema as checkpoint_schema
from test_experiment_engine import flow, investigating
from test_research_experiments import setup_experiment
from test_research_team import assignment, invoke, specialist

from overbae.core.errors import InputValidationError
from overbae.models import (
    BillingTelemetry,
    ContextSnapshot,
    DataPartitionPlan,
    ExperimentExecution,
    FinetuningJob,
    NativeEvaluationPlan,
    ProjectMembership,
    ResearchAction,
    ResearchAgent,
    ResearchAssignment,
    ResearchEvent,
    ResearchExperiment,
)
from overbae.services import (
    context_graph,
    experiment_conversation,
    experiment_dispatch,
    experiment_engine,
    experiment_research,
    research,
    research_acceptance,
    research_agent,
    research_experiments,
    research_orchestration,
    research_team,
    research_tools,
    research_workspace,
)
from overbae.services.datasets import partition_plans, rows, store
from overbae.services.research_contract import Artifact, Finish
from tests.fakes.llm import tool_call

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("state-machines")]

SPLIT_STAGE = {
    "operation": "stage",
    "id": "split",
    "kind": "split",
    "inputs": {"data": "data_0"},
    "settings": {
        "name": "Named split",
        "seed": 37,
        "fractions": {"train": 0.8, "development": 0.2},
    },
}


@pytest.mark.parametrize("execution_requested", [False, True])
def test_definition_completion_is_reviewed_against_the_request_and_never_executes(
    execution_requested, fake_llm
):
    experiment, user, _ = setup_experiment()
    instructions = "Execute the partition" if execution_requested else "Draft the partition only"
    work = research_experiments.start(
        experiment, user, revision=1, request_key="definition", budget={}, instructions=instructions
    )
    lead = work.agents.get(parent__isnull=True)
    invoke(lead, "experiment", SPLIT_STAGE)
    # The definition is retained when it is first asked for, as its author's artifact.
    candidate = research_experiments.definition(work)
    assert candidate.agent_id == lead.pk
    # Delivered as outputs, the same flow would have to run first.
    with pytest.raises(InputValidationError, match="Execute the current saved flow"):
        research_experiments.require_delivery(work, [], "outputs")
    inspection = invoke(lead, "review", {"operation": "definition"})
    assert inspection.result["artifact"] == str(candidate.pk)
    assert [stage["id"] for stage in inspection.result["before"]["stages"]] == ["data_0"]
    assert inspection.result["after"]["outputs"] == {
        "split_train": "split.train",
        "split_development": "split.development",
    }
    assert not lead.actions.filter(tool__in=["workspace", "workspace_lease", "model"]).exists()

    def assess(request):
        packet = json.loads(request.messages[-1]["content"])["evidence"]
        assert packet["working_brief"]["task"]["instructions"] == instructions
        assert packet["definition"]["artifact"] == str(candidate.pk)
        assert packet["definition"]["after"]["outputs"]
        return json.dumps(
            {
                "answers": {
                    name: {
                        "choice": "fail" if execution_requested else "pass",
                        "reasoning": "Checked the exact requested scope and definition",
                    }
                    for name in ("record_fidelity", "deliverable_coverage", "task_semantics")
                }
            }
        )

    fake_llm.on(lambda request: not request.body.get("tools"), assess)
    completion = {
        "outcome": "completed",
        "delivery": "definition",
        "summary": "Saved the partition definition without executing it",
    }
    finished = invoke(lead, "finish", completion)
    work.refresh_from_db()
    if execution_requested:
        assert finished.result["accepted"] is False
        assert work.state == "running"
    else:
        assert work.state == "completed"
    assert work.agents.count() == 1
    assert not experiment_dispatch.owned(work).exists()
    assert not DataPartitionPlan.objects.filter(project=experiment.project).exists()
    assert not FinetuningJob.objects.filter(project=experiment.project).exists()


@pytest.mark.covers("lineage")
@pytest.mark.parametrize("format", ["jsonl", "parquet"])
@pytest.mark.parametrize("fault", [None, "changed", "missing", "reordered"])
def test_native_data_review_reloads_every_record_without_model_or_workspace(
    format, fault, fake_llm
):
    experiment, user, dataset = setup_experiment()
    source = dataset.active_cell
    # An adaptive investigation: its evaluator's handoff runs the same native check.
    work = research.create(
        experiment.project,
        user=user,
        request_key="verify-export",
        objective="Verify the retained export",
        task={"deliverable": "A verified export"},
        context_roots=[f"cell:{source.pk}"],
        budget={},
    )
    lead = work.agents.get(parent__isnull=True)
    exported = list(store.iter_rows(rows.frame_path(source)))
    if fault == "changed":
        exported[-1]["input"] = "wrong value"
    elif fault == "missing":
        exported.pop()
    elif fault == "reordered":
        exported.reverse()
    if format == "jsonl":
        data = b"".join((json.dumps(row) + "\n").encode() for row in exported)
    else:
        buffer = pa.BufferOutputStream()
        pq.write_table(pa.Table.from_pylist(exported), buffer)
        data = buffer.getvalue().to_pybytes()
    creation = research.claim(lead, "output", "platform", {"name": "export_data"})
    artifact = research.retain(
        creation,
        Artifact(
            kind="data",
            path=f"output.{format}",
            title="Retained output",
            metadata={"cell": str(source.pk), "fingerprint": source.fingerprint, "format": format},
        ),
        data,
    )
    action = research.claim(
        lead, "verify", "review", {"operation": "data", "artifact": str(artifact.pk)}
    )
    checked = research_tools.invoke(action)
    assert checked["accepted"] is (fault is None)
    assert checked["subject"] == {"artifact": str(artifact.pk), "sha256": artifact.sha256}
    assert checked["source"]["fingerprint"] == source.fingerprint
    assert bool(checked["first_mismatched_indices"]) is (fault is not None)
    research.complete(action, checked, cost=0)
    invoke(lead, "review", {"operation": "data", "artifact": str(artifact.pk)})
    lead.messages = research_agent.messages(lead)
    lead.save(update_fields=["messages"])
    lead.refresh_from_db()
    current = json.loads(research_agent.messages(lead)[-1]["content"])
    checks = current["observations"]["acceptance_reviews"]
    assert len(checks) == 1
    assert checks[0]["subject"] == checked["subject"]
    assert checks[0]["accepted"] == checked["accepted"]
    assert checks[0]["checked_records"] == checked["checked_records"]
    evaluator = work.agents.get(role="evaluation")
    completion = Finish(
        outcome="completed",
        summary="Review the retained export",
        reviewed_artifacts=[artifact.pk],
        verification_verdict="passed",
        deliverables=[
            {
                "name": "verification",
                "findings": [
                    {
                        "kind": "observation",
                        "statement": "The export was retained with the pinned source identity",
                        "evidence": [{"kind": "artifact", "id": str(artifact.pk)}],
                    }
                ],
            }
        ],
    )
    handoff = research.claim(
        evaluator, "verify-candidate", "finish", completion.model_dump(mode="json")
    )
    if fault:
        with pytest.raises(InputValidationError, match="does not match"):
            research_team.prepare_handoff(handoff, completion)
    else:
        bound = research_team.prepare_handoff(handoff, completion)
        assert bound["verification"]["native_checks"] == [checked]
    assert not fake_llm.requests
    assert not work.agents.filter(actions__tool="workspace_lease").exists()


@pytest.mark.parametrize("internal_record", ["workspace_lease", "flow_allocation"])
def test_active_turn_drains_committed_actions_without_a_worker_round_trip(
    fake_llm, internal_record
):
    work, lead = assignment()
    allocation = research.claim(lead, "resource", internal_record, {})
    allocation.state = "running"
    allocation.save(update_fields=["state"])
    steps = iter(
        [
            [tool_call("remember", {"text": "Retain the inspected source identity"})],
            [tool_call("history", {"tool": "remember"})],
            [],
        ]
    )
    requests = []

    def reply(request):
        calls = next(steps)
        requests.append(request)
        return {"content": "" if calls else "Inspection complete", "tool_calls": calls}

    fake_llm.on(lambda request: bool(request.body.get("tools")), reply)
    with patch("overbae.tasks.research.advance.delay"):
        research_orchestration.advance(lead.pk)
    assert lead.actions.filter(tool="remember", state="completed").count() == 1
    assert lead.actions.filter(tool="history", state="completed").count() == 1
    assert lead.actions.filter(tool="model", state="completed").count() == 3
    assert not lead.actions.filter(state__in=["failed", "unknown"]).exists()
    assert len(requests) == 3
    allocation.refresh_from_db()
    assert allocation.state == "running"


@pytest.mark.covers("recovery")
def test_a_lead_finish_is_not_refused_for_handoff_fields_it_has_no_use_for(fake_llm):
    work, lead = assignment()
    request = tool_call(
        "finish",
        {
            "outcome": "blocked",
            "summary": "No readable source",
            # A specialist's handoff, written by the lead and malformed besides.
            "deliverables": ["end", "ignore"],
            "verification_verdict": "undecided",
        },
    )
    fake_llm.on(lambda request: bool(request.body.get("tools")), {"tool_calls": [request]})
    research_agent.think(research_agent.lease(lead.pk), "finish")
    finish = lead.actions.get(tool="finish")
    assert finish.state == "pending" and "deliverables" not in finish.arguments
    assert "deliverables" not in next(
        item["function"]["parameters"]["properties"]
        for item in research_agent.definitions(lead)
        if item["function"]["name"] == "finish"
    )


def test_a_burst_resumed_after_a_lost_worker_runs_the_retained_tools_once(fake_llm):
    _, lead = assignment()
    replies = iter(
        [
            {
                "tool_calls": [
                    tool_call("remember", {"text": "Retained before the worker was lost"})
                ]
            },
            "Ready for further work",
        ]
    )
    fake_llm.on(lambda request: bool(request.body.get("tools")), lambda request: next(replies))
    # The worker is lost after the response is retained: its lease is never released.
    research_agent.think(research_agent.lease(lead.pk), "lost")
    assert lead.actions.get(tool="remember").state == "pending"
    with patch("overbae.tasks.research.advance.delay"):
        assert research_orchestration.advance(lead.pk)["state"] == "wait"
        research_orchestration.advance(lead.pk, exclusive=True)
    lead.refresh_from_db()
    assert lead.notes == "Retained before the worker was lost"
    assert lead.actions.filter(tool="remember").count() == 1
    assert not lead.actions.filter(state__in=["failed", "unknown"]).exists()


@pytest.mark.covers("recovery")
def test_a_duplicate_delivery_during_a_burst_starts_no_second_model_call(fake_llm):
    work, lead = assignment()
    duplicate = {}

    def duplicate_delivery():
        close_old_connections()
        try:
            research.event(work, "measurement", {"native_result": "new"})
            duplicate.update(research_orchestration.advance(lead.pk))
        finally:
            close_old_connections()

    def reply(request):
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(duplicate_delivery).result(timeout=5)
        return "Observed the new evidence"

    fake_llm.on(lambda request: bool(request.body.get("tools")), reply)
    with patch("overbae.tasks.research.advance.delay"):
        research_orchestration.advance(lead.pk)
    assert duplicate["state"] == "wait"
    lead.refresh_from_db()
    assert lead.lease is None
    assert lead.actions.filter(tool="model").count() == 1
    assert lead.actions.get(tool="model").state == "completed"


@pytest.mark.covers("recovery")
def test_a_loop_that_keeps_failing_stops_the_run_where_its_user_can_see_it():
    work, lead = assignment()
    research_orchestration.fence(lead.pk, "RuntimeError", lead.execution_epoch)
    work.refresh_from_db()
    assert work.state == "blocked"
    assert work.result["reason"] == "orchestration_failed"
    assert research_orchestration.advance(lead.pk) == {"state": "end"}


def test_read_batch_cannot_cross_a_shared_mutation():
    _, lead = assignment()
    first = research.claim(lead, "read-one", "history", {})
    second = research.claim(lead, "read-two", "history", {})
    write = research.claim(lead, "write", "remember", {"text": "Observed source"})
    later = research.claim(lead, "later", "history", {})
    research_agent.run_tools(lead)
    first.refresh_from_db()
    second.refresh_from_db()
    write.refresh_from_db()
    later.refresh_from_db()
    assert first.state == second.state == "completed"
    assert write.state == later.state == "pending"
    research_agent.run_tools(lead)
    lead.refresh_from_db()
    later.refresh_from_db()
    assert lead.notes == "Observed source"
    assert later.state == "pending"


@pytest.mark.parametrize("changed", [False, True])
def test_large_native_receipt_verification_checks_exact_record_without_model_call(
    changed, fake_llm
):
    experiment, user, _ = setup_experiment()
    work = research_experiments.start(
        experiment, user, revision=1, request_key="receipt", budget={}
    )
    lead = work.agents.get(parent__isnull=True)
    action = research.claim(lead, "receipt", "flow_receipt", {"output": "retained" * 20000})
    content = context_graph.canonical(action.arguments).encode()
    receipt = research.retain(
        action,
        Artifact(path="receipt.json", title="Execution receipt", kind="report"),
        content if not changed else content.replace(b"retained", b"modified"),
    )
    research.complete(action, research.artifact_record(receipt), cost=0)
    if changed:
        with pytest.raises(InputValidationError, match="differs"):
            research_acceptance.verify_report(work, receipt)
    else:
        assert research_acceptance.verify_report(work, receipt)["accepted"]
    assert not fake_llm.unscripted


def test_native_agent_repairs_executes_and_reviews_a_structured_experiment(fake_llm):
    experiment, user, dataset = setup_experiment()
    objective = experiment.objective
    initial = deepcopy(experiment.revisions.get(number=1).document)
    work = research_experiments.start(
        experiment, user, revision=1, request_key="protocol", budget={}
    )
    lead = work.agents.get(parent__isnull=True)
    current = {}
    seen = []

    def reply(request):
        step = current["id"]
        assert step not in seen, f"Unexpected repeated model call for {step}"
        seen.append(step)
        if step == "repair":
            returned = [
                json.loads(message["content"])
                for message in request.messages
                if message["role"] == "tool" and message["tool_call_id"] == "unconfigured"
            ]
            # The refused run told the agent what keeps the flow from running.
            assert returned and "recipe.seed" in returned[0]["data"]["issues"][0]
        call = tool_call(current["tool"], current["arguments"])
        call["id"] = step
        return {"content": None, "tool_calls": [call], "usage": {"cost": 0.01}}

    judgments = []

    def assess(request):
        payload = json.loads(request.messages[-1]["content"])
        questions = set(payload["questions"])
        judgments.append(questions)
        if questions != {"reply_results"}:
            # The completion review reads the platform's record of the run.
            assert str(child.pk) in request.text
        assert child.state == "completed"
        return json.dumps(
            {
                "answers": {
                    key: {"choice": "pass", "reasoning": "Scripted execution-contract check"}
                    for key in questions
                }
            }
        )

    fake_llm.on(lambda request: bool(request.body.get("tools")), reply)
    fake_llm.on(lambda request: bool(request.schema), assess)

    def step(agent, identifier, tool, arguments, *, state="completed"):
        current.update(id=identifier, tool=tool, arguments=arguments)
        for _ in range(4):
            research_orchestration.advance(agent.pk)
            action = agent.actions.filter(request_key=identifier).first()
            if action and action.state in {"completed", "failed"}:
                assert action.state == state, action.result
                return action
        pytest.fail(f"Agent did not settle {identifier}")

    step(lead, "contracts", "explore_context", {"operation": "contracts", "kind": "split"})
    premature = step(lead, "premature", "experiment", {"operation": "run"})
    assert premature.result["started"] is False
    step(
        lead,
        "miswired",
        "experiment",
        {**SPLIT_STAGE, "inputs": {"scores": "data_0"}},
        state="failed",
    )
    assert experiment.revisions.count() == 1
    assert not experiment_dispatch.owned(work).exists()
    drafted = step(
        lead,
        "draft",
        "experiment",
        {**SPLIT_STAGE, "settings": {**SPLIT_STAGE["settings"], "seed": -1}},
    )
    assert drafted.result["ready"] is False
    unconfigured = step(lead, "unconfigured", "experiment", {"operation": "run"})
    assert unconfigured.result["started"] is False
    assert not experiment_dispatch.owned(work).exists()
    assert not DataPartitionPlan.objects.exists()
    repaired = step(
        lead,
        "repair",
        "experiment",
        {"operation": "stage", "id": "split", "settings": {"seed": 37}},
    )
    assert repaired.result["ready"] is True
    launched = step(lead, "execute", "experiment", {"operation": "run"})
    child = experiment_dispatch.owned(work).get()
    assert launched.result["run"] == str(child.pk)
    experiment_engine.advance(child.pk)
    experiment_engine.advance(child.pk)
    assert DataPartitionPlan.objects.count() == 1
    partition_plans.build(DataPartitionPlan.objects.get().pk)
    experiment_engine.advance(child.pk)
    child.refresh_from_db()
    assert child.state == "completed", child.result
    produced = [
        row.input
        for member in DataPartitionPlan.objects.get().members.select_related("cell")
        for row in rows.iter_rows(member.cell)
    ]
    assert len(produced) == len(set(produced)) == 40
    assert set(produced) == {row.input for row in rows.iter_rows(dataset.active_cell)}
    # The lead finishes from the run itself: no teammate, no report and no artifact list.
    step(lead, "finish", "finish", {"outcome": "completed", "summary": "Partitions retained"})
    receipt = work.artifacts.get(metadata__flow_run=str(child.pk))
    assert json.loads(research.artifact_bytes(receipt, limit=100000))
    work.refresh_from_db()
    assert work.state == "completed", work.result
    assert work.specification["objective"] == objective
    assert experiment.revisions.get(number=1).document == initial
    assert child.execution.revision.number == 3
    assert DataPartitionPlan.objects.count() == 1
    assert not FinetuningJob.objects.exists()
    assert not NativeEvaluationPlan.objects.exists()
    assert len(seen) <= 20
    assert work.agents.count() == 1
    assert judgments == [
        {"reply_results"},
        {"record_fidelity", "deliverable_coverage", "task_semantics"},
    ]
    assert not fake_llm.unscripted


@pytest.mark.django_db(transaction=True)
@pytest.mark.covers("state-machines")
def test_research_lease_proceeds_while_the_creator_row_is_locked():
    work, lead = assignment()

    def acquire_lease():
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '2s'")
            return research_agent.lease(lead.pk)

    with ThreadPoolExecutor(max_workers=1) as pool, transaction.atomic():
        get_user_model().objects.select_for_update().get(pk=work.created_by_id)
        leased = pool.submit(research_orchestration.in_thread, acquire_lease).result(timeout=10)
        assert leased is not None
        assert leased.pk == lead.pk
        assert leased.lease is not None

    lead.refresh_from_db()
    assert lead.lease == leased.lease
    assert lead.lease_expires_at == leased.lease_expires_at


def held_model_failure(fake_llm, failure):
    entered, release, lock = Event(), Event(), Lock()
    attempts = 0

    def first(request):
        nonlocal attempts
        if not request.body.get("tools"):
            return False
        with lock:
            attempts += 1
            original = attempts == 1
        if original:
            entered.set()
            assert release.wait(20), "The test did not release the original model failure"
        return original

    if failure == "rejected":
        fake_llm.fail(first, status=401, message="Held provider rejection")
        fake_llm.on(lambda request: bool(request.body.get("tools")), "Successor response")
    else:
        fake_llm.on(
            lambda request: bool(request.body.get("tools")),
            lambda request: (
                {
                    "content": None,
                    "finish_reason": "length",
                    "usage": {"cost": 0.0123},
                }
                if first(request)
                else "Successor response"
            ),
        )
    return entered, release


@pytest.mark.covers("recovery")
@pytest.mark.parametrize("failure", ["rejected", "incomplete"])
@pytest.mark.parametrize("boundary", ["replacement", "stopping", "cancelled", "expired_lease"])
def test_late_model_failure_cannot_replace_current_research_state(fake_llm, failure, boundary):
    work, lead = assignment()
    entered, release = held_model_failure(fake_llm, failure)
    captured = {}

    def original_call():
        close_old_connections()
        try:
            owner = research_agent.lease(lead.pk)
            captured["fence"] = owner.lease
            research_agent.think(owner, "original")
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=1) as pool:
        original = pool.submit(original_call)
        try:
            assert entered.wait(15), "The original model request did not reach the provider"
            original_action = lead.actions.get(tool="model")
            if boundary == "replacement":
                research_orchestration.advance(lead.pk, exclusive=True)
                successor = lead.actions.exclude(pk=original_action.pk).get(tool="model")
                assert successor.state == "completed"
            elif boundary == "expired_lease":
                ResearchAgent.objects.filter(pk=lead.pk).update(
                    lease_expires_at=timezone.now() - timedelta(seconds=1)
                )
            else:
                with patch("overbae.tasks.research.settle_stop.delay"):
                    research.stop(work)
                if boundary == "cancelled":
                    research_agent.reconcile(work)
            lead.refresh_from_db()
            work.refresh_from_db()
            retained_agent = deepcopy(
                (lead.messages, lead.state, lead.result, lead.lease, lead.lease_expires_at)
            )
            retained_assignment = deepcopy((work.state, work.result))
            if boundary == "replacement":
                assert "Successor response" in json.dumps(lead.messages)
            elif boundary != "expired_lease":
                assert work.state == boundary
        finally:
            release.set()
        original.result(timeout=20)

    lead.refresh_from_db()
    work.refresh_from_db()
    original_action.refresh_from_db()
    assert (
        lead.messages,
        lead.state,
        lead.result,
        lead.lease,
        lead.lease_expires_at,
    ) == retained_agent
    assert (work.state, work.result) == retained_assignment
    assert not work.events.filter(kind="blocked").exists()
    assert original_action.state == "unknown"
    assert original_action.result["tools_executed"] is False
    assert original_action.result["retryable"] is (failure == "incomplete")
    key = str(original_action.pk)
    if failure == "incomplete":
        assert original_action.usage["response_cost"] == pytest.approx(0.0123)
        assert original_action.cost_usd == Decimal("0.01230000")
        assert (
            BillingTelemetry.objects.filter(cause_kind="research_action", cause_id=key).count() == 1
        )
    else:
        assert original_action.result["http_status"] == 401
        assert original_action.cost_usd is None
        assert not BillingTelemetry.objects.filter(
            cause_kind="research_action", cause_id=key
        ).exists()

    # Re-delivery of the same retained failure cannot settle or charge it twice.
    recorded = deepcopy(
        (
            original_action.result,
            original_action.usage,
            original_action.cost_usd,
            original_action.completed_at,
        )
    )
    events = work.events.filter(kind="action", payload__action=str(original_action.pk)).count()
    billing = list(
        BillingTelemetry.objects.filter(cause_kind="research_action", cause_id=key).values(
            "id", "amount"
        )
    )
    research_agent.accept_model_failure(
        original_action,
        captured["fence"],
        original_action.arguments["appended"],
        {key: value for key, value in original_action.result.items() if key != "tools_executed"},
        original_action.usage,
    )
    original_action.refresh_from_db()
    assert (
        original_action.result,
        original_action.usage,
        original_action.cost_usd,
        original_action.completed_at,
    ) == recorded
    assert (
        work.events.filter(kind="action", payload__action=str(original_action.pk)).count() == events
    )
    assert (
        list(
            BillingTelemetry.objects.filter(cause_kind="research_action", cause_id=key).values(
                "id", "amount"
            )
        )
        == billing
    )


@pytest.mark.covers("recovery")
@pytest.mark.parametrize("failure", ["rejected", "incomplete"])
def test_current_model_failure_keeps_provider_retry_policy_on_the_last_admitted_call(
    fake_llm, failure
):
    allowance = 1 if failure == "rejected" else 3
    work, lead = assignment(max_model_calls=allowance)
    if failure == "rejected":
        fake_llm.fail(lambda request: bool(request.body.get("tools")), status=401)
    else:
        fake_llm.on(
            lambda request: bool(request.body.get("tools")),
            {"content": None, "finish_reason": "length", "usage": {"cost": 0.0123}},
        )
    for index in range(allowance):
        research_orchestration.advance(lead.pk)
        lead.refresh_from_db()
        work.refresh_from_db()
        if index + 1 < allowance:
            assert work.state == "running" and lead.state == "ready"
            assert not work.events.filter(kind="blocked").exists()
    assert work.state == "blocked" and lead.state == "blocked"
    assert work.result["reason"] == (
        "model_provider_rejected" if failure == "rejected" else "model_provider_unavailable"
    )
    assert bool(work.result["retry_at"]) is (failure == "incomplete")
    assert lead.result["provider_probe"] is True
    assert lead.messages[-1]["role"] == "user"
    assert work.events.filter(kind="blocked").count() == 1
    assert research.model_calls(work) == allowance
    attempts = list(lead.actions.filter(tool="model"))
    assert len(attempts) == allowance
    assert all(action.state == "unknown" for action in attempts)
    for action in attempts:
        assert action.result["tools_executed"] is False
        assert BillingTelemetry.objects.filter(
            cause_kind="research_action", cause_id=str(action.pk)
        ).count() == (failure == "incomplete")


@pytest.mark.covers("recovery")
@pytest.mark.parametrize("arrival", ["unchanged", "before_tool", "before_wait"])
def test_automatic_flow_wait_retains_only_the_observed_evidence(arrival):
    experiment, user, _ = setup_experiment()
    work = research_experiments.start(
        experiment, user, revision=1, request_key="automatic-wait", budget={}
    )
    lead = work.agents.get(parent__isnull=True)
    invoke(lead, "experiment", SPLIT_STAGE)
    lead = research_agent.lease(lead.pk)
    model = research.claim(
        lead,
        "captured-model",
        "model",
        {"observation_identity": research_agent.evidence_identity(research_agent.evidence(lead))},
    )
    research.complete(model, {"calls": []}, cost=0)
    action = research.claim(lead, "launch-flow", "experiment", {"operation": "run"})
    if arrival == "before_tool":
        research.event(work, "trigger_evidence", {"measurement": "arrived-during-model"})
    completed = False

    def settle_after_result(execute, sql, params, many, context):
        nonlocal completed
        result = execute(sql, params, many, context)
        if (
            arrival == "before_wait"
            and not completed
            and sql.startswith("UPDATE")
            and f'"{action._meta.db_table}"' in sql
            and str(action.pk) in {str(value) for value in params}
            and "completed" in params
        ):
            completed = True
            child = experiment_dispatch.owned(work).get()
            experiment_engine.advance(child.pk)
            partition = DataPartitionPlan.objects.get()
            partition_plans.build(partition.pk)
            experiment_engine.advance(child.pk)
            child.refresh_from_db()
            assert child.state == "completed", child.result
        return result

    with connection.execute_wrapper(settle_after_result):
        research_agent.run_tool(lead, action)
    action.refresh_from_db()
    lead.refresh_from_db()
    assert action.state == "completed", action.result
    assert lead.state == "waiting"
    assert research_agent.prepare(lead) is (arrival != "unchanged")
    if arrival == "before_wait":
        assert completed
        assert research_agent.state(lead)["observations"]["flow_runs"][0]["state"] == "completed"
    if arrival == "unchanged":
        assert not research_agent.prepare(lead)
        assert lead.actions.filter(tool="model").count() == 1


@pytest.mark.covers("assistant-turn")
def test_automatic_yield_preserves_an_unanswered_user_question():
    work, lead = assignment()
    lead = research_agent.lease(lead.pk)
    question = research.claim(
        lead,
        "user-question",
        "ask_user",
        {"questions": [{"id": "target", "question": "Which target?"}]},
    )
    research_agent.run_tool(lead, question)
    lead.refresh_from_db()
    waiting = dict(lead.wake)
    research.event(work, "trigger_evidence", {"measurement": "new-evidence"})
    research_agent.yield_turn(lead, "Waiting for native work")
    lead.refresh_from_db()
    assert lead.wake == waiting
    assert not research_agent.prepare(lead)
    assert not work.events.filter(kind="question_answered").exists()


@pytest.mark.covers("recovery")
@pytest.mark.parametrize("boundary", ["current", "expired_lease", "replacement", "stop_resume"])
def test_successful_research_response_retains_usage_without_reviving_a_lost_turn(
    fake_llm, boundary
):
    work, lead = assignment()
    entered, release = Event(), Event()
    original_fence = {}
    attempts = 0
    counter = Lock()

    def reply(request):
        nonlocal attempts
        with counter:
            attempts += 1
            original = attempts == 1
        if not original:
            return "Replacement remains current"
        entered.set()
        assert release.wait(20), "Original response was not released"
        return {
            "tool_calls": [tool_call("remember", {"text": "Original proposal"})],
            "usage": {"cost": 0.0123},
        }

    fake_llm.on(lambda request: bool(request.body.get("tools")), reply)

    def original():
        close_old_connections()
        try:
            owner = research_agent.lease(lead.pk)
            original_fence["value"] = owner.lease
            research_agent.think(owner, "held-success")
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(original)
        try:
            assert entered.wait(15)
            if boundary == "replacement":
                research_orchestration.advance(lead.pk, exclusive=True)
            elif boundary == "expired_lease":
                ResearchAgent.objects.filter(pk=lead.pk).update(
                    lease_expires_at=timezone.now() - timedelta(seconds=1)
                )
            elif boundary == "stop_resume":
                with patch("overbae.tasks.research.settle_stop.delay"):
                    research.stop(work)
                research_agent.reconcile(work)
                work.refresh_from_db()
                assert work.state == "cancelled"
                research.resume(
                    work,
                    request_key="resume-during-response",
                    instructions="Continue with the revised objective",
                    max_model_calls=work.specification["budget"]["max_model_calls"] + 1,
                )
            lead.refresh_from_db()
            retained = deepcopy((lead.messages, lead.state, lead.result, lead.lease))
        finally:
            release.set()
        future.result(timeout=20)

    lead.refresh_from_db()
    original_action = lead.actions.get(request_key="model:held-success")
    assert original_action.usage["response_cost"] == pytest.approx(0.0123)
    assert original_action.cost_usd == Decimal("0.01230000")
    billing_key = str(original_action.pk)
    assert (
        BillingTelemetry.objects.filter(cause_kind="research_action", cause_id=billing_key).count()
        == 1
    )
    if boundary == "current":
        assert lead.actions.filter(tool="remember", state="pending").count() == 1
        assert "Original proposal" in json.dumps(lead.messages)
    else:
        assert (lead.messages, lead.state, lead.result, lead.lease) == retained
        assert original_action.result["accepted"] is False
        assert not lead.actions.filter(tool="remember").exists()
    recorded = deepcopy(
        (original_action.result, original_action.usage, original_action.completed_at)
    )
    events = work.events.filter(kind="action", payload__action=str(original_action.pk)).count()
    research_agent.accept_model_response(
        original_action,
        original_fence["value"],
        original_action.arguments["appended"],
        original_action.result.get("text", ""),
        original_action.result["calls"],
        original_action.usage,
    )
    original_action.refresh_from_db()
    assert (original_action.result, original_action.usage, original_action.completed_at) == recorded
    assert (
        work.events.filter(kind="action", payload__action=str(original_action.pk)).count() == events
    )
    assert (
        BillingTelemetry.objects.filter(cause_kind="research_action", cause_id=billing_key).count()
        == 1
    )


@pytest.mark.covers("recovery")
@pytest.mark.parametrize("boundary", ["before_model", "before_tool"])
def test_replacement_burst_cannot_lend_its_lease_to_the_previous_activity(fake_llm, boundary):
    work, lead = assignment()
    retained_action = None
    if boundary == "before_tool":
        retained_action = research.claim(
            lead, "retained-note", "remember", {"text": "Exactly once"}
        )
    entered, release_old, model_entered, release_model = Event(), Event(), Event(), Event()
    requests = 0
    request_lock = Lock()

    def reply(request):
        nonlocal requests
        with request_lock:
            requests += 1
            first = requests == 1
        if first:
            model_entered.set()
            assert release_model.wait(20), "Replacement response was not released"
        return "Current owner remains active"

    fake_llm.on(lambda request: bool(request.body.get("tools")), reply)

    def old_activity():
        close_old_connections()
        armed, held = False, False

        def boundary_read(execute, sql, params, many, context):
            nonlocal armed, held
            if (
                boundary == "before_tool"
                and sql.lstrip().upper().startswith("UPDATE")
                and ResearchAction._meta.db_table in sql
            ):
                result = execute(sql, params, many, context)
                if "running" in (params or ()):
                    armed = True
                return result
            matches = (
                sql.lstrip().upper().startswith("SELECT")
                and "FOR UPDATE" not in sql.upper()
                and ResearchAgent._meta.db_table in sql
                and (armed if boundary == "before_tool" else ContextSnapshot._meta.db_table in sql)
            )
            if matches and not held:
                held = True
                entered.set()
                assert release_old.wait(20), "Original activity was not released"
            return execute(sql, params, many, context)

        try:
            with connection.execute_wrapper(boundary_read):
                return research_orchestration.advance(lead.pk)
        finally:
            connection.close()

    def replacement():
        close_old_connections()
        try:
            return research_orchestration.advance(lead.pk, exclusive=True)
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        previous = pool.submit(old_activity)
        try:
            assert entered.wait(15), "Original activity did not reach its retained boundary"
            successor = pool.submit(replacement)
            assert model_entered.wait(15), "Replacement did not reach its model provider"
            replacement_action = lead.actions.get(tool="model", state="running")
            if retained_action:
                retained_action.refresh_from_db()
                settled = deepcopy(
                    (retained_action.state, retained_action.result, retained_action.completed_at)
                )
                assert retained_action.state == "completed"
            release_old.set()
            previous.result(timeout=15)
            replacement_action.refresh_from_db()
            assert replacement_action.state == "running"
            assert requests == 1
            assert lead.actions.filter(tool="model").count() == 1
            if retained_action:
                retained_action.refresh_from_db()
                assert (
                    retained_action.state,
                    retained_action.result,
                    retained_action.completed_at,
                ) == settled
                lead.refresh_from_db()
                assert lead.notes.count("Exactly once") == 1
        finally:
            release_old.set()
            release_model.set()
        successor.result(timeout=20)


@pytest.mark.covers("recovery")
def test_successful_response_and_concurrent_claim_keep_original_tool_batch(fake_llm):
    experiment, user, _ = setup_experiment()
    work = research_experiments.start(
        experiment, user, revision=1, request_key="lock-order", budget={}
    )
    lead = work.agents.get(parent__isnull=True)
    response_ready, held, release = Event(), Event(), Event()
    attempted, acquired = Event(), Event()
    first_lock = {}

    def reply(request):
        response_ready.set()
        return {"tool_calls": [tool_call("remember", {"text": "Original accepted proposal"})]}

    fake_llm.on(lambda request: bool(request.body.get("tools")), reply)

    def response():
        close_old_connections()

        def hold_first(execute, sql, params, many, context):
            result = execute(sql, params, many, context)
            if response_ready.is_set() and not first_lock and "FOR UPDATE" in sql.upper():
                for model in (ResearchExperiment, ResearchAssignment):
                    if model._meta.db_table in sql:
                        first_lock["model"] = model
                        held.set()
                        assert release.wait(20), "Response transaction was not released"
                        break
            return result

        try:
            with connection.execute_wrapper(hold_first):
                research_agent.think(research_agent.lease(lead.pk), "response-race")
        finally:
            connection.close()

    def other_claim():
        close_old_connections()

        def observe(execute, sql, params, many, context):
            matches = "FOR UPDATE" in sql.upper() and ResearchExperiment._meta.db_table in sql
            if matches:
                attempted.set()
            result = execute(sql, params, many, context)
            if matches:
                acquired.set()
            return result

        try:
            with connection.execute_wrapper(observe):
                return research.claim(lead, "parallel-read", "history", {})
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        response_future = pool.submit(response)
        try:
            assert held.wait(15)
            other = pool.submit(other_claim)
            assert attempted.wait(15)
            # Force the opposing lock to be acquired when the response has the inverse order.
            if first_lock["model"] is ResearchAssignment:
                assert acquired.wait(15)
        finally:
            release.set()
        response_future.result(timeout=20)
        assert other.result(timeout=20).state == "pending"
    model = lead.actions.get(request_key="model:response-race")
    assert model.state == "completed"
    assert lead.actions.filter(tool="remember", state="pending").count() == 1
    assert len(fake_llm.requests) == 1


@pytest.mark.covers("recovery")
def test_superseded_preparation_preserves_the_replacement_question(fake_llm):
    experiment, user, _ = setup_experiment()
    work = research_experiments.start(
        experiment, user, revision=1, request_key="question-race", budget={}
    )
    lead = work.agents.get(parent__isnull=True)
    question = invoke(
        lead,
        "ask_user",
        {"questions": [{"id": "target", "question": "Which target?"}]},
    )
    experiment_conversation.send(
        experiment, user, text="Use outcome", question=question.pk, request_key="answer"
    )
    entered, release = Event(), Event()
    requests = 0

    def reply(request):
        nonlocal requests
        requests += 1
        if requests == 1:
            return {
                "tool_calls": [
                    tool_call(
                        "ask_user",
                        {"questions": [{"id": "next", "question": "Which next step?"}]},
                    )
                ]
            }
        return "An obsolete activity should not ask this"

    fake_llm.on(lambda request: bool(request.body.get("tools")), reply)

    def previous_activity():
        close_old_connections()
        held = False

        def answered_read(execute, sql, params, many, context):
            nonlocal held
            result = execute(sql, params, many, context)
            if (
                not held
                and sql.lstrip().upper().startswith("SELECT")
                and "FOR UPDATE" not in sql.upper()
                and ResearchEvent._meta.db_table in sql
                and "question_answered" in (params or ())
            ):
                held = True
                entered.set()
                assert release.wait(20), "Answered question read was not released"
            return result

        try:
            with connection.execute_wrapper(answered_read):
                return research_orchestration.advance(lead.pk)
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        previous = pool.submit(previous_activity)
        try:
            assert entered.wait(15), "Original activity did not observe its answer"
            research_orchestration.advance(lead.pk, exclusive=True)
            lead.refresh_from_db()
            waiting = deepcopy((lead.state, lead.wake, lead.messages))
            assert lead.state == "waiting"
            assert lead.wake["question"] != str(question.pk)
        finally:
            release.set()
        previous.result(timeout=20)
    lead.refresh_from_db()
    assert (lead.state, lead.wake, lead.messages) == waiting
    assert work.events.filter(kind="user_question").count() == 2
    assert work.events.filter(kind="question_answered").count() == 1
    assert requests == 1


@pytest.mark.covers("recovery")
def test_stopped_tool_cannot_delegate_into_a_resumed_run(fake_llm):
    fake_llm.on(lambda request: bool(request.body.get("tools")), lambda request: "Obsolete turn")
    work, lead = assignment()
    action = research.claim(
        lead,
        "obsolete-delegation",
        "delegate",
        {
            "request_key": "obsolete-specialist",
            "role": "data",
            "responsibility": "obsolete-audit",
            "task": "Check superseded input semantics",
            "deliverables": [
                {"name": "audit", "kind": "report", "acceptance": "Cite inspected input"}
            ],
        },
    )
    entered, release = Event(), Event()

    def previous_activity():
        close_old_connections()
        armed, held = False, False

        def delegation_lock(execute, sql, params, many, context):
            nonlocal armed, held
            if (
                sql.lstrip().upper().startswith("UPDATE")
                and ResearchAction._meta.db_table in sql
                and "running" in (params or ())
            ):
                result = execute(sql, params, many, context)
                armed = True
                return result
            if (
                armed
                and not held
                and "FOR UPDATE" in sql.upper()
                and ResearchAssignment._meta.db_table in sql
            ):
                held = True
                entered.set()
                assert release.wait(20), "Delegation transaction was not released"
            return execute(sql, params, many, context)

        try:
            with connection.execute_wrapper(delegation_lock):
                return research_orchestration.advance(lead.pk)
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        previous = pool.submit(previous_activity)
        try:
            assert entered.wait(15), "Original tool did not reach delegation admission"
            with patch("overbae.tasks.research.settle_stop.delay"):
                research.stop(work)
            research_agent.reconcile(work)
            work.refresh_from_db()
            assert work.state == "cancelled"
            research.resume(
                work,
                request_key="revised-investigation",
                instructions="Investigate the revised input instead",
            )
            action.refresh_from_db()
            assert action.state == "denied"
            retained = deepcopy((action.state, action.result, action.completed_at))
        finally:
            release.set()
        previous.result(timeout=20)
    action.refresh_from_db()
    assert (action.state, action.result, action.completed_at) == retained
    assert not work.agents.filter(work_order__responsibility="obsolete-audit").exists()
    assert not work.events.filter(
        kind="delegated", agent__request_key__endswith="obsolete-specialist"
    ).exists()
    assert not fake_llm.requests


@pytest.mark.covers("recovery")
def test_superseded_call_limit_cannot_exhaust_a_resumed_run(fake_llm):
    work, lead = assignment(max_model_calls=1)
    previous = research.claim(lead, "retained-model", "model", {})
    research.complete(previous, {"text": "Previous response", "calls": []}, cost=0)
    fake_llm.on(lambda request: bool(request.body.get("tools")), lambda request: "Obsolete turn")
    entered, release = Event(), Event()

    def previous_activity():
        close_old_connections()
        armed, held = False, False

        def after_call_limit(execute, sql, params, many, context):
            nonlocal armed, held
            if (
                sql.lstrip().upper().startswith("UPDATE")
                and ResearchAgent._meta.db_table in sql
                and "exhausted" in (params or ())
            ):
                result = execute(sql, params, many, context)
                armed = True
                return result
            if armed and not held and sql.lstrip().upper().startswith(("SELECT", "UPDATE")):
                held = True
                entered.set()
                assert release.wait(20), "Exhaustion commit was not released"
            return execute(sql, params, many, context)

        try:
            with connection.execute_wrapper(after_call_limit):
                return research_orchestration.advance(lead.pk)
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        previous = pool.submit(previous_activity)
        try:
            assert entered.wait(15), "Original activity did not reach its exhaustion commit"
            with patch("overbae.tasks.research.settle_stop.delay"):
                research.stop(work)
            research_agent.reconcile(work)
            work.refresh_from_db()
            assert work.state == "cancelled"
            research.resume(
                work,
                request_key="renewed-call-window",
                instructions="Continue with the new question",
                max_model_calls=2,
            )
            lead.refresh_from_db()
            work.refresh_from_db()
            retained = deepcopy(
                (work.state, work.result, work.completed_at, lead.state, lead.completed_at)
            )
        finally:
            release.set()
        previous.result(timeout=20)
    lead.refresh_from_db()
    work.refresh_from_db()
    assert (work.state, work.result, work.completed_at, lead.state, lead.completed_at) == retained
    assert not work.events.filter(kind="exhausted").exists()
    assert not fake_llm.requests


@pytest.mark.covers("recovery")
def test_helper_resume_waits_for_the_original_workspace_exit(fake_modal):
    work, lead = assignment()
    child = specialist(lead)
    fake_modal.sandbox_create_error = TimeoutError("Creation acknowledgement lost")
    with pytest.raises(TimeoutError):
        research_workspace.attach(child)
    fake_modal.sandbox_create_error = None
    fake_modal.sandbox_lookup_error = modal.exception.NotFoundError("Not yet discoverable")
    stopped = invoke(
        lead,
        "manage_agent",
        {"agent": str(child.pk), "operation": "stop", "reason": "Stop the original work"},
    )
    child.refresh_from_db()
    assert stopped.result["state"] == "cancelled"
    assert child.workspace["creation_started"] and not child.workspace.get("stopped_at")
    with pytest.raises(InputValidationError):
        invoke(
            lead,
            "manage_agent",
            {"agent": str(child.pk), "operation": "resume", "reason": "Begin revised work"},
        )
    fake_modal.sandbox_lookup_error = None
    invoke(
        lead,
        "manage_agent",
        {"agent": str(child.pk), "operation": "stop", "reason": "Confirm the original exit"},
    )
    child.refresh_from_db()
    assert child.workspace["stopped_at"]
    invoke(
        lead,
        "manage_agent",
        {"agent": str(child.pk), "operation": "resume", "reason": "Begin revised work"},
    )
    child.refresh_from_db()
    assert child.state == "ready"
    assert len(fake_modal.sandboxes) == 1


@pytest.mark.covers("recovery")
def test_superseded_parent_cannot_select_a_resumed_helpers_workspace(fake_modal, fake_llm):
    work, lead = assignment()
    child = specialist(lead)
    fake_modal.sandbox_exec_handler = lambda *args, **kwargs: SimpleNamespace(
        stdout=io.StringIO('{"active": true}'), stderr=io.StringIO(), wait=lambda: 0
    )
    original = research_workspace.attach(child)
    action = research.claim(
        lead,
        "original-stop",
        "manage_agent",
        {"agent": str(child.pk), "operation": "stop", "reason": "Stop the original work"},
    )
    entered, release = Event(), Event()
    responses = 0

    def reply(request):
        nonlocal responses
        responses += 1
        if responses == 1:
            return {
                "tool_calls": [
                    tool_call(
                        "manage_agent",
                        {"agent": str(child.pk), "operation": "resume", "reason": "Revised work"},
                    )
                ]
            }
        return "Replacement parent remains current"

    fake_llm.on(lambda request: bool(request.body.get("tools")), reply)

    def previous_activity():
        close_old_connections()
        armed, held = False, False

        def before_workspace_selection(execute, sql, params, many, context):
            nonlocal armed, held
            if (
                sql.lstrip().upper().startswith("UPDATE")
                and ResearchAgent._meta.db_table in sql
                and "cancelled" in (params or ())
                and str(child.pk) in {str(value) for value in params or ()}
            ):
                result = execute(sql, params, many, context)
                armed = True
                return result
            if (
                armed
                and not held
                and "FOR UPDATE" in sql.upper()
                and (
                    ResearchAgent._meta.db_table in sql or ResearchAssignment._meta.db_table in sql
                )
            ):
                held = True
                entered.set()
                assert release.wait(20), "Original workspace stop was not released"
            return execute(sql, params, many, context)

        try:
            with connection.execute_wrapper(before_workspace_selection):
                return research_orchestration.advance(lead.pk)
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        previous = pool.submit(previous_activity)
        try:
            assert entered.wait(15), "Original stop did not reach workspace selection"
            research_orchestration.advance(lead.pk, exclusive=True)
            child.refresh_from_db()
            assert child.state == "ready"
            assert original.exit_code is not None
            replacement = research_workspace.attach(child)
            assert replacement.object_id != original.object_id
            assert replacement.exit_code is None
            action.refresh_from_db()
            settled = deepcopy((action.state, action.result, action.completed_at))
        finally:
            release.set()
        previous.result(timeout=20)
    child.refresh_from_db()
    action.refresh_from_db()
    assert replacement.exit_code is None
    assert child.workspace["sandbox"] == replacement.object_id
    assert not child.workspace.get("stopped_at")
    assert (action.state, action.result, action.completed_at) == settled


def change_research_parent(parent, child, boundary):
    if boundary == "stop":
        with patch("overbae.tasks.research.settle_stop.delay"):
            research.stop(parent)
    elif boundary == "deadline":
        parent.deadline = timezone.now() - timedelta(seconds=1)
        parent.save(update_fields=["deadline"])
    elif boundary == "membership":
        ProjectMembership.objects.filter(
            project_id=parent.project_id, user_id=parent.created_by_id
        ).delete()
    elif boundary == "missing_parent":
        child.specification["task"]["flow_run"] = str(uuid4())
        child.save(update_fields=["specification"])


@pytest.mark.covers("authentication")
@pytest.mark.parametrize(
    "boundary", ["current", "stop", "deadline", "membership", "missing_parent"]
)
def test_saved_research_child_checks_parent_before_new_model_call(fake_llm, boundary):
    experiment, user = flow()
    parent, _, child = investigating(experiment, user)
    lead = child.agents.get(parent__isnull=True)
    fake_llm.on(
        lambda request: bool(request.body.get("tools")),
        {"content": "No follow-up requested", "usage": {"cost": 0.0123}},
    )
    change_research_parent(parent, child, boundary)
    child.refresh_from_db()
    assert child.state == "running" and child.deadline > timezone.now()
    if boundary != "membership":
        assert research.authorized(child)
    research_orchestration.advance(lead.pk)
    requests = [request for request in fake_llm.requests if request.body.get("tools")]
    expected = 1 if boundary == "current" else 0
    assert len(requests) == expected
    assert lead.actions.filter(tool="model").count() == expected


@pytest.mark.covers("recovery")
@pytest.mark.parametrize(
    "boundary", ["current", "stop", "deadline", "membership", "missing_parent"]
)
def test_saved_research_child_retains_late_usage_without_accepting_revoked_turn(fake_llm, boundary):
    experiment, user = flow()
    parent, _, child = investigating(experiment, user)
    lead = child.agents.get(parent__isnull=True)
    entered, release = Event(), Event()
    original_fence = {}

    def reply(request):
        entered.set()
        assert release.wait(20), "Child response was not released"
        return {
            "tool_calls": [tool_call("remember", {"text": "Child proposal after parent change"})],
            "usage": {"cost": 0.0123},
        }

    fake_llm.on(lambda request: bool(request.body.get("tools")), reply)

    def decide():
        close_old_connections()
        try:
            owner = research_agent.lease(lead.pk)
            assert owner is not None
            original_fence["value"] = owner.lease
            research_agent.think(owner, "held-child-response")
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(decide)
        try:
            assert entered.wait(15)
            change_research_parent(parent, child, boundary)
            child.refresh_from_db()
            assert child.state == "running" and child.deadline > timezone.now()
            if boundary != "membership":
                assert research.authorized(child)
            lead.refresh_from_db()
            retained = deepcopy((lead.messages, lead.state, lead.result, lead.lease))
        finally:
            release.set()
        future.result(timeout=20)

    lead.refresh_from_db()
    action = lead.actions.get(request_key="model:held-child-response")
    assert action.usage["response_cost"] == pytest.approx(0.0123)
    assert action.cost_usd == Decimal("0.01230000")
    billing_key = str(action.pk)
    assert (
        BillingTelemetry.objects.filter(cause_kind="research_action", cause_id=billing_key).count()
        == 1
    )
    assert len([request for request in fake_llm.requests if request.body.get("tools")]) == 1
    if boundary == "current":
        assert lead.actions.filter(tool="remember", state="pending").count() == 1
        assert "Child proposal after parent change" in json.dumps(lead.messages)
    else:
        assert (lead.messages, lead.state, lead.result, lead.lease) == retained
        assert action.result["accepted"] is False
        assert not lead.actions.filter(tool="remember").exists()
    recorded = deepcopy((action.result, action.usage, action.completed_at))
    events = child.events.filter(kind="action", payload__action=str(action.pk)).count()
    research_agent.accept_model_response(
        action,
        original_fence["value"],
        action.arguments["appended"],
        action.result.get("text", ""),
        action.result["calls"],
        action.usage,
    )
    action.refresh_from_db()
    assert (action.result, action.usage, action.completed_at) == recorded
    assert child.events.filter(kind="action", payload__action=str(action.pk)).count() == events
    assert (
        BillingTelemetry.objects.filter(cause_kind="research_action", cause_id=billing_key).count()
        == 1
    )


@pytest.mark.covers("recovery")
@pytest.mark.parametrize("boundary", ["settlement", "retry"])
def test_parent_lifecycle_and_late_child_response_release_each_other(fake_llm, boundary):
    experiment, user = flow()
    document = deepcopy(experiment.revisions.get(number=2).document)
    document["nodes"] = [
        document["nodes"][0],
        {
            "id": "investigation",
            "kind": "research",
            "title": "Investigate data",
            "position": {"x": 500, "y": 0},
            "config": {"objective": "Inspect the source", "outputs": ["data"]},
        },
    ]
    document["edges"] = [
        {"source": "data_0", "output": "data", "target": "investigation", "input": "data"}
    ]
    document["outputs"] = {"data": {"node": "investigation", "port": "data"}}
    research_experiments.revise(
        experiment, expected_version=2, document=document, request_key="research-under-controller"
    )
    controller = research_experiments.start(
        experiment, user, revision=3, request_key="controller", budget={}
    )
    controller_lead = controller.agents.get(parent__isnull=True)
    launch = research.claim(
        controller_lead, "launch-research", "experiment", {"operation": "run", "revision": 3}
    )
    with patch("overbae.tasks.research.advance_flow.delay"):
        research.complete(launch, research_tools.invoke(launch), cost=0)
    run = experiment_dispatch.owned(controller).get()
    experiment_engine.advance(run.pk)
    original = run.execution.nodes.get(node="investigation")
    child = experiment_research.assignment_for(original)
    lead = child.agents.get(parent__isnull=True)
    entered, release = Event(), Event()
    model_started, lifecycle_started = Event(), Event()
    backends = {}

    def reply(request):
        entered.set()
        assert release.wait(20), "Child response was not released"
        return {
            "tool_calls": [tool_call("remember", {"text": "Retained late answer"})],
            "usage": {"cost": 0.0123},
        }

    fake_llm.on(lambda request: bool(request.body.get("tools")), reply)

    def worker(name, started, work):
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET statement_timeout = '10s'")
                cursor.execute("SELECT pg_backend_pid()")
                backends[name] = cursor.fetchone()[0]
            started.set()
            return work()
        finally:
            connection.close()

    def decide():
        owner = research_agent.lease(lead.pk)
        assert owner is not None
        research_agent.think(owner, "late-settlement")

    def blocked_by(waiter, blocker):
        deadline = time.monotonic() + 5
        while True:
            with connection.cursor() as cursor:
                cursor.execute("SELECT %s = ANY(pg_blocking_pids(%s))", [blocker, waiter])
                if cursor.fetchone()[0]:
                    return
            assert time.monotonic() < deadline, "Expected database wait did not occur"
            time.sleep(0.01)

    with ThreadPoolExecutor(max_workers=2) as pool:
        model = pool.submit(worker, "model", model_started, decide)
        try:
            assert model_started.wait(5) and entered.wait(15)
            with patch("overbae.tasks.research.settle_stop.delay"):
                research_agent.reconcile(research.stop(child))
                if boundary == "settlement":
                    research_agent.reconcile(research.stop(run))
                    research.stop(controller)
                else:
                    experiment_engine.advance(run.pk)
            child.refresh_from_db()
            run.refresh_from_db()
            assert child.state == "cancelled"
            assert run.state == ("cancelled" if boundary == "settlement" else "unmet")
            allocation = controller_lead.actions.get(tool="flow_allocation")
            assert allocation.state == "running"
            with transaction.atomic():
                if boundary == "settlement":
                    ExperimentExecution.objects.select_for_update().get(pk=run.pk)
                else:
                    ResearchAssignment.objects.select_for_update().get(pk=controller.pk)
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    holder = cursor.fetchone()[0]
                if boundary == "settlement":
                    lifecycle = pool.submit(
                        worker,
                        "lifecycle",
                        lifecycle_started,
                        lambda: research_agent.reconcile(controller),
                    )
                    assert lifecycle_started.wait(5)
                    blocked_by(backends["lifecycle"], holder)
                    release.set()
                    blocked_by(backends["model"], backends["lifecycle"])
                else:
                    release.set()
                    blocked_by(backends["model"], holder)
                    lifecycle = pool.submit(
                        worker,
                        "lifecycle",
                        lifecycle_started,
                        lambda: experiment_engine.retry(run, request_key="retry-held-response"),
                    )
                    assert lifecycle_started.wait(5)
                    blocked_by(backends["lifecycle"], backends["model"])
            lifecycle.result(timeout=15)
            model.result(timeout=15)
        finally:
            release.set()

    controller.refresh_from_db()
    child.refresh_from_db()
    allocation.refresh_from_db()
    action = lead.actions.get(request_key="model:late-settlement")
    run.refresh_from_db()
    assert child.state == "cancelled"
    if boundary == "settlement":
        assert controller.state == "cancelled" and run.state == "cancelled"
        assert allocation.state == "completed"
        assert controller_lead.actions.filter(tool="flow_receipt", state="completed").count() == 1
    else:
        assert controller.state == "running" and run.state == "running"
        assert allocation.state == "running"
        assert (
            run.execution.nodes.filter(node="investigation", attempt=original.attempt + 1).count()
            == 1
        )
    assert action.result["accepted"] is False
    assert action.usage["response_cost"] == pytest.approx(0.0123)
    assert action.cost_usd == Decimal("0.01230000")
    assert (
        BillingTelemetry.objects.filter(
            cause_kind="research_action", cause_id=str(action.pk)
        ).count()
        == 1
    )
