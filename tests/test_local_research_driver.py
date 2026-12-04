import os
import time
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch
from uuid import UUID

import pytest
from django.utils import timezone
from factories import make_project, make_user
from test_execution_settlement import in_worker
from test_experiment_engine import flow
from test_research_qualification import qualification_case
from test_research_qualification import qualification_provider as qualification_provider
from test_training_campaigns import decision
from test_training_execution import event, execution_setup
from test_training_provider import staged

from overbae.management.commands.local_research_driver import (
    DeliveryQueue,
    reconcile_assignment,
    reconcile_selected_training,
    reconcile_training_job,
    reconciliation_batch,
)
from overbae.models import (
    Cell,
    ContextSnapshot,
    DataPartitionPlan,
    Dataset,
    DeployedModel,
    ExperimentExecution,
    FinetuningJob,
    NativeEvaluationPlan,
    ProjectMembership,
    ResearchAction,
    ResearchAssignment,
    TrainingCampaign,
    TrainingCampaignDecision,
    TrainingTrial,
)
from overbae.services import (
    experiment_checkpoints,
    experiment_engine,
    native_evaluation,
    research,
    research_agent,
    research_qualification,
    research_tools,
    training_campaigns,
    training_provider,
    training_submission,
)
from overbae.services.datasets import land
from overbae.services.research_contract import Benchmark
from overbae.tasks.data_partitions import build_plan
from overbae.tasks.finetuning import run_finetuning, settle_training_publication
from overbae.tasks.finetuning_reconciler import reconcile_job
from overbae.tasks.model_deployment import advance_model_deployment
from overbae.tasks.native_evaluation import advance_plan
from overbae.tasks.research import advance, advance_flow, dispatch_wakes, qualify, settle_stop
from overbae.tasks.training_campaigns import advance as advance_campaign
from overbae.tasks.training_preparation import inspect_preparation

pytestmark = [pytest.mark.django_db, pytest.mark.covers("recovery")]


def test_active_work_is_revisited_while_historical_cleanup_rotates():
    user = make_user()
    project = make_project(member=user)
    context = ContextSnapshot.objects.create(project=project, manifest={})
    common = {
        "project": project,
        "created_by": user,
        "context": context,
        "specification": {},
        "deadline": timezone.now() + timedelta(hours=1),
    }
    runs = ResearchAssignment.objects.bulk_create(
        [
            ResearchAssignment(
                **common,
                id=UUID(int=index),
                request_key=str(index),
                state=state,
            )
            for index, state in enumerate(
                ["running", "stopping", "blocked", *["completed"] * 24], start=1
            )
        ]
    )
    for index in range(2):
        TrainingCampaign.objects.create(
            **common,
            research_assignment=runs[3],
            request_key=str(index),
            state="running",
            runtime={},
        )
    outside_scope = ResearchAssignment.objects.create(
        **common, request_key="outside", state="running"
    )
    eligible = ResearchAssignment.objects.exclude(pk=outside_scope.pk)
    active = {run.pk for run in runs[:4]}
    visited = []
    cursor = None
    for expected_history_count in [10, 10, 3]:
        batch, cursor = reconciliation_batch(eligible, cursor)
        assert {run.pk for run in batch[:4]} == active
        assert len({run.pk for run in batch}) == len(batch)
        assert outside_scope.pk not in {run.pk for run in batch}
        history = [run.pk for run in batch[4:]]
        assert len(history) == expected_history_count
        visited.extend(history)
    assert visited == [run.pk for run in runs[4:]]
    assert cursor is None
    repeated, _ = reconciliation_batch(eligible, cursor)
    assert [run.pk for run in repeated[4:]] == visited[:10]


def test_terminal_campaign_receipts_receive_scoped_priority_until_retired(time_machine):
    time_machine.move_to(timezone.now(), tick=False)
    user = make_user()
    project = make_project(member=user)
    context = ContextSnapshot.objects.create(project=project, manifest={})
    common = {
        "project": project,
        "created_by": user,
        "context": context,
        "specification": {},
        "deadline": timezone.now() + timedelta(hours=1),
    }
    runs = ResearchAssignment.objects.bulk_create(
        [
            ResearchAssignment(
                **common, id=UUID(int=index), request_key=str(index), state="completed"
            )
            for index in range(1, 25)
        ]
    )
    campaigns = TrainingCampaign.objects.bulk_create(
        [
            TrainingCampaign(
                **common,
                research_assignment=run,
                request_key=str(run.pk),
                state="exhausted",
                runtime={},
            )
            for run in runs
        ]
    )
    outside = ResearchAssignment.objects.create(**common, request_key="outside", state="completed")
    outside_campaign = TrainingCampaign.objects.create(
        **common, research_assignment=outside, request_key="outside", state="exhausted", runtime={}
    )
    stale, excluded = [
        TrainingCampaignDecision.objects.create(
            campaign=campaign,
            revision=1,
            state="running",
            lease_expires_at=timezone.now() - timedelta(seconds=1),
            input={},
            reservation_usd=Decimal("0.12500000"),
            model="planner-fixture",
        )
        for campaign in [campaigns[-1], outside_campaign]
    ]
    TrainingCampaignDecision.objects.create(
        campaign=campaigns[0],
        revision=1,
        state="completed",
        lease_expires_at=timezone.now() - timedelta(seconds=1),
        input={},
        reservation_usd=Decimal("0.12500000"),
        model="planner-fixture",
        completed_at=timezone.now(),
    )
    eligible = ResearchAssignment.objects.filter(pk__in=[run.pk for run in runs])
    cursor, visited = None, []
    for expected in [runs[:10], runs[10:20]]:
        batch, cursor = reconciliation_batch(eligible, cursor)
        assert batch[0].pk == runs[-1].pk
        assert [run.pk for run in batch[1:]] == [run.pk for run in expected]
        assert len({run.pk for run in batch}) == len(batch)
        assert outside.pk not in {run.pk for run in batch}
        visited.extend(run.pk for run in batch[1:])

    selected = list(training_campaigns.reconcilable(batch[0].campaigns.all()))
    assert [campaign.pk for campaign in selected] == [campaigns[-1].pk]
    for campaign in selected:
        advance_campaign(str(campaign.pk))
    stale.refresh_from_db()
    excluded.refresh_from_db()
    campaigns[-1].refresh_from_db()
    assert stale.state == "failed" and stale.result["reason"] == "lease_expired"
    assert stale.usage == {} and stale.reservation_usd == Decimal("0.12500000")
    assert excluded.state == "running"
    assert campaigns[-1].state == "exhausted"
    assert not training_campaigns.reconcilable(batch[0].campaigns.all()).exists()

    batch, cursor = reconciliation_batch(eligible, cursor)
    visited.extend(run.pk for run in batch)
    assert visited == [run.pk for run in runs]
    assert cursor is None
    repeated, _ = reconciliation_batch(eligible, cursor)
    assert [run.pk for run in repeated] == [run.pk for run in runs[:10]]


@pytest.mark.covers("work-once")
@pytest.mark.parametrize(
    "reconciler", [reconcile_job, reconcile_training_job], ids=["global", "local"]
)
@pytest.mark.parametrize("job_state", ["submission_unknown", "preparing"])
@pytest.mark.parametrize("stop", [False, True], ids=["continue", "stop"])
def test_training_recovery_uses_the_admitted_sandbox_after_lost_acknowledgement(
    fake_modal, scripted, time_machine, reconciler, job_state, stop
):
    time_machine.move_to(timezone.now(), tick=False)
    execution, package = staged(fake_modal)
    job = execution.job
    development = Cell.objects.create(
        dataset=job.dataset,
        position=1,
        title="Development",
        state="ok",
        fingerprint="b" * 64,
    )
    user = make_user()
    ProjectMembership.objects.create(project=job.project, user=user)
    campaign = TrainingCampaign.objects.create(
        project=job.project,
        created_by=user,
        context=execution.context,
        request_key="lost-training-ack",
        fingerprint="lost-training-ack",
        specification={
            "inputs": {
                role: {"cell": str(cell.pk), "fingerprint": cell.fingerprint}
                for role, cell in (("train", job.cell), ("development", development))
            }
        },
        runtime={},
        deadline=timezone.now() + timedelta(hours=1),
    )
    TrainingTrial.objects.create(
        campaign=campaign,
        job=job,
        request_key="trial",
        fingerprint="trial",
        proposal={},
        reservation_usd=1,
    )
    job.provider = "modal"
    job.status = "preparing"
    job.celery_task_id = "lost-submission-task"
    job.triggered_by = user
    job.validation_dataset = development.dataset
    job.validation_cell = development
    job.validation_enabled = True
    job.requested_configuration = {"runtime": execution.program.manifest["runtime"]}
    job.save(
        update_fields=[
            "provider",
            "status",
            "celery_task_id",
            "triggered_by",
            "validation_dataset",
            "validation_cell",
            "validation_enabled",
            "requested_configuration",
        ]
    )
    training_submission.claim(job)
    training_submission.dispatching(job, package["run_id"])
    fake_modal.sandbox_create_error = TimeoutError("accepted but acknowledgement lost")
    with pytest.raises(TimeoutError):
        training_provider.launch(execution, package)
    if job_state == "submission_unknown":
        training_submission.unknown(job, fake_modal.sandbox_create_error)
    job.refresh_from_db()
    saved_intent = dict(job.provider_submission)
    sandbox = next(iter(fake_modal.sandboxes.values()))
    assert not job.remote_job_id
    assert job.status == job_state
    assert job.executions.count() == 1

    outside = FinetuningJob.objects.create(
        project=job.project,
        dataset=job.dataset,
        cell=job.cell,
        base_model=job.base_model,
        provider="modal",
        status="submission_unknown",
        provider_submission={"state": "unknown", "run_id": "outside-local-scope"},
    )
    if stop:
        training_campaigns.stop(campaign)
    time_machine.shift(timedelta(seconds=121))
    api = scripted(f"https://sandbox.test/{sandbox.object_id}")
    running = event(1, "state", {"state": "running"})
    api.reply(
        json_body={"identity": execution.program.fingerprint, "process": {"state": "running"}}
    )
    api.reply(json_body={"generation": 1, "events": [running]})
    if stop:
        api.reply(json_body={})
    target = job.pk if reconciler is reconcile_training_job else job
    with patch.object(advance_campaign, "delay"):
        for _ in range(2):
            reconciler(target, active_task_ids=set())
            job.refresh_from_db()
            execution.refresh_from_db()
            if (stop and job.status == "cancelled") or (not stop and execution.state == "running"):
                break
    assert job.remote_job_id == f"training:{execution.pk}"
    assert execution.provider_id == sandbox.object_id
    assert job.provider_submission["attempt"] == saved_intent["attempt"]
    assert job.provider_submission["run_id"] == saved_intent["run_id"]
    assert job.provider_submission["dispatch_at"] == saved_intent["dispatch_at"]
    assert len(fake_modal.sandboxes) == job.executions.count() == 1
    outside.refresh_from_db()
    assert not outside.remote_job_id
    assert outside.provider_submission == {"state": "unknown", "run_id": "outside-local-scope"}
    if stop:
        assert sandbox.exit_code is not None
        assert execution.submission["exit_confirmed_at"]
        assert job.status == "cancelled"
        advance_campaign(str(campaign.pk))
        campaign.refresh_from_db()
        assert campaign.state == "stopped"
        reconciler(target, active_task_ids=set())
    else:
        assert job.status == "running"
        assert execution.state == "running"
        api.reply(
            json_body={"identity": execution.program.fingerprint, "process": {"state": "running"}}
        )
        api.reply(json_body={"generation": 1, "events": [running]})
        with patch.object(advance_campaign, "delay"):
            reconciler(target, active_task_ids=set())
    assert len(fake_modal.sandboxes) == job.executions.count() == 1


@pytest.mark.parametrize("delivery_source", ["broker", "outstanding"])
def test_local_training_dispatch_remains_deduplicated_without_worker_inventory(
    time_machine, delivery_source
):
    time_machine.move_to(timezone.now(), tick=False)
    job, _ = execution_setup()
    time_machine.shift(timedelta(seconds=121))
    deliveries = DeliveryQueue()
    with patch.object(run_finetuning, "delay") as dispatch:
        dispatch.return_value.ready.return_value = False
        for _ in range(3):
            outcome = reconcile_training_job(job.pk, active_task_ids=None)
            assert outcome == "dispatch"
            deliveries.enqueue(run_finetuning, job_id=str(job.pk))
            if delivery_source == "broker":
                deliveries.outstanding.clear()
            else:
                deliveries.pending.clear()
            time_machine.shift(timedelta(seconds=180))
        dispatch.assert_called_once_with(job_id=str(job.pk))
    job.refresh_from_db()
    assert job.status == "queued"
    assert not job.provider_submission
    assert not job.remote_job_id


@pytest.fixture
def local_benchmark_case(
    django_capture_on_commit_callbacks, fake_llm, scripted, settings, monkeypatch
):
    settings.CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": os.environ.get("TEST_PROVIDER_REDIS_URL", "redis://localhost:6379/15"),
        }
    }
    monkeypatch.setenv("JEV_REQUESTS_PER_MINUTE", "10000000")
    monkeypatch.setenv("JEV_TOKENS_PER_SECOND", "10000000")
    fake_llm.catalog_payload = [
        {
            "id": "openai/gpt-4o",
            "name": "GPT",
            "context_length": 128000,
            "supported_parameters": ["logprobs", "top_logprobs"],
            "pricing": {"prompt": "0.000001", "completion": "0.000002"},
        }
    ]
    scripted("https://openrouter.ai/api/v1/chat/completions").reply(
        json_body={
            "id": "retained-completion",
            "model": "openai/gpt-4o",
            "usage": {"cost": 0.001},
            "choices": [
                {
                    "logprobs": {
                        "content": [
                            {
                                "token": "A",
                                "top_logprobs": [
                                    {"token": "A", "logprob": -0.1},
                                    {"token": "B", "logprob": -2.3},
                                ],
                            }
                        ]
                    }
                }
            ],
        }
    )
    user = make_user()
    project = make_project(member=user)
    dataset = Dataset.objects.create(project=project, name="Development", intent="train")
    land.land_rows(dataset, [decision("development", index) for index in range(4)], user=user)
    dataset.refresh_from_db()
    cell = dataset.active_cell

    def admit(key):
        with (
            patch.object(advance_plan, "delay") as lost,
            patch.object(dispatch_wakes, "delay"),
            django_capture_on_commit_callbacks(execute=True),
        ):
            owner = research.create(
                project,
                user=user,
                request_key=key,
                objective="Compare development measurements",
                task={"deliverable": "Measured benchmark"},
                budget={"max_model_calls": 1},
                context_roots=[f"cell:{cell.pk}"],
            )
            request = Benchmark(
                operation="run",
                phase="development",
                cell=cell.pk,
                baseline="base",
                participants=[
                    {
                        "key": "base",
                        "name": "Base",
                        "kind": "external",
                        "model": "openai/gpt-4o",
                    }
                ],
                max_seconds=300,
            )
            action = research.claim(
                owner.agents.get(parent__isnull=True),
                "benchmark",
                "benchmark",
                request.model_dump(mode="json"),
            )
            result = research_tools.invoke(action)
            research.complete(action, result, cost=0)
        plan = NativeEvaluationPlan.objects.get(pk=result["id"])
        lost.assert_called_once_with(str(plan.pk))
        assert not owner.campaigns.exists()
        return owner, plan

    return admit


@pytest.mark.covers("work-once")
@pytest.mark.parametrize("lost_stage", ["launch", "next_stage"])
def test_local_benchmark_recovery_delivers_the_retained_plan(
    local_benchmark_case, decisions, lost_stage, django_capture_on_commit_callbacks
):
    owner, plan = local_benchmark_case("recover")
    outside, outside_plan = local_benchmark_case("outside")
    if lost_stage == "next_stage":
        with (
            patch.object(advance_plan, "apply_async") as lost,
            patch.object(dispatch_wakes, "delay"),
            django_capture_on_commit_callbacks(execute=True),
        ):
            advance_plan(str(plan.pk))
        assert lost.call_count
        plan.refresh_from_db()
        assert plan.calls["verify_inputs"]["state"] == "completed"
    retained_key = plan.request_key
    deliveries = DeliveryQueue()
    with patch.object(advance, "delay"), patch.object(advance_plan, "delay") as dispatch:
        dispatch.return_value.ready.return_value = False
        for _ in range(3):
            batch, _ = reconciliation_batch(ResearchAssignment.objects.filter(pk=owner.pk))
            assert [run.pk for run in batch] == [owner.pk]
            reconcile_assignment(batch[0], deliveries.enqueue)
        dispatch.assert_called_once_with(str(plan.pk))

    for _ in range(2):
        for stage in (
            "verify_inputs",
            "final_base",
            "final_base",
            "score",
        ):
            native_evaluation.advance(plan.pk, stage=stage)
    plan.refresh_from_db()
    outside_plan.refresh_from_db()
    assert plan.state == "completed", plan.error
    assert plan.results["completion"]["status"] == "complete"
    assert NativeEvaluationPlan.objects.filter(request_key=retained_key).count() == 1
    assert decisions.cloud.spawns() == []
    assert outside_plan.state == "queued" and outside_plan.calls == {}
    assert outside.state == "running"
    with patch.object(advance, "delay"), patch.object(advance_plan, "delay") as dispatch:
        reconcile_assignment(owner, DeliveryQueue().enqueue)
    dispatch.assert_not_called()


@pytest.mark.covers("work-once")
@pytest.mark.parametrize("state", ["completed", "unmet"])
def test_local_qualification_recovery_keeps_terminal_owner_and_original_receipt(
    qualification_provider, state
):
    owner, receipt, _ = qualification_case(state=state)
    outside, excluded, _ = qualification_case()
    deliveries = DeliveryQueue()
    with patch.object(qualify, "delay") as dispatch:
        dispatch.return_value.ready.return_value = False
        for _ in range(3):
            batch, _ = reconciliation_batch(ResearchAssignment.objects.filter(pk=owner.pk))
            assert [run.pk for run in batch] == [owner.pk]
            reconcile_assignment(batch[0], deliveries.enqueue)
        dispatch.assert_called_once_with(str(receipt.pk))
    qualify(str(receipt.pk))
    qualify(str(receipt.pk))
    owner.refresh_from_db()
    receipt.refresh_from_db()
    excluded.refresh_from_db()
    assert owner.state == state
    assert receipt.state == "completed", receipt.result
    assert receipt.result["rows"] == 4
    assert owner.artifacts.filter(kind="evaluation").count() == 1
    assert owner.agents.get(parent__isnull=True).actions.filter(tool="qualification").count() == 1
    assert len(qualification_provider.cloud.sandboxes) == 1
    assert excluded.state == "pending" and excluded.started_at is None
    assert outside.artifacts.filter(kind="evaluation").count() == 0
    with patch.object(qualify, "delay") as dispatch:
        reconcile_assignment(owner, DeliveryQueue().enqueue)
    dispatch.assert_not_called()


@pytest.mark.parametrize("kind", ["benchmark", "qualification"])
def test_terminal_measurement_receipts_take_priority_over_historical_cleanup(
    local_benchmark_case, qualification_provider, decisions, kind
):
    if kind == "benchmark":
        owner, receipt = local_benchmark_case("priority")
        outside, excluded = local_benchmark_case("outside-priority")
        lead = owner.agents.get(parent__isnull=True)
        last = research.claim(lead, "last-model", "model", {})
        research.complete(last, {}, cost=0)
        research_agent.think(research_agent.lease(lead.pk), 1)
        owner.refresh_from_db()
        assert owner.state == "exhausted" and owner.result["reason"] == "model_call_limit"
    else:
        owner, receipt, _ = qualification_case()
        outside, excluded, _ = qualification_case()
    common = {
        "project": owner.project,
        "created_by": owner.created_by,
        "context": owner.context,
        "specification": {},
        "deadline": timezone.now() + timedelta(hours=1),
    }
    history = ResearchAssignment.objects.bulk_create(
        [
            ResearchAssignment(
                **common, id=UUID(int=index), request_key=f"history-{index}", state="completed"
            )
            for index in range(1, 25)
        ]
    )
    eligible = ResearchAssignment.objects.filter(pk__in=[owner.pk, *[run.pk for run in history]])
    for _ in range(2):
        batch, cursor = reconciliation_batch(eligible)
        assert batch[0].pk == owner.pk
        assert len(batch) == 11 and len({run.pk for run in batch}) == 11
        assert outside.pk not in {run.pk for run in batch}
        assert [run.pk for run in batch[1:]] == [run.pk for run in history[:10]]
        assert cursor == history[9].pk
    if kind == "benchmark":
        for stage in (
            "verify_inputs",
            "final_base",
            "final_base",
            "score",
        ):
            native_evaluation.advance(receipt.pk, stage=stage)
        receipt.refresh_from_db()
        assert receipt.state == "completed", receipt.error
    else:
        qualify(str(receipt.pk))
        receipt.refresh_from_db()
        assert receipt.state == "completed", receipt.result
    retired, _ = reconciliation_batch(eligible)
    assert [run.pk for run in retired] == [run.pk for run in history[:10]]
    excluded.refresh_from_db()
    assert excluded.state == ("queued" if kind == "benchmark" else "pending")


@pytest.mark.covers("spend-stops")
@pytest.mark.parametrize("kind", ["benchmark", "qualification"])
def test_local_measurement_recovery_preserves_an_explicit_stop(
    local_benchmark_case, qualification_provider, kind
):
    if kind == "benchmark":
        owner, receipt = local_benchmark_case("stopped")
    else:
        owner, receipt, _ = qualification_case()
    with patch.object(settle_stop, "delay"):
        research.stop(owner)
    with patch.object(advance_plan, "delay") as benchmark, patch.object(qualify, "delay") as final:
        for _ in range(2):
            reconcile_assignment(owner, DeliveryQueue().enqueue)
    receipt.refresh_from_db()
    assert receipt.state == ("cancelled" if kind == "benchmark" else "denied")
    benchmark.assert_not_called()
    final.assert_not_called()
    assert not qualification_provider.cloud.sandboxes
    assert qualification_provider.cloud.spawns() == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.covers("spend-stops")
def test_local_recovery_settles_a_qualification_with_a_lost_worker_result(
    qualification_provider, time_machine
):
    time_machine.move_to(timezone.now(), tick=False)
    owner, receipt, _ = qualification_case()
    outside, excluded, _ = qualification_case()
    provider = qualification_provider
    provider.hold_result = True
    with in_worker(lambda: research_qualification.execute(receipt.pk)) as future:
        try:
            assert provider.active.wait(20), "The qualification did not reach its provider"
            receipt.refresh_from_db()
            original = {
                key: receipt.result[key] for key in ("sandbox", "sandbox_name", "environment")
            }
            time_machine.shift(timedelta(seconds=241))
            with patch.object(qualify, "delay") as dispatch:
                for _ in range(2):
                    reconcile_assignment(owner, DeliveryQueue().enqueue)
            dispatch.assert_not_called()
            receipt.refresh_from_db()
            assert receipt.state == "denied"
            assert receipt.result["sandbox_cleanup_exit_code"] == 137
            assert {key: receipt.result[key] for key in original} == original
        finally:
            provider.release_result.set()
        future.result(timeout=20)
    receipt.refresh_from_db()
    excluded.refresh_from_db()
    assert receipt.state == "denied"
    assert not research_qualification.pending_actions([owner.pk]).exists()
    assert not owner.artifacts.filter(kind="evaluation").exists()
    assert len(provider.cloud.sandboxes) == 1
    assert excluded.state == "pending" and excluded.started_at is None
    assert outside.artifacts.filter(kind="evaluation").count() == 0


@pytest.mark.parametrize("task", [advance_plan, qualify], ids=["benchmark", "qualification"])
def test_unacknowledged_measurement_delivery_requires_a_later_worker_observation(
    task, time_machine
):
    time_machine.move_to(timezone.now(), tick=False)
    now = time.time()
    deliveries = DeliveryQueue()
    deliveries.update_inventory(set(), observed_at=now)
    assert deliveries.reservation_pending(task.name, "lost-delivery", now - 29)
    assert not deliveries.reservation_pending(task.name, "lost-delivery", now - 31)
    assert deliveries.reservation_pending(task.name, "lost-delivery", None)

    deliveries.update_inventory({"lost-delivery"}, observed_at=now)
    assert deliveries.reservation_pending(task.name, "lost-delivery", now - 301)
    deliveries.update_inventory(None, observed_at=now)
    assert deliveries.reservation_pending(task.name, "lost-delivery", now - 301)
    deliveries.update_inventory(set(), observed_at=now - 61)
    assert deliveries.reservation_pending(task.name, "lost-delivery", now - 301)
    deliveries.update_inventory(set(), observed_at=now - 32)
    assert deliveries.reservation_pending(task.name, "lost-delivery", now - 31)
    deliveries.update_inventory(set(), observed_at=now - 31)
    assert deliveries.reservation_pending(task.name, "lost-delivery", now - 31)
    deliveries.update_inventory(set(), observed_at=now + 1)
    assert deliveries.reservation_pending(task.name, "lost-delivery", now - 31)

    deliveries.update_inventory(set(), observed_at=now)
    assert not deliveries.reservation_pending(task.name, "lost-delivery", now - 31)


def test_other_unacknowledged_deliveries_keep_their_existing_grace(time_machine):
    time_machine.move_to(timezone.now(), tick=False)
    now = time.time()
    deliveries = DeliveryQueue()
    deliveries.update_inventory(set(), observed_at=now)
    assert deliveries.reservation_pending(run_finetuning.name, "training-delivery", now - 31)
    assert not deliveries.reservation_pending(run_finetuning.name, "training-delivery", now - 301)
    deliveries.update_inventory({"training-delivery"}, observed_at=now)
    assert deliveries.reservation_pending(run_finetuning.name, "training-delivery", now - 301)
    deliveries.update_inventory(None, observed_at=now)
    assert deliveries.reservation_pending(run_finetuning.name, "training-delivery", now - 301)
    assert not deliveries.reservation_pending(advance.name, "lead-delivery", now - 301)


@pytest.mark.parametrize(
    "task,args,kwargs,grace",
    [
        pytest.param(advance_flow, (str(UUID(int=101)),), {}, 300, id="flow"),
        pytest.param(advance_campaign, (str(UUID(int=102)),), {}, 300, id="campaign"),
        pytest.param(inspect_preparation, (str(UUID(int=103)),), {}, 300, id="preparation"),
        pytest.param(run_finetuning, (), {"job_id": str(UUID(int=104))}, 300, id="training"),
        pytest.param(settle_training_publication, (str(UUID(int=105)),), {}, 300, id="publication"),
        pytest.param(
            advance_model_deployment,
            (),
            {"deployment_id": str(UUID(int=106))},
            300,
            id="deployment",
        ),
        pytest.param(advance_plan, (str(UUID(int=107)),), {}, 30, id="benchmark"),
        pytest.param(qualify, (str(UUID(int=108)),), {}, 30, id="qualification"),
    ],
)
def test_executor_redelivery_keeps_arguments_and_requires_fresh_worker_absence(
    task, args, kwargs, grace
):
    deliveries = DeliveryQueue()
    with patch.object(task, "delay") as dispatch:
        dispatch.return_value.id = "original-delivery"
        dispatch.return_value.ready.return_value = False
        deliveries.enqueue(task, *args, **kwargs)
        key, (result, submitted_at) = next(iter(deliveries.outstanding.items()))
        deliveries.outstanding[key] = (result, submitted_at - grace - 1)
        deliveries.update_inventory(set())
        deliveries.enqueue(task, *args, **kwargs)
        dispatch.assert_called_once_with(*args, **kwargs)
        deliveries.pending.clear()
        deliveries.update_inventory(None)
        deliveries.enqueue(task, *args, **kwargs)
        dispatch.assert_called_once()
        deliveries.update_inventory({result.id})
        deliveries.enqueue(task, *args, **kwargs)
        dispatch.assert_called_once()
        deliveries.update_inventory(
            set(), observed_at=time.time() - 61, observed_monotonic=time.monotonic() - 61
        )
        deliveries.enqueue(task, *args, **kwargs)
        dispatch.assert_called_once()
        deliveries.update_inventory(set())
        deliveries.enqueue(task, *args, **kwargs)
        assert dispatch.call_count == 2
        assert all(call.args == args and call.kwargs == kwargs for call in dispatch.call_args_list)
        deliveries.pending.clear()
        deliveries.update_inventory(set())
        deliveries.enqueue(task, *args, **kwargs)
        assert dispatch.call_count == 2


@pytest.mark.parametrize(
    "task",
    [
        advance_flow,
        advance_campaign,
        inspect_preparation,
        run_finetuning,
        settle_training_publication,
        advance_model_deployment,
    ],
    ids=["flow", "campaign", "preparation", "training", "publication", "deployment"],
)
def test_unacknowledged_executor_delivery_requires_current_worker_absence(task, time_machine):
    time_machine.move_to(timezone.now(), tick=False)
    now = time.time()
    deliveries = DeliveryQueue()
    deliveries.update_inventory(set(), observed_at=now)
    assert deliveries.reservation_pending(task.name, "lost-delivery", now - 299)
    assert not deliveries.reservation_pending(task.name, "lost-delivery", now - 301)
    deliveries.update_inventory(None, observed_at=now)
    assert deliveries.reservation_pending(task.name, "lost-delivery", now - 301)
    deliveries.update_inventory({"lost-delivery"}, observed_at=now)
    assert deliveries.reservation_pending(task.name, "lost-delivery", now - 301)
    deliveries.update_inventory(set(), observed_at=now - 61)
    assert deliveries.reservation_pending(task.name, "lost-delivery", now - 301)
    deliveries.update_inventory(set(), observed_at=now + 1)
    assert deliveries.reservation_pending(task.name, "lost-delivery", now - 301)


@pytest.mark.parametrize("task", [advance_plan, qualify], ids=["benchmark", "qualification"])
def test_worker_inspection_started_before_delivery_cannot_authorize_retry(task):
    deliveries = DeliveryQueue()
    with patch.object(task, "delay") as dispatch:
        dispatch.return_value.id = "original-delivery"
        dispatch.return_value.ready.return_value = False
        deliveries.enqueue(task, "retained-record")
        key, (result, _) = next(iter(deliveries.outstanding.items()))
        wall, monotonic = time.time(), time.monotonic()
        deliveries.outstanding[key] = (result, monotonic - 31)
        deliveries.pending.clear()
        deliveries.update_inventory(set(), observed_at=wall - 32, observed_monotonic=monotonic - 32)
        deliveries.enqueue(task, "retained-record")
        dispatch.assert_called_once_with("retained-record")
        deliveries.update_inventory(set())
        deliveries.enqueue(task, "retained-record")
        assert dispatch.call_count == 2
        assert all(call.args == ("retained-record",) for call in dispatch.call_args_list)


def test_temporal_wake_redelivery_keeps_its_existing_unknown_inventory_fallback():
    deliveries = DeliveryQueue()
    with patch.object(advance, "delay") as dispatch:
        dispatch.return_value.ready.return_value = False
        deliveries.enqueue(advance, "retained-agent", wake=True)
        key, (result, submitted_at) = next(iter(deliveries.outstanding.items()))
        deliveries.outstanding[key] = (result, submitted_at - 301)
        deliveries.update_inventory(None)
        deliveries.enqueue(advance, "retained-agent", wake=True)
        dispatch.assert_called_once_with("retained-agent", wake=True)
        deliveries.pending.clear()
        deliveries.enqueue(advance, "retained-agent", wake=True)
        assert dispatch.call_count == 2
        assert all(
            call.args == ("retained-agent",) and call.kwargs == {"wake": True}
            for call in dispatch.call_args_list
        )


@pytest.mark.covers("work-once")
def test_recovered_training_delivery_cannot_replace_an_unknown_provider_submission(fake_modal):
    execution, package = staged(fake_modal)
    job = execution.job
    training_submission.claim(job)
    training_submission.dispatching(job, package["run_id"])
    fake_modal.sandbox_create_error = TimeoutError("Provider accepted but acknowledgement was lost")
    with pytest.raises(TimeoutError):
        training_provider.launch(execution, package)
    training_submission.unknown(job, fake_modal.sandbox_create_error)
    job.refresh_from_db()
    execution.refresh_from_db()
    job_receipt, execution_receipt = dict(job.provider_submission), dict(execution.submission)
    deliveries = DeliveryQueue()
    with patch.object(run_finetuning, "delay") as dispatch:
        dispatch.return_value.id = "lost-training-delivery"
        dispatch.return_value.ready.return_value = False
        deliveries.enqueue(run_finetuning, job_id=str(job.pk))
        key, (result, submitted_at) = next(iter(deliveries.outstanding.items()))
        deliveries.outstanding[key] = (result, submitted_at - 301)
        deliveries.pending.clear()
        deliveries.update_inventory(set())
        deliveries.enqueue(run_finetuning, job_id=str(job.pk))
        assert dispatch.call_count == 2
        attempts = list(dispatch.call_args_list)
    for attempt in attempts:
        assert run_finetuning(*attempt.args, **attempt.kwargs) == {"status": "submission_unknown"}
    job.refresh_from_db()
    execution.refresh_from_db()
    assert job.provider_submission == job_receipt
    assert execution.submission == execution_receipt
    assert job.executions.count() == len(fake_modal.sandboxes) == 1
    assert not job.remote_job_id and not execution.provider_id


@pytest.mark.django_db(transaction=True)
@pytest.mark.covers("work-once")
def test_recovered_saved_flow_delivery_finishes_the_original_execution_once():
    with experiment_checkpoints.store() as store:
        store.setup()
    with patch.object(dispatch_wakes, "delay"):
        experiment, user = flow()
        run = experiment_engine.start(
            experiment,
            user,
            revision=2,
            request_key="recover-original-flow",
            budget={},
            parameters={"seed": 11},
        )
        execution = run.execution
        identity = (execution.pk, execution.revision_id, execution.fingerprint)
        deliveries = DeliveryQueue()
        with patch.object(advance_flow, "delay") as dispatch:
            dispatch.return_value.id = "lost-flow-delivery"
            dispatch.return_value.ready.return_value = False
            deliveries.enqueue(advance_flow, str(execution.pk))
            key, (result, submitted_at) = next(iter(deliveries.outstanding.items()))
            deliveries.outstanding[key] = (result, submitted_at - 301)
            deliveries.pending.clear()
            deliveries.update_inventory(set())
            deliveries.enqueue(advance_flow, str(execution.pk))
            assert dispatch.call_count == 2
            attempts = list(reversed(dispatch.call_args_list))
        for attempt in attempts:
            advance_flow(*attempt.args, **attempt.kwargs)
        partition = DataPartitionPlan.objects.get(project=experiment.project)
        retained_action = execution.nodes.get(node="partition").action_id
        assert retained_action is not None
        assert execution.nodes.get(node="partition").state == "waiting"
        pending = []
        reconcile_assignment(
            run, lambda task, *args, **kwargs: pending.append((task, args, kwargs))
        )
        partition_deliveries = [item for item in pending if item[0] == build_plan]
        assert partition_deliveries == [(build_plan, (str(partition.pk),), {})]
        for task, args, kwargs in partition_deliveries:
            task(*args, **kwargs)
        advance_flow(*attempts[0].args, **attempts[0].kwargs)
        run.refresh_from_db()
        assert run.state == "completed", run.result
        outputs = run.result["outputs"]
        assert outputs["training"]["fingerprint"] and outputs["development"]["fingerprint"]
        advance_flow(*attempts[1].args, **attempts[1].kwargs)
    run.refresh_from_db()
    execution.refresh_from_db()
    partition.refresh_from_db()
    assert (execution.pk, execution.revision_id, execution.fingerprint) == identity
    assert ExperimentExecution.objects.filter(revision__experiment=experiment).count() == 1
    assert DataPartitionPlan.objects.filter(project=experiment.project).count() == 1
    assert partition.state == "completed" and partition.members.count() == 2
    assert execution.nodes.get(node="partition").action_id == retained_action
    assert run.result["outputs"] == outputs
    assert not ResearchAction.objects.filter(agent__assignment=run, tool="model").exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("owner_state", "reason", "partition_state", "live_lease", "recoverable"),
    [
        ("running", "", "running", True, False),
        ("running", "", "running", False, True),
        ("exhausted", "model_call_limit", "queued", False, True),
        ("blocked", "model_provider_unavailable", "queued", False, True),
        ("cancelled", "", "queued", False, False),
    ],
)
def test_partition_recovery_respects_continuation_and_worker_leases(
    owner_state, reason, partition_state, live_lease, recoverable
):
    with experiment_checkpoints.store() as store:
        store.setup()
    experiment, user = flow()
    run = experiment_engine.start(
        experiment, user, revision=2, request_key="partition-owner", budget={}
    )
    experiment_engine.advance(run.pk)
    partition = DataPartitionPlan.objects.get(project=experiment.project)
    partition.state = partition_state
    partition.lease_until = timezone.now() + timedelta(seconds=300 if live_lease else -1)
    partition.save(update_fields=["state", "lease_until"])
    outside = DataPartitionPlan.objects.create(
        project=partition.project,
        source_cell=partition.source_cell,
        source_fingerprint=partition.source_fingerprint,
        recipe=partition.recipe,
        request_key="unrelated-partition",
        name="Unrelated partition",
    )
    run.state, run.result = owner_state, {"reason": reason}
    run.save(update_fields=["state", "result"])
    pending = []
    reconcile_assignment(run, lambda task, *args, **kwargs: pending.append((task, args)))
    selected = [args[0] for task, args in pending if task == build_plan]
    assert selected == ([str(partition.pk)] if recoverable else [])
    outside.refresh_from_db()
    assert outside.state == "queued" and outside.attempt is None


def test_explicit_standalone_training_scope_collects_events_without_driving_other_jobs(
    fake_modal, scripted
):
    execution, package = staged(fake_modal)
    provider = training_provider.launch(execution, package)
    job = execution.job
    job.status = "running"
    job.remote_job_id = f"training:{execution.pk}"
    job.requested_configuration = {"runtime": execution.program.manifest["runtime"]}
    job.save(update_fields=["status", "remote_job_id", "requested_configuration"])
    outside = FinetuningJob.objects.create(
        project=job.project,
        dataset=job.dataset,
        cell=job.cell,
        base_model=job.base_model,
        provider="modal",
        status="queued",
    )
    api = scripted(f"https://sandbox.test/{provider}")
    api.reply(
        json_body={"identity": execution.program.fingerprint, "process": {"state": "running"}}
    )
    api.reply(json_body={"generation": 1, "events": [event(1, "state", {"state": "running"})]})
    api.reply(json_body={})
    deliveries = []

    def enqueue(task, *args, **kwargs):
        deliveries.append((task, args, kwargs))

    def observe(selected):
        reconcile_training_job(selected.pk, active_task_ids=set())

    reconcile_selected_training([], enqueue, observe)
    execution.refresh_from_db()
    assert execution.observed_sequence == 0
    reconcile_selected_training([str(job.pk)], enqueue, observe)
    execution.refresh_from_db()
    outside.refresh_from_db()
    assert execution.state == "running" and execution.observed_sequence == 1
    assert outside.status == "queued" and not outside.remote_job_id
    assert all(
        task.name == "overbae.tasks.training_agent.inspect_execution" for task, _, _ in deliveries
    )


def test_scoped_standalone_deployment_is_reconciled_without_research_lease():
    job, _ = execution_setup()
    job.status = "deploying"
    job.save(update_fields=["status"])
    deployed = DeployedModel.objects.get(finetuning_job=job)
    deployed.status = "queued"
    deployed.deployment_stage = "base"
    deployed.deployment_next_poll_at = timezone.now()
    deployed.save()
    deliveries = []
    reconcile_selected_training(
        [],
        lambda task, *args, **kwargs: deliveries.append((task.name, kwargs)),
        lambda selected: pytest.fail("Completed training must not be resubmitted"),
        project_ids=[str(job.project_id)],
        created_since=job.created_at - timedelta(seconds=1),
    )
    assert (
        "overbae.tasks.model_deployment.advance_model_deployment",
        {"deployment_id": str(deployed.pk)},
    ) in deliveries
    deliveries.clear()
    reconcile_selected_training(
        [],
        lambda task, *args, **kwargs: deliveries.append((task.name, kwargs)),
        lambda job: None,
        project_ids=[str(job.project_id)],
        created_since=job.created_at + timedelta(seconds=1),
    )
    assert not deliveries
