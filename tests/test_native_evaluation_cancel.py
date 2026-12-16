import pytest
from conftest import frozen_dataset
from django.db import connection
from django.urls import reverse
from rest_framework.test import APIClient

from overbae.models import (
    DecisionProviderRequest,
    NativeEvaluationPlan,
    Project,
    ProjectMembership,
    User,
)
from overbae.services import model_workflows, native_evaluation
from overbae.tasks.native_evaluation import advance_plan, reconcile

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("state-machines")]


@pytest.fixture
def running(fake_modal):
    user = User.objects.create_user(email="cancel-evaluation@example.com")
    project = Project.objects.create(name="Cancel", slug="cancel", owner=user)
    ProjectMembership.objects.create(project=project, user=user)
    dataset = frozen_dataset(
        project,
        [
            {
                "input": {
                    "decision": {
                        "state": "E",
                        "question": "Q",
                        "kind": "choice",
                        "options": ["a", "b"],
                    }
                },
                "expected_output": {"probabilities": [1, 0]},
            }
        ],
        contract="eval",
    )
    plan = NativeEvaluationPlan.objects.create(
        project=project,
        final_cell=dataset.active_cell,
        state="running",
        request_key="running-evaluation",
        config={"participants": []},
        calls={
            "verify_inputs": {"state": "completed", "receipt": "kept"},
            "final_base": {"state": "running", "id": "fc-live"},
            "final_candidate": {"state": "running", "id": "fc-gone"},
        },
        results={"retained": "evidence"},
    )
    fake_modal.adopt("fc-live")
    fake_modal.adopt("fc-gone").unreachable = ConnectionError("call not found")
    client = APIClient()
    client.force_authenticate(user)
    return client, plan, user, fake_modal


def test_cancel_stops_provider_calls_and_ends_without_hanging(
    running, monkeypatch, django_capture_on_commit_callbacks
):
    client, plan, user, cloud = running
    dispatched = []
    monkeypatch.setattr(advance_plan, "delay", lambda plan_id: dispatched.append(plan_id))

    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(reverse("native-evaluation-cancel", args=[plan.pk]))

    assert response.status_code == 202
    assert response.data["state"] == "cancelling"
    assert dispatched == [str(plan.pk)]
    plan.refresh_from_db()
    assert plan.config["cancellation"]["by"] == str(user.pk)
    assert native_evaluation.ready_stages(plan) == []

    advance_plan(str(plan.pk))

    plan.refresh_from_db()
    assert plan.state == "cancelling"
    assert cloud.calls["fc-live"].state == "cancelled"
    assert plan.calls["final_candidate"]["state"] == "cancel_requested"
    assert "call not found" in plan.calls["final_candidate"]["cancellation_error"]
    assert plan.calls["verify_inputs"] == {"state": "completed", "receipt": "kept"}
    assert plan.results == {"retained": "evidence"}
    dispatched.clear()
    reconcile()
    assert dispatched == [str(plan.pk)]
    cloud.calls["fc-gone"].unreachable = None
    advance_plan(str(plan.pk))
    plan.refresh_from_db()
    assert plan.state == "cancelled"
    assert cloud.calls["fc-gone"].state == "cancelled"
    assert native_evaluation.execution_resolved(plan)
    assert model_workflows.next_actions("native_evaluation", plan) == ["get_job"]
    dispatched.clear()
    reconcile()
    assert dispatched == []
    assert (
        client.post(reverse("native-evaluation-cancel", args=[plan.pk])).data["state"]
        == "cancelled"
    )
    assert (
        client.post(reverse("native-evaluation-pause", args=[plan.pk])).data["state"] == "cancelled"
    )
    assert (
        client.post(reverse("native-evaluation-resume-evaluation", args=[plan.pk]), {}).status_code
        == 400
    )
    assert client.delete(reverse("native-evaluation-detail", args=[plan.pk])).status_code == 204


def test_other_projects_cannot_cancel(running):
    _client, plan, _user, _stopped = running
    stranger = User.objects.create_user(email="stranger@example.com")
    client = APIClient()
    client.force_authenticate(stranger)

    assert client.post(reverse("native-evaluation-cancel", args=[plan.pk])).status_code == 404
    plan.refresh_from_db()
    assert plan.state == "running"


def test_unknown_external_submission_does_not_become_acknowledged_cancellation(running):
    _, plan, user, cloud = running
    cloud.calls["fc-gone"].unreachable = None
    request = DecisionProviderRequest.objects.create(
        plan=plan,
        participant="external",
        role="final",
        input_sha256="a" * 64,
        state="submission_unknown",
        attempts=[{"intent_at": "retained"}],
    )
    native_evaluation.request_cancel(plan, user=user)
    native_evaluation.advance(plan.pk)
    plan.refresh_from_db()
    assert plan.state == "cancelling" and not native_evaluation.execution_resolved(plan)
    assert request.attempts == [{"intent_at": "retained"}]
    request.state = "completed"
    request.response = {"retained": "late answer"}
    request.save()
    native_evaluation.advance(plan.pk)
    plan.refresh_from_db()
    assert plan.state == "cancelled"


def test_cancellation_rpc_does_not_hold_the_database_transaction(running, monkeypatch):
    _, plan, user, _ = running
    seen = []

    class Handle:
        def cancel(self, **options):
            seen.append(connection.in_atomic_block)

    monkeypatch.setattr(native_evaluation.modal.FunctionCall, "from_id", lambda _: Handle())
    native_evaluation.request_cancel(plan, user=user)
    native_evaluation.advance(plan.pk)
    assert seen == [False, False]
    plan.refresh_from_db()
    assert plan.state == "cancelled"
