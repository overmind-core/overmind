import asyncio
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest
from agent_fixtures import assignment_definition, decision_response, plan_decision, select_operation
from django.db import connections
from django.test import override_settings
from django.utils import timezone
from factories import make_span
from temporalio.client import WorkflowHistory
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker
from test_agent_orchestration import reply, setup

from collector import seed_trace_rows
from overbae.models import DatasetImport, ManagedAgent
from overbae.services import otel_collector
from overbae.services.agents import delivery, objectives, plans, runtime, scheduling, tasks
from overbae.services.datasets import imports
from workflows.agents import AgentTaskWorkflow
from workflows.research import TASK_QUEUE, ResearchAgentWorkflow
from workflows.workshop import WorkshopTaskWorkflow

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("recovery")]


def test_worker_restart_preserves_missing_input_result_and_deduplicates_wake(fake_llm):
    _, chat = setup()
    task = tasks.send(chat, text="Choose a benchmark", request_key="request")
    reply(fake_llm, operation="report_missing_input", text="No evaluation set is available.")

    def completed():
        task.refresh_from_db()
        return task.state == "failed" and task.result.get("reason") == "unmet_prerequisite"

    async def database(operation):
        def call():
            try:
                return operation()
            finally:
                connections.close_all()

        return await asyncio.to_thread(call)

    async def scenario():
        async with await WorkflowEnvironment.start_time_skipping(
            identity="agent-runtime-test-client"
        ) as environment:
            with override_settings(
                TEMPORAL_ADDRESS=environment.client.service_client.config.target_host,
                TEMPORAL_NAMESPACE="default",
                TEMPORAL_API_KEY="",
            ):
                async with Worker(
                    environment.client,
                    task_queue=TASK_QUEUE,
                    identity="agent-runtime-test-worker",
                    max_cached_workflows=0,
                    workflows=[AgentTaskWorkflow],
                    activities=[delivery.advance_activity],
                ):
                    await database(delivery.deliver)
                    async with asyncio.timeout(30):
                        while not await database(completed):
                            await asyncio.sleep(0.05)
                assert len(fake_llm.requests) == 1
                await database(delivery.deliver)
                await delivery.start(task.pk)
                async with Worker(
                    environment.client,
                    task_queue=TASK_QUEUE,
                    identity="agent-runtime-test-worker",
                    max_cached_workflows=0,
                    workflows=[AgentTaskWorkflow],
                    activities=[delivery.advance_activity],
                ):
                    handle = environment.client.get_workflow_handle(f"agent-task:{task.pk}")
                    async with asyncio.timeout(30):
                        assert (await handle.result())["terminal"]

    asyncio.run(scenario())
    task.refresh_from_db()
    assert task.result["missing_inputs"][0] == "No evaluation set is available."
    assert task.runs.count() == 1 and not task.decisions.exists()
    assert len(fake_llm.requests) == 1


def test_parent_worker_restart_delivers_saved_dataset_after_lost_child_wake(
    fake_llm, trace_collector, tmp_path
):
    _, chat = setup()
    bot = ManagedAgent.objects.create(
        project=chat.project,
        created_by=chat.created_by,
        name="Steward",
        goal="Capture traces",
        request_key="steward",
    )
    trace_id = uuid4().hex
    make_span(chat.project, trace_id=trace_id, start_ns=int(timezone.now().timestamp() * 1e9))
    seed_trace_rows(chat.project)
    event_id = uuid4().hex
    otel_collector.import_demo_state(
        chat.project_id,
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
    root = tasks.submit_request(
        chat.project,
        chat.created_by,
        text="Save the source trace for review",
        deliverable="artifact",
        request_key="capture",
    )
    reply(
        fake_llm,
        **plan_decision(
            root,
            assignment_definition(
                root,
                bot,
                key="capture",
                brief="Save the review data",
                obligation_ids=[{"key": "capture", "revision": 1}],
            ),
            obligations=[
                plans.Obligation(
                    key="capture",
                    description="Retain the source trace",
                    output_kind="artifact",
                    operation="capture_signal_traces",
                    validity="revalidate",
                )
            ],
        ),
    )
    runtime.advance(root.pk)
    scheduling.advance(root, cause="release")
    child = root.children.get()
    reply(
        fake_llm,
        operation="wait",
        handled_inputs=objectives.offered_inputs(root)["offered_ids"],
    )

    def finish_offline():
        try:
            reply(
                fake_llm,
                operation="capture_signal_traces",
                parameters={"signal_event": event_id},
            )
            with patch("overbae.tasks.datasets.land.apply_async"):
                runtime.advance(child.pk)
            capture = child.runs.latest("step").action
            landing = DatasetImport.objects.get(dataset__project=chat.project)
            imports.execute(str(landing.pk), landing.inputs)
            select_operation(fake_llm, child, "finish")
            reply(
                fake_llm,
                operation="finish",
                text="Saved one trace for review",
                limitations=["Expected labels have not been assigned"],
                nominations=[
                    {"obligation": {"key": "capture", "revision": 1}, "actions": [str(capture.pk)]}
                ],
            )
            runtime.advance(child.pk)
            child.refresh_from_db()
            assert child.state == "succeeded", child.result
            pending = runtime.claim(root.pk)
            assert pending and runtime.mark_calling(pending)
            assert runtime.accept(
                pending,
                decision_response(operation="finish", text="Saved the source trace for review"),
                {},
            )
            root.wakes.all().delete()
            root.grant = {**root.grant, "max_spend_usd": "0"}
            root.save(update_fields=["grant"])
            return child.result["outputs"]["artifact"]
        finally:
            connections.close_all()

    async def scenario():
        async with await WorkflowEnvironment.start_time_skipping(
            identity="agent-runtime-test-client"
        ) as env:

            def worker():
                return Worker(
                    env.client,
                    task_queue=TASK_QUEUE,
                    identity="agent-runtime-test-worker",
                    max_cached_workflows=0,
                    workflows=[AgentTaskWorkflow],
                    activities=[delivery.advance_activity],
                )

            async with worker():
                handle = await env.client.start_workflow(
                    AgentTaskWorkflow.run,
                    str(root.pk),
                    id=f"agent-task:{root.pk}",
                    task_queue=TASK_QUEUE,
                )
                async with asyncio.timeout(30):
                    while not any(
                        event.HasField("timer_started_event_attributes")
                        for event in (await handle.fetch_history()).events
                    ):
                        await asyncio.sleep(0.05)
            await handle.signal(AgentTaskWorkflow.wake)
            await handle.signal(AgentTaskWorkflow.wake)
            artifact = await asyncio.to_thread(finish_offline)
            before = len(fake_llm.requests)
            async with worker(), asyncio.timeout(30):
                await env.sleep(31)
                assert (await handle.result())["terminal"]
            assert len(fake_llm.requests) == before
            (tmp_path / "agent-task.json").write_text((await handle.fetch_history()).to_json())
            return artifact

    artifact = asyncio.run(scenario())
    root.refresh_from_db()
    assert root.state == "succeeded" and root.result["outputs"]["artifact"] == artifact
    assert artifact == [
        f"cell:{DatasetImport.objects.get(dataset__project=chat.project).dataset.active_cell.pk}"
    ]
    assert root.runs.count() == 3 and root.activity.filter(kind="finished").count() == 1


@pytest.mark.parametrize("name", ["agent-task", "research-retry", "workshop-settlement"])
def test_saved_workflow_history_replays_without_activities(name, fake_llm):
    history = WorkflowHistory.from_json(
        name,
        (Path(__file__).parent / "fixtures" / "agent_runtime_history" / f"{name}.json").read_text(),
    )

    async def replay():
        return await Replayer(
            workflows=[AgentTaskWorkflow, ResearchAgentWorkflow, WorkshopTaskWorkflow]
        ).replay_workflow(history)

    result = asyncio.run(replay())
    assert result.replay_failure is None and not fake_llm.requests
