from __future__ import annotations

from datetime import timedelta

import pytest
from django.db import connection
from django.utils import timezone
from factories import make_project, make_span, make_user
from rest_framework import status
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from collector import store_spans
from overbae.api.scoping import project_ids_for
from overbae.models import APIToken, Project, ProjectMembership, User

pytestmark = [pytest.mark.django_db, pytest.mark.covers("authentication")]


def test_console_can_preflight_project_scoped_trace_requests(settings):
    settings.CORS_ALLOWED_ORIGINS = ["http://localhost:5173"]
    response = APIClient().options(
        "/api/traces/0123456789abcdef0123456789abcdef/",
        HTTP_ORIGIN="http://localhost:5173",
        HTTP_ACCESS_CONTROL_REQUEST_METHOD="GET",
        HTTP_ACCESS_CONTROL_REQUEST_HEADERS="authorization,x-project-id",
    )
    assert response.status_code == 200
    allowed = response["Access-Control-Allow-Headers"].lower().split(", ")
    assert {"authorization", "x-project-id"} <= set(allowed)
    assert response["Access-Control-Allow-Origin"] in {"*", "http://localhost:5173"}


def _jwt(user: User) -> APIClient:
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}")
    return client


def _api_key_client(user: User, *, project: Project | None = None) -> tuple[APIClient, str]:
    raw, _ = APIToken.create_for_user(user, project=project)
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=raw)
    return client, raw


def test_create_stores_description_and_dialog_expiry():
    user, project = make_user(), make_project()
    ProjectMembership.objects.create(user=user, project=project)

    r = _jwt(user).post(
        "/api/auth/api-keys/",
        {
            "name": "CLI",
            "description": "api key for overmind",
            "expires_in_days": 90,
            "project": str(project.id),
        },
        format="json",
    )
    assert r.status_code == status.HTTP_201_CREATED
    token = APIToken.objects.get(id=r.data["id"])
    assert token.description == "api key for overmind"
    assert token.expires_at is not None
    assert r.data["expires_at"] is not None


def test_create_with_project_mints_project_scope():
    user, project = make_user(), make_project()
    ProjectMembership.objects.create(user=user, project=project)

    r = _jwt(user).post("/api/auth/api-keys/", {"name": "cli", "project": str(project.id)})
    assert r.status_code == status.HTTP_201_CREATED
    assert r.data["scope"] == {
        "scope": "project",
        "resourceIds": [str(project.id)],
        "permission": ["read", "write"],
    }
    token = APIToken.objects.get(id=r.data["id"])
    assert token.project_id == project.id
    assert [str(pid) for pid in project_ids_for(user, token)] == [str(project.id)]


def test_create_account_scope_covers_all_memberships():
    user, a, b = make_user(), make_project(), make_project()
    ProjectMembership.objects.create(user=user, project=a)
    ProjectMembership.objects.create(user=user, project=b)

    r = _jwt(user).post(
        "/api/auth/api-keys/",
        {"name": "root", "scope": {"scope": "account", "permission": ["read", "write"]}},
        format="json",
    )
    assert r.status_code == status.HTTP_201_CREATED
    assert r.data["scope"]["scope"] == "account"
    assert r.data["project"] is None
    token = APIToken.objects.get(id=r.data["id"])
    assert {str(pid) for pid in token.allowed_project_ids()} == {str(a.id), str(b.id)}


def test_account_api_key_can_mint_project_scoped_key():
    user, project = make_user(), make_project()
    ProjectMembership.objects.create(user=user, project=project)
    client, raw = _api_key_client(user)

    r = client.post(
        "/api/auth/api-keys/", {"name": "mcp", "project": str(project.id)}, format="json"
    )
    assert r.status_code == status.HTTP_201_CREATED
    assert r.data["scope"]["scope"] == "project"
    assert r.data["scope"]["resourceIds"] == [str(project.id)]
    assert r.data["key"].startswith("ovr_")


def test_project_api_key_mints_only_for_its_own_project():
    user, own, sibling = make_user(), make_project(), make_project()
    ProjectMembership.objects.create(user=user, project=own)
    ProjectMembership.objects.create(user=user, project=sibling)
    client, _ = _api_key_client(user, project=own)

    account = {"name": "x", "scope": {"scope": "account", "permission": ["read", "write"]}}
    pinned = {
        "name": "x",
        "scope": {"scope": "project", "resourceIds": [str(sibling.id)], "permission": ["read"]},
    }
    for body in (account, {"name": "x", "project": str(sibling.id)}, pinned):
        r = client.post("/api/auth/api-keys/", body, format="json")
        assert r.status_code == status.HTTP_403_FORBIDDEN, body

    r = client.post("/api/auth/api-keys/", {"name": "x", "project": str(own.id)}, format="json")
    assert r.status_code == status.HTTP_201_CREATED
    assert r.data["scope"]["resourceIds"] == [str(own.id)]
    assert APIToken.objects.filter(user=user).count() == 2


def test_read_only_api_key_cannot_write():
    user, project = make_user(), make_project()
    ProjectMembership.objects.create(user=user, project=project)
    raw, _ = APIToken.create_for_user(user, project=project, permission=["read"])
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=raw)

    assert client.get(f"/api/projects/{project.id}/").status_code == status.HTTP_200_OK
    r = client.patch(f"/api/projects/{project.id}/", {"name": "renamed"}, format="json")
    assert r.status_code == status.HTTP_403_FORBIDDEN
    project.refresh_from_db()
    assert project.name != "renamed"


def test_api_key_mints_only_permissions_it_holds():
    user, project = make_user(), make_project()
    ProjectMembership.objects.create(user=user, project=project)
    raw, _ = APIToken.create_for_user(user, project=project, permission=["write"])
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=raw)

    wider = client.post("/api/auth/api-keys/", {"project": str(project.id)}, format="json")
    assert wider.status_code == status.HTTP_403_FORBIDDEN

    same = {
        "scope": {"scope": "project", "resourceIds": [str(project.id)], "permission": ["write"]}
    }
    r = client.post("/api/auth/api-keys/", same, format="json")
    assert r.status_code == status.HTTP_201_CREATED
    assert r.data["scope"]["permission"] == ["write"]


def test_api_key_current_returns_scope():
    user, project = make_user(), make_project()
    ProjectMembership.objects.create(user=user, project=project)
    account_client, _ = _api_key_client(user)
    project_client, _ = _api_key_client(user, project=project)

    account = account_client.get("/api/auth/api-keys/current/")
    assert account.status_code == status.HTTP_200_OK
    assert account.data["scope"] == "account"

    pinned = project_client.get("/api/auth/api-keys/current/")
    assert pinned.status_code == status.HTTP_200_OK
    assert pinned.data["scope"] == "project"
    assert pinned.data["resourceIds"] == [str(project.id)]


def test_a_key_records_its_last_use_at_most_once_a_minute():
    user, project = make_user(), make_project()
    ProjectMembership.objects.create(user=user, project=project)
    client, _ = _api_key_client(user, project=project)

    def last_use_after_a_request():
        assert client.get("/api/auth/api-keys/current/").status_code == status.HTTP_200_OK
        return APIToken.objects.get(user=user).last_used_at

    first = last_use_after_a_request()
    assert first is not None
    assert last_use_after_a_request() == first

    stale = timezone.now() - timedelta(minutes=2)
    APIToken.objects.filter(user=user).update(last_used_at=stale)
    assert last_use_after_a_request() > stale


def test_a_concurrent_request_does_not_write_the_last_use_again():
    user, project = make_user(), make_project()
    ProjectMembership.objects.create(user=user, project=project)
    client, _ = _api_key_client(user, project=project)
    other_request = timezone.now()

    def other_request_writes_after_the_read(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if sql.startswith("SELECT") and "token_hash" in sql.partition("WHERE")[2]:
            APIToken.objects.filter(user=user).update(last_used_at=other_request)
        return result

    with connection.execute_wrapper(other_request_writes_after_the_read):
        assert client.get("/api/auth/api-keys/current/").status_code == status.HTTP_200_OK
    assert APIToken.objects.get(user=user).last_used_at == other_request


def test_create_requires_project_or_scope():
    r = _jwt(make_user()).post("/api/auth/api-keys/", {"name": "x"})
    assert r.status_code == status.HTTP_400_BAD_REQUEST


def test_invited_member_can_only_pin_their_project_via_project_field():
    owner, invitee = make_user(), make_user()
    owned, shared = make_project(), make_project()
    ProjectMembership.objects.create(user=owner, project=owned)
    ProjectMembership.objects.create(user=owner, project=shared)
    ProjectMembership.objects.create(user=invitee, project=shared)

    r = _jwt(invitee).post("/api/auth/api-keys/", {"project": str(shared.id)}, format="json")
    assert r.status_code == status.HTTP_201_CREATED
    assert r.data["scope"]["scope"] == "project"
    assert r.data["scope"]["resourceIds"] == [str(shared.id)]

    denied = _jwt(invitee).post("/api/auth/api-keys/", {"project": str(owned.id)}, format="json")
    assert denied.status_code == status.HTTP_403_FORBIDDEN


def test_project_key_does_not_see_sibling_membership():
    user, a, b = make_user(), make_project(), make_project()
    ProjectMembership.objects.create(user=user, project=a)
    ProjectMembership.objects.create(user=user, project=b)
    _, token = APIToken.create_for_user(user, project=a)
    assert [str(pid) for pid in project_ids_for(user, token)] == [str(a.id)]


def test_removed_membership_revokes_project_key_access():
    user, project = make_user(), make_project()
    membership = ProjectMembership.objects.create(user=user, project=project)
    client, _ = _api_key_client(user, project=project)
    assert client.get(f"/api/projects/{project.pk}/").status_code == 200
    membership.delete()
    assert client.get(f"/api/projects/{project.pk}/").status_code == 401


@pytest.mark.parametrize(
    "allowed_ips,address,expected",
    [
        (["203.0.113.0/24"], "203.0.113.10", 200),
        (["203.0.113.0/24"], "198.51.100.10", 401),
        (["203.0.113.0/24"], "::ffff:203.0.113.10", 200),
        (["2001:db8:1::/48"], "2001:db8:1::10", 200),
        (["2001:db8:1::/48"], "2001:db8:2::10", 401),
        ([], "198.51.100.10", 200),
    ],
)
def test_rest_key_enforces_ip_network(allowed_ips, address, expected):
    user = make_user()
    raw, token = APIToken.create_for_user(user)
    token.allowed_ips = allowed_ips
    token.save(update_fields=["allowed_ips"])
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=raw)
    assert client.get("/api/auth/me/", REMOTE_ADDR=address).status_code == expected


@pytest.mark.parametrize("linked", [False, True])
def test_clerk_rejects_inactive_accounts(clerk, linked):
    user = make_user(is_active=False)
    clerk_id = clerk.user(user.email)
    if linked:
        user.clerk_user_id = clerk_id
        user.save(update_fields=["clerk_user_id"])
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {clerk.token(clerk_id)}")
    assert client.get("/api/auth/me/").status_code == 401
    user.refresh_from_db()
    assert user.is_active is False
    if not linked:
        assert user.clerk_user_id != clerk_id


@pytest.mark.covers("tenancy")
@pytest.mark.parametrize("route", ["capabilities", "eval-sets", "eval-matrix"])
def test_project_key_cannot_create_in_sibling_project(route):
    user = make_user()
    own, sibling = make_project(member=user), make_project(member=user)
    client, _ = _api_key_client(user, project=own)
    body = {"project": str(sibling.pk), "name": "Private", "type": "llm", "source": "Correct"}
    response = client.post(f"/api/{route}/", body, format="json")
    assert response.status_code == (400 if route == "capabilities" else 403)


@pytest.mark.covers("tenancy")
def test_project_key_cannot_read_sibling_trace(trace_collector):
    user = make_user()
    own, sibling = make_project(member=user), make_project(member=user)
    span = make_span(sibling, trace_id="1" * 32)
    store_spans(sibling, span)
    client, _ = _api_key_client(user, project=own)
    for named in ({}, {"project": str(sibling.pk)}):
        assert client.get(f"/api/traces/{span.trace_id}/", named).status_code == 404


def test_create_refuses_an_empty_permission_and_a_project_beside_a_scope():
    user, project = make_user(), make_project()
    ProjectMembership.objects.create(user=user, project=project)
    pinned = {"scope": "project", "resourceIds": [str(project.id)], "permission": ["read"]}
    for body in (
        {"scope": {"scope": "account", "permission": []}},
        {"project": str(project.id), "scope": pinned},
    ):
        r = _jwt(user).post("/api/auth/api-keys/", body, format="json")
        assert r.status_code == status.HTTP_400_BAD_REQUEST, body
    assert not APIToken.objects.filter(user=user).exists()


@pytest.mark.covers("tenancy")
def test_project_key_manages_only_its_projects_keys():
    user = make_user()
    own, sibling = make_project(member=user), make_project(member=user)
    client, _ = _api_key_client(user, project=own)
    _, sibling_key = APIToken.create_for_user(user, project=sibling)
    _, account_key = APIToken.create_for_user(user)

    listed = {row["id"] for row in client.get("/api/auth/api-keys/").data["results"]}
    assert listed == {
        str(pk)
        for pk in APIToken.objects.filter(user=user, project=own).values_list("pk", flat=True)
    }
    for other in (sibling_key, account_key):
        assert client.delete(f"/api/auth/api-keys/{other.pk}/").status_code == 404
        other.refresh_from_db()
        assert other.is_active


@pytest.mark.covers("tenancy")
def test_project_key_reads_only_its_projects_ledger():
    from decimal import Decimal

    from overbae.models import BillingService, BillingTelemetry

    user = make_user()
    own, sibling = make_project(member=user), make_project(member=user)
    for project in (own, sibling, None):
        BillingTelemetry.objects.create(
            user=user, project=project, amount=Decimal("1"), service=BillingService.choices[0][0]
        )
    client, _ = _api_key_client(user, project=own)

    rows = client.get("/api/billing/ledger/").data["results"]
    assert [row["project_id"] for row in rows] == [str(own.pk)]
