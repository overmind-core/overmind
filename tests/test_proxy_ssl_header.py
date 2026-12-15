import pytest
from django.core.exceptions import ImproperlyConfigured
from django.http import HttpResponse
from django.middleware.csrf import CsrfViewMiddleware
from django.test import RequestFactory

from overbae.settings import proxy_ssl_header

pytestmark = pytest.mark.covers("authentication")

CSRF_TOKEN = "a" * 32


def _csrf_post(settings, *, forwarded_proto: str, edge_proto: str | None = None):
    headers = {
        "HTTP_HOST": "api.overmindlab.ai",
        "HTTP_ORIGIN": "https://api.overmindlab.ai",
        "HTTP_X_FORWARDED_PROTO": forwarded_proto,
    }
    if edge_proto is not None:
        headers["HTTP_X_EDGE_PROTO"] = edge_proto
    request = RequestFactory().post(
        f"/{settings.ADMIN_URL_PATH}login/",
        {"csrfmiddlewaretoken": CSRF_TOKEN},
        **headers,
    )
    request.COOKIES[settings.CSRF_COOKIE_NAME] = CSRF_TOKEN
    middleware = CsrfViewMiddleware(lambda _req: HttpResponse("ok"))
    middleware.process_request(request)
    rejection = middleware.process_view(request, lambda _req: HttpResponse("ok"), (), {})
    return request, rejection


def test_csrf_accepts_https_origin_when_edge_proto_survives_internal_http_hop(settings):
    settings.ALLOWED_HOSTS = ["api.overmindlab.ai"]
    settings.SECURE_PROXY_SSL_HEADER = proxy_ssl_header(
        {"DJANGO_PROXY_SSL_HEADER": "HTTP_X_EDGE_PROTO"}
    )

    request, rejection = _csrf_post(settings, forwarded_proto="http", edge_proto="https")

    assert rejection is None
    assert request.is_secure()
    assert request.build_absolute_uri("/api/mcp/") == "https://api.overmindlab.ai/api/mcp/"


def test_csrf_rejects_https_origin_when_edge_proto_is_not_https(settings):
    settings.ALLOWED_HOSTS = ["api.overmindlab.ai"]
    settings.SECURE_PROXY_SSL_HEADER = proxy_ssl_header(
        {"DJANGO_PROXY_SSL_HEADER": "HTTP_X_EDGE_PROTO"}
    )

    request, rejection = _csrf_post(settings, forwarded_proto="http", edge_proto="http")

    assert not request.is_secure()
    assert rejection is not None
    assert rejection.status_code == 403


@pytest.mark.covers("boot")
def test_proxy_ssl_header_defaults_and_rejects_non_meta_name():
    assert proxy_ssl_header({}) == ("HTTP_X_FORWARDED_PROTO", "https")
    assert proxy_ssl_header({"DJANGO_PROXY_SSL_HEADER": "  "}) == (
        "HTTP_X_FORWARDED_PROTO",
        "https",
    )
    assert proxy_ssl_header({"DJANGO_PROXY_SSL_HEADER": "HTTP_X_EDGE_PROTO"}) == (
        "HTTP_X_EDGE_PROTO",
        "https",
    )
    with pytest.raises(ImproperlyConfigured, match="HTTP_"):
        proxy_ssl_header({"DJANGO_PROXY_SSL_HEADER": "X-Edge-Proto"})
