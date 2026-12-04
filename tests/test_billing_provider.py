from __future__ import annotations

from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from factories import api_key_client, auth_client, make_project, make_user

from overbae.models import BillingService, BillingTelemetry, Experiment
from overbae.services import billing_ledger
from overbae.services.billing_ledger import grant_signup_credits
from overbae.services.billing_provider import get_billing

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


def _make_user(slug: str) -> User:
    return User.objects.create_user(
        email=f"{slug}@example.com",
        password="x",
        clerk_user_id=f"clerk_{slug}",
    )


@pytest.fixture
def uncapped(_commercial_billing, settings):
    settings.STRIPE_SECRET_KEY = ""
    return settings


def test_uncapped_skips_signup_grant(uncapped):
    user = _make_user("uncapped-grant")
    assert not get_billing().enabled
    assert grant_signup_credits(user) is None
    assert not BillingTelemetry.objects.filter(user=user).exists()


def test_uncapped_me_and_spend_routes(uncapped):
    user = _make_user("uncapped-api")
    spend(user, Decimal("2"), "inf-api")
    client = auth_client(user)

    me = client.get(reverse("user-me"))
    assert me.status_code == 200
    assert me.data["billing_enabled"] is False

    account = client.get(reverse("billing-account"))
    assert account.status_code == 200
    assert account.data["billing_enabled"] is False
    assert account.data["credits_spent_usd"] == "2.0000"

    ledger = client.get(reverse("billing-ledger"))
    assert ledger.status_code == 200
    assert ledger.data["count"] == 1

    topup = client.post(reverse("billing-topup"), {"amount_usd": 10}, format="json")
    assert topup.status_code == 404

    confirm = client.post(reverse("billing-topup-confirm"), {"session_id": "cs_any"})
    assert confirm.status_code == 404


def test_commercial_me_enables_billing():
    user = _make_user("capped-api")
    r = auth_client(user).get(reverse("user-me"))
    assert r.status_code == 200
    assert r.data["billing_enabled"] is True
    assert BillingTelemetry.objects.filter(user=user).exists()


def test_ledger_experiment_choices_keep_retained_history_and_project_key_scope():
    from factories import auth_client, make_project

    from overbae.models import BillingTelemetry

    owner = make_user()
    stranger = make_user()
    project = make_project(member=owner)
    other = make_project(member=owner)
    retained = Experiment.objects.create(project=project, created_by=owner, name="Retained")
    foreign = Experiment.objects.create(project=other, created_by=owner, name="Other project")
    private = Experiment.objects.create(project=project, created_by=stranger, name="Other payer")
    for user, scope, experiment in [
        (owner, project, retained),
        (owner, other, foreign),
        (stranger, project, private),
    ]:
        BillingTelemetry.objects.create(
            user=user, project=scope, experiment=experiment, service="evaluation", amount=-1
        )
    BillingTelemetry.objects.create(
        user=owner, project=project, experiment=foreign, service="evaluation", amount=-1
    )
    response = auth_client(owner).get(reverse("billing-experiments"), {"project": project.pk})
    assert response.status_code == 200
    assert response.data == [{"id": str(retained.pk), "name": "Retained"}]
    response = api_key_client(owner, project).get(
        reverse("billing-experiments"), {"project": other.pk}
    )
    assert response.status_code == 200 and response.data == []
    assert (
        auth_client(owner).get(reverse("billing-experiments"), {"project": "invalid"}).status_code
        == 400
    )
