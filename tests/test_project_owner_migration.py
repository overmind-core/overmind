import pytest
from django.db.migrations.executor import MigrationExecutor
from migration_replay import scratch_database

pytestmark = pytest.mark.covers("migrations")


def test_each_project_is_owned_by_its_first_member(django_db_blocker):
    before = [("overbae", "0068_credits_only")]
    after = [("overbae", "0069_project_owner_and_assistant_billing")]
    with scratch_database(django_db_blocker, before) as database:
        executor = MigrationExecutor(database)
        executor.migrate(before)
        state = executor.loader.project_state(before).apps
        users = state.get_model("overbae", "User").objects
        projects = state.get_model("overbae", "Project").objects
        memberships = state.get_model("overbae", "ProjectMembership").objects
        first, second = (users.create(email=f"{n}@example.com") for n in ("first", "second"))
        shared = projects.create(name="Shared", slug="shared")
        empty = projects.create(name="Empty", slug="empty")
        memberships.create(user=first, project=shared)
        memberships.create(user=second, project=shared)
        executor = MigrationExecutor(database)
        executor.migrate(after)
        new = executor.loader.project_state(after).apps.get_model("overbae", "Project")

        assert new.objects.get(pk=shared.pk).owner_id == first.pk
        assert new.objects.get(pk=empty.pk).owner_id is None
