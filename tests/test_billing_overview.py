from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone
from factories import api_key_client, auth_client, make_project, make_user

from overbae.models import BillingService, BillingTelemetry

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


def test_container_cost_is_allocated_across_days():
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
    records = client.get("/api/billing/usage/?days=90").data["records"]
    assert sum(Decimal(item["spent_usd"]) for item in records) == seconds / 1000
    first = next(item for item in records if str(item["day"]) == str(began.date()))
    assert Decimal(first["spent_usd"]) == Decimal("3.6")
