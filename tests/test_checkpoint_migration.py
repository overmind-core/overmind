from importlib import import_module

import pytest
from django.db.migrations.executor import MigrationExecutor
from migration_replay import scratch_database

pytestmark = pytest.mark.covers("migrations")


@pytest.mark.parametrize("existing", [False, True])
def test_checkpoint_schema_replay_preserves_retained_bytes(django_db_blocker, existing):
    migration = import_module("overbae.migrations.0086_flow_checkpoints")
    with scratch_database(django_db_blocker) as database:
        executor = MigrationExecutor(database)
        executor.migrate([("overbae", "0085_research_experiments")])
        if existing:
            with database.cursor() as cursor:
                for version, statement in enumerate(migration.DDL[:5]):
                    cursor.execute(statement)
                    cursor.execute("INSERT INTO checkpoint_migrations (v) VALUES (%s)", [version])
                cursor.execute(
                    "INSERT INTO checkpoint_blobs VALUES ('task', '', 'state', '1', 'json', %s)",
                    [b"retained bytes"],
                )
        MigrationExecutor(database).migrate([("overbae", "0086_flow_checkpoints")])
        with database.schema_editor(atomic=False) as editor:
            migration.create_checkpoint_store(None, editor)
        with database.cursor() as cursor:
            cursor.execute("SELECT v FROM checkpoint_migrations ORDER BY v")
            assert cursor.fetchall() == [(number,) for number in range(10)]
            cursor.execute("SELECT task_path FROM checkpoint_writes LIMIT 1")
            cursor.execute("SELECT indexname FROM pg_indexes WHERE tablename LIKE 'checkpoint%'")
            assert {
                "checkpoints_thread_id_idx",
                "checkpoint_blobs_thread_id_idx",
                "checkpoint_writes_thread_id_idx",
            }.issubset({row[0] for row in cursor.fetchall()})
            cursor.execute("SELECT blob FROM checkpoint_blobs")
            assert [bytes(row[0]) for row in cursor.fetchall()] == (
                [b"retained bytes"] if existing else []
            )
