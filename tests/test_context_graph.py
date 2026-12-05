import threading
import tracemalloc
import uuid
from datetime import timedelta

import pytest
from django.db import connections, transaction
from django.utils import timezone
from factories import make_project, make_user
from mcp_fixtures import call_tool
from rest_framework.test import APIClient

from overbae.core.errors import InputValidationError
from overbae.models import (
    APIToken,
    Capability,
    Cell,
    ContextEdge,
    ContextGraph,
    ContextNode,
    DataPartitionMember,
    DataPartitionPlan,
    Dataset,
    DeployedModel,
    EvalRun,
    FinetuningJob,
    NativeEvaluationPlan,
    Project,
    ProjectMembership,
    Prompt,
    Span,
    TrainingCampaign,
    User,
)
from overbae.services import context_graph, context_query
from overbae.services.datasets import land
from overbae.services.mcp.context import MCPContext
from overbae.services.research_contract import Explore

pytestmark = [pytest.mark.django_db, pytest.mark.covers("lineage")]


def research_campaign(request_key="campaign", name="Classify the cases", project=None, user=None):
    """A training campaign over a train and a development cell."""
    if project is None:
        user = make_user()
        project = make_project(member=user)
    cells = {}
    for role in ("train", "development"):
        dataset = Dataset.objects.create(project=project, name=f"Cases {role}", intent="train")
        land.land_rows(dataset, [{"input": f"case {i}", "output": "yes"} for i in range(4)])
        dataset.refresh_from_db()
        cells[role] = dataset.active_cell
    campaign = TrainingCampaign.objects.create(
        project=project,
        created_by=user,
        request_key=request_key,
        fingerprint=uuid.uuid5(project.pk, request_key).hex * 2,
        arguments={
            "name": name,
            "dataset": str(cells["train"].dataset_id),
            "cell": str(cells["train"].pk),
            "validation_cell": str(cells["development"].pk),
        },
        max_trials=1,
    )
    return campaign, {
        "train_cell": str(cells["train"].pk),
        "development_cell": str(cells["development"].pk),
    }


def test_campaign_inputs_are_discoverable_before_indexing_and_after_rebinding():
    campaign, values = research_campaign()
    reference = f"training_campaign:{campaign.pk}"
    train = f"cell:{values['train_cell']}"
    development = f"cell:{values['development_cell']}"
    assert not ContextNode.objects.filter(kind="training_campaign").exists()
    incoming = context_query.execute(
        campaign.project,
        Explore(
            operation="traverse", reference=train, direction="incoming", kind="training_campaign"
        ),
    )
    assert any(
        edge["source"] == reference and edge["target"] == train and edge["relationship"] == "train"
        for edge in incoming["edges"]
    )
    outgoing = context_query.execute(
        campaign.project,
        Explore(operation="traverse", reference=reference, direction="outgoing", kind="cell"),
    )
    assert {(edge["relationship"], edge["target"]) for edge in outgoing["edges"]} == {
        ("train", train),
        ("development", development),
    }
    node = ContextNode.objects.get(kind="training_campaign", object_id=str(campaign.pk))
    assert node.label == campaign.arguments["name"]
    assert node.facts["created_at"]
    catalogue = context_query.execute(campaign.project, Explore(operation="catalog"))
    route = next(
        route
        for route in catalogue["relationships"]
        if route["source_kind"] == "training_campaign" and route["relationship"] == "train"
    )
    discovered = context_query.execute(
        campaign.project,
        Explore(
            operation="traverse",
            reference=train,
            direction="incoming",
            kind=route["source_kind"],
            relationship=route["relationship"],
        ),
    )
    assert any(edge["source"] == reference for edge in discovered["edges"])
    campaign.arguments["cell"] = campaign.arguments["validation_cell"]
    campaign.save(update_fields=["arguments"])
    old = context_query.execute(
        campaign.project,
        Explore(
            operation="traverse", reference=train, direction="incoming", kind="training_campaign"
        ),
    )
    assert old["edges"] == []
    refreshed = context_query.execute(
        campaign.project,
        Explore(
            operation="traverse",
            reference=development,
            direction="incoming",
            kind="training_campaign",
        ),
    )
    assert {edge["relationship"] for edge in refreshed["edges"]} == {"train", "development"}


def test_search_returns_sparse_matches_and_paginates_campaign_creation_order():
    campaign, _ = research_campaign()
    Dataset.objects.bulk_create(
        [
            Dataset(
                id=uuid.UUID(int=index + 1), project=campaign.project, name=f"Unrelated {index}"
            )
            for index in range(30)
        ]
    )
    target = Dataset.objects.create(project=campaign.project, name="Distinctive Straße source")
    result = context_query.execute(
        campaign.project, Explore(operation="search", kind="dataset", query="Distinctive", limit=1)
    )
    assert [item["reference"] for item in result["nodes"]] == [f"dataset:{target.pk}"]
    assert result["next_cursor"] is None
    folded = context_query.execute(
        campaign.project, Explore(operation="search", kind="dataset", query="STRASSE", limit=1)
    )
    assert [item["reference"] for item in folded["nodes"]] == [f"dataset:{target.pk}"]
    newer, _ = research_campaign(
        "newer", "Newer investigation", project=campaign.project, user=campaign.created_by
    )
    instant = timezone.now().replace(microsecond=0)
    campaign.created_at = instant
    campaign.save(update_fields=["created_at"])
    newer.created_at = instant + timedelta(microseconds=1)
    newer.save(update_fields=["created_at"])
    query = Explore(operation="search", kind="training_campaign", order="newest", limit=1)
    first = context_query.execute(campaign.project, query)
    assert [item["reference"] for item in first["nodes"]] == [f"training_campaign:{newer.pk}"]
    assert first["nodes"][0]["created_at"]
    second = context_query.execute(
        campaign.project, query.model_copy(update={"cursor": first["next_cursor"]})
    )
    assert [item["reference"] for item in second["nodes"]] == [f"training_campaign:{campaign.pk}"]
    assert second["next_cursor"] is None
    with pytest.raises(InputValidationError, match="cursor"):
        context_query.execute(
            campaign.project,
            query.model_copy(update={"order": "identity", "cursor": first["next_cursor"]}),
        )


def test_shared_context_details_are_not_duplicated_for_every_relationship():
    project = Project.objects.create(name="Shared context", slug="shared-context")
    capability = Capability.objects.create(
        project=project, name="Shared", slug="shared", description="x" * 1_000_000
    )
    for index in range(32):
        Prompt.objects.create(capability=capability, system_prompt=str(index))
    tracemalloc.start()
    try:
        snapshot = context_graph.capture(
            project,
            roots=[f"capability:{capability.pk}"],
            purpose="training",
            request_key="shared",
            depth=1,
        )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    kinds = [node["reference"].partition(":")[0] for node in snapshot.manifest["nodes"]]
    assert kinds.count("prompt") == 32
    assert peak < 16_000_000


def lineage():
    project = Project.objects.create(name="Training context", slug="training-context")
    capability = Capability.objects.create(project=project, name="Routing", slug="routing")
    prompt = Prompt.objects.create(capability=capability, system_prompt="Choose the next action")
    dataset = Dataset.objects.create(project=project, capability=capability, name="Decisions")
    cell = Cell.objects.create(
        dataset=dataset, position=0, title="Source", state="ok", fingerprint="a" * 64
    )
    job = FinetuningJob.objects.create(
        project=project,
        capability=capability,
        dataset=dataset,
        cell=cell,
        base_model="fixture-model",
        status="succeeded",
    )
    deployment = DeployedModel.objects.create(
        project=project, finetuning_job=job, model_id="fixture-trained"
    )
    return project, capability, prompt, cell, job, deployment


def test_graph_connects_upstream_contract_to_exact_data_run_and_downstream_model():
    project, capability, prompt, cell, job, deployment = lineage()
    summary = context_graph.refresh(project)
    assert summary["coverage"]["training_run"] == 1
    root = f"training_run:{job.pk}"
    snapshot = context_graph.capture(
        project, roots=[root], purpose="training", request_key="setup", depth=2
    )
    refs = {node["reference"] for node in snapshot.manifest["nodes"]}
    assert {
        f"capability:{capability.pk}",
        f"prompt:{prompt.pk}",
        f"cell:{cell.pk}",
        f"deployment:{deployment.pk}",
    } <= refs
    assert {
        "source": root,
        "target": f"cell:{cell.pk}",
        "relationship": "cell",
        "evidence": "declared",
    } in snapshot.manifest["edges"]
    assert context_graph.fingerprint(snapshot.manifest) == snapshot.fingerprint


def test_refresh_updates_projection_without_rewriting_a_retained_context_snapshot():
    project, capability, prompt, cell, job, deployment = lineage()
    context_graph.refresh(project)
    first = context_graph.capture(
        project, roots=[f"prompt:{prompt.pk}"], purpose="training", request_key="first"
    )
    original = first.manifest
    Prompt.objects.filter(pk=prompt.pk).update(system_prompt="Use the revised tool schema")
    context_graph.refresh(project)
    second = context_graph.capture(
        project, roots=[f"prompt:{prompt.pk}"], purpose="training", request_key="second"
    )
    first.refresh_from_db()
    assert first.manifest == original
    assert second.fingerprint != first.fingerprint
    assert (
        context_graph.capture(
            project, roots=[f"prompt:{prompt.pk}"], purpose="training", request_key="first"
        ).pk
        == first.pk
    )
    with pytest.raises(InputValidationError):
        context_graph.capture(
            project, roots=[f"cell:{cell.pk}"], purpose="training", request_key="first"
        )
    assert ContextNode.objects.filter(project=project, kind="prompt").count() == 1


@pytest.mark.covers("tenancy")
def test_cross_project_references_are_neither_traversed_nor_snapshotted():
    project, capability, prompt, cell, job, deployment = lineage()
    other = Project.objects.create(name="Other", slug="other")
    foreign = Capability.objects.create(project=other, name="Private", slug="private")
    Dataset.objects.filter(pk=cell.dataset_id).update(capability=foreign)
    context_graph.refresh(other)
    context_graph.refresh(project)
    graph = context_graph.inspect(project)
    assert f"capability:{foreign.pk}" not in {node["reference"] for node in graph["nodes"]}
    assert not ContextEdge.objects.filter(project=project, target__project=other).exists()
    with pytest.raises(InputValidationError):
        context_graph.capture(
            project, roots=[f"capability:{foreign.pk}"], purpose="training", request_key="foreign"
        )


@pytest.mark.covers("privacy")
def test_training_view_keeps_evaluation_results_out_and_does_not_index_span_payloads():
    project, capability, prompt, cell, job, deployment = lineage()
    run = EvalRun.objects.create(
        project=project,
        dataset=cell.dataset,
        cell=cell,
        name="Final",
        summary={"sealed_label": "private-label", "score": 0.9},
    )
    Span.objects.create(
        project=project,
        capability=capability,
        span_id="0123456789abcdef",
        trace_id="a" * 32,
        attributes={"authorization": "private-token", "input": "private-label"},
    )
    context_graph.refresh(project)
    graph = context_graph.inspect(project, purpose="training")
    text = context_graph.canonical(graph)
    assert "private-label" not in text and "private-token" not in text
    inspected = context_graph.inspect(
        project, roots=[f"evaluation_run:{run.pk}"], purpose="inspection"
    )
    assert "private-label" in context_graph.canonical(inspected)


def test_deleted_sources_disappear_from_the_index_but_remain_in_historical_snapshots():
    project, capability, prompt, cell, job, deployment = lineage()
    context_graph.refresh(project)
    snapshot = context_graph.capture(
        project, roots=[f"prompt:{prompt.pk}"], purpose="workshop", request_key="retained"
    )
    prompt.delete()
    context_graph.refresh(project)
    assert not ContextNode.objects.filter(project=project, kind="prompt").exists()
    assert any(
        node["facts"].get("system_prompt") == "Choose the next action"
        for node in snapshot.manifest["nodes"]
    )


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("binding", ["partition", "native_evaluation"])
def test_final_statistics_are_hidden_and_exposure_changes_invalidate_old_context(binding):
    project, _, _, cell, _, _ = lineage()
    Cell.objects.filter(pk=cell.pk).update(stats={"secret_final_label": 4})
    context_graph.refresh(project)
    before = context_graph.capture(
        project, roots=[f"cell:{cell.pk}"], purpose="training", request_key="before-final"
    )
    if binding == "partition":
        plan = DataPartitionPlan.objects.create(
            project=project, source_cell=cell, request_key="partition"
        )
        DataPartitionMember.objects.create(plan=plan, role="final", cell=cell)
    else:
        NativeEvaluationPlan.objects.create(project=project, final_cell=cell)
    context_graph.refresh(project)
    graph = context_graph.inspect(project, kind="cell", purpose="training")
    assert "secret_final_label" not in context_graph.canonical(graph)
    assert {"reference": f"cell:{cell.pk}", "state": "changed"} in context_graph.changes(before)


@pytest.mark.covers("mcp-surface")
def test_context_mcp_and_rest_share_records_and_enforce_project_access():
    project, _, _, cell, _, _ = lineage()
    user = User.objects.create_user(email="context-reader@example.test")
    ProjectMembership.objects.create(project=project, user=user)
    context = MCPContext(
        user=user,
        project=project,
        token=APIToken(scope={"scope": "project", "permission": ["read", "write"]}),
    )
    refreshed = call_tool("refresh_context_graph", {}, context)
    assert not refreshed.isError, refreshed
    captured = call_tool(
        "capture_context",
        {"roots": [f"cell:{cell.pk}"], "purpose": "training", "request_key": "mcp-capture"},
        context,
    )
    assert not captured.isError, captured
    client = APIClient()
    snapshot_url = f"/api/context-snapshots/{captured.structuredContent['id']}/"
    assert client.get(f"/api/context-graphs/{project.pk}/").status_code in (401, 403)
    assert client.get(snapshot_url).status_code in (401, 403)
    client.force_authenticate(user=user)
    snapshot = client.get(snapshot_url)
    assert snapshot.status_code == 200, snapshot.data
    assert snapshot.data["fingerprint"] == captured.structuredContent["fingerprint"]
    foreign = Project.objects.create(name="Foreign", slug="foreign-context")
    assert client.get(f"/api/context-graphs/{foreign.pk}/").status_code == 404
    readonly = MCPContext(
        user=user,
        project=project,
        token=APIToken(scope={"scope": "project", "permission": ["read"]}),
    )
    assert call_tool("refresh_context_graph", {}, readonly).isError


def test_operational_refresh_preserves_trace_links_and_agent_snapshots_exclude_raw_trace_fanout():
    project, capability, prompt, cell, job, _ = lineage()
    span = Span.objects.create(
        project=project,
        capability=capability,
        span_id="0123456789abcdef",
        trace_id="a" * 32,
        name="Observed call",
    )
    context_graph.refresh(project)
    previous = context_graph.inspect(project, roots=[f"span:{span.pk}"])
    capability.description = "Updated contract"
    capability.save(update_fields=["description"])
    context_graph.refresh_operational(project)
    current = context_graph.inspect(project, roots=[f"span:{span.pk}"])
    assert current["edges"] == previous["edges"]
    snapshot = context_graph.capture(
        project, roots=[f"training_run:{job.pk}"], purpose="training", request_key="bounded"
    )
    assert not any(node["reference"].startswith("span:") for node in snapshot.manifest["nodes"])
    assert snapshot.manifest["project_coverage"]["span"] == 1
    assert any(
        node["facts"].get("description") == "Updated contract"
        for node in snapshot.manifest["nodes"]
    )


def test_a_query_brings_what_it_reads_up_to_date():
    project, capability, *_ = lineage()
    context_graph.refresh(project)
    span = Span.objects.create(
        project=project,
        capability=capability,
        span_id="fedcba9876543210",
        trace_id="b" * 32,
        name="Observed after the last refresh",
    )
    capability.description = "Updated contract"
    capability.save(update_fields=["description"])
    nodes = ContextNode.objects.filter(project=project)
    context_query.execute(
        project, Explore(operation="read", reference=f"capability:{capability.pk}")
    )
    assert nodes.get(kind="capability").facts["description"] == "Updated contract"
    context_query.execute(project, Explore(operation="read", reference=f"span:{span.pk}"))
    assert nodes.filter(kind="span", object_id=str(span.pk)).exists()


def view(snapshot):
    return (
        sorted(
            (node["reference"], node["fingerprint"], node["exposure"])
            for node in snapshot.manifest["nodes"]
        ),
        snapshot.manifest["edges"],
    )


def test_a_targeted_observation_captures_what_a_full_refresh_would():
    project, capability, prompt, cell, _, deployment = lineage()
    context_graph.refresh(project)
    Prompt.objects.filter(pk=prompt.pk).update(system_prompt="Use the revised tool schema")
    version = Cell.objects.create(
        dataset=cell.dataset, position=1, title="Prepared", state="ok", fingerprint="b" * 64
    )
    later = FinetuningJob.objects.create(
        project=project,
        capability=capability,
        dataset=cell.dataset,
        cell=version,
        base_model="fixture-model",
        status="succeeded",
    )
    DeployedModel.objects.filter(pk=deployment.pk).delete()
    roots = [f"capability:{capability.pk}"]
    context_graph.observe(project, roots=roots)
    targeted = context_graph.capture(
        project, roots=roots, purpose="training", request_key="targeted"
    )
    context_graph.refresh(project)
    full = context_graph.capture(project, roots=roots, purpose="training", request_key="full")
    assert view(targeted) == view(full)
    references = {reference for reference, _, _ in view(targeted)[0]}
    assert {f"training_run:{later.pk}", f"cell:{version.pk}"} <= references
    assert f"deployment:{deployment.pk}" not in references


@pytest.mark.covers("privacy")
def test_a_targeted_observation_hides_a_cell_sealed_since_the_last_refresh():
    project, _, prompt, cell, _, _ = lineage()
    Cell.objects.filter(pk=cell.pk).update(stats={"secret_final_label": 4})
    context_graph.refresh(project)
    plan = DataPartitionPlan.objects.create(
        project=project, source_cell=cell, request_key="partition"
    )
    DataPartitionMember.objects.create(plan=plan, role="final", cell=cell)
    context_graph.observe(project, roots=[f"prompt:{prompt.pk}"], depth=0)
    graph = context_graph.inspect(project, kind="cell", purpose="training")
    assert "secret_final_label" not in context_graph.canonical(graph)


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("read", ["capture", "inspect"])
def test_a_training_read_shows_a_cell_sealed_since_the_last_refresh_as_final_data(read):
    project, _, _, cell, _, _ = lineage()
    context_graph.refresh(project)
    plan = DataPartitionPlan.objects.create(
        project=project, source_cell=cell, request_key="partition"
    )
    DataPartitionMember.objects.create(plan=plan, role="final", cell=cell)
    if read == "capture":
        seen = context_graph.capture(
            project, roots=[f"cell:{cell.pk}"], purpose="training", request_key="sealed"
        ).manifest
    else:
        seen = context_graph.inspect(project, kind="cell", purpose="training")
    exposures = {node["reference"]: node["exposure"] for node in seen["nodes"]}
    assert exposures[f"cell:{cell.pk}"] == "final_data"


def test_the_first_capture_in_a_project_reads_a_span_root():
    project, capability, *_ = lineage()
    span = Span.objects.create(
        project=project,
        capability=capability,
        span_id="0123456789abcdef",
        trace_id="c" * 32,
        name="Before any graph",
    )
    snapshot = context_graph.capture(
        project, roots=[f"span:{span.pk}"], purpose="inspection", request_key="first", depth=0
    )
    assert [node["reference"] for node in snapshot.manifest["nodes"]] == [f"span:{span.pk}"]


def test_a_targeted_observation_leaves_unrelated_records_as_they_were():
    project, _, prompt, _, _, _ = lineage()
    unrelated = Dataset.objects.create(project=project, name="Unrelated")
    context_graph.refresh(project)
    before = ContextNode.objects.get(project=project, kind="dataset", object_id=unrelated.pk)
    context_graph.observe(project, roots=[f"prompt:{prompt.pk}"])
    after = ContextNode.objects.get(project=project, kind="dataset", object_id=unrelated.pk)
    assert after.generation == before.generation


@pytest.mark.django_db(transaction=True)
@pytest.mark.covers("work-once")
def test_a_refresh_does_not_wait_for_work_that_holds_the_project():
    project = Project.objects.create(name="Lock order", slug="lock-order")
    context_graph.refresh(project)
    Dataset.objects.create(project=project, name="New since the refresh")
    finished = threading.Event()

    def refresher():
        try:
            context_graph.refresh(project)
        finally:
            finished.set()
            connections.close_all()

    with transaction.atomic():
        # Home Send and every other work-starting operation: the project, then the graph.
        Project.objects.lock(project.pk)
        thread = threading.Thread(target=refresher)
        thread.start()
        thread.join(30)
        assert finished.is_set()
        ContextGraph.objects.select_for_update(nowait=True).get(project=project)
    assert ContextNode.objects.filter(project=project, kind="dataset").count() == 1
