"""A version from before parts lists the one file it has, and so does one that the release
before publishes while it is being replaced."""

import importlib
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import psycopg
import pytest
from django.db import connection, connections, transaction
from django.db.migrations.executor import MigrationExecutor
from migration_replay import scratch_database

pytestmark = pytest.mark.covers("migrations")

BEFORE = [("overbae", "0104_one_telemetry_store")]
AFTER = [("overbae", "0105_version_parts")]


def test_every_version_with_rows_lists_its_file(django_db_blocker):
    with scratch_database(django_db_blocker) as database:
        old = MigrationExecutor(database).migrate(BEFORE).apps
        project = old.get_model("overbae", "Project").objects.create(name="P", slug="p")
        dataset = old.get_model("overbae", "Dataset").objects.create(
            project_id=project.pk, name="Tickets"
        )
        cells = old.get_model("overbae", "Cell").objects

        def version(position, **fields):
            return cells.create(dataset_id=dataset.pk, position=position, title="v", **fields)

        landed = version(0, state="ok", rows=7, fingerprint="a" * 64)
        waiting = version(1, state="queued")

        apps = MigrationExecutor(database).migrate(AFTER).apps
        parts = apps.get_model("overbae", "CellPart").objects

        def listed(cell):
            return list(
                parts.filter(cell_id=cell.pk).values_list(
                    "position", "path", "rows", "digest", "bytes", "kinds", "origin"
                )
            )

        def own_file(cell):
            path = f"datasets/{dataset.pk}/cells/{cell.pk}.parquet"
            return [(0, path, cell.rows, cell.fingerprint, None, None, "")]

        assert listed(landed) == own_file(landed)
        assert listed(waiting) == []

        # The old release publishes: it creates the version, then fills it in.
        with transaction.atomic():
            published = version(2, rows=0)
            cells.filter(pk=published.pk).update(state="ok", rows=3, fingerprint="b" * 64)
        published.refresh_from_db()
        assert listed(published) == own_file(published)

        # The new release lists its own parts before it commits.
        with transaction.atomic():
            parted = version(3, state="ok", rows=5, fingerprint="c" * 64)
            for position, rows in enumerate((2, 3)):
                parts.create(
                    cell_id=parted.pk, position=position, path=f"p{position}", rows=rows, digest="d"
                )
        assert [row[1] for row in listed(parted)] == ["p0", "p1"]


@pytest.mark.django_db(transaction=True)
def test_writers_of_versions_pass_while_the_migration_waits_for_an_import():
    migration = importlib.import_module("overbae.migrations.0105_version_parts")
    database = connection.settings_dict
    write = "LOCK TABLE overbae_cell IN ROW EXCLUSIVE MODE"

    def other():
        names = {"dbname": "NAME", "user": "USER", "password": "PASSWORD", "host": "HOST"}
        return psycopg.connect(
            port=database["PORT"], **{name: database[key] for name, key in names.items()}
        )

    def migrate():
        try:
            with transaction.atomic():
                migration.lock_tables(None, SimpleNamespace(connection=connection))
                with connection.cursor() as cursor:
                    cursor.execute("SHOW lock_timeout")
                    return cursor.fetchone()[0]
        finally:
            connections.close_all()

    with other() as landing, other() as writer, ThreadPoolExecutor(1) as pool:
        landing.execute(write)
        migrated = pool.submit(migrate)
        waiting = (
            "SELECT 1 FROM pg_locks WHERE relation = 'overbae_cell'::regclass "
            "AND mode = 'ShareRowExclusiveLock' AND NOT granted"
        )
        while not landing.execute(waiting).fetchone():
            assert not migrated.done(), migrated.result()
        # It queues behind the migration, for two seconds at most.
        writer.execute("SET lock_timeout = '4s'")
        writer.execute(write)
        writer.commit()
        assert not migrated.done()
        landing.commit()
        assert migrated.result(timeout=20) == "0"
