"""Imports of the release that kept them in two tables keep their state in the one row."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from django.db.migrations.executor import MigrationExecutor
from migration_replay import scratch_database

pytestmark = pytest.mark.covers("migrations")

BEFORE = [("overbae", "0102_archived_models")]
AFTER = [("overbae", "0103_one_row_per_import")]
NOW = datetime(2026, 12, 28, 9, tzinfo=UTC)
LATER = NOW + timedelta(minutes=5)


class OldRelease:
    """Writes rows through the models of the release before."""

    def __init__(self, apps):
        self.models = {
            name: apps.get_model("overbae", name)
            for name in ("Project", "Dataset", "Cell", "DatasetImport", "DatasetLandingWork")
        }
        self.project = self.models["Project"].objects.create(name="P", slug="p")

    def dataset(self, state="idle", **fields):
        return self.models["Dataset"].objects.create(
            project_id=self.project.pk, name="Tickets", state=state, **fields
        )

    def receipt(self, dataset, state, **fields):
        return self.models["DatasetImport"].objects.create(
            dataset_id=dataset.pk, state=state, queued_at=NOW, **fields
        )

    def work(self, dataset, state, **fields):
        return self.models["DatasetLandingWork"].objects.create(
            project_id=self.project.pk,
            dataset_id=dataset.pk,
            state=state,
            queued_at=NOW,
            **fields,
        )

    def attached(self, state, **fields):
        """More rows for a dataset that has some."""
        dataset = self.dataset("landing")
        self.models["Cell"].objects.create(dataset_id=dataset.pk, position=0)
        inputs = {"source": {"rows": [{"a": 1}]}, "attachment_request": "r"}
        return self.work(dataset, state, inputs=inputs, **fields)


def test_every_import_keeps_its_state_and_the_old_release_can_still_write(django_db_blocker):
    with scratch_database(django_db_blocker) as database:
        old = OldRelease(MigrationExecutor(database).migrate(BEFORE).apps)
        owner = uuid.uuid4()

        landed = old.receipt(old.dataset(), "complete", result={"rows": 2}, attempts=1)
        old.work(landed.dataset, "finished", pk=landed.pk, admitted_at=NOW, finished_at=LATER)
        running = old.receipt(
            old.dataset("landing"), "running", owner=owner, lease_until=LATER, attempts=2
        )
        old.work(running.dataset, "running", pk=running.pk, owner=uuid.uuid4(), admitted_at=NOW)
        waiting = old.receipt(old.dataset("landing"), "queued")
        old.work(waiting.dataset, "admitted", pk=waiting.pk, owner=uuid.uuid4(), admitted_at=NOW)
        ancient = old.receipt(old.dataset(), "blocked", failure_code="import_failed", error="Bad")
        leased = {"owner": owner, "lease_until": LATER}
        added = {
            "queued": old.attached("waiting"),
            "admitted": old.attached("admitted", admitted_at=NOW, **leased),
            "running": old.attached("running", started_at=NOW, **leased),
            "complete": old.attached("finished", finished_at=LATER),
            "blocked": old.attached("failed", failure_code="worker_timeout", error="Stopped"),
            "cancelled": old.attached("cancelled"),
        }
        task_id = uuid.uuid4()
        draft = old.dataset("error", operation={"task_id": str(task_id), "state": "failed"})
        old.work(draft, "failed", pk=task_id, inputs={"source": {"uploads": ["u"]}})

        apps = MigrationExecutor(database).migrate(AFTER).apps
        imported = apps.get_model("overbae", "DatasetImport")
        rows = imported.objects.in_bulk()
        assert len(rows) == 4 + len(added) + 1
        assert {row.project_id for row in rows.values()} == {old.project.pk}

        first = rows[landed.pk]
        assert (first.state, first.attachment, first.result) == ("complete", False, {"rows": 2})
        assert (first.admitted_at, first.finished_at) == (NOW, LATER)
        # The attempt keeps the owner that its worker publishes under.
        assert (rows[running.pk].state, rows[running.pk].owner) == ("running", owner)
        assert (rows[running.pk].lease_until, rows[running.pk].attempts) == (LATER, 2)
        assert (rows[waiting.pk].state, rows[waiting.pk].owner) == ("queued", None)
        assert (rows[ancient.pk].error, rows[ancient.pk].finished_at) == ("Bad", None)

        for state, work in added.items():
            row = rows[work.pk]
            assert (row.state, row.attachment, row.inputs) == (state, True, work.inputs)
            assert (row.owner, row.lease_until) == (work.owner, work.lease_until)
            assert (row.failure_code, row.error) == (work.failure_code, work.error)
        assert (rows[task_id].state, rows[task_id].attachment) == ("blocked", False)

        # The old release still runs: it renews, finishes, cancels and accepts imports.
        def write(work, **fields):
            old.models["DatasetLandingWork"].objects.filter(pk=work.pk).update(**fields)
            return imported.objects.get(pk=work.pk)

        renewed = LATER + timedelta(minutes=5)
        # Its worker renews an admission while the publication holds the import.
        publication = database.copy()
        publication.set_autocommit(False)
        with publication.cursor() as cursor, database.cursor() as heartbeat:
            cursor.execute(
                "SELECT 1 FROM overbae_datasetimport WHERE id = %s FOR UPDATE", [running.pk]
            )
            heartbeat.execute("SET lock_timeout = '1s'")
            write(running, lease_until=renewed)
        publication.close()
        assert write(added["running"], lease_until=renewed).lease_until == renewed
        ended = write(added["running"], state="finished", lease_until=None, finished_at=LATER)
        assert (ended.state, ended.finished_at, ended.lease_until) == ("complete", LATER, None)

        created = old.receipt(old.dataset("landing"), "queued")
        old.work(created.dataset, "waiting", pk=created.pk)
        assert imported.objects.get(pk=created.pk).project_id == old.project.pk
        accepted = imported.objects.get(pk=old.attached("waiting").pk)
        assert (accepted.state, accepted.attachment) == ("queued", True)

        # An import that the new release took over no longer follows the old table.
        taken = added["queued"]
        imported.objects.filter(pk=taken.pk).update(state="running", owner=owner)
        assert write(taken, state="cancelled").state == "running"

        # A dataset can be deleted while its old row is still there.
        apps.get_model("overbae", "Dataset").objects.get(pk=landed.dataset_id).delete()
        assert not imported.objects.filter(pk=landed.pk).exists()
