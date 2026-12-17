import json
from uuid import uuid4

import pytest
from agent_fixtures import decision_response, select_operation
from conftest import frozen_dataset
from django.utils import timezone
from mcp_fixtures import call_tool, mcp_context

from overbae.core.errors import InputValidationError
from overbae.models import AgentTask
from overbae.services import graph_memory, otel_collector, platform_operations
from overbae.services.agents import context, objectives, plans, receipts, runtime, tasks
from overbae.services.platform_operations.contracts import Caller

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


def task_context(**kwargs):
    ctx = mcp_context(["read", "write"])
    task = tasks.submit_request(
        ctx.project,
        ctx.user,
        text="Investigate available evidence",
        request_key="context",
        **kwargs,
    )
    return ctx, task, Caller(ctx.project, task.event.created_at, task=task)


def test_compacted_inputs_reopen_completely_and_stale_context_handles_are_rejected():
    ctx, task, caller = task_context()
    for number in range(8):
        objectives.record_input(
            task.objective_record,
            task=task,
            key=f"input-{number}",
            kind="input_received",
            payload={"text": f"Observation {number}: " + "evidence " * 500},
        )
    packet = runtime.packet(task, 1800)
    assert packet["inputs"]["offered_ids"] == objectives.offered_inputs(task)["offered_ids"]
    assert packet["inputs"]["high_water"] == max(packet["inputs"]["offered_ids"])
    assert len(json.dumps(packet, ensure_ascii=True).encode()) <= 1800
    args = {**packet["continuation"]["readback"]["parameters"], "section": "inputs", "limit": 500}
    content = ""
    while True:
        page = platform_operations.execute("inspect_task_context", caller, args)
        content += page["content"]
        if page["next_offset"] is None:
            break
        args = {**page["selection"], "offset": page["next_offset"]}
    assert json.loads(content) == objectives.offered_inputs(task)
    task.version += 1
    task.save(update_fields=["version"])
    with pytest.raises(InputValidationError, match="revision changed"):
        platform_operations.execute("inspect_task_context", caller, args)


def test_procedure_versions_are_discoverable_scoped_and_cannot_serve_as_evidence(fake_llm):
    _, task, caller = task_context()
    catalog = platform_operations.execute(
        "search_tools", caller, {"tool_id": "native:read_procedure"}
    )
    guide = catalog["tools"][0]["procedures"][0]
    arguments = {"id": guide["id"], "fingerprint": guide["fingerprint"]}
    select_operation(fake_llm, task, "read_procedure")
    fake_llm.on(
        lambda request: request.is_agent_turn,
        decision_response(operation="read_procedure", parameters=arguments),
    )
    runtime.advance(task.pk)
    action = task.runs.latest("step").action
    assert action.state == "succeeded", action.result
    assert context.loaded_procedures(caller) == [arguments]
    with pytest.raises(InputValidationError):
        receipts.evidence_source(task, action)
    with pytest.raises(InputValidationError):
        platform_operations.execute("read_procedure", caller, {**arguments, "id": "../../private"})
    task.grant = {**task.grant, "operations": ["inspect_workload"]}
    with pytest.raises(InputValidationError):
        platform_operations.execute("read_procedure", caller, arguments)


def test_stale_context_receipt_does_not_prevent_the_next_decision_packet(fake_llm):
    _, task, _ = task_context()
    select_operation(fake_llm, task, "inspect_task_context")
    arguments = {**context.versions(task), "section": "inputs"}
    fake_llm.on(
        lambda request: request.is_agent_turn,
        decision_response(operation="inspect_task_context", parameters=arguments),
    )
    runtime.advance(task.pk)
    action = task.runs.latest("step").action
    assert action.state == "succeeded", action.result
    objectives.record_input(
        task.objective_record,
        task=task,
        key="new-evidence",
        kind="input_received",
        payload={"text": "New information changes the offered input section"},
    )
    packet = runtime.packet(task)
    retained = next(item for item in packet["actions"] if item["id"] == str(action.pk))
    assert retained["result"]["unavailable"]
    assert len(packet["inputs"]["offered_ids"]) == 2


def test_context_progress_tracks_evidence_and_pages_instead_of_read_width(fake_llm):
    _, task, _ = task_context()

    def read(**selection):
        fake_llm.on(
            lambda request: request.is_agent_turn,
            decision_response(
                operation="inspect_task_context",
                parameters={**context.versions(task), "section": "inputs", **selection},
            ),
        )
        runtime.advance(task.pk)
        action = task.runs.latest("step").action
        assert action.state == "succeeded", action.result
        return action

    first = read(limit=4000)
    repeated = read(limit=8000, fingerprint=first.result["fingerprint"])
    assert repeated.retained["observation"]["previous"] == str(first.pk)
    objectives.record_input(
        task.objective_record,
        task=task,
        key="new-context",
        kind="input_received",
        payload={"text": "New measured evidence"},
    )
    changed = read(limit=8000)
    assert "previous" not in changed.retained["observation"]
    page = read(limit=32)
    assert "previous" not in page.retained["observation"]
    next_page = read(
        limit=32, offset=page.result["next_offset"], fingerprint=page.result["fingerprint"]
    )
    assert "previous" not in next_page.retained["observation"]


def test_local_mcp_source_binding_is_scoped_and_is_part_of_request_identity():
    ctx = mcp_context(["read", "write"])
    cell = frozen_dataset(ctx.project).active_cell
    payload = {
        "operation": "submit",
        "text": "Assess these cases",
        "request_key": "bound",
        "sources": [f"cell:{cell.pk}"],
    }
    first = call_tool("overmind_task", payload, ctx)
    assert not first.isError, first
    repeated = call_tool("overmind_task", payload, ctx)
    assert (
        repeated.structuredContent["objective"]["id"] == first.structuredContent["objective"]["id"]
    )
    changed = call_tool("overmind_task", {**payload, "sources": []}, ctx)
    assert changed.isError
    foreign = call_tool("overmind_task", payload, mcp_context(["read", "write"]))
    assert foreign.isError
    for reference in ("", "cell:not-a-uuid", "cell:" + "x" * 600):
        invalid = call_tool(
            "overmind_task", {**payload, "request_key": "invalid", "sources": [reference]}, ctx
        )
        assert invalid.isError


@pytest.mark.parametrize("mixed", [False, True])
def test_native_source_bindings_admit_exact_collector_sources_with_their_own_read_grants(
    trace_collector, mixed
):
    ctx = mcp_context(["read", "write"])
    trace_id, span_id = uuid4().hex, uuid4().hex[:16]
    other_span = uuid4().hex[:16]
    stamp = int(timezone.now().timestamp() * 1_000_000_000)
    otel_collector.ingest_spans(
        ctx.project.pk,
        [
            {
                "trace_id": trace_id,
                "span_id": identity,
                "name": "Read source",
                "service_name": "source-binding",
                "start_time_ns": stamp,
                "end_time_ns": stamp + 1000,
            }
            for identity in (span_id, other_span)
        ],
    )
    sources = [f"trace:{trace_id}", f"observed_span:{trace_id}/{span_id}"]
    operations = ["inspect_trace_evidence"]
    if mixed:
        sources.append(f"cell:{frozen_dataset(ctx.project).active_cell.pk}")
        operations.append("read_project_records")
    args = {
        "operation": "submit",
        "text": "Inspect the bound evidence",
        "request_key": "native-sources",
        "sources": sources,
        "operations": operations,
    }
    first = call_tool("overmind_task", args, ctx)
    assert not first.isError, first
    task = AgentTask.objects.get(objective_record_id=first.structuredContent["objective"]["id"])
    caller = Caller(ctx.project, task.event.created_at, task=task)
    bound = runtime.packet(task)["source_bindings"]
    assert {entry["reference"] for entry in bound} == set(sources)
    for entry in bound:
        assert not entry.get("unavailable")
        readback = entry["readback"]
        result = platform_operations.execute(readback["operation"], caller, readback["parameters"])
        if entry["reference"].startswith(("trace:", "observed_span:")):
            assert result["trace_id"] == trace_id
            if entry["reference"].startswith("observed_span:"):
                assert result["span_id"] == span_id and result["spans"] == 1
            else:
                assert result["spans"] == 2
        else:
            assert result["records"][0]["reference"] == entry["reference"]
    repeated = call_tool("overmind_task", args, ctx)
    assert repeated.structuredContent["objective"]["id"] == str(task.objective_record_id)
    changed = call_tool("overmind_task", {**args, "sources": sources[:1]}, ctx)
    assert changed.isError
    assert call_tool("overmind_task", args, mcp_context(["read", "write"])).isError
    for reference in (
        f"trace:{uuid4().hex}",
        f"observed_span:{uuid4().hex}/{span_id}",
        "unknown:id",
    ):
        rejected = call_tool(
            "overmind_task", {**args, "request_key": reference, "sources": [reference]}, ctx
        )
        assert rejected.isError
    denied = call_tool(
        "overmind_task",
        {**args, "request_key": "denied", "operations": ["read_project_records"]},
        ctx,
    )
    assert denied.isError
    task.grant = {**task.grant, "operations": []}
    task.save(update_fields=["grant"])
    unavailable = context.section(caller, "assignment")["source_bindings"]
    assert all(item["unavailable"] for item in unavailable)
    assert {item["reference"] for item in unavailable} == set(sources)


def test_bound_source_outage_is_explicit_and_rechecked_once_per_packet(settings, scripted):
    ctx = mcp_context(["read", "write"])
    trace_id, span_id = uuid4().hex, uuid4().hex[:16]
    settings.OTEL_URL = "https://bound-source.test"
    source = scripted(settings.OTEL_URL).reply(
        200,
        json_body={"rows": [{"span": {"traceId": trace_id, "spanId": span_id}}], "totalCount": 1},
    )
    args = {
        "operation": "submit",
        "text": "Inspect the bound source",
        "request_key": "bound-source",
        "sources": [f"trace:{trace_id}"],
        "operations": ["inspect_trace_evidence"],
    }
    first = call_tool("overmind_task", args, ctx)
    assert not first.isError, first
    task = AgentTask.objects.get(objective_record_id=first.structuredContent["objective"]["id"])
    assert len(source.calls) == 1
    source.reply(503)
    packet = runtime.packet(task)
    assert len(source.calls) == 3
    (binding,) = packet["source_bindings"]
    assert binding["unavailable"] and binding["retryable"]
    assert packet["memory"] == [] and packet["prior_artifacts"] == []
    failed = call_tool("overmind_task", {**args, "request_key": "during-outage"}, ctx)
    assert failed.isError
    assert failed.structuredContent["error"]["code"] == "source_read_failed"
    assert failed.structuredContent["error"]["retryable"]
    assert not AgentTask.objects.filter(request_key="during-outage").exists()
    source.reply(200, json_body={"rows": [{"span": {"traceId": trace_id, "spanId": span_id}}]})
    before = len(source.calls)
    recovered = runtime.packet(task)
    assert len(source.calls) == before + 1
    assert "unavailable" not in recovered["source_bindings"][0]


def test_record_binding_uses_the_readers_canonical_identity():
    ctx = mcp_context(["read", "write"])
    cell = frozen_dataset(ctx.project).active_cell
    _, task, caller = task_context()
    own = frozen_dataset(task.project).active_cell
    assert context.validated_sources(caller, [f"cell:{str(own.pk).upper()}"]) == [f"cell:{own.pk}"]
    with pytest.raises(InputValidationError):
        context.validated_sources(caller, [f"cell:{str(cell.pk).upper()}"])


def test_nested_receipt_binding_rechecks_the_originating_read_grant(fake_llm):
    _, task, caller = task_context()
    frozen_dataset(task.project)
    plans.update_assignments(
        task,
        expected_revision=0,
        obligations=[
            {
                "key": "evidence",
                "description": "Read project records",
                "required": False,
                "output_kind": "read",
                "operation": "read_project_records",
                "validity": "revalidate",
            }
        ],
        reason="Read project records",
        cause="plan",
    )
    select_operation(fake_llm, task, "read_project_records")
    for operation, parameters in [
        ("read_project_records", {"kind": "dataset"}),
        ("inspect_receipt", None),
    ]:
        if parameters is None:
            parameters = {"action": str(task.runs.latest("step").action.pk)}
        select_operation(fake_llm, task, operation)
        fake_llm.on(
            lambda request: request.is_agent_turn,
            decision_response(operation=operation, parameters=parameters),
        )
        runtime.advance(task.pk)
        action = task.runs.latest("step").action
        assert action.state == "succeeded", action.result
    reference = f"action:{action.pk}"
    assert context.validated_sources(caller, [reference]) == [reference]
    task.grant = {**task.grant, "operations": ["inspect_receipt"]}
    task.save(update_fields=["grant"])
    with pytest.raises(InputValidationError):
        context.validated_sources(caller, [reference])


def test_long_goal_remains_readable_after_its_input_is_acknowledged(fake_llm):
    ctx = mcp_context(["read", "write"])
    goal = (
        "Investigate these observations. " * 200
        + "Retain a report containing every source reference."
    )
    task = tasks.submit_request(ctx.project, ctx.user, text=goal, request_key="long-goal")
    caller = Caller(ctx.project, task.event.created_at, task=task)
    fake_llm.on(
        lambda request: request.is_agent_turn,
        decision_response(
            operation="inspect_task_context",
            parameters={**context.versions(task), "section": "goal"},
            handled_inputs=objectives.offered_inputs(task)["offered_ids"],
        ),
    )
    runtime.advance(task.pk)
    assert task.runs.latest("step").action.state == "succeeded"
    packet = runtime.packet(task, 1800)
    assert packet["inputs"]["offered_ids"] == []
    parameters = {**packet["continuation"]["readback"]["parameters"], "section": "goal"}
    chunks = []
    while True:
        page = platform_operations.execute("inspect_task_context", caller, parameters)
        chunks.append(page["content"])
        if page["next_offset"] is None:
            break
        parameters = {**page["selection"], "offset": page["next_offset"]}
    assert json.loads("".join(chunks))["objective"] == goal


def test_entity_memory_preserves_competing_claims_and_excludes_changed_evidence():
    ctx = mcp_context(["read", "write"])
    dataset = frozen_dataset(ctx.project)
    ref = f"cell:{dataset.active_cell.pk}"
    node = graph_memory.observed_nodes(ctx.project, [ref])[ref]
    for number, claim in enumerate(
        ("The cases may support a classifier", "The cases may require more coverage")
    ):
        graph_memory.publish(
            ctx.project,
            ctx.user,
            subject=ref,
            claim=claim,
            limitations="Unverified interpretation",
            evidence=[{"reference": ref, "fingerprint": node.fingerprint}],
            request_key=f"claim-{number}",
        )
    task = tasks.submit_request(
        ctx.project,
        ctx.user,
        text="Inspect the suitability of the data",
        request_key="memory",
        sources=[ref],
    )
    caller = Caller(ctx.project, task.event.created_at, task=task)
    offers = context.recall(caller)
    assert len(offers) == 2
    assert all(item["status"] == "current" and item["kind"] == "interpretation" for item in offers)
    assert len({item["claim"] for item in offers}) == 2
    cell = dataset.active_cell
    cell.title = "Changed source metadata"
    cell.save(update_fields=["title"])
    assert context.recall(caller) == []


def test_successor_context_reopens_pending_effect_without_restoring_old_authority(fake_llm):
    from datetime import timedelta

    from django.utils import timezone
    from test_agent_native_lifecycle import admitted_partition

    from overbae.models import AgentTask

    prior, action, partition = admitted_partition(fake_llm)
    prior.deadline = timezone.now() - timedelta(seconds=1)
    prior.save(update_fields=["deadline"])
    tasks.expire_episode(prior)
    prior.refresh_from_db()
    assert prior.result["continuation"]["task"] == str(prior.pk)
    event = objectives.record_input(
        prior.objective_record,
        task=prior,
        key="continue-context",
        kind="input_received",
        payload={"text": "Inspect the outstanding work"},
    )
    successor = objectives.admit_episode(prior.objective_record, input_event=event)
    assert isinstance(successor, AgentTask) and successor.pk != prior.pk
    caller = Caller(successor.project, successor.event.created_at, task=successor)
    packet = runtime.packet(successor, 1800)
    page = platform_operations.execute(
        "inspect_task_context",
        caller,
        {
            **packet["continuation"]["readback"]["parameters"],
            "section": "pending_native",
        },
    )
    pending = json.loads(page["content"])
    assert [item["action"] for item in pending["items"]] == [str(action.pk)]
    assert str(partition.pk) in page["content"]
    assert packet["continuation"]["task_id"] == str(successor.pk)
    successor.objective_record.authority_revision += 1
    successor.objective_record.save(update_fields=["authority_revision"])
    with pytest.raises(InputValidationError):
        platform_operations.execute("inspect_task_context", caller, page["selection"])


def test_exact_artifact_read_does_not_inspect_unrelated_artifact_storage():
    import hashlib

    from django.core.files.base import ContentFile
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from overbae.models import AgentAction, AgentArtifact

    ctx, task, _ = task_context()
    action = AgentAction.objects.create(
        run=runtime.claim(task.pk),
        operation="execute_workspace",
        state="succeeded",
        native_state="succeeded",
        result={"plan": {"inputs": []}},
    )
    for number in range(30):
        AgentArtifact.objects.create(
            project=ctx.project,
            owner_action=action,
            name=f"missing-{number}",
            kind="report",
            media_type="text/plain",
            file=f"unavailable/{number}",
            sha256="0" * 64,
            size=1,
        )
    content = b"retained result"
    artifact = AgentArtifact(
        project=ctx.project,
        owner_action=action,
        name="available",
        kind="report",
        media_type="text/plain",
        sha256=hashlib.sha256(content).hexdigest(),
        size=len(content),
    )
    artifact.file.save("retained-result.txt", ContentFile(content))
    with CaptureQueriesContext(connection) as queries:
        page = platform_operations.execute(
            "read_project_records",
            Caller(ctx.project, task.event.created_at),
            {"reference": f"agent_artifact:{artifact.pk}"},
        )
    assert [record["reference"] for record in page["records"]] == [f"agent_artifact:{artifact.pk}"]
    assert len(queries) < 20


def test_result_index_reads_only_this_tasks_committed_round_and_keeps_a_continuation(fake_llm):
    ctx, task, caller = task_context()
    fake_llm.on(
        lambda req: req.is_agent_turn,
        decision_response(
            operation="calls",
            calls=[
                {"operation": "search_tools", "parameters": {"query": f"query-{n}"}}
                for n in range(65)
            ],
        ),
    )
    runtime.advance(task.pk)
    packet = runtime.packet(task, 1800)
    index = packet["result_index"]
    assert index["count"] == 65
    args = {**index["readback"]["parameters"], "limit": 100}
    page = platform_operations.execute("inspect_task_context", caller, args)
    content = page["content"]
    while page["next_offset"] is not None:
        page = platform_operations.execute(
            "inspect_task_context", caller, {**page["selection"], "offset": page["next_offset"]}
        )
        content += page["content"]
    assert json.loads(content)[0]["id"] == str(task.runs.earliest("step").action.pk)
    assert page["next_item_offset"] == 1
    assert page["total_items"] == 65
    last = platform_operations.execute(
        "inspect_task_context",
        caller,
        {**index["readback"]["parameters"], "item_offset": 64, "value_path": "/0/id"},
    )
    assert json.loads(last["content"]) == str(task.runs.latest("step").action.pk)
    other = tasks.submit_request(ctx.project, ctx.user, text="Other task", request_key="other-task")
    with pytest.raises(InputValidationError):
        platform_operations.execute(
            "inspect_task_context",
            Caller(ctx.project, other.event.created_at, task=other),
            {**args, **context.versions(other)},
        )


def test_partial_input_read_does_not_authorize_acknowledgement(fake_llm):
    _, task, caller = task_context()
    objectives.record_input(
        task.objective_record,
        task=task,
        key="long",
        kind="input_received",
        payload={"text": "abcdefgh" * 7600},
    )
    packet = runtime.packet(task)
    event = packet["inputs"]["offered_ids"][-1]
    assert event not in packet["inputs"]["delivered_ids"]
    args = {**context.versions(task), "section": "inputs", "input_id": event, "limit": 8000}
    while True:
        fake_llm.on(
            lambda req: req.is_agent_turn,
            decision_response(operation="inspect_task_context", parameters=args),
        )
        runtime.advance(task.pk)
        action = task.runs.latest("step").action
        assert action.state == "succeeded", action.result
        packet = runtime.packet(task)
        page = packet["actions"][-1]["result"]
        if page["next_offset"] is None:
            assert event in packet["inputs"]["delivered_ids"]
            break
        assert event not in packet["inputs"]["delivered_ids"]
        args = {**page["selection"], "offset": page["next_offset"]}
    assert objectives.pending_inputs(caller.task).filter(pk=event).exists()
    fake_llm.on(
        lambda req: req.is_agent_turn,
        decision_response(operation="inspect_plan", handled_inputs=[event]),
    )
    runtime.advance(task.pk)
    assert not objectives.pending_inputs(task).filter(pk=event).exists()


def test_plan_change_releases_an_unsent_decision_for_immediate_rebuild(fake_llm):
    _, task, _ = task_context()
    first = runtime.claim(task.pk)
    plans.update_assignments(
        task,
        expected_revision=0,
        obligations=[
            {
                "key": "report",
                "description": "Produce an evidence report",
                "output_kind": "artifact",
                "operation": "execute_workspace",
                "validator": "artifact.file.v1",
                "validator_parameters": {"content_kind": "report"},
                "validity": "revalidate",
            }
        ],
        reason="New evidence",
        cause="update",
    )
    assert not runtime.mark_calling(first)
    replacement = runtime.claim(task.pk)
    assert replacement.pk == first.pk and replacement.epoch != first.epoch
    assert replacement.packet["context"]["continuation"]["plan_revision"] == 1
    assert not fake_llm.requests


def test_unsendable_context_does_not_use_a_decision_or_wait_for_a_person(fake_llm):
    _, task, _ = task_context()
    prepared = runtime.reserve_turn(task.pk)
    prepared.packet["context_limit"] = 100
    prepared.lease_until = timezone.now()
    prepared.save(update_fields=["packet", "lease_until"])
    assert runtime.claim(task.pk) is None
    task.refresh_from_db()
    prepared.refresh_from_db()
    assert task.result["reason"] == "context_capacity"
    assert prepared.state == "denied" and prepared.recovery_after is None
    assert task.steps == task.runs.model_decisions().count() == 0
    assert not fake_llm.requests
