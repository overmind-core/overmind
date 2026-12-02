import pytest
from django.db.migrations.executor import MigrationExecutor
from migration_replay import scratch_database

pytestmark = pytest.mark.covers("migrations")


def test_each_dataset_conversation_becomes_an_experiment_that_reads_the_dataset(
    django_db_blocker,
):
    before = [("overbae", "0072_experiment_request_fingerprint")]
    after = [("overbae", "0073_one_agent")]
    with scratch_database(django_db_blocker) as database:
        executor = MigrationExecutor(database)
        executor.migrate(before)
        state = executor.loader.project_state(before).apps
        user = state.get_model("overbae", "User").objects.create(email="maya@example.com")
        project = state.get_model("overbae", "Project").objects.create(name="P", slug="p")
        datasets = state.get_model("overbae", "Dataset").objects
        cells = state.get_model("overbae", "Cell").objects
        threads = state.get_model("overbae", "AssistantThread").objects
        inputs = state.get_model("overbae", "AssistantInput").objects
        ready = datasets.create(project=project, name="Tickets", created_by=user)
        source = cells.create(dataset=ready, position=0, state="ok", fingerprint="f0")
        landing = datasets.create(project=project, name="Upload", state="landing")
        talked = threads.create(project=project, dataset=ready)
        inputs.create(thread=talked, created_by=user, request_key="k", text="Clean it", position=1)
        waiting = threads.create(project=project, dataset=landing)
        first = {"thread": waiting, "created_by": user, "text": "Prepare it", "position": 1}
        inputs.create(**first, request_key=f"first-pass:{landing.pk}")

        executor = MigrationExecutor(database)
        executor.migrate(after)
        state = executor.loader.project_state(after).apps
        threads = state.get_model("overbae", "AssistantThread").objects
        moved = threads.select_related("experiment").get(pk=talked.pk)
        empty = threads.select_related("experiment").get(pk=waiting.pk)
        revision = moved.experiment.revisions.get()

        assert (moved.dataset_id, moved.experiment.name) == (None, "Prepare Tickets")
        assert moved.experiment.created_by_id == user.pk
        assert revision.document["nodes"][0]["settings"] == {"cell": str(source.pk)}
        assert moved.inputs.get().text == "Clean it"
        assert (empty.experiment.name, empty.experiment.version) == ("Prepare Upload", 0)
        # The first pass that waited for its source would run unasked in the experiment.
        assert empty.inputs.get().state == "removed"
