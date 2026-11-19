import hashlib
from copy import deepcopy
from datetime import timedelta

import pytest
from conftest import frozen_dataset
from django.core.files.base import ContentFile
from django.utils import timezone
from factories import make_connector, make_project, make_user
from fakes.vendors import LangfuseAPI, support_desk_trace

from overbae.core.errors import InputValidationError
from overbae.core.model_registry import PROVIDERS
from overbae.models import (
    ConnectorSyncRun,
    Dataset,
    DatasetImport,
    DecisionPerformanceRun,
    ResearchAction,
    ResearchArtifact,
    Span,
)
from overbae.services import (
    decision_performance,
    experiment_checkpoints,
    experiment_engine,
    experiment_execution,
    native_evaluation,
    research,
    research_acceptance,
    research_experiments,
    research_tools,
)
from overbae.services.connectors import imports as connector_imports
from overbae.services.datasets import imports, land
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
    ]
    document["edges"] = [
        {"source": "ingest", "target": "trace_dataset", "output": "traces", "input": "traces"}
    ]
    document["outputs"] = {"data": {"node": "trace_dataset", "port": "data"}}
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
            "LOCATION": "redis://localhost:6379/15",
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
