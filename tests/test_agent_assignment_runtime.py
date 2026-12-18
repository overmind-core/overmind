import json
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from agent_fixtures import admit_assignment, assignment_definition, decision_response
from django.utils import timezone
from factories import make_project, make_user
from mcp_fixtures import call_tool, mcp_context, training_setup

from overbae.core.errors import InputValidationError
from overbae.models import (
    AgentAction,
    AgentRun,
    AgentTask,
    Dataset,
    EvalSet,
    FinetuningJob,
    ManagedAgent,
)
from overbae.services import managed_agents, platform_operations
from overbae.services.agents import (
    budgets,
    context,
    coordination,
    decision_contracts,
    objectives,
    plans,
    provider_messages,
    receipts,
    reconciliation,
    runtime,
    scheduling,
    tasks,
    tracing,
)
from overbae.services.datasets import land, partition_plans
from overbae.services.platform_operations import lifecycle, resources, training
from overbae.services.platform_operations.contracts import Caller

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


def root_task():
    user = make_user()
    project = make_project(member=user)
    return tasks.submit_request(
        project, user, text="Compare inventory sources", request_key="assign"
    )


def definition(root, key, prerequisites=()):
    bot = ManagedAgent.objects.create(
        project=root.project,
        created_by=root.created_by,
        name=key,
        goal="Inspect project records",
        request_key=key,
        fingerprint="a" * 64,
    )
    return {
        "key": key,
        "agent_id": bot.pk,
        "brief": "Measure the available dataset inventory",
        "scope": {
            "operations": ["read_project_records"],
            "limits": {},
            "decision_allowance": 4,
            "max_children": 0,
        },
        "obligation_ids": [{"key": key, "revision": 1}],
        "prerequisites": list(prerequisites),
    }


def obligation(key):
    return {
        "key": key,
        "description": "Retain the measured inventory",
        "output_kind": "read",
        "operation": "read_project_records",
        "argument_constraints": {"kind": "dataset"},
        "validity": "revalidate",
    }


def decide(task, operation, **fields):
    if operation not in decision_contracts.COORDINATION_FIELDS and operation not in {
        op.name for op in decision_contracts.selected_operations(task)
    }:
        discovery = decide(task, "describe_operation", text=operation)
        assert discovery.state == "succeeded", discovery.result
    run = runtime.claim(task.pk)
    assert run and runtime.mark_calling(run)
    assert runtime.accept(run, decision_response(operation=operation, **fields), {})
    runtime.apply(run)
    run.refresh_from_db()
    return run.action


def test_long_running_specialist_does_not_use_the_lead_or_sibling_iterations():
    root = root_task()
    children = []
    for key in ("first", "second"):
        assigned = definition(root, key)
        del assigned["scope"]["decision_allowance"]
        children.append(
            admit_assignment(
                root,
                plans.AssignmentDefinition.model_validate(assigned),
                obligations=[obligation(key)],
            )
        )
    first, second = children
    first.steps = 31
    first.save(update_fields=["steps"])
    assert budgets.remaining(root) is None
    assert budgets.remaining(first) == 219
    assert budgets.remaining(second) == 250
    assert runtime.claim(first.pk) is not None


def test_unchanged_reads_stop_with_recoverable_evidence_when_no_job_can_wake_the_agent():
    root = root_task()
    for _ in range(5):
        decide(root, "read_project_records", parameters={"kind": "dataset"})
    root.refresh_from_db()
    assert root.state == "failed"
    assert root.result["reason"] == "no_new_evidence"
    assert root.result["evidence"]
    assert runtime.claim(root.pk) is None


def test_repeated_validation_and_plan_reads_do_not_manufacture_progress():
    root = root_task()
    assigned = definition(root, "reader")
    assigned["scope"]["decision_allowance"] = 14
    assigned["obligation_ids"].append({"key": "pending", "revision": 1})
    child = admit_assignment(
        root,
        plans.AssignmentDefinition.model_validate(assigned),
        obligations=[obligation("reader"), obligation("pending")],
    )
    source = decide(child, "read_project_records", parameters={"kind": "dataset"})
    nominations = [{"obligation": {"key": "reader", "revision": 1}, "actions": [str(source.pk)]}]
    for operation in ["validate_outputs", "inspect_plan"] * 2 + ["validate_outputs"]:
        action = decide(
            child,
            operation,
            **({"nominations": nominations} if operation == "validate_outputs" else {}),
        )
        assert action.state == "succeeded", action.result
    assert "read_recovery" in runtime.packet(child)
    obligations = {item["key"]: item for item in runtime.packet(root)["shared_plan"]["obligations"]}
    assert obligations["reader"]["last_validation"] == "accepted"
    assert "last_validation" not in obligations["pending"]
    decide(child, "inspect_plan")
    child.refresh_from_db()
    assert child.state not in tasks.STOPPED
    assert runtime.claim(child.pk) is not None


def test_cancellation_retry_is_idempotent_and_new_noop_cannot_advance_plan():
    root = root_task()
    assigned = definition(root, "reader")
    admit_assignment(
        root,
        plans.AssignmentDefinition.model_validate(assigned),
        obligations=[obligation("reader")],
    )
    prior = plans.snapshot(root).revision
    arguments = {
        "expected_revision": prior,
        "cancel": ["reader"],
        "reason": "Stop work",
        "cause": "cancel-reader",
    }
    cancelled = plans.update_assignments(root, **arguments)
    assert plans.update_assignments(root, **arguments) == cancelled
    with pytest.raises(InputValidationError, match="already cancelled"):
        plans.update_assignments(
            root,
            **{
                **arguments,
                "expected_revision": cancelled.revision,
                "cause": "cancel-reader-again",
            },
        )
    assert plans.snapshot(root) == cancelled


def test_semantically_invalid_coordination_remains_correctable():
    root = root_task()
    feedback = {"recipient": None, "outcome": "dependency_needed"}
    first = decide(root, "send_feedback", feedback=feedback, text="An input is missing")
    assert first.state == "failed" and first.result["repair"]["previous"] is None
    second = decide(root, "send_feedback", feedback=feedback, text="An input is still missing")
    assert second.state == "failed" and second.result["repair"]["previous"] == str(first.pk)
    root.refresh_from_db()
    assert root.state != "blocked"
    assert root.result.get("reason") != "repeated_invalid_action"
    assert runtime.claim(root.pk) is not None


@pytest.mark.parametrize("nested", [False, True])
def test_controller_feedback_can_discuss_recipient_obligations_without_claiming_sibling_work(
    nested,
):
    root = root_task()
    controller = root
    if nested:
        manager = definition(root, "manager")
        manager["scope"].update(max_children=2, decision_allowance=20)
        controller = admit_assignment(
            root,
            plans.AssignmentDefinition.model_validate(manager),
            obligations=[obligation("manager")],
        )
    definitions = [definition(root, key) for key in ("reader", "other")]
    if nested:
        for item in definitions:
            item["parent_assignment"] = {"key": "manager", "revision": 1}
    current = plans.update_assignments(
        controller,
        expected_revision=plans.snapshot(controller).revision,
        assignments=definitions,
        obligations=[obligation(key) for key in ("reader", "other")],
        reason="Inspect independent sources",
        cause="readers",
    )
    reader = tasks.admit_assignment(
        controller, plans.AssignmentRef(key="reader", revision=1), expected_plan=current.revision
    )
    feedback = {
        "recipient": {"key": "reader", "revision": 1},
        "outcome": "delivered",
        "obligations": [{"key": "reader", "revision": 1}],
    }
    sent = decide(controller, "send_feedback", feedback=feedback, text="Retain measured counts")
    assert sent.state == "succeeded", sent.result
    received = objectives.offered_inputs(reader)["items"]
    assert any(item["input"].get("summary") == "Retain measured counts" for item in received)
    before = root.objective_record.events.filter(kind="feedback_received").count()
    refused = decide(
        controller,
        "send_feedback",
        feedback={**feedback, "obligations": [{"key": "other", "revision": 1}]},
        text="Unrelated sibling work",
    )
    assert refused.state == "failed"
    assert root.objective_record.events.filter(kind="feedback_received").count() == before


def test_direct_feedback_shares_only_the_addressed_reads_and_rechecks_access():
    root = root_task()
    first = decide(root, "read_project_records", parameters={"kind": "dataset"})
    other = decide(root, "read_project_records", parameters={"kind": "evaluation_set"})
    assert first.state == other.state == "succeeded"
    reader = admit_assignment(
        root,
        plans.AssignmentDefinition.model_validate(definition(root, "reader")),
        obligations=[obligation("reader")],
    )
    for summary, actions in [("Preserve the split", []), ("Inspect this source", [first.pk])]:
        sent = decide(
            root,
            "send_feedback",
            text=summary,
            feedback={
                "recipient": {"key": "reader", "revision": 1},
                "outcome": "delivered",
                "actions": actions,
            },
        )
        assert sent.state == "succeeded", sent.result

    def messages():
        return [
            item["input"]
            for item in objectives.offered_inputs(reader)["items"]
            if item["kind"] == "feedback_received"
        ]

    assert [item.get("summary") for item in messages()] == [
        "Preserve the split",
        "Inspect this source",
    ]
    assert receipts.authorized_read(reader, first.pk) == first
    available = receipts.shared_sources(
        Caller(reader.project, reader.event.created_at, task=reader), {"read_project_records"}
    )
    assert {source["action"] for source in available} == {str(first.pk)}
    with pytest.raises(InputValidationError):
        receipts.authorized_read(reader, other.pk)
    reader.grant["operations"] = ["inspect_receipt"]
    reader.save(update_fields=["grant"])
    assert messages()[1]["unavailable"]
    with pytest.raises(InputValidationError):
        receipts.authorized_read(reader, first.pk)


def test_feedback_diagnostics_survive_unrelated_reads_but_do_not_follow_replacement_assignments():
    root = root_task()
    source = decide(root, "read_project_records", parameters={"kind": "dataset"})
    reader = admit_assignment(
        root,
        plans.AssignmentDefinition.model_validate(definition(root, "reader")),
        obligations=[obligation("reader")],
    )
    report = decide(
        root,
        "validate_outputs",
        nominations=[
            {
                "obligation": {"key": "reader", "revision": 1},
                "actions": [source.pk],
            }
        ],
    )
    sent = decide(
        root,
        "send_feedback",
        text="Inspect the validation result",
        feedback={
            "recipient": {"key": "reader", "revision": 1},
            "outcome": "delivered",
            "actions": [report.pk],
        },
    )
    assert sent.state == "succeeded", sent.result
    notice = next(
        item
        for item in objectives.offered_inputs(reader)["items"]
        if item["id"] == sent.result["event"]
    )
    assert notice["input"].get("summary") == "Inspect the validation result"
    with pytest.raises(InputValidationError):
        receipts.authorized_read(reader, report.pk)
    reader.assignment_revision += 1
    assert sent.result["event"] not in objectives.offered_inputs(reader)["offered_ids"]


@pytest.mark.parametrize("diagnostic", ["validation", "failed_read"])
def test_specialist_diagnostics_reach_the_lead_without_becoming_factual_evidence(diagnostic):
    root = root_task()
    child = admit_assignment(
        root,
        plans.AssignmentDefinition.model_validate(definition(root, "reader")),
        obligations=[obligation("reader")],
    )
    if diagnostic == "validation":
        source = decide(child, "search_tools", parameters={"query": "dataset"})
        report = decide(
            child,
            "validate_outputs",
            nominations=[
                {
                    "obligation": {"key": "reader", "revision": 1},
                    "actions": [source.pk],
                }
            ],
        )
        assert report.state == "succeeded", report.result
        assert report.result["acceptances"][0]["result"]["status"] != "accepted"
    else:
        report = decide(
            child,
            "read_project_records",
            parameters={
                "kind": "dataset",
                "fields": ["unavailable_field"],
            },
        )
        assert report.state == "failed", report.result
    sent = decide(
        child,
        "send_feedback",
        text="The nominated action cannot satisfy this obligation",
        feedback={
            "recipient": None,
            "outcome": "dependency_needed",
            "actions": [report.pk],
            "required_input": "Revise the output contract or nominate a matching source",
        },
    )
    assert sent.state == "succeeded", sent.result
    notice = next(
        item
        for item in objectives.offered_inputs(root)["items"]
        if item["id"] == sent.result["event"]
    )
    assert (
        notice["input"]["required_input"]
        == "Revise the output contract or nominate a matching source"
    )
    assert notice["input"]["actions"] == [str(report.pk)]
    with pytest.raises(InputValidationError):
        receipts.authorized_read(root, report.pk)
    if diagnostic == "failed_read":
        inspection = decide(root, "inspect_receipt", parameters={"action": str(report.pk)})
        assert inspection.state == "succeeded", inspection.result
        assert receipts.display(inspection, root)["page"]["error"] == report.result["error"]
        root.grant["operations"] = ["inspect_receipt"]
        root.save(update_fields=["grant"])
        assert receipts.display(inspection, root) == {"unavailable": True}
        with pytest.raises(InputValidationError):
            receipts.readable(Caller(root.project, timezone.now(), task=root), report.pk)


def test_dependency_reason_reaches_the_delegating_lead():
    root = root_task()
    objectives.record_input(
        root.objective_record,
        task=root,
        key="dependency:train",
        kind="dependency_needed",
        payload={
            "assignment": {"key": "train", "revision": 1},
            "reason": "The receiving assignment cannot inspect this artifact",
            "bindings": [{"name": "training_data", "reference": "agent_artifact:example"}],
        },
    )
    (item,) = [
        row
        for row in objectives.offered_inputs(root)["items"]
        if row["kind"] == "dependency_needed"
    ]
    assert item["input"]["reason"] == "The receiving assignment cannot inspect this artifact"
    assert item["input"]["bindings"] == [
        {"name": "training_data", "reference": "agent_artifact:example"}
    ]
    assert "unavailable" not in item["input"]


@pytest.mark.parametrize("count", [2, 9])
def test_one_decision_runs_every_listed_tool(fake_llm, count):
    root = root_task()
    run = runtime.claim(root.pk)
    assert run and runtime.mark_calling(run)
    run.refresh_from_db()
    run.packet["spend_hold"] = {"amount_usd": "2.50"}
    run.save(update_fields=["packet"])
    assert runtime.accept(
        run,
        decision_response(
            operation="calls",
            calls=[
                {"operation": "search_tools", "parameters": {"query": f"dataset {index}"}}
                for index in range(count)
            ],
        ),
        {"response_cost": "0.01"},
    )
    runtime.apply(run)
    actions = list(AgentAction.objects.filter(run__task=root).order_by("run__step", "pk"))
    assert [action.operation for action in actions] == ["search_tools"] * count
    assert [action.state for action in actions] == ["succeeded"] * count
    runtime.apply(run)
    assert AgentAction.objects.filter(run__task=root).count() == count
    root.refresh_from_db()
    assert root.steps == 1
    assert AgentRun.objects.filter(task=root, call_started_at__isnull=False).count() == 1
    assert budgets.spending(root) == (Decimal("0.01"), Decimal(0), 1)
    assert budgets.report(root)["decision_attempts"] == 1
    assert budgets.report(root)["tool_calls"] == count
    spans, _ = tracing.tree(root)
    prepared = [
        span["attributes"]
        for span in spans
        if "overmind.preparation.packet_ms" in span["attributes"]
    ]
    assert len(prepared) == 1
    for stage in ("packet", "schemas", "persistence", "price", "authority", "reservation"):
        assert prepared[0][f"overmind.preparation.{stage}_ms"] >= 0
    assert "preparation" not in run.packet
    report = platform_operations.execute(
        "summarize_agent_performance",
        Caller(root.project, timezone.now(), task=root),
        {},
    )
    assert report["model_usage"]["model_calls"] == 1
    assert report["model_usage"]["all_models"]["retained_calls"] == 1


def test_a_mixed_batch_retains_failure_and_executes_independent_calls():
    root = root_task()
    run = runtime.claim(root.pk)
    assert runtime.mark_calling(run)
    assert runtime.accept(
        run,
        decision_response(
            operation="calls",
            calls=[
                {"operation": "wait"},
                {"operation": "search_tools", "parameters": {"query": "dataset"}},
                {"operation": "inspect_plan"},
            ],
        ),
        {},
    )
    runtime.apply(run)
    actions = list(AgentAction.objects.filter(run__task=root).order_by("run__step"))
    assert [a.state for a in actions] == ["failed", "succeeded", "succeeded"]
    assert actions[0].result["code"] == "no_pending_work"
    root.refresh_from_db()
    assert root.state == "running" and root.steps == 1
    caller = Caller(root.project, root.event.created_at, task=root)
    trace = platform_operations.execute("inspect_agent_trace", caller, {"task": str(root.pk)})
    assert trace["summary"]["coordinator_and_bot_model_calls"] == 1


@pytest.mark.parametrize("cancelled", [False, True])
def test_batch_recovery_retains_successor_identity_and_current_authority(cancelled):
    root = root_task()
    run = runtime.claim(root.pk)
    assert runtime.mark_calling(run)
    assert runtime.accept(
        run,
        decision_response(
            operation="calls",
            calls=[
                {"operation": "search_tools", "parameters": {"query": "dataset"}},
                {"operation": "search_tools", "parameters": {"query": "models"}},
            ],
        ),
        {},
    )
    runtime.apply_response(run)
    successor = root.runs.latest("step")
    assert successor.pk != run.pk and successor.state == "answered"
    if cancelled:
        tasks.stop_task(root)
    else:
        assert runtime.claim(root.pk).pk == successor.pk
        reconciliation.reconcile(successor.pk)
        successor.refresh_from_db()
        assert successor.state == "accepted" and successor.action.state == "succeeded"
    runtime.apply(run)
    runtime.apply(run)
    actions = list(AgentAction.objects.filter(run__task=root).order_by("run__step"))
    assert len(actions) == (1 if cancelled else 2)
    assert all(a.state == "succeeded" for a in actions)
    root.refresh_from_db()
    assert root.steps == 1
    if cancelled:
        assert root.state == "cancelled"


def test_first_batched_coordination_call_keeps_its_input_acknowledgement():
    root = root_task()
    event = objectives.record_input(
        root.objective_record,
        task=root,
        key="update",
        kind="dependency_needed",
        payload={"reason": "Inspect the new source"},
    )
    run = runtime.claim(root.pk)
    assert runtime.mark_calling(run)
    assert runtime.accept(
        run,
        decision_response(
            operation="calls",
            calls=[
                {"operation": "inspect_plan", "handled_inputs": [event.pk]},
                {"operation": "search_tools", "parameters": {"query": "dataset"}},
            ],
        ),
        {},
    )
    runtime.apply(run)
    assert event.pk not in objectives.offered_inputs(root)["offered_ids"]


def test_specialist_calls_scoped_tools_without_a_prior_description():
    root = root_task()
    child = admit_assignment(
        root,
        plans.AssignmentDefinition.model_validate(definition(root, "reader")),
        obligations=[obligation("reader")],
    )
    names = {op.name for op in decision_contracts.selected_operations(child)}
    assert child.steps == 0
    assert set(child.grant["operations"]) <= names


def test_all_discovered_operations_remain_callable_together():
    root = root_task()
    calls = {
        "inspect_platform_inventory": {},
        "discover": {"collection": "dataset_versions"},
        "read_project_records": {"kind": "dataset"},
        "search_training_models": {},
        "inspect_deployments": {},
    }
    for batch in (
        [{"operation": "describe_operation", "text": name} for name in calls],
        [{"operation": name, "parameters": params} for name, params in calls.items()],
    ):
        run = runtime.claim(root.pk)
        assert runtime.mark_calling(run)
        assert runtime.accept(run, decision_response(operation="calls", calls=batch), {})
        runtime.apply(run)
    assert set(
        AgentAction.objects.filter(run__task=root, state="succeeded").values_list(
            "operation", flat=True
        )
    ) == {*calls, "describe_operation"}
    assert root.runs.model_decisions().count() == 2


def test_delegating_lead_can_work_and_suspends_only_unchanged_polling():
    root = root_task()
    admit_assignment(
        root,
        plans.AssignmentDefinition.model_validate(definition(root, "reader")),
        obligations=[obligation("reader")],
    )
    assert decision_contracts.selected_operations(root)
    read = decide(root, "inspect_plan")
    assert read.state == "succeeded", read.result
    root.refresh_from_db()
    assert root.state == "running"
    for _ in range(2):
        decide(root, "inspect_plan")
    run = runtime.claim(root.pk)
    assert runtime.mark_calling(run)
    assert runtime.accept(
        run,
        decision_response(
            operation="calls",
            calls=[
                {"operation": "search_tools", "parameters": {"query": "dataset"}},
                {"operation": "inspect_plan"},
            ],
        ),
        {},
    )
    runtime.apply(run)
    root.refresh_from_db()
    assert root.state == "running"
    assert "read_recovery" not in runtime.packet(root)
    for _ in range(3):
        decide(root, "inspect_plan")
        root.refresh_from_db()
        if root.state == "waiting":
            break
    root.refresh_from_db()
    assert root.state == "waiting"
    assert runtime.claim(root.pk) is None
    objectives.record_input(
        root.objective_record,
        task=root,
        key="dependency-update",
        kind="dependency_needed",
        payload={"reason": "The source is now available"},
    )
    assert runtime.claim(root.pk) is not None
    assert decision_contracts.selected_operations(root)


@pytest.mark.parametrize("assigned", [False, True])
@pytest.mark.parametrize(
    "operation, kind",
    [("evaluate", "artifact"), ("inspect_receipt", "read"), ("search_tools", "review")],
)
def test_new_obligations_require_a_registered_validation_or_inspection_contract(
    assigned, operation, kind
):
    root = root_task()
    definition_for_role = definition(root, "target")
    definition_for_role["scope"]["operations"] = [operation]
    with pytest.raises(InputValidationError, match="validate|inspection"):
        plans.update_assignments(
            root,
            expected_revision=0,
            assignments=[definition_for_role] if assigned else [],
            obligations=[
                {
                    "key": "target",
                    "description": "Produce verifiable evidence",
                    "output_kind": kind,
                    "operation": operation,
                    "validity": "revalidate",
                    "validator_parameters": {"targets": []} if kind == "review" else {},
                }
            ],
            reason="Define the output",
            cause="unprovable",
        )
    root.objective_record.refresh_from_db()
    assert root.objective_record.plan_revision == 0
    assert not root.children.exists()


def test_assignment_capacity_and_discovery_survive_episode_turnover():
    root = root_task()
    objective = root.objective_record
    objective.grant["max_children"] = 1
    objective.save(update_fields=["grant"])
    assigned = definition(root, "reader")
    current = plans.update_assignments(
        root,
        expected_revision=0,
        assignments=[assigned],
        obligations=[obligation("reader")],
        reason="Inspect the inventory",
        cause="initial",
    )
    assert tasks.remaining_children(root) == 0
    tasks.end_episode(root, reason="test_turnover", summary="A new episode will continue.")
    event = objectives.record_input(
        objective,
        task=root,
        key="continue",
        kind="external_input",
        payload={"text": "Continue"},
    )
    successor = objectives.admit_episode(objective, input_event=event)
    assert successor.pk != root.pk
    assert list(tasks.delegation_targets(successor).values_list("pk", flat=True)) == [
        assigned["agent_id"]
    ]
    child = tasks.admit_assignment(
        successor, plans.AssignmentRef(key="reader", revision=1), expected_plan=current.revision
    )
    read = decide(child, "read_project_records", parameters={"kind": "dataset"})
    result = decide(
        child,
        "finish",
        text="Inventory counted",
        evidence_actions=[read.pk],
        nominations=[{"obligation": {"key": "reader", "revision": 1}, "actions": [read.pk]}],
    )
    assert result.state == "succeeded", result.result
    continued = decide(
        successor,
        "continue_assignment",
        expected_plan_revision=plans.snapshot(successor).revision,
        assignments=[{**assigned, "revision": 2}],
        text="Inspect again",
    )
    assert continued.state == "succeeded", continued.result
    assert tasks.remaining_children(successor) == 0
    assert objective.tasks.filter(assignment_key="reader").count() == 2
    assert list(tasks.delegation_targets(successor).values_list("pk", flat=True)) == [
        assigned["agent_id"]
    ]


@pytest.mark.parametrize("failure", ["deadline", "decision_limit", "unknown_response"])
def test_specialist_failure_notifies_the_current_planning_owner_once(failure):
    root = root_task()
    plan = plans.update_assignments(
        root,
        expected_revision=0,
        assignments=[definition(root, "reader")],
        obligations=[obligation("reader")],
        reason="Inspect inventory",
        cause="initial",
    )
    child = tasks.admit_assignment(
        root, plans.AssignmentRef(key="reader", revision=1), expected_plan=plan.revision
    )
    tasks.end_episode(root, reason="turnover", summary="Continue in another episode")
    event = objectives.record_input(
        root.objective_record, task=root, key="continue", kind="input_received", payload={}
    )
    successor = objectives.admit_episode(root.objective_record, input_event=event)
    prior_wakes = root.wakes.count()
    if failure == "deadline":
        child.deadline = timezone.now() - timedelta(seconds=1)
        child.save(update_fields=["deadline"])
    elif failure == "decision_limit":
        child.steps = child.grant["decision_allowance"]
        child.save(update_fields=["steps"])
    else:
        run = runtime.claim(child.pk)
        assert runtime.mark_calling(run)
        run.lease_until = timezone.now() - timedelta(seconds=1)
        run.save(update_fields=["lease_until"])
    assert runtime.claim(child.pk) is None
    child.refresh_from_db()
    assert child.state == ("blocked" if failure == "unknown_response" else "failed")
    inputs = objectives.offered_inputs(successor)["items"]
    feedback = [item for item in inputs if item["kind"] == "feedback_received"]
    assert len(feedback) == 1
    assert feedback[0]["input"]["producer_task"] == str(child.pk)
    assert feedback[0]["input"]["assignment"] == {"key": "reader", "revision": 1}
    assert feedback[0]["input"]["summary"] == child.result["summary"]
    assert root.wakes.count() == prior_wakes
    wakes = successor.wakes.count()
    assert runtime.claim(child.pk) is None
    assert objectives.offered_inputs(successor)["items"] == inputs
    assert successor.wakes.count() == wakes


@pytest.mark.parametrize("parent_state", ["active", "continued", "ended"])
@pytest.mark.parametrize("outcome", ["finished", "expired"])
def test_nested_assignment_feedback_reaches_a_live_logical_owner(parent_state, outcome):
    root = root_task()
    parent = definition(root, "parent")
    parent["scope"].update(max_children=1, decision_allowance=12)
    plan = plans.update_assignments(
        root,
        expected_revision=0,
        assignments=[parent],
        obligations=[obligation("parent")],
        reason="Inspect sources",
        cause="initial",
    )
    original = tasks.admit_assignment(
        root, plans.AssignmentRef(key="parent", revision=1), expected_plan=plan.revision
    )
    child_definition = definition(root, "child")
    child_definition["parent_assignment"] = {"key": "parent", "revision": 1}
    plan = plans.update_assignments(
        original,
        expected_revision=plans.snapshot(original).revision,
        assignments=[child_definition],
        obligations=[obligation("child")],
        reason="Inspect a source subset",
        cause="child",
    )
    child = tasks.admit_assignment(
        original, plans.AssignmentRef(key="child", revision=1), expected_plan=plan.revision
    )
    recipient = original
    if parent_state != "active":
        tasks.end_episode(original, reason="turnover", summary="Continue the parent assignment")
    if parent_state == "continued":
        plan = plans.snapshot(root)
        definition_for_next = plan.assignments[0].model_dump(exclude={"state", "task_id"})
        definition_for_next["revision"] = 2
        plan = plans.update_assignments(
            root,
            expected_revision=plan.revision,
            assignments=[definition_for_next],
            reason="Continue parent",
            cause="next-parent",
        )
        recipient = tasks.admit_assignment(
            root, plans.AssignmentRef(key="parent", revision=2), expected_plan=plan.revision
        )
        assert child.parent_id == original.pk
    old_wakes = original.wakes.count()
    root_wakes = root.wakes.count()
    if outcome == "finished":
        read = decide(child, "read_project_records", parameters={"kind": "dataset"})
        result = decide(
            child,
            "finish",
            text="Subset inspected",
            nominations=[{"obligation": {"key": "child", "revision": 1}, "actions": [read.pk]}],
        )
        assert result.state == "succeeded", result.result
    else:
        tasks.expire_episode(child)
    offered = objectives.offered_inputs(recipient)["items"]
    returned = [item for item in offered if item["input"].get("producer_task") == str(child.pk)]
    assert len(returned) == 1
    if parent_state == "ended":
        escalations = [
            item
            for item in objectives.offered_inputs(root)["items"]
            if item["kind"] == "dependency_needed"
            and item["input"].get("event") == returned[0]["id"]
        ]
        assert len(escalations) == 1
        assert root.wakes.count() == root_wakes + 1
    else:
        assert recipient.wakes.count() > (old_wakes if parent_state == "active" else 1)
        assert root.wakes.count() == root_wakes
    if parent_state != "active":
        assert original.wakes.count() == old_wakes
    if parent_state == "active" and outcome == "expired":
        acknowledged = decide(
            recipient,
            "read_project_records",
            parameters={"kind": "dataset"},
            handled_inputs=[returned[0]["id"]],
        )
        assert acknowledged.state == "succeeded", acknowledged.result
        tasks.end_episode(recipient, reason="turnover", summary="Continue the parent assignment")
        offered_before = objectives.offered_inputs(root)
        wakes_before = root.wakes.count()
        coordination.assignment_interrupted(child, cause=f"episode-ended:{child.pk}")
        assert objectives.offered_inputs(root) == offered_before
        assert root.wakes.count() == wakes_before


@pytest.mark.parametrize("fault", ["missing_revision", "wrong_role"])
def test_invalid_assignment_identity_ends_decisions_without_mutating_the_plan(fault):
    root = root_task()
    plan = plans.update_assignments(
        root,
        expected_revision=0,
        assignments=[definition(root, "reader")],
        obligations=[obligation("reader")],
        reason="Inspect inventory",
        cause="initial",
    )
    child = tasks.admit_assignment(
        root, plans.AssignmentRef(key="reader", revision=1), expected_plan=plan.revision
    )
    if fault == "missing_revision":
        child.assignment_revision = 99
        child.save(update_fields=["assignment_revision"])
    else:
        child.agent_id = definition(root, "other")["agent_id"]
        child.save(update_fields=["agent"])
    before = plans.snapshot(root)
    assert runtime.claim(child.pk) is None
    child.refresh_from_db()
    assert child.state == "failed" and child.result["reason"] == "decision_authority_ended"
    assert plans.snapshot(root) == before
    feedback = [
        item
        for item in objectives.offered_inputs(root)["items"]
        if item["kind"] == "feedback_received"
    ]
    assert len(feedback) == 1 and feedback[0]["input"]["assignment_verified"] is False


def test_branch_cancel_tracks_logical_descendants_including_unadmitted_work():
    root = root_task()
    parent = definition(root, "parent")
    parent["scope"].update(max_children=2, decision_allowance=12)
    sibling = definition(root, "sibling")
    current = plans.update_assignments(
        root,
        expected_revision=0,
        assignments=[parent, sibling],
        obligations=[obligation("parent"), obligation("sibling")],
        reason="Inspect independent sources",
        cause="initial",
    )
    first = tasks.admit_assignment(
        root, plans.AssignmentRef(key="parent", revision=1), expected_plan=current.revision
    )
    child = definition(root, "child")
    child["parent_assignment"] = {"key": "parent", "revision": 1}
    unadmitted = definition(root, "pending")
    unadmitted["parent_assignment"] = {"key": "parent", "revision": 1}
    current = plans.update_assignments(
        first,
        expected_revision=plans.snapshot(first).revision,
        assignments=[child, unadmitted],
        obligations=[obligation("child"), obligation("pending")],
        reason="Inspect source subsets",
        cause="children",
    )
    descendant = tasks.admit_assignment(
        first, plans.AssignmentRef(key="child", revision=1), expected_plan=current.revision
    )
    assert tasks.remaining_children(first) == 0
    other = tasks.admit_assignment(
        root,
        plans.AssignmentRef(key="sibling", revision=1),
        expected_plan=plans.snapshot(root).revision,
    )
    tasks.end_episode(first, reason="test_turnover", summary="Continue this assignment.")
    current = plans.snapshot(root)
    assignment = plans.current_assignment(first, plan=current)
    current = plans.update_assignments(
        root,
        expected_revision=current.revision,
        assignments=[
            {**assignment.model_dump(mode="json", exclude={"state", "task_id"}), "revision": 2}
        ],
        reason="Continue source inspection",
        cause="successor",
    )
    successor = tasks.admit_assignment(
        root, plans.AssignmentRef(key="parent", revision=2), expected_plan=current.revision
    )
    assert descendant.parent_id == first.pk
    tasks.stop_task(successor)
    states = {item.key: item.state for item in plans.snapshot(root).assignments}
    assert all(states[key] == "cancelled" for key in ("parent", "child", "pending"))
    descendant.refresh_from_db()
    other.refresh_from_db()
    assert descendant.state == "cancelled" and other.state == "queued"
    assert scheduling.advance(root, cause="after-cancel")["admitted"] == []
    assert not root.objective_record.tasks.filter(assignment_key="pending").exists()


def test_cancelling_historical_lead_leaves_successor_and_current_assignments():
    root = root_task()
    assigned = definition(root, "reader")
    plans.update_assignments(
        root,
        expected_revision=0,
        assignments=[assigned],
        obligations=[obligation("reader")],
        reason="Inspect the inventory",
        cause="initial",
    )
    tasks.end_episode(root, reason="test_turnover", summary="Continue the objective.")
    objective = root.objective_record
    event = objectives.record_input(
        objective, task=root, key="continue", kind="external_input", payload={"text": "Continue"}
    )
    successor = objectives.admit_episode(objective, input_event=event)
    tasks.stop_task(root)
    assert plans.snapshot(successor).assignments[0].state == "planned"
    successor.refresh_from_db()
    assert successor.state == "queued"
    tasks.stop_task(successor)
    assert plans.snapshot(successor).assignments[0].state == "cancelled"
    objective.refresh_from_db()
    assert objective.state == "waiting" and objective.active_episode_id is None
    assert objective.authority_revision == 1


def test_one_assignment_can_deliver_multiple_obligations_only_with_each_output_validated():
    root = root_task()
    assigned = definition(root, "reader")
    assigned["scope"]["decision_allowance"] = 8
    required = [
        {**obligation(key), "argument_constraints": {"kind": kind}}
        for key, kind in (("datasets", "dataset"), ("models", "model"))
    ]
    assigned["obligation_ids"] = [{"key": row["key"], "revision": 1} for row in required]
    with pytest.raises(InputValidationError, match="obligation"):
        plans.update_assignments(
            root,
            expected_revision=0,
            assignments=[assigned],
            obligations=required[:1],
            reason="Inspect both inventories",
            cause="incomplete",
        )
    assert not root.children.exists() and plans.snapshot(root).revision == 0
    current = plans.update_assignments(
        root,
        expected_revision=0,
        assignments=[assigned],
        obligations=required,
        reason="Inspect both inventories",
        cause="complete",
    )
    child = tasks.admit_assignment(
        root, plans.AssignmentRef(key="reader", revision=1), expected_plan=current.revision
    )
    sources = [
        decide(child, "read_project_records", parameters={"kind": kind})
        for kind in ("dataset", "model")
    ]
    nominations = [
        {"obligation": {"key": key, "revision": 1}, "actions": [source.pk]}
        for key, source in zip(("datasets", "models"), sources, strict=True)
    ]
    partial = decide(child, "finish", text="Counted inventories", nominations=nominations[:1])
    assert partial.state == "failed"
    wrong = decide(
        child,
        "finish",
        text="Counted inventories",
        nominations=[nominations[0], {**nominations[1], "actions": [sources[0].pk]}],
    )
    assert wrong.state == "failed"
    child.refresh_from_db()
    assert child.state == "running"
    finished = decide(child, "finish", text="Both inventories counted", nominations=nominations)
    assert finished.state == "succeeded", finished.result
    assert set(
        root.objective_record.events.filter(pk__in=finished.result["acceptances"]).values_list(
            "payload__request__obligation_key", flat=True
        )
    ) == {
        "datasets",
        "models",
    }


def test_independent_finishes_from_one_plan_replay_without_duplicate_delivery():
    root = root_task()
    changed = decide(
        root,
        "revise_plan",
        expected_plan_revision=0,
        assignments=[definition(root, key) for key in ("left", "right")],
        obligations=[obligation(key) for key in ("left", "right")],
        text="Inspect independent inventories",
    )
    assert changed.state == "succeeded", changed.result
    scheduling.advance(root, cause="release")
    prepared = []
    for child in root.children.order_by("assignment_key"):
        source = decide(child, "read_project_records", parameters={"kind": "dataset"})
        run = runtime.claim(child.pk)
        assert runtime.mark_calling(run)
        assert runtime.accept(
            run,
            decision_response(
                operation="finish",
                text="Inventory counted",
                nominations=[
                    {
                        "obligation": {"key": child.assignment_key, "revision": 1},
                        "actions": [source.pk],
                    }
                ],
            ),
            {},
        )
        prepared.append(run)
    assert (
        prepared[0].packet["context"]["shared_plan"]["revision"]
        == prepared[1].packet["context"]["shared_plan"]["revision"]
    )
    for run in reversed(prepared):
        runtime.apply(run)
        assert run.action.state == "succeeded", run.action.result
    events = root.objective_record.events.count()
    for run in prepared:
        runtime.apply(run)
    assert root.objective_record.events.count() == events
    assert root.children.filter(state="succeeded").count() == 2
    assert root.objective_record.events.filter(kind="feedback_received").count() == 2


def test_runtime_assignments_progress_independently_and_close_with_current_evidence():
    root = root_task()
    prerequisite = {
        "assignment": {"key": "left", "revision": 1},
        "obligation": {"key": "left", "revision": 1},
    }
    changed = decide(
        root,
        "revise_plan",
        expected_plan_revision=0,
        text="Inspect independent sources",
        assignments=[
            definition(root, "left"),
            definition(root, "right"),
            definition(root, "consumer", [prerequisite]),
        ],
        obligations=[obligation(key) for key in ("left", "right", "consumer")],
    )
    assert changed.state == "succeeded", changed.result
    scheduling.advance(root, cause="release")
    assert set(root.children.values_list("assignment_key", flat=True)) == {"left", "right"}
    left = root.children.get(assignment_key="left")
    right = root.children.get(assignment_key="right")
    right_run = runtime.claim(right.pk)
    assert runtime.mark_calling(right_run)
    assert runtime.accept(
        right_run,
        decision_response(
            operation="read_project_records",
            parameters={"kind": "dataset"},
        ),
        {},
    )
    read = decide(left, "read_project_records", parameters={"kind": "dataset"})
    assert read.state == "succeeded", read.result
    missing = decide(left, "finish", text="Inventory counted")
    assert missing.state == "failed"
    finished = decide(
        left,
        "finish",
        text="Inventory counted",
        evidence_actions=[read.pk],
        nominations=[{"obligation": {"key": "left", "revision": 1}, "actions": [read.pk]}],
    )
    assert finished.state == "succeeded", finished.result
    left.refresh_from_db()
    assert left.state == "succeeded"
    runtime.apply(right_run)
    assert right_run.action.state == "succeeded"
    scheduled = scheduling.advance(root, cause="first-result")
    assert len(scheduled["admitted"]) == 1
    assert objectives.offered_inputs(root)["items"][-1]["input"]["producer_task"] == str(left.pk)
    consumer = root.children.get(assignment_key="consumer")
    for task, action in ((right, right_run.action), (consumer, None)):
        action = action or decide(task, "read_project_records", parameters={"kind": "dataset"})
        finish = decide(
            task,
            "finish",
            text="Source verified",
            evidence_actions=[action.pk],
            nominations=[
                {"obligation": {"key": task.assignment_key, "revision": 1}, "actions": [action.pk]}
            ],
        )
        assert finish.state == "succeeded", finish.result
    inputs = objectives.offered_inputs(root)["offered_ids"]
    final = decide(root, "finish", text="All sources verified", handled_inputs=inputs)
    assert final.state == "succeeded", final.result
    root.refresh_from_db()
    assert root.state == "succeeded" and root.objective_record.outcome == "achieved"
    assert not objectives.offered_inputs(root)["offered_ids"]
    assert len(final.result["acceptances"]) == 3


def test_invalid_acknowledgement_cannot_apply_plan_or_consume_input():
    root = root_task()
    offered = objectives.offered_inputs(root)["offered_ids"]
    rejected = decide(
        root,
        "revise_plan",
        expected_plan_revision=0,
        text="Inspect inventory",
        assignments=[definition(root, "reader")],
        obligations=[obligation("reader")],
        handled_inputs=[max(offered, default=0) + 10000],
    )
    assert rejected.state == "failed"
    assert plans.snapshot(root).revision == 0 and not root.children.exists()
    assert objectives.offered_inputs(root)["offered_ids"] == offered


@pytest.mark.parametrize("entry", ["apply", "reconcile"])
def test_retained_old_response_is_fenced_before_decoding_current_schema(entry):
    root = root_task()
    run = AgentRun.objects.create(
        task=root,
        step=1,
        state="answered",
        lease_until=timezone.now(),
        packet={"version": root.version - 1},
        response={"operation": "delegate", "agent_id": str(uuid4()), "plan_step": "old"},
    )
    if entry == "apply":
        runtime.apply(run)
    else:
        reconciliation.reconcile(run.pk)
    run.refresh_from_db()
    assert run.state == "superseded" and not hasattr(run, "action")


def test_closeout_recovery_revalidates_sources_after_retained_acceptance():
    root = root_task()
    dataset = Dataset.objects.create(project=root.project, name="Initial inventory")
    decide(
        root,
        "revise_plan",
        expected_plan_revision=0,
        text="Verify inventory",
        obligations=[obligation("inventory")],
    )
    read = decide(root, "read_project_records", parameters={"kind": "dataset"})
    decision = decision_response(
        operation="finish",
        text="Inventory verified",
        nominations=[{"obligation": {"key": "inventory", "revision": 1}, "actions": [read.pk]}],
    )
    run = runtime.claim(root.pk)
    assert runtime.mark_calling(run) and runtime.accept(run, decision, {})
    run.refresh_from_db()
    action = AgentAction.objects.create(
        run=run, operation="finish", arguments=run.response["calls"][0]
    )
    initial = coordination.validate_outputs(
        action,
        [
            coordination.Nomination.model_validate(item)
            for item in run.response["calls"][0]["nominations"]
        ],
        closeout=True,
    )
    assert initial["acceptances"][0]["result"]["status"] == "accepted"
    dataset.name = "Changed during worker interruption"
    dataset.save(update_fields=["name"])
    runtime.apply(run)
    action.refresh_from_db()
    root.refresh_from_db()
    assert action.state == "failed" and root.state == "running"
    assert root.objective_record.events.filter(kind="acceptance_recorded").count() == 2


def test_expired_episode_is_reconciled_before_scheduling_without_a_model_call():
    root = root_task()
    root.deadline = timezone.now() - timedelta(seconds=1)
    root.save(update_fields=["deadline"])
    outcome = runtime.advance(root.pk)
    root.refresh_from_db()
    assert outcome["terminal"] and not root.runs.exists()
    assert root.result["reason"] == "deadline"


@pytest.mark.parametrize("batched", [False, True])
def test_independent_review_gates_consumers_without_blocking_producer_delivery(batched):
    root = root_task()
    prerequisite = {
        "assignment": {"key": "producer", "revision": 1},
        "obligation": {"key": "producer", "revision": 1},
    }
    producer = definition(root, "producer")
    reviewer = definition(root, "review", [prerequisite])
    reviewer["scope"]["operations"].append("inspect_receipt")
    consumer = definition(root, "consumer", [prerequisite])
    output = {**obligation("producer"), "required_review": {"key": "review", "revision": 1}}
    review = {
        "key": "review",
        "description": "Independently check the measured source",
        "output_kind": "review",
        "operation": "inspect_receipt",
        "validity": "revalidate",
        "validator_parameters": {
            "targets": [
                {
                    "assignment_key": "producer",
                    "assignment_revision": 1,
                    "obligation_key": "producer",
                    "obligation_revision": 1,
                }
            ]
        },
    }
    change = decide(
        root,
        "revise_plan",
        expected_plan_revision=0,
        text="Review evidence before reuse",
        assignments=[producer, reviewer, consumer],
        obligations=[output, review, obligation("consumer")],
    )
    assert change.state == "succeeded", change.result
    scheduling.advance(root, cause="release")
    producer = root.children.get()
    read = decide(producer, "read_project_records", parameters={"kind": "dataset"})
    finished = decide(
        producer,
        "finish",
        text="Source measured",
        nominations=[{"obligation": {"key": "producer", "revision": 1}, "actions": [read.pk]}],
    )
    assert finished.state == "succeeded", finished.result
    scheduling.advance(root, cause="review-ready")
    assert set(root.children.values_list("assignment_key", flat=True)) == {"producer", "review"}
    reviewer = root.children.get(assignment_key="review")
    offered = plans.context(reviewer)["shared_plan"]["accepted_prerequisites"]
    assert len(offered) == 1
    proof = offered[0]
    inspected = decide(reviewer, "inspect_receipt", parameters={"action": str(read.pk)})
    missing_coverage = decide(
        reviewer,
        "finish",
        text="Reviewed the output",
        nominations=[{"obligation": {"key": "review", "revision": 1}, "actions": [inspected.pk]}],
    )
    assert missing_coverage.state == "failed"
    reviewer.refresh_from_db()
    assert reviewer.state == "running"
    stamp = proof["observation"]["source_stamps"][0]
    fields = {
        "text": "The receipt supports the measured inventory",
        "review_coverage": [
            {
                "acceptance_id": proof["event"],
                "reference": stamp["reference"],
                "fingerprint": stamp["fingerprint"],
                "inspection_action": inspected.pk,
                "verdict": "supported",
            }
        ],
        "nominations": [
            {"obligation": {"key": "review", "revision": 1}, "actions": [inspected.pk]}
        ],
    }
    verdict = decide(
        reviewer,
        "finish",
        **({"calls": [{"operation": "finish", **fields}]} if batched else fields),
    )
    assert verdict.state == "succeeded", verdict.result
    resumed = scheduling.advance(root, cause="review-accepted")
    assert len(resumed["admitted"]) == 1, resumed
    assert root.children.filter(assignment_key="consumer").exists()


@pytest.mark.parametrize("replace_agent", [False, True])
def test_continuation_preserves_logical_allowance_and_authorized_receipt_history(replace_agent):
    root = root_task()
    decide(
        root,
        "revise_plan",
        expected_plan_revision=0,
        text="Inspect inventory",
        assignments=[definition(root, "reader")],
        obligations=[obligation("reader")],
    )
    scheduling.advance(root, cause="release")
    original = root.children.get()
    read = decide(original, "read_project_records", parameters={"kind": "dataset"})
    finished = decide(
        original,
        "finish",
        text="Inventory measured",
        nominations=[{"obligation": {"key": "reader", "revision": 1}, "actions": [read.pk]}],
    )
    assert finished.state == "succeeded", finished.result
    plan = plans.snapshot(root)
    next_assignment = plan.assignments[0].model_dump(exclude={"state", "task_id"})
    next_assignment.update(revision=2, brief="Recheck the inventory after the first pass")
    if replace_agent:
        next_assignment["agent_id"] = definition(root, "replacement")["agent_id"]
    continued = decide(
        root,
        "continue_assignment",
        expected_plan_revision=plan.revision,
        assignments=[next_assignment],
        text="Repeat the same assignment",
    )
    assert continued.state == "succeeded", continued.result
    scheduling.advance(root, cause="continue")
    successor = root.children.get(assignment_revision=2)
    assert successor.pk != original.pk
    assert budgets.remaining(successor) == successor.grant["decision_allowance"] - 2
    assert receipts.accessible(successor, read.pk).pk == read.pk
    assert plans.snapshot(root).assignments[0].revision == 2


@pytest.mark.parametrize(
    ("feedback", "batched"),
    [
        (None, False),
        (None, True),
        (None, "finish_first"),
        ("before_claim", False),
        ("before_commit", False),
    ],
)
def test_finish_waits_for_native_results_without_consuming_more_decisions(feedback, batched):
    root = root_task()
    dataset = Dataset.objects.create(project=root.project, name="Source")
    land.land_rows(dataset, [{"input": str(i), "expected_output": str(i)} for i in range(8)])
    dataset.refresh_from_db()
    assigned = definition(root, "data")
    assigned["scope"]["operations"] = [
        "partition_dataset",
        "query_dataset_version",
        "read_project_records",
    ]
    assigned["scope"]["decision_allowance"] = 4 if feedback else 2
    child = admit_assignment(
        root,
        plans.AssignmentDefinition.model_validate(assigned),
        obligations=[
            {
                "key": "data",
                "description": "Publish both partitions",
                "output_kind": "artifact",
                "operation": "partition_dataset",
                "validity": "pinned_snapshot",
            }
        ],
    )
    source = decide(
        child,
        "partition_dataset",
        parameters={
            "source_cell": str(dataset.active_cell.pk),
            "name": "Partitions",
            "recipe": {"seed": 42, "fractions": {"train": 0.75, "development": 0.25}},
        },
    )
    nominations = [{"obligation": {"key": "data", "revision": 1}, "actions": [source.pk]}]
    finish = {"operation": "finish", "text": "Published the partitions", "nominations": nominations}
    decide(
        child,
        "finish",
        **(
            {
                "calls": [finish, {"operation": "inspect_plan"}]
                if batched == "finish_first"
                else [{"operation": "inspect_plan"}, finish]
            }
            if batched
            else {key: value for key, value in finish.items() if key != "operation"}
        ),
    )
    deferred = AgentAction.objects.get(run__task=child, operation="finish")
    child.refresh_from_db()
    assert deferred.state == "succeeded", deferred.result
    assert deferred.result == {"waiting": True, "completion": "deferred"}
    assert child.state == "waiting" and child.completed_at is None
    calls = child.runs.count()
    assert runtime.claim(child.pk) is None
    assert child.runs.count() == calls
    partition_plans.build(source.result["partition"])
    lifecycle.reconcile(source.pk)

    def new_input():
        objectives.record_input(
            child.objective_record,
            task=root,
            key="new-requirement",
            kind="feedback_received",
            recipient_key=child.assignment_key,
            payload={"summary": "Inspect the new source before completing"},
        )

    if feedback == "before_claim":
        new_input()
    resumed = runtime.claim(child.pk)
    if feedback == "before_claim":
        assert resumed is not None and resumed.state == "prepared"
        assert resumed.call_metrics.get("model_call") is not False
        return
    assert resumed is not None and not resumed.call_metrics["model_call"]
    assert runtime.claim(child.pk).pk == resumed.pk
    if feedback == "before_commit":
        new_input()
    runtime.apply(resumed)
    if feedback == "before_commit":
        resumed.refresh_from_db()
        child.refresh_from_db()
        assert resumed.state == "superseded"
        reconciliation.reconcile(resumed.pk)
        resumed.refresh_from_db()
        assert resumed.state == "superseded"
        runtime.apply(resumed)
        child.refresh_from_db()
        assert child.state not in tasks.STOPPED
        assert runtime.claim(child.pk).state == "prepared"
        return
    finished = resumed.action
    child.refresh_from_db()
    assert finished.state == "succeeded", finished.result
    assert child.state == "succeeded"
    assert len(child.result["outputs"]["artifact"]) == 2
    assert child.steps == 2
    assert AgentAction.objects.filter(run__task=child, operation="inspect_plan").count() == int(
        bool(batched)
    )
    assert budgets.remaining(child) == 0
    deferred.refresh_from_db()
    assert deferred.result == {"waiting": True, "completion": "deferred"}


def test_interrupted_partition_reaches_controller_with_only_its_exact_accepted_outputs():
    root = root_task()
    specialists = {
        agent.specialty: agent for agent in managed_agents.install_specialists(root.project)
    }
    dataset = Dataset.objects.create(project=root.project, name="Source")
    land.land_rows(
        dataset,
        [
            {
                "messages": [
                    {"role": "user", "content": f"question {i}"},
                    {"role": "assistant", "content": f"answer {i}"},
                ]
            }
            for i in range(16)
        ],
    )
    source = dataset.source
    assignment = definition(root, "data")
    assignment["scope"].update(
        operations=["read_project_records", "partition_dataset", "query_dataset_version"],
        decision_allowance=2,
    )
    child = admit_assignment(
        root,
        plans.AssignmentDefinition.model_validate(assignment),
        obligations=[
            {
                "key": "data",
                "description": "Publish the grouped partitions",
                "output_kind": "artifact",
                "operation": "partition_dataset",
                "validity": "pinned_snapshot",
            }
        ],
    )
    training = assignment_definition(
        root,
        specialists["training"],
        key="fit",
        brief="Train using the published training partition",
        obligation_ids=[{"key": "model", "revision": 1}],
        prerequisites=[
            {
                "assignment": {"key": "data", "revision": 1},
                "obligation": {"key": "data", "revision": 1},
            }
        ],
    )
    plans.update_assignments(
        root,
        expected_revision=plans.snapshot(root).revision,
        assignments=[training],
        obligations=[
            {
                "key": "model",
                "description": "Produce a checkpoint",
                "output_kind": "artifact",
                "operation": "train_model",
                "validity": "pinned_snapshot",
            }
        ],
        reason="Train after partitioning",
        cause="plan-training",
    )
    scheduling.advance(root, cause="early")
    assert not root.children.filter(assignment_key="fit").exists()
    search = decide(child, "read_project_records", parameters={"kind": "cell"})
    action = decide(
        child,
        "partition_dataset",
        parameters={
            "source_cell": str(source.pk),
            "name": "Dataset split",
            "recipe": {"seed": 42, "fractions": {"train": 0.75, "development": 0.25}},
        },
    )
    assert runtime.claim(child.pk) is None
    partition_plans.build(action.result["partition"])
    lifecycle.reconcile(action.pk)
    assert runtime.claim(child.pk) is None
    child.refresh_from_db()
    assert child.result["reason"] == "handoff_limit"
    scheduling.advance(root, cause="recover")
    scheduling.advance(root, cause="retry")
    action.refresh_from_db()
    expected = {f"cell:{item['cell']}" for item in action.result["members"]}
    event = root.objective_record.events.get(
        kind="acceptance_recorded", payload__request__cause__startswith="recovery:"
    )
    assert event.payload["result"]["status"] == "accepted"
    assert set(event.payload["result"]["outputs"]) == expected
    handoff = runtime.predecessor_result(child, root)
    assert {item["action"] for item in handoff["sources"]} == {str(search.pk)}
    assert set(handoff["produced"][0]["evidence"]["artifact"]) == expected
    assert {item["role"] for item in handoff["produced"][0]["versions"]} == {"train", "development"}
    assert source.partition_plans.count() == 1
    caller = Caller(root.project, root.event.created_at, task=root)
    [inventory] = context.dataset_versions(caller, [f"dataset:{dataset.pk}"])
    assert inventory["source"]["cell"] == str(source.pk)
    partition = inventory["source"]["partitions"][str(action.result["partition"])]
    assert {f"cell:{member['cell']}" for member in partition["members"].values()} == expected
    trainer = root.children.get(assignment_key="fit")
    assert trainer.agent_id == specialists["training"].pk
    development = partition["members"]["development"]["cell"]
    linked = context.dataset_versions(caller, [f"cell:{development}"])
    assert inventory in linked
    assert any(entry["source"].get("role") == "development" for entry in linked)
    packet = runtime.packet(trainer)
    [prerequisite] = packet["shared_plan"]["accepted_prerequisites"]
    assert set(prerequisite["observation"]["outputs"]) == expected
    parent = next(
        entry for entry in packet["dataset_versions"] if entry["dataset"] == str(dataset.pk)
    )
    train = parent["source"]["partitions"][str(action.result["partition"])]["members"]["train"][
        "cell"
    ]
    assert train != development
    launch = decide(
        trainer,
        "train_model",
        parameters={
            "name": "Recovered",
            "base_model": "Qwen/Qwen3.5-9B",
            "cell": train,
            "epochs": 1,
        },
    )
    assert launch.state == "succeeded", launch.result
    assert str(FinetuningJob.objects.get(project=root.project).cell_id) == train
    assert not trainer.runs.filter(action__operation="execute_workspace").exists()
    usage = budgets.report(root)
    assert {row["agent"]: row["calls"] for row in usage["decisions_by_agent"]} == {
        str(child.agent_id): 2,
        str(trainer.agent_id): 1,
    }


def test_partial_native_settlement_wakes_only_the_assignment_that_owns_the_work():
    root = root_task()
    dataset = Dataset.objects.create(project=root.project, name="Source")
    land.land_rows(dataset, [{"input": str(i), "expected_output": str(i)} for i in range(8)])
    dataset.refresh_from_db()
    assigned = definition(root, "data")
    assigned["scope"]["operations"].extend(["partition_dataset", "inspect_receipt"])
    child = admit_assignment(
        root, plans.AssignmentDefinition.model_validate(assigned), obligations=[obligation("data")]
    )
    decide(root, "wait")
    calls = [
        {
            "operation": "partition_dataset",
            "parameters": {
                "source_cell": str(dataset.active_cell.pk),
                "name": f"Split {seed}",
                "recipe": {"seed": seed, "fractions": {"train": 0.75, "development": 0.25}},
            },
        }
        for seed in (42, 43)
    ]
    first = decide(child, "partition_dataset", calls=calls)
    assert lifecycle.pending().filter(run__task=child).count() == 2
    status = decide(child, "inspect_receipt", parameters={"action": str(first.pk)})
    assert status.state == "succeeded", status.result
    assert runtime.claim(child.pk) is None
    partition_plans.build(first.result["partition"])
    lifecycle.reconcile(first.pk)
    assert lifecycle.waiting(child)
    assert runtime.claim(root.pk) is None
    resumed = runtime.claim(child.pk)
    assert resumed is not None
    delivered = [
        item
        for item in resumed.packet["context"]["inputs"]["items"]
        if item["kind"] == "native_settled"
    ]
    assert [item["input"]["action"] for item in delivered] == [str(first.pk)]
    assert not runtime.claim(child.pk)


def test_native_assignment_survives_unrelated_plan_change_and_episode_expiry():
    root = root_task()
    dataset = Dataset.objects.create(project=root.project, name="Independent source")
    land.land_rows(dataset, [{"input": f"case {i}", "expected_output": str(i)} for i in range(8)])
    dataset.refresh_from_db()
    assigned = definition(root, "data")
    assigned["scope"]["operations"].append("partition_dataset")
    required = {
        "key": "data",
        "description": "Publish independent dataset partitions",
        "output_kind": "artifact",
        "operation": "partition_dataset",
        "validity": "pinned_snapshot",
    }
    changed = decide(
        root,
        "revise_plan",
        expected_plan_revision=0,
        text="Partition the source",
        assignments=[assigned],
        obligations=[required],
    )
    assert changed.state == "succeeded", changed.result
    scheduling.advance(root, cause="release")
    child = root.children.get()
    run = runtime.claim(child.pk)
    assert runtime.mark_calling(run)
    assert runtime.accept(
        run,
        decision_response(
            operation="partition_dataset",
            parameters={
                "source_cell": str(dataset.active_cell.pk),
                "name": "Independent partitions",
                "recipe": {"seed": 42, "fractions": {"train": 0.75, "development": 0.25}},
            },
        ),
        {},
    )
    update = decide(
        root,
        "revise_plan",
        expected_plan_revision=plans.snapshot(root).revision,
        obligations=[{**obligation("optional"), "required": False}],
        text="Retain optional follow-up",
    )
    assert update.state == "succeeded", update.result
    runtime.apply(run)
    action = run.action
    assert action.state == "succeeded" and action.native_state == "running", action.result
    child.deadline = timezone.now() - timedelta(seconds=1)
    child.save(update_fields=["deadline"])
    tasks.expire_episode(child)
    partition_plans.build(action.result["partition"])
    lifecycle.reconcile(action.pk)
    action.refresh_from_db()
    child.refresh_from_db()
    assert action.native_state == "succeeded", action.result
    assert child.state == "failed"
    final = decide(
        root,
        "finish",
        text="Published both retained partitions",
        nominations=[{"obligation": {"key": "data", "revision": 1}, "actions": [action.pk]}],
    )
    assert final.state == "succeeded", final.result
    assert len(final.result["outputs"]["artifact"]) == 2


@pytest.mark.parametrize("condition", ["available", "deleted", "ambiguous", "reader_revoked"])
def test_direct_artifact_is_revalidated_before_delivery(condition):
    user = make_user()
    project = make_project(member=user)
    agent = ManagedAgent.objects.create(
        project=project,
        created_by=user,
        name="Evaluator",
        goal="Publish grading suites",
        request_key="evaluator",
        fingerprint="b" * 64,
    )
    task = tasks.admit(
        project,
        user,
        agent=agent,
        source="direct",
        event_key="publish-suite",
        objective="Publish a reusable grading suite",
        payload={},
        deliverable="artifact",
    )
    published = decide(
        task,
        "publish_evaluation_set",
        parameters={
            "name": "Exact match",
            "description": "Check the supplied expected output",
            "criteria": [
                {
                    "name": "Matches",
                    "type": "deterministic",
                    "source": "def evaluate(span):\n    return float(span.output == span.expected)",
                }
            ],
        },
    )
    assert published.state == "succeeded", published.result
    if condition == "deleted":
        EvalSet.objects.get(pk=published.result["eval_set"]).delete()
    if condition == "reader_revoked":
        task.grant["operations"] = ["publish_evaluation_set"]
        task.save(update_fields=["grant"])
    if condition == "ambiguous":
        second = decide(
            task,
            "publish_evaluation_set",
            parameters={**published.arguments["parameters"], "name": "Alternative"},
        )
        assert second.state == "succeeded", second.result
    final = decide(task, "finish", text="The grading suite is ready")
    task.refresh_from_db()
    if condition != "available":
        assert final.state == "failed" and task.state == "running"
        if condition != "ambiguous":
            return
        final = decide(task, "finish", text="Use exact match", evidence_actions=[published.pk])
        task.refresh_from_db()
    assert final.state == "succeeded", final.result
    assert task.result["outputs"]["artifact"] == [f"eval_set:{published.result['eval_set']}"]
    assert task.result["evidence"] == [f"action:{published.pk}"]
    assert not plans.snapshot(task).obligations


def test_task_checklist_merges_without_assignments_or_evidence():
    root = root_task()
    todo = {"id": "a", "content": "Review inventory", "status": "in_progress"}
    write = decide(root, "todo_list", todos=[todo])
    assert write.result["todos"] == [todo]
    done = {**todo, "status": "completed"}
    child = {"id": "b", "parent": "a", "status": "pending", "content": "Verify evidence"}
    merged = decide(root, "todo_list", todos=[done, child], merge=True)
    assert merged.result["todos"] == [done, child]
    assert merged.result["revision"] == write.result["revision"] + 1
    assert decide(root, "todo_list").result == merged.result
    other = tasks.submit_request(
        root.project, root.created_by, text="Different task", request_key="other-list"
    )
    assert not decide(other, "todo_list").result["todos"]
    assert not root.children.exists() and not plans.snapshot(root).obligations
    assert decide(root, "finish", text="Reviewed").result["outputs"] == {}


def test_headless_parallel_delegation_joins_before_reserving_a_turn():
    task = root_task()
    bots = managed_agents.install_specialists(task.project)
    response = decide(
        task,
        "delegate_task",
        tasks=[{"agent_id": str(bot.pk), "goal": "Investigate independently"} for bot in bots[:2]],
    )
    assert response.state == "succeeded", response.result
    first, second = task.children.order_by("id")
    assert decide(first, "finish", text="First finding").state == "succeeded"
    assert runtime.claim(task.pk) is None
    assert decide(second, "finish", text="Second finding").state == "succeeded"
    resumed = runtime.claim(task.pk)
    assert resumed.step == 2
    events = objectives.pending_inputs(task).filter(
        pk__in=resumed.packet["context"]["inputs"]["offered_ids"], kind="feedback_received"
    )
    assert set(events.values_list("task_id", flat=True)) == {first.pk, second.pk}


def test_provider_prefix_is_stable_when_a_new_tool_round_arrives():
    task = root_task()
    decide(task, "read_project_records", parameters={"kind": "dataset"})
    first = provider_messages.messages(runtime.decision_packet(task))
    decide(task, "read_project_records", parameters={"kind": "dataset", "limit": 1})
    second = provider_messages.messages(runtime.decision_packet(task))
    end = max(i for i, m in enumerate(first) if m["role"] == "tool") + 1
    assert first[:end] == second[:end]
    assert len([m for m in second if m.get("name") == "read_project_records"]) == 2


@pytest.mark.parametrize("deliverable", ["artifact", "execution", "product_verdict"])
def test_sourced_gap_returns_unmet_for_each_required_output_kind(deliverable):
    user = make_user()
    project = make_project(member=user)
    task = tasks.submit_request(
        project,
        user,
        text="Produce the requested output",
        request_key="unavailable-output",
        deliverable=deliverable,
    )
    planned = decide(
        task,
        "revise_plan",
        expected_plan_revision=0,
        text="Check whether a source dataset exists",
        obligations=[obligation("source")],
    )
    assert planned.state == "succeeded", planned.result
    read = decide(task, "read_project_records", parameters={"kind": "dataset"})
    result = decide(
        task, "report_gap", text="No source dataset is available", evidence_actions=[read.pk]
    )
    assert result.state == "succeeded", result.result
    task.refresh_from_db()
    assert task.state == "failed" and task.objective_record.outcome == "unmet"


@pytest.mark.parametrize("forwarded", [False, True])
def test_feedback_provenance_is_rechecked_for_self_and_forwarded_messages(forwarded):
    root = root_task()
    planned = decide(
        root,
        "revise_plan",
        expected_plan_revision=0,
        text="Read the source inventory",
        obligations=[obligation("inventory")],
    )
    assert planned.state == "succeeded", planned.result
    source = decide(root, "read_project_records", parameters={"kind": "dataset"})
    actor = root
    recipient = None
    if forwarded:
        parent_definition = definition(root, "parent")
        parent = admit_assignment(
            root,
            assignment_definition(
                root,
                ManagedAgent.objects.get(pk=parent_definition["agent_id"]),
                key="parent",
                brief="Coordinate evidence",
                decision_allowance=10,
                max_children=1,
                receipt_bindings=[source.pk],
            ),
        )
        child_definition = definition(root, "child")
        actor = admit_assignment(
            parent,
            assignment_definition(
                parent,
                ManagedAgent.objects.get(pk=child_definition["agent_id"]),
                key="child",
                brief="Report the inherited evidence",
                receipt_bindings=[source.pk],
            ),
        )
        recipient = {"key": "parent", "revision": 1}
        tasks.end_episode(parent, reason="turnover", summary="Parent decision episode ended")
    result = decide(
        actor,
        "send_feedback",
        text="Private source inventory finding",
        feedback={"recipient": recipient, "outcome": "delivered", "actions": [source.pk]},
    )
    assert result.state == "succeeded", result.result
    offered = objectives.offered_inputs(root)
    notices = [
        item
        for item in offered["items"]
        if item["input"].get("summary") == "Private source inventory finding"
    ]
    assert len(notices) == 1
    notice_id = notices[0]["id"]
    root.grant["operations"] = ["inspect_receipt"]
    root.save(update_fields=["grant"])
    hidden = next(
        item for item in objectives.offered_inputs(root)["items"] if item["id"] == notice_id
    )
    assert hidden["input"].get("unavailable")
    assert "Private source inventory finding" not in json.dumps(hidden)


def test_lead_can_inspect_then_start_ready_work_and_extend_the_plan():
    root = root_task()
    early = decide(root, "read_project_records", parameters={"kind": "dataset"})
    assert early.state == "succeeded", early.result
    first = decide(
        root,
        "revise_plan",
        expected_plan_revision=0,
        text="Prepare the source",
        assignments=[definition(root, "prepare")],
        obligations=[obligation("prepare")],
    )
    assert first.state == "succeeded", first.result
    assert set(root.children.values_list("assignment_key", flat=True)) == {"prepare"}
    added = decide(
        root,
        "revise_plan",
        expected_plan_revision=plans.snapshot(root).revision,
        text="Prepare the source and train on it",
        assignments=[definition(root, "train")],
        obligations=[obligation("train")],
    )
    assert added.state == "succeeded", added.result
    inspected = decide(root, "inspect_plan")
    assert inspected.state == "succeeded", inspected.result
    assert set(root.children.values_list("assignment_key", flat=True)) == {"prepare", "train"}


def test_native_round_keeps_valid_siblings_and_matches_each_provider_result(fake_llm):
    root = root_task()
    batch = decision_response(
        operation="calls",
        calls=[
            {"operation": "inspect_plan"},
            {"operation": "search_tools", "parameters": {"query": "first"}},
            {"operation": "search_tools", "parameters": {"query": "second"}},
            {"operation": "inspect_plan"},
            {"operation": "search_tools", "parameters": {"query": "third"}},
            {"operation": "unknown" * 30},
        ],
    )
    calls = batch["tool_calls"]
    for call in calls:
        call["id"] = "call_0"
    calls[1]["function"]["arguments"] = '{"query":"first","query":"second"}'
    calls[4].pop("id")
    fake_llm.on(lambda req: req.is_agent_turn, batch)
    runtime.advance(root.pk)
    actions = list(AgentAction.objects.filter(run__task=root).order_by("run__step"))
    assert [(item.operation, item.state) for item in actions] == [
        ("inspect_plan", "succeeded"),
        ("search_tools", "failed"),
        ("search_tools", "succeeded"),
        ("search_tools", "succeeded"),
        ("invalid_tool_call", "failed"),
    ]
    assert actions[1].result["code"] == "duplicate_json_property"
    assert actions[2].arguments["parameters"]["query"] == "second"
    assert actions[3].arguments["parameters"]["query"] == "third"
    assert len({item.retained["tool_call_id"] for item in actions}) == len(actions)
    assert root.runs.model_decisions().count() == 1
    fake_llm.on(lambda req: req.is_agent_turn, decision_response(operation="inspect_plan"))
    runtime.advance(root.pk)
    request = fake_llm.requests[-1]
    assert "response_format" not in request.body
    ids = [c["id"] for m in request.messages if m["role"] == "assistant" for c in m["tool_calls"]]
    results = [m["tool_call_id"] for m in request.messages if m["role"] == "tool"]
    assert ids == results and len(ids) == len(set(ids))
    assert actions[0].retained["tool_call_id"] in results
    assert root.runs.latest("step").action.retained["tool_call_id"] not in results


def test_tool_shaped_assistant_text_never_dispatches(fake_llm):
    task = root_task()
    fake_llm.on(
        lambda req: req.is_agent_turn, json.dumps(decision_response(operation="inspect_plan"))
    )
    runtime.advance(task.pk)
    run = task.runs.get()
    assert run.state == "invalid_response"
    assert not AgentAction.objects.filter(run=run).exists()
    task.refresh_from_db()
    assert task.state == "queued" and task.result["validation"]["code"] == "missing_tool_calls"
    fake_llm.on(lambda req: req.is_agent_turn, decision_response(operation="inspect_plan"))
    runtime.advance(task.pk)
    assert task.runs.latest("step").action.state == "succeeded"


def test_finish_cannot_consume_feedback_received_during_provider_call():
    task = root_task()
    run = runtime.claim(task.pk)
    assert runtime.mark_calling(run)
    event = objectives.record_input(
        task.objective_record,
        task=task,
        key="later",
        kind="input_received",
        payload={"text": "Include the newer records"},
    )
    assert runtime.accept(run, decision_response(operation="finish", text="Done"), {})
    runtime.apply(run)
    task.refresh_from_db()
    assert task.state not in tasks.STOPPED
    assert event.pk in runtime.claim(task.pk).packet["context"]["inputs"]["offered_ids"]


def test_changing_pages_do_not_look_like_repeating_tool_rounds():
    task = root_task()
    for _ in range(3):
        for query in ("reports", "data", "signals"):
            decide(task, "search_tools", parameters={"query": query})
    assert runtime.packet(task)["read_recovery"]["period"] == 3
    decide(task, "search_tools", parameters={"query": "models"})
    assert "read_recovery" not in runtime.packet(task)


@pytest.mark.parametrize(
    "requested", [None, {}, {"max_steps": 7}, {"operation_timeout_seconds": 1801}]
)
def test_delegation_inherits_omitted_limits_without_enlarging_explicit_grants(requested):
    user = make_user()
    task = tasks.submit_request(
        make_project(member=user),
        user,
        text="Measure the inventory",
        request_key="bounded",
        limits={"max_steps": 12, "max_concurrent": 2, "operation_timeout_seconds": 1800},
    )
    assigned = definition(task, "reader")
    if requested is None:
        assigned["scope"].pop("limits")
    else:
        assigned["scope"]["limits"] = requested
    action = decide(
        task,
        "revise_plan",
        assignments=[assigned],
        obligations=[obligation("reader")],
        text="Inspect the records",
        expected_plan_revision=0,
    )
    if requested and "operation_timeout_seconds" in requested:
        assert action.state == "failed" and not task.children.exists()
        return
    assert action.state == "succeeded", action.result
    child = task.children.get()
    assert child.grant["operation_timeout_seconds"] == 1800
    assert child.grant["max_concurrent"] == 2
    assert child.grant["max_steps"] == (requested or {}).get("max_steps", 12)
    assert plans.snapshot(task).assignments[0].scope.limits.max_steps == child.grant["max_steps"]


def test_specialist_admission_honours_a_narrower_decision_grant():
    root = root_task()
    assigned = definition(root, "reader")
    assigned["scope"]["limits"] = {"max_steps": 1, "max_decision_spend_usd": "0"}
    child = admit_assignment(
        root,
        plans.AssignmentDefinition.model_validate(assigned),
        obligations=[obligation("reader")],
    )
    assert budgets.remaining(child) == 1
    run = runtime.claim(child.pk)
    assert not runtime.mark_calling(run)
    run.refresh_from_db()
    assert run.state == "denied" and run.task.result["reason"] == "budget"
    assert budgets.remaining(child) == 0


@pytest.mark.parametrize("admit_parent", [False, True])
def test_nested_decisions_follow_logical_ownership_before_parent_starts(admit_parent):
    root = root_task()
    parent = definition(root, "parent")
    parent["scope"].update(max_children=3, decision_allowance=6, limits={"max_concurrent": 1})
    first, second, last = [definition(root, name) for name in ("first", "second", "last")]
    for item in (first, second, last):
        item["parent_assignment"] = {"key": "parent", "revision": 1}
        item["scope"].pop("limits")
    last["scope"]["decision_allowance"] = 1
    entries = [first, second, last, parent]
    plans.update_assignments(
        root,
        expected_revision=0,
        assignments=entries,
        obligations=[obligation(d["key"]) for d in entries],
        reason="Inspect independent sources",
        cause="initial",
    )

    def start(key):
        return tasks.admit_assignment(
            root,
            plans.AssignmentRef(key=key, revision=1),
            expected_plan=plans.snapshot(root).revision,
        )

    if admit_parent:
        start("parent")
    reader = start("first")
    second_reader = start("second")
    assert budgets.remaining(second_reader) == 4
    sibling = start("last")
    assert runtime.claim(reader.pk)
    assert runtime.claim(sibling.pk) is None
    assert budgets.remaining(sibling) == 1


def test_results_index_cannot_make_progress_by_observing_itself():
    task = root_task()
    decide(task, "read_project_records", parameters={"kind": "dataset"})
    pages = []
    for index in range(9):
        action = decide(
            task,
            "inspect_task_context",
            parameters={
                **context.versions(task),
                "section": "results",
                "item_offset": 0,
                "item_limit": 50 if index % 2 else 100,
            },
        )
        pages.append(action.result["fingerprint"])
        task.refresh_from_db()
        if task.state in tasks.STOPPED:
            break
    assert len(set(pages)) == 1
    assert len(pages) < 9 and task.result["reason"] == "no_new_evidence"
    assert runtime.claim(task.pk) is None


@pytest.mark.parametrize(
    "role,operation",
    [
        ("training", "train_model"),
        ("data", "partition_dataset"),
        ("benchmarking", "publish_evaluation_set"),
    ],
)
def test_specialist_proposal_returns_through_plain_text_without_execution(
    fake_llm, role, operation
):
    ctx = mcp_context()
    if role == "training":
        _, dataset, _, _ = training_setup(ctx)
        parameters = {
            "name": "Candidate",
            "base_model": "Qwen/Qwen3.5-9B",
            "cell": str(dataset.active_cell.pk),
            "epochs": 1,
        }
    elif role == "data":
        dataset = Dataset.objects.create(project=ctx.project, name="Source")
        land.land_rows(
            dataset,
            [
                {
                    "messages": [
                        {"role": "user", "content": f"question {i}"},
                        {"role": "assistant", "content": f"answer {i}"},
                    ]
                }
                for i in range(16)
            ],
        )
        parameters = {
            "source_cell": str(dataset.source.pk),
            "name": "Split",
            "recipe": {"seed": 42, "fractions": {"train": 0.75, "development": 0.25}},
        }
    else:
        parameters = {
            "name": "Criteria",
            "description": "Proposed",
            "criteria": [
                {
                    "name": "Delivered",
                    "type": "deterministic",
                    "source": "def evaluate(span):\n    return float(bool(span.output))",
                }
            ],
        }
    root = tasks.submit_request(
        ctx.project, ctx.user, text="Propose only", request_key="proposal", deliverable="proposal"
    )
    agent = next(a for a in managed_agents.install_specialists(ctx.project) if a.specialty == role)
    delegation = decide(
        root,
        "delegate_task",
        tasks=[{"agent_id": str(agent.pk), "goal": "Return a plan", "operation": operation}],
    )
    assert delegation.state == "succeeded", delegation.result
    child = root.children.get()
    root.refresh_from_db()
    assert root.state == "waiting"
    assert runtime.advance(root.pk)["wake_deadline"] == root.deadline.timestamp()
    assert runtime.claim(root.pk) is None
    receipt = decide(child, operation, parameters=parameters)
    assert receipt.state == "succeeded" and receipt.result["state"] == "proposed", receipt.result
    assert not receipt.native_state
    assert not FinetuningJob.objects.filter(project=ctx.project).exists()
    fake_llm.on(lambda request: request.is_agent_turn, "Plan ready.")
    runtime.advance(child.pk)
    child.refresh_from_db()
    assert child.state == "succeeded", child.runs.latest("step").action.result
    assert child.result["outputs"]["proposal"] == [f"action:{receipt.pk}"]
    assert not {
        tool["function"]["name"] for tool in fake_llm.requests[-1].body["tools"]
    }.intersection({"revise_plan", "continue_assignment", "delegate_task"})
    assert not runtime.predecessor_result(child, root).get("unavailable")
    caller = Caller(ctx.project, root.event.created_at, task=root)
    shared = resources.inspect_receipt(caller, resources.Receipt(action=str(receipt.pk)))
    assert shared["outputs"] == child.result["outputs"]
    assert "plan" not in shared
    fake_llm.on(lambda request: request.is_agent_turn, "Here is the proposed plan.")
    runtime.advance(root.pk)
    root.refresh_from_db()
    assert (
        root.state == "succeeded"
        and root.result["outputs"]["proposal"] == child.result["outputs"]["proposal"]
    )
    assert root.steps == 2


def test_text_answer_closes_without_fabricating_an_external_effect(fake_llm):
    task = root_task()
    fake_llm.on(lambda request: request.is_agent_turn, "The project is ready.")
    runtime.advance(task.pk)
    task.refresh_from_db()
    assert task.state == "succeeded"
    assert task.result["summary"] == "The project is ready."
    assert not task.result["outputs"]
    assert task.steps == 1


def test_launch_completion_retains_authority_for_accepted_job():
    ctx = mcp_context(["read", "write"])
    _, dataset, _, _ = training_setup(ctx)
    task = tasks.submit_request(
        ctx.project,
        ctx.user,
        text="Launch only",
        request_key="launch",
        deliverable="launch",
        operations=["train_model", "read_project_records"],
    )
    action = decide(
        task,
        "train_model",
        parameters={
            "name": "Candidate",
            "base_model": "Qwen/Qwen3.5-9B",
            "cell": str(dataset.active_cell.pk),
            "epochs": 1,
        },
    )
    assert action.native_state == "running", action.result
    finish = decide(task, "finish", text="Queued")
    task.refresh_from_db()
    assert task.state == "succeeded", finish.result
    job = FinetuningJob.objects.get(project=ctx.project)
    assert str(job.pk) in str(task.result["outputs"]["launch"])
    training.require_submission_authority(job)
    task.grant["operations"] = ["read_project_records"]
    task.save(update_fields=["grant"])
    with pytest.raises(InputValidationError):
        training.require_submission_authority(job)


def test_invalid_tool_responses_end_after_three_strikes(fake_llm):
    task = root_task()
    for _ in range(3):
        fake_llm.on(lambda request: request.is_agent_turn, '{"operation":"unregistered"}')
        runtime.advance(task.pk)
    task.refresh_from_db()
    assert task.state == "failed" and task.result["completion"] == "partial"
    assert not AgentAction.objects.filter(run__task=task).exists()


def test_unchanged_failed_calls_stop_after_five_attempts():
    task = root_task()
    for _ in range(5):
        action = decide(task, "describe_operation", text="no_such_operation")
        assert action.state == "failed"
    task.refresh_from_db()
    assert task.state == "failed" and task.result["reason"] == "repeated_failure"


def test_publication_and_matching_proposal_are_delivered_together():
    ctx = mcp_context()
    _, dataset, _, _ = training_setup(ctx)
    task = tasks.submit_request(
        ctx.project,
        ctx.user,
        text="Split then propose",
        request_key="publish-propose",
        deliverable="artifact",
        operations=["partition_dataset", "estimate_training_plan", "read_project_records"],
    )
    split = decide(
        task,
        "partition_dataset",
        parameters={
            "name": "Split",
            "source_cell": str(dataset.active_cell.pk),
            "recipe": {"seed": 42, "fractions": {"train": 0.5, "development": 0.5}},
        },
    )
    partition_plans.build(split.result["partition"])
    lifecycle.reconcile(split.pk)
    split.refresh_from_db()
    train = next(member for member in split.result["members"] if member["role"] == "train")
    estimate = decide(
        task,
        "estimate_training_plan",
        parameters={
            "name": "Candidate",
            "base_model": "Qwen/Qwen3.5-9B",
            "cell": train["cell"],
            "epochs": 1,
        },
    )
    assert estimate.state == "succeeded", estimate.result
    result = decide(task, "finish", text="Prepared a candidate")
    assert result.state == "succeeded", result.result
    assert result.result["outputs"]["proposal"] == [f"action:{estimate.pk}"]
    assert f"cell:{train['cell']}" in result.result["outputs"]["artifact"]
    assert not FinetuningJob.objects.filter(project=ctx.project).exists()


def test_read_only_training_plan_can_be_retained_without_launch_authority():
    ctx = mcp_context()
    _, dataset, _, _ = training_setup(ctx)
    task = tasks.submit_request(
        ctx.project,
        ctx.user,
        text="Propose training",
        request_key="estimate",
        deliverable="proposal",
        operations=["estimate_training_plan", "read_project_records"],
    )
    estimate = decide(
        task,
        "estimate_training_plan",
        parameters={
            "name": "Candidate",
            "base_model": "Qwen/Qwen3.5-9B",
            "cell": str(dataset.active_cell.pk),
            "epochs": 1,
        },
    )
    assert estimate.state == "succeeded", estimate.result
    result = decide(task, "finish", text="Ready")
    assert result.result["outputs"]["proposal"] == [f"action:{estimate.pk}"]
    assert not FinetuningJob.objects.filter(project=ctx.project).exists()


def test_changed_training_source_cannot_certify_a_proposal():
    ctx = mcp_context()
    _, dataset, _, _ = training_setup(ctx)
    task = tasks.submit_request(
        ctx.project,
        ctx.user,
        text="Plan training",
        request_key="source",
        deliverable="proposal",
        operations=["train_model", "read_project_records"],
    )
    cell = dataset.active_cell
    action = decide(
        task,
        "train_model",
        parameters={
            "name": "Candidate",
            "base_model": "Qwen/Qwen3.5-9B",
            "cell": str(cell.pk),
            "epochs": 1,
        },
    )
    assert action.result["state"] == "proposed"
    cell.fingerprint = "b" * 64
    cell.save(update_fields=["fingerprint"])
    assert decide(task, "finish", text="Ready").state == "failed"
    assert not FinetuningJob.objects.filter(project=ctx.project).exists()


def test_specialist_gets_one_correction_for_invalid_plain_completion(fake_llm):
    root = root_task()
    child = admit_assignment(
        root,
        plans.AssignmentDefinition.model_validate(definition(root, "reader")),
        obligations=[obligation("reader")],
    )
    for _ in range(2):
        fake_llm.on(lambda request: request.is_agent_turn, "Ready.")
        runtime.advance(child.pk)
    child.refresh_from_db()
    assert child.state == "failed" and child.result["reason"] == "invalid_output"


def test_advanced_plan_schema_expands_on_demand_without_relaxing_validation():
    task = root_task()
    packet = runtime.decision_packet(task)
    contract = packet["decision_contract"]
    assert len(json.dumps(contract["tools"])) < len(
        json.dumps(decision_contracts.validation_tools(contract))
    )
    with pytest.raises(decision_contracts.InvalidDecisionError):
        decision_contracts.decode(
            packet["decision_contract"],
            decision_response(
                operation="revise_plan",
                expected_plan_revision=0,
                assignments=[{"key": "invalid"}],
                text="Incomplete",
            ),
        )
    decide(task, "inspect_plan")
    expanded = runtime.decision_packet(task)
    assert (
        decision_contracts.validation_tools(expanded["decision_contract"])
        == expanded["decision_contract"]["tools"]
    )


def test_training_proposal_survives_an_identical_rate_refresh_only():
    def quote(time, rate):
        return {
            "forecast": {"rate_card": {"rates": {"gpu_hour_cost_h100": rate}, "fetched_at": time}},
            "fingerprint": f"quote-{time}-{rate}",
        }

    original = training.proposal_identity(quote("10:00", 4.29))
    assert training.proposal_identity(quote("10:05", 4.29)) == original
    assert training.proposal_identity(quote("10:05", 4.30)) != original


@pytest.mark.parametrize(
    "path,operation",
    [
        ("capabilities", "inspect_workload"),
        ("datasets", "partition_dataset"),
        ("datasets", "train_model"),
        ("evaluations/runs", "inspect_evaluation_scores"),
    ],
)
def test_default_chat_offers_relevant_tools_without_a_handoff(path, operation):
    ctx = mcp_context()
    managed_agents.install_specialists(ctx.project)
    chat = tasks.create_chat(ctx.project, ctx.user, "direct")
    task = tasks.send(
        chat,
        text=f"Use [source](/{path}/{uuid4()}?projectId={ctx.project.pk})",
        request_key="start",
    )
    packet = runtime.decision_packet(task)
    assert operation in packet["decision_contract"]["operations"]
    assert packet["context"]["delegation"]["available"]
    assert not task.children.exists()


def test_lead_uses_only_enabled_specialty_writes_under_the_task_grant():
    task = root_task()
    roles = {bot.specialty: bot for bot in managed_agents.install_specialists(task.project)}

    def writes():
        return {op["name"] for op in runtime.packet(task)["operations"] if op["effect"] != "read"}

    assert {"partition_dataset", "train_model", "benchmark_checkpoint"} <= writes()
    roles["training"].enabled = False
    roles["training"].save(update_fields=["enabled"])
    assert "train_model" not in writes()
    assert "benchmark_checkpoint" in writes()
    task.grant["operations"] = ["read_project_records"]
    task.save(update_fields=["grant"])
    assert not writes()


def test_chat_proposal_uses_default_tools_and_stops_before_dispatch():
    ctx = mcp_context("write")
    _, dataset, _, _ = training_setup(ctx)
    managed_agents.install_specialists(ctx.project)
    chat = tasks.create_chat(ctx.project, ctx.user, "direct")
    args = {
        "operation": "message",
        "chat": str(chat.pk),
        "request_key": "plan",
        "text": f"Train [source](/datasets/{dataset.pk}?projectId={ctx.project.pk})",
        "deliverable": "proposal",
    }
    response = call_tool("overmind_chat", args, ctx)
    assert not response.isError, response.content
    task = AgentTask.objects.get(pk=response.structuredContent["chat"]["tasks"][0]["id"])
    assert not call_tool("overmind_chat", args, ctx).isError
    assert call_tool("overmind_chat", {**args, "deliverable": "answer"}, ctx).isError
    assert call_tool(
        "overmind_chat", {**args, "request_key": "change", "deliverable": "answer"}, ctx
    ).isError
    assert "operations" not in task.grant
    receipt = decide(
        task,
        "train_model",
        parameters={
            "name": "Candidate",
            "base_model": "Qwen/Qwen3.5-9B",
            "cell": str(dataset.active_cell.pk),
            "epochs": 1,
        },
    )
    assert receipt.result["state"] == "proposed", receipt.result
    assert task.runs.count() == 1
    assert not task.children.exists()
    assert not FinetuningJob.objects.filter(project=ctx.project).exists()


@pytest.mark.parametrize("mode", ["explicit", "implicit", "nominated"])
def test_specialist_returns_a_failed_operation_as_a_dependency_without_accepting_it(mode):
    root = root_task()
    child = admit_assignment(
        root,
        plans.AssignmentDefinition.model_validate(definition(root, "reader")),
        obligations=[obligation("reader")],
    )
    failure = decide(
        child,
        "read_project_records",
        parameters={"kind": "dataset", "fields": ["unavailable_field"]},
    )
    assert failure.state == "failed"
    result = decide(
        child,
        "finish",
        text="Cannot read the source. Supply the correct field.",
        evidence_actions=[failure.pk],
        unresolved=["Source field"] if mode == "explicit" else [],
        nominations=[{"obligation": {"key": "reader", "revision": 1}, "actions": [failure.pk]}]
        if mode == "nominated"
        else [],
    )
    child.refresh_from_db()
    assert result.state == "succeeded", result.result
    assert child.state == "failed" and child.result["reason"] == "unmet_prerequisite"
    assert child.result["failed_actions"] == [f"action:{failure.pk}"]
    assert not child.result["evidence"] and not child.result["acceptances"]
    assert any(
        i["input"].get("outcome") == "dependency_needed"
        for i in objectives.offered_inputs(root)["items"]
    )


def test_webhook_can_inspect_a_model_and_its_workload_on_the_first_turn():
    user = make_user()
    project = make_project(member=user)
    managed_agents.install_specialists(project)
    task = tasks.admit(
        project,
        user,
        source="webhook",
        event_key="model-release",
        objective="Compare the model to our current workload",
        payload={"model": {"id": "example/candidate"}},
        limits={"max_spend_usd": "3.00"},
    )
    packet = runtime.decision_packet(task)
    assert "evaluate" in packet["context"]["execution_limits"]["cannot_start"]
    assert "inspect_evaluation_scores" not in packet["context"]["execution_limits"]["cannot_start"]
    names = packet["decision_contract"]["operations"]
    assert {
        "search_inference_models",
        "inspect_workload",
        "inspect_evaluation_scores",
        "inspect_dataset_contract",
        "evaluate",
    } <= names.keys()
    task.grant["operations"] = ["inspect_workload"]
    task.save(update_fields=["grant"])
    restricted = runtime.decision_packet(task)
    assert "evaluate" not in restricted["decision_contract"]["operations"]
    assert "execution_limits" not in restricted["context"]


def test_search_matches_can_be_called_together_without_description_rounds():
    task = root_task()
    result = decide(task, "search_tools", parameters={"query": "dataset"})
    matches = [item["name"] for item in result.result["tools"][:3] if "operation" in item["invoke"]]
    assert len(matches) >= 2
    assert set(matches) <= runtime.decision_packet(task)["decision_contract"]["operations"].keys()


def test_interleaved_reads_keep_a_per_request_warning_and_reset_on_change():
    task = root_task()
    for index in range(3):
        seen = decide(task, "read_project_records", parameters={"kind": "dataset"})
        decide(task, "search_tools", parameters={"query": f"query-{index}"})
    packet = runtime.packet(task)
    assert packet["repeated_reads"][0]["action"] == str(seen.pk)
    assert packet["repeated_reads"][0]["count"] == 3
    Dataset.objects.create(project=task.project, name="Fresh version")
    changed = decide(task, "read_project_records", parameters={"kind": "dataset"})
    assert changed.result["total"] == 1
    assert not runtime.packet(task).get("repeated_reads")


def test_handled_direction_stays_visible_without_acknowledging_it_again():
    task = root_task()
    message = "Execute the previously identified action directly"
    event = objectives.record_input(
        task.objective_record,
        task=task,
        key="adjustment",
        kind="input_received",
        payload={"text": message},
    )
    read = decide(task, "inspect_plan", handled_inputs=[event.pk])
    assert read.state == "succeeded"
    packet = runtime.decision_packet(task, limit=6000)
    assert event.pk not in packet["context"]["inputs"]["offered_ids"]
    assert message in json.dumps(provider_messages.messages(packet))


def test_observed_direction_rechecks_access_after_acknowledgement():
    task = root_task()
    source = decide(task, "read_project_records", parameters={"kind": "dataset"})
    child = admit_assignment(
        task,
        plans.AssignmentDefinition.model_validate(definition(task, "reader")),
        obligations=[obligation("reader")],
    )
    feedback = decide(
        task,
        "send_feedback",
        text="Use the pinned source",
        feedback={
            "recipient": {"key": "reader", "revision": 1},
            "outcome": "delivered",
            "actions": [source.pk],
        },
    )
    read = decide(child, "inspect_plan", handled_inputs=[feedback.result["event"]])
    assert read.state == "succeeded"
    assert "Use the pinned source" in json.dumps(runtime.packet(child))
    child.grant["operations"] = []
    child.save(update_fields=["grant"])
    assert "Use the pinned source" not in json.dumps(runtime.packet(child))


def test_repeated_failed_lookup_is_recognized_across_successful_reads():
    task = root_task()
    for _ in range(2):
        failure = decide(task, "describe_operation", text="no_such_operation")
        decide(task, "describe_operation", text="read_project_records")
    assert failure.retained["failure"]["exact"] == 2
    assert failure.result.get("recovery")


def test_duplicate_receipts_keep_call_pairs_and_one_copy_of_the_evidence():
    task = root_task()
    dataset = Dataset.objects.create(project=task.project, name="only once")
    for _ in range(2):
        decide(task, "read_project_records", parameters={"kind": "dataset"})
    messages = provider_messages.messages(runtime.decision_packet(task))
    reads = [
        m
        for m in messages
        if m["role"] == "tool" and json.loads(m["content"])["operation"] == "read_project_records"
    ]
    assert len(reads) == 2
    assert sum(dataset.name in m["content"] for m in reads) == 1
    assert (
        json.loads(reads[-1]["content"])["result"]["same_as"]
        == json.loads(reads[0]["content"])["id"]
    )


def test_nonconsecutive_duplicate_is_blocked_without_stopping_independent_work():
    task = root_task()
    for i in range(5):
        source = decide(task, "read_project_records", parameters={"kind": "dataset"})
        decide(task, "search_tools", parameters={"query": f"unrelated-{i}"})
    blocked = decide(task, "read_project_records", parameters={"kind": "dataset"})
    assert blocked.state == "failed" and str(source.pk) in blocked.result["error"]
    assert blocked.result["code"] == "unchanged_read" and not blocked.result.get(
        "invalid_arguments"
    )
    assert (
        decide(task, "read_project_records", parameters={"kind": "evaluation_set"}).state
        == "succeeded"
    )
    Dataset.objects.create(project=task.project, name="new source")
    changed = decide(task, "read_project_records", parameters={"kind": "dataset"})
    assert changed.result["total"] == 1


def test_batch_blocks_repeated_failures_but_allows_other_lookups():
    task = root_task()
    for index in range(6):
        run = runtime.claim(task.pk)
        assert runtime.mark_calling(run)
        assert runtime.accept(
            run,
            decision_response(
                operation="calls",
                calls=[
                    {"operation": "describe_operation", "text": "unavailable_operation"},
                    {"operation": "search_tools", "parameters": {"query": f"source-{index}"}},
                ],
            ),
            {},
        )
        runtime.apply(run)
    assert run.action.result.get("code") == "repeated_failure"
    assert task.runs.latest("step").action.state == "succeeded"
    assert decide(task, "describe_operation", text="read_project_records").state == "succeeded"
