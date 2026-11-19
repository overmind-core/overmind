import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from unittest.mock import patch

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from django.db import close_old_connections
from test_experiment_engine import checkpoint_schema as checkpoint_schema
from test_research_experiments import setup_experiment, split_document
from test_research_team import assignment, invoke, review

from overbae.core.errors import InputValidationError
from overbae.models import DataPartitionPlan, FinetuningJob, NativeEvaluationPlan
from overbae.services import (
    context_graph,
    experiment_dispatch,
    experiment_engine,
    research,
    research_acceptance,
    research_agent,
    research_experiments,
    research_orchestration,
    research_team,
    research_tools,
    research_wakes,
)
from overbae.services.datasets import partition_plans, rows, store
from overbae.services.research_contract import Artifact, Finish
from tests.fakes.llm import tool_call

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("state-machines")]


@pytest.mark.parametrize("execution_requested", [False, True])
def test_definition_completion_preserves_independent_review_and_never_executes(
    execution_requested, fake_llm
):
    experiment, user, _ = setup_experiment()
    instructions = "Execute the partition" if execution_requested else "Draft the partition only"
    work = research_experiments.start(
        experiment, user, revision=1, request_key="definition", budget={}, instructions=instructions
    )
    lead = work.agents.get(parent__isnull=True)
    document = split_document(experiment)
    document["outputs"] = {"training": {"node": "split", "port": "train"}}
    authored = invoke(
        lead,
        "experiment",
        {
            "operation": "plan",
            "delivery": "definition",
            "revision": 1,
            "document": document,
        },
    )
    candidate = work.artifacts.get(pk=authored.result["definition"]["id"])
    with pytest.raises(InputValidationError, match="independent evaluation"):
        research_team.require_verification(work, [candidate], delivery="definition")
    with pytest.raises(InputValidationError, match="Execute the current saved flow"):
        research_team.require_verification(work, [candidate])
    evaluator = work.agents.get(role="evaluation")
    inspection = invoke(
        evaluator, "review", {"operation": "definition", "artifact": str(candidate.pk)}
    )
    assert inspection.result["artifact"] == str(candidate.pk)
    assert inspection.result["before"] == work.experiment_revision.document
    assert inspection.result["after"]["outputs"] == document["outputs"]
    assert not evaluator.actions.filter(tool__in=["workspace", "workspace_lease", "model"]).exists()
    handoff = invoke(
        evaluator,
        "finish",
        {
            "outcome": "completed",
            "summary": "The exact definition was checked",
            "reviewed_artifacts": [str(candidate.pk)],
            "verification_verdict": "passed",
            "deliverables": [
                {
                    "name": "verification",
                    "findings": [
                        {
                            "kind": "observation",
                            "statement": "The retained definition contains the connected partition",
                            "evidence": [{"kind": "artifact", "id": str(candidate.pk)}],
                        }
                    ],
                }
            ],
        },
    )
    review(lead, evaluator, handoff)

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
        "artifacts": [str(candidate.pk)],
    }
    if execution_requested:
        with pytest.raises(InputValidationError):
            invoke(lead, "finish", completion)
    else:
        invoke(lead, "finish", completion)
        work.refresh_from_db()
        assert work.state == "completed"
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
    work = research_experiments.start(
        experiment, user, revision=1, request_key="verify-export", budget={}
    )
    lead = work.agents.get(parent__isnull=True)
    source = dataset.active_cell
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
def test_exhausted_worker_slice_retains_the_response_before_yielding(fake_llm):
    _, lead = assignment()
    calls = []

    def reply(request):
        calls.append(request)
        if len(calls) == 1:
            research_orchestration.ACTIVE_TURN.get().deadline = -1
            return {"tool_calls": [tool_call("remember", {"text": "Retained before yielding"})]}
        return "Ready for further work"

    fake_llm.on(lambda request: bool(request.body.get("tools")), reply)
    with patch("overbae.tasks.research.advance.delay") as scheduled:
        research_orchestration.advance(lead.pk)
        assert scheduled.called
        assert lead.actions.get(tool="remember").state == "pending"
        assert lead.actions.filter(tool="model", state="completed").count() == 1
        research_orchestration.advance(lead.pk)
    lead.refresh_from_db()
    assert lead.notes == "Retained before yielding"
    assert lead.actions.filter(tool="remember").count() == 1
    assert not lead.actions.filter(state__in=["failed", "unknown"]).exists()


@pytest.mark.covers("recovery")
def test_event_delivered_during_a_held_lease_gets_a_continuation(fake_llm):
    work, lead = assignment()

    def duplicate_delivery():
        close_old_connections()
        try:
            research.event(work, "measurement", {"native_result": "new"})
            research_wakes.deliver()
            research_orchestration.advance(lead.pk)
        finally:
            close_old_connections()

    def reply(request):
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(duplicate_delivery).result(timeout=5)
        return "Observed the new evidence"

    fake_llm.on(lambda request: bool(request.body.get("tools")), reply)
    with patch("overbae.tasks.research.advance.delay") as scheduled:
        research_orchestration.advance(lead.pk)
        # Broker delivery while busy did not consume the event. Lease release
        # guarantees another delivery without waiting for periodic reconciliation.
        assert scheduled.call_args.args == (str(lead.pk),)
        assert scheduled.call_count >= 2
    lead.refresh_from_db()
    assert lead.lease is None
    assert lead.actions.filter(tool="model").count() == 1
    assert lead.actions.get(tool="model").state == "completed"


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
            research_acceptance.review_report(lead, receipt)
    else:
        assert research_acceptance.review_report(lead, receipt)["accepted"]
    assert not work.agents.filter(actions__tool="review_model").exists()
    assert not fake_llm.unscripted


def test_native_agent_repairs_executes_and_reviews_a_structured_experiment(fake_llm):
    experiment, user, dataset = setup_experiment()
    objective = experiment.objective
    initial = deepcopy(experiment.revisions.get(number=1).document)
    complete = split_document(experiment)
    complete["outputs"] = {
        "training": {"node": "split", "port": "train"},
        "development": {"node": "split", "port": "development"},
    }
    provisional = deepcopy(complete)
    provisional["nodes"][-1].pop("operation")
    work = research_experiments.start(
        experiment, user, revision=1, request_key="protocol", budget={}
    )
    lead = work.agents.get(parent__isnull=True)
    evaluator = work.agents.get(role="evaluation")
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
            assert returned and returned[0]["error"]
        call = tool_call(current["tool"], current["arguments"])
        call["id"] = step
        return {"content": None, "tool_calls": [call], "usage": {"cost": 0.01}}

    judgments = []

    def assess(request):
        payload = json.loads(request.messages[-1]["content"])
        questions = set(payload["questions"])
        assert questions <= {"record_fidelity", "deliverable_coverage", "task_semantics"}
        judgments.append(questions)
        assert str(receipt.pk) in request.text
        assert receipt.sha256 in request.text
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
    step(lead, "premature", "experiment", {"operation": "run", "revision": 1}, state="failed")
    malformed = deepcopy(provisional)
    malformed["edges"][0]["input"] = "scores"
    step(
        lead,
        "invalid-plan",
        "experiment",
        {"operation": "plan", "revision": 1, "document": malformed},
        state="failed",
    )
    assert experiment.revisions.count() == 1
    assert not experiment_dispatch.owned(work).exists()
    step(
        lead,
        "plan",
        "experiment",
        {"operation": "plan", "revision": 1, "document": provisional},
    )
    step(
        lead,
        "unconfigured",
        "experiment",
        {"operation": "run", "revision": 2},
        state="failed",
    )
    assert not experiment_dispatch.owned(work).exists()
    assert not DataPartitionPlan.objects.exists()
    step(
        lead,
        "repair",
        "experiment",
        {"operation": "revise", "revision": 2, "nodes": [complete["nodes"][-1]]},
    )
    launched = step(lead, "execute", "experiment", {"operation": "run", "revision": 3})
    child = experiment_dispatch.owned(work).get()
    assert launched.result["run"] == str(child.pk)
    experiment_engine.advance(child.pk)
    experiment_engine.advance(child.pk)
    assert DataPartitionPlan.objects.count() == 1
    partition_plans.build(DataPartitionPlan.objects.get().pk)
    experiment_engine.advance(child.pk)
    experiment_dispatch.reconcile(work)
    child.refresh_from_db()
    assert child.state == "completed", child.result
    receipt = work.artifacts.get(metadata__flow_run=str(child.pk))
    assert json.loads(research.artifact_bytes(receipt, limit=100000))

    step(evaluator, "inspect-flow", "experiment", {"operation": "inspect"})
    reviewed = step(
        evaluator, "review-receipt", "review", {"operation": "report", "artifact": str(receipt.pk)}
    )
    evidence = [
        {"kind": "artifact", "id": str(receipt.pk)},
        {"kind": "action", "id": str(reviewed.pk)},
    ]
    members = list(DataPartitionPlan.objects.get().members.select_related("cell"))
    output_inputs = []
    for member in members:
        inspected = step(
            evaluator,
            f"inspect-{member.role}",
            "inspect_source",
            {"cell": str(member.cell_id), "limit": 100},
        )
        evidence.append({"kind": "action", "id": str(inspected.pk)})
        output_inputs.extend(row.input for row in rows.iter_rows(member.cell))
    assert len(output_inputs) == len(set(output_inputs)) == 40
    assert set(output_inputs) == {row.input for row in rows.iter_rows(dataset.active_cell)}
    handoff = step(
        evaluator,
        "verified",
        "finish",
        {
            "outcome": "completed",
            "summary": "Verified retained partition outputs",
            "reviewed_artifacts": [str(receipt.pk)],
            "verification_verdict": "passed",
            "deliverables": [
                {
                    "name": "verification",
                    "findings": [
                        {
                            "kind": "observation",
                            "statement": "The retained execution produced the inspected partitions",
                            "evidence": evidence,
                            "limitations": ["Scripted task execution; model quality untested"],
                        }
                    ],
                }
            ],
        },
    )
    step(
        lead,
        "unaccepted",
        "finish",
        {"outcome": "completed", "summary": "Partitions retained", "artifacts": [str(receipt.pk)]},
        state="failed",
    )
    inspection = step(lead, "inspect-handoff", "inspect_action", {"action": str(handoff.pk)})
    step(
        lead,
        "accept",
        "review_handoff",
        {
            "agent": str(evaluator.pk),
            "handoff": str(handoff.pk),
            "decision": "accepted",
            "rationale": "Checked the exact retained execution and output cells",
            "evidence": [{"kind": "action", "id": str(inspection.pk)}],
        },
    )
    step(
        lead,
        "finish",
        "finish",
        {"outcome": "completed", "summary": "Partitions retained", "artifacts": [str(receipt.pk)]},
    )
    work.refresh_from_db()
    assert work.state == "completed", work.result
    assert work.specification["objective"] == objective
    assert experiment.revisions.get(number=1).document == initial
    assert experiment.revisions.get(number=2).document["nodes"][-1]["operation"] is None
    assert child.execution.revision.number == 3
    assert DataPartitionPlan.objects.count() == 1
    assert not FinetuningJob.objects.exists()
    assert not NativeEvaluationPlan.objects.exists()
    assert len(seen) <= 20
    assert judgments == [{"record_fidelity", "deliverable_coverage", "task_semantics"}]
    assert not fake_llm.unscripted
