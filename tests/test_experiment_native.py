import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from datetime import timedelta
from threading import Event
from unittest.mock import patch
from uuid import uuid4

import pytest
from conftest import frozen_dataset
from django.core.files.base import ContentFile
from django.db import close_old_connections, connection, connections
from django.utils import timezone
from factories import make_connector, make_project, make_user
from fakes.vendors import LangfuseAPI, support_desk_trace
from test_experiment_engine import investigating

from overbae.core.errors import InputValidationError
from overbae.core.model_registry import PROVIDERS
from overbae.models import (
    Cell,
    ConnectorSyncRun,
    DataPartitionPlan,
    Dataset,
    DatasetImport,
    DatasetPipelineRun,
    DecisionPerformanceRun,
    ExperimentExecution,
    ProjectMembership,
    ResearchAction,
    ResearchArtifact,
    Span,
)
from overbae.services import (
    decision_performance,
    execution_mandates,
    experiment_checkpoints,
    experiment_engine,
    experiment_execution,
    experiment_research,
    native_evaluation,
    research,
    research_acceptance,
    research_experiments,
    research_tools,
)
from overbae.services.connectors import imports as connector_imports
from overbae.services.datasets import dispatch, imports, land, partition_plans
from overbae.services.datasets.lifecycle import DatasetError
from overbae.services.workshop_agent import agent as workshop_agent
from overbae.services.workshop_agent import lifecycle
from overbae.services.workshop_agent.contracts import StartTask
from overbae.tasks.connector_sync import sync_connector_chunk

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("state-machines")]


def node(kind, operation, **arguments):
    return {
        "id": kind,
        "kind": kind,
        "title": kind,
        "position": {"x": 500, "y": 0},
        "config": {},
        "operation": {"tool": "platform", "arguments": {"name": operation, "arguments": arguments}},
    }


def create_flow(nodes, edges, outputs):
    user = make_user()
    project = make_project(member=user)
    dataset = Dataset.objects.create(project=project, name="Inputs", intent="explore")
    land.land_rows(dataset, [{"input": "alpha", "label": 1}, {"input": "beta", "label": 0}])
    dataset.refresh_from_db()
    experiment = research_experiments.create(
        project,
        user,
        name="Native flow",
        objective="Retain verified outputs",
        cells=[dataset.active_cell.pk],
        request_key="create",
    )
    document = deepcopy(experiment.revisions.get(number=1).document)
    document["nodes"] += nodes
    document["edges"] = edges
    document["outputs"] = outputs
    research_experiments.revise(
        experiment, expected_version=1, document=document, request_key="configure"
    )
    with experiment_checkpoints.store() as store:
        store.setup()
    return experiment, user


@pytest.mark.parametrize("valid", [True, False])
@pytest.mark.parametrize("tampered", [True, False])
def test_data_check_gates_export_and_retains_native_artifact(valid, tampered, fake_llm):
    experiment, user = create_flow(
        [
            node(
                "check_data",
                "check_data",
                row_schema={"type": "object", "required": ["input" if valid else "missing"]},
            ),
            node("export_data", "export_data", format="jsonl"),
        ],
        [
            {"source": "data_0", "target": "check_data", "output": "data", "input": "data"},
            {"source": "check_data", "target": "export_data", "output": "data", "input": "data"},
        ],
        {"export": {"node": "export_data", "port": "artifact"}},
    )
    run = experiment_engine.start(
        experiment, user, revision=2, request_key="run", budget={}, parameters={}
    )
    for _ in range(4):
        experiment_engine.advance(run.pk)
    run.refresh_from_db()
    assert run.state == ("completed" if valid else "unmet")
    assert run.execution.nodes.get(node="check_data").state == ("completed" if valid else "failed")
    assert ResearchArtifact.objects.filter(kind="report").count() == 1
    assert ResearchArtifact.objects.filter(kind="data").count() == int(valid)
    if valid:
        artifact = ResearchArtifact.objects.get(kind="data")
        with artifact.file.open() as stream:
            assert b'"alpha"' in stream.read()
        assert run.result["outputs"]["export"]["fingerprint"] == artifact.sha256
    else:
        failure = run.execution.nodes.get(node="check_data")
        assert "missing" in failure.error
        assert failure.outputs == {}
        assert run.execution.nodes.get(node="export_data").state == "cancelled"
    assert not ResearchAction.objects.filter(tool="model").exists()
    if valid and not tampered:
        # Run again on the same version, the check and the export are the receipts already
        # retained: a stage downstream of a data check is not made to run again by it.
        again = experiment_engine.start(
            experiment,
            user,
            revision=2,
            request_key="again",
            budget={},
            parameters={},
            reuse_run=run.pk,
        )
        for name in ("check_data", "export_data"):
            assert again.execution.nodes.get(node=name).reused_from_id is not None
        assert (
            ResearchArtifact.objects.count()
            == 2 + ResearchArtifact.objects.filter(action__tool="flow_receipt").count()
        )
    report = ResearchArtifact.objects.select_related("agent", "action").get(kind="report")
    if tampered:
        data = b'{"passed":true,"rows":999}'
        report.file.save("changed.json", ContentFile(data), save=False)
        report.sha256 = hashlib.sha256(data).hexdigest()
        report.size = len(data)
        report.save()
        with pytest.raises(InputValidationError, match="differs"):
            research_acceptance.review_report(report.agent, report)
    else:
        for _ in range(2):
            result = research_acceptance.review_report(report.agent, report)
            assert result["accepted"]
            assert result["report"]["passed"] is valid
    assert not ResearchAction.objects.filter(tool="review_model").exists()
    assert not fake_llm.unscripted


@pytest.mark.parametrize("outcome", ["completed", "cancelled", "page_limit"])
def test_provider_import_to_native_dataset_survives_duplicate_delivery(fake_llm, slept, outcome):
    vendor = LangfuseAPI(
        host="https://cloud.langfuse.com", page_size=1 if outcome == "page_limit" else None
    )
    vendor.record(*support_desk_trace(timezone.now() - timedelta(hours=1)))
    fake_llm.network.vendors.append(vendor)
    experiment, user = create_flow([], [], {})
    credential = make_connector(
        "langfuse",
        project=experiment.project,
        base_url="https://cloud.langfuse.com",
        api_secret="sk",
        lookback_days=1,
    )
    document = deepcopy(experiment.revisions.get(number=2).document)
    document["nodes"] += [
        node(
            "ingest",
            "import_traces",
            connector=str(credential.pk),
            max_pages=1 if outcome == "page_limit" else 100,
        ),
        node("trace_dataset", "create_trace_dataset", name="Imported observations"),
        node("check_data", "check_data", row_schema={"type": "object"}, minimum_rows=1),
        node("export_data", "export_data", format="jsonl"),
    ]
    document["edges"] = [
        {"source": "ingest", "target": "trace_dataset", "output": "traces", "input": "traces"},
        {"source": "trace_dataset", "target": "check_data", "output": "data", "input": "data"},
        {"source": "check_data", "target": "export_data", "output": "data", "input": "data"},
    ]
    document["outputs"] = {
        "data": {"node": "check_data", "port": "data"},
        "export": {"node": "export_data", "port": "artifact"},
    }
    research_experiments.revise(
        experiment, expected_version=2, document=document, request_key="import"
    )
    run = experiment_engine.start(
        experiment, user, revision=3, request_key="run", budget={}, parameters={}
    )
    experiment_engine.advance(run.pk)
    sync = ConnectorSyncRun.objects.get(credential=credential)
    if outcome == "cancelled":
        research_tools.stop_work(run)
    for _ in range(8):
        sync_connector_chunk(str(credential.pk), str(sync.pk))
        sync.refresh_from_db()
        if sync.status != "queued":
            break
    assert sync.status == ("failed" if outcome == "page_limit" else outcome), sync.error
    calls = len(vendor.requests)
    sync_connector_chunk(str(credential.pk), str(sync.pk))
    assert len(vendor.requests) == calls
    if outcome != "completed":
        experiment_engine.advance(run.pk)
        assert not DatasetImport.objects.filter(dataset__name="Imported observations").exists()
        assert not run.execution.nodes.get(node="ingest").outputs
        return
    assert Span.objects.filter(project=experiment.project).exists()
    credential.refresh_from_db()
    assert credential.sync_cursor == {}
    for _ in range(3):
        experiment_engine.advance(run.pk)
    imported = Dataset.objects.get(project=experiment.project, name="Imported observations")
    landing = DatasetImport.objects.get(dataset=imported)
    imports.execute(str(landing.pk), landing.inputs)
    for _ in range(3):
        experiment_engine.advance(run.pk)
    run.refresh_from_db()
    assert run.state == "completed", run.result
    assert run.result["outputs"]["data"]["dataset"] == str(imported.pk)
    assert run.execution.nodes.get(node="check_data").state == "completed"
    exported = ResearchArtifact.objects.get(pk=run.result["outputs"]["export"]["artifact"])
    with exported.file.open() as stream:
        assert stream.read()
    assert Dataset.objects.filter(name="Imported observations").count() == 1
    assert ConnectorSyncRun.objects.filter(credential=credential).count() == 1


def test_import_refuses_other_project_and_changed_request():
    credential = make_connector("langfuse", base_url="https://cloud.langfuse.com", api_secret="sk")
    with pytest.raises(InputValidationError):
        connector_imports.request(
            make_project(), connector_id=credential.pk, request_key="test", max_pages=1
        )
    run = connector_imports.request(
        credential.project, connector_id=credential.pk, request_key="test", max_pages=1
    )
    assert (
        connector_imports.request(
            credential.project, connector_id=credential.pk, request_key="test", max_pages=1
        ).pk
        == run.pk
    )
    with pytest.raises(InputValidationError):
        connector_imports.request(
            credential.project, connector_id=credential.pk, request_key="test", max_pages=2
        )


def test_native_serving_measurement_is_registered_and_reuses_its_request(scripted, settings):
    settings.CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": os.environ.get("TEST_PROVIDER_REDIS_URL", "redis://localhost:6379/15"),
        }
    }
    scripted(PROVIDERS["openrouter"].base_url).reply(
        json_body={
            "id": "measurement",
            "model": "typesafe/jev-1.13-20260917",
            "provider": "TypeSafe",
            "answers": {
                "decision": {"type": "choice", "choice": "0", "probabilities": {"0": 0.8, "1": 0.2}}
            },
            "usage": {"input_tokens": 8, "output_tokens": 2, "cost": 0.002},
        }
    )
    user = make_user()
    project = make_project(member=user)
    decision = {"state": "Evidence", "question": "Pick", "kind": "choice", "options": ["a", "b"]}
    dataset = frozen_dataset(
        project,
        [{"input": {"decision": decision}, "expected_output": {"probabilities": [1, 0]}}],
        contract="eval",
    )
    plan = native_evaluation.create_plan(
        project,
        name="Qualified decisions",
        request_key="evaluation",
        final_cell=dataset.active_cell,
        participants=[
            {
                "key": "external",
                "name": "External",
                "kind": "external",
                "model": "typesafe/jev-1.13",
                "served_model": "typesafe/jev-1.13-20260917",
            }
        ],
        baseline="external",
    )
    native_evaluation.seal_suite(plan, "final")
    plan.state = "completed"
    plan.save()
    assignment = research.initialize(
        project,
        user=user,
        request_key="performance",
        objective="Measure serving",
        task={"deliverable": "Serving measurements"},
        budget={},
        execution_mandate=execution_mandates.admission(families=["read", "serve"]),
    )
    lead = assignment.agents.get(parent__isnull=True)
    action = research.claim(
        lead,
        "measure",
        "platform",
        {
            "name": "measure_serving",
            "arguments": {
                "evaluation": str(plan.pk),
                "name": "Serving",
                "workload": {"sample_size": 1, "repetitions": 1},
            },
        },
    )
    action.experiment_inputs = {"scores": {"kind": "scores", "evaluation": str(plan.pk)}}
    action.save(update_fields=["experiment_inputs"])
    result = research_tools.invoke(action)
    research.complete(action, result, cost=0)
    measured = DecisionPerformanceRun.objects.get()
    decision_performance.advance(measured.pk)
    assert list(measured.requests.values_list("error", flat=True)) == [""]
    observed = experiment_execution.observe(action)
    assert observed["state"] == "completed", observed
    assert observed["outputs"]["performance"]["performance"] == str(measured.pk)
    assert (
        observed["outputs"]["performance"]["report"]["participants"]["external"]["valid_decisions"]
        == 1
    ), observed
    action.state = "unknown"
    action.save(update_fields=["state"])
    experiment_execution.reconcile(action)
    assert DecisionPerformanceRun.objects.count() == 1
    cancelled = research.claim(lead, "cancel-measurement", "platform", action.arguments)
    cancelled.experiment_inputs = action.experiment_inputs
    cancelled.save(update_fields=["experiment_inputs"])
    research.complete(cancelled, research_tools.invoke(cancelled), cost=0)
    research_tools.stop_work(assignment)
    pending = DecisionPerformanceRun.objects.exclude(pk=measured.pk).get()
    decision_performance.advance(pending.pk)
    pending.refresh_from_db()
    measured.refresh_from_db()
    assert pending.state == "cancelled"
    assert not pending.requests.exists()
    assert measured.state == "completed"


def configured_import_flow(fake_llm, *, investigation=False):
    vendor = LangfuseAPI(host="https://cloud.langfuse.com")
    vendor.record(*support_desk_trace(timezone.now() - timedelta(hours=1)))
    fake_llm.network.vendors.append(vendor)
    experiment, user = create_flow([], [], {})
    credential = make_connector(
        "langfuse",
        project=experiment.project,
        base_url="https://cloud.langfuse.com",
        api_secret="sk",
        lookback_days=1,
    )
    document = deepcopy(experiment.revisions.get(number=2).document)
    document["nodes"] += [
        node("ingest", "import_traces", connector=str(credential.pk), max_pages=100),
        node("trace_dataset", "create_trace_dataset", name="Admitted observations"),
    ]
    document["edges"] = [
        {"source": "ingest", "target": "trace_dataset", "output": "traces", "input": "traces"}
    ]
    document["outputs"] = {"data": {"node": "trace_dataset", "port": "data"}}
    if investigation:
        document["nodes"].append(
            {
                "id": "investigation",
                "kind": "research",
                "title": "Inspect imported data",
                "position": {"x": 900, "y": 0},
                "config": {"objective": "Inspect imported data", "outputs": ["data"]},
            }
        )
        document["edges"].append(
            {
                "source": "trace_dataset",
                "target": "investigation",
                "output": "data",
                "input": "data",
            }
        )
        document["outputs"] = {"data": {"node": "investigation", "port": "data"}}
    research_experiments.revise(
        experiment, expected_version=2, document=document, request_key="configured-import"
    )
    return experiment, user, credential, vendor


def imported_investigation(fake_llm):
    experiment, user, credential, _ = configured_import_flow(fake_llm, investigation=True)
    run = experiment_engine.start(experiment, user, revision=3, request_key="import", budget={})
    experiment_engine.advance(run.pk)
    sync = ConnectorSyncRun.objects.get(credential=credential)
    for _ in range(8):
        sync_connector_chunk(str(credential.pk), str(sync.pk))
        sync.refresh_from_db()
        if sync.status != "queued":
            break
    assert sync.status == "completed", sync.error
    for _ in range(3):
        experiment_engine.advance(run.pk)
    landing = DatasetImport.objects.get(dataset__name="Admitted observations")
    imports.execute(str(landing.pk), landing.inputs)
    for _ in range(3):
        experiment_engine.advance(run.pk)
    receipt = run.execution.nodes.get(node="investigation")
    child = experiment_research.assignment_for(receipt)
    assert child is not None and child.state == "running"
    cell = landing.dataset.cells.get(
        pk=run.execution.nodes.get(node="trace_dataset").outputs["data"]["cell"]
    )
    return run, child, cell, sync, credential


def test_imported_source_reaches_adaptive_child_and_narrowed_workshop_without_regranting(fake_llm):
    run, child, cell, _, _ = imported_investigation(fake_llm)
    retained = deepcopy(run.execution_mandate), run.mandate_fingerprint
    assert research_tools.source_cell(run, cell.pk).pk == cell.pk
    assert research_tools.source_cell(child, cell.pk).pk == cell.pk
    narrowed = execution_mandates.intersect(
        child.execution_mandate,
        execution_mandates.admission(
            roots=[f"cell:{cell.pk}"], families=["read", "author", "prepare"]
        ),
        parent_assignment=child,
    )
    task = lifecycle.start(
        lifecycle.NativeGrant(
            child.project,
            child.created_by,
            parent_assignment=child,
            execution_mandate=narrowed,
        ),
        StartTask(
            dataset=cell.dataset_id,
            objective="Prepare imported data",
            request_key="import-workshop",
        ),
    )
    assert workshop_agent.pinned(task)[0].pk == cell.pk
    run.refresh_from_db()
    assert (run.execution_mandate, run.mandate_fingerprint) == retained
    research.stop(run)
    with pytest.raises(DatasetError):
        lifecycle.source(task, cell)
    assert not DatasetPipelineRun.objects.filter(dataset=cell.dataset).exists()


@pytest.mark.parametrize(
    "corruption", ["landing_action", "trace_manifest", "output_pin", "scope", "unrelated_owner"]
)
def test_connector_grant_requires_the_exact_owned_native_import_receipts(fake_llm, corruption):
    run, child, cell, sync, _ = imported_investigation(fake_llm)
    landing = DatasetImport.objects.get(dataset=cell.dataset)
    receipt = run.execution.nodes.get(node="trace_dataset")
    reader = child
    if corruption == "landing_action":
        landing.inputs["research_action"] = str(uuid4())
        landing.save(update_fields=["inputs"])
    elif corruption == "trace_manifest":
        sync.result["trace_ids"].append("unadmitted-trace")
        sync.save(update_fields=["result"])
    elif corruption == "output_pin":
        receipt.outputs["data"]["fingerprint"] = "f" * 64
        receipt.save(update_fields=["outputs"])
    else:
        other = research.create(
            run.project,
            user=run.created_by,
            request_key="unrelated-import-owner",
            objective="Inspect source",
            task={"deliverable": "Report"},
            budget={},
            execution_mandate=run.execution_mandate,
        )
        if corruption == "unrelated_owner":
            reader = other
        else:
            foreign_execution = ExperimentExecution.objects.create(
                assignment=other,
                revision=run.execution.revision,
                document=run.execution.document,
                fingerprint=run.execution.fingerprint,
            )
            receipt.scope.execution = foreign_execution
            receipt.scope.save(update_fields=["execution"])
    with pytest.raises(InputValidationError):
        research_tools.source_cell(reader, cell.pk)


def test_connector_grant_does_not_admit_arbitrary_same_project_cells_or_drop_parent_ceiling(
    fake_llm,
):
    run, child, cell, _, _ = imported_investigation(fake_llm)
    unrelated = Dataset.objects.create(project=run.project, name="Unadmitted", intent="explore")
    land.land_rows(unrelated, [{"private": "outside admitted import"}])
    unrelated.refresh_from_db()
    with pytest.raises(InputValidationError):
        research_tools.source_cell(child, unrelated.active_cell.pk)
    narrow = deepcopy(child.execution_mandate)
    for source in narrow["sources"]:
        if source["kind"] == "connector":
            source["descendants"] = False
    with pytest.raises(InputValidationError):
        execution_mandates.require_cell(narrow, cell, assignment=child)


@pytest.mark.parametrize("boundary", ["explicit", "parent"])
def test_import_requires_connector_admission_before_a_native_request(fake_llm, boundary):
    experiment, user, credential, vendor = configured_import_flow(fake_llm)
    document = experiment.revisions.get(number=3).document
    roots = [
        f"cell:{item['config']['cell']}" for item in document["nodes"] if item["kind"] == "data"
    ]
    mandate = execution_mandates.admission(roots=roots, experiment=experiment.pk)
    options = {"execution_mandate": mandate}
    if boundary == "parent":
        lead = research_experiments.start(
            experiment,
            user,
            revision=3,
            request_key="restricted-lead",
            budget={},
            execution_mandate=mandate,
        )
        controller = research.claim(
            lead.agents.get(parent__isnull=True),
            "start-flow",
            "experiment",
            {"operation": "run", "experiment": str(experiment.pk), "revision": 3},
        )
        options = {"controller": controller}
    with pytest.raises(InputValidationError):
        experiment_engine.start(
            experiment, user, revision=3, request_key="unadmitted", budget={}, **options
        )
    assert not ConnectorSyncRun.objects.filter(credential=credential).exists()
    assert not vendor.requests


@pytest.mark.parametrize("change", ["endpoint", "mapping", "configuration"])
@pytest.mark.parametrize("boundary", ["request", "deferred"])
def test_import_pin_is_rechecked_before_native_requests_and_deferred_fetch(
    fake_llm, change, boundary
):
    experiment, _, credential, vendor = configured_import_flow(fake_llm)
    grant = execution_mandates.connector_source(experiment.project, credential.pk)
    sync = None
    if boundary == "deferred":
        sync = connector_imports.request(
            experiment.project,
            connector_id=credential.pk,
            request_key="pinned",
            max_pages=100,
            source_fingerprint=grant["fingerprint"],
        )
    if change == "endpoint":
        credential.base_url = "https://changed.langfuse.invalid"
        credential.save(update_fields=["base_url"])
    elif change == "mapping":
        credential.capability_mapping = {"source": "trace_name", "names": ["changed"]}
        credential.save(update_fields=["capability_mapping"])
    else:
        credential.configs.create(version=2, lookback_days=10, effective_from=timezone.now())
    if sync:
        sync_connector_chunk(str(credential.pk), str(sync.pk))
        sync.refresh_from_db()
        assert sync.status == "failed"
        assert not sync.result["trace_ids"]
    else:
        with pytest.raises(InputValidationError):
            connector_imports.request(
                experiment.project,
                connector_id=credential.pk,
                request_key="pinned",
                max_pages=100,
                source_fingerprint=grant["fingerprint"],
            )
        assert not ConnectorSyncRun.objects.filter(credential=credential).exists()
    assert not vendor.requests


def test_completed_import_uses_retained_source_pin_after_connector_changes(fake_llm):
    run, child, cell, sync, credential = imported_investigation(fake_llm)
    retained = sync.request["source_fingerprint"]
    credential.base_url = "https://changed.langfuse.invalid"
    credential.capability_mapping = {"source": "trace_name", "names": ["changed"]}
    credential.save(update_fields=["base_url", "capability_mapping"])
    credential.configs.create(version=2, lookback_days=10, effective_from=timezone.now())
    assert research_tools.source_cell(child, cell.pk).pk == cell.pk
    replayed = connector_imports.request(
        run.project,
        connector_id=credential.pk,
        request_key=sync.request_key,
        max_pages=100,
        source_fingerprint=retained,
    )
    assert replayed.pk == sync.pk
    with pytest.raises(InputValidationError):
        connector_imports.request(
            run.project,
            connector_id=credential.pk,
            request_key="changed-import",
            max_pages=100,
            source_fingerprint=retained,
        )


@pytest.mark.parametrize("unready", ["parameter", "unavailable"])
def test_unready_import_revision_can_start_an_authoring_lead_without_connector_authority(
    fake_llm, unready
):
    experiment, user, credential, _ = configured_import_flow(fake_llm)
    document = deepcopy(experiment.revisions.get(number=3).document)
    ingest = next(item for item in document["nodes"] if item["id"] == "ingest")
    if unready == "parameter":
        document["parameters"] = {"connector": {"type": "string"}}
        ingest["operation"]["arguments"]["arguments"]["connector"] = {"$parameter": "connector"}
        research_experiments.revise(
            experiment, expected_version=3, document=document, request_key="unbound"
        )
    else:
        credential.is_active = False
        credential.save(update_fields=["is_active"])
    lead = research_experiments.start(
        experiment,
        user,
        revision=experiment.version,
        request_key="author-unready",
        budget={},
    )
    assert execution_mandates.require(lead, "author")
    assert not any(item["kind"] == "connector" for item in lead.execution_mandate["sources"])
    assert not ConnectorSyncRun.objects.filter(credential=credential).exists()


@pytest.mark.parametrize("fault", ["membership", "owner_stopped", "deadline"])
def test_queued_connector_import_rechecks_its_owner_before_fetch(fake_llm, fault):
    experiment, user, credential, vendor = configured_import_flow(fake_llm)
    run = experiment_engine.start(
        experiment, user, revision=3, request_key="queued-import", budget={}
    )
    experiment_engine.advance(run.pk)
    sync = ConnectorSyncRun.objects.get(credential=credential)
    if fault == "membership":
        ProjectMembership.objects.filter(project=experiment.project, user=user).delete()
    elif fault == "owner_stopped":
        with patch("overbae.tasks.research.settle_stop.delay"):
            research.stop(run)
    else:
        type(run).objects.filter(pk=run.pk).update(deadline=timezone.now() - timedelta(seconds=1))
    for _ in range(2):
        sync_connector_chunk(str(credential.pk), str(sync.pk))
    sync.refresh_from_db()
    assert sync.status == "failed"
    assert not vendor.requests
    assert not Span.objects.filter(project=experiment.project).exists()
    assert not DatasetImport.objects.filter(dataset__name="Admitted observations").exists()


@contextmanager
def native_publication_barrier(function, table):
    reached, release = Event(), Event()

    def execute():
        close_old_connections()
        locked = 0

        def observe(run, sql, params, many, context):
            nonlocal locked
            if "FOR UPDATE" in sql.upper() and table in sql:
                locked += 1
                if locked == 2:
                    reached.set()
                    if not release.wait(20):
                        raise AssertionError("Publication barrier was not released")
            return run(sql, params, many, context)

        try:
            with connection.execute_wrapper(observe):
                return function()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(execute)
        try:
            assert reached.wait(20), "Worker did not reach its publication transaction"
            yield
        finally:
            release.set()
        future.result(timeout=30)


def native_owner(experiment, user, *, controlled):
    experiment.refresh_from_db(fields=["version"])
    controller, parent = None, None
    if controlled:
        parent = research_experiments.start(
            experiment,
            user,
            revision=experiment.version,
            request_key="native-controller",
            budget={},
        )
        controller = research.claim(
            parent.agents.get(parent__isnull=True),
            "native-flow",
            "experiment",
            {"operation": "run", "experiment": str(experiment.pk), "revision": experiment.version},
        )
    owner = experiment_engine.start(
        experiment,
        user,
        revision=experiment.version,
        request_key="native-authority",
        budget={},
        controller=controller,
    )
    if parent:
        assert execution_mandates.parent_assignment(owner).pk == parent.pk
    return owner, parent


def revoke_native_owner(owner, parent, reason):
    if reason == "membership":
        ProjectMembership.objects.filter(project=owner.project, user=owner.created_by).delete()
    elif reason == "deadline":
        owner.deadline = timezone.now() - timedelta(seconds=1)
        owner.save(update_fields=["deadline"])
    else:
        assert parent is not None
        with patch("overbae.tasks.research.settle_stop.delay") as propagation:
            research.stop(parent)
        assert propagation.called
        owner.refresh_from_db()
        assert owner.state == "running"


def queued_trace_landing(fake_llm, *, controlled=False):
    experiment, user, credential, vendor = configured_import_flow(fake_llm)
    owner, parent = native_owner(experiment, user, controlled=controlled)
    experiment_engine.advance(owner.pk)
    sync = ConnectorSyncRun.objects.get(credential=credential)
    for _ in range(8):
        sync_connector_chunk(str(credential.pk), str(sync.pk))
        sync.refresh_from_db()
        if sync.status != "queued":
            break
    assert sync.status == "completed", sync.error
    with patch("overbae.tasks.datasets.land.apply_async") as publication:
        for _ in range(3):
            experiment_engine.advance(owner.pk)
    assert publication.called
    landing = DatasetImport.objects.get(
        inputs__research_action=str(owner.execution.nodes.get(node="trace_dataset").action_id)
    )
    assert landing.state == "queued" and not landing.dataset.cells.exists()
    return owner, parent, landing, vendor


def queued_research_partition():
    experiment, user = create_flow(
        [
            node(
                "split",
                "create_data_partition",
                name="Admitted partition",
                recipe={"seed": 7, "fractions": {"train": 0.5, "development": 0.5}},
            )
        ],
        [{"source": "data_0", "target": "split", "output": "data", "input": "data"}],
        {"train": {"node": "split", "port": "train"}},
    )
    owner, parent = native_owner(experiment, user, controlled=True)
    with patch("overbae.tasks.data_partitions.build_plan.delay"):
        experiment_engine.advance(owner.pk)
    action = owner.execution.nodes.get(node="split").action
    plan = DataPartitionPlan.objects.get(request_key=f"research:{action.pk}")
    return owner, parent, plan


def queued_workshop_partition():
    experiment, user = create_flow([], [], {})
    parent, _, owner = investigating(experiment, user)
    source = Cell.objects.get(pk=owner.specification["task"]["inputs"]["data"]["cell"])
    task = lifecycle.start(
        lifecycle.NativeGrant(
            owner.project, user, parent_assignment=owner, execution_mandate=owner.execution_mandate
        ),
        StartTask(
            dataset=source.dataset_id,
            objective="Partition admitted input",
            request_key="partition-owner",
        ),
    )
    plan = partition_plans.request_plan(
        owner.project,
        name="Workshop partition",
        request_key=f"workshop:{task.pk}:0",
        source_cell=source,
        recipe={"seed": 7, "fractions": {"train": 0.5, "development": 0.5}},
    )
    return owner, parent, plan


@pytest.mark.covers("authentication")
@pytest.mark.parametrize("reason", ["membership", "deadline", "parent_stop"])
@pytest.mark.parametrize("boundary", ["queued", "publication"])
def test_native_landing_rechecks_owner_before_read_and_publication(fake_llm, reason, boundary):
    owner, parent, landing, vendor = queued_trace_landing(fake_llm, controlled=True)
    calls = len(vendor.requests)

    def execute():
        return imports.execute(str(landing.pk), landing.inputs)

    if boundary == "queued":
        revoke_native_owner(owner, parent, reason)
        execute()
    else:
        with native_publication_barrier(execute, DatasetImport._meta.db_table):
            revoke_native_owner(owner, parent, reason)
    landing.refresh_from_db()
    assert landing.state == "blocked" and landing.failure_code == "permission_denied"
    assert not landing.dataset.cells.exists()
    assert landing.owner is None and landing.lease_until is None
    execute()
    assert not landing.dataset.cells.exists() and len(vendor.requests) == calls


@pytest.mark.covers("authentication")
@pytest.mark.parametrize("reason", ["membership", "deadline", "parent_stop"])
@pytest.mark.parametrize("boundary", ["queued", "publication"])
@pytest.mark.parametrize("kind", ["research", "workshop"])
def test_native_partition_rechecks_owner_before_each_publication(kind, reason, boundary):
    owner, parent, plan = (
        queued_research_partition() if kind == "research" else queued_workshop_partition()
    )
    before = Dataset.objects.filter(project=owner.project).count()

    def execute():
        return partition_plans.build(plan.pk)

    if boundary == "queued":
        revoke_native_owner(owner, parent, reason)
        execute()
    else:
        with native_publication_barrier(execute, DataPartitionPlan._meta.db_table):
            revoke_native_owner(owner, parent, reason)
    plan.refresh_from_db()
    assert plan.state == "failed" and plan.error
    assert not plan.members.exists()
    assert Dataset.objects.filter(project=owner.project).count() == before
    execute()
    assert not plan.members.exists()


@pytest.mark.covers("lineage")
@pytest.mark.parametrize("corruption", ["action", "traces", "input_pin", "connector_grant"])
def test_native_landing_rejects_changed_retained_source(fake_llm, corruption):
    owner, _, landing, _ = queued_trace_landing(fake_llm)
    if corruption == "action":
        landing.inputs["research_action"] = str(uuid4())
        landing.save(update_fields=["inputs"])
    elif corruption == "traces":
        landing.inputs["source"]["traces"]["trace_ids"].append("unadmitted-trace")
        landing.save(update_fields=["inputs"])
    elif corruption == "input_pin":
        action = ResearchAction.objects.get(pk=landing.inputs["research_action"])
        action.experiment_inputs["traces"]["fingerprint"] = "f" * 64
        action.save(update_fields=["experiment_inputs"])
    else:
        owner.execution_mandate["sources"] = [
            source for source in owner.execution_mandate["sources"] if source["kind"] != "connector"
        ]
        owner.save(update_fields=["execution_mandate"])
    imports.execute(str(landing.pk), landing.inputs)
    landing.refresh_from_db()
    assert landing.state == "blocked" and landing.failure_code == "permission_denied"
    assert not landing.dataset.cells.exists()


@pytest.mark.covers("lineage")
def test_native_partition_rejects_a_same_project_cell_outside_its_admitted_request():
    owner, _, plan = queued_research_partition()
    unrelated = Dataset.objects.create(project=owner.project, name="Unadmitted partition source")
    land.land_rows(unrelated, [{"input": "other one"}, {"input": "other two"}])
    unrelated.refresh_from_db()
    plan.source_cell = unrelated.active_cell
    plan.source_fingerprint = unrelated.active_cell.fingerprint
    plan.save(update_fields=["source_cell", "source_fingerprint"])
    partition_plans.build(plan.pk)
    plan.refresh_from_db()
    assert plan.state == "failed" and not plan.members.exists()


def test_ordinary_landing_and_partition_keep_their_existing_execution_path():
    user = make_user()
    project = make_project(member=user)
    dataset = dispatch.create_dataset(
        project=project,
        user=user,
        name="Ordinary import",
        intent="explore",
        source={"rows": [{"input": "one"}, {"input": "two"}]},
        infer_capability=False,
    )
    landing = dataset.import_run
    assert "research_action" not in landing.inputs
    imports.execute(str(landing.pk), landing.inputs)
    landing.refresh_from_db()
    dataset.refresh_from_db()
    assert landing.state == "complete"
    plan = partition_plans.request_plan(
        project,
        name="Ordinary partition",
        request_key="ordinary-partition",
        source_cell=dataset.active_cell,
        recipe={"seed": 7, "fractions": {"train": 0.5, "development": 0.5}},
    )
    partition_plans.build(plan.pk)
    plan.refresh_from_db()
    assert plan.state == "completed" and plan.members.count() == 2
