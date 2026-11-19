import tracemalloc

import pytest
from django.utils import timezone
from mcp_fixtures import call_tool
from rest_framework.test import APIClient

from overbae.core.errors import InputValidationError
from overbae.models import (
    APIToken,
    Capability,
    Cell,
    ContextEdge,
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
    User,
)
from overbae.services import context_graph
from overbae.services.mcp.context import MCPContext

pytestmark = [pytest.mark.django_db, pytest.mark.covers("lineage")]


def test_shared_context_details_are_not_duplicated_for_every_relationship():
    project = Project.objects.create(name="Shared context", slug="shared-context")
    context_graph.refresh(project, kinds=["agent"])
    root = ContextNode.objects.create(
        project=project,
        kind="capability",
        object_id="shared",
        label="Shared",
        fingerprint="a" * 64,
        generation=1,
        observed_at=timezone.now(),
        facts={"description": "x" * 1_000_000},
    )
    for index in range(32):
        leaf = ContextNode.objects.create(
            project=project,
            kind="cell",
            object_id=str(index),
            label=str(index),
            fingerprint="b" * 64,
            generation=1,
            observed_at=timezone.now(),
        )
        ContextEdge.objects.create(
            project=project,
            source=root,
            target=leaf,
            relationship="input",
            generation=1,
        )
    tracemalloc.start()
    try:
        snapshot = context_graph.capture(
            project,
            roots=["capability:shared"],
            purpose="training",
            request_key="shared",
            depth=1,
        )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert len(snapshot.manifest["edges"]) == 32
    assert len(snapshot.manifest["nodes"]) == 33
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
