from __future__ import annotations

from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from factories import auth_client, make_project, make_user

from overbae.models import BillingService, BillingTelemetry
from overbae.services import billing_ledger
from overbae.services.billing_ledger import (
    SIGNUP_CREDITS_USD,
    balance_usd,
    grant_signup_credits,
    granted_usd,
)

pytestmark = [pytest.mark.django_db, pytest.mark.covers("ledger")]

User = get_user_model()


def spend(user, usd, key):
    """A provider cost of the user's own project, as the meters write it."""
    project = make_project(member=user)
    found = billing_ledger.cause(project.pk, BillingService.INFERENCE, "api_key", key)
    return billing_ledger.charge(
        found,
        usd,
        key=key,
        resource="openrouter m",
        quantity=Decimal(1),
        unit="generation",
        unit_usd=usd,
    )


def test_signup_grants_exactly_50_credits_once():
    user = User.objects.create_user(
        email="signup-grant@example.com",
        password="x",
        clerk_user_id="clerk_signup_grant",
    )
    rows = BillingTelemetry.objects.filter(user=user, service=BillingService.GRANT)
    assert rows.count() == 1
    assert rows.get().amount == SIGNUP_CREDITS_USD
    assert balance_usd(user) == SIGNUP_CREDITS_USD

    grant_signup_credits(user)
    assert rows.count() == 1
    assert balance_usd(user) == SIGNUP_CREDITS_USD


def test_charges_reduce_the_balance_below_zero_and_close_the_start_gate():
    user = User.objects.create_user(
        email="deduct@example.com",
        password="x",
        clerk_user_id="clerk_deduct",
    )
    assert balance_usd(user) == SIGNUP_CREDITS_USD

    spend(user, Decimal("3.5"), "inf-1")
    assert balance_usd(user) == Decimal("46.5")

    spend(user, Decimal("46.5"), "inf-2")
    assert balance_usd(user) == Decimal("0")

    assert not billing_ledger.can_spend(user.owned_projects.first().pk)

    # Post-hoc debit still records full amount (ledger truth).
    spend(user, Decimal("1"), "inf-3")
    assert balance_usd(user) == Decimal("-1")
    # Usage never shrinks the granted total (progress-bar denominator).
    assert granted_usd(user) == SIGNUP_CREDITS_USD


def test_ledger_lists_own_entries_newest_first():
    user = User.objects.create_user(
        email="ledger@example.com",
        password="x",
        clerk_user_id="clerk_ledger",
    )
    other = User.objects.create_user(
        email="other-ledger@example.com",
        password="x",
        clerk_user_id="clerk_ledger_other",
    )
    spend(user, Decimal("1.25"), "ledger-inf-1")
    # Other user's row must not appear.
    spend(other, Decimal("9"), "ledger-inf-other")

    r = auth_client(user).get(reverse("billing-ledger"))
    assert r.status_code == 200
    results = r.data["results"]
    assert r.data["count"] == 2  # signup grant + inference debit
    assert results[0]["service"] == BillingService.INFERENCE
    assert results[0]["service_label"] == "Inference"
    assert results[0]["amount"] == "-1.2500000"
    assert results[1]["service"] == BillingService.GRANT
    assert results[1]["amount"] == "50.0000000"


@pytest.mark.parametrize("ordering", ["service", "-service", "project__name", "-project__name"])
def test_ledger_sorts_visible_labels_and_keeps_missing_projects_last(ordering):
    user = make_user()
    BillingTelemetry.objects.filter(user=user).delete()
    project = make_project(name="Alpha")
    first = BillingTelemetry.objects.create(
        user=user, project=project, amount=-1, service=BillingService.INFERENCE_FT_MODEL
    )
    second = BillingTelemetry.objects.create(user=user, amount=-2, service=BillingService.INFERENCE)
    response = auth_client(user).get(
        reverse("billing-ledger"), {"ordering": ordering, "page_size": 1}
    )
    assert response.status_code == 200, response.content
    expected = second if ordering == "-service" else first
    assert response.data["results"][0]["id"] == str(expected.id)
