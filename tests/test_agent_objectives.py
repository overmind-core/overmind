from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import uuid4

import pytest
from django.db import close_old_connections
from django.utils import timezone
from factories import make_project, make_user
from mcp_fixtures import call_tool, mcp_context

from overbae.core.errors import InputValidationError
from overbae.models import (
    AgentAction,
    AgentObjective,
    AgentRun,
    AgentTask,
    ManagedAgent,
    ProjectMembership,
)
from overbae.services.agents import budgets, objectives, plans, tasks, triggers

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("state-machines")]


def root_task():
    user = make_user()
    project = make_project(member=user)
    root = tasks.admit(
        project,
        user,
        source="api",
        event_key=str(uuid4()),
        objective="Find useful evidence",
        payload={},
        deliverable="artifact",
        operations=["inspect_trace_evidence"],
    )
    return root, root.objective_record


def input_event(objective, key):
    return objectives.record_input(
        objective,
        task=objective.origin_task,
        key=key,
        kind="signal_received",
        payload={"trace": key},
    )


def control(objective, operation, key, actor=None):
    objective.refresh_from_db()
    return objectives.control(
        objective.project,
        actor or objective.created_by,
        objective.pk,
        operation,
        objective.authority_revision,
        key,
    )


def assignment(root, key, *, allowance=8):
    role = ManagedAgent.objects.create(
        project=root.project,
        created_by=root.created_by,
        name=key,
        goal="Inspect source evidence",
        request_key=key,
        fingerprint="a" * 64,
    )
    return {
        "key": key,
        "agent_id": role.pk,
        "brief": "Inspect the source",
        "scope": {
            "operations": ["inspect_trace_evidence"],
            "limits": {"max_steps": 30},
            "decision_allowance": allowance,
            "max_children": 0,
        },
    }


def test_pause_resume_retries_keep_one_successor_and_do_not_replay_native_work():
    root, objective = root_task()
    prior = {"reason": "prior_interruption", "summary": "Measured inputs", "evidence": ["retained"]}
    root.result = prior
    root.save(update_fields=["result"])
    run = AgentRun.objects.create(task=root, step=1, lease_until=timezone.now(), state="applied")
    action = AgentAction.objects.create(
        run=run,
        operation="run_training",
        native_state="submission_unknown",
        native_deadline=timezone.now() + timedelta(hours=1),
        retained={"native_permit": {"ownership": "owner"}},
        result={"provider_id": "retained-ack"},
    )
    control(objective, "pause", "pause")
    root.refresh_from_db()
    assert root.state == "cancelled" and root.version == 1
    cause = root.result["cancellation"]
    assert cause["source"] == "objective_control" and cause["operation"] == "pause"
    assert cause["actor"] == str(objective.created_by_id)
    assert {key: root.result[key] for key in prior} == prior
    assert objective.events.get(task=root, kind="cancelled").payload == cause
    objective.refresh_from_db()
    revision = objective.authority_revision
    first = objectives.control(
        objective.project, objective.created_by, objective.pk, "resume", revision, "resume"
    )
    again = objectives.control(
        objective.project, objective.created_by, objective.pk, "resume", revision, "resume"
    )
    assert again == first
    root.refresh_from_db()
    assert root.result["cancellation"] == cause
    successor = AgentTask.objects.get(pk=first["task"])
    assert successor.pk != root.pk and successor.objective_record_id == objective.pk
    assert objective.tasks.count() == 2
    action.refresh_from_db()
    assert action.native_state == "cancel_requested" and action.result == {
        "provider_id": "retained-ack"
    }
    assert AgentAction.objects.count() == 1
    with pytest.raises(InputValidationError, match="different"):
        objectives.control(
            objective.project, objective.created_by, objective.pk, "pause", revision, "resume"
        )


@pytest.mark.parametrize("state", ["paused", "completed", "cancelled"])
def test_inactive_objective_retains_inputs_without_revival(state):
    root, objective = root_task()
    if state == "completed":
        root.state = "succeeded"
        root.completed_at = timezone.now()
        root.save(update_fields=["state", "completed_at"])
        objectives.episode_finished(root, outcome="achieved")
    else:
        control(objective, "pause" if state == "paused" else "cancel", state)
    event = input_event(objective, "fresh-signal")
    assert objectives.admit_episode(objective, input_event=event) is None
    objective.refresh_from_db()
    assert objective.state == state and objective.active_episode_id is None
    assert objective.tasks.count() == 1
    assert objective.events.filter(objective_key="fresh-signal").count() == 1


def test_lost_owner_requires_explicit_takeover_even_after_membership_is_recreated():
    root, objective = root_task()
    membership = objective.owner_membership
    membership.delete()
    new_membership = ProjectMembership.objects.create(
        project=objective.project, user=root.created_by
    )
    event = input_event(objective, "new-input")
    assert objectives.admit_episode(objective, input_event=event) is None
    objective.refresh_from_db()
    assert objective.state == "paused" and objective.owner_membership_id is None
    result = control(objective, "take_ownership", "take")
    objective.refresh_from_db()
    assert objective.owner_membership_id == new_membership.pk
    assert objective.created_by_id == root.created_by_id
    assert result["task"] and objective.tasks.count() == 2
    with pytest.raises(InputValidationError):
        control(objective, "take_ownership", "take-again")


def test_concurrent_inputs_share_one_planning_episode_and_retries_keep_original_route():
    root, objective = root_task()
    root.state, root.completed_at = "failed", timezone.now()
    root.save(update_fields=["state", "completed_at"])
    objectives.episode_finished(root)

    def receive(key):
        close_old_connections()
        try:
            current = AgentObjective.objects.get(pk=objective.pk)
            event = input_event(current, key)
            return objectives.admit_episode(current, input_event=event).pk, event.pk
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(receive, ["signal-one", "signal-two"]))
    assert results[0][0] == results[1][0]
    assert objective.tasks.count() == 2
    successor = objective.tasks.get(pk=results[0][0])
    successor.state, successor.completed_at = "failed", timezone.now()
    successor.save(update_fields=["state", "completed_at"])
    objectives.episode_finished(successor)
    same, _ = receive("signal-one")
    assert same == successor.pk and objective.tasks.count() == 2


@pytest.mark.parametrize("owner_lost", [False, True])
def test_stale_specialist_cannot_regain_authority_when_objective_resumes(owner_lost):
    root, objective = root_task()
    current = plans.update_assignments(
        root,
        expected_revision=0,
        assignments=[assignment(root, "read")],
        reason="Inspect source",
        cause="initial",
    )
    specialist = tasks.admit_assignment(
        root, plans.AssignmentRef(key="read", revision=1), expected_plan=current.revision
    )
    assert objectives.require_task(specialist).pk == objective.pk
    if owner_lost:
        objective.owner_membership.delete()
        ProjectMembership.objects.create(project=root.project, user=root.created_by)
        triggers.tick()
        control(objective, "take_ownership", "take")
    else:
        control(objective, "pause", "pause")
        control(objective, "resume", "resume")
    with pytest.raises(InputValidationError, match="execution authority"):
        objectives.require_task(specialist)


def test_input_identity_rejects_changed_content_and_foreign_objectives():
    root, objective = root_task()
    event = input_event(objective, "same")
    assert input_event(objective, "same").pk == event.pk
    with pytest.raises(InputValidationError, match="different content"):
        objectives.record_input(
            objective, task=root, key="same", kind="signal_received", payload={"trace": "different"}
        )
    foreign, _ = root_task()
    with pytest.raises(InputValidationError, match="task's objective"):
        objectives.record_input(
            objective, task=foreign, key="foreign", kind="signal_received", payload={}
        )


def test_resume_cannot_bypass_retained_unsettled_decision():
    root, objective = root_task()
    root.state = "blocked"
    root.save(update_fields=["state"])
    objective.state, objective.active_episode = "paused", None
    objective.wait_conditions = {"task": str(root.pk), "reason": "model_outcome_unknown"}
    objective.save(update_fields=["state", "active_episode", "wait_conditions"])
    run = AgentRun.objects.create(
        task=root, step=1, lease_until=timezone.now(), state="calling", usage={"cost_known": False}
    )
    with pytest.raises(InputValidationError, match="Reconcile"):
        control(objective, "resume", "resume")
    assert objective.tasks.count() == 1
    run.refresh_from_db()
    assert run.state == "calling" and run.usage == {"cost_known": False}


def test_domain_owned_observation_is_not_cancelled_as_an_agent_effect():
    root, objective = root_task()
    run = AgentRun.objects.create(task=root, step=1, lease_until=timezone.now(), state="applied")
    action = AgentAction.objects.create(
        run=run,
        operation="run_evaluation",
        native_state="running",
        retained={"native_permit": {"ownership": "observer"}},
        result={"group": "domain-owned"},
    )
    control(objective, "cancel", "cancel")
    action.refresh_from_db()
    assert action.native_state == "running" and action.result == {"group": "domain-owned"}


def test_bound_trigger_routes_distinct_occurrences_to_one_episode_and_retains_late_input():
    root, objective = root_task()
    trigger = triggers.create(
        root.project,
        root.created_by,
        name="Monitor",
        source="webhook",
        objective="Inspect new evidence",
        objective_id=objective.pk,
        request_key="monitor",
    )
    first = triggers.receive(trigger, "one", {"trace": "one"})
    second = triggers.receive(trigger, "two", {"trace": "two"})
    first, second = triggers.admit(first.pk), triggers.admit(second.pk)
    assert first.task_id == second.task_id == root.pk
    assert first.input_event_id != second.input_event_id
    assert first.objective_record_id == second.objective_record_id == objective.pk
    control(objective, "cancel", "cancel")
    later = triggers.admit(triggers.receive(trigger, "three", {"trace": "three"}).pk)
    assert later.state == "retained" and later.task_id is None and later.input_event_id
    assert objective.tasks.count() == 1


def test_mcp_objective_controls_and_submission_share_retained_identity():
    context = mcp_context(["read", "write"])
    created = call_tool(
        "overmind_task",
        {"operation": "submit", "text": "Inspect project data", "request_key": "root"},
        context,
    )
    assert not created.isError, created.structuredContent
    objective = created.structuredContent["objective"]
    paused = call_tool(
        "overmind_task",
        {
            "operation": "pause",
            "objective_id": objective["id"],
            "expected_authority_revision": objective["authority_revision"],
            "request_key": "pause",
        },
        context,
    )
    assert not paused.isError, paused.structuredContent
    queued = call_tool(
        "overmind_task",
        {
            "operation": "submit",
            "objective_id": objective["id"],
            "text": "New evidence arrived",
            "request_key": "input",
        },
        context,
    )
    assert not queued.isError, queued.structuredContent
    assert queued.structuredContent["task"] is None
    payload = {
        "operation": "resume",
        "objective_id": objective["id"],
        "expected_authority_revision": paused.structuredContent["objective"]["authority_revision"],
        "request_key": "resume",
    }
    resumed, duplicate = (
        call_tool("overmind_task", payload, context),
        call_tool("overmind_task", payload, context),
    )
    assert not resumed.isError, resumed.structuredContent
    assert duplicate.structuredContent == resumed.structuredContent
    assert resumed.structuredContent["admitted_task"]
    assert AgentTask.objects.filter(objective_record_id=objective["id"]).count() == 2


@pytest.mark.parametrize(
    "operation,selectors",
    [
        ("inspect", {}),
        ("cancel", {"task": "task", "objective_id": "objective"}),
        ("recover", {"objective_id": "objective"}),
        ("resume", {"task": "task"}),
        ("submit", {"task": "task"}),
    ],
)
def test_mcp_rejects_ambiguous_or_inapplicable_selectors(operation, selectors):
    context = mcp_context(["read", "write"])
    result = call_tool(
        "overmind_task",
        {"operation": operation, **{key: str(uuid4()) for key in selectors}},
        context,
    )
    assert result.isError
    assert not AgentTask.objects.exists() and not AgentObjective.objects.exists()


def test_rest_controls_scope_authority_and_retain_duplicate_resume():
    from rest_framework.test import APIClient

    root, objective = root_task()
    client = APIClient()
    endpoint = "/api/agent-tasks/objective-control/"
    body = dict(
        objective_id=str(objective.pk),
        operation="pause",
        expected_authority_revision=1,
        request_key="pause",
    )
    assert client.post(endpoint, body, format="json").status_code in {401, 403}
    client.force_authenticate(make_user())
    assert client.post(endpoint, body, format="json").status_code == 404
    colleague = make_user()
    ProjectMembership.objects.create(project=root.project, user=colleague)
    client.force_authenticate(colleague)
    assert client.post(endpoint, body, format="json").status_code == 400
    client.force_authenticate(root.created_by)
    paused = client.post(endpoint, body, format="json")
    assert paused.status_code == 200, paused.data
    assert paused.data["objective"]["state"] == "paused"
    body.update(operation="resume", expected_authority_revision=2, request_key="resume")
    resumed = client.post(endpoint, body, format="json")
    assert resumed.status_code == 200, resumed.data
    assert client.post(endpoint, body, format="json").data == resumed.data
    assert resumed.data["task"] != str(root.pk)
    assert objective.tasks.count() == 2 and not AgentAction.objects.exists()
    body.update(operation="pause", request_key="stale")
    assert client.post(endpoint, body, format="json").status_code == 400


@pytest.mark.parametrize("via_trigger", [False, True])
def test_takeover_transfers_all_orphaned_bound_triggers_atomically(via_trigger):
    root, objective = root_task()
    subscriptions = [
        triggers.create(
            root.project,
            root.created_by,
            name=key,
            source="webhook",
            objective="Observe",
            objective_id=objective.pk,
            request_key=key,
        )
        for key in ("first", "second")
    ]
    successor = make_user()
    member = ProjectMembership.objects.create(project=root.project, user=successor)
    objective.owner_membership.delete()
    triggers.tick()
    triggers.tick()
    objective.refresh_from_db()
    if via_trigger:
        triggers.take_ownership(
            subscriptions[0],
            successor,
            request_key="take",
            expected_revision=objective.authority_revision,
        )
        triggers.take_ownership(
            subscriptions[0],
            successor,
            request_key="take",
            expected_revision=objective.authority_revision,
        )
    else:
        control(objective, "take_ownership", "take", actor=successor)
    objective.refresh_from_db()
    assert (
        objective.owner_membership_id == member.pk and objective.created_by_id == root.created_by_id
    )
    for subscription in subscriptions:
        subscription.refresh_from_db()
        assert subscription.owner_membership_id == member.pk
        occurrence = triggers.receive(subscription, "after-takeover", {})
        assert triggers.admit(occurrence.pk).task_id == objective.active_episode_id


def test_successor_keeps_prior_usage_and_shared_plan():
    from decimal import Decimal

    root, objective = root_task()
    root.steps = 3
    root.save(update_fields=["steps"])
    paid = AgentRun.objects.create(
        task=root,
        step=1,
        lease_until=timezone.now(),
        state="applied",
        usage={"response_cost": "0.42"},
    )
    action = AgentAction.objects.create(run=paid, operation="revise_plan")
    retained = plans.update_assignments(
        root,
        expected_revision=0,
        obligations=[
            {
                "key": "retained",
                "description": "Inspect the evidence",
                "output_kind": "read",
                "validity": "revalidate",
            }
        ],
        reason="Define work",
        cause="define",
        action=action,
    )
    AgentRun.objects.create(
        task=root,
        step=2,
        lease_until=timezone.now(),
        state="applied",
        packet={"spend_hold": {"amount_usd": "0.50"}},
    )
    control(objective, "pause", "pause")
    successor = AgentTask.objects.get(pk=control(objective, "resume", "resume")["task"])
    assert budgets.calls(successor) == 3
    assert budgets.remaining(successor) is None
    assert budgets.spending(successor) == (Decimal("0.42"), Decimal("0.50"), 1)
    AgentRun.objects.create(task=successor, step=1, state="calling", lease_until=timezone.now())
    assert budgets.active_calls(successor) == 1
    assert plans.snapshot(successor).obligations == retained.obligations
    objective.refresh_from_db()
    assert objective.plan_revision == 1


def test_branch_controls_follow_current_objective_owner():
    from rest_framework.test import APIClient

    root, objective = root_task()
    colleague = make_user()
    ProjectMembership.objects.create(project=root.project, user=colleague)
    client = APIClient()
    client.force_authenticate(colleague)
    endpoint = f"/api/agent-tasks/{root.pk}/cancel/"
    response = client.post(endpoint)
    assert response.status_code == 400, response.data
    root.refresh_from_db()
    assert root.state == "queued"
    objective.owner_membership.delete()
    triggers.tick()
    control(objective, "take_ownership", "take", actor=colleague)
    assert client.post(endpoint).status_code == 200
    root.refresh_from_db()
    assert root.created_by_id != colleague.pk and root.state == "cancelled"


def test_successor_does_not_reset_delegation_allowance():
    root, objective = root_task()
    objective.grant["max_children"] = 1
    objective.save(update_fields=["grant"])
    definition = assignment(root, "reader")
    current = plans.update_assignments(
        root,
        expected_revision=0,
        assignments=[definition],
        reason="Inspect source",
        cause="initial",
    )
    tasks.admit_assignment(
        root, plans.AssignmentRef(key="reader", revision=1), expected_plan=current.revision
    )
    control(objective, "pause", "pause")
    successor = AgentTask.objects.get(pk=control(objective, "resume", "resume")["task"])
    with pytest.raises(InputValidationError, match="delegation allowance"):
        plans.update_assignments(
            successor,
            expected_revision=plans.snapshot(successor).revision,
            assignments=[{**definition, "key": "another"}],
            reason="Inspect another source",
            cause="another",
        )
    assert objective.tasks.filter(assignment_key__isnull=False).count() == 1


def test_successor_does_not_charge_child_iterations_against_the_lead():
    root, objective = root_task()
    definition = assignment(root, "ongoing", allowance=8)
    current = plans.update_assignments(
        root,
        expected_revision=0,
        assignments=[definition],
        reason="Inspect source",
        cause="initial",
    )
    child = tasks.admit_assignment(
        root, plans.AssignmentRef(key="ongoing", revision=1), expected_plan=current.revision
    )
    child.steps = 2
    child.save(update_fields=["steps"])
    root.state = "failed"
    root.completed_at = timezone.now()
    root.save(update_fields=["state", "completed_at"])
    objectives.episode_finished(root)
    successor = objectives.admit_episode(objective, input_event=input_event(objective, "continue"))
    assert successor.pk != root.pk
    assert budgets.calls(successor) == 2
    assert budgets.remaining(successor) is None
    assert budgets.remaining(child) == 6
