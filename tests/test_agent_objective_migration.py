import hashlib
import json
from copy import deepcopy
from datetime import timedelta
from uuid import uuid4

import pytest
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone
from migration_replay import scratch_database

from overbae.services.training_monitoring import resolve as resolve_monitoring

pytestmark = pytest.mark.covers("migrations")

BEFORE = [("overbae", "0128_pin_evaluation_sample")]
AFTER = [("overbae", "0131_agent_objective_constraints")]


def retained_owner(apps):
    user = apps.get_model("overbae", "User").objects.create(email="owner@example.test")
    project = apps.get_model("overbae", "Project").objects.create(name="Project", slug="project")
    membership = apps.get_model("overbae", "ProjectMembership").objects.create(
        project=project, user=user
    )
    return user, project, membership


def retained_task(apps, user, project, *, parent=None, state="queued", result=None):
    key = str(uuid4())
    event = apps.get_model("overbae", "AgentEvent").objects.create(
        project=project,
        created_by=user,
        source="signal",
        source_id=key,
        fingerprint="a" * 64,
        payload={"trace": key},
    )
    return apps.get_model("overbae", "AgentTask").objects.create(
        project=project,
        created_by=user,
        event=event,
        parent=parent,
        root=parent,
        request_key=key,
        fingerprint="b" * 64,
        objective="Investigate evidence",
        instructions="Inspect",
        state=state,
        grant={"max_steps": 17, "operations": ["inspect_trace_evidence"]},
        deadline=timezone.now() + timedelta(hours=1),
        result=result or {},
        completed_at=timezone.now() if state in {"failed", "succeeded", "cancelled"} else None,
    )


def test_objective_backfill_preserves_history_without_admitting_work(django_db_blocker):
    with scratch_database(django_db_blocker) as database:
        executor = MigrationExecutor(database)
        executor.migrate(BEFORE)
        apps = executor.loader.project_state(BEFORE).apps
        user, project, membership = retained_owner(apps)
        roots = {
            state: retained_task(
                apps, user, project, state=state, result={"reason": "retained-reason"}
            )
            for state in (
                "queued",
                "running",
                "waiting",
                "blocked",
                "succeeded",
                "failed",
                "cancelled",
            )
        }
        root = roots["running"]
        child = retained_task(apps, user, project, parent=root)
        events = apps.get_model("overbae", "AgentTaskEvent").objects
        for task in (root, child):
            events.create(task=task, key="admitted", kind="admitted", payload={"source": "signal"})
        plan = events.create(
            task=root,
            key="plan:3",
            kind="plan_updated",
            payload={"revision": 3, "steps": [{"key": "read", "state": "open"}]},
        )
        subscription = apps.get_model("overbae", "AgentSubscription").objects.create(
            project=project,
            created_by=user,
            owner_membership=membership,
            name="Monitor",
            source="signal",
            objective="Investigate",
            request_key="monitor",
            fingerprint="c" * 64,
        )
        occurrence = apps.get_model("overbae", "AgentOccurrence").objects.create(
            subscription=subscription,
            task=root,
            source_id="trace",
            fingerprint="d" * 64,
            payload={"trace": "retained"},
            state="admitted",
        )
        original = list(apps.get_model("overbae", "AgentTask").objects.order_by("pk").values())
        wakes = apps.get_model("overbae", "AgentWake").objects.count()
        MigrationExecutor(database).migrate(AFTER)
        apps = MigrationExecutor(database).loader.project_state(AFTER).apps
        tasks = apps.get_model("overbae", "AgentTask").objects
        for row in original:
            migrated = tasks.values(*row).get(pk=row["id"])
            assert migrated == row
        objectives = apps.get_model("overbae", "AgentObjective").objects
        assert objectives.count() == len(roots)
        for state, original_root in roots.items():
            migrated = tasks.select_related("objective_record").get(pk=original_root.pk)
            objective = migrated.objective_record
            assert objective.origin_task_id == migrated.pk
            assert (
                objective.project_id == project.pk
                and objective.owner_membership_id == membership.pk
            )
            assert objective.grant == original_root.grant
            assert objective.created_at == original_root.created_at
            expected = {
                "succeeded": ("completed", "achieved"),
                "failed": ("completed", "unmet"),
                "cancelled": ("cancelled", None),
                "blocked": ("paused", None),
                "waiting": ("waiting", None),
            }.get(state, ("active", None))
            assert (objective.state, objective.outcome) == expected
            assert objective.active_episode_id == (
                migrated.pk if state in {"queued", "running", "waiting"} else None
            )
        migrated_root = tasks.get(pk=root.pk)
        migrated_child = tasks.get(pk=child.pk)
        assert migrated_root.objective_record_id == migrated_child.objective_record_id
        assert (
            migrated_child.assignment_key.startswith("a")
            and len(migrated_child.assignment_key) <= 32
        )
        assert migrated_child.assignment_revision == 1
        assert migrated_root.objective_record.plan_revision == 3
        assert (
            apps.get_model("overbae", "AgentTaskEvent").objects.get(pk=plan.pk).payload
            == plan.payload
        )
        migrated_occurrence = (
            apps.get_model("overbae", "AgentOccurrence")
            .objects.select_related("input_event")
            .get(pk=occurrence.pk)
        )
        assert migrated_occurrence.objective_record_id == migrated_root.objective_record_id
        assert migrated_occurrence.input_event.payload["input"]["historical"] is True
        assert migrated_occurrence.input_event.payload["input"]["payload"] == occurrence.payload
        assert (
            apps.get_model("overbae", "AgentSubscription")
            .objects.get(pk=subscription.pk)
            .objective_record_id
            is None
        )
        assert apps.get_model("overbae", "AgentWake").objects.count() == wakes
        assert apps.get_model("overbae", "AgentAction").objects.count() == 0


def test_objective_backfill_rejects_contradictory_root_and_pauses_missing_owner(django_db_blocker):
    with scratch_database(django_db_blocker) as database:
        executor = MigrationExecutor(database)
        executor.migrate(BEFORE)
        apps = executor.loader.project_state(BEFORE).apps
        user, project, membership = retained_owner(apps)
        root = retained_task(apps, user, project)
        child = retained_task(apps, user, project, parent=root)
        child.root_id = child.pk
        child.save(update_fields=["root"])
        membership.delete()
        with pytest.raises(RuntimeError, match="Contradictory retained agent root"):
            MigrationExecutor(database).migrate(AFTER)
        expanded = (
            MigrationExecutor(database)
            .loader.project_state([("overbae", "0129_agent_objective_runtime")])
            .apps
        )
        assert expanded.get_model("overbae", "AgentObjective").objects.count() == 0
        expanded.get_model("overbae", "AgentTask").objects.filter(pk=child.pk).update(
            root_id=root.pk
        )
        MigrationExecutor(database).migrate(AFTER)
        apps = MigrationExecutor(database).loader.project_state(AFTER).apps
        objective = apps.get_model("overbae", "AgentObjective").objects.get()
        assert objective.state == "paused" and objective.owner_membership_id is None
        assert objective.active_episode_id is None
        assert apps.get_model("overbae", "AgentTask").objects.get(pk=root.pk).state == "queued"
        assert not apps.get_model("overbae", "AgentWake").objects.exists()


def test_backfill_keeps_already_linked_successor_episodes_and_inputs(django_db_blocker):
    expanded = [("overbae", "0129_agent_objective_runtime")]
    with scratch_database(django_db_blocker) as database:
        executor = MigrationExecutor(database)
        executor.migrate(expanded)
        apps = executor.loader.project_state(expanded).apps
        user, project, membership = retained_owner(apps)
        origin = retained_task(apps, user, project, state="cancelled")
        successor = retained_task(apps, user, project)
        objective = apps.get_model("overbae", "AgentObjective").objects.create(
            project=project,
            created_by=user,
            owner_membership=membership,
            request_key="already-admitted",
            fingerprint="e" * 64,
            goal="Continue",
            grant={"max_steps": 17},
            origin_task=origin,
            active_episode=successor,
            authority_revision=3,
        )
        apps.get_model("overbae", "AgentTask").objects.filter(
            pk__in=[origin.pk, successor.pk]
        ).update(objective_record=objective)
        event = apps.get_model("overbae", "AgentTaskEvent").objects.create(
            task=origin,
            objective_record=objective,
            key="input",
            objective_key="input",
            kind="input_received",
            payload={"input": {"trace": "retained"}},
        )
        subscription = apps.get_model("overbae", "AgentSubscription").objects.create(
            project=project,
            created_by=user,
            owner_membership=membership,
            name="Monitor",
            source="signal",
            objective="Observe",
            objective_record=objective,
            request_key="monitor",
            fingerprint="f" * 64,
        )
        occurrence = apps.get_model("overbae", "AgentOccurrence").objects.create(
            subscription=subscription,
            task=successor,
            objective_record=objective,
            input_event=event,
            source_id="trace",
            fingerprint="a" * 64,
            state="admitted",
        )
        before = apps.get_model("overbae", "AgentObjective").objects.values().get(pk=objective.pk)
        successor.refresh_from_db()
        partial, _ = historical_effect(apps, user, project, "partition_dataset", task=successor)
        snapshot = {
            "objective": str(objective.pk),
            "authority_revision": 3,
            "initiating_membership": str(membership.pk),
            "assignment_key": None,
            "assignment_revision": None,
            "task_version": successor.version,
            "plan_revision": 0,
            "source_bindings": {},
            "tool_catalogue_fingerprint": "c" * 64,
        }
        partial.dispatch_snapshot = snapshot
        partial.native_deadline = successor.deadline + timedelta(hours=1)
        partial.save(update_fields=["dispatch_snapshot", "native_deadline"])
        MigrationExecutor(database).migrate(AFTER)
        apps = MigrationExecutor(database).loader.project_state(AFTER).apps
        assert apps.get_model("overbae", "AgentObjective").objects.values().get() == before
        saved = apps.get_model("overbae", "AgentOccurrence").objects.get(pk=occurrence.pk)
        assert saved.input_event_id == event.pk and saved.task_id == successor.pk
        migrated = apps.get_model("overbae", "AgentAction").objects.get(pk=partial.pk)
        assert migrated.dispatch_snapshot == snapshot
        assert migrated.native_deadline == partial.native_deadline
        assert migrated.retained["native_permit"]["authority_revision"] == 3
        assert not apps.get_model("overbae", "AgentWake").objects.exists()


def historical_effect(apps, user, project, operation, *, task=None, step=1):
    task = task or retained_task(apps, user, project)
    run = apps.get_model("overbae", "AgentRun").objects.create(
        task=task,
        step=step,
        lease_until=task.deadline,
        state="answered",
        packet={"version": task.version, "context": {"shared_plan": {"revision": 0}}},
        call_metrics={"tool_catalogue_fingerprint": "c" * 64},
    )
    action = apps.get_model("overbae", "AgentAction").objects.create(
        run=run,
        operation=operation,
        state="succeeded",
        result={"authority": "task_grant", "plan": {"fingerprint": "a" * 64}},
    )
    dataset = apps.get_model("overbae", "Dataset").objects.create(project=project, name=operation)
    cell = apps.get_model("overbae", "Cell").objects.create(
        dataset=dataset,
        position=0,
        title="Source",
        state="ok",
        fingerprint="s" * 64,
    )
    key = str(action.pk)
    if operation == "partition_dataset":
        record = apps.get_model("overbae", "DataPartitionPlan").objects.create(
            project=project,
            name="Split",
            request_key="agent-partition:" + key,
            source_cell=cell,
            source_fingerprint=cell.fingerprint,
            recipe={"seed": 1},
            state="queued",
        )
        action.result["partition"] = str(record.pk)
    elif operation == "assemble_dataset":
        record = apps.get_model("overbae", "WorkshopTask").objects.create(
            project=project,
            dataset=dataset,
            created_by=user,
            owner_action=action,
            request_key="agent-workshop:" + key,
            objective="Prepare source",
            fingerprint="w" * 64,
            execution_mandate={"roots": ["cell:" + str(cell.pk)]},
            mandate_fingerprint="m" * 64,
            state="queued",
        )
        action.result["workshop"] = str(record.pk)
    elif operation == "prepare_dataset":
        record = apps.get_model("overbae", "DatasetPipelineRun").objects.create(
            dataset=dataset,
            source=cell,
            source_fingerprint=cell.fingerprint,
            request_key="agent-preparation:" + key,
            fingerprint="p" * 64,
            created_by=user,
            specification={"context": {"agent_action": key}},
            state="queued",
        )
        action.result["run"] = str(record.pk)
    elif operation == "train_model":
        record = apps.get_model("overbae", "FinetuningJob").objects.create(
            project=project,
            dataset=dataset,
            cell=cell,
            base_model="retained-model",
            provider="modal",
            request_key="agent-training:" + key,
            group_id=action.pk,
            triggered_by=user,
            requested_configuration={"runtime": {"training": "immutable-release"}},
            status="queued",
        )
        action.result["job"] = str(record.pk)
    elif operation == "benchmark_checkpoint":
        record = apps.get_model("overbae", "NativeEvaluationPlan").objects.create(
            project=project,
            final_cell=cell,
            triggered_by=user,
            request_key="agent-checkpoint:" + key,
            config={"participants": []},
            state="running",
        )
        action.result["evaluation"] = str(record.pk)
    elif operation in {"evaluate", "repair_evaluation_cells"}:
        values = dict(
            project=project,
            dataset=dataset,
            cell=cell,
            triggered_by=user,
            name="Retained",
            matrix=[{"name": "quality"}],
            mode="evaluate",
            status="pending",
        )
        if operation == "evaluate":
            action.result["plan"]["request"] = {"name": "Retained", "cell": str(cell.pk)}
            requested = hashlib.sha256(
                json.dumps(
                    action.result["plan"]["request"],
                    sort_keys=True,
                    separators=(",", ":"),
                    default=str,
                ).encode()
            ).hexdigest()
            values["request_fingerprint"] = requested
        else:
            original = apps.get_model("overbae", "EvalRun").objects.create(**values)
            values.update(repair_source=original, repair_row=0)
            action.result["plan"].update(
                run=str(original.pk), row_index=0, criteria=values["matrix"]
            )
        record = apps.get_model("overbae", "EvalRun").objects.create(
            **values,
            request_key="agent-evaluation:" + key,
        )
        action.result.update(group=str(record.group), runs=[str(record.pk)])
    else:
        source = {"traces": {"trace_ids": ["retained-trace"]}}
        if operation == "capture_selection":
            read_run = apps.get_model("overbae", "AgentRun").objects.create(
                task=task,
                step=step + 1,
                lease_until=task.deadline,
                state="answered",
            )
            read = apps.get_model("overbae", "AgentAction").objects.create(
                run=read_run,
                operation="select_trace_cases",
                state="succeeded",
                result={},
                retained={"trace_ids": ["retained-trace"], "fingerprint": "t" * 64},
            )
            action.result["plan"]["selection"] = str(read.pk)
            action.result["plan"]["selection_fingerprint"] = "t" * 64
        record = apps.get_model("overbae", "DatasetImport").objects.create(
            dataset=dataset,
            queued_at=task.created_at,
            inputs={"agent_action": key, "user_id": str(user.pk), "source": source},
            state="queued",
        )
        action.result.update(import_=str(record.pk))
        action.result["import"] = action.result.pop("import_")
        action.result["dataset"] = str(dataset.pk)
        action.result["source_fingerprint"] = hashlib.sha256(
            json.dumps(source, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
    plan = action.result["plan"]
    if operation == "partition_dataset":
        plan.update(
            source_cell=str(cell.pk),
            source_fingerprint=cell.fingerprint,
            recipe=record.recipe,
            name=record.name,
        )
    elif operation == "assemble_dataset":
        plan.update(
            sources=[{"cell": str(cell.pk), "fingerprint": cell.fingerprint}],
            objective=record.objective,
        )
        record.execution_mandate = {
            "authority": "act",
            "families": ["prepare", "read"],
            "experiment": None,
            "sources": [
                {
                    "kind": "cell",
                    "id": str(cell.pk),
                    "fingerprint": cell.fingerprint,
                    "descendants": True,
                }
            ],
            "constraints": {},
        }
        record.mandate_fingerprint = hashlib.sha256(
            json.dumps(record.execution_mandate, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        record.save(update_fields=["execution_mandate", "mandate_fingerprint"])
    elif operation in {"evaluate", "repair_evaluation_cells"}:
        record.mode = "provided"
        record.save(update_fields=["mode"])
        plan["cell_fingerprint"] = cell.fingerprint
        if operation == "evaluate":
            request = {
                "name": "Retained",
                "project": str(project.pk),
                "dataset": str(dataset.pk),
                "cell": str(cell.pk),
                "judge_model": record.judge_model,
                "targets": [{"mode": "provided", "is_baseline": record.is_baseline}],
            }
            plan.update(
                request=request,
                criteria_fingerprint=hashlib.sha256(
                    json.dumps(record.matrix, sort_keys=True, separators=(",", ":")).encode()
                ).hexdigest(),
            )
            record.params = {"label": "provided"}
            record.request_fingerprint = hashlib.sha256(
                json.dumps(request, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            record.save(update_fields=["params", "request_fingerprint"])
        else:
            plan.update(
                cell=str(cell.pk),
                mode="regrade",
                generation_fingerprint=hashlib.sha256(
                    json.dumps(
                        [
                            record.repair_source.model_name,
                            record.repair_source.params,
                            record.repair_source.mode,
                        ],
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode()
                ).hexdigest(),
                judge_fingerprint=hashlib.sha256(
                    json.dumps(record.judge_context, sort_keys=True, separators=(",", ":")).encode()
                ).hexdigest(),
            )
    elif operation == "train_model":
        recipe = {"n_epochs": 1, "training_type": {"type": "Lora"}}
        plan.update(
            cell=str(cell.pk),
            dataset=str(dataset.pk),
            fingerprint_source=cell.fingerprint,
            model=record.base_model,
            recipe=recipe,
            runtime=record.requested_configuration["runtime"],
            objective="supervised",
        )
        record.hyperparameters = {**recipe, "objective": plan["objective"]}
        record.hyperparameters["monitoring"] = resolve_monitoring(
            record.hyperparameters, has_development=False, provider="modal"
        )
        record.validation_enabled = False
        record.eval_incumbent_before = record.eval_incumbent_after = False
        record.eval_model_before = record.eval_model_after = False
        record.requested_configuration.update(
            selection={
                "train_cell": str(cell.pk),
                "train_dataset": str(dataset.pk),
                "train_fingerprint": cell.fingerprint,
            },
            configuration={
                "base_model": record.base_model,
                "hyperparameters": record.hyperparameters,
            },
        )
        record.requested_configuration["fingerprint"] = hashlib.sha256(
            json.dumps(record.requested_configuration, sort_keys=True).encode()
        ).hexdigest()
        record.save()
    elif operation in {"capture_selection", "capture_signal_traces"}:
        plan.update(operation=operation, project=str(project.pk), trace_ids=["retained-trace"])
    plan["fingerprint"] = hashlib.sha256(
        json.dumps(
            {k: v for k, v in plan.items() if k != "fingerprint"},
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    action.save(update_fields=["result"])
    return action, record


def test_native_backfill_preserves_all_families_without_dispatch(django_db_blocker):
    with scratch_database(django_db_blocker) as database:
        MigrationExecutor(database).migrate(BEFORE)
        apps = MigrationExecutor(database).loader.project_state(BEFORE).apps
        user, project, _ = retained_owner(apps)
        effects = [
            historical_effect(apps, user, project, operation)
            for operation in (
                "assemble_dataset",
                "prepare_dataset",
                "partition_dataset",
                "train_model",
                "benchmark_checkpoint",
                "evaluate",
                "repair_evaluation_cells",
                "capture_selection",
                "capture_signal_traces",
            )
        ]
        original = {a.pk: (a.result, a.run.task.deadline, a.state) for a, _ in effects}
        altered, changed = historical_effect(apps, user, project, "partition_dataset")
        changed.recipe = {"seed": 999}
        changed.save(update_fields=["recipe"])
        completed = next(
            record for action, record in effects if action.operation == "partition_dataset"
        )
        completed.state = "completed"
        completed.save(update_fields=["state"])
        capture, _ = historical_effect(apps, user, project, "capture_selection")
        selections = apps.get_model("overbae", "AgentAction").objects
        selection = selections.get(pk=capture.result["plan"]["selection"])
        selection.retained["fingerprint"] = "changed"
        selection.save(update_fields=["retained"])
        trained, job = historical_effect(apps, user, project, "train_model")
        trained.result["state"] = "succeeded"
        trained.save(update_fields=["result"])
        job.status = "completed"
        job.hyperparameters = {
            **job.hyperparameters,
            "batch_size": 1,
            "learning_rate": 0.0001,
            "warmup_ratio": 0.05,
        }
        job.save(update_fields=["status", "hyperparameters"])
        saved_configuration = (job.requested_configuration, job.hyperparameters, trained.result)
        MigrationExecutor(database).migrate(AFTER)
        apps = MigrationExecutor(database).loader.project_state(AFTER).apps
        for changed_action, field in (
            (altered, "recipe"),
            (capture, "plan.selection_fingerprint"),
            (trained, "hyperparameters"),
        ):
            saved = apps.get_model("overbae", "AgentAction").objects.get(pk=changed_action.pk)
            assert "native_permit" not in saved.retained
            assert (
                "historical_configuration_changed" in saved.retained["native_migration"]["reasons"]
            )
            assert field in saved.retained["native_migration"]["changed_fields"]
            assert (
                saved.native_state == "submission_unknown" and saved.native_next_attempt_at is None
            )
            assert saved.native_claim_token is None and saved.native_lease_until is None
        saved_job = apps.get_model("overbae", "FinetuningJob").objects.get(pk=job.pk)
        saved_action = apps.get_model("overbae", "AgentAction").objects.get(pk=trained.pk)
        assert (
            saved_job.requested_configuration,
            saved_job.hyperparameters,
            saved_action.result,
        ) == saved_configuration
        for action, record in effects:
            migrated = apps.get_model("overbae", "AgentAction").objects.get(pk=action.pk)
            result, deadline, state = original[action.pk]
            assert (migrated.result, migrated.native_deadline, migrated.state) == (
                result,
                deadline,
                state,
            )
            if action.operation in {"prepare_dataset", "benchmark_checkpoint"}:
                assert migrated.retained["native_migration"]["disposition"] == "unavailable"
                assert (
                    "approved_configuration_unavailable"
                    in migrated.retained["native_migration"]["reasons"]
                )
                assert migrated.retained["native_migration"]["known_records"][0]["id"] == str(
                    record.pk
                )
                assert migrated.native_next_attempt_at is None
                continue
            permit = migrated.retained["native_permit"]
            assert permit["ownership"] == "owner" and permit["operation"] == action.operation
            assert permit["references"][0]["id"] == str(record.pk)
            assert len(permit["references"][0]["fingerprint"]) == 64
            assert permit["required_operations"] == sorted(
                [action.operation, "select_trace_cases"]
                if action.operation == "capture_selection"
                else [action.operation]
            )
            assert migrated.native_claim_token is None and migrated.native_lease_until is None
            if action.operation == "partition_dataset":
                assert migrated.native_state == "submission_unknown"
                assert migrated.native_next_attempt_at is not None
        assert not apps.get_model("overbae", "AgentWake").objects.exists()


def test_native_backfill_keeps_missing_authority_unavailable_and_shared_owner_exact(
    django_db_blocker,
):
    with scratch_database(django_db_blocker) as database:
        MigrationExecutor(database).migrate(BEFORE)
        apps = MigrationExecutor(database).loader.project_state(BEFORE).apps
        user, project, membership = retained_owner(apps)
        owner, record = historical_effect(apps, user, project, "evaluate")
        observer_task = retained_task(apps, user, project)
        run = apps.get_model("overbae", "AgentRun").objects.create(
            task=observer_task,
            step=1,
            lease_until=observer_task.deadline,
            packet=owner.run.packet,
            call_metrics=owner.run.call_metrics,
        )
        observer = apps.get_model("overbae", "AgentAction").objects.create(
            run=run,
            operation="evaluate",
            state="succeeded",
            result={**owner.result, "owner": str(owner.pk)},
        )
        unavailable, _ = historical_effect(apps, user, project, "partition_dataset")
        unavailable.run.call_metrics = {}
        unavailable.run.save(update_fields=["call_metrics"])
        unstaged, _ = historical_effect(apps, user, project, "capture_signal_traces")
        del unstaged.result["source_fingerprint"]
        unstaged.save(update_fields=["result"])
        incomplete, completed = historical_effect(apps, user, project, "evaluate")
        incomplete.result["runs"].append(str(uuid4()))
        incomplete.result["state"] = "completed"
        incomplete.save(update_fields=["result"])
        completed.status = "completed"
        completed.save(update_fields=["status"])
        MigrationExecutor(database).migrate(AFTER)
        apps = MigrationExecutor(database).loader.project_state(AFTER).apps
        action_model = apps.get_model("overbae", "AgentAction")
        first, second = (
            action_model.objects.get(pk=owner.pk),
            action_model.objects.get(pk=observer.pk),
        )
        assert second.native_owner_id == first.pk
        assert (
            second.retained["native_permit"]["references"]
            == first.retained["native_permit"]["references"]
        )
        assert second.retained["native_permit"]["ownership"] == "observer"
        assert first.run.task.objective_record_id != second.run.task.objective_record_id
        missing = action_model.objects.get(pk=unavailable.pk)
        assert missing.retained["native_migration"]["disposition"] == "unavailable"
        assert "native_permit" not in missing.retained
        assert (
            missing.native_state == "submission_unknown" and missing.native_next_attempt_at is None
        )
        incomplete = action_model.objects.get(pk=incomplete.pk)
        assert incomplete.native_state == "submission_unknown"
        assert "native_record_unavailable" in incomplete.retained["native_migration"]["reasons"]
        unstaged = action_model.objects.get(pk=unstaged.pk)
        assert "native_permit" not in unstaged.retained
        assert unstaged.native_next_attempt_at is None
        assert (
            "approved_configuration_unavailable" in unstaged.retained["native_migration"]["reasons"]
        )


def test_backfill_validates_existing_permits_without_replacing_revoked_authority(django_db_blocker):
    expanded = [("overbae", "0129_agent_objective_runtime")]
    with scratch_database(django_db_blocker) as database:
        MigrationExecutor(database).migrate(expanded)
        apps = MigrationExecutor(database).loader.project_state(expanded).apps
        user, project, membership = retained_owner(apps)
        action, record = historical_effect(apps, user, project, "partition_dataset")
        task = action.run.task
        objective = apps.get_model("overbae", "AgentObjective").objects.create(
            project=project,
            created_by=user,
            owner_membership=membership,
            request_key="retained-permit",
            fingerprint="p" * 64,
            goal=task.objective,
            grant=task.grant,
            origin_task=task,
            active_episode=task,
        )
        task.objective_record = objective
        task.save(update_fields=["objective_record"])
        source_fingerprint = hashlib.sha256(
            json.dumps(
                {"plan": action.result["plan"], "staged_source": None},
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        reference_fingerprint = hashlib.sha256(
            json.dumps(
                {
                    "source": str(record.source_cell_id),
                    "source_fingerprint": record.source_fingerprint,
                    "recipe": record.recipe,
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        permit = {
            "objective": str(objective.pk),
            "assignment_key": None,
            "assignment_revision": None,
            "authority_revision": 1,
            "initiating_membership": str(membership.pk),
            "operation": action.operation,
            "required_operations": [action.operation],
            "ownership": "owner",
            "source_fingerprint": source_fingerprint,
            "references": [
                {
                    "kind": "partition",
                    "id": str(record.pk),
                    "request_key": record.request_key,
                    "fingerprint": reference_fingerprint,
                }
            ],
        }
        malformed = []
        for field, value in (
            ("extra", True),
            ("initiating_membership", "invalid"),
            ("ownership", "observer"),
        ):
            malformed.append({**deepcopy(permit), field: value})
        for field, value in (("kind", "training_run"), ("request_key", "another-request")):
            changed = deepcopy(permit)
            changed["references"][0][field] = value
            malformed.append(changed)
        changed = deepcopy(permit)
        changed["references"].append(deepcopy(changed["references"][0]))
        malformed.append(changed)
        for changed in malformed:
            action.retained = {"native_permit": changed}
            action.save(update_fields=["retained"])
            with pytest.raises(RuntimeError, match="retained native permit"):
                MigrationExecutor(database).migrate(AFTER)
        action.retained = {"native_permit": permit}
        action.save(update_fields=["retained"])
        membership.delete()
        MigrationExecutor(database).migrate(AFTER)
        apps = MigrationExecutor(database).loader.project_state(AFTER).apps
        saved = apps.get_model("overbae", "AgentAction").objects.get(pk=action.pk)
        assert saved.retained["native_permit"] == permit
        assert saved.native_next_attempt_at is not None
        assert saved.native_state == "submission_unknown"
        assert saved.native_deadline == task.deadline
        assert not apps.get_model("overbae", "AgentWake").objects.exists()
