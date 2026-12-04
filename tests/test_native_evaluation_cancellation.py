import json
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

import pytest
from conftest import frozen_dataset
from django.core.management import call_command
from django.core.management.base import CommandError
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient
from test_research_experiments import setup_experiment, start

from overbae.models import NativeEvaluationPlan, Project, ProjectMembership, User
from overbae.services import model_workflows, native_evaluation, research_effects
from overbae.tasks.native_evaluation import advance_plan, reconcile

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


@pytest.fixture
def evaluation():
    user = User.objects.create_user(email="cancel-evaluation@example.com")
    project = Project.objects.create(name="Cancellation", slug="cancellation", owner=user)
    ProjectMembership.objects.create(project=project, user=user)
    dataset = frozen_dataset(
        project,
        [{"input": "Question", "expected_output": "Answer"}],
        contract="eval",
    )
    plan = NativeEvaluationPlan.objects.create(
        project=project,
        final_cell=dataset.active_cell,
        state="running",
        request_key="cancel-evaluation",
        config={"participants": []},
        results={"retained": "evidence"},
    )
    client = APIClient()
    client.force_authenticate(user)
    return client, plan


def test_cancel_stops_saved_provider_calls_and_retains_completed_evidence(
    evaluation, fake_modal, django_capture_on_commit_callbacks
):
    client, plan = evaluation
    remote = fake_modal.adopt("fc-benchmark")
    completed = {"state": "completed", "receipt": {"sha256": "saved"}}
    plan.calls = {
        "verify_inputs": completed,
        "final_base": {"id": remote.object_id, "state": "running"},
    }
    plan.save()
    url = reverse("native-evaluation-cancel", args=[plan.pk])
    with (
        patch.object(advance_plan, "delay") as dispatch,
        django_capture_on_commit_callbacks(execute=True),
    ):
        response = client.post(url)
    assert response.status_code == 202
    assert response.data["state"] == "paused"
    assert response.data["config"]["cancellation"]["requested_at"]
    assert response.data["config"]["cancellation"]["by"] == str(plan.project.owner_id)
    dispatch.assert_called_once_with(str(plan.pk))
    advance_plan(str(plan.pk))
    plan.refresh_from_db()
    assert plan.state == "cancelled"
    assert fake_modal.cancelled == [(remote.object_id, {"terminate_containers": True})]
    assert plan.calls["verify_inputs"] == completed
    assert plan.results == {"retained": "evidence"}
    assert native_evaluation.ready_stages(plan) == []
    assert model_workflows.next_actions("native_evaluation", plan) == ["get_job"]
    assert client.post(url).data["state"] == "cancelled"
    with patch.object(advance_plan, "delay") as dispatch:
        reconcile()
    dispatch.assert_not_called()
    assert (
        client.post(reverse("native-evaluation-pause", args=[plan.pk])).data["state"] == "cancelled"
    )
    assert (
        client.post(reverse("native-evaluation-resume-evaluation", args=[plan.pk]), {}).status_code
        == 400
    )
    assert client.delete(reverse("native-evaluation-detail", args=[plan.pk])).status_code == 204


def test_cancel_waits_for_a_collector_and_reconciles_without_resubmitting(
    evaluation, fake_modal, django_capture_on_commit_callbacks
):
    client, plan = evaluation
    remote = fake_modal.adopt("fc-collecting")
    plan.calls = {
        "final_base": {
            "id": remote.object_id,
            "state": "running",
            "lease": "collector",
            "provider_deadline_at": (timezone.now() + timedelta(minutes=1)).isoformat(),
        }
    }
    plan.save()
    with patch.object(advance_plan, "delay"), django_capture_on_commit_callbacks(execute=True):
        assert client.post(reverse("native-evaluation-cancel", args=[plan.pk])).status_code == 202
    advance_plan(str(plan.pk))
    plan.refresh_from_db()
    assert plan.state == "paused"
    assert plan.calls["final_base"]["state"] == "cancelled"
    assert model_workflows.next_actions("native_evaluation", plan) == ["get_job"]
    with patch.object(advance_plan, "delay") as dispatch:
        reconcile()
    dispatch.assert_called_once_with(str(plan.pk))
    plan.calls["final_base"].pop("lease")
    plan.save()
    advance_plan(str(plan.pk))
    plan.refresh_from_db()
    assert plan.state == "cancelled"
    assert len(fake_modal.cancelled) == 1
    assert fake_modal.spawns() == []


def test_completed_runs_are_unchanged_and_other_projects_cannot_cancel(
    evaluation, django_capture_on_commit_callbacks
):
    client, plan = evaluation
    plan.state = "completed"
    plan.save()
    url = reverse("native-evaluation-cancel", args=[plan.pk])
    with (
        patch.object(advance_plan, "delay") as dispatch,
        django_capture_on_commit_callbacks(execute=True),
    ):
        assert client.post(url).data["state"] == "completed"
    dispatch.assert_not_called()
    plan.refresh_from_db()
    assert "cancellation" not in plan.config
    client.force_authenticate(User.objects.create_user(email="other-evaluation@example.com"))
    assert client.post(url).status_code == 404
    plan.refresh_from_db()
    assert plan.state == "completed"


@pytest.mark.parametrize("stage", ["verify_inputs", "fit_calibration", "score", "final_base"])
def test_cancel_fences_an_expired_local_worker(evaluation, stage):
    client, plan = evaluation
    plan.calls = {
        stage: {
            "state": "submitting",
            "lease": "lost-worker",
            "local": True,
            "lease_started_at": (timezone.now() - timedelta(minutes=22)).isoformat(),
        }
    }
    plan.save()
    cancelled = native_evaluation.cancel(plan)
    assert cancelled.state == "cancelled"
    assert cancelled.calls[stage]["state"] == "cancelled"
    assert "lease" not in cancelled.calls[stage]
    assert client.delete(reverse("native-evaluation-detail", args=[plan.pk])).status_code == 204


def test_cancel_keeps_an_unknown_provider_submission_unresolved(evaluation):
    _, plan = evaluation
    plan.calls = {
        "final_base": {
            "state": "submitting",
            "lease": "lost-worker",
            "lease_started_at": (timezone.now() - timedelta(minutes=22)).isoformat(),
        }
    }
    plan.save()
    assert native_evaluation.cancel(plan).state == "paused"


def test_cancel_releases_an_expired_collector_without_a_provider_deadline(evaluation, fake_modal):
    _, plan = evaluation
    remote = fake_modal.adopt("fc-lost-collector")
    plan.calls = {
        "final_base": {
            "state": "running",
            "id": remote.object_id,
            "lease": "lost-worker",
            "lease_started_at": (timezone.now() - timedelta(minutes=22)).isoformat(),
        }
    }
    plan.save()
    assert native_evaluation.cancel(plan).state == "cancelled"
    assert fake_modal.cancelled == [(remote.object_id, {"terminate_containers": True})]


def test_provider_acknowledged_during_cancellation_is_stopped_before_settlement(
    evaluation, fake_modal, monkeypatch
):
    _, plan = evaluation
    first = fake_modal.adopt("fc-first")
    late = fake_modal.adopt("fc-late")
    plan.calls = {
        "development_base": {"id": first.object_id, "state": "running"},
        "final_base": {"state": "submitting", "lease": "submitting-worker"},
    }
    plan.save()
    cancel_first = first._cancel

    def acknowledge_then_cancel(*args, **kwargs):
        current = NativeEvaluationPlan.objects.get(pk=plan.pk)
        current.calls["final_base"] = {"id": late.object_id, "state": "running"}
        current.save(update_fields=["calls"])
        cancel_first(*args, **kwargs)

    monkeypatch.setattr(first, "_cancel", acknowledge_then_cancel)
    assert native_evaluation.cancel(plan).state == "paused"
    assert native_evaluation.cancel(plan).state == "cancelled"
    assert [call for call, _ in fake_modal.cancelled] == [first.object_id, late.object_id]


def test_cancel_request_waits_for_original_provider_and_its_children(evaluation, fake_modal):
    _, plan = evaluation
    remote = fake_modal.adopt("fc-delayed-cancellation", cancel_deferred=True)
    child = fake_modal.adopt("fc-delayed-child")
    remote.children.append(child)
    plan.calls = {"final_base": {"id": remote.object_id, "state": "running"}}
    plan.save()
    for _ in range(2):
        native_evaluation.cancel(plan)
    plan.refresh_from_db()
    assert plan.state == "paused" and remote.state == "pending"
    assert plan.calls["final_base"]["cancel_requested_at"]
    assert plan.calls["final_base"]["state"] == "running"
    remote.state = "cancelled"
    native_evaluation.cancel(plan)
    plan.refresh_from_db()
    assert plan.state == "paused"
    child.state = "cancelled"
    native_evaluation.cancel(plan)
    plan.refresh_from_db()
    assert plan.state == "cancelled"
    assert plan.calls["final_base"]["exit_confirmed_at"]
    assert fake_modal.spawns() == []


@pytest.mark.parametrize("reason", ["cancelled", "owner_stopped", "expired"])
def test_recovered_identity_only_settles_the_original_cancelled_work(
    fake_modal, reason, django_capture_on_commit_callbacks, tmp_path
):
    experiment, user, dataset = setup_experiment()
    owner = start(experiment, user)
    remote = fake_modal.adopt("fc-recovered-original", cancel_deferred=True)
    child = fake_modal.adopt("fc-recovered-child")
    remote.children.append(child)
    plan = NativeEvaluationPlan.objects.create(
        project=experiment.project,
        final_cell=dataset.active_cell,
        state="submission_unknown",
        request_key="recover-cancelled",
        config={
            "participants": [{"key": "base", "kind": "foundation"}],
            "suites": {"final": {}},
            "research": {"assignment": str(owner.pk)},
        },
        calls={"final_base": {"state": "submission_unknown"}},
    )
    if reason == "cancelled":
        native_evaluation.cancel(plan)
    else:
        if reason == "owner_stopped":
            owner.state = "cancelled"
        else:
            owner.deadline = timezone.now() - timedelta(seconds=1)
        owner.save()
    client = APIClient()
    client.force_authenticate(user)
    url = reverse("native-evaluation-resume-evaluation", args=[plan.pk])
    recovery = {"stage": "final_base", "call_id": remote.object_id}
    assert client.post(url, recovery).status_code == 400
    assert not fake_modal.cancelled
    receipt = {
        "evaluation": str(plan.pk),
        "stage": "final_base",
        "provider_id": remote.object_id,
        "request_key": plan.request_key,
        "runtime": {},
        "intent_at": None,
        "source": "audited provider creation record",
    }
    evidence = tmp_path / "provider-receipt.json"

    def resolve(payload):
        evidence.write_text(json.dumps(payload))
        with patch.object(advance_plan, "delay"):
            call_command(
                "resolve_evaluation_intent",
                str(plan.pk),
                stage="final_base",
                provider_id=remote.object_id,
                receipt=str(evidence),
                operator=str(user.pk),
                stdout=StringIO(),
            )

    for key in ("evaluation", "stage", "provider_id", "request_key", "runtime", "intent_at"):
        with pytest.raises(CommandError):
            resolve({**receipt, key: "mismatched"})
    resolve(receipt)
    resolve(receipt)
    with pytest.raises(CommandError):
        resolve({**receipt, "source": "different attestation"})
    for _ in range(2):
        with patch.object(advance_plan, "delay"), django_capture_on_commit_callbacks(execute=True):
            response = client.post(url, recovery)
        assert response.status_code == 202, response.data
    plan.refresh_from_db()
    cancellation = plan.config["cancellation"]
    assert plan.calls["final_base"]["identity_recovery"]["actor"] == str(user.pk)
    assert plan.state == "paused"
    advance_plan(str(plan.pk))
    assert research_effects.pending_calls(NativeEvaluationPlan.objects.filter(pk=plan.pk)).exists()
    assert native_evaluation.ready_stages(NativeEvaluationPlan.objects.get(pk=plan.pk)) == []
    remote.state = "cancelled"
    advance_plan(str(plan.pk))
    plan.refresh_from_db()
    assert plan.state == "paused"
    for invalid in [
        {**recovery, "stage": "final_prepare"},
        {**recovery, "stage": "score"},
        {**recovery, "call_id": "fc-replacement"},
    ]:
        assert client.post(url, invalid).status_code == 400
    outsider = User.objects.create_user(email="foreign-recovery@example.com")
    client.force_authenticate(outsider)
    assert client.post(url, recovery).status_code == 404
    child.state = "cancelled"
    with patch.object(advance_plan, "delay") as dispatch:
        reconcile()
    assert str(plan.pk) in [call.args[0] for call in dispatch.call_args_list]
    advance_plan(str(plan.pk))
    plan.refresh_from_db()
    assert plan.state == "cancelled"
    assert plan.config["cancellation"] == cancellation
    assert plan.calls["final_base"]["exit_confirmed_at"]
    assert not research_effects.pending_calls(
        NativeEvaluationPlan.objects.filter(pk=plan.pk)
    ).exists()
    assert fake_modal.spawns() == []


@pytest.mark.covers("tenancy")
@pytest.mark.parametrize("revoked", [False, True])
def test_public_recovery_cannot_adopt_or_cancel_another_projects_call(fake_modal, revoked):
    experiment, user, dataset = setup_experiment()
    owner = start(experiment, user)
    unrelated = fake_modal.adopt("fc-another-project")
    plan = NativeEvaluationPlan.objects.create(
        project=experiment.project,
        final_cell=dataset.active_cell,
        state="submission_unknown",
        request_key="unbound-recovery",
        config={
            "participants": [{"key": "base", "kind": "foundation"}],
            "suites": {"final": {}},
            "research": {"assignment": str(owner.pk)},
        },
        calls={"final_base": {"state": "submission_unknown"}},
    )
    if revoked:
        owner.state = "cancelled"
        owner.save()
    client = APIClient()
    client.force_authenticate(user)
    response = client.post(
        reverse("native-evaluation-resume-evaluation", args=[plan.pk]),
        {"stage": "final_base", "call_id": unrelated.object_id},
    )
    assert response.status_code == 400
    plan.refresh_from_db()
    assert not plan.calls["final_base"].get("id")
    assert unrelated.state == "pending"
    assert fake_modal.cancelled == []
    assert fake_modal.spawns() == []
