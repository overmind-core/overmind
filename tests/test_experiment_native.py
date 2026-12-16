import hashlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from datetime import timedelta
from threading import Event
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.core.files.base import ContentFile
from django.db import close_old_connections, connection, connections
from django.utils import timezone
from factories import make_connector, make_project, make_user
from fakes.vendors import LangfuseAPI, support_desk_trace

from collector import stored_spans
from overbae.core.errors import DatasetError, InputValidationError
from overbae.models import (
    ConnectorSyncRun,
    DataPartitionPlan,
    Dataset,
    DatasetImport,
    DatasetPipelineRun,
    ProjectMembership,
    ResearchAction,
    ResearchArtifact,
)
from overbae.services import (
    execution_mandates,
    experiment_native,
    research,
    research_acceptance,
    research_tools,
)
from overbae.services.connectors import imports as connector_imports
from overbae.services.datasets import dispatch, imports, land, partition_plans
from overbae.services.workshop_agent import agent as workshop_agent
from overbae.services.workshop_agent import lifecycle
from overbae.services.workshop_agent.contracts import StartTask
from overbae.tasks.connector_sync import sync_connector_chunk

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("trace_collector"),
    pytest.mark.covers("state-machines"),
]


@pytest.mark.parametrize("valid", [True, False])
@pytest.mark.parametrize("tampered", [True, False])
def test_native_data_validation_and_export_retain_verifiable_artifacts(valid, tampered, fake_llm):
    owner, cell = independent_owner()
    check = native_action(
        owner,
        "check_data",
        {
            "source_cell": str(cell.pk),
            "row_schema": {"type": "object", "required": ["input" if valid else "missing"]},
        },
    )
    assert check.result["passed"] is valid
    assert ResearchArtifact.objects.filter(kind="report").count() == 1
    if valid:
        exported = native_action(
            owner, "export_data", {"source_cell": str(cell.pk), "format": "jsonl"}
        )
        artifact = ResearchArtifact.objects.get(action=exported)
        with artifact.file.open() as stream:
            assert b'"alpha"' in stream.read()
        assert exported.result["outputs"]["artifact"]["fingerprint"] == artifact.sha256
    assert not ResearchAction.objects.filter(tool="model").exists()
    report = ResearchArtifact.objects.select_related("agent", "action").get(kind="report")
    if tampered:
        data = b'{"passed":true,"rows":999}'
        report.file.save("changed.json", ContentFile(data), save=False)
        report.sha256, report.size = hashlib.sha256(data).hexdigest(), len(data)
        report.save()
        with pytest.raises(InputValidationError, match="differs"):
            research_acceptance.verify_report(owner, report)
    else:
        for _ in range(2):
            result = research_acceptance.verify_report(owner, report)
            assert result["accepted"] and result["report"]["passed"] is valid
    assert not fake_llm.unscripted


@pytest.mark.parametrize("outcome", ["completed", "cancelled", "page_limit"])
def test_native_research_import_survives_duplicate_delivery(fake_llm, slept, outcome):
    project, user, credential, vendor = configured_import_flow(fake_llm)
    vendor.page_size = 1 if outcome == "page_limit" else None
    owner, _ = independent_owner(project=project, user=user, credential=credential)
    action = native_action(
        owner,
        "import_traces",
        {"connector": str(credential.pk), "max_pages": 1 if outcome == "page_limit" else 100},
    )
    sync = ConnectorSyncRun.objects.get(pk=action.result["id"])
    if outcome == "cancelled":
        research_tools.stop_work(owner)
    for _ in range(8):
        sync_connector_chunk(str(credential.pk), str(sync.pk))
        sync.refresh_from_db()
        if sync.status != "queued":
            break
    assert sync.status == ("failed" if outcome == "page_limit" else outcome), sync.error
    calls = len(vendor.requests)
    sync_connector_chunk(str(credential.pk), str(sync.pk))
    assert len(vendor.requests) == calls
    observed = experiment_native.observe(action)
    assert bool(observed["outputs"]) == (outcome == "completed")
    assert ConnectorSyncRun.objects.filter(credential=credential).count() == 1
    if outcome == "completed":
        assert stored_spans(project)
        credential.refresh_from_db()
        assert credential.sync_cursor == {}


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


def independent_owner(*, project=None, user=None, credential=None):
    user = user or make_user()
    project = project or make_project(member=user)
    dataset = Dataset.objects.create(project=project, name="Inputs")
    land.land_rows(dataset, [{"input": "alpha", "label": 1}, {"input": "beta", "label": 0}])
    dataset.refresh_from_db()
    cell = dataset.active_cell
    owner = research.initialize(
        project,
        user=user,
        request_key="native-owner",
        objective="Retain verified outputs",
        task={"deliverable": "Verified outputs"},
        context_roots=[f"cell:{cell.pk}"],
        budget={},
        execution_mandate=execution_mandates.admission(
            roots=[f"cell:{cell.pk}"],
            sources=[execution_mandates.connector_source(project, credential.pk)]
            if credential
            else [],
        ),
    )
    return owner, cell


def native_action(owner, operation, arguments, key=None):
    action = research.claim(
        owner.agents.get(parent=None),
        key or operation,
        "platform",
        {"name": operation, "arguments": arguments},
    )
    research.complete(action, research_tools.invoke(action), cost=0)
    action.refresh_from_db()
    return action


def configured_import_flow(fake_llm):
    vendor = LangfuseAPI(host="https://cloud.langfuse.com")
    vendor.record(*support_desk_trace(timezone.now() - timedelta(hours=1)))
    fake_llm.network.vendors.append(vendor)
    user = make_user()
    project = make_project(member=user)
    credential = make_connector(
        "langfuse", project=project, base_url=vendor.host, api_secret="sk", lookback_days=1
    )
    return project, user, credential, vendor


def imported_source(fake_llm):
    project, user, credential, vendor = configured_import_flow(fake_llm)
    owner, cell = independent_owner(project=project, user=user, credential=credential)
    action = native_action(
        owner, "import_traces", {"connector": str(credential.pk), "max_pages": 100}
    )
    sync = ConnectorSyncRun.objects.get(pk=action.result["id"])
    for _ in range(8):
        sync_connector_chunk(str(credential.pk), str(sync.pk))
        sync.refresh_from_db()
        if sync.status != "queued":
            break
    assert sync.status == "completed", sync.error
    return owner, cell, sync, credential, vendor


@pytest.mark.parametrize("committed", [False, True])
def test_research_stop_fences_and_accounts_an_unacknowledged_import(
    fake_llm, settings, scripted, committed
):
    import httpx

    from overbae.api.serializers import ConnectorSyncRunSerializer
    from overbae.services.mcp.resources import connector_resource_payload

    project, user, credential, vendor = configured_import_flow(fake_llm)
    owner, _ = independent_owner(project=project, user=user, credential=credential)
    action = native_action(owner, "import_traces", {"connector": str(credential.pk)})
    sync = ConnectorSyncRun.objects.get(pk=action.result["id"])
    upstream, failed = settings.OTEL_URL, True
    settings.OTEL_URL = "https://research-collector-ack.test"

    def forward(call):
        publication = call.path.endswith("/PublishTraceImport")
        if publication and failed and not committed:
            raise httpx.ReadTimeout("Publication reply unavailable")
        response = httpx.post(upstream + call.path, content=call.body, headers=call.headers)
        if publication and failed:
            raise httpx.ReadTimeout("Reply lost after commit")
        return response.status_code, {"content-type": "application/json"}, response.content

    proxy = scripted(settings.OTEL_URL).then(forward)
    sync_connector_chunk(str(credential.pk), str(sync.pk))
    sync.refresh_from_db()
    publication = dict(sync.result["publication"])
    serialized = ConnectorSyncRunSerializer(sync).data
    assert serialized["counts_status"] == "pending_readback"
    assert serialized["spans_created"] is serialized["traces_seen"] is None
    resource = connector_resource_payload(
        project, credential, f"overmind://connectors/{credential.pk}"
    )
    assert resource["sync_runs"][0]["spans_created"] is None
    expected_spans = len(stored_spans(project))
    assert bool(expected_spans) == committed
    vendor_calls, collector_calls = len(vendor.requests), len(proxy.calls)
    failed = False
    research_tools.stop_work(owner)
    sync.refresh_from_db()
    assert sync.status == "cancelled" and sync.counts_status == "observed"
    assert sync.spans_created == expected_spans
    research_tools.stop_work(owner)
    sync_connector_chunk(str(credential.pk), str(sync.pk))
    sync.refresh_from_db()
    assert sync.spans_created == expected_spans and len(vendor.requests) == vendor_calls
    calls = [
        call for call in proxy.calls[collector_calls:] if call.path.endswith("/PublishTraceImport")
    ]
    assert calls and all(
        call.json["cancel"]
        and call.json["requestKey"] == publication["request_key"]
        and call.json["fingerprint"] == publication["fingerprint"]
        for call in calls
    )


def test_independent_research_delegates_narrowed_workshop_without_regranting():
    owner, cell = independent_owner()
    retained = deepcopy(owner.execution_mandate), owner.mandate_fingerprint
    narrowed = execution_mandates.intersect(
        owner.execution_mandate,
        execution_mandates.admission(
            roots=[f"cell:{cell.pk}"], families=["read", "author", "prepare"]
        ),
        parent_assignment=owner,
    )
    task = lifecycle.start(
        lifecycle.NativeGrant(
            owner.project, owner.created_by, parent_assignment=owner, execution_mandate=narrowed
        ),
        StartTask(
            dataset=cell.dataset_id, objective="Prepare source data", request_key="native-workshop"
        ),
    )
    assert workshop_agent.pinned(task)[0].pk == cell.pk
    owner.refresh_from_db()
    assert (owner.execution_mandate, owner.mandate_fingerprint) == retained
    research.stop(owner)
    with pytest.raises(DatasetError):
        lifecycle.source(task, cell)
    assert not DatasetPipelineRun.objects.filter(dataset=cell.dataset).exists()


def test_import_requires_connector_admission_before_a_native_request(fake_llm):
    project, user, credential, vendor = configured_import_flow(fake_llm)
    owner, _ = independent_owner(project=project, user=user)
    with pytest.raises(InputValidationError):
        native_action(owner, "import_traces", {"connector": str(credential.pk)})
    assert not ConnectorSyncRun.objects.filter(credential=credential).exists()
    assert not vendor.requests


@pytest.mark.parametrize("change", ["endpoint", "mapping", "configuration"])
@pytest.mark.parametrize("boundary", ["request", "deferred"])
def test_import_pin_is_rechecked_before_native_requests_and_deferred_fetch(
    fake_llm, change, boundary
):
    project, _, credential, vendor = configured_import_flow(fake_llm)
    grant = execution_mandates.connector_source(project, credential.pk)
    sync = None
    if boundary == "deferred":
        sync = connector_imports.request(
            project,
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
                project,
                connector_id=credential.pk,
                request_key="pinned",
                max_pages=100,
                source_fingerprint=grant["fingerprint"],
            )
        assert not ConnectorSyncRun.objects.filter(credential=credential).exists()
    assert not vendor.requests


def test_completed_import_uses_retained_source_pin_after_connector_changes(fake_llm):
    owner, _, sync, credential, _ = imported_source(fake_llm)
    retained = sync.request["source_fingerprint"]
    credential.base_url = "https://changed.langfuse.invalid"
    credential.capability_mapping = {"source": "trace_name", "names": ["changed"]}
    credential.save(update_fields=["base_url", "capability_mapping"])
    credential.configs.create(version=2, lookback_days=10, effective_from=timezone.now())
    replayed = connector_imports.request(
        owner.project,
        connector_id=credential.pk,
        request_key=sync.request_key,
        max_pages=100,
        source_fingerprint=retained,
    )
    assert replayed.pk == sync.pk
    with pytest.raises(InputValidationError):
        connector_imports.request(
            owner.project,
            connector_id=credential.pk,
            request_key="changed-import",
            max_pages=100,
            source_fingerprint=retained,
        )


@pytest.mark.parametrize("fault", ["membership", "owner_stopped", "deadline"])
def test_queued_connector_import_rechecks_its_owner_before_fetch(fake_llm, fault):
    project, user, credential, vendor = configured_import_flow(fake_llm)
    owner, _ = independent_owner(project=project, user=user, credential=credential)
    action = native_action(owner, "import_traces", {"connector": str(credential.pk)})
    sync = ConnectorSyncRun.objects.get(pk=action.result["id"])
    revoke_native_owner(owner, None, fault)
    for _ in range(2):
        sync_connector_chunk(str(credential.pk), str(sync.pk))
    sync.refresh_from_db()
    assert sync.status == "failed" and not vendor.requests
    if fault == "membership":
        ProjectMembership.objects.create(project=project, user=user)
    assert not stored_spans(project)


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


def revoke_native_owner(owner, parent, reason):
    if reason == "membership":
        ProjectMembership.objects.filter(project=owner.project, user=owner.created_by).delete()
    elif reason == "deadline":
        owner.deadline = timezone.now() - timedelta(seconds=1)
        owner.save(update_fields=["deadline"])
    else:
        with patch("overbae.tasks.research.settle_stop.delay") as propagation:
            research.stop(owner)
        assert propagation.called


def queued_trace_landing(fake_llm):
    from agent_fixtures import select_operation
    from factories import make_span
    from test_agent_orchestration import reply

    from collector import seed_trace_rows
    from overbae.models import ManagedAgent
    from overbae.services import otel_collector
    from overbae.services.agents import runtime, tasks

    user = make_user()
    project = make_project(member=user)
    bot = ManagedAgent.objects.create(
        project=project,
        created_by=user,
        name="Capture",
        goal="Retain signal evidence",
        request_key="capture",
        fingerprint="a" * 64,
    )
    task = tasks.submit(bot, user, text="Capture the source", request_key="capture")
    event_id, trace_id = str(uuid4()), uuid4().hex
    make_span(project, trace_id=trace_id, start_ns=int(timezone.now().timestamp() * 1e9))
    seed_trace_rows(project)
    otel_collector.import_demo_state(
        project.pk,
        [],
        [
            {
                "id": event_id,
                "traceId": trace_id,
                "dedupeKey": event_id,
                "signalType": "tool_errors",
                "severity": "warning",
                "occurredAtMs": int(timezone.now().timestamp() * 1000),
            }
        ],
    )
    select_operation(fake_llm, task, "capture_signal_traces")
    reply(fake_llm, operation="capture_signal_traces", parameters={"signal_event": event_id})
    with patch("overbae.tasks.datasets.land.apply_async"):
        runtime.advance(task.pk)
    action = task.runs.latest("step").action
    assert action.native_state == "running", action.result
    return task, action, DatasetImport.objects.get(pk=action.result["import"])


def revoke_capture(task, reason):
    if reason == "membership":
        ProjectMembership.objects.filter(project=task.project, user=task.created_by).delete()
    else:
        from overbae.services.agents import objectives

        objective = task.objective_record
        objectives.control(
            task.project,
            task.created_by,
            objective.pk,
            "cancel",
            objective.authority_revision,
            "cancel-capture",
        )


def queued_research_partition():
    owner, cell = independent_owner()
    with patch("overbae.tasks.data_partitions.build_plan.delay"):
        action = native_action(
            owner,
            "create_data_partition",
            {
                "source_cell": str(cell.pk),
                "name": "Admitted partition",
                "recipe": {"seed": 7, "fractions": {"train": 0.5, "development": 0.5}},
            },
        )
    return owner, None, DataPartitionPlan.objects.get(request_key=f"research:{action.pk}")


def queued_workshop_partition():
    owner, cell = independent_owner()
    task = lifecycle.start(
        lifecycle.NativeGrant(
            owner.project,
            owner.created_by,
            parent_assignment=owner,
            execution_mandate=owner.execution_mandate,
        ),
        StartTask(
            dataset=cell.dataset_id,
            objective="Partition admitted input",
            request_key="partition-owner",
        ),
    )
    plan = partition_plans.request_plan(
        owner.project,
        name="Workshop partition",
        request_key=f"workshop:{task.pk}:0",
        source_cell=cell,
        recipe={"seed": 7, "fractions": {"train": 0.5, "development": 0.5}},
    )
    return owner, None, plan


@pytest.mark.covers("authentication")
@pytest.mark.parametrize("reason", ["membership", "cancel"])
@pytest.mark.parametrize("boundary", ["queued", "publication"])
def test_native_landing_rechecks_owner_before_read_and_publication(fake_llm, reason, boundary):
    task, _, landing = queued_trace_landing(fake_llm)

    def execute():
        return imports.execute(str(landing.pk), landing.inputs)

    if boundary == "queued":
        revoke_capture(task, reason)
        execute()
    else:
        with native_publication_barrier(execute, DatasetImport._meta.db_table):
            revoke_capture(task, reason)
    landing.refresh_from_db()
    assert landing.state == "blocked" and landing.failure_code == "permission_denied"
    assert not landing.dataset.cells.exists()
    assert landing.owner is None and landing.lease_until is None
    execute()
    assert not landing.dataset.cells.exists()


@pytest.mark.covers("authentication")
@pytest.mark.parametrize("reason", ["membership", "deadline", "owner_stopped"])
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
@pytest.mark.parametrize("corruption", ["action", "traces", "input_pin", "grant"])
def test_native_landing_rejects_changed_retained_source(fake_llm, corruption):
    task, action, landing = queued_trace_landing(fake_llm)
    if corruption == "action":
        landing.inputs["agent_action"] = str(uuid4())
        landing.save(update_fields=["inputs"])
    elif corruption == "traces":
        landing.inputs["source"]["traces"]["trace_ids"].append("unadmitted-trace")
        landing.save(update_fields=["inputs"])
    elif corruption == "input_pin":
        action.result["source_fingerprint"] = "f" * 64
        action.save(update_fields=["result"])
    else:
        task.grant["operations"] = ["read_project_records"]
        task.save(update_fields=["grant"])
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
