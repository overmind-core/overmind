from datetime import timedelta

import pytest
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone
from migration_replay import scratch_database

pytestmark = pytest.mark.covers("migrations")


def test_existing_research_evidence_survives_role_migration(django_db_blocker):
    before = [("overbae", "0071_research_billing")]
    after = [("overbae", "0072_research_team")]
    with scratch_database(django_db_blocker) as database:
        executor = MigrationExecutor(database)
        executor.migrate(before)
        apps = executor.loader.project_state(before).apps
        project = apps.get_model("overbae", "Project").objects.create(
            name="Migration", slug="migration"
        )
        user = apps.get_model("overbae", "User").objects.create(email="research@test.com")
        context = apps.get_model("overbae", "ContextSnapshot").objects.create(
            project=project,
            request_key="context",
            request_fingerprint="a" * 64,
            purpose="training",
            manifest={},
            fingerprint="b" * 64,
        )
        assignment = apps.get_model("overbae", "ResearchAssignment").objects.create(
            project=project,
            created_by=user,
            context=context,
            request_key="research",
            fingerprint="c" * 64,
            specification={},
            deadline=timezone.now() + timedelta(hours=1),
        )
        agents = apps.get_model("overbae", "ResearchAgent")
        lead = agents.objects.create(
            assignment=assignment,
            request_key="owner",
            task="Investigate",
            fingerprint="d" * 64,
            model="retained",
            max_cost_usd=10,
            state="completed",
            result={"evidence": "original"},
        )
        helper = agents.objects.create(
            assignment=assignment,
            parent=lead,
            request_key="helper",
            task="Audit",
            fingerprint="e" * 64,
            model="retained",
            max_cost_usd=2,
            state="unmet",
            notes="Keep the original finding",
        )
        executor = MigrationExecutor(database)
        executor.migrate(after)
        agents = executor.loader.project_state(after).apps.get_model("overbae", "ResearchAgent")
        restored = agents.objects.get(pk=lead.pk)
        assert restored.role == "lead"
        assert restored.result == {"evidence": "original"}
        helper = agents.objects.get(pk=helper.pk)
        assert helper.role == "research"
        assert helper.state == "unmet"
        assert helper.notes == "Keep the original finding"
        assert helper.work_order == {}
