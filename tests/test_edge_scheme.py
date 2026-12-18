from __future__ import annotations

import pytest
from django.test import Client
from django.urls import reverse

from overbae.models import User

pytestmark = [pytest.mark.django_db, pytest.mark.covers("authentication")]

# The test client sends no Host, and its default port 80 would not match an HTTPS origin.
HOST = {"Host": "testserver"}
# One proxy: it terminates TLS and forwards the scheme.
ONE_PROXY = {**HOST, "X-Forwarded-Proto": "https"}
# The Caddy edge: the internal load balancer after it rewrites X-Forwarded-Proto to http.
BEHIND_THE_EDGE = {**HOST, "X-Edge-Proto": "https", "X-Forwarded-Proto": "http"}
PLAIN_HTTP_AT_THE_EDGE = {**HOST, "X-Edge-Proto": "http", "X-Forwarded-Proto": "http"}


def _sign_in(headers: dict[str, str]):
    User.objects.create_superuser(email="operator@example.com", password="correct horse")
    client = Client(enforce_csrf_checks=True)
    login = reverse("admin:login")
    client.get(login, headers=headers)
    return client.post(
        login,
        {
            "csrfmiddlewaretoken": client.cookies["csrftoken"].value,
            "username": "operator@example.com",
            "password": "correct horse",
            "next": reverse("admin:index"),
        },
        headers={**headers, "Origin": "https://testserver"},
    )


@pytest.mark.parametrize(
    ("proxy_ssl_header", "headers", "status"),
    [
        ("HTTP_X_FORWARDED_PROTO", ONE_PROXY, 302),
        ("HTTP_X_EDGE_PROTO", BEHIND_THE_EDGE, 302),
        ("HTTP_X_EDGE_PROTO", PLAIN_HTTP_AT_THE_EDGE, 403),
    ],
    ids=["one proxy", "behind the edge", "plain http at the edge"],
)
def test_admin_sign_in_from_an_https_origin_passes_only_over_https(
    settings, proxy_ssl_header, headers, status
):
    settings.SECURE_PROXY_SSL_HEADER = (proxy_ssl_header, "https")

    response = _sign_in(headers)

    assert response.status_code == status
