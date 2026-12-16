from datetime import timedelta

import modal
import pytest
from django.utils import timezone
from test_research_team import assignment
from test_research_workshop import source_assignment

from overbae.models import (
    DataPartitionPlan,
    DatasetPipelineRun,
    DecisionProviderRequest,
    DeployedModel,
    InferenceRequest,
    NativeEvaluationPlan,
    ResearchAction,
    ResearchAssignment,
    ResearchExperiment,
    ResearchExperimentRevision,
    ResearchExperimentTrigger,
    ResearchTriggerEvent,
    ResearchTriggerFire,
)
from overbae.services import (
    execution_mandates,
    research,
    research_agent,
    research_effects,
    research_tools,
    research_triggers,
    research_workshop,
)
from overbae.services.workshop_agent import agent as workshop_agent
from overbae.services.workshop_agent import sandbox as workshop_sandbox

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("state-machines")]


def settings_for(
    experiment,
    *,
    kind="schedule",
    target="investigate",
    authority="observe",
    dataset=None,
    assignment=None,
):
    roots = [
        f"cell:{node['config']['cell']}"
        for node in experiment.revisions.get(number=experiment.version).document["nodes"]
        if node["kind"] == "data"
    ]
    if dataset:
        roots = [f"dataset:{dataset.pk}"]
    configuration = {
        "mandate": execution_mandates.admission(
            roots=roots, experiment=experiment.pk, authority=authority
        ),
        "budget": {"max_seconds": 600},
        "revision": "current",
    }
    if kind == "dataset":
        configuration["dataset"] = str(dataset.pk)
    if kind == "api":
        configuration["event_name"] = "measurements_ready"
    if assignment:
        configuration["assignment"] = str(assignment.pk)
    return {
        "kind": kind,
        "target": target,
        "instruction": "Inspect the retained evidence and report the next justified action.",
        "every_hours": 6 if kind in {"schedule", "failing_traces"} else None,
        "max_sends": 3,
        "configuration": configuration,
    }


def subscription(experiment, user, **overrides):
    settings = settings_for(experiment, **overrides)
    response = research_triggers.create(experiment, user, request_key="subscription", **settings)
    return ResearchExperimentTrigger.objects.get(pk=response["id"]), settings


def occurrence(trigger):
    ResearchExperimentTrigger.objects.filter(pk=trigger.pk).update(
        next_at=timezone.now() - timedelta(seconds=1)
    )
    research_triggers.match_source(trigger.pk)
    return trigger.fires.order_by("received_at", "pk").last()


def terminal(run):
    ResearchAssignment.objects.filter(pk=run.pk).update(
        state="completed", completed_at=timezone.now()
    )


def payload(key="event", **overrides):
    return {
        "event_name": "measurements_ready",
        "occurred_at": timezone.now().isoformat(),
        "bindings": {},
        "request_key": key,
        **overrides,
    }


@pytest.mark.covers("metrics-math")
def test_archived_trigger_metrics_measure_duplicates_and_post_wake_decisions():
    owner, lead = assignment()
    experiment = ResearchExperiment.objects.create(
        project=owner.project,
        created_by=owner.created_by,
        request_key="archived-metrics",
        fingerprint="a" * 64,
        name="Retained trigger history",
        objective="Inspect evidence",
        version=1,
    )
    owner.experiment_revision = ResearchExperimentRevision.objects.create(
        experiment=experiment,
        number=1,
        document={"nodes": [], "edges": []},
        fingerprint="b" * 64,
        request_key="original",
    )
    owner.save(update_fields=["experiment_revision"])
    trigger = ResearchExperimentTrigger.objects.create(
        experiment=experiment,
        created_by=owner.created_by,
        request_key="archived-trigger",
        fingerprint="c" * 64,
        kind="api",
        target="wake",
        instruction="Inspect evidence",
        next_at=timezone.now(),
        sends=1,
        enabled=False,
    )
    event = ResearchTriggerEvent.objects.create(
        project=owner.project,
        experiment=experiment,
        created_by=owner.created_by,
        source_kind="api",
        source_id="original-event",
        source_version="1",
        fingerprint="d" * 64,
        payload={},
        occurred_at=timezone.now(),
        duplicate_deliveries=1,
    )
    fire = ResearchTriggerFire.objects.create(
        trigger=trigger,
        event=event,
        assignment=owner,
        occurrence_key="original-event",
        request_key="original-fire",
        trigger_version=1,
        trigger_snapshot={},
        fingerprint="e" * 64,
        state="completed",
        settled_at=timezone.now(),
        next_attempt_at=timezone.now(),
    )
    fire.admitted_at = fire.received_at + timedelta(seconds=1)
    fire.save(update_fields=["admitted_at"])
    ResearchAction.objects.create(
        agent=lead,
        request_key="before-wake",
        fingerprint="f" * 64,
        tool="model",
        state="succeeded",
        started_at=fire.received_at - timedelta(seconds=50),
    )
    empty = research_triggers.inspect(experiment)["metrics"]
    assert empty["duplicate_events"] == 1
    assert empty["mean_event_to_decision_seconds"] is None
    assert empty["oldest_pending_fire_seconds"] is None
    ResearchAction.objects.create(
        agent=lead,
        request_key="after-wake",
        fingerprint="f" * 64,
        tool="model",
        state="succeeded",
        started_at=fire.admitted_at + timedelta(seconds=2),
    )
    metrics = research_triggers.inspect(experiment)["metrics"]
    assert metrics["mean_event_to_decision_seconds"] == pytest.approx(3)
    assert metrics["pending_fires"] == 0


@pytest.mark.covers("recovery")
def test_cancelled_independent_assignment_settles_its_original_unknown_workspace(fake_modal):
    owner, lead, dataset = source_assignment()
    action = research.claim(
        lead,
        "prepare-trigger-input",
        "workshop",
        {
            "operation": "prepare",
            "source_cell": str(dataset.active_cell.pk),
            "objective": "Inspect the admitted development rows",
        },
    )
    research.complete(action, research_tools.invoke(action), cost=0)
    task = research_workshop.owned(owner).get()
    fake_modal.sandbox_create_error = modal.exception.Error("creation acknowledgement lost")
    with pytest.raises(modal.exception.Error):
        workshop_sandbox.attach(task)
    fake_modal.sandbox_create_error = None
    fake_modal.sandbox_lookup_error = modal.exception.NotFoundError("not yet visible")
    task.refresh_from_db()
    intent_name = task.workspace["name"]
    [accepted] = fake_modal.sandboxes.values()

    research.stop(owner)
    assert research_agent.settle_stop(owner.pk) is False
    owner.refresh_from_db()
    assert owner.state == "stopping"
    assert workshop_agent.run(task.pk, None)["settlement_pending"]
    assert research_workshop.pending(owner)
    assert research_workshop.pending_effects([owner.pk])
    fake_modal.sandbox_lookup_error = None
    assert workshop_agent.run(task.pk, None)["state"] == "cancelled"
    assert research_agent.settle_stop(owner.pk)
    task.refresh_from_db()
    assert task.workspace["name"] == intent_name
    assert task.workspace["sandbox"] == accepted.object_id
    assert task.workspace["stopped_at"] and accepted.exit_code is not None
    assert len(fake_modal.sandboxes) == 1
    assert not task.actions.filter(name="reason").exists()


@pytest.mark.covers("recovery")
@pytest.mark.parametrize("owned", [True, False])
@pytest.mark.parametrize(
    "effect",
    [
        "benchmark",
        "benchmark_unknown",
        "benchmark_lease",
        "benchmark_request",
        "pipeline",
        "pipeline_context",
        "partition",
        "workspace_intent",
        "workspace_action",
        "serving_archive",
        "inference",
        "inference_allocation",
    ],
)
def test_exhausted_assignment_retains_owned_effects_but_not_observed_work(effect, owned):
    owner, _, dataset = source_assignment()
    source = dataset.active_cell
    effect_owner = (
        owner
        if owned
        else research.create(
            owner.project,
            user=owner.created_by,
            request_key="other-investigation",
            objective="Independent owner",
            task={"deliverable": "Report"},
            budget={},
            context_roots=[f"cell:{source.pk}"],
        )
    )
    lead = effect_owner.agents.get(parent__isnull=True)
    action = research.claim(lead, "retained-external-effect", "workspace", {"operation": "read"})
    research.complete(action, {"retained": True}, cost=0)
    key = f"research:{action.pk}"
    if effect.startswith("benchmark"):
        record = NativeEvaluationPlan.objects.create(
            project=owner.project,
            final_cell=source,
            config={"purpose": "development", "research": {"assignment": str(effect_owner.pk)}},
            state="running" if effect == "benchmark" else "failed",
            calls={"arbitrary-stage": {"lease": "retained-lease"}}
            if effect == "benchmark_lease"
            else {"arbitrary-stage": {"state": "submission_unknown"}}
            if effect == "benchmark_unknown"
            else {},
        )
        settled = {"state": "cancelled", "calls": {}}
        if effect == "benchmark_request":
            record = DecisionProviderRequest.objects.create(
                plan=record,
                participant="retained",
                role="development",
                input_sha256="a" * 64,
                state="submission_unknown",
            )
            settled = {"state": "failed"}
    elif effect.startswith("pipeline"):
        record = DatasetPipelineRun.objects.create(
            dataset=dataset,
            source=source,
            source_fingerprint=source.fingerprint,
            request_key=key if effect == "pipeline" else "context-owned-pipeline",
            fingerprint="a" * 64,
            state="running",
            specification={"context": {"assignment": str(effect_owner.pk)}}
            if effect == "pipeline_context"
            else {},
        )
        settled = {"state": "cancelled"}
    elif effect == "partition":
        record = DataPartitionPlan.objects.create(
            project=owner.project,
            source_cell=source,
            source_fingerprint=source.fingerprint,
            request_key=key,
            state="running",
            name="Retained partition",
        )
        settled = {"state": "cancelled"}
    elif effect.startswith("workspace"):
        record = lead
        lead.workspace = {"creation_started": True, "name": "original-unconfirmed-workspace"}
        if effect == "workspace_action":
            lead.workspace = {}
            ResearchAction.objects.filter(pk=action.pk).update(
                arguments={"operation": "python"}, state="unknown", result={}
            )
        lead.save(update_fields=["workspace"])
        settled = {"workspace": {**lead.workspace, "stopped_at": timezone.now().isoformat()}}
    else:
        model = DeployedModel.objects.create(
            project=owner.project,
            model_id=f"fixture-{owner.pk}",
            status="ready",
            serving_runtime={
                "lease": {"assignment": str(effect_owner.pk), "allocation": str(action.pk)}
            },
        )
        if effect == "serving_archive":
            record = model
            model.serving_runtime["archive_call_id"] = "unconfirmed-archive"
            model.save(update_fields=["serving_runtime"])
            settled = {"serving_runtime": {**model.serving_runtime, "archive_terminal": True}}
        else:
            # The request belongs to its caller even when it borrows another owner's deployment.
            if effect == "inference":
                model.serving_runtime["lease"]["assignment"] = "unrelated-lease-owner"
                model.save(update_fields=["serving_runtime"])
            record = InferenceRequest.objects.create(
                project=owner.project,
                deployment=model,
                request_key=key if effect == "inference" else "allocation-owned-request",
                fingerprint="a" * 64,
                state="running",
                deadline=owner.deadline,
                next_poll_at=timezone.now(),
                payload={"serving_allocation": str(action.pk)},
            )
            settled = {"state": "failed"}
    owner.state = "exhausted"
    owner.result = {"reason": "model_call_limit"}
    owner.save(update_fields=["state", "result"])
    scope = ResearchAssignment.objects.filter(pk=owner.pk)
    assert research_effects.pending(scope) is owned
    if owned:
        type(record).objects.filter(pk=record.pk).update(**settled)
    assert research_effects.pending(scope) is False
