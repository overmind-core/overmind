import time

import pytest
from django.db.migrations.executor import MigrationExecutor
from migration_replay import scratch_database

pytestmark = pytest.mark.covers("migrations")


def test_a_second_replay_clones_the_migrated_database(django_db_blocker):
    before = [("overbae", "0055_activity_task_index")]
    with scratch_database(django_db_blocker, before) as database:
        MigrationExecutor(database).migrate(before)
        with database.cursor() as cursor:
            cursor.execute("SELECT to_regclass('overbae_project')")
            assert cursor.fetchone()[0] == "overbae_project"
    started = time.monotonic()
    with scratch_database(django_db_blocker, before) as database:
        MigrationExecutor(database).migrate(before)
        with database.cursor() as cursor:
            cursor.execute("SELECT to_regclass('overbae_project')")
            assert cursor.fetchone()[0] == "overbae_project"
    assert time.monotonic() - started < 30
