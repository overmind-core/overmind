import pytest
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from migration_replay import scratch_database

pytestmark = pytest.mark.covers("migrations")


@pytest.mark.parametrize("origin", ["native", "main"])
def test_merge_retains_existing_data_and_native_preparation(django_db_blocker, origin):
    before = [
        (
            "overbae",
            "0082_research_observation_identity"
            if origin == "native"
            else "0059_data_plane_rebuild",
        )
    ]
    with scratch_database(django_db_blocker) as database:
        executor = MigrationExecutor(database)
        if origin == "main":
            executor.loader = MigrationLoader(database, replace_migrations=False)
        executor.migrate(before)
        apps = executor.loader.project_state(before).apps
        project = apps.get_model("overbae", "Project").objects.create(name="Merge", slug="merge")
        dataset = apps.get_model("overbae", "Dataset").objects.create(
            project=project,
            name="Retained",
            intent="explore" if origin == "native" else "pending",
            **(
                {"preparation_plan": {"objective": "Retain evidence"}} if origin == "native" else {}
            ),
        )
        cell = apps.get_model("overbae", "Cell").objects.create(
            dataset=dataset,
            position=0,
            state="ok",
            rows=3,
            stats={"preparation_profile": {"rows": 3}},
            **({"quality_report": {"checks": ["recorded"]}} if origin == "native" else {}),
        )
        if origin == "native":
            preparation = apps.get_model("overbae", "DatasetPreparation").objects.create(
                project=project,
                dataset=dataset,
                request_key="retained",
                state="completed",
                actor_kind="agent",
                actor_name="Research",
            )
        executor = MigrationExecutor(database)
        after = executor.loader.graph.leaf_nodes()
        executor.migrate(after)
        apps = executor.loader.project_state(after).apps
        saved = apps.get_model("overbae", "Dataset").objects.get(pk=dataset.pk)
        saved_cell = apps.get_model("overbae", "Cell").objects.get(pk=cell.pk)
        assert saved.name == "Retained" and saved_cell.rows == 3
        assert saved_cell.stats["preparation_profile"] == {"rows": 3}
        if origin == "native":
            assert saved.intent == "explore"
            assert saved.preparation_plan == {"objective": "Retain evidence"}
            assert saved_cell.quality_report == {"checks": ["recorded"]}
            assert (
                apps.get_model("overbae", "DatasetPreparation").objects.get(pk=preparation.pk).state
                == "completed"
            )
        else:
            assert saved.preparation_plan == {}
