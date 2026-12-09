from decimal import Decimal

import pytest
from django.db.migrations.executor import MigrationExecutor
from django.db.models import Sum
from migration_replay import scratch_database

pytestmark = pytest.mark.covers("migrations")


def test_usage_rows_gain_their_recorded_cause_and_balances_hold(django_db_blocker):
    before = [("overbae", "0077_deployed_model_cancelled")]
    after = [("overbae", "0078_ledger_cause")]
    rows = [
        ("grant", "50", "signup:7", {}),
        ("finetuning-job", "-3.5", "finetuning-job:j1", {"job_id": "j1"}),
        (
            "dedicated-inference",
            "-2",
            "dedicated:d1:2026-11-01T00:00:00",
            {"minutes": 4, "replicas": 1, "gpu_type": "H100"},
        ),
        ("workspace", "-0.25", "modal-sandbox:sb-1:2026-11-01T00:00:00", {}),
        ("assistant", "-0.01", "openrouter:gen-1", {"llm_usage": {"served_model": "m/x"}}),
    ]
    with scratch_database(django_db_blocker, before) as database:
        executor = MigrationExecutor(database)
        executor.migrate(before)
        state = executor.loader.project_state(before).apps
        user = state.get_model("overbae", "User").objects.create(email="cause@example.com")
        old = state.get_model("overbae", "BillingTelemetry")
        for service, amount, key, metadata in rows:
            old.objects.create(
                user=user, service=service, amount=amount, idempotency_key=key, metadata=metadata
            )
        executor = MigrationExecutor(database)
        executor.migrate(after)
        new = executor.loader.project_state(after).apps.get_model("overbae", "BillingTelemetry")

        described = {
            row.idempotency_key: (row.cause_kind, row.cause_id, row.actor_id, row.provider_ref)
            for row in new.objects.all()
        }
        assert described["signup:7"] == ("", "", None, "")
        assert described["finetuning-job:j1"] == ("finetune_job", "j1", user.pk, "")
        assert described["modal-sandbox:sb-1:2026-11-01T00:00:00"] == (
            "workspace_sandbox",
            "sb-1",
            None,
            "sb-1",
        )
        assert described["openrouter:gen-1"][3] == "gen-1"
        dedicated = new.objects.get(service="dedicated-inference")
        assert (dedicated.quantity, dedicated.unit, dedicated.unit_usd) == (
            4,
            "minute",
            Decimal("0.5"),
        )
        assert new.objects.aggregate(total=Sum("amount"))["total"] == Decimal("44.24")


def test_trigger_caps_become_credits(django_db_blocker):
    before = [("overbae", "0079_metered_container")]
    after = [("overbae", "0080_trigger_cap_credits")]
    with scratch_database(django_db_blocker, before) as database:
        executor = MigrationExecutor(database)
        executor.migrate(before)
        state = executor.loader.project_state(before).apps
        user = state.get_model("overbae", "User").objects.create(email="cap@example.com")
        project = state.get_model("overbae", "Project").objects.create(name="P", slug="cap")
        experiment = state.get_model("overbae", "Experiment").objects.create(
            project=project, created_by=user, name="E"
        )
        trigger = state.get_model("overbae", "ExperimentTrigger")
        for cap in (Decimal("2.50"), None):
            trigger.objects.create(
                experiment=experiment,
                kind="schedule",
                instruction="Go.",
                max_sends=1,
                hours=24,
                max_spend_usd=cap,
                created_by=user,
            )
        executor = MigrationExecutor(database)
        executor.migrate(after)
        new = executor.loader.project_state(after).apps.get_model("overbae", "ExperimentTrigger")
        assert sorted(new.objects.values_list("max_spend_credits", flat=True), key=str) == [
            Decimal("250.00"),
            None,
        ]

        executor = MigrationExecutor(database)
        executor.migrate(before)
        old = executor.loader.project_state(before).apps.get_model("overbae", "ExperimentTrigger")
        assert Decimal("2.50") in old.objects.values_list("max_spend_usd", flat=True)
