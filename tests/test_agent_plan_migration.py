import importlib
from copy import deepcopy
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from django.db import transaction
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder
from django.utils import timezone
from jsonschema import ValidationError
from migration_replay import scratch_database

from overbae.models import AgentAction, AgentTask
from overbae.services.agents import findings, plans, runtime
from overbae.services.platform_operations import lifecycle

pytestmark = pytest.mark.covers("migrations")

BEFORE = [("overbae", "0131_agent_objective_constraints")]
AFTER = [("overbae", "0132_agent_plan_contract")]


def retained_objective(apps, *, identifier=None):
    user = apps.get_model("overbae", "User").objects.create(email=f"{uuid4()}@example.test")
    project = apps.get_model("overbae", "Project").objects.create(name="Project", slug=str(uuid4()))
    member = apps.get_model("overbae", "ProjectMembership").objects.create(
        project=project, user=user
    )
    return apps.get_model("overbae", "AgentObjective").objects.create(
        id=identifier or uuid4(),
        project=project,
        created_by=user,
        owner_membership=member,
        request_key=str(uuid4()),
        fingerprint="a" * 64,
        goal="Investigate the platform",
        grant={"families": ["read", "delegate"], "max_children": 6, "max_steps": 30},
    )


def retained_task(apps, objective, *, key=None, parent=None, state="running", grant=None):
    event = apps.get_model("overbae", "AgentEvent").objects.create(
        project_id=objective.project_id,
        created_by_id=objective.created_by_id,
        source="api",
        source_id=str(uuid4()),
        fingerprint="b" * 64,
    )
    role = (
        apps.get_model("overbae", "ManagedAgent").objects.create(
            project_id=objective.project_id,
            created_by_id=objective.created_by_id,
            name=key,
            goal="Inspect platform records",
            request_key=str(uuid4()),
            fingerprint="c" * 64,
        )
        if key
        else None
    )
    task = apps.get_model("overbae", "AgentTask").objects.create(
        project_id=objective.project_id,
        created_by_id=objective.created_by_id,
        objective_record=objective,
        event=event,
        agent=role,
        assignment_key=key,
        assignment_revision=1 if key else None,
        parent=parent,
        root_id=objective.origin_task_id if parent else None,
        request_key=str(uuid4()),
        fingerprint="d" * 64,
        objective="Inspect the source",
        instructions="Inspect",
        state=state,
        version=4,
        steps=3,
        grant=deepcopy(grant if grant is not None else objective.grant),
        deadline=timezone.now() + timedelta(hours=1),
        completed_at=timezone.now() if state in {"succeeded", "failed", "cancelled"} else None,
        result={"retained": "unchanged"},
    )
    if not objective.origin_task_id:
        objective.origin_task = task
        objective.active_episode = task
        objective.save(update_fields=["origin_task", "active_episode"])
    return task


def retained_plan(apps, task, revision, steps):
    objective = task.objective_record
    objective.plan_revision = revision
    objective.save(update_fields=["plan_revision"])
    return apps.get_model("overbae", "AgentTaskEvent").objects.create(
        objective_record=objective,
        task=task,
        objective_key=f"plan:{revision}",
        key=f"plan:{revision}",
        kind="plan_updated",
        payload={
            "revision": revision,
            "steps": deepcopy(steps),
            "actor": str(task.pk),
            "action": None,
            "reason": "Inspect",
        },
    )


def milestone(task, key, *, kind="read", state="open", **extra):
    return {
        "key": key,
        "goal": f"Inspect {key}",
        "owner": str(task.pk),
        "state": state,
        "operation": "read_project_records",
        "evidence": kind,
        "match_json": '{"kind":"dataset"}',
        "references": [],
        **extra,
    }


def retained_run(apps, task, *, state="accepted", action_state="succeeded", **fields):
    run = apps.get_model("overbae", "AgentRun").objects.create(
        task=task,
        step=task.runs.count() + 1,
        lease_until=timezone.now(),
        state=state,
        packet={
            "version": task.version,
            "old_contract": True,
            "spend_hold": {"amount_usd": "2.27"},
        },
        response={} if state == "calling" else {"operation": "delegate", "agent_id": str(uuid4())},
        usage={"provider_request_id": str(uuid4())},
    )
    return apps.get_model("overbae", "AgentAction").objects.create(
        run=run,
        operation="read_project_records",
        state=action_state,
        **fields,
    )


def retained_partition(apps, task):
    dataset = apps.get_model("overbae", "Dataset").objects.create(
        project_id=task.project_id, name="Source"
    )
    cell = apps.get_model("overbae", "Cell").objects.create(
        dataset=dataset,
        position=0,
        title="Source",
        state="ok",
        fingerprint="f" * 64,
        rows=8,
    )
    retained = retained_run(
        apps, task, native_state="running", native_deadline=timezone.now() + timedelta(hours=2)
    )
    partition = apps.get_model("overbae", "DataPartitionPlan").objects.create(
        project_id=task.project_id,
        name="Partitions",
        request_key=f"agent-partition:{retained.pk}",
        source_cell=cell,
        source_fingerprint=cell.fingerprint,
        recipe={"seed": 42, "fractions": {"train": 0.75, "development": 0.25}},
    )
    retained.operation = "partition_dataset"
    retained.result = {
        "partition": str(partition.pk),
        "plan": {
            "source_cell": str(cell.pk),
            "source_fingerprint": cell.fingerprint,
            "name": partition.name,
            "recipe": partition.recipe,
        },
    }
    retained.save(update_fields=["operation", "result"])
    action = AgentAction.objects.get(pk=retained.pk)
    lifecycle.bind(action)
    return action


def test_plan_conversion_preserves_history_and_requires_fresh_acceptance(
    django_db_blocker, fake_llm
):
    with scratch_database(django_db_blocker) as database:
        MigrationExecutor(database).migrate(BEFORE)
        apps = MigrationExecutor(database).loader.project_state(BEFORE).apps
        objective = retained_objective(apps)
        root = retained_task(apps, objective)
        child = retained_task(apps, objective, key="data", parent=root)
        nested = retained_task(apps, objective, key="review", parent=child)
        proof = retained_run(apps, child)
        native = retained_partition(apps, child)
        original_native = (
            apps.get_model("overbae", "AgentAction").objects.values().get(pk=native.pk)
        )
        child.grant.update(
            shared_reads=[str(proof.pk)], approved_plans=["approved"], deliverable="artifact"
        )
        child.save(update_fields=["grant"])
        steps = [
            milestone(child, "inventory"),
            milestone(child, "artifact", kind="artifact"),
            milestone(root, "execution", kind="execution"),
            milestone(nested, "review", kind="review", review_subjects=[str(child.pk)]),
            milestone(root, "retired", state="retired"),
        ]
        first = retained_plan(apps, root, 1, steps)
        steps[0].update(state="verified", source=str(proof.pk), changed_at="old verification")
        second = retained_plan(apps, root, 2, steps)
        steps[1]["owner"] = str(root.pk)
        steps[1]["goal"] = "Inspect reclaimed artifact"
        third = retained_plan(apps, root, 3, steps)
        steps.append(milestone(child, "peer_review", kind="review", review_subjects=[str(root.pk)]))
        fourth = retained_plan(apps, root, 4, steps)
        fifth = retained_plan(apps, root, 5, list(reversed(steps)))
        late = retained_task(
            apps,
            objective,
            key="late",
            parent=root,
            state="failed",
            grant={**objective.grant, "decision_allowance": 0},
        )
        original_tasks = list(
            apps.get_model("overbae", "AgentTask").objects.order_by("pk").values()
        )
        source_events = (first, second, third, fourth, fifth)
        original_events = {event.pk: deepcopy(event.payload) for event in source_events}
        original_action = apps.get_model("overbae", "AgentAction").objects.values().get(pk=proof.pk)
        MigrationExecutor(database).migrate(AFTER)
        apps = MigrationExecutor(database).loader.project_state(AFTER).apps
        events = apps.get_model("overbae", "AgentTaskEvent").objects
        converted = [
            plans.PlanSnapshot.model_validate(events.get(pk=event.pk).payload)
            for event in source_events
        ]
        assert converted[0].assignments == converted[1].assignments
        assert converted[0].obligations == converted[1].obligations
        assert converted[3].assignments == converted[4].assignments
        definitions = {}
        for snapshot in converted:
            for item in snapshot.obligations:
                identity = (item.key, item.revision)
                assert definitions.setdefault(identity, item) == item
        final = plans.PlanSnapshot.model_validate(
            events.filter(kind="plan_updated").latest("id").payload
        )
        assignments = {item.key: item for item in final.assignments}
        assert assignments["data"].revision == 3 and assignments["data"].task_id is None
        assert assignments["data"].state == "superseded"
        assert assignments["late"].task_id == late.pk and assignments["late"].state == "unmet"
        assert assignments["late"].scope.decision_allowance == 0
        assert assignments["review"].parent_assignment.key == "data"
        review = next(item for item in final.obligations if item.key == "review")
        assert len(review.validator_parameters.targets) == 1
        assert review.validator_parameters.targets[0].assignment_revision == 3
        assert next(item for item in final.obligations if item.key == "retired").required is False
        for original in original_tasks:
            task = apps.get_model("overbae", "AgentTask").objects.get(pk=original["id"])
            for name in (
                "assignment_key",
                "assignment_revision",
                "state",
                "result",
                "deadline",
                "steps",
                "completed_at",
            ):
                assert getattr(task, name) == original[name]
        assert (
            apps.get_model("overbae", "AgentAction").objects.values().get(pk=proof.pk)
            == original_action
        )
        for identifier, original in original_events.items():
            audit = events.get(objective_key=f"plan-contract:event:{identifier}")
            assert audit.payload["original"] == original
        nominations = list(events.filter(kind="acceptance_recorded"))
        assert len(nominations) == 4
        for nomination in nominations:
            request = findings.AcceptanceRequest.model_validate(nomination.payload["request"])
            result = findings.AcceptanceResult.model_validate(nomination.payload["result"])
            assert request.actions == [proof.pk]
            assert (
                result.status == "unavailable" and not result.source_stamps and not result.outputs
            )
        before = list(events.order_by("id").values())
        with database.schema_editor() as editor:
            importlib.import_module("overbae.migrations.0132_agent_plan_contract").migrate(
                apps, editor
            )
        assert list(events.order_by("id").values()) == before
        assert apps.get_model("overbae", "AgentRun").objects.count() == 2
        assert apps.get_model("overbae", "AgentWake").objects.count() == 0
        assert (
            apps.get_model("overbae", "AgentAction").objects.values().get(pk=native.pk)
            == original_native
        )
        live_task = AgentTask.objects.get(pk=child.pk)
        reference = {
            key: value
            for key, value in native.retained["native_permit"]["references"][0].items()
            if key != "fingerprint"
        }
        lifecycle.require_authority(native, reference)
        calls = len(fake_llm.requests)
        runtime.advance(live_task.pk)
        live_task.refresh_from_db()
        assert live_task.state == "failed" and len(fake_llm.requests) == calls
        lifecycle.require_authority(native, reference)


def test_plan_conversion_fences_only_unsent_decisions_and_preserves_native_identity(
    django_db_blocker,
):
    with scratch_database(django_db_blocker) as database:
        MigrationExecutor(database).migrate(BEFORE)
        apps = MigrationExecutor(database).loader.project_state(BEFORE).apps
        objective = retained_objective(apps)
        root = retained_task(apps, objective)
        child = retained_task(apps, objective, key="data", parent=root)
        actions = [
            retained_run(apps, child, state=state, action_state="prepared")
            for state in ("prepared", "calling", "answered")
        ]
        effect = retained_run(
            apps,
            child,
            state="answered",
            action_state="prepared",
            retained={"native_permit": {"retained_identity": str(uuid4())}},
            native_deadline=timezone.now() + timedelta(days=1),
            dispatch_snapshot={"exact": "snapshot"},
        )
        accepted = retained_run(apps, child)
        original_actions = list(
            apps.get_model("overbae", "AgentAction").objects.order_by("pk").values()
        )
        original_runs = list(apps.get_model("overbae", "AgentRun").objects.order_by("pk").values())
        MigrationExecutor(database).migrate(AFTER)
        apps = MigrationExecutor(database).loader.project_state(AFTER).apps
        assert (
            list(apps.get_model("overbae", "AgentAction").objects.order_by("pk").values())
            == original_actions
        )
        for original in original_runs:
            run = apps.get_model("overbae", "AgentRun").objects.get(pk=original["id"])
            assert run.usage == original["usage"] and run.packet == original["packet"]
            assert run.response == original["response"]
            expected = (
                "superseded"
                if run.pk in {actions[0].run_id, actions[2].run_id}
                else original["state"]
            )
            assert run.state == expected
        assert (
            apps.get_model("overbae", "AgentRun").objects.get(pk=effect.run_id).state == "answered"
        )
        assert (
            apps.get_model("overbae", "AgentRun").objects.get(pk=accepted.run_id).state
            == "accepted"
        )
        task = apps.get_model("overbae", "AgentTask").objects.get(pk=child.pk)
        assert task.version == child.version + 1 and task.steps == child.steps
        assert task.grant["operations"] and task.grant["families"] == child.grant["families"]
        plan = plans.PlanSnapshot.model_validate(
            apps.get_model("overbae", "AgentTaskEvent").objects.get(kind="plan_updated").payload
        )
        assert plan.revision == 1 and plan.assignments[0].task_id == child.pk


def test_plan_conversion_rejects_contradictions_atomically(django_db_blocker):
    with scratch_database(django_db_blocker) as database:
        MigrationExecutor(database).migrate(BEFORE)
        apps = MigrationExecutor(database).loader.project_state(BEFORE).apps
        for fault in ("foreign_owner", "constraints", "revision", "missing_receipt"):
            with transaction.atomic(using=database.alias):
                valid = retained_objective(apps, identifier=UUID(int=1))
                valid_root = retained_task(apps, valid)
                valid_child = retained_task(apps, valid, key="reader", parent=valid_root)
                retained_plan(apps, valid_root, 1, [milestone(valid_child, "read")])
                retained_run(apps, valid_child, state="prepared", action_state="prepared")
                objective = retained_objective(apps, identifier=UUID(int=2))
                root = retained_task(apps, objective)
                child = retained_task(apps, objective, key="data", parent=root)
                step = milestone(child, "inventory")
                if fault == "foreign_owner":
                    step["owner"] = str(uuid4())
                elif fault == "constraints":
                    step["match_json"] = '{"nonexistent_field":true}'
                elif fault == "missing_receipt":
                    child.grant["shared_reads"] = [str(uuid4())]
                    child.save(update_fields=["grant"])
                retained_plan(apps, root, 1, [step])
                if fault == "revision":
                    objective.plan_revision = 2
                    objective.save(update_fields=["plan_revision"])
                models = (
                    "AgentObjective",
                    "AgentTask",
                    "AgentTaskEvent",
                    "AgentRun",
                    "AgentAction",
                )
                before = {
                    name: list(apps.get_model("overbae", name).objects.order_by("pk").values())
                    for name in models
                }
                with pytest.raises((RuntimeError, ValidationError)):
                    MigrationExecutor(database).migrate(AFTER)
                for name in models:
                    assert (
                        list(apps.get_model("overbae", name).objects.order_by("pk").values())
                        == before[name]
                    )
                assert (
                    not MigrationRecorder(database)
                    .migration_qs.filter(app="overbae", name=AFTER[0][1])
                    .exists()
                )
                transaction.set_rollback(True, using=database.alias)
