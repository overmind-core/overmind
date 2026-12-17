import pytest
from factories import make_project

from overbae.models import Capability, IdentityAlias
from overbae.services.capabilities import identity
from overbae.services.connectors.capabilities import resolve_capability as connector_resolve

pytestmark = [pytest.mark.django_db, pytest.mark.covers("identity")]


def _capability(project, name, slug=None, **extra) -> Capability:
    return Capability.objects.create(
        project=project, name=name, slug=slug or name.lower().replace(" ", "-"), **extra
    )


def test_save_records_id_name_and_slug_aliases_and_keeps_old_ones_on_rename():
    project = make_project()
    capability = _capability(project, "Ticket Triage")
    assert set(
        IdentityAlias.objects.filter(capability=capability).values_list("value", flat=True)
    ) == {
        str(capability.id),
        "ticket triage",
        "ticket-triage",
    }
    capability.name = "Support Triage"
    capability.save(update_fields=["name"])
    values = set(
        IdentityAlias.objects.filter(capability=capability).values_list("value", flat=True)
    )
    assert {"ticket triage", "support triage"} <= values
    # The slug is untouched by a rename and keeps resolving.
    assert "ticket-triage" in values
    assert identity.lookup(project.id, "ticket-triage") == capability


def test_lookup_resolves_id_name_slug_and_slugified_name_case_insensitively():
    project = make_project()
    capability = _capability(project, "Ticket Triage")
    for probe in [str(capability.id), "TICKET TRIAGE", "ticket-triage", "Ticket  Triage"]:
        assert identity.lookup(project.id, probe) == capability, probe
    assert identity.lookup(project.id, "nope") is None
    assert identity.lookup(make_project().id, "ticket-triage") is None


def test_lookup_hides_leftover_unless_asked_and_never_returns_deleted():
    project = make_project()
    old = _capability(project, "Old Triage", status=Capability.Status.LEFTOVER)
    gone = _capability(project, "Gone Triage", status=Capability.Status.DELETED)

    assert identity.lookup(project.id, "Old Triage") is None
    assert identity.lookup(project.id, "Old Triage", include_leftover=True) == old
    assert identity.lookup(project.id, "Gone Triage") is None
    assert identity.lookup(project.id, str(gone.id), include_leftover=True) is None


def test_resolve_capability_follows_renames():
    from overbae.services.entity_resolution import resolve_capability

    project = make_project()
    capability = _capability(project, "Ticket Triage")
    capability.name = "Support Triage"
    capability.save(update_fields=["name"])
    assert resolve_capability(project, "Ticket Triage") == (capability, None)


def test_connector_mapping_observes_reactivates_and_never_mints_a_peer():
    project = make_project()
    mapping = {"auto_create": True, "assignments": {}}

    fresh = connector_resolve("Checkout Bot", mapping, project)
    assert fresh.observed is True and fresh.status == Capability.Status.CURRENT
    assert connector_resolve("checkout bot", mapping, project) == fresh

    fresh.status = Capability.Status.LEFTOVER
    fresh.save(update_fields=["status"])
    assert connector_resolve("Checkout Bot", mapping, project) == fresh
    fresh.refresh_from_db()
    assert fresh.status == Capability.Status.CURRENT

    assert connector_resolve("Checkout Bot", {"auto_create": False}, project) is None
    assert Capability.objects.filter(project=project).count() == 1


def test_connector_assignment_and_fallback_resolve_through_aliases():
    project = make_project()
    capability = _capability(project, "Triage")
    capability.slug = "triage-v2"
    capability.save(update_fields=["slug"])
    mapping = {"assignments": {"svc-a": "triage"}, "fallback_capability_id": str(capability.id)}
    assert connector_resolve("svc-a", mapping, project) == capability
    assert connector_resolve(None, mapping, project) == capability
    assert connector_resolve("svc-unknown", mapping, project) == capability
