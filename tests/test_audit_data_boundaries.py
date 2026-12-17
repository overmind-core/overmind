import uuid

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from factories import (
    make_capability,
    make_connector,
    make_project,
    make_span,
    make_user,
    member_client,
)

from collector import store_spans
from overbae.management.commands.seed_demo import SLUG, reset_demo_billing
from overbae.models import BillingTelemetry, Capability, Cell, ConnectorSyncConfig, Dataset
from overbae.services import otel_collector
from overbae.services.connectors.capabilities import relabel_connector_capabilities
from overbae.services.connectors.schema import (
    CONNECTOR_CAPABILITY_KEY_ATTR,
    CONNECTOR_CREDENTIAL_ID_ATTR,
)

pytestmark = [pytest.mark.django_db, pytest.mark.covers("lineage")]


@pytest.mark.covers("ledger")
def test_demo_reset_preserves_real_owner_ledger():
    owner = make_user()
    initial = set(BillingTelemetry.objects.values_list("pk", flat=True))
    demo = make_project(slug=SLUG)
    real = make_project()
    keep = [
        BillingTelemetry.objects.create(
            user=owner, project=project, service=service, amount=amount
        ).pk
        for project, service, amount in [
            (real, "evaluation", -2),
            (None, "purchase", 100),
            (None, "grant", 10),
        ]
    ]
    BillingTelemetry.objects.create(user=owner, project=demo, service="evaluation", amount=-5)
    BillingTelemetry.objects.create(
        user=owner, service="purchase", amount=50, idempotency_key="topup:cs_live_seed_a1B2c3"
    )
    reset_demo_billing(owner.email)
    assert set(BillingTelemetry.objects.values_list("pk", flat=True)) == set(keep) | initial


@pytest.mark.usefixtures("trace_collector")
@pytest.mark.covers("vendor-connectors")
def test_a_new_mapping_moves_the_imported_spans_and_no_others():
    project = make_project()
    agent, other = (make_capability(project, name) for name in ("Agent", "Other"))
    credential = make_connector("langsmith", project=project)

    def imported(name="run", key=None, owner=credential.pk, capability=agent):
        return make_span(
            project,
            name=name,
            capability=capability,
            attributes={CONNECTOR_CAPABILITY_KEY_ATTR: key} if key else {},
            resource_attrs={CONNECTOR_CREDENTIAL_ID_ATTR: str(owner)},
        )

    spans = {
        "assigned": imported(key="bot"),
        "unassigned": imported(key="gone"),
        "without a key": imported(),
        # Sync falls back to a name match, so a remap keeps it.
        "named": imported(name="Agent", key="unmapped"),
        "of another connector": imported(key="bot", owner=uuid.uuid4()),
    }
    store_spans(project, *spans.values())
    credential.capability_mapping = {"assignments": {"bot": str(other.pk)}}

    assert relabel_connector_capabilities(credential) == 3
    assert relabel_connector_capabilities(credential) == 0
    traces = otel_collector.fetch_traces(project.pk, [span.trace_id for span in spans.values()])
    assert {name: traces[span.trace_id][0].capability for name, span in spans.items()} == {
        "assigned": other,
        "unassigned": None,
        "without a key": None,
        "named": agent,
        "of another connector": agent,
    }


@pytest.mark.usefixtures("trace_collector")
@pytest.mark.covers("tenancy")
def test_a_new_mapping_names_the_capabilities_of_the_project_that_holds_the_spans():
    user = make_user()
    own, target = make_project(member=user), make_project(member=user)
    for project in (own, target):
        make_capability(project, "Bot", slug="bot")
    credential = make_connector("langsmith", project=own)
    ConnectorSyncConfig.objects.create(
        credential=credential, target_project=target, version=2, effective_from=timezone.now()
    )
    span = make_span(
        target,
        attributes={CONNECTOR_CAPABILITY_KEY_ATTR: "bot"},
        resource_attrs={CONNECTOR_CREDENTIAL_ID_ATTR: str(credential.pk)},
    )
    store_spans(target, span)
    credential.capability_mapping = {"assignments": {"bot": "bot"}}

    assert relabel_connector_capabilities(credential) == 1
    (stored,) = otel_collector.fetch_traces(target.pk, [span.trace_id])[span.trace_id]
    assert stored.capability == target.capabilities.get(slug="bot")


@pytest.mark.covers("capacity")
def test_capability_list_dataset_queries_stay_bounded_as_the_page_grows():
    project = make_project()
    client = member_client(project)

    def add(index):
        capability = Capability.objects.create(
            project=project, name=f"Agent {index}", slug=f"agent-{index}"
        )
        dataset = Dataset.objects.create(project=project, capability=capability, name="Evaluation")
        Cell.objects.create(
            dataset=dataset,
            position=0,
            title="Ready",
            state="ok",
            rows=7,
            intent_report={"eval": {"has_reference": True}},
        )

    add(0)
    with CaptureQueriesContext(connection) as small:
        response = client.get("/api/capabilities/", {"project": str(project.pk)})
        assert response.status_code == 200, response.data
    for index in range(1, 12):
        add(index)
    with CaptureQueriesContext(connection) as large:
        response = client.get("/api/capabilities/", {"project": str(project.pk)})
        assert response.status_code == 200, response.data
    assert len(large) <= len(small)
    assert len(response.data["results"]) == 12
    assert all(
        row["dataset_size"] == 7 and row["dataset_has_expected_output"]
        for row in response.data["results"]
    )
