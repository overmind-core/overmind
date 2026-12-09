import pytest
from django.db.migrations.executor import MigrationExecutor
from migration_replay import scratch_database

pytestmark = pytest.mark.covers("migrations")


def test_beat_stops_sending_the_experiment_tasks_that_left_the_code(django_db_blocker):
    before = [("overbae", "0089_research_trigger_spend_cap")]
    after = [("overbae", "0090_delete_retired_experiment_beat_tasks")]
    with scratch_database(django_db_blocker, before) as database:
        executor = MigrationExecutor(database)
        executor.migrate(before)
        state = executor.loader.project_state(before).apps
        interval = state.get_model("django_celery_beat", "IntervalSchedule").objects.create(
            every=15, period="seconds"
        )
        for name, task in (
            ("advance-experiment-runs", "overbae.tasks.experiments.reconcile"),
            ("fire-experiment-triggers", "overbae.tasks.experiments.fire_triggers"),
            ("research-assignments", "overbae.tasks.research.reconcile"),
        ):
            state.get_model("django_celery_beat", "PeriodicTask").objects.create(
                name=name, task=task, interval=interval
            )
        executor = MigrationExecutor(database)
        executor.migrate(after)
        tasks = executor.loader.project_state(after).apps.get_model(
            "django_celery_beat", "PeriodicTask"
        )

        assert list(tasks.objects.values_list("task", flat=True)) == [
            "overbae.tasks.research.reconcile"
        ]


def test_beat_stops_sending_the_periodic_context_graph_refresh(django_db_blocker):
    before = [("overbae", "0091_expire_unconfirmed_workshop_sandboxes")]
    after = [("overbae", "0092_delete_context_graph_refresh_beat_task")]
    with scratch_database(django_db_blocker, before) as database:
        executor = MigrationExecutor(database)
        executor.migrate(before)
        state = executor.loader.project_state(before).apps
        interval = state.get_model("django_celery_beat", "IntervalSchedule").objects.create(
            every=600, period="seconds"
        )
        for name, task in (
            ("refresh-context-graph", "overbae.tasks.context_graph.refresh_projects"),
            ("research-assignments", "overbae.tasks.research.reconcile"),
        ):
            state.get_model("django_celery_beat", "PeriodicTask").objects.create(
                name=name, task=task, interval=interval
            )
        executor = MigrationExecutor(database)
        executor.migrate(after)
        tasks = executor.loader.project_state(after).apps.get_model(
            "django_celery_beat", "PeriodicTask"
        )

        assert list(tasks.objects.values_list("task", flat=True)) == [
            "overbae.tasks.research.reconcile"
        ]
