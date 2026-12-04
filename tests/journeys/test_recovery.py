import asyncio
import copy
import io
import json
import multiprocessing
import os
import uuid
from datetime import timedelta
from threading import Event, Lock

import pytest
import redis
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone
from factories import make_project, make_user
from temporalio.api.enums.v1 import EventType
from temporalio.client import WorkflowExecutionStatus
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker
from test_experiment_engine import flow
from test_training_campaigns import proposal
from test_training_diagnostics import diagnostic

from agent_runtime.research_workflow import TASK_QUEUE, ResearchAgentWorkflow, workflow_id
from overbae.celery import app
from overbae.management.commands.local_research_driver import reconcile_agents
from overbae.models import (
    DataPartitionPlan,
    Dataset,
    FinetuningJob,
    ResearchAction,
    ResearchAgent,
    ResearchAssignment,
    ResearchEvent,
    ResearchWake,
    TrainingCampaign,
    TrainingCampaignDecision,
)
from overbae.services import (
    experiment_checkpoints,
    research,
    research_agent,
    research_experiments,
    research_orchestration,
    training_campaign_agent,
    training_campaigns,
)
from overbae.services.training_campaign_contract import CampaignDecision, TrainingDiagnostic
from overbae.tasks import research as research_tasks
from overbae.tasks import training_campaigns as campaign_tasks
from overbae.tasks.finetuning_reconciler import reconcile_job
from overbae.tasks.utils.task_lock import acquire_task_lock, with_task_lock
from tests.fakes.llm import tool_call
from tests.fakes.network_proxy import serve
from tests.fakes.process_provider import ProcessProvider

from .conftest import GOOD_REPLY
from .otlp import SWEEP_SPANS, SWEEP_TRAJECTORIES, SWEEP_WAIT, Trace, score_history, trace_spans
from .stack import ResearchProcess, TaskLedger, drain, independent_campaign_workers, settle

pytestmark = pytest.mark.covers("recovery")


@pytest.mark.parametrize("reconciler", ["global", "local"])
def test_reconciliation_wakes_the_same_temporal_execution_after_notification_loss(
    worker, fake_llm, monkeypatch, reconciler
):
    monkeypatch.setattr(research_tasks.dispatch_wakes, "delay", lambda: None)
    user = make_user()
    run = research.initialize(
        make_project(member=user),
        user=user,
        request_key="lost-research-wake",
        objective="Inspect retained evidence",
        task={"deliverable": "Retained observation"},
        budget={"max_model_calls": 1},
        execution_mandate={"authority": "observe", "families": ["read", "author"]},
    )
    lead = run.agents.get(parent__isnull=True)
    research_agent.yield_turn(research_agent.lease(lead.pk), "Waiting for retained evidence")

    def reply(request):
        assert "committed-without-callback" in request.text
        return {
            "content": None,
            "tool_calls": [tool_call("remember", {"text": "Recovered committed evidence"})],
        }

    fake_llm.on(lambda request: bool(request.body.get("tools")), reply)

    def reconcile():
        if reconciler == "global":
            research_tasks.reconcile.delay()
        else:
            reconcile_agents(run, lambda task, *args, **kwargs: task.delay(*args, **kwargs))
        drain(worker)

    async def scenario():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            monkeypatch.setenv("TEMPORAL_ADDRESS", env.client.service_client.config.target_host)
            monkeypatch.setenv("TEMPORAL_NAMESPACE", env.client.namespace)
            async with Worker(
                env.client,
                task_queue=TASK_QUEUE,
                workflows=[ResearchAgentWorkflow],
                activities=[
                    research_orchestration.advance_activity,
                    research_orchestration.fence_activity,
                ],
            ):
                await asyncio.to_thread(
                    lambda: research_tasks.advance.apply_async(
                        (str(lead.pk),), {"wake": False}
                    ).get(timeout=20)
                )
                handle = env.client.get_workflow_handle(workflow_id(lead.pk))

                async def first_timer():
                    while True:
                        history = await handle.fetch_history()
                        if any(
                            event.event_type == EventType.EVENT_TYPE_TIMER_STARTED
                            for event in history.events
                        ):
                            return
                        await asyncio.sleep(0.05)

                await asyncio.wait_for(first_timer(), timeout=20)
                before = await handle.describe()
                await asyncio.to_thread(
                    research_orchestration.in_thread,
                    lambda: ResearchWake.objects.filter(assignment=run).delete(),
                )
                await asyncio.to_thread(research_orchestration.in_thread, reconcile)
                unchanged = await handle.fetch_history()
                assert not any(
                    event.event_type == EventType.EVENT_TYPE_WORKFLOW_EXECUTION_SIGNALED
                    for event in unchanged.events
                )
                assert not fake_llm.requests

                def commit_without_notification():
                    ResearchEvent.objects.create(
                        assignment=run,
                        kind="trigger_evidence",
                        payload={"result": "committed-without-callback"},
                    )
                    assert not ResearchWake.objects.filter(assignment=run).exists()

                await asyncio.to_thread(
                    research_orchestration.in_thread, commit_without_notification
                )
                await asyncio.to_thread(research_orchestration.in_thread, reconcile)
                with env.auto_time_skipping_disabled():
                    assert await asyncio.wait_for(handle.result(), timeout=20) == {"state": "end"}
                after = await handle.describe()
                history = await handle.fetch_history()
                assert after.run_id == before.run_id
                assert any(
                    event.event_type == EventType.EVENT_TYPE_WORKFLOW_EXECUTION_SIGNALED
                    for event in history.events
                )
                assert not any(
                    event.event_type == EventType.EVENT_TYPE_TIMER_FIRED for event in history.events
                )

    asyncio.run(scenario())
    lead.refresh_from_db()
    assert lead.notes == "Recovered committed evidence"
    assert ResearchAction.objects.filter(agent=lead, tool="model", state="completed").count() == 1


def test_actual_temporal_activity_retries_then_fences_a_corrupt_wake(monkeypatch):
    monkeypatch.setattr(research_tasks.dispatch_wakes, "delay", lambda: None)
    user = make_user()
    run = research.initialize(
        make_project(member=user),
        user=user,
        request_key="corrupt-research-wake",
        objective="Inspect retained evidence",
        task={"deliverable": "Retained observation"},
        budget={},
        execution_mandate={"authority": "observe", "families": ["read", "author"]},
    )
    lead = run.agents.get(parent__isnull=True)
    research_agent.yield_turn(research_agent.lease(lead.pk), "Waiting for retained evidence")
    lead.refresh_from_db()
    lead.wake = {**lead.wake, "after": "invalid"}
    lead.save(update_fields=["wake"])

    async def scenario():
        async with (
            await WorkflowEnvironment.start_time_skipping() as env,
            Worker(
                env.client,
                task_queue=TASK_QUEUE,
                workflows=[ResearchAgentWorkflow],
                activities=[
                    research_orchestration.advance_activity,
                    research_orchestration.fence_activity,
                ],
            ),
        ):
            handle = await env.client.start_workflow(
                ResearchAgentWorkflow.run,
                str(lead.pk),
                id=workflow_id(lead.pk),
                task_queue=TASK_QUEUE,
            )
            assert await asyncio.wait_for(handle.result(), timeout=30) == {"state": "end"}
            history = await handle.fetch_history()
            attempts = [
                event.activity_task_started_event_attributes.attempt
                for event in history.events
                if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_STARTED
            ]
            assert 4 in attempts

    asyncio.run(scenario())
    run.refresh_from_db()
    assert run.state == "blocked"
    assert run.result["reason"] == "orchestration_failed"
    assert run.result["error_type"] == "ValueError"


def test_evidence_collection_for_a_missing_training_job_stops(worker, fake_modal):
    app.send_task("overbae.tasks.finetuning.collect_training_evidence", args=[str(uuid.uuid4())])
    drain(worker)
    assert not fake_modal.log


def test_a_task_lock_expires_on_its_timeout_and_releases_after_the_task(settings):
    settings.CELERY_BROKER_URL = os.environ["TEST_REDIS_URL"]
    client = redis.from_url(os.environ["TEST_REDIS_URL"])
    key = "celery:lock:journey_expiring_lock"
    client.delete(key)

    @with_task_lock(lock_name="journey_expiring_lock", timeout=7)
    def held_ttl():
        return client.ttl(key)

    assert 0 < held_ttl() <= 7
    assert client.ttl(key) == -2


def test_training_recovery_preserves_a_live_staging_owner_missing_from_inventory(settings):
    settings.CELERY_BROKER_URL = os.environ["TEST_REDIS_URL"]
    project = make_project()
    dataset = Dataset.objects.create(project=project, name="Staging recovery")
    intent = {"state": "submitting", "attempt": "retained-staging-attempt"}
    job = FinetuningJob.objects.create(
        project=project,
        dataset=dataset,
        base_model="fixture",
        provider="modal",
        status="preparing",
        provider_submission=intent,
    )
    FinetuningJob.objects.filter(pk=job.pk).update(updated_at=timezone.now() - timedelta(minutes=3))
    with acquire_task_lock(f"training_submission:{job.pk}", timeout=30, renew=True) as held:
        assert held
        assert reconcile_job(job, active_task_ids=set()) == "driving"
        job.refresh_from_db()
        assert job.status == "preparing"
        assert job.provider_submission == intent
    assert reconcile_job(job, active_task_ids=set()) == "dispatch"
    job.refresh_from_db()
    assert job.status == "queued"
    assert not job.provider_submission


def _hold_and_die(name: str) -> None:
    with acquire_task_lock(name, timeout=2, renew=True):
        os._exit(0)


def _server_ms(client) -> int:
    seconds, microseconds = client.time()
    return seconds * 1000 + microseconds // 1000


def test_a_renewed_lock_holds_while_its_holder_runs_and_frees_soon_after_it_dies(settings, worker):
    settings.CELERY_BROKER_URL = os.environ["TEST_REDIS_URL"]
    name = "journey_renewed_lock"
    client = redis.from_url(os.environ["TEST_REDIS_URL"])
    key = f"celery:lock:{name}"
    client.delete(key)

    with acquire_task_lock(name, timeout=2, renew=True) as held:
        assert held
        first_expiry = client.pexpiretime(key)
        settle(worker, lambda: _server_ms(client) > first_expiry, timeout=10)
        with acquire_task_lock(name, timeout=2) as rival:
            assert not rival
    with acquire_task_lock(name, timeout=2) as after_release:
        assert after_release

    killed = multiprocessing.get_context("fork").Process(target=_hold_and_die, args=(name,))
    killed.start()
    killed.join(10)
    with acquire_task_lock(name, timeout=2) as while_dead_lease_runs:
        assert not while_dead_lease_runs
    settle(worker, lambda: not client.exists(key), timeout=5)
    with acquire_task_lock(name, timeout=2) as after_lease:
        assert after_lease


@pytest.fixture
def project(cli, mcp_for, rest_for, sample_agent, worker, judges):
    cli.scan(sample_agent)
    cli.sync(sample_agent)
    key = cli.project_key(sample_agent)
    return mcp_for(key), rest_for(key), key


def test_a_failing_judge_is_tried_three_times_then_scored_with_errors(
    project, live_api, worker, fake_llm, beat, clock
):
    mcp, rest, key = project
    project_id = mcp.project()["id"]
    fake_llm.fail(lambda request: request.url.rstrip("/").endswith("/systemone"))

    def judge_calls() -> int:
        return sum(r.url.rstrip("/").endswith("/systemone") for r in fake_llm.requests)

    trace = Trace(mcp.capability("answer")["id"], GOOD_REPLY, tools=[True])
    trace.send(live_api.url, key)
    drain(worker)
    per_pass = judge_calls()
    assert per_pass > 0

    for _ in range(5):
        clock.shift(SWEEP_WAIT)
        beat(SWEEP_SPANS, SWEEP_TRAJECTORIES)
    # Three span passes over the root's rows, then three trajectory passes of path_judge.
    assert judge_calls() == 3 * per_pass + 3

    root = trace_spans(rest, project_id, trace)[trace.root_id.hex()]
    attributes = root["eval_attributes"]
    assert {m["error"] for m in attributes["metrics"].values() if m["type"] == "llm"} == {
        "scoring failed after 3 attempts"
    }
    path_judge = attributes["trajectory"]["metrics"]["path_judge"]
    assert path_judge["error"] == "scoring failed after 3 attempts"
    assert {row["source_type"] for row in score_history(rest, project_id, trace)} == {
        "span",
        "trajectory",
    }

    clock.shift(SWEEP_WAIT)
    beat(SWEEP_SPANS, SWEEP_TRAJECTORIES)
    assert judge_calls() == 3 * per_pass + 3


@pytest.mark.parametrize("hidden_after_exit", [False, True])
def test_diagnostic_survives_prefork_death_without_resubmitting_provider_work(
    settings, tmp_path, fake_modal, fake_llm, hidden_after_exit
):
    from test_training_diagnostics import diagnostic

    from overbae.models import TrainingCampaign, TrainingCampaignDecision
    from overbae.services import training_campaigns
    from overbae.tasks import training_campaigns as campaign_tasks
    from tests.fakes.process_provider import ProcessProvider

    from .stack import recovery_worker

    campaign, episode = diagnostic(settings, tmp_path, fake_modal)
    provider = ProcessProvider(fake_llm.network)

    def observed(predicate, timeout=30):
        try:
            return settle(TaskLedger(), predicate, timeout=timeout)
        except TimeoutError as error:
            episode.refresh_from_db()
            raise AssertionError(
                f"Worker did not settle: diagnostic={episode.result}, lookups={provider.lookups}, tasks={provider.tasks}, log={worker.log_path.read_text()[-4000:]}"
            ) from error

    with provider.serve() as url, recovery_worker(settings, tmp_path, url) as worker:
        campaign_tasks.advance.apply_async((str(campaign.pk),), queue=worker.queue)
        assert provider.accepted.wait(30), worker.log_path.read_text()[-4000:]
        accepted = provider.effects[0]
        episode.refresh_from_db()
        submission = episode.result["diagnostic"]["submission"]
        assert submission["intent_at"] and "provider_id" not in submission
        active = app.control.inspect(destination=[worker.hostname], timeout=2).active()
        assert any(
            item["id"] == accepted["task"] and item["worker_pid"] == accepted["pid"]
            for item in active[worker.hostname]
        )
        if hidden_after_exit:
            provider.sandboxes[accepted["provider_id"]]["exit_code"] = 0
            provider.hidden.add(accepted["provider_id"])
            provider.files[(submission["volume"], "output/stdout.txt")] = b"diagnostic exited"
            provider.files[(submission["volume"], "output/result.json")] = b'{"measured": true}'
        worker.kill_task(accepted["pid"])
        training_campaigns.stop(campaign)
        campaign.refresh_from_db()
        assert campaign.state == "stopping"
        provider.release.set()
        campaign_tasks.reconcile.apply_async(queue=worker.queue).get(timeout=20)
        if hidden_after_exit:
            observed(
                lambda: (
                    TrainingCampaignDecision.objects.get(pk=episode.pk)
                    .result["diagnostic"]
                    .get("recovery", {})
                    .get("state")
                    == "provider_intent_unresolved"
                )
            )
            assert TrainingCampaign.objects.get(pk=campaign.pk).state == "stopping"
            receipt = {
                "provider_id": accepted["provider_id"],
                "name": submission["name"],
                "app": submission["app"],
                "environment": submission["environment"],
                "source": "parent-provider-creation-record",
            }
            receipt_path = tmp_path / "provider-creation-receipt.json"

            def resolve_from_command(value):
                receipt_path.write_text(json.dumps(value))
                output = io.StringIO()
                call_command(
                    "resolve_training_intent",
                    str(episode.pk),
                    provider_id=accepted["provider_id"],
                    receipt=str(receipt_path),
                    operator=str(campaign.created_by_id),
                    stdout=output,
                )
                return json.loads(output.getvalue())

            episode.refresh_from_db()
            before_result = copy.deepcopy(episode.result)
            before_usage = copy.deepcopy(episode.usage)
            assert before_result["diagnostic"]["recovery"]["state"] == "provider_intent_unresolved"
            assert "provider_id" not in before_result["diagnostic"]["submission"]
            assert "exit_confirmed_at" not in before_result["diagnostic"]["submission"]
            assert "outcome" not in before_result["diagnostic"]

            for field in ("provider_id", "name", "app", "environment"):
                wrong_receipt = {**receipt, field: str(receipt[field]) + "-different-intent"}
                with pytest.raises(CommandError):
                    resolve_from_command(wrong_receipt)
                episode.refresh_from_db()
                assert episode.result == before_result
                assert episode.usage == before_usage
                assert episode.state == "executing"
                assert TrainingCampaign.objects.get(pk=campaign.pk).state == "stopping"
                assert len(provider.effects) == 1

            # A further reconciliation still cannot invent or resubmit a provider identity.
            campaign_tasks.reconcile.apply_async(queue=worker.queue).get(timeout=20)
            observed(
                lambda: (
                    TrainingCampaignDecision.objects.get(pk=episode.pk)
                    .result["diagnostic"]
                    .get("recovery", {})
                    .get("state")
                    == "provider_intent_unresolved"
                )
            )
            episode.refresh_from_db()
            assert "provider_id" not in episode.result["diagnostic"]["submission"]
            assert "intent_resolution" not in episode.result["diagnostic"]
            assert len(provider.effects) == 1

            resolved = resolve_from_command(receipt)
            assert resolved["episode"] == str(episode.pk)
            assert resolved["recovery"] == "identity_attached_pending_provider_confirmation"
            episode.refresh_from_db()
            resolution = copy.deepcopy(episode.result["diagnostic"]["intent_resolution"])
            assert resolution["receipt"] == receipt
            assert resolution["operator"] == str(campaign.created_by_id)
            assert resolution["verification"] == "operator_attestation"

            # Exact replay is accepted before or after provider polling settles the episode.
            resolve_from_command(receipt)
            episode.refresh_from_db()
            assert episode.result["diagnostic"]["intent_resolution"] == resolution
            assert len(provider.effects) == 1
            campaign_tasks.reconcile.apply_async(queue=worker.queue)
        observed(lambda: TrainingCampaign.objects.get(pk=campaign.pk).state == "stopped")
        episode.refresh_from_db()
        assert episode.state == "completed"
        if hidden_after_exit:
            assert episode.result["diagnostic"]["outcome"]["observations"] == {"measured": True}
        retained = episode.result["diagnostic"]["submission"]
        assert retained["provider_id"] == accepted["provider_id"] and retained["exit_confirmed_at"]
        campaign_tasks.reconcile.apply_async(queue=worker.queue).get(timeout=20)
        assert len(provider.effects) == 1
        assert not TrainingCampaign.objects.get(pk=campaign.pk).evaluation_id


@pytest.mark.covers("recovery")
def test_persisted_evidence_survives_actual_continue_as_new_and_activity_retry(
    worker, fake_llm, monkeypatch
):
    monkeypatch.setattr(research_tasks.dispatch_wakes, "delay", lambda: None)
    user = make_user()
    assignment = research.initialize(
        make_project(member=user),
        user=user,
        request_key="continue-as-new-evidence",
        objective="Retain both observations delivered across orchestration recovery",
        task={"deliverable": "Retained observations"},
        budget={"max_model_calls": 1},
        execution_mandate={"authority": "observe", "families": ["read", "author"]},
    )
    lead = assignment.agents.get(parent__isnull=True)
    research_agent.yield_turn(research_agent.lease(lead.pk), "Waiting for retained observations")

    def reply(request):
        assert "before-continue-as-new" in request.text
        assert "during-activity-retry" in request.text
        return {
            "content": None,
            "tool_calls": [tool_call("remember", {"text": "Retained both recovered observations"})],
        }

    fake_llm.on(lambda request: bool(request.body.get("tools")), reply)

    def first_observation_and_corrupt_wake():
        ResearchWake.objects.filter(assignment=assignment).delete()
        ResearchEvent.objects.create(
            assignment=assignment,
            kind="trigger_evidence",
            payload={"result": "before-continue-as-new"},
        )
        current = ResearchAgent.objects.select_related(
            "assignment__project", "assignment__created_by", "assignment__context"
        ).get(pk=lead.pk)
        current.wake = {
            **current.wake,
            "evidence": research_agent.evidence_identity(research_agent.evidence(current)),
            "after": "invalid",
        }
        current.save(update_fields=["wake"])
        assert not ResearchWake.objects.filter(assignment=assignment).exists()

    def second_observation_without_callback():
        ResearchEvent.objects.create(
            assignment=assignment,
            kind="trigger_evidence",
            payload={"result": "during-activity-retry"},
        )
        assert not ResearchWake.objects.filter(assignment=assignment).exists()

    def reconcile():
        research_tasks.reconcile.delay()
        drain(worker)

    async def scenario():
        async with await WorkflowEnvironment.start_local(
            dev_server_extra_args=[
                "--dynamic-config-value",
                "limit.historyCount.suggestContinueAsNew=1",
            ],
        ) as env:
            monkeypatch.setenv("TEMPORAL_ADDRESS", env.client.service_client.config.target_host)
            monkeypatch.setenv("TEMPORAL_NAMESPACE", env.client.namespace)
            async with Worker(
                env.client,
                task_queue=TASK_QUEUE,
                workflows=[ResearchAgentWorkflow],
                activities=[
                    research_orchestration.advance_activity,
                    research_orchestration.fence_activity,
                ],
            ):
                await asyncio.to_thread(
                    lambda: research_tasks.advance.apply_async(
                        (str(lead.pk),), {"wake": False}
                    ).get(timeout=20)
                )
                latest = env.client.get_workflow_handle(workflow_id(lead.pk))
                initial = await latest.describe()
                original = env.client.get_workflow_handle(
                    workflow_id(lead.pk), run_id=initial.run_id
                )

                async def wait_for_event(handle, kind):
                    while True:
                        history = await handle.fetch_history()
                        for event in history.events:
                            if event.event_type == kind:
                                return event
                        await asyncio.sleep(0.02)

                await asyncio.wait_for(
                    wait_for_event(original, EventType.EVENT_TYPE_TIMER_STARTED), 20
                )
                await asyncio.to_thread(
                    research_orchestration.in_thread, first_observation_and_corrupt_wake
                )
                await original.signal(ResearchAgentWorkflow.wake)
                continued = await asyncio.wait_for(
                    wait_for_event(
                        original, EventType.EVENT_TYPE_WORKFLOW_EXECUTION_CONTINUED_AS_NEW
                    ),
                    20,
                )
                next_run_id = continued.workflow_execution_continued_as_new_event_attributes.new_execution_run_id
                assert next_run_id and next_run_id != initial.run_id
                successor = env.client.get_workflow_handle(workflow_id(lead.pk), run_id=next_run_id)

                async def wait_for_failed_activity():
                    while True:
                        description = await successor.describe()
                        for activity in description.raw_description.pending_activities:
                            if activity.HasField("last_failure"):
                                assert "invalid" in activity.last_failure.message
                                return
                        await asyncio.sleep(0.02)

                await asyncio.wait_for(wait_for_failed_activity(), 20)
                assert not fake_llm.requests
                await asyncio.to_thread(
                    research_orchestration.in_thread, second_observation_without_callback
                )
                await asyncio.to_thread(research_orchestration.in_thread, reconcile)
                assert await asyncio.wait_for(successor.result(), 30) == {"state": "end"}
                assert (
                    await original.describe()
                ).status == WorkflowExecutionStatus.CONTINUED_AS_NEW
                assert (await successor.describe()).status == WorkflowExecutionStatus.COMPLETED
                assert (await latest.describe()).run_id == next_run_id

                old_history = await original.fetch_history()
                old_signals = [
                    event
                    for event in old_history.events
                    if event.event_type == EventType.EVENT_TYPE_WORKFLOW_EXECUTION_SIGNALED
                ]
                assert old_signals and old_signals[-1].event_id < continued.event_id
                new_history = await successor.fetch_history()
                signals = [
                    event
                    for event in new_history.events
                    if event.event_type == EventType.EVENT_TYPE_WORKFLOW_EXECUTION_SIGNALED
                ]
                retries = [
                    event
                    for event in new_history.events
                    if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_STARTED
                    and event.activity_task_started_event_attributes.attempt >= 2
                ]
                assert signals and retries
                assert signals[0].event_time.ToDatetime() < retries[-1].event_time.ToDatetime()

    asyncio.run(scenario())
    lead.refresh_from_db()
    assert lead.notes == "Retained both recovered observations"
    assert ResearchAction.objects.filter(agent=lead, tool="model").count() == 1
    assert ResearchAction.objects.filter(agent=lead, tool="model", state="completed").count() == 1
    assert ResearchEvent.objects.filter(assignment=assignment, kind="trigger_evidence").count() == 2


@pytest.mark.covers("recovery")
def test_research_process_retry_keeps_the_committed_flow_and_unknown_model_usage(
    worker, settings, tmp_path, fake_llm, monkeypatch
):
    monkeypatch.setattr(research_tasks.dispatch_wakes, "delay", lambda: None)
    experiment, user = flow()
    experiment.refresh_from_db()
    with experiment_checkpoints.store() as checkpointer:
        checkpointer.setup()
    assignment = research_experiments.start(
        experiment,
        user,
        revision=experiment.version,
        request_key="process-recovery",
        budget={"max_model_calls": 3},
    )
    lead = assignment.agents.get(parent__isnull=True)
    entered, release = Event(), Event()
    arrived, lock, retained = [], Lock(), {}

    def reply(request):
        with lock:
            arrived.append(request)
            number = len(arrived)
        if number == 1:
            calls = [
                tool_call(
                    "experiment",
                    {"operation": "run", "revision": experiment.version, "max_seconds": 600},
                ),
                tool_call("remember", {"text": "Retain the admitted flow before continuing"}),
            ]
        elif number == 2:
            entered.set()
            assert release.wait(45), "The test did not release the abandoned model response"
            calls = [tool_call("remember", {"text": "This unretained response must never execute"})]
        else:
            assert number == 3
            assert retained["run"] in request.text
            calls = [tool_call("remember", {"text": "Recovered the original admitted flow"})]
        for index, call in enumerate(calls):
            call["id"] = f"recovery-{number}-{index}"
        return {"content": None, "tool_calls": calls}

    fake_llm.on(lambda request: bool(request.body.get("tools")), reply)

    async def scenario(provider_url):
        async with await WorkflowEnvironment.start_local() as env:
            address = env.client.service_client.config.target_host
            monkeypatch.setenv("TEMPORAL_ADDRESS", address)
            monkeypatch.setenv("TEMPORAL_NAMESPACE", env.client.namespace)
            options = {
                "provider_url": provider_url,
                "temporal_address": address,
                "namespace": env.client.namespace,
            }
            with ResearchProcess(tmp_path, **options) as first:
                handle = await env.client.start_workflow(
                    ResearchAgentWorkflow.run,
                    str(lead.pk),
                    id=workflow_id(lead.pk),
                    task_queue=TASK_QUEUE,
                )
                assert await asyncio.to_thread(entered.wait, 30), first.log_path.read_text()[-4000:]

                def committed_effect():
                    research_tasks.dispatch_wakes()
                    action = ResearchAction.objects.get(
                        agent=lead, tool="experiment", state="completed"
                    )
                    assert action.result.get("run"), action.result
                    child = ResearchAssignment.objects.get(pk=action.result["run"])
                    if child.state != "completed":
                        return False
                    assert DataPartitionPlan.objects.filter(project=assignment.project).count() == 1
                    interrupted = ResearchAction.objects.get(
                        agent=lead, tool="model", state="running"
                    )
                    retained.update(
                        action=str(action.pk), run=str(child.pk), interrupted=str(interrupted.pk)
                    )
                    return True

                await asyncio.to_thread(
                    research_orchestration.in_thread,
                    lambda: settle(TaskLedger(), committed_effect, timeout=20),
                )
                before = await handle.describe()
                history = await handle.fetch_history()
                assert not any(
                    event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED
                    for event in history.events
                )
                first_pid = first.process.pid
                first.kill()
                assert first.process.returncode != 0
                release.set()

            with ResearchProcess(tmp_path, **options) as second:
                assert second.process.pid != first_pid
                try:
                    result = await asyncio.wait_for(handle.result(), 150)
                except TimeoutError:
                    history = await handle.fetch_history()
                    (tmp_path / "crash-retry-history.json").write_text(history.to_json())
                    raise AssertionError(second.log_path.read_text()[-8000:]) from None
                assert result == {"state": "end"}
                after = await handle.describe()
                assert after.run_id == before.run_id
                history = await handle.fetch_history()
                assert any(
                    event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_STARTED
                    and event.activity_task_started_event_attributes.attempt >= 2
                    for event in history.events
                )

    try:
        with serve(fake_llm.network) as provider_url:
            asyncio.run(scenario(provider_url))
    finally:
        release.set()
    lead.refresh_from_db()
    assert lead.notes == "Recovered the original admitted flow"
    action = ResearchAction.objects.get(pk=retained["action"])
    assert action.state == "completed" and action.result["run"] == retained["run"]
    assert ResearchAction.objects.filter(agent=lead, tool="experiment").count() == 1
    assert DataPartitionPlan.objects.filter(project=assignment.project).count() == 1
    interrupted = ResearchAction.objects.get(pk=retained["interrupted"])
    assert interrupted.state == "unknown" and interrupted.cost_usd is None
    assert ResearchAction.objects.filter(agent=lead, tool="model").count() == 3
    assert len(arrived) == 3


@pytest.mark.covers("recovery")
def test_io_observes_and_cancels_admitted_work_while_the_planner_response_is_held(
    settings, tmp_path, fake_llm, fake_modal
):
    campaign, measured = diagnostic(settings, tmp_path, fake_modal)
    episode = training_campaign_agent.claim(campaign)
    pending = training_campaign_agent.accept(
        episode,
        CampaignDecision(
            action="diagnose",
            proposal=None,
            investigation=measured.result["investigation"],
            rationale="Retain another observation before selecting a training intervention",
            evidence=[f"campaign:{campaign.pk}"],
            diagnostic=TrainingDiagnostic(
                source="print('waiting for observation')\n",
                hypothesis="Check the remaining cohort",
            ),
        ),
        {"response_cost": 0},
    )
    seed = training_campaigns.propose(campaign, proposal=proposal(), request_key="admitted-seed")
    entered, release = Event(), Event()
    received = []
    late_proposal = CampaignDecision(
        action="trial",
        proposal=proposal(name="Must not start after cancellation"),
        investigation=measured.result["investigation"],
        rationale="Try another recipe",
        evidence=[f"campaign:{campaign.pk}"],
    )

    def held_reply(request):
        received.append(request)
        entered.set()
        assert release.wait(45), "The test did not release the held planner response"
        return late_proposal.model_dump_json(exclude_unset=True)

    fake_llm.on(lambda request: request.schema_name == "CampaignDecision", held_reply)
    provider = ProcessProvider(fake_llm.network)
    provider.hold_creation = False
    try:
        with (
            provider.serve() as url,
            independent_campaign_workers(settings, tmp_path, url) as (workers, queues),
        ):
            io_worker, planner_worker = workers["io"], workers["interactive"]
            campaign_tasks.advance.apply_async((str(campaign.pk),), queue=queues["io"]).get(
                timeout=20
            )
            assert entered.wait(20), planner_worker.log_path.read_text()[-4000:]
            seed.job.refresh_from_db()
            assert seed.job.celery_task_id and seed.job.status == "queued"
            published = [event for event in provider.tasks if event["event"] == "published"]
            seed_publish = next(
                event for event in published if event["id"] == seed.job.celery_task_id
            )
            planner_publish = next(
                event for event in published if event["name"] == campaign_tasks.decide.name
            )
            assert published.index(seed_publish) < published.index(planner_publish)
            assert planner_publish["queue"] == queues["interactive"]
            assert seed_publish["queue"] == queues[settings.CELERY_TASK_DEFAULT_QUEUE]
            active = app.control.inspect(destination=[planner_worker.hostname], timeout=2).active()
            assert any(
                item["id"] == planner_publish["id"] for item in active[planner_worker.hostname]
            )
            assert io_worker.hostname != planner_worker.hostname

            measured.refresh_from_db()
            pending.refresh_from_db()
            completed_submission = measured.result["diagnostic"]["submission"]
            waiting_submission = pending.result["diagnostic"]["submission"]
            assert completed_submission["provider_id"] != waiting_submission["provider_id"]
            with provider.lock:
                provider.files[(completed_submission["volume"], "output/stdout.txt")] = (
                    b"Measured the cohort"
                )
                provider.files[(completed_submission["volume"], "output/result.json")] = (
                    b'{"counts":{"yes":4}}'
                )
                provider.sandboxes[completed_submission["provider_id"]]["exit_code"] = 0

            campaign_tasks.advance.apply_async((str(campaign.pk),), queue=queues["io"]).get(
                timeout=20
            )
            measured.refresh_from_db()
            pending.refresh_from_db()
            assert measured.result["diagnostic"]["outcome"]["observations"] == {
                "counts": {"yes": 4}
            }
            assert measured.state == "completed" and pending.state == "executing"
            assert not release.is_set() and len(received) == 1

            training_campaigns.stop(campaign)
            campaign_tasks.reconcile.apply_async(queue=queues["io"]).get(timeout=20)
            settle(
                TaskLedger(),
                lambda: TrainingCampaign.objects.get(pk=campaign.pk).state == "stopped",
                timeout=20,
            )
            seed.job.refresh_from_db()
            pending.refresh_from_db()
            assert seed.job.status == "cancelled"
            assert pending.state == "completed"
            assert pending.result["diagnostic"]["submission"]["exit_confirmed_at"]
            assert provider.cancellations == [waiting_submission["provider_id"]]
            assert len(provider.effects) == 2
            assert not release.is_set() and len(received) == 1
            assert not TrainingCampaign.objects.get(pk=campaign.pk).evaluation_id
            planner = TrainingCampaignDecision.objects.get(campaign=campaign, state="cancelled")
            release.set()
            result = app.AsyncResult(planner_publish["id"])
            result.get(timeout=20, propagate=False)
            assert result.state == "FAILURE"
            planner.refresh_from_db()
            assert planner.state == "cancelled"
            assert campaign.trials.count() == 1
            assert len(provider.effects) == 2
    finally:
        release.set()
