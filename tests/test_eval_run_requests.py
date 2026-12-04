import pytest
from conftest import frozen_dataset
from factories import auth_client, make_matrix_row, make_project, make_user

from overbae.models import BillingService, EvalRun
from overbae.services.billing_ledger import append_entry, balance_usd

pytestmark = [pytest.mark.django_db, pytest.mark.covers("work-once")]


def test_a_keyed_evaluation_retry_returns_its_group_and_a_changed_request_conflicts():
    user = make_user()
    project = make_project(member=user)
    dataset = frozen_dataset(project, contract="eval")
    make_matrix_row(project)
    client = auth_client(user)
    request = {
        "project": str(project.pk),
        "dataset": str(dataset.pk),
        "name": "Baseline",
        "targets": [{"mode": "recorded"}],
        "request_key": "baseline-1",
    }

    first = client.post("/api/eval-runs/", request, format="json")
    append_entry(user=user, amount=-balance_usd(user), service=BillingService.EVALUATION)
    retry = client.post("/api/eval-runs/", request, format="json")
    changed = client.post("/api/eval-runs/", {**request, "name": "Other"}, format="json")

    assert first.status_code == 201, first.data
    assert retry.status_code == 201, retry.data
    assert retry.data["group"] == first.data["group"]
    assert [run["id"] for run in retry.data["runs"]] == [run["id"] for run in first.data["runs"]]
    assert changed.status_code == 400
    assert "request_key" in changed.data
    fresh = client.post("/api/eval-runs/", {**request, "request_key": "baseline-2"}, format="json")
    assert fresh.status_code == 402
    assert EvalRun.objects.filter(project=project).count() == 1
