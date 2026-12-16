import json
import threading
import tracemalloc
import uuid
from datetime import timedelta
from importlib import import_module

import pytest
from agent_fixtures import decision_response, select_operation
from django.apps import apps
from django.db import connection, connections, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from factories import make_project, make_user
from mcp_fixtures import call_tool, mcp_context
from rest_framework.test import APIClient

from overbae.core.errors import InputValidationError
from overbae.models import (
    AgentTask,
    APIToken,
    Capability,
    Cell,
    ConnectorCredential,
    ConnectorSyncRun,
    ContextEdge,
    ContextGraph,
    ContextInterpretation,
    ContextNode,
    DataPartitionMember,
    DataPartitionPlan,
    Dataset,
    DatasetPipelineRun,
    DeployedModel,
    EvalMatrix,
    EvalRun,
    EvalRunRow,
    EvalScore,
    EvalSet,
    FinetuningJob,
    ManagedAgent,
    ModelRef,
    NativeEvaluationPlan,
    Project,
    ProjectMembership,
    Prompt,
    Span,
    TrainingCampaign,
    TrainingExperiment,
    User,
)
from overbae.services import context_graph, context_query, graph_memory, otel_collector
from overbae.services.agents import findings, receipts, runtime, tasks
from overbae.services.datasets import land
from overbae.services.mcp.context import MCPContext
from overbae.services.platform_operations import OPERATIONS, execute, resources
from overbae.services.platform_operations.contracts import Caller
from overbae.services.research_contract import Explore

pytestmark = [pytest.mark.django_db, pytest.mark.covers("lineage")]


def research_campaign(request_key="campaign", name="Classify the cases", project=None, user=None):
    """A training campaign over a train and a development cell."""
    if project is None:
        user = make_user()
        project = make_project(member=user)
    cells = {}
    for role in ("train", "development"):
        dataset = Dataset.objects.create(
            project=project,
            name=f"Cases {role}",
        )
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
    Cell.objects.filter(pk=cell.pk).update(stats={"heldout_statistic": 4})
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
    assert "heldout_statistic" not in context_graph.canonical(graph)
    assert {"reference": f"cell:{cell.pk}", "state": "changed"} in context_graph.changes(before)
    assert "heldout_statistic" in context_graph.canonical(before.manifest)
    assert "heldout_statistic" not in context_graph.canonical(context_graph.snapshot_view(before))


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
    page = call_tool("inspect_context_graph", {"roots": [f"cell:{cell.pk}"]}, context)
    assert not page.isError, page.structuredContent
    node = next(n for n in page.structuredContent["nodes"] if n["reference"] == f"cell:{cell.pk}")
    assert node["authority"] == "recorded" and node["source"]["id"] == str(cell.pk)
    native = call_tool(
        "read_project_operation",
        {"operation": "resolve_resource", "parameters": {"reference": node["reference"]}},
        context,
    ).structuredContent["result"]
    assert native["nodes"][0]["authority"] == node["authority"]
    assert native["edges"] and native["edges"][0] in page.structuredContent["edges"]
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


@pytest.mark.parametrize("status", ["observed", "pending_readback", "unavailable", None])
def test_connector_measurements_agree_across_records_graph_and_snapshots(status):
    context = mcp_context(permission=["read", "write"])
    connector = ConnectorCredential.objects.create(
        project=context.project, name="Source", connector_type="langfuse"
    )
    run = ConnectorSyncRun.objects.create(
        credential=connector,
        mode="manual",
        status="running",
        traces_seen=0,
        spans_created=3,
        result={
            **({"counts_status": status} if status else {}),
            "publication": {"file": "private-staging-file", "request_key": "private-key"},
        },
    )
    reference = f"connector_sync:{run.pk}"

    def read(fields=()):
        response = call_tool(
            "read_project_operation",
            {
                "operation": "read_project_records",
                "parameters": {"reference": reference, "fields": list(fields)},
            },
            context,
        )
        assert not response.isError, response
        return response.structuredContent["result"]["records"][0]["facts"]

    def inspect():
        response = call_tool("inspect_context_graph", {"roots": [reference]}, context)
        assert not response.isError, response
        return next(
            row["facts"]
            for row in response.structuredContent["nodes"]
            if row["reference"] == reference
        )

    captured = context_graph.capture(
        context.project, roots=[reference], purpose="inspection", request_key="before-receipt"
    )
    snapshot_facts = next(
        row["facts"] for row in captured.manifest["nodes"] if row["reference"] == reference
    )
    for facts in (read(), inspect(), snapshot_facts):
        assert facts["counts_status"] == (status or "pending_readback")
        assert facts["traces_seen"] == (0 if status == "observed" else None)
        assert facts["spans_created"] == (3 if status == "observed" else None)
        assert not {"result", "publication", "file", "request_key"} & facts.keys()
        assert "private-staging-file" not in json.dumps(facts)
    assert read(["spans_created", "counts_status"]) == {
        "spans_created": 3 if status == "observed" else None,
        "counts_status": status or "pending_readback",
    }
    original = captured.manifest
    run.result["counts_status"] = "observed"
    run.save(update_fields=["result"])
    for facts in (read(), inspect()):
        assert facts["counts_status"] == "observed" and facts["spans_created"] == 3
    captured.refresh_from_db()
    assert captured.manifest == original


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


def test_memory_evidence_reads_current_sources_without_projecting_the_graph():
    project, _, prompt, cell, _, deployment = lineage()
    context_graph.refresh(project)
    Prompt.objects.filter(pk=prompt.pk).update(system_prompt="Use the revised tool schema")
    DeployedModel.objects.filter(pk=deployment.pk).delete()
    refs = [f"prompt:{prompt.pk}", f"cell:{cell.pk}", f"deployment:{deployment.pk}"]
    with CaptureQueriesContext(connection) as queries:
        observed = graph_memory.observed_nodes(project, refs)
    assert not [
        query["sql"]
        for query in queries
        if query["sql"].lstrip().split(" ", 1)[0] in {"INSERT", "UPDATE", "DELETE"}
    ]
    assert f"deployment:{deployment.pk}" not in observed
    assert observed[f"prompt:{prompt.pk}"].facts["system_prompt"] == "Use the revised tool schema"
    context_graph.refresh(project)
    for ref, node in observed.items():
        kind, _, identity = ref.partition(":")
        indexed = ContextNode.objects.get(project=project, kind=kind, object_id=identity)
        assert (node.facts, node.fingerprint, node.exposure) == (
            indexed.facts,
            indexed.fingerprint,
            indexed.exposure,
        )


@pytest.mark.covers("privacy")
def test_a_targeted_observation_hides_a_cell_sealed_since_the_last_refresh():
    project, _, prompt, cell, _, _ = lineage()
    Cell.objects.filter(pk=cell.pk).update(stats={"heldout_statistic": 4})
    context_graph.refresh(project)
    plan = DataPartitionPlan.objects.create(
        project=project, source_cell=cell, request_key="partition"
    )
    DataPartitionMember.objects.create(plan=plan, role="final", cell=cell)
    context_graph.observe(project, roots=[f"prompt:{prompt.pk}"], depth=0)
    graph = context_graph.inspect(project, kind="cell", purpose="training")
    assert "heldout_statistic" not in context_graph.canonical(graph)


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


def test_retired_records_do_not_break_or_extend_current_graph_reads():
    campaign, _ = research_campaign()
    project = campaign.project
    ref = f"training_campaign:{campaign.pk}"
    context_graph.observe(project, roots=[ref], depth=0)
    current = ContextNode.objects.get(
        project=project, kind="training_campaign", object_id=campaign.pk
    )
    retired = ContextNode.objects.create(
        project=project,
        kind="retired_source",
        object_id="old",
        label="obsolete",
        fingerprint="a" * 64,
        observed_at=timezone.now(),
        generation=1,
    )
    ContextEdge.objects.create(
        project=project, source=retired, target=current, relationship="origin", generation=1
    )
    for page in (
        context_graph.inspect(project, roots=[ref]),
        context_query.execute(
            project, Explore(operation="traverse", reference=ref, direction="incoming")
        ),
        context_graph.capture(
            project, roots=[ref], purpose="inspection", request_key="registered-graph", depth=1
        ).manifest,
    ):
        assert all(
            "retired_source:old" not in (edge["source"], edge["target"]) for edge in page["edges"]
        )
        assert all(node["reference"] != "retired_source:old" for node in page["nodes"])
    assert ContextNode.objects.filter(pk=retired.pk).exists()


@pytest.fixture
def source_journal():
    # The regular suite creates tables without migrations. Install the real database triggers.
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regprocedure('graph_change_dataset()')")
        installed = cursor.fetchone()[0]
    if not installed:
        with connection.schema_editor() as editor:
            import_module("overbae.migrations.0120_platform_source_history").install(apps, editor)
            import_module("overbae.migrations.0124_graph_definition_changes").install(apps, editor)


def test_agent_free_platform_graph_remembers_committed_changes_and_citations(source_journal):

    user = make_user()
    project = make_project(member=user)
    context = MCPContext(
        user=user,
        project=project,
        token=APIToken(scope={"scope": "project", "permission": ["read", "write"]}),
    )
    dataset = Dataset.objects.create(project=project, name="Empty source")
    ref = f"dataset:{dataset.pk}"

    def read(view):
        result = call_tool(
            "read_project_operation",
            {"operation": "inspect_graph_memory", "parameters": {"reference": ref, "view": view}},
            context,
        )
        assert not result.isError, result
        return result.structuredContent["result"]["entries"]

    def publish():
        return call_tool(
            "publish_graph_interpretation",
            {
                "subject": ref,
                "claim": "This source is empty",
                "request_key": "empty",
                "evidence": [{"reference": ref, "fingerprint": node["fingerprint"]}],
            },
            context,
        )

    graph_memory.project_pending()
    assert ContextNode.objects.filter(
        project=project, kind="dataset", object_id=str(dataset.pk)
    ).exists()
    node = call_tool("inspect_context_graph", {"roots": [ref]}, context).structuredContent["nodes"][
        0
    ]
    saved = publish()
    assert not saved.isError, saved
    assert read("interpretations")[0]["status"] == "current"
    pin = context_graph.capture(
        project, roots=[ref], purpose="inspection", request_key="pin", depth=0
    )
    pinned = call_tool(
        "publish_graph_interpretation",
        {
            "subject": ref,
            "claim": "Initially empty",
            "request_key": "pinned",
            "evidence": [
                {"reference": ref, "fingerprint": node["fingerprint"], "snapshot": str(pin.pk)}
            ],
        },
        context,
    )
    assert not pinned.isError
    Dataset.objects.filter(pk=dataset.pk).update(name="Renamed")
    Dataset.objects.filter(pk=dataset.pk).update(name="Empty source")
    Dataset.objects.filter(pk=dataset.pk).update(name="Empty source")
    with pytest.raises(RuntimeError), transaction.atomic():
        Dataset.objects.filter(pk=dataset.pk).update(name="Rolled back")
        raise RuntimeError
    history = read("history")
    assert [row["operation"] for row in history] == ["created", "updated", "updated"]
    assert (
        history[0]["revision"] == history[2]["revision"]
        and history[1]["revision"] != history[2]["revision"]
    )
    assert [r["status"] for r in read("interpretations")] == ["needs_review", "current"]
    assert (
        history[1]["before"]["name"] == "Empty source" and history[1]["after"]["name"] == "Renamed"
    )
    assert publish().structuredContent == saved.structuredContent
    dataset.delete()
    assert read("interpretations") == [] and read("history")[-1]["operation"] == "deleted"
    assert not AgentTask.objects.filter(project=project).exists()


def test_evaluation_case_score_lineage_separates_participants_zero_and_absence():
    project, _, _, cell, _, _ = lineage()
    model = ModelRef.objects.create(project=project, label="Candidate", model_id="candidate")
    group = uuid.uuid4()
    rows = []
    for index, value in enumerate([0.0, None, "missing"]):
        run = EvalRun.objects.create(
            project=project,
            cell=cell,
            group=group,
            model_ref=model if index == 0 else None,
            name=f"participant-{index}",
        )
        case = EvalRunRow.objects.create(run=run, row_index=0)
        score = (
            None
            if value == "missing"
            else EvalScore.objects.create(
                project=project,
                run=run,
                source_type="dataset_row",
                source_id=f"{cell.pk}:0",
                score=value,
            )
        )
        rows.append((case, score))

    def related(reference, kind):
        return context_query.execute(
            project, Explore(operation="traverse", reference=reference, kind=kind)
        )["edges"]

    for case, score in rows:
        source = f"evaluation_case:{case.pk}"
        edges = related(source, "evaluation_score")
        if score is None:
            assert not edges
        else:
            target = f"evaluation_score:{score.pk}"
            assert [(e["source"], e["target"]) for e in edges] == [(source, target)]
            assert related(target, "evaluation_case") == edges
    assert len(related(f"cell:{cell.pk}", "evaluation_run")) == 3
    assert len(related(f"model:{model.pk}", "evaluation_run")) == 1


def test_aliases_and_edge_pages_resolve_each_preparation_once():
    project, _, _, cell, _, _ = lineage()
    run = DatasetPipelineRun.objects.create(dataset=cell.dataset, source=cell, request_key="graph")
    for root in [f"pipeline_run:{run.pk}", f"transformation_run:{run.pk}"]:
        result = context_graph.inspect(project, roots=[root], limit=1)
        assert result["nodes"][0]["reference"] == f"transformation_run:{run.pk}"
        later = context_graph.inspect(project, roots=[root], offset=1, limit=1)
        assert later["edges"] and later["nodes"][0]["reference"] in {
            endpoint for edge in later["edges"] for endpoint in (edge["source"], edge["target"])
        }
    first = context_graph.capture(
        project,
        roots=[f"pipeline_run:{run.pk}"],
        request_key="alias",
        purpose="inspection",
        depth=0,
    )
    replay = context_graph.capture(
        project,
        roots=[f"transformation_run:{run.pk}"],
        request_key="alias",
        purpose="inspection",
        depth=0,
    )
    assert first.pk == replay.pk and first.fingerprint == replay.fingerprint
    page = context_graph.inspect(project, kind="pipeline_run")
    assert page["total"] == 1 and page["nodes"][0]["source"]["model"] == "DatasetPipelineRun"
    assert (
        context_graph.inspect(project, kind="agent")["nodes"][0]["reference"]
        == f"project:{project.pk}"
    )


def test_collector_graph_resolves_recorded_model_and_signal_without_django_span(trace_collector):
    user = make_user()
    project = make_project(member=user)
    now = int(timezone.now().timestamp() * 1_000_000_000)
    tid, sid = uuid.uuid4().hex, uuid.uuid4().hex[:16]
    otel_collector.ingest_spans(
        project.pk,
        [
            {
                "trace_id": tid,
                "span_id": sid,
                "name": "Model call",
                "service_name": "qualify",
                "start_time_ns": now,
                "end_time_ns": now + 1000,
                "attributes": {
                    "gen_ai.request.model": "alias",
                    "gen_ai.response.model": "served-release",
                },
            }
        ],
    )
    otel_collector.import_demo_state(
        project.pk,
        [],
        [
            {
                "id": "graph-event",
                "traceId": tid,
                "signalType": "tool_error",
                "dedupeKey": "graph-event",
                "occurredAtMs": now // 1000000,
            }
        ],
    )
    caller = Caller(project=project, as_of=timezone.now())

    def edges(reference, **kwargs):
        result = execute("traverse_platform_graph", caller, {"reference": reference, **kwargs})
        return {(e["relationship"], e["target"]) for e in result["edges"]}

    observed = f"observed_span:{tid}/{sid}"
    assert ("contains", observed) in edges(f"trace:{tid}", kind="observed_span")
    assert {
        ("requested_model", "observed_model:alias"),
        ("served_model", "observed_model:served-release"),
    } <= edges(observed, direction="outgoing")
    assert ("concerns", f"trace:{tid}") in edges("signal_event:graph-event")
    assert ("requested_model", "observed_model:alias") in edges(
        "observed_model:alias", direction="incoming"
    )
    assert ("served_model", "observed_model:served-release") in edges(
        "observed_model:served-release", direction="incoming"
    )
    run = EvalRun.objects.create(project=project, name="Recorded participant")
    case = EvalRunRow.objects.create(run=run, row_index=0, source_trace_id=tid)
    assert ("derived_from", f"trace:{tid}") in edges(f"evaluation_case:{case.pk}", kind="trace")
    assert ("derived_from", f"trace:{tid}") in edges(f"trace:{tid}", kind="evaluation_case")
    cursor = None
    found = set()
    while True:
        page = execute(
            "traverse_platform_graph",
            caller,
            {"reference": f"evaluation_case:{case.pk}", "limit": 1, "cursor": cursor},
        )
        found.update(e["relationship"] for e in page["edges"])
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert {"run", "derived_from"} <= found
    assert not Span.objects.filter(project=project).exists()


@pytest.mark.parametrize("pinned", [False, True])
def test_specialist_publishes_cited_memory_and_reopened_receipt_honors_the_seal(fake_llm, pinned):
    ctx = mcp_context(["read", "write"])
    dataset = Dataset.objects.create(project=ctx.project, name="Observations")
    cell = Cell.objects.create(dataset=dataset, state="ok", position=0, fingerprint="a" * 64)
    ref = f"cell:{cell.pk}"
    node = context_graph.inspect(ctx.project, roots=[ref], limit=1)["nodes"][0]
    citation = {"reference": ref, "fingerprint": node["fingerprint"]}
    if pinned:
        snapshot = context_graph.capture(
            ctx.project, roots=[ref], purpose="inspection", request_key="pinned-claim", depth=0
        )
        citation["snapshot"] = str(snapshot.pk)
    bot = ManagedAgent.objects.create(
        project=ctx.project,
        created_by=ctx.user,
        name="Trace reader",
        goal="Remember evidence",
        request_key="qualification",
        fingerprint="a" * 64,
    )
    task = tasks.submit(
        bot, ctx.user, text="Save the observation on this dataset version", request_key="save"
    )

    def decide(operation, parameters):
        select_operation(fake_llm, task, operation)
        fake_llm.on(
            lambda req: req.schema_name == "AgentDecision",
            json.dumps(decision_response(**{"operation": operation, "parameters": parameters})),
        )
        runtime.advance(task.pk)
        return task.runs.order_by("-step").first().action

    action = decide(
        "publish_graph_interpretation",
        {
            "subject": ref,
            "claim": "Observed version",
            "evidence": [citation],
        },
    )
    assert action.result.get("state") == "completed", action.result
    read = decide("inspect_graph_memory", {"reference": ref, "view": "interpretations"})
    assert read.result["entries"][0]["source_action"] == str(action.pk)
    assert receipts.display(read, task)["entries"][0]["claim"] == "Observed version"
    other = decide(
        "publish_graph_interpretation",
        {
            "subject": ref,
            "claim": "Another interpretation of the same version",
            "limitations": "Independent observation",
            "evidence": [{"reference": ref, "fingerprint": node["fingerprint"]}],
        },
    )
    output = f"graph_interpretation:{action.result['interpretation']}"
    other_output = f"graph_interpretation:{other.result['interpretation']}"
    task.grant["families"] = ["read"]
    task.grant["operations"] = ["inspect_receipt", "inspect_graph_memory", "read_project_records"]
    task.save(update_fields=["grant"])
    inspected = decide("inspect_receipt", {"action": str(action.pk), "output_reference": output})
    assert inspected.result["page"]["claim"] == "Observed version", inspected.result
    assert inspected.result["page"]["subject"] == ref
    assert resources.inspection_stamps(inspected, inspected.result) == {
        output: inspected.result["inspection"]["fingerprint"]
    }
    partial = {**inspected.result, "page": {"reference": output}}
    assert resources.inspection_stamps(inspected, partial) == {}
    caller = Caller(ctx.project, task.event.created_at, task=task)
    request = findings.OutputSelection(
        validator="artifact.retained.v1", references=[output], validity="revalidate"
    )
    with CaptureQueriesContext(connection) as queries:
        checked = OPERATIONS[action.operation].check_acceptance(caller, action, request)
        reopened = receipts.display(inspected, task)
    assert checked.status == "accepted", checked
    assert reopened["page"]["claim"] == "Observed version"
    assert not [
        q["sql"] for q in queries if q["sql"].split(" ", 1)[0] in {"INSERT", "UPDATE", "DELETE"}
    ]
    with pytest.raises(InputValidationError):
        execute(
            "inspect_receipt", caller, {"action": str(action.pk), "output_reference": other_output}
        )
    Cell.objects.filter(pk=cell.pk).update(title="Changed after the observation")
    assert (
        OPERATIONS[action.operation].check_acceptance(caller, action, request).status
        == "unavailable"
    )
    assert (
        OPERATIONS[action.operation]
        .check_acceptance(
            caller, action, request.model_copy(update={"validity": "pinned_snapshot"})
        )
        .status
        == "accepted"
    )
    assert receipts.display(inspected, task) == {"unavailable": True}
    plan = DataPartitionPlan.objects.create(
        project=ctx.project, source_cell=cell, request_key="seal"
    )
    DataPartitionMember.objects.create(plan=plan, role="final", cell=cell)
    assert receipts.display(read, task) == {"unavailable": True}
    with pytest.raises(InputValidationError):
        execute("inspect_receipt", caller, {"action": str(action.pk), "output_reference": output})


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("wrapped", [False, True])
def test_citing_another_publication_cannot_bypass_its_current_evidence_access(fake_llm, wrapped):
    ctx = mcp_context(["read", "write"])
    dataset = Dataset.objects.create(project=ctx.project, name="Private evidence")
    cell = Cell.objects.create(dataset=dataset, state="ok", position=0, fingerprint="a" * 64)
    subject = Dataset.objects.create(project=ctx.project, name="Public subject")
    bot = ManagedAgent.objects.create(
        project=ctx.project,
        created_by=ctx.user,
        name="Analyst",
        goal="Retain evidence",
        request_key="citation-privacy",
        fingerprint="a" * 64,
    )
    task = tasks.submit(bot, ctx.user, text="Retain cited observations", request_key="citations")

    def decide(operation, parameters):
        select_operation(fake_llm, task, operation)
        fake_llm.on(
            lambda req: req.schema_name == "AgentDecision",
            json.dumps(decision_response(**{"operation": operation, "parameters": parameters})),
        )
        runtime.advance(task.pk)
        action = task.runs.order_by("-step").first().action
        assert action.state == "succeeded", action.result
        return action

    def publish(subject_ref, citations):
        nodes = graph_memory.observed_nodes(ctx.project, citations)
        return decide(
            "publish_graph_interpretation",
            {
                "subject": subject_ref,
                "claim": "Retained observations",
                "evidence": [
                    {"reference": ref, "fingerprint": nodes[ref].fingerprint} for ref in citations
                ],
            },
        )

    source = publish(f"cell:{cell.pk}", [f"cell:{cell.pk}"])
    if wrapped:
        source = decide(
            "inspect_receipt",
            {
                "action": str(source.pk),
                "output_reference": f"graph_interpretation:{source.result['interpretation']}",
            },
        )
    target = publish(f"dataset:{subject.pk}", [f"dataset:{subject.pk}", f"action:{source.pk}"])
    caller = Caller(ctx.project, task.event.created_at, task=task)
    selection = {
        "action": str(target.pk),
        "output_reference": f"graph_interpretation:{target.result['interpretation']}",
    }
    assert execute("inspect_receipt", caller, selection)["page"]["claim"] == "Retained observations"
    partition = DataPartitionPlan.objects.create(
        project=ctx.project, source_cell=cell, request_key="seal-source"
    )
    DataPartitionMember.objects.create(plan=partition, role="final", cell=cell)
    with pytest.raises(InputValidationError):
        execute("inspect_receipt", caller, selection)
    assert (
        execute(
            "inspect_graph_memory",
            caller,
            {"reference": f"dataset:{subject.pk}", "view": "interpretations"},
        )["entries"]
        == []
    )


def test_schema_fields_and_pinned_evaluators_reopen_their_source_versions():
    project, _, _, cell, _, _ = lineage()
    cell.columns = [{"name": "input", "type": "string"}]
    cell.save(update_fields=["columns"])
    run = EvalRun.objects.create(
        project=project,
        cell=cell,
        name="Recorded score",
        matrix=[{"name": "accuracy", "type": "code", "source": "pinned definition"}],
    )
    caller = Caller(project, timezone.now())
    for parent, member, description in [
        (f"cell:{cell.pk}", "schema_field", "input"),
        (f"evaluation_run:{run.pk}", "evaluator_revision", "accuracy"),
    ]:
        forward = execute("traverse_platform_graph", caller, {"reference": parent, "kind": member})[
            "edges"
        ]
        assert len(forward) == 1 and forward[0]["name"] == description
        inverse = execute(
            "traverse_platform_graph",
            caller,
            {"reference": forward[0]["target"], "direction": "incoming"},
        )["edges"]
        assert inverse == forward
        details = execute("resolve_resource", caller, {"reference": forward[0]["target"]})
        assert details["nodes"][0]["fingerprint"] == forward[0]["fingerprint"]
        if member == "evaluator_revision":
            assert details["nodes"][0]["definition"]["source"] == "pinned definition"
            restricted = Caller(
                project,
                timezone.now(),
                task=AgentTask(
                    project=project,
                    grant={"families": ["read"], "operations": ["resolve_resource"]},
                ),
            )
            metadata = execute("resolve_resource", restricted, {"reference": forward[0]["target"]})
            assert metadata["nodes"][0]["fingerprint"] == forward[0]["fingerprint"]
            assert "definition" not in metadata["nodes"][0]
        with pytest.raises(InputValidationError):
            execute(
                "resolve_resource",
                Caller(make_project(), timezone.now()),
                {"reference": forward[0]["target"]},
            )
    EvalRun.objects.filter(pk=run.pk).update(matrix=[])
    with pytest.raises(InputValidationError):
        execute("resolve_resource", caller, {"reference": forward[0]["target"]})
    assert (
        execute("traverse_platform_graph", caller, {"reference": forward[0]["target"]})["edges"]
        == []
    )


def test_late_score_projects_case_edge_before_any_reader_queries_it(source_journal):
    project, _, _, cell, _, _ = lineage()
    run = EvalRun.objects.create(project=project, cell=cell, name="Pending score")
    case = EvalRunRow.objects.create(run=run, row_index=0)
    graph_memory.project_pending()
    assert not ContextEdge.objects.filter(
        source__kind="evaluation_case", relationship="score"
    ).exists()
    score = EvalScore.objects.create(
        project=project, run=run, source_type="dataset_row", source_id=f"{cell.pk}:0", score=0.0
    )
    graph_memory.project_pending()
    assert ContextEdge.objects.filter(
        project=project,
        source__object_id=str(case.pk),
        target__object_id=str(score.pk),
        relationship="score",
    ).exists()


@pytest.mark.parametrize("owner", ["linked", "inline", "frozen"])
def test_graph_citation_tracks_its_effective_definition(source_journal, owner):
    user = make_user()
    project = make_project(member=user)
    rule = EvalMatrix.objects.create(project=project, name="Precision", type="llm", source="A")
    suite = EvalSet.objects.create(project=project, name="Suitability")
    suite.rows.add(rule)
    matrix = suite.matrix_snapshot()
    if owner == "inline":
        EvalSet.objects.filter(pk=suite.pk).update(criteria=matrix)
    run = EvalRun.objects.create(project=project, name="Retained", eval_set=suite, matrix=matrix)
    ref = f"evaluation_run:{run.pk}" if owner == "frozen" else f"evaluation_set:{suite.pk}"

    def change(value):
        definition = [{**matrix[0], "source": value}]
        if owner == "linked":
            EvalMatrix.objects.filter(pk=rule.pk).update(source=value)
        elif owner == "inline":
            EvalSet.objects.filter(pk=suite.pk).update(criteria=definition)
        else:
            EvalRun.objects.filter(pk=run.pk).update(matrix=definition)

    def status():
        return [
            item["status"]
            for item in graph_memory.interpretations(project, ref, 0, 10, inspection=True)[
                "entries"
            ]
        ]

    graph_memory.project_pending()
    kind, identity = ref.split(":")
    projected = ContextNode.objects.filter(project=project, kind=kind, object_id=identity)
    original = projected.get().fingerprint
    pin = context_graph.capture(
        project, roots=[ref], purpose="inspection", request_key="pin", depth=0
    )
    for key, evidence in [("live", {}), ("pinned", {"snapshot": str(pin.pk)})]:
        graph_memory.publish(
            project,
            user,
            subject=ref,
            claim="Graded with A",
            limitations="",
            request_key=key,
            evidence=[{"reference": ref, "fingerprint": original, **evidence}],
        )

    noise = EvalMatrix.objects.create(project=project, name="Disabled", enabled=False, source="X")
    suite.rows.add(noise)
    EvalMatrix.objects.filter(pk=noise.pk).update(source="Y")
    if owner != "linked":
        EvalMatrix.objects.filter(pk=rule.pk).update(source="independent")
    with pytest.raises(RuntimeError), transaction.atomic():
        change("rolled back")
        raise RuntimeError
    assert status() == ["current", "current"]
    change("B")
    assert status() == ["needs_review", "current"]
    graph_memory.project_pending()
    assert projected.get().fingerprint != original
    change("A")
    graph_memory.project_pending()
    assert projected.get().fingerprint == original
    assert status() == ["needs_review", "current"]


@pytest.mark.parametrize("inverse", [True, False])
def test_unindexed_training_lineage_resolves_from_either_endpoint(inverse):
    project, _, _, _, job, _ = lineage()
    experiment = TrainingExperiment.objects.create(
        project=project, name="Existing", request_key="group"
    )
    job.group_id = experiment.pk
    job.save(update_fields=["group_id"])
    training = f"training_run:{job.pk}"
    group = f"training_experiment:{experiment.pk}"
    result = context_query.execute(
        project,
        Explore(
            operation="traverse",
            reference=group if inverse else training,
            kind="training_run" if inverse else "training_experiment",
        ),
    )
    assert [(edge["source"], edge["target"]) for edge in result["edges"]] == [(training, group)]


def test_score_rebinding_invalidates_case_evidence_before_a_graph_read(source_journal):
    project, _, _, cell, _, _ = lineage()
    user = make_user()
    run = EvalRun.objects.create(project=project, cell=cell, name="Retained case")
    case = EvalRunRow.objects.create(run=run, row_index=0)
    ref = f"evaluation_case:{case.pk}"
    graph_memory.project_pending()
    projected = ContextNode.objects.filter(
        project=project, kind="evaluation_case", object_id=str(case.pk)
    )
    initial = projected.get().fingerprint
    graph_memory.publish(
        project,
        user,
        subject=ref,
        claim="No score was present",
        limitations="",
        request_key="before-score",
        evidence=[{"reference": ref, "fingerprint": initial}],
    )
    score = EvalScore.objects.create(
        project=project, run=run, source_type="dataset_row", source_id=f"{cell.pk}:0", score=0.0
    )
    graph_memory.project_pending()
    assert projected.get().fingerprint != initial
    edges = ContextEdge.objects.filter(
        project=project,
        source__object_id=str(case.pk),
        target__object_id=str(score.pk),
        relationship="score",
    )
    assert edges.exists()
    EvalRun.objects.filter(pk=run.pk).update(cell=None)
    graph_memory.project_pending()
    assert not edges.exists()
    assert projected.get().fingerprint == initial
    assert (
        graph_memory.interpretations(project, ref, 0, 1, inspection=True)["entries"][0]["status"]
        == "needs_review"
    )


def test_restored_membership_invalidates_only_inherited_definitions(source_journal):
    project = make_project()
    rule = EvalMatrix.objects.create(project=project, name="Recall", type="llm", source="A")
    inherited = EvalSet.objects.create(project=project, name="Online")
    override = EvalSet.objects.create(project=project, name="Explicitly empty", criteria=[])
    refs = [f"evaluation_set:{s.pk}" for s in (inherited, override)]
    before = graph_memory.latest_changes(project, refs)
    for suite in (inherited, override):
        suite.rows.add(rule)
        suite.rows.remove(rule)
    after = graph_memory.latest_changes(project, refs)
    assert after[refs[0]] != before[refs[0]]
    assert after[refs[1]] == before[refs[1]]


def test_neighborhood_page_includes_manifest_and_record_evidence_when_they_fit():
    project, _, _, cell, _, _ = lineage()
    run = EvalRun.objects.create(
        project=project, cell=cell, name="Frozen rubric", matrix=[{"name": "quality"}]
    )
    caller = Caller(project, timezone.now())
    args = {"reference": f"evaluation_run:{run.pk}", "limit": 50}
    page = execute("traverse_platform_graph", caller, args)
    assert {"cell", "graded_with"} <= {edge["relationship"] for edge in page["edges"]}
    assert page["next_cursor"] is None
    for ref, member in [
        (args["reference"], "evaluator_revision"),
        (f"cell:{cell.pk}", "schema_field"),
    ]:
        record = execute("read_project_records", caller, {"reference": ref})["records"][0]
        node = execute("resolve_resource", caller, {"reference": ref})["nodes"][0]
        assert node["manifest_read"] == record["manifest_read"]
        link = record["manifest_read"]
        links = execute(link["operation"], caller, link["parameters"])
        assert all(edge["target"].startswith(member + ":") for edge in links["edges"])
        if member == "evaluator_revision":
            assert links["edges"] == [
                edge for edge in page["edges"] if edge["relationship"] == "graded_with"
            ]
        else:
            assert record["resource_type"] == node["resource_type"] == "dataset_version"
    flattened = []
    cursor = None
    while True:
        part = execute("traverse_platform_graph", caller, {**args, "cursor": cursor, "limit": 1})
        assert len(part["edges"]) <= 1
        flattened.extend(part["edges"])
        cursor = part["next_cursor"]
        if cursor is None:
            break
    assert flattened == page["edges"]


@pytest.mark.covers("privacy")
@pytest.mark.parametrize(
    "fault", ["manifest", "statement", "source", "author", "request_key", "returned_id"]
)
def test_graph_publication_readers_reject_changed_retained_bindings(fake_llm, fault):
    ctx = mcp_context(["read", "write"])
    dataset = Dataset.objects.create(project=ctx.project, name="Cited source")
    ref = f"dataset:{dataset.pk}"
    snapshot = context_graph.capture(
        ctx.project, roots=[ref], purpose="inspection", request_key="pin", depth=0
    )
    bot = ManagedAgent.objects.create(
        project=ctx.project,
        created_by=ctx.user,
        name="Analyst",
        goal="Retain evidence",
        request_key="integrity",
        fingerprint="a" * 64,
    )
    task = tasks.submit(bot, ctx.user, text="Publish a cited finding", request_key="integrity")
    node = next(n for n in snapshot.manifest["nodes"] if n["reference"] == ref)
    select_operation(fake_llm, task, "publish_graph_interpretation")
    fake_llm.on(
        lambda req: req.schema_name == "AgentDecision",
        json.dumps(
            decision_response(
                **{
                    "operation": "publish_graph_interpretation",
                    "parameters": {
                        "subject": ref,
                        "claim": "Original finding",
                        "evidence": [
                            {
                                "reference": ref,
                                "fingerprint": node["fingerprint"],
                                "snapshot": str(snapshot.pk),
                            }
                        ],
                    },
                }
            )
        ),
    )
    runtime.advance(task.pk)
    action = task.runs.order_by("-step").first().action
    assert action.state == "succeeded", action.result
    row = ContextInterpretation.objects.get(pk=action.result["interpretation"])
    caller = Caller(ctx.project, task.event.created_at, task=task)
    selection = {"action": str(action.pk), "output_reference": f"graph_interpretation:{row.pk}"}
    assert execute("inspect_receipt", caller, selection)["page"]["claim"] == "Original finding"
    if fault == "manifest":
        snapshot.manifest["nodes"][0]["label"] = "Altered retained contents"
        snapshot.save(update_fields=["manifest"])
    elif fault == "statement":
        row.claim = "Changed finding"
        row.save(update_fields=["claim"])
        action.arguments["validated_parameters"]["claim"] = row.claim
        action.save(update_fields=["arguments"])
    elif fault == "source":
        select_operation(fake_llm, task, "read_project_records")
        fake_llm.on(
            lambda req: req.schema_name == "AgentDecision",
            json.dumps(
                decision_response(
                    **{
                        "operation": "read_project_records",
                        "parameters": {"reference": ref},
                    }
                )
            ),
        )
        runtime.advance(task.pk)
        row.source_action = task.runs.order_by("-step").first().action
        row.save(update_fields=["source_action"])
    elif fault == "author":
        row.author = make_user()
        row.save(update_fields=["author"])
    elif fault == "request_key":
        row.request_key = "different request"
        row.save(update_fields=["request_key"])
    else:
        action.result["interpretation"] = str(uuid.uuid4())
        action.save(update_fields=["result"])
    with CaptureQueriesContext(connection) as queries:
        with pytest.raises(InputValidationError):
            execute("inspect_receipt", caller, selection)
        page = execute(
            "inspect_graph_memory", caller, {"reference": ref, "view": "interpretations"}
        )
    assert page["entries"] == []
    assert not [
        q["sql"] for q in queries if q["sql"].split(" ", 1)[0] in {"INSERT", "UPDATE", "DELETE"}
    ]
