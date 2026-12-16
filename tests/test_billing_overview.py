from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone
from factories import api_key_client, auth_client, make_project, make_user

from overbae.models import BillingBudget, BillingService, BillingTelemetry

pytestmark = [pytest.mark.django_db, pytest.mark.covers("ledger")]


def test_usage_aggregates_all_charges_excluding_credits_other_accounts_and_old_usage():
    user = make_user("usage@example.com")
    other = make_user("other-usage@example.com")
    project = make_project(member=user)
    second = make_project(member=user)
    BillingTelemetry.objects.bulk_create(
        [
            BillingTelemetry(
                user=user, project=project, amount=Decimal("-.01"), service=BillingService.INFERENCE
            )
            for _ in range(120)
        ]
    )
    BillingTelemetry.objects.create(
        user=user, project=second, amount=-2, service=BillingService.FINETUNING_JOB
    )
    BillingTelemetry.objects.create(user=user, amount=50, service=BillingService.GRANT)
    BillingTelemetry.objects.create(user=other, amount=-100, service=BillingService.EVALUATION)
    old = BillingTelemetry.objects.create(user=user, amount=-8, service=BillingService.EVALUATION)
    BillingTelemetry.objects.filter(pk=old.pk).update(timestamp=timezone.now() - timedelta(days=40))
    result = auth_client(user).get("/api/billing/usage/?days=30")
    assert result.status_code == 200
    assert {row["service"]: Decimal(row["spent_usd"]) for row in result.data["records"]} == {
        "inference": Decimal("1.2"),
        "finetuning-job": Decimal("2"),
    }
    scoped = api_key_client(user, project).get("/api/billing/usage/?days=30")
    assert {row["service"] for row in scoped.data["records"]} == {"inference"}
    assert auth_client(user).get("/api/billing/usage/?days=9999").status_code == 400


def test_budget_persists_per_account_and_reports_only_current_month_spend():
    user = make_user("budget@example.com")
    other = make_user("budget-other@example.com")
    project = make_project(member=user)
    client = auth_client(user)
    assert client.get("/api/billing/budget/").data["amount_usd"] is None

    assert not BillingBudget.objects.exists()
    payload = {"amount_usd": "100.00", "thresholds": [50, 80]}
    assert client.put("/api/billing/budget/", payload, format="json").status_code == 200
    BillingTelemetry.objects.create(user=user, amount=-81, service=BillingService.INFERENCE)
    BillingTelemetry.objects.create(user=user, amount=200, service=BillingService.PURCHASE)
    old = BillingTelemetry.objects.create(user=user, amount=-900, service=BillingService.INFERENCE)
    BillingTelemetry.objects.filter(pk=old.pk).update(
        timestamp=timezone.now().replace(day=1, hour=0, minute=0, second=0) - timedelta(days=1)
    )
    result = client.get("/api/billing/budget/")
    assert Decimal(result.data["spent_usd"]) == 81
    assert result.data["thresholds"] == [50, 80]
    assert auth_client(other).get("/api/billing/budget/").data["amount_usd"] is None
    assert (
        api_key_client(user, project)
        .put("/api/billing/budget/", payload, format="json")
        .status_code
        == 403
    )
    assert api_key_client(user, project).get("/api/billing/budget/").status_code == 403
    assert (
        client.put(
            "/api/billing/budget/", {**payload, "thresholds": [80, 50]}, format="json"
        ).status_code
        == 400
    )
    assert (
        client.put(
            "/api/billing/budget/", {**payload, "amount_usd": None}, format="json"
        ).status_code
        == 200
    )
    assert client.get("/api/billing/budget/").data["amount_usd"] is None


def test_container_cost_is_allocated_across_days_and_month_boundary():
    user = make_user("meter-window@example.com")
    now = timezone.now().replace(microsecond=0)
    month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    began = month - timedelta(hours=1)
    ended = (month + (now - month) / 2).replace(microsecond=0)
    seconds = Decimal(str((ended - began).total_seconds()))
    row = BillingTelemetry.objects.create(
        user=user,
        amount=-seconds / 1000,
        service=BillingService.INFERENCE,
        started_at=began,
        ended_at=ended,
    )
    BillingTelemetry.objects.filter(pk=row.pk).update(timestamp=began)
    client = auth_client(user)
    expected = Decimal(str((ended - month).total_seconds())) / 1000
    assert Decimal(client.get("/api/billing/budget/").data["spent_usd"]) == expected
    records = client.get("/api/billing/usage/?days=90").data["records"]
    assert sum(Decimal(item["spent_usd"]) for item in records) == seconds / 1000
    first = next(item for item in records if str(item["day"]) == str(began.date()))
    assert Decimal(first["spent_usd"]) == Decimal("3.6")
