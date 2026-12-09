from datetime import datetime, timedelta

import pytest
from django.db.migrations.executor import MigrationExecutor
from migration_replay import scratch_database

pytestmark = pytest.mark.covers("migrations")


def test_a_creation_intent_without_an_expiry_gets_one_from_its_task(django_db_blocker):
    before = [("overbae", "0090_delete_retired_experiment_beat_tasks")]
    after = [("overbae", "0091_expire_unconfirmed_workshop_sandboxes")]
    with scratch_database(django_db_blocker, before) as database:
        executor = MigrationExecutor(database)
        executor.migrate(before)
        state = executor.loader.project_state(before).apps
        user = state.get_model("overbae", "User").objects.create(email="intent@example.com")
        project = state.get_model("overbae", "Project").objects.create(
            name="Intents", slug="intents", owner=user
        )
        dataset = state.get_model("overbae", "Dataset").objects.create(
            project=project, name="Rows", created_by=user
        )
        tasks = state.get_model("overbae", "WorkshopTask")
        intent = {"name": "workshop-1", "environment": "staging", "creation_started": True}
        stuck = tasks.objects.create(
            dataset=dataset,
            project=project,
            created_by=user,
            request_key="stuck",
            objective="Count rows",
            fingerprint="a",
            workspace=intent,
        )
        stopped = tasks.objects.create(
            dataset=dataset,
            project=project,
            created_by=user,
            request_key="stopped",
            objective="Count rows",
            fingerprint="b",
            workspace={**intent, "stopped_at": "2026-12-05T04:00:00+00:00"},
        )
        executor = MigrationExecutor(database)
        executor.migrate(after)
        tasks = executor.loader.project_state(after).apps.get_model("overbae", "WorkshopTask")

        stuck = tasks.objects.get(pk=stuck.pk)
        assert datetime.fromisoformat(
            stuck.workspace["expires_at"]
        ) == stuck.created_at + timedelta(seconds=4500)
        assert "expires_at" not in tasks.objects.get(pk=stopped.pk).workspace
