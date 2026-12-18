from __future__ import annotations

import pytest
from django.test import Client
from django.urls import reverse

from overbae.models import User

pytestmark = [pytest.mark.django_db, pytest.mark.covers("authentication")]

# What reaches Django on a hosted deployment: the edge's copy of the client's scheme,
# and the internal load balancer's own plain-HTTP X-Forwarded-Proto. The test client
# sends no Host, and its default port 80 would not match an HTTPS origin.
BEHIND_THE_EDGE = {"Host": "testserver", "X-Edge-Proto": "https", "X-Forwarded-Proto": "http"}


def test_admin_sign_in_over_https_through_the_edge_passes_the_csrf_check():
    User.objects.create_superuser(email="operator@example.com", password="correct horse")
    client = Client(enforce_csrf_checks=True)
    login = reverse("admin:login")
    client.get(login, headers=BEHIND_THE_EDGE)

    response = client.post(
        login,
        {
            "csrfmiddlewaretoken": client.cookies["csrftoken"].value,
            "username": "operator@example.com",
            "password": "correct horse",
            "next": reverse("admin:index"),
        },
        headers={**BEHIND_THE_EDGE, "Origin": "https://testserver"},
    )

    assert response.status_code == 302
    assert response["Location"] == reverse("admin:index")
