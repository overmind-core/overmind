from datetime import timedelta

import pytest
from agent_fixtures import decision_response, select_operation
from celery.exceptions import Retry
from django.utils import timezone
from mcp_fixtures import mcp_context

from overbae.models import AgentAction, AgentRun, DataPartitionPlan, Dataset
from overbae.services import managed_agents
from overbae.services.agents import plans, runtime, tasks
from overbae.services.agents.contracts import NativeObservation
from overbae.services.datasets import land, partition_plans
from overbae.services.platform_operations import lifecycle

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


def test_authority_recheck_does_not_adopt_another_workers_observation_claim(fake_llm):
    _, action, _ = admitted_partition(fake_llm)
    first = lifecycle.claim(action.pk)
    first_token = first.native_claim_token
    AgentAction.objects.filter(pk=action.pk).update(
        native_lease_until=timezone.now() - timedelta(seconds=1)
    )
    second = lifecycle.claim(action.pk)
    assert second.native_claim_token != first_token
    reference = first.retained["native_permit"]["references"][0]
    lifecycle.require_authority(
        first, {key: value for key, value in reference.items() if key != "fingerprint"}
    )
    assert first.native_claim_token == first_token
    lifecycle.apply_observation(first, NativeObservation(state="succeeded", result={"stale": True}))
    action.refresh_from_db()
    assert action.native_state == "running"
    assert action.native_claim_token == second.native_claim_token
    assert "stale" not in action.result


def admitted_partition(fake_llm, *, assigned=False, direct=False):
    ctx = mcp_context(["read", "write"])
    role = next(a for a in managed_agents.install_specialists(ctx.project) if a.specialty == "data")
    dataset = Dataset.objects.create(project=ctx.project, name="Cases")
    land.land_rows(
        dataset, [{"input": f"request {i}", "expected_output": f"result {i}"} for i in range(8)]
    )
    dataset.refresh_from_db()
    task = tasks.admit(
        ctx.project,
        ctx.user,
        source="api",
        event_key="partition",
        objective="Split the source",
        agent=None if assigned or direct else role,
        operations=["partition_dataset", "read_project_records"] if direct else None,
        payload={},
    )
    if assigned:
        current = plans.update_assignments(
            task,
            expected_revision=0,
            assignments=[
                {
                    "key": "data",
                    "agent_id": role.pk,
                    "brief": "Split the source",
                    "scope": {
                        "operations": ["partition_dataset", "read_project_records"],
                        "limits": {"max_steps": 30},
                        "decision_allowance": 4,
                        "max_children": 0,
                    },
                }
            ],
            reason="Prepare source partitions",
            cause="prepare",
        )
        task = tasks.admit_assignment(
            task,
            plans.AssignmentRef(key="data", revision=1),
            expected_plan=current.revision,
        )
    select_operation(fake_llm, task, "partition_dataset")
    fake_llm.on(
        lambda request: request.is_agent_turn,
        decision_response(
            **{
                "operation": "partition_dataset",
                "parameters": {
                    "source_cell": str(dataset.active_cell.pk),
                    "name": "Training split",
                    "recipe": {"seed": 42, "fractions": {"train": 0.75, "development": 0.25}},
                },
            }
        ),
    )
    runtime.advance(task.pk)
    action = task.runs.latest("step").action
    assert action.native_state == "running", action.result
    return task, action, DataPartitionPlan.objects.get(pk=action.result["partition"])


def test_explicit_operation_grant_allows_direct_work_without_a_synthetic_delegation(fake_llm):
    task, action, plan = admitted_partition(fake_llm, direct=True)
    partition_plans.build(plan.pk)
    lifecycle.reconcile(action.pk)
    action.refresh_from_db()
    assert action.native_state == "succeeded", action.result
    assert sum(item["rows"] for item in action.result["members"]) == 8
    assert task.objective_record.tasks.count() == 1


@pytest.mark.parametrize(
    "mutation",
    [
        "unrelated_operation",
        "required_operation",
        "cancel",
        "detached",
        "owner_revision",
        "role_disabled",
        "missing_history",
        "wrong_binding",
        "decision_superseded",
    ],
)
def test_native_assignment_authority_uses_retained_permit_and_current_effect_scope(
    fake_llm, mutation
):
    from overbae.core.errors import InputValidationError
    from overbae.models import AgentTaskEvent

    task, action, partition = admitted_partition(fake_llm, assigned=True)
    root = task.parent
    if mutation != "decision_superseded":
        task.deadline = timezone.now() - timedelta(seconds=1)
        task.save(update_fields=["deadline"])
        tasks.expire_episode(task)
    current = plans.snapshot(root)
    definition = current.assignments[0]
    projected = definition.model_copy(
        update={"revision": 2, "task_id": None, "state": "superseded"}
    )
    removed = "partition_dataset" if mutation == "required_operation" else "read_project_records"
    projected.scope = projected.scope.model_copy(
        update={
            "operations": [name for name in projected.scope.operations if name != removed],
        }
    )
    plans.retain_snapshot(
        root,
        current,
        current.model_copy(
            update={
                "revision": current.revision + 1,
                "assignments": [projected],
            }
        ),
        cause="retained-projection",
    )
    if mutation == "cancel":
        lifecycle.cancel(task)
    elif mutation == "detached":
        action.retained["native_observation"]["attachment"] = "detached"
        action.save(update_fields=["retained"])
    elif mutation == "owner_revision":
        objective = task.objective_record
        objective.authority_revision += 1
        objective.save(update_fields=["authority_revision"])
    elif mutation == "role_disabled":
        task.agent.enabled = False
        task.agent.save(update_fields=["enabled"])
    elif mutation in {"missing_history", "wrong_binding"}:
        for event in AgentTaskEvent.objects.filter(
            objective_record=task.objective_record, kind="plan_updated"
        ):
            for item in event.payload["assignments"]:
                if item["revision"] == 1:
                    item["task_id"] = str(root.pk) if mutation == "wrong_binding" else None
            if mutation == "missing_history" and any(
                item["revision"] == 1 for item in event.payload["assignments"]
            ):
                event.delete()
            else:
                event.save(update_fields=["payload"])
    reference = {
        key: value
        for key, value in action.retained["native_permit"]["references"][0].items()
        if key != "fingerprint"
    }
    if mutation == "decision_superseded":
        calls = len(fake_llm.requests)
        runtime.advance(task.pk)
        assert len(fake_llm.requests) == calls
        task.refresh_from_db()
        assert task.state == "failed"
    if mutation not in {"unrelated_operation", "decision_superseded"}:
        with pytest.raises(InputValidationError):
            lifecycle.require_authority(action, reference)
        return
    lifecycle.require_authority(action, reference)
    partition_plans.build(partition.pk)
    partition.refresh_from_db()
    assert partition.state == "completed", partition.error
    lifecycle.reconcile(action.pk)
    action.refresh_from_db()
    assert action.native_state == "succeeded"
    assert task.objective_record.tasks.count() == 2


def test_native_partition_finishes_after_episode_expiry_and_delivers_once(
    fake_llm, monkeypatch, django_capture_on_commit_callbacks
):
    from overbae.tasks.agents import dispatch

    task, action, plan = admitted_partition(fake_llm)
    assert lifecycle.waiting(task)
    task.deadline = timezone.now() - timedelta(seconds=1)
    task.save(update_fields=["deadline"])
    assert runtime.claim(task.pk) is None
    task.refresh_from_db()
    assert task.state == "failed"
    partition_plans.build(plan.pk)
    plan.refresh_from_db()
    assert plan.state == "completed", plan.error
    queued = []
    monkeypatch.setattr(dispatch, "delay", lambda **kwargs: queued.append(kwargs))
    with django_capture_on_commit_callbacks(execute=True):
        tasks.wake_for_receipt(task.project_id, action.pk, "partition")
        tasks.wake_for_receipt(task.project_id, action.pk, "partition")
    for message in queued[:]:
        dispatch.run(**message)
    task.refresh_from_db()
    action.refresh_from_db()
    assert task.state == "failed" and action.native_state == "succeeded"
    assert {member["role"] for member in action.result["members"]} == {"train", "development"}
    objective = task.objective_record
    assert objective.events.filter(kind="native_settled").count() == 1
    assert objective.tasks.count() == 2
    assert objective.active_episode_id != task.pk
    assert len(fake_llm.requests) == 2
    queued.clear()
    with django_capture_on_commit_callbacks(execute=True):
        tasks.wake_for_receipt(task.project_id, action.pk, "partition")
    action.refresh_from_db()
    assert not queued and action.native_next_attempt_at is None


def test_stale_admission_objects_cannot_create_a_second_native_record(fake_llm):
    _, action, _ = admitted_partition(fake_llm)
    stale = AgentAction.objects.get(pk=action.pk)
    stale.native_state = None
    lifecycle.start(stale)
    assert DataPartitionPlan.objects.count() == 1


def test_completion_callback_survives_an_older_reconciliation_claim(
    fake_llm, monkeypatch, django_capture_on_commit_callbacks
):
    from overbae.tasks.agents import dispatch

    task, action, plan = admitted_partition(fake_llm)
    task.deadline = timezone.now() - timedelta(seconds=1)
    task.save(update_fields=["deadline"])
    assert runtime.claim(task.pk) is None
    claimed = lifecycle.claim(action.pk)
    running = lifecycle.operation_for(claimed).settle_action(claimed)
    assert running.state == "running"
    partition_plans.build(plan.pk)
    callbacks, retries = [], []
    monkeypatch.setattr(dispatch, "delay", lambda **kwargs: callbacks.append(kwargs))
    monkeypatch.setattr(
        dispatch, "apply_async", lambda args=(), kwargs=None, **options: retries.append(kwargs)
    )
    with django_capture_on_commit_callbacks(execute=True):
        tasks.wake_for_receipt(task.project_id, action.pk, "partition")
    dispatch.push_request(
        id=str(action.pk), called_directly=False, args=(), kwargs=callbacks[0], retries=0
    )
    try:
        with pytest.raises(Retry):
            dispatch.run(**callbacks[0])
    finally:
        dispatch.pop_request()
    assert len(retries) == 1
    lifecycle.apply_observation(claimed, running)
    dispatch.run(**retries[0])
    action.refresh_from_db()
    task.refresh_from_db()
    assert action.native_state == "succeeded" and task.state == "failed"
    assert task.objective_record.tasks.count() == 2
    assert task.objective_record.events.filter(kind="native_settled").count() == 1


def test_detached_native_receipt_cannot_restore_observation(
    fake_llm, monkeypatch, django_capture_on_commit_callbacks
):
    from overbae.tasks.agents import dispatch

    task, action, _ = admitted_partition(fake_llm)
    action.retained["native_observation"]["attachment"] = "detached"
    action.native_next_attempt_at = None
    action.save(update_fields=["retained", "native_next_attempt_at"])
    queued = []
    monkeypatch.setattr(dispatch, "delay", lambda **kwargs: queued.append(kwargs))
    with django_capture_on_commit_callbacks(execute=True):
        tasks.wake_for_receipt(task.project_id, action.pk, "partition")
    action.refresh_from_db()
    assert not queued and action.native_next_attempt_at is None


def test_consumed_observation_claim_cannot_regress_a_terminal_effect(fake_llm):
    _, action, plan = admitted_partition(fake_llm)
    partition_plans.build(plan.pk)
    claimed = lifecycle.claim(action.pk)
    observed = lifecycle.operation_for(claimed).settle_action(claimed)
    lifecycle.apply_observation(claimed, observed)
    lifecycle.apply_observation(claimed, NativeObservation(state="running"))
    action.refresh_from_db()
    assert action.native_state == "succeeded" and action.native_next_attempt_at is None
    assert action.native_claim_token is None


def test_invalid_permit_does_not_prevent_later_effect_settlement(fake_llm):
    task, action, plan = admitted_partition(fake_llm)
    run = AgentRun.objects.create(task=task, step=3, lease_until=timezone.now())
    broken = AgentAction.objects.create(
        run=run,
        operation="partition_dataset",
        native_state="running",
        native_next_attempt_at=timezone.now() - timedelta(seconds=10),
        retained={"native_permit": {}},
    )
    partition_plans.build(plan.pk)
    lifecycle.reconcile_due()
    action.refresh_from_db()
    broken.refresh_from_db()
    assert action.native_state == "succeeded"
    assert broken.retained["native_observation"]["last_error"] == "native_reconciliation_failed"
    assert broken.native_next_attempt_at > timezone.now()


def test_native_worker_rejects_replaced_source_even_when_new_source_is_valid(fake_llm):
    task, action, plan = admitted_partition(fake_llm)
    replacement = Dataset.objects.create(project=task.project, name="Different cases")
    land.land_rows(
        replacement, [{"input": f"other {i}", "expected_output": f"answer {i}"} for i in range(8)]
    )
    replacement.refresh_from_db()
    plan.source_cell = replacement.active_cell
    plan.source_fingerprint = replacement.active_cell.fingerprint
    plan.save(update_fields=["source_cell", "source_fingerprint"])
    partition_plans.build(plan.pk)
    plan.refresh_from_db()
    assert plan.state == "failed"
    assert not plan.members.exists()
    action.refresh_from_db()
    assert (
        action.retained["native_permit"]["references"][0]["fingerprint"]
        != lifecycle.operation_for(action).native_identity(action)[0]["fingerprint"]
    )


@pytest.mark.django_db(transaction=True)
def test_staged_package_survives_retry_and_revocation_cannot_publish_it(fake_llm):
    from overbae.core.errors import InputValidationError
    from overbae.models import DatasetPipelinePackage, DatasetPipelineRun
    from overbae.services import platform_operations
    from overbae.services.agents import objectives
    from overbae.services.platform_operations.contracts import Caller

    ctx = mcp_context(["read", "write"])
    role = next(a for a in managed_agents.install_specialists(ctx.project) if a.specialty == "data")
    data = Dataset.objects.create(project=ctx.project, name="Source")
    land.land_rows(data, [{"input": "request", "expected_output": "answer"}])
    data.refresh_from_db()
    task = tasks.submit(role, ctx.user, text="Prepare a preview", request_key="staging")
    params = {
        "source_cell": str(data.active_cell.pk),
        "source_fingerprint": data.active_cell.fingerprint,
        "name": "Preview",
        "python": "import sys\nopen(sys.argv[2], 'w').write(open(sys.argv[1]).read())\n",
        "output_schema": {"source_row": "integer"},
        "mode": "preview",
    }
    select_operation(fake_llm, task, "prepare_dataset")
    run = runtime.claim(task.pk)
    assert runtime.mark_calling(run)
    decision = decision_response(operation="prepare_dataset", parameters=params)
    assert runtime.accept(run, decision, {})
    run.refresh_from_db()
    action = AgentAction.objects.create(
        run=run, operation="prepare_dataset", arguments=run.response["calls"][0]
    )
    operation = platform_operations.OPERATIONS["prepare_dataset"]
    caller = Caller(ctx.project, task.event.created_at, action=action, task=task)
    operation.stage(caller, params)
    action.refresh_from_db()
    retained = action.retained["package_staging"]
    operation.stage(caller, params)
    action.refresh_from_db()
    assert action.retained["package_staging"] == retained
    assert not DatasetPipelinePackage.objects.exists() and not DatasetPipelineRun.objects.exists()
    objectives.control(
        ctx.project,
        ctx.user,
        task.objective_record_id,
        "pause",
        expected_revision=1,
        request_key="stop",
    )
    runtime.apply(run)
    assert not DatasetPipelineRun.objects.exists() and not DatasetPipelinePackage.objects.exists()
    with pytest.raises(InputValidationError):
        operation.stage(caller, params)


def test_unavailable_history_remains_visible_without_claim_or_cancellation(fake_llm):
    from overbae.services import platform_operations
    from overbae.services.platform_operations.contracts import Caller

    task, action, _ = admitted_partition(fake_llm)
    action.retained = {
        "native_migration": {"disposition": "unavailable", "reasons": ["membership_missing"]}
    }
    action.native_state = "submission_unknown"
    action.native_next_attempt_at = None
    action.native_claim_token = None
    action.save(
        update_fields=["retained", "native_state", "native_next_attempt_at", "native_claim_token"]
    )
    assert lifecycle.waiting_objective(task.objective_record_id)
    tasks.wake_for_receipt(task.project_id, action.pk, "partition")
    assert lifecycle.claim(action.pk) is None
    lifecycle.cancel(task)
    lifecycle.reconcile(action.pk)
    action.refresh_from_db()
    assert action.native_state == "submission_unknown"
    assert action.native_claim_token is None and action.native_next_attempt_at is None
    action.state = "failed"
    action.save(update_fields=["state"])
    for consumer in (None, task):
        result = platform_operations.execute(
            "inspect_receipt",
            Caller(task.project, task.event.created_at, task=consumer),
            {"action": str(action.pk)},
        )
        observed = result["native_execution"]
        assert observed["state"] == "submission_unknown"
        assert observed["authority_unavailable"] is True
        assert observed["reasons"] == ["membership_missing"]
        assert observed["next_attempt_at"] is None
        assert "native_permit" not in str(result)
    described = tasks.describe_task(task)
    retained = next(item for item in described["actions"] if str(item["id"]) == str(action.pk))
    assert retained["result"]["native_execution"] == observed
