import json
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
from agent_fixtures import (
    admit_assignment,
    assignment_definition,
    decision_response,
    plan_decision,
    select_operation,
)
from asgiref.sync import async_to_sync, sync_to_async
from django.utils import timezone
from factories import make_project, make_span, make_user
from rest_framework.test import APIClient

from collector import seed_trace_rows
from overbae.models import (
    AgentChat,
    Dataset,
    DatasetImport,
    FinetuningJob,
    ManagedAgent,
    ProjectMembership,
)
from overbae.services import otel_collector
from overbae.services.agents import objectives, plans, provider_messages, runtime, scheduling, tasks
from overbae.services.datasets import imports

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


def setup():
    user = make_user()
    project = make_project(member=user)
    client = APIClient()
    client.force_authenticate(user)
    response = client.post(
        "/api/agent-chats/", {"project": str(project.pk), "request_key": "chat"}, format="json"
    )
    assert response.status_code == 201, response.data
    return client, AgentChat.objects.get(pk=response.data["id"])


def reply(fake_llm, **decision):
    fake_llm.on(lambda req: req.is_agent_turn, decision_response(**decision))


def test_chat_links_reach_provider_as_typed_references_across_followups():
    _, chat = setup()
    project = chat.project_id
    dataset = Dataset.objects.create(project=chat.project, name="Example")
    group, cell, evaluation = uuid4(), uuid4(), uuid4()
    jobs = [
        FinetuningJob.objects.create(
            project=chat.project,
            dataset=dataset,
            group_id=group,
            request_key=str(uuid4()),
            base_model="base",
            status="succeeded",
        )
        for _ in range(2)
    ]
    task = tasks.send(
        chat,
        text=f"Check [@Example](/datasets/{dataset.pk}?projectId={project}&cell={cell})",
        request_key="first",
    )
    tasks.send(
        chat,
        text=(
            f"Use [@pilot](/training?projectId={project}&groupId={group}) "
            f"and [@test](/evaluations/runs/{evaluation}?projectId={project}) "
            f"ignore [other](/datasets/{uuid4()}?projectId={uuid4()})"
        ),
        request_key="second",
    )
    task.refresh_from_db()
    wire = provider_messages.messages(runtime.decision_packet(task))
    assert sorted(json.loads(wire[1]["content"])["user_mentions"]) == sorted(
        [
            f"dataset:{dataset.pk}",
            f"cell:{cell}",
            f"evaluation_run:{evaluation}",
            *(f"training_run:{job.pk}" for job in jobs),
        ]
    )


def test_direct_bot_receives_mentions_without_chat_history():
    _, chat = setup()
    bot = ManagedAgent.objects.create(
        project=chat.project,
        created_by=chat.created_by,
        name="Evaluator",
        goal="Evaluate",
        request_key="bot",
        fingerprint="a" * 64,
    )
    capability, benchmark, deployed, connector = (uuid4() for _ in range(4))
    project = chat.project_id
    task = tasks.submit(
        bot,
        chat.created_by,
        request_key="direct",
        text=(
            f"[@Evaluator](/bots?projectId={project}&bot={bot.pk}) "
            f"[@capability](/capabilities/{capability}?projectId={project}) "
            f"[@benchmark](/evaluations?projectId={project}&view=sets&evalSet={benchmark}) "
            f"[@model](/inference/{deployed}?projectId={project}) "
            f"[@connection](/integrations?projectId={project}&connector={connector}) "
            f"[@slack](/integrations?projectId={project}&provider=slack)"
        ),
    )
    assert runtime.packet(task)["user_mentions"] == [
        f"bot:{bot.pk}",
        f"capability:{capability}",
        f"evaluation_set:{benchmark}",
        f"deployment:{deployed}",
        f"connector:{connector}",
        "integration:slack",
    ]


def test_chat_retries_and_project_isolation():
    client, chat = setup()
    route = f"/api/agent-chats/{chat.pk}/messages/"
    payload = {"text": "Find the best model", "request_key": "q" * 128}
    first = client.post(route, payload, format="json")
    assert first.status_code == 200, first.data
    repeated = client.post(route, payload, format="json")
    assert repeated.data == first.data
    assert chat.tasks.count() == chat.messages.count() == 1
    assert (
        client.post(route, {**payload, "text": "Another request"}, format="json").status_code == 400
    )
    other, _ = setup()
    assert other.get(f"/api/agent-chats/{chat.pk}/").status_code == 404


@pytest.mark.django_db(transaction=True)
def test_chat_stream_delivers_committed_updates_and_stops_on_revoked_access():
    client, chat = setup()
    path = f"/api/agent-chats/{chat.pk}/live/"
    other, _ = setup()
    assert other.get(path).status_code == 404
    response = client.get(path)
    assert response["Content-Type"] == "text/event-stream"

    async def read():
        async for line in response.streaming_content:
            if line.startswith(b"data: "):
                return json.loads(line[6:])
        pytest.fail("Stream ended before a record arrived")

    async def exercise():
        assert (await read())["record"]["messages"] == []
        await sync_to_async(tasks.send)(chat, text="Check inventory", request_key="stream")
        updated = await read()
        assert updated["record"]["messages"][0]["text"] == "Check inventory"
        await ProjectMembership.objects.filter(project=chat.project_id).adelete()
        assert (await read())["type"] == "unavailable"

    async_to_sync(exercise)()


def test_chat_reports_usage_without_an_implicit_call_limit():
    client, chat = setup()
    task = tasks.send(chat, text="Check the inventory", request_key="read")
    assert runtime.claim(task.pk)
    detail = client.get(f"/api/agent-chats/{chat.pk}/").data["tasks"][0]
    assert detail["result"]["usage"]["call_budget_consumed"] == 1
    assert detail.get("model_call_limit") is None


def test_missing_input_returns_chat_outcome_without_waiting_for_a_reply(fake_llm):
    _, chat = setup()
    task = tasks.send(chat, text="Find the best model", request_key="initial")
    select_operation(fake_llm, task, "report_missing_input")
    reply(fake_llm, operation="report_missing_input", text="Missing workload identity")
    runtime.advance(task.pk)
    runtime.advance(task.pk)
    task.refresh_from_db()
    assert task.state == "failed" and task.result["reason"] == "unmet_prerequisite"
    assert task.result["missing_inputs"][0] == "Missing workload identity"
    assert not task.decisions.exists() and task.runs.count() == 1
    assert chat.messages.filter(role="assistant").count() == 1


def test_finishing_with_unmet_deliverables_returns_a_partial_failure(fake_llm):
    _, chat = setup()
    task = tasks.submit_request(
        chat.project, chat.created_by, text="Produce a benchmark", request_key="unmet"
    )
    select_operation(fake_llm, task, "finish")
    reply(
        fake_llm,
        operation="finish",
        text="The evidence identifies a tool failure.",
        unresolved=["A benchmark and case-level results"],
    )
    runtime.advance(task.pk)
    task.refresh_from_db()
    assert task.state == "failed" and task.result["completion"] == "partial"
    assert task.result["reason"] == "unmet_prerequisite"
    assert task.result["unresolved"] == ["A benchmark and case-level results"]
    assert not task.decisions.exists()


def test_delegation_and_cancel_fence_late_model_result(fake_llm):
    _, chat = setup()
    bot = ManagedAgent.objects.create(
        project=chat.project,
        created_by=chat.created_by,
        name="Evaluator",
        goal="Evaluate models",
        request_key="bot",
        fingerprint="a" * 64,
    )
    root = tasks.send(chat, text="Compare models", request_key="root")
    reply(
        fake_llm,
        **plan_decision(
            root,
            assignment_definition(
                root, bot, key="evaluator", brief="Inspect evaluation capabilities"
            ),
        ),
    )
    runtime.advance(root.pk)
    scheduling.advance(root, cause="release")
    child = root.children.get()
    run = runtime.claim(child.pk)
    assert runtime.mark_calling(run)
    tasks.cancel(chat, root.pk)
    assert not runtime.accept(run, decision_response(operation="finish", text="Too late"), {})
    assert set(chat.tasks.values_list("state", flat=True)) == {"cancelled"}
    assert not chat.messages.filter(text="Too late").exists()


def test_unknown_decision_schedules_one_replacement_without_resubmitting_native_work(fake_llm):
    _, chat = setup()
    task = tasks.send(chat, text="Inspect bots", request_key="root")
    run = runtime.claim(task.pk)
    assert runtime.mark_calling(run)
    run.lease_until = timezone.now() - timedelta(seconds=1)
    run.save(update_fields=["lease_until"])
    runtime.advance(task.pk)
    task.refresh_from_db()
    assert task.state == "queued"
    assert not fake_llm.requests
    assert task.runs.count() == 2
    assert task.runs.latest("step").replacement_of_id == run.pk


def test_lost_decision_reconciles_provider_receipt_without_reissuing_call(fake_llm):
    _, chat = setup()
    task = tasks.send(chat, text="Investigate", request_key="lost")
    run = runtime.claim(task.pk)
    assert runtime.mark_calling(run)
    fake_llm.generations["retained-response"] = 0.014
    run.lease_until = timezone.now() - timedelta(seconds=1)
    run.usage = {"provider_request_id": "retained-response"}
    run.save(update_fields=["lease_until", "usage"])
    from overbae.services.agents import reconciliation

    reconciliation.inspect(task)
    reconciliation.inspect(task)
    task.refresh_from_db()
    run.refresh_from_db()
    assert task.state == "queued"
    assert run.call_metrics["reconciliation"] == {
        "disposition": "provider_acknowledged",
        "provider_request_id": "retained-response",
        "total_cost": 0.014,
    }
    assert task.runs.count() == 2 and not fake_llm.requests
    assert task.activity.filter(kind="provider_reconciliation").count() == 1


def test_delegation_cannot_cross_projects(fake_llm):
    _, chat = setup()
    other = make_project(member=chat.created_by)
    bot = ManagedAgent.objects.create(
        project=other,
        created_by=chat.created_by,
        name="Other",
        goal="Other project",
        request_key="bot",
        fingerprint="a" * 64,
    )
    root = tasks.send(chat, text="Inspect models", request_key="root")
    reply(
        fake_llm,
        **plan_decision(root, assignment_definition(root, bot, key="foreign", brief="Inspect")),
    )
    runtime.advance(root.pk)
    assert not root.children.exists()
    assert root.runs.latest("step").action.state == "failed"


def test_chat_cannot_approve_a_saved_automation():
    client, chat = setup()
    assert (
        client.post(
            f"/api/agent-chats/{chat.pk}/approve/", {"invocation": str(uuid4())}, format="json"
        ).status_code
        == 404
    )


def test_signal_event_runs_without_chat_and_deduplicates(fake_llm):
    from overbae.core.errors import InputValidationError

    user = make_user()
    project = make_project(member=user)
    event = dict(
        source="signal",
        event_key="quality:123",
        objective="Investigate the quality drop",
        payload={"signal": "123"},
    )
    task = tasks.admit(project, user, **event)
    assert task.chat_id is None
    assert tasks.admit(project, user, **event).pk == task.pk
    with pytest.raises(InputValidationError, match="different payload"):
        tasks.admit(project, user, **{**event, "payload": {"signal": "other"}})
    select_operation(fake_llm, task, "report_missing_input")
    reply(
        fake_llm, operation="report_missing_input", text="The workload identifier is unavailable."
    )
    runtime.advance(task.pk)
    task.refresh_from_db()
    assert task.state == "failed" and task.result["reason"] == "unmet_prerequisite"
    assert task.result["missing_inputs"][0] == "The workload identifier is unavailable."
    assert not task.decisions.exists()
    assert not task.messages.exists()
    assert not AgentChat.objects.exists()


def test_retired_response_route_cannot_authorize_or_disclose_a_task():
    client, chat = setup()
    task = tasks.send(chat, text="Inspect", request_key="request")
    endpoint = f"/api/agent-tasks/{task.pk}/responses/"
    assert client.post(endpoint, {}, format="json").status_code == 410
    stranger, _ = setup()
    assert stranger.post(endpoint, {}, format="json").status_code == 404


def test_unknown_decision_recovers_under_the_existing_objective_authority(fake_llm):

    _, chat = setup()
    task = tasks.send(chat, text="Inspect", request_key="recover")
    run = runtime.claim(task.pk)
    assert runtime.mark_calling(run)
    run.lease_until = timezone.now() - timedelta(seconds=1)
    run.save(update_fields=["lease_until"])
    runtime.advance(task.pk)
    task.refresh_from_db()
    assert task.state == "queued"
    tasks.recover(task)
    select_operation(fake_llm, task, "finish")
    reply(fake_llm, operation="finish", text="No automation has run.")
    runtime.advance(task.pk)
    task.refresh_from_db()
    assert task.state == "succeeded"
    run.refresh_from_db()
    assert run.state == "superseded"
    assert task.steps == 2


def test_dependencies_require_accepted_evidence_from_the_same_objective(fake_llm):
    _, chat = setup()
    bot = ManagedAgent.objects.create(
        project=chat.project,
        created_by=chat.created_by,
        name="Analyst",
        goal="Inspect evidence",
        request_key="analyst",
        fingerprint="b" * 64,
    )
    root, unrelated = [
        tasks.submit_request(chat.project, chat.created_by, text=key, request_key=key)
        for key in ["review", "separate"]
    ]
    obligations = {
        key: plans.Obligation(
            key=key,
            description="Read the source inventory",
            output_kind="read",
            operation="read_project_records",
            validity="revalidate",
        )
        for key in ("source", "foreign")
    }
    producer = admit_assignment(
        root,
        assignment_definition(
            root,
            bot,
            key="source",
            brief="Inspect inventory",
            obligation_ids=[{"key": "source", "revision": 1}],
        ),
        obligations=[obligations["source"]],
    )
    admit_assignment(
        unrelated,
        assignment_definition(
            unrelated,
            bot,
            key="foreign",
            brief="Inspect independent inventory",
            obligation_ids=[{"key": "foreign", "revision": 1}],
        ),
        obligations=[obligations["foreign"]],
    )
    for key in ("foreign", "source"):
        consumer = assignment_definition(
            root,
            bot,
            key="consumer",
            brief="Use accepted inventory",
            prerequisites=[
                {
                    "assignment": {"key": key, "revision": 1},
                    "obligation": {"key": key, "revision": 1},
                }
            ],
        )
        reply(fake_llm, **plan_decision(root, consumer))
        runtime.advance(root.pk)
        assert root.runs.latest("step").action.state == (
            "failed" if key == "foreign" else "succeeded"
        )
        assert root.children.count() == 1
    select_operation(fake_llm, producer, "read_project_records")
    reply(fake_llm, operation="read_project_records", parameters={"kind": "dataset"})
    runtime.advance(producer.pk)
    source = producer.runs.latest("step").action
    select_operation(fake_llm, producer, "validate_outputs")
    reply(
        fake_llm,
        operation="validate_outputs",
        nominations=[
            {
                "obligation": {"key": "source", "revision": 1},
                "actions": [str(source.pk)],
            }
        ],
    )
    runtime.advance(producer.pk)
    producer.refresh_from_db()
    assert producer.state == "succeeded"
    assert producer.runs.latest("step").action.state == "succeeded"
    scheduling.advance(root, cause="accepted-output")
    consumer_task = root.children.get(assignment_key="consumer")
    assert str(source.pk) in consumer_task.grant["shared_reads"]


@pytest.mark.covers("privacy")
def test_signal_capture_requires_project_evidence_and_live_authority_at_landing(
    trace_collector, fake_llm
):
    user = make_user()
    project = make_project(member=user)
    bot = ManagedAgent.objects.create(
        project=project,
        created_by=user,
        name="Signal investigator",
        goal="Prepare signal evidence",
        request_key="signals",
        fingerprint="b" * 64,
    )
    task = tasks.submit(bot, user, text="Capture signal evidence", request_key="capture")
    for owner in [make_project(member=user), project]:
        event_id, trace_id = str(uuid4()), uuid4().hex
        make_span(owner, trace_id=trace_id, start_ns=int(timezone.now().timestamp() * 1e9))
        seed_trace_rows(owner)
        otel_collector.import_demo_state(
            owner.pk,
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
        reply(
            fake_llm,
            operation="capture_signal_traces",
            parameters={"signal_event": event_id},
        )
        with patch("overbae.tasks.datasets.land.apply_async"):
            runtime.advance(task.pk)
        if owner != project:
            assert not task.decisions.exists()
            assert task.runs.latest("step").action.state == "failed"
    assert not task.decisions.exists()
    landing = DatasetImport.objects.get(dataset__project=project)
    ProjectMembership.objects.filter(project=project, user=user).delete()
    imports.execute(str(landing.pk), landing.inputs)
    landing.refresh_from_db()
    assert landing.failure_code == "permission_denied"
    assert not landing.dataset.cells.exists()


def test_delegation_waits_for_the_child_without_spending_another_turn(fake_llm):
    _, chat = setup()
    bot = ManagedAgent.objects.create(
        project=chat.project,
        created_by=chat.created_by,
        name="Reader",
        goal="Read",
        request_key="reader",
        fingerprint="r" * 64,
    )
    root = tasks.submit_request(
        chat.project, chat.created_by, text="Investigate", request_key="ask"
    )
    reply(
        fake_llm,
        **plan_decision(root, assignment_definition(root, bot, key="reader", brief="Inspect")),
    )
    runtime.advance(root.pk)
    select_operation(fake_llm, root, "wait")
    reply(
        fake_llm,
        operation="wait",
        handled_inputs=objectives.offered_inputs(root)["offered_ids"],
    )
    runtime.advance(root.pk)
    before = len(fake_llm.requests)
    assert runtime.advance(root.pk)["wait"]
    assert len(fake_llm.requests) == before
    select_operation(fake_llm, root.children.get(), "finish")
    reply(fake_llm, operation="finish", text="Checked")
    runtime.advance(root.children.get().pk)
    runtime.advance(root.pk)
    root.refresh_from_db()
    assert root.state == "succeeded" and root.runs.count() == 3


def test_role_profiles_can_be_reused_by_distinct_scoped_assignments(fake_llm):
    _, chat = setup()
    a, b = [
        ManagedAgent.objects.create(
            project=chat.project,
            created_by=chat.created_by,
            name="Same name",
            goal="Inspect sources",
            request_key=key,
            fingerprint="a" * 64,
        )
        for key in ("one", "two")
    ]
    root = tasks.submit(a, chat.created_by, text="Investigate", request_key="cycle")
    reply(
        fake_llm,
        **plan_decision(root, assignment_definition(root, a, key="self", brief="Investigate")),
    )
    runtime.advance(root.pk)
    assert root.children.get(assignment_key="self").agent_id == a.pk
    reply(
        fake_llm,
        **plan_decision(
            root,
            assignment_definition(
                root,
                b,
                key="reader",
                brief="Inspect evidence",
                decision_allowance=8,
                max_children=1,
            ),
        ),
    )
    runtime.advance(root.pk)
    child = root.children.get(assignment_key="reader")
    reply(
        fake_llm,
        **plan_decision(
            child, assignment_definition(child, a, key="reused-role", brief="Investigate")
        ),
    )
    runtime.advance(child.pk)
    assert child.children.get().agent_id == a.pk


@pytest.mark.parametrize("saved_finish", [True, False])
@pytest.mark.parametrize("exhausted", [True, False])
def test_delivery_after_child_commit_without_wake(fake_llm, saved_finish, exhausted):
    _, chat = setup()
    bot = ManagedAgent.objects.create(
        project=chat.project,
        created_by=chat.created_by,
        name="Inventory",
        goal="Inspect deployments",
        request_key="inventory",
    )
    root = tasks.submit_request(
        chat.project, chat.created_by, text="Inventory serving", request_key="inventory"
    )
    child = admit_assignment(
        root, assignment_definition(root, bot, key="inventory", brief="Inspect deployments")
    )
    select_operation(fake_llm, child, "inspect_deployments")
    reply(fake_llm, operation="inspect_deployments")
    runtime.advance(child.pk)
    source = child.runs.latest("step").action
    select_operation(fake_llm, child, "finish")
    reply(
        fake_llm,
        operation="finish",
        text="Zero deployments in the inventory.",
        evidence_actions=[str(source.pk)],
        limitations=["Traffic outside the gateway is unknown."],
    )
    runtime.advance(child.pk)
    child.refresh_from_db()
    assert child.state == "succeeded"
    decision = decision_response(
        operation="finish",
        text="Verified the inventory",
        evidence_actions=[str(source.pk)],
        limitations=["Traffic outside the gateway is unknown."],
    )
    if saved_finish:
        pending = runtime.claim(root.pk)
        assert runtime.mark_calling(pending)
        assert runtime.accept(pending, decision, {})
    root.wakes.all().delete()
    if exhausted:
        root.grant = {**root.grant, "max_spend_usd": "0"}
        root.save(update_fields=["grant"])
    fake_llm.on(lambda request: request.is_agent_turn, decision)
    before = len(fake_llm.requests)
    for _ in range(2):
        runtime.advance(root.pk)
    root.refresh_from_db()
    assert len(fake_llm.requests) - before == int(not saved_finish and not exhausted)
    if exhausted and not saved_finish:
        assert root.state == "blocked" and root.result["reason"] == "budget"
    else:
        assert root.state == "succeeded", root.result
        assert root.result["evidence"] == [f"action:{source.pk}"]
        assert root.result["limitations"] == ["Traffic outside the gateway is unknown."]
        assert root.activity.filter(kind="finished").count() == 1


@pytest.mark.parametrize("deliverable", ["answer", "artifact"])
def test_direct_delivery_requires_evidence_even_with_a_confident_child(fake_llm, deliverable):
    _, chat = setup()
    bot = ManagedAgent.objects.create(
        project=chat.project,
        created_by=chat.created_by,
        name="Worker",
        goal="Investigate",
        request_key="worker",
    )
    root = tasks.submit_request(
        chat.project,
        chat.created_by,
        text="Check the data",
        request_key="ask",
        deliverable=deliverable,
    )
    obligation = plans.Obligation(
        key="evidence",
        description="Deliver checked source evidence",
        output_kind="read" if deliverable == "answer" else "artifact",
        validity="revalidate",
    )
    child = admit_assignment(
        root,
        assignment_definition(
            root,
            bot,
            key="worker",
            brief="Investigate",
            obligation_ids=[{"key": "evidence", "revision": 1}],
        ),
        obligations=[obligation],
    )
    select_operation(fake_llm, child, "finish")
    reply(fake_llm, operation="finish", text="Done")
    runtime.advance(child.pk)
    child.refresh_from_db()
    assert child.state != "succeeded"
    assert child.runs.latest("step").action.state == "failed"
    runtime.advance(root.pk)
    root.refresh_from_db()
    assert root.state == "waiting" and not root.completed_at
    tasks.stop_task(child)
    runtime.advance(root.pk)
    root.refresh_from_db()
    assert root.state != "succeeded"
    assert root.runs.latest("step").action.state == "failed"


def test_parallel_findings_require_synthesis_and_preserve_uncertainty(fake_llm):
    _, chat = setup()
    root = tasks.submit_request(
        chat.project,
        chat.created_by,
        text="Compare inventory and gateway coverage",
        request_key="compare",
    )
    bot = ManagedAgent.objects.create(
        project=chat.project,
        created_by=chat.created_by,
        name="Auditor",
        goal="Inspect evidence",
        request_key="auditor",
    )
    obligations = [
        plans.Obligation(
            key=key,
            description=f"Read {key}",
            output_kind="read",
            operation="read_project_records",
            argument_constraints={"kind": key},
            validity="revalidate",
        )
        for key in ("deployment", "model")
    ]
    assignments = [
        assignment_definition(
            root,
            bot,
            key=item.key,
            brief=item.description,
            obligation_ids=[{"key": item.key, "revision": 1}],
        )
        for item in obligations
    ]
    reply(fake_llm, **plan_decision(root, *assignments, obligations=obligations))
    runtime.advance(root.pk)
    scheduling.advance(root, cause="release")
    assert root.children.count() == 2
    sources = []
    for child in root.children.order_by("assignment_key"):
        select_operation(fake_llm, child, "read_project_records")
        reply(
            fake_llm,
            operation="read_project_records",
            parameters={"kind": child.assignment_key},
        )
        runtime.advance(child.pk)
        source = child.runs.latest("step").action
        sources.append(f"action:{source.pk}")
        select_operation(fake_llm, child, "finish")
        reply(
            fake_llm,
            operation="finish",
            text=child.objective,
            nominations=[
                {
                    "obligation": {"key": child.assignment_key, "revision": 1},
                    "actions": [str(source.pk)],
                }
            ],
        )
        runtime.advance(child.pk)
        child.refresh_from_db()
        assert child.state == "succeeded", child.result
    root.refresh_from_db()
    assert root.state != "succeeded"
    select_operation(fake_llm, root, "finish")
    reply(
        fake_llm,
        operation="finish",
        text="Both reads cover the project inventory.",
        limitations=["External traffic is unknown."],
    )
    runtime.advance(root.pk)
    root.refresh_from_db()
    assert root.state == "succeeded", root.result
    assert set(root.result["outputs"]["read"]) == set(sources)
    assert root.result["limitations"] == ["External traffic is unknown."]


def test_claimed_caveat_cannot_replace_missing_execution(fake_llm):
    _, chat = setup()
    root = tasks.submit_request(
        chat.project,
        chat.created_by,
        text="Run a benchmark",
        request_key="run",
        deliverable="execution",
    )
    plans.update_assignments(
        root,
        expected_revision=0,
        obligations=[
            {
                "key": "inventory",
                "description": "Inspect deployments",
                "required": False,
                "output_kind": "read",
                "operation": "read_project_records",
                "validity": "revalidate",
            }
        ],
        reason="Inspect deployments",
        cause="plan",
    )
    select_operation(fake_llm, root, "inspect_deployments")
    reply(fake_llm, operation="inspect_deployments")
    runtime.advance(root.pk)
    receipt = root.runs.latest("step").action
    select_operation(fake_llm, root, "finish")
    reply(
        fake_llm,
        operation="finish",
        text="Inspected inventory",
        limitations=["Benchmark was not run"],
    )
    runtime.advance(root.pk)
    assert root.runs.latest("step").action.result["code"] == "missing_evidence"
    select_operation(fake_llm, root, "report_gap")
    reply(
        fake_llm,
        operation="report_gap",
        text="No serving deployment available for the run",
        evidence_actions=[str(receipt.pk)],
    )
    runtime.advance(root.pk)
    root.refresh_from_db()
    assert root.state == "failed" and root.result["evidence"] == [f"action:{receipt.pk}"]


def test_whole_task_delivery_requires_the_agreed_source_operation(fake_llm):
    _, chat = setup()
    root = tasks.submit_request(
        chat.project, chat.created_by, text="Audit the serving inventory", request_key="audit"
    )
    bot = ManagedAgent.objects.create(
        project=chat.project,
        created_by=chat.created_by,
        name="Auditor",
        goal="Audit sources",
        request_key="bot",
    )
    child = admit_assignment(
        root,
        assignment_definition(
            root,
            bot,
            key="audit",
            brief="Read the deployment inventory",
            decision_allowance=5,
            obligation_ids=[{"key": "inventory", "revision": 1}],
        ),
        obligations=[
            plans.Obligation(
                key="inventory",
                description="Read deployment records",
                output_kind="read",
                operation="read_project_records",
                argument_constraints={"kind": "deployment"},
                validity="revalidate",
            )
        ],
    )
    select_operation(fake_llm, child, "discover")
    reply(fake_llm, operation="discover", parameters={"collection": "bots"})
    runtime.advance(child.pk)
    wrong = child.runs.latest("step").action
    select_operation(fake_llm, child, "finish")
    reply(
        fake_llm,
        operation="finish",
        text="Inventory looks fine",
        nominations=[
            {
                "obligation": {"key": "inventory", "revision": 1},
                "actions": [str(wrong.pk)],
            }
        ],
    )
    runtime.advance(child.pk)
    child.refresh_from_db()
    assert child.state != "succeeded"
    assert child.runs.latest("step").action.state == "failed"
    select_operation(fake_llm, child, "read_project_records")
    reply(
        fake_llm,
        operation="read_project_records",
        parameters={"kind": "deployment"},
    )
    runtime.advance(child.pk)
    source = child.runs.latest("step").action
    select_operation(fake_llm, child, "finish")
    reply(
        fake_llm,
        operation="finish",
        text="The inventory is empty.",
        nominations=[
            {
                "obligation": {"key": "inventory", "revision": 1},
                "actions": [str(source.pk)],
            }
        ],
    )
    runtime.advance(child.pk)
    select_operation(fake_llm, root, "finish")
    reply(fake_llm, operation="finish", text="The checked inventory is empty.")
    runtime.advance(root.pk)
    root.refresh_from_db()
    assert root.state == "succeeded", root.result
    assert root.result["outputs"]["read"] == [f"action:{source.pk}"]


def test_handoff_keeps_selected_origin_and_revalidates_the_receiving_grant(fake_llm):
    _, chat = setup()
    root = tasks.submit_request(
        chat.project, chat.created_by, text="Verify the inventory", request_key="inventory-proof"
    )
    bot = ManagedAgent.objects.create(
        project=chat.project,
        created_by=chat.created_by,
        name="Inventory",
        goal="Verify saved records",
        request_key="verifier",
    )
    child = admit_assignment(
        root,
        assignment_definition(
            root, bot, key="inventory", brief="Check inventory", decision_allowance=5
        ),
    )
    select_operation(fake_llm, child, "inspect_deployments")
    reply(fake_llm, operation="inspect_deployments")
    runtime.advance(child.pk)
    source = child.runs.latest("step").action
    select_operation(fake_llm, child, "read_project_records")
    reply(fake_llm, operation="read_project_records", parameters={"kind": "model"})
    runtime.advance(child.pk)
    select_operation(fake_llm, child, "finish")
    reply(
        fake_llm,
        operation="finish",
        text="The project deployment inventory is empty",
        evidence_actions=[str(source.pk)],
    )
    runtime.advance(child.pk)
    child.refresh_from_db()
    assert child.result["evidence"] == [f"action:{source.pk}"]
    grant = root.grant
    root.grant = {**grant, "operations": ["inspect_receipt"]}
    root.save(update_fields=["grant"])
    assert runtime.predecessor_result(child, root) == {"state": "succeeded", "unavailable": True}
    assert child.result["summary"] not in json.dumps(runtime.packet(root))
    root.grant = {**grant, "operations": ["inspect_receipt", "inspect_deployments"]}
    root.save(update_fields=["grant"])
    delivery = runtime.predecessor_result(child, root)
    assert "summary" not in delivery
    assert delivery["sources"] == [{"action": str(source.pk), "operation": "inspect_deployments"}]
    root.grant = grant
    root.save(update_fields=["grant"])
    select_operation(fake_llm, root, "inspect_receipt")
    reply(
        fake_llm,
        operation="inspect_receipt",
        parameters={"action": str(source.pk)},
    )
    runtime.advance(root.pk)
    reopened = root.runs.latest("step").action
    select_operation(fake_llm, root, "finish")
    reply(
        fake_llm,
        operation="finish",
        text="Verified the deployment inventory.",
        evidence_actions=[f"action:{reopened.pk}"],
    )
    runtime.advance(root.pk)
    root.refresh_from_db()
    assert root.result["evidence"] == [f"action:{source.pk}"]


def test_reading_a_tool_definition_cannot_become_domain_evidence(fake_llm):
    _, chat = setup()
    root = tasks.submit_request(
        chat.project, chat.created_by, text="Find the current source", request_key="find-source"
    )
    plans.update_assignments(
        root,
        expected_revision=0,
        obligations=[
            {
                "key": "source",
                "description": "Find the current source",
                "required": False,
                "output_kind": "read",
                "operation": "read_project_records",
                "validity": "revalidate",
            }
        ],
        reason="Find the current source",
        cause="plan",
    )
    select_operation(fake_llm, root, "search_tools")
    reply(fake_llm, operation="search_tools", parameters={"query": "checkpoint"})
    runtime.advance(root.pk)
    lookup = root.runs.latest("step").action
    select_operation(fake_llm, root, "inspect_receipt")
    reply(
        fake_llm,
        operation="inspect_receipt",
        parameters={"action": str(lookup.pk)},
    )
    runtime.advance(root.pk)
    wrapped = root.runs.latest("step").action
    assert wrapped.state == "succeeded"
    select_operation(fake_llm, root, "report_gap")
    reply(
        fake_llm,
        operation="report_gap",
        text="No accessible checkpoint",
        evidence_actions=[str(wrapped.pk)],
    )
    runtime.advance(root.pk)
    assert root.runs.latest("step").action.state == "failed"
    select_operation(fake_llm, root, "finish")
    reply(fake_llm, operation="finish", text="I found a tool definition.")
    runtime.advance(root.pk)
    root.refresh_from_db()
    assert root.result["evidence"] == []


def test_repeated_catalogue_reads_remain_observations_without_claiming_a_product_gap(fake_llm):
    _, chat = setup()
    root = tasks.submit_request(
        chat.project, chat.created_by, text="Inspect inventory", request_key="no-progress"
    )
    reply(fake_llm, operation="search_tools", parameters={"query": "checkpoint"})
    for _ in range(3):
        runtime.advance(root.pk)
    root.refresh_from_db()
    assert root.state not in tasks.TERMINAL and "read_recovery" in runtime.packet(root)
    runtime.advance(root.pk)
    root.refresh_from_db()
    assert root.state not in tasks.STOPPED
    assert "read_recovery" in runtime.packet(root)
    reply(fake_llm, operation="inspect_plan")
    runtime.advance(root.pk)
    assert root.runs.latest("step").action.state == "succeeded"


@pytest.mark.parametrize("changed_plan", [False, True])
def test_unchanged_plan_reads_use_shared_progress_detection(fake_llm, changed_plan):
    _, chat = setup()
    root = tasks.submit_request(
        chat.project, chat.created_by, text="Inspect project evidence", request_key="plan-reads"
    )
    reply(fake_llm, operation="inspect_plan")
    for _ in range(3):
        runtime.advance(root.pk)
    root.refresh_from_db()
    assert "read_recovery" in runtime.packet(root)
    if changed_plan:
        bot = ManagedAgent.objects.create(
            project=chat.project,
            created_by=chat.created_by,
            name="Reviewer",
            goal="Inspect evidence",
            request_key="reviewer",
            fingerprint="a" * 64,
        )
        plans.update_assignments(
            root,
            expected_revision=plans.snapshot(root).revision,
            assignments=[assignment_definition(root, bot, key="review", brief="Inspect evidence")],
            reason="New work became available",
            cause="new-work",
        )
    runtime.advance(root.pk)
    root.refresh_from_db()
    if changed_plan:
        assert root.state not in tasks.TERMINAL
        assert "read_recovery" not in runtime.packet(root)
    else:
        assert root.state not in tasks.STOPPED
        assert "read_recovery" in runtime.packet(root)


@pytest.mark.parametrize("relay", ["finish", "report_gap"])
def test_lead_reads_objective_receipts_while_unrelated_specialists_remain_scoped(fake_llm, relay):
    _, chat = setup()
    agents = [
        ManagedAgent.objects.create(
            project=chat.project,
            created_by=chat.created_by,
            name=name,
            goal="Verify inventory",
            request_key=name,
        )
        for name in ("Planner", "Reader")
    ]
    root = tasks.submit_request(
        chat.project, chat.created_by, text="Verify serving inventory", request_key="grandchild"
    )
    parent = root
    for index, bot in enumerate(agents):
        child = admit_assignment(
            parent,
            assignment_definition(
                parent,
                bot,
                key=f"reader-{index}",
                brief="Verify serving inventory",
                decision_allowance=12 if index == 0 else 5,
                max_children=1 if index == 0 else 0,
            ),
        )
        parent = child
    leaf = parent
    select_operation(fake_llm, leaf, "read_project_records")
    reply(
        fake_llm,
        operation="read_project_records",
        parameters={"kind": "deployment"},
    )
    runtime.advance(leaf.pk)
    unrelated = leaf.runs.latest("step").action
    select_operation(fake_llm, leaf, "inspect_deployments")
    reply(fake_llm, operation="inspect_deployments")
    runtime.advance(leaf.pk)
    source = leaf.runs.latest("step").action
    for task in (leaf, leaf.parent):
        select_operation(fake_llm, task, "finish" if task.pk == leaf.pk else relay)
        reply(
            fake_llm,
            operation="finish" if task.pk == leaf.pk else relay,
            text="Inventory verified.",
            evidence_actions=[str(source.pk)],
        )
        runtime.advance(task.pk)
        task.refresh_from_db()
        assert task.result["evidence"] == [f"action:{source.pk}"]
    if relay == "report_gap":
        sources = runtime.predecessor_result(leaf.parent, root)["sources"]
        assert any(row["action"] == str(source.pk) and row["cited"] for row in sources)
    select_operation(fake_llm, root, "inspect_receipt")
    reply(
        fake_llm,
        operation="inspect_receipt",
        parameters={"action": str(unrelated.pk)},
    )
    runtime.advance(root.pk)
    assert root.runs.latest("step").action.result["id"] == str(unrelated.pk)
    select_operation(fake_llm, root, "inspect_receipt")
    reply(
        fake_llm,
        operation="inspect_receipt",
        parameters={"action": f"action:{source.pk}"},
    )
    runtime.advance(root.pk)
    assert root.runs.latest("step").action.result["id"] == str(source.pk)
    outsider = admit_assignment(
        root, assignment_definition(root, agents[1], key="unrelated", brief="A separate assignment")
    )
    select_operation(fake_llm, outsider, "inspect_receipt")
    reply(
        fake_llm,
        operation="inspect_receipt",
        parameters={"action": str(source.pk)},
    )
    runtime.advance(outsider.pk)
    assert outsider.runs.latest("step").action.state == "failed"


@pytest.mark.parametrize("recover", [True, False])
def test_alternating_unchanged_reads_prompt_one_recovery_decision(fake_llm, recover):
    user = make_user()
    project = make_project(member=user)
    root = tasks.submit_request(
        project, user, text="Inspect deployment inventory", request_key="inventory"
    )
    bot = ManagedAgent.objects.create(
        project=project,
        created_by=user,
        name="Inventory",
        goal="Inspect inventory",
        request_key="bot",
        fingerprint="a" * 64,
    )
    task = admit_assignment(
        root,
        assignment_definition(
            root,
            bot,
            key="inventory",
            brief="Inspect deployments",
            decision_allowance=8,
            obligation_ids=[{"key": "criteria", "revision": 1}],
        ),
        obligations=[
            plans.Obligation(
                key="criteria",
                description="Publish verified criteria",
                output_kind="artifact",
                operation="publish_evaluation_set",
                validity="revalidate",
            )
        ],
    )
    for operation in ["inspect_deployments", "search_tools"] * 2 + ["inspect_deployments"]:
        select_operation(fake_llm, task, operation)
        reply(fake_llm, operation=operation)
        runtime.advance(task.pk)
    task.refresh_from_db()
    source = task.runs.order_by("-step").first().action
    packet = runtime.packet(task, limit=1800)
    assert packet["read_recovery"]["source_actions"] == [str(source.pk)]
    if recover:
        select_operation(fake_llm, task, "publish_evaluation_set")
        reply(
            fake_llm,
            operation="publish_evaluation_set",
            parameters={
                "name": "Inventory check",
                "description": "Check a recorded answer.",
                "criteria": [
                    {
                        "name": "Matches reference",
                        "type": "deterministic",
                        "source": "def evaluate(span):\n    return float(span.output == span.expected)",
                    }
                ],
            },
        )
        runtime.advance(task.pk)
        saved = task.runs.latest("step").action
        assert saved.result.get("eval_set"), saved.result
        assert "read_recovery" not in runtime.packet(task)
        reply(
            fake_llm,
            operation="finish",
            text="Published the evaluation criteria.",
            evidence_actions=[str(source.pk)],
            nominations=[
                {"obligation": {"key": "criteria", "revision": 1}, "actions": [str(saved.pk)]}
            ],
        )
    else:
        reply(fake_llm, operation="search_tools")
    runtime.advance(task.pk)
    task.refresh_from_db()
    if recover:
        assert task.state == "succeeded"
        assert task.result["outputs"]["artifact"] == [f"eval_set:{saved.result['eval_set']}"]
    else:
        assert task.state not in tasks.STOPPED
        assert "read_recovery" in runtime.packet(task)
        assert plans.related_tasks(root).filter(pk=task.pk).exists()
    if recover:
        assert f"action:{source.pk}" in task.result["evidence"]


def test_parent_can_adopt_the_saved_output_of_a_stalled_specialist(fake_llm):
    user = make_user()
    project = make_project(member=user)
    bot = ManagedAgent.objects.create(
        project=project,
        created_by=user,
        name="Criteria editor",
        goal="Publish criteria",
        request_key="editor",
    )
    root = tasks.submit_request(
        project,
        user,
        text="Save grading criteria",
        request_key="partial-output",
        deliverable="artifact",
    )
    child = admit_assignment(
        root,
        assignment_definition(
            root,
            bot,
            key="criteria",
            brief="Publish the criteria",
            decision_allowance=7,
            obligation_ids=[{"key": "criteria", "revision": 1}],
        ),
        obligations=[
            plans.Obligation(
                key="criteria",
                description="Retain grading criteria",
                output_kind="artifact",
                operation="publish_evaluation_set",
                validity="revalidate",
            )
        ],
    )
    select_operation(fake_llm, child, "publish_evaluation_set")
    reply(
        fake_llm,
        operation="publish_evaluation_set",
        parameters={
            "name": "Recorded replies",
            "description": "Score replies",
            "criteria": [
                {
                    "name": "Delivered",
                    "type": "deterministic",
                    "source": "def evaluate(span):\n    return float(bool(span.output))",
                }
            ],
        },
    )
    runtime.advance(child.pk)
    saved = child.runs.latest("step").action
    artifact = f"eval_set:{saved.result['eval_set']}"
    reply(fake_llm, operation="search_tools")
    for _ in range(4):
        runtime.advance(child.pk)
    child.refresh_from_db()
    tasks.end_episode(child, reason="handoff_limit", summary="The decision episode ended")
    assert child.result["completion"] == "partial"
    root.grant["operations"] = ["inspect_receipt"]
    assert not any(
        s["action"] == str(saved.pk)
        for s in runtime.predecessor_result(child, root).get("produced", [])
    )
    del root.grant["operations"]
    result = runtime.predecessor_result(child, root)
    assert any(
        s["action"] == str(saved.pk) and s["evidence"] == {"artifact": [artifact]}
        for s in result["produced"]
    )
    select_operation(fake_llm, root, "finish")
    reply(
        fake_llm,
        operation="finish",
        text="The grading suite is saved.",
        evidence_actions=[str(saved.pk)],
        nominations=[
            {"obligation": {"key": "criteria", "revision": 1}, "actions": [str(saved.pk)]}
        ],
    )
    runtime.advance(root.pk)
    root.refresh_from_db()
    assert root.state == "succeeded" and root.result["outputs"]["artifact"] == [artifact]


def test_interspersed_revisits_give_the_specialist_a_chance_to_act(fake_llm):
    user = make_user()
    project = make_project(member=user)
    task = tasks.submit_request(project, user, text="Inspect inventory", request_key="interspersed")
    plans.update_assignments(
        task,
        expected_revision=0,
        obligations=[
            {
                "key": "inventory",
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
    for kind in ("bot", "dataset", "bot", "deployment", "dataset", "bot"):
        select_operation(fake_llm, task, "read_project_records")
        reply(fake_llm, operation="read_project_records", parameters={"kind": kind})
        runtime.advance(task.pk)
    task.refresh_from_db()
    assert "read_recovery" in runtime.packet(task)
    select_operation(fake_llm, task, "read_project_records")
    reply(
        fake_llm,
        operation="read_project_records",
        parameters={"kind": "dataset", "offset": 1},
    )
    runtime.advance(task.pk)
    task.refresh_from_db()
    assert task.state not in tasks.TERMINAL and "read_recovery" not in runtime.packet(task)
    for kind in ("bot", "dataset"):
        select_operation(fake_llm, task, "read_project_records")
        reply(fake_llm, operation="read_project_records", parameters={"kind": kind})
        runtime.advance(task.pk)
    task.refresh_from_db()
    assert task.state not in tasks.STOPPED
    assert "read_recovery" in runtime.packet(task)


def test_reverted_record_and_new_page_are_fresh_evidence(fake_llm):
    owner = make_user()
    project = make_project(member=owner)
    root = tasks.submit_request(
        project, owner, text="Inspect bot records", request_key="bot-records"
    )
    plans.update_assignments(
        root,
        expected_revision=0,
        obligations=[
            {
                "key": "bots",
                "description": "Read bot records",
                "required": False,
                "output_kind": "read",
                "operation": "read_project_records",
                "validity": "revalidate",
            }
        ],
        reason="Read bot records",
        cause="plan",
    )
    bot = ManagedAgent.objects.create(
        project=project,
        created_by=owner,
        name="Reader",
        goal="Read",
        request_key="reader",
        fingerprint="a" * 64,
    )
    for enabled, offset in [(True, 0), (False, 0), (True, 0), (True, 1), (True, 0)]:
        bot.enabled = enabled
        bot.save(update_fields=["enabled"])
        select_operation(fake_llm, root, "read_project_records")
        reply(
            fake_llm,
            operation="read_project_records",
            parameters={"kind": "bot", "offset": offset},
        )
        runtime.advance(root.pk)
        root.refresh_from_db()
        assert root.state not in tasks.TERMINAL
        progress = root.runs.latest("step").action.retained["observation"]
        assert progress["unchanged_reads"] == (1 if root.steps == 6 else 0)


def test_read_stall_preserves_pending_child_and_its_result(fake_llm):
    owner = make_user()
    project = make_project(member=owner)
    root = tasks.submit_request(project, owner, text="Check inventory", request_key="pending")
    bot = ManagedAgent.objects.create(
        project=project, created_by=owner, name="Reader", goal="Check inventory", request_key="bot"
    )
    child = admit_assignment(
        root, assignment_definition(root, bot, key="inventory", brief="Inspect deployments")
    )
    for operation in ["inspect_deployments", "search_tools"] * 3:
        select_operation(fake_llm, root, operation)
        reply(fake_llm, operation=operation)
        runtime.advance(root.pk)
    root.refresh_from_db()
    assert root.state not in tasks.STOPPED
    select_operation(fake_llm, child, "inspect_deployments")
    reply(fake_llm, operation="inspect_deployments")
    runtime.advance(child.pk)
    source = child.runs.latest("step").action
    select_operation(fake_llm, child, "finish")
    reply(
        fake_llm, operation="finish", text="Inventory checked.", evidence_actions=[str(source.pk)]
    )
    runtime.advance(child.pk)
    select_operation(fake_llm, root, "finish")
    reply(
        fake_llm, operation="finish", text="Inventory checked.", evidence_actions=[str(source.pk)]
    )
    runtime.advance(root.pk)
    root.refresh_from_db()
    assert root.state == "succeeded"
    assert f"action:{source.pk}" in root.result["evidence"]


@pytest.mark.parametrize("recovered", [False, True])
def test_whole_objective_gap_needs_new_evidence_to_close(fake_llm, recovered):
    _, chat = setup()
    bot = ManagedAgent.objects.create(
        project=chat.project,
        created_by=chat.created_by,
        name="Inventory",
        goal="Read project inventory",
        request_key="specialist",
    )
    root = tasks.submit_request(
        chat.project, chat.created_by, text="Identify serving capacity", request_key="capacity"
    )
    definition = assignment_definition(
        root,
        bot,
        key="inventory",
        brief="Inspect serving capacity",
        obligation_ids=[{"key": "inventory", "revision": 1}],
    )
    child = admit_assignment(
        root,
        definition,
        obligations=[
            plans.Obligation(
                key="inventory",
                description="Read the model inventory",
                output_kind="read",
                operation="read_project_records",
                argument_constraints={"kind": "model"},
                validity="revalidate",
            )
        ],
    )
    select_operation(fake_llm, child, "inspect_deployments")
    reply(fake_llm, operation="inspect_deployments")
    runtime.advance(child.pk)
    initial = child.runs.latest("step").action
    select_operation(fake_llm, child, "report_gap")
    reply(
        fake_llm,
        operation="report_gap",
        text="Capacity is unresolved",
        evidence_actions=[str(initial.pk)],
    )
    runtime.advance(child.pk)
    cited = initial
    if recovered:
        continued = admit_assignment(root, definition.model_copy(update={"revision": 2}))
        select_operation(fake_llm, continued, "read_project_records")
        reply(
            fake_llm,
            operation="read_project_records",
            parameters={"kind": "model"},
        )
        runtime.advance(continued.pk)
        cited = continued.runs.latest("step").action
        select_operation(fake_llm, continued, "finish")
        reply(
            fake_llm,
            operation="finish",
            text="Read the required inventory",
            nominations=[
                {"obligation": {"key": "inventory", "revision": 1}, "actions": [str(cited.pk)]}
            ],
        )
        runtime.advance(continued.pk)
    select_operation(fake_llm, root, "finish")
    reply(
        fake_llm,
        operation="finish",
        text="Inventory reviewed",
        nominations=[
            {"obligation": {"key": "inventory", "revision": 1}, "actions": [str(cited.pk)]}
        ],
    )
    runtime.advance(root.pk)
    root.refresh_from_db()
    assert (root.state == "succeeded") == recovered
    if recovered:
        assert root.result["outputs"]["read"] == [f"action:{cited.pk}"]
    else:
        assert root.runs.latest("step").action.state == "failed"
        assert not root.result.get("outputs")
