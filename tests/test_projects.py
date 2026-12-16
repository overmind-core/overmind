"""Members are added to a project by ``email``; unknown emails go through the
``ProjectInvite`` resource (tests/test_project_invites.py)."""

from __future__ import annotations

import uuid

import pytest
from django.urls import reverse
from factories import auth_client, make_user
from rest_framework.test import APIClient

from overbae.models import ManagedAgent, Project, ProjectMembership

pytestmark = [pytest.mark.django_db, pytest.mark.covers("tenancy")]


def _project_payload(slug_suffix: str | None = None) -> dict:
    suf = slug_suffix or uuid.uuid4().hex[:8]
    return {
        "name": f"Project {suf}",
        "slug": f"proj-{suf}",
        "is_active": True,
        "settings": {},
    }


def test_list_projects_includes_only_memberships():
    u1 = make_user("a@example.com")
    u2 = make_user("b@example.com")
    p1 = Project.objects.create(name="One", slug=f"one-{uuid.uuid4().hex[:6]}")
    p2 = Project.objects.create(name="Two", slug=f"two-{uuid.uuid4().hex[:6]}")
    ProjectMembership.objects.create(user=u1, project=p1)
    ProjectMembership.objects.create(user=u2, project=p2)

    r = auth_client(u1).get(reverse("project-list"))
    assert r.status_code == 200
    ids = {str(x["id"]) for x in r.data["results"]}
    assert str(p1.id) in ids
    assert str(p2.id) not in ids


def test_create_project_creates_owner_membership():
    u = make_user("owner@example.com")
    client = auth_client(u)
    payload = _project_payload()
    r = client.post(reverse("project-list"), payload, format="json")
    assert r.status_code == 201
    pid = r.data["id"]
    assert ProjectMembership.objects.filter(user=u, project_id=pid).exists()
    assert r.data["owner"] == u.pk and Project.objects.get(pk=pid).owner == u
    assert set(ManagedAgent.objects.filter(project_id=pid).values_list("specialty", flat=True)) == {
        "training",
        "tracing",
        "benchmarking",
        "data",
    }
    assert client.delete(reverse("project-detail", args=[pid])).status_code == 204


def test_account_scoped_api_key_can_create_project():
    from overbae.models import APIToken

    u = make_user("acct@example.com")
    raw, _token = APIToken.create_for_user(u, name="account")
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=raw)
    r = client.post(reverse("project-list"), _project_payload(), format="json")
    assert r.status_code == 201, r.data
    assert ProjectMembership.objects.filter(user=u, project_id=r.data["id"]).exists()


def test_project_scoped_api_key_cannot_create_project():
    from overbae.models import APIToken

    u = make_user("proj-key@example.com")
    existing = Project.objects.create(name="Pinned", slug=f"pin-{uuid.uuid4().hex[:6]}")
    ProjectMembership.objects.create(user=u, project=existing)
    raw, _token = APIToken.create_for_user(u, name="pinned", project=existing)
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=raw)
    before = Project.objects.count()
    r = client.post(reverse("project-list"), _project_payload(), format="json")
    assert r.status_code == 403, r.data
    assert Project.objects.count() == before
    detail = str(r.data.get("detail") or "")
    assert "account-scoped" in detail.lower() or "project-scoped" in detail.lower()


def test_destroy_project():
    u = make_user("del@example.com")
    project = Project.objects.create(name="Gone", slug=f"gone-{uuid.uuid4().hex[:6]}")
    ProjectMembership.objects.create(user=u, project=project)

    r = auth_client(u).delete(reverse("project-detail", kwargs={"id": project.id}))
    assert r.status_code == 204
    assert not Project.objects.filter(id=project.id).exists()


def test_free_user_can_create_more_than_five_projects():
    u = make_user("many@example.com")
    for i in range(6):
        p = Project.objects.create(name=f"Existing {i}", slug=f"ex-{i}-{uuid.uuid4().hex[:6]}")
        ProjectMembership.objects.create(user=u, project=p)

    r = auth_client(u).post(reverse("project-list"), _project_payload(), format="json")
    assert r.status_code == 201, r.data


def test_retrieve_other_project_not_visible():
    u1 = make_user("u1@example.com")
    u2 = make_user("u2@example.com")
    p2 = Project.objects.create(name="Foreign", slug=f"fr-{uuid.uuid4().hex[:6]}")
    ProjectMembership.objects.create(user=u2, project=p2)

    r = auth_client(u1).get(reverse("project-detail", kwargs={"id": p2.id}))
    assert r.status_code == 404


def test_list_memberships_for_project():
    owner = make_user("owner2@example.com")
    peer = make_user("peer@example.com")
    project = Project.objects.create(name="Team", slug=f"team-{uuid.uuid4().hex[:6]}")
    ProjectMembership.objects.create(user=owner, project=project)
    ProjectMembership.objects.create(user=peer, project=project)

    r = auth_client(owner).get(
        reverse("project-membership-list", kwargs={"project_id": project.id}),
    )
    assert r.status_code == 200
    emails = {row["user_email"] for row in r.data["results"]}
    assert owner.email in emails
    assert peer.email in emails


def test_add_member_idempotent_for_existing_member():
    owner = make_user("idemp@example.com")
    member = make_user("already@example.com")
    project = Project.objects.create(name="Same", slug=f"same-{uuid.uuid4().hex[:6]}")
    ProjectMembership.objects.create(user=owner, project=project)
    ProjectMembership.objects.create(user=member, project=project)

    r = auth_client(owner).post(
        reverse("project-membership-list", kwargs={"project_id": project.id}),
        {"email": member.email},
        format="json",
    )
    assert r.status_code == 201
    assert ProjectMembership.objects.filter(project=project, user=member).count() == 1


def test_add_member_unknown_email():
    owner = make_user("badmail@example.com")
    project = Project.objects.create(name="Bad", slug=f"bad-{uuid.uuid4().hex[:6]}")
    ProjectMembership.objects.create(user=owner, project=project)

    r = auth_client(owner).post(
        reverse("project-membership-list", kwargs={"project_id": project.id}),
        {"email": "nobody@example.com"},
        format="json",
    )
    assert r.status_code == 400
    assert r.data.get("code") == "user_not_found"
    assert "No user found" in r.data.get("detail", "")


def test_remove_membership():
    owner = make_user("rm@example.com")
    peer = make_user("gone@example.com")
    project = Project.objects.create(name="Rm", slug=f"rm-{uuid.uuid4().hex[:6]}")
    ProjectMembership.objects.create(user=owner, project=project)
    mem = ProjectMembership.objects.create(user=peer, project=project)

    r = auth_client(owner).delete(
        reverse(
            "project-membership-detail",
            kwargs={"project_id": project.id, "id": mem.id},
        ),
    )
    assert r.status_code == 204
    assert not ProjectMembership.objects.filter(id=mem.id).exists()


def test_owner_cannot_leave_project():
    owner = make_user("selfrm@example.com")
    project = Project.objects.create(name="SelfRm", slug=f"srm-{uuid.uuid4().hex[:6]}", owner=owner)
    mem = ProjectMembership.objects.create(user=owner, project=project)

    r = auth_client(owner).delete(
        reverse(
            "project-membership-detail",
            kwargs={"project_id": project.id, "id": mem.id},
        ),
    )
    assert r.status_code == 403
    assert ProjectMembership.objects.filter(id=mem.id).exists()


def test_partial_update_project():
    u = make_user("patch@example.com")
    project = Project.objects.create(name="Old", slug=f"old-{uuid.uuid4().hex[:6]}")
    ProjectMembership.objects.create(user=u, project=project)

    r = auth_client(u).patch(
        reverse("project-detail", kwargs={"id": project.id}),
        {"name": "Updated"},
        format="json",
    )
    assert r.status_code == 200
    assert r.data["name"] == "Updated"


def test_a_member_cannot_write_server_owned_project_fields():
    u = make_user("owned@example.com")
    project = Project.objects.create(
        name="P", slug=f"p-{uuid.uuid4().hex[:6]}", settings={"last_synced_at": "then"}
    )
    ProjectMembership.objects.create(user=u, project=project)

    r = auth_client(u).patch(
        reverse("project-detail", kwargs={"id": project.id}),
        {"is_active": False, "settings": {"repository_snapshot": "forged"}},
        format="json",
    )
    assert r.status_code == 200
    project.refresh_from_db()
    assert (project.is_active, project.settings) == (True, {"last_synced_at": "then"})


def test_a_deactivated_project_is_hidden_from_its_members():
    u = make_user("inactive@example.com")
    project = Project.objects.create(name="P", slug=f"p-{uuid.uuid4().hex[:6]}", is_active=False)
    ProjectMembership.objects.create(user=u, project=project)
    client = auth_client(u)

    assert client.get(reverse("project-list")).data["results"] == []
    assert client.get(reverse("project-detail", kwargs={"id": project.id})).status_code == 404


@pytest.mark.covers("ledger")
def test_a_member_cannot_remove_the_projects_owner():
    owner = make_user("payer@example.com")
    peer = make_user("peer@example.com")
    project = Project.objects.create(name="Paid", slug=f"pd-{uuid.uuid4().hex[:6]}", owner=owner)
    held = ProjectMembership.objects.create(user=owner, project=project)
    ProjectMembership.objects.create(user=peer, project=project)

    r = auth_client(peer).delete(
        reverse("project-membership-detail", kwargs={"project_id": project.id, "id": held.id}),
    )
    assert r.status_code == 403
    assert ProjectMembership.objects.filter(id=held.id).exists()


def test_member_can_leave_without_deleting_shared_resources():
    owner = make_user("stay@example.com")
    member = make_user("leave@example.com")
    project = Project.objects.create(name="Shared", slug="shared-leave", owner=owner)
    ProjectMembership.objects.create(user=owner, project=project)
    membership = ProjectMembership.objects.create(user=member, project=project)
    client = auth_client(member)
    result = client.delete(
        reverse("project-membership-detail", kwargs={"project_id": project.id, "id": membership.id})
    )
    assert result.status_code == 204
    assert client.get(reverse("project-detail", kwargs={"id": project.id})).status_code == 404
    assert (
        auth_client(owner).get(reverse("project-detail", kwargs={"id": project.id})).status_code
        == 200
    )
