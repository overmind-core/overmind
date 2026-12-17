import importlib
from copy import deepcopy
from datetime import timedelta

import pytest
from agent_fixtures import decision_response
from django.db import transaction
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone
from migration_replay import scratch_database
from test_agent_plan_migration import retained_objective, retained_partition, retained_task

from overbae.models import (
    AgentAction,
    AgentRun,
    AgentTask,
    AgentTaskEvent,
    AgentWake,
    DataPartitionPlan,
)
from overbae.services.agents import reconciliation, runtime
from overbae.services.platform_operations import lifecycle

pytestmark = pytest.mark.covers("migrations")
BEFORE = [("overbae", "0133_merge_mcp_tool_permissions")]
AFTER = [("overbae", "0134_agent_decision_contract")]


def test_opaque_decision_cutover_preserves_effects_and_recovers_unapplied_work(
    django_db_blocker, fake_llm
):
    with scratch_database(django_db_blocker) as database:
        MigrationExecutor(database).migrate(BEFORE)
        apps = MigrationExecutor(database).loader.project_state(BEFORE).apps
        fixtures = {}
        for state in ("prepared", "answered", "calling", "accepted"):
            objective = retained_objective(apps)
            task = retained_task(
                apps, objective, state="succeeded" if state == "accepted" else "running"
            )
            run = apps.get_model("overbae", "AgentRun").objects.create(
                task=task,
                step=3,
                state=state,
                lease_until=timezone.now() + timedelta(minutes=5),
                packet={
                    "version": task.version,
                    "context": {},
                    "spend_hold": {"amount_usd": "0.01"},
                },
                call_started_at=None if state == "prepared" else timezone.now(),
                response={"operation": "finish", "text": "Retained old answer"}
                if state in {"answered", "accepted"}
                else {},
                usage={"provider_request_id": "old-decision"} if state == "calling" else {},
            )
            if state in {"answered", "accepted"}:
                apps.get_model("overbae", "AgentAction").objects.create(
                    run=run,
                    operation="read_project_records",
                    state="succeeded" if state == "accepted" else "prepared",
                    arguments={
                        "operation": "read_project_records",
                        "parameters_json": '{"kind":"dataset"}',
                        "validated_parameters": {"kind": "dataset", "limit": 25},
                    },
                )
            fixtures[state] = (task.pk, run.pk, deepcopy(run.packet), run.epoch)
        native_task = retained_task(apps, retained_objective(apps))
        native = retained_partition(apps, native_task)
        native.arguments = {"parameters_json": '{"name":"Partitions"}'}
        native.save(update_fields=["arguments"])
        original_native = (
            apps.get_model("overbae", "AgentAction").objects.values().get(pk=native.pk)
        )
        terminal_task = fixtures["accepted"][0]
        before_terminal = (
            apps.get_model("overbae", "AgentTask").objects.values().get(pk=terminal_task)
        )
        MigrationExecutor(database).migrate(AFTER)
        event_count = AgentTaskEvent.objects.filter(kind="decision_contract_migrated").count()
        stable_rows = {
            model.__name__: list(model.objects.order_by("pk").values())
            for model in (AgentRun, AgentAction, AgentWake)
        }
        migration = importlib.import_module("overbae.migrations.0134_agent_decision_contract")
        with database.schema_editor() as editor:
            migration.migrate(MigrationExecutor(database).loader.project_state(AFTER).apps, editor)
        assert (
            AgentTaskEvent.objects.filter(kind="decision_contract_migrated").count() == event_count
        )
        assert {
            model.__name__: list(model.objects.order_by("pk").values())
            for model in (AgentRun, AgentAction, AgentWake)
        } == stable_rows
        assert AgentTask.objects.values().get(pk=terminal_task) == before_terminal
        current_native = AgentAction.objects.values().get(pk=native.pk)
        assert {k: v for k, v in current_native.items() if k != "arguments"} == {
            k: v for k, v in original_native.items() if k != "arguments"
        }
        for state, (task_id, run_id, packet, epoch) in fixtures.items():
            task = AgentTask.objects.get(pk=task_id)
            run = AgentRun.objects.get(pk=run_id)
            audit = task.activity.get(kind="decision_contract_migrated").payload
            assert audit["before"]["packet"] == packet and run.packet == packet
            assert task.version == 4 and task.steps == 3
            if state in {"answered", "accepted"}:
                assert run.action.arguments["parameters"] == {"kind": "dataset"}
                assert run.action.arguments["validated_parameters"] == {
                    "kind": "dataset",
                    "limit": 25,
                }
                assert audit["before"]["arguments"]["parameters_json"] == '{"kind":"dataset"}'
            if state in {"prepared", "answered"}:
                assert run.state == "superseded" and run.epoch != epoch
                fresh = runtime.claim(task.pk)
                assert fresh.pk != run.pk and fresh.packet["decision_contract"]
                assert runtime.mark_calling(fresh)
                assert runtime.accept(
                    fresh, decision_response(operation="finish", text="No action requested"), {}
                )
                runtime.apply(fresh)
                task.refresh_from_db()
                assert task.state == "succeeded"
            elif state == "calling":
                assert run.state == "calling" and run.epoch != epoch and run.recovery_after
                old = deepcopy(run)
                old.epoch = epoch
                assert not runtime.accept(
                    old,
                    {"operation": "finish", "text": "Late opaque answer"},
                    {"provider_request_id": "old-decision"},
                )
                fake_llm.generations["old-decision"] = 0.01
                reconciliation.reconcile(run.pk)
                reconciliation.reconcile(run.pk)
                assert task.runs.count() == 2
                replacement = task.runs.get(replacement_of=run)
                prepared = runtime.claim(task.pk)
                assert prepared.pk == replacement.pk and prepared.packet["decision_contract"]
                assert prepared.call_started_at is None
                run.refresh_from_db()
                assert run.packet["spend_hold"] == packet["spend_hold"] and not run.response
                assert run.packet["late_response"]["text"] == "Late opaque answer"
                assert not AgentAction.objects.filter(run=run).exists()
            else:
                assert run.state == "accepted" and not AgentWake.objects.filter(task=task).exists()

        count = DataPartitionPlan.objects.count()
        DataPartitionPlan.objects.filter(request_key=f"agent-partition:{native.pk}").update(
            state="failed", error="Retained source failure"
        )
        lifecycle.reconcile(native.pk)
        native.refresh_from_db()
        assert native.native_state == "failed" and DataPartitionPlan.objects.count() == count
        assert native.arguments["parameters"] == {"name": "Partitions"}
        current_apps = MigrationExecutor(database).loader.project_state(AFTER).apps
        before = (
            AgentRun.objects.count(),
            AgentAction.objects.count(),
            AgentTaskEvent.objects.count(),
        )
        for state in ("answered", "calling"):
            with pytest.raises(RuntimeError, match="needs effect recovery"), transaction.atomic():
                residue = retained_partition(
                    current_apps, retained_task(current_apps, retained_objective(current_apps))
                )
                AgentAction.objects.filter(pk=residue.pk).update(
                    state="prepared", native_state=None
                )
                AgentRun.objects.filter(pk=residue.run_id).update(state=state, response={})
                with database.schema_editor() as editor:
                    migration.migrate(current_apps, editor)
            assert (
                AgentRun.objects.count(),
                AgentAction.objects.count(),
                AgentTaskEvent.objects.count(),
            ) == before
