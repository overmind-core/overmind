import pytest
from conftest import frozen_dataset
from factories import auth_client, make_matrix_row, make_project, make_user

from overbae.models import BillingService, EvalRun
from overbae.services.billing_ledger import append_entry, balance_usd

pytestmark = [pytest.mark.django_db, pytest.mark.covers("work-once")]


def test_a_keyed_evaluation_retry_returns_its_group_and_a_changed_request_conflicts():
    user = make_user()
    project = make_project(member=user)
    dataset = frozen_dataset(project, [{"input": "Find the amount", "output": "42"}])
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


def test_unlabelled_requests_can_compare_single_completions_under_one_frozen_rubric(fake_llm):
    user = make_user()
    project = make_project(member=user)
    dataset = frozen_dataset(
        project, [{"input": {"messages": [{"role": "user", "content": "Choose a tool"}]}}]
    )
    make_matrix_row(project, source="Only call tools declared in the request.")
    client = auth_client(user)
    models = ["example/first", "example/second"]
    fake_llm.extra_models.extend(models)
    targets = [
        {
            "model_name": model,
            "params": {
                "generation_strategy": "single_completion",
                "grading_reference": "criteria_only",
            },
        }
        for model in models
    ]
    payload = {
        "project": str(project.pk),
        "dataset": str(dataset.pk),
        "name": "Conformance",
        "targets": targets,
    }
    created = client.post("/api/eval-runs/", payload, format="json")
    assert created.status_code == 201, created.data
    runs = list(EvalRun.objects.filter(project=project))
    assert len(runs) == 2 and runs[0].matrix == runs[1].matrix
    assert all(
        run.cell_id == dataset.active_cell.pk and run.params["grading_reference"] == "criteria_only"
        for run in runs
    )
    assert runs[0].judge_context["rubric_model"] == runs[1].judge_context["rubric_model"]
    for invalid in (
        [{"model_name": models[0]}],
        [targets[0], {"mode": "recorded"}],
        [{**targets[0], "params": {"grading_reference": "criteria_only"}}],
    ):
        response = client.post("/api/eval-runs/", {**payload, "targets": invalid}, format="json")
        assert response.status_code == 400, response.data
    request = {"messages": [{"role": "user", "content": "Use a lookup"}]}
    for invalid_row in (
        {"input": request, "expected_output": "lookup"},
        {"input": request, "model_expected_output": "lookup"},
        {"input": {"messages": [{"role": "assistant", "content": "Already answered"}]}},
        {"input": {**request, "tools": [{"name": "bad"}]}},
        {"input": {"decision": {"kind": "choice", "options": ["A", "B"]}}},
    ):
        invalid_dataset = frozen_dataset(project, [invalid_row])
        response = client.post(
            "/api/eval-runs/", {**payload, "dataset": str(invalid_dataset.pk)}, format="json"
        )
        assert response.status_code == 400 and "dataset" in response.data, response.data
    make_matrix_row(
        project, name="Exact match", type="deterministic", source="def evaluate(span): return 1"
    )
    assert client.post("/api/eval-runs/", payload, format="json").status_code == 400


def test_invalid_saved_evaluator_is_refused_before_new_work_or_relaunch():
    user = make_user()
    project = make_project(member=user)
    dataset = frozen_dataset(project, [{"input": "Choose a label", "output": "repair"}])
    criterion = make_matrix_row(
        project, type="deterministic", source="def evaluate(span): return {'score': 1}"
    )
    prior = EvalRun.objects.create(
        project=project,
        dataset=dataset,
        cell=dataset.active_cell,
        name="Prior",
        matrix=[criterion.snapshot()],
        status="completed",
        summary={"rows": 1, "scored": 0},
    )
    client = auth_client(user)
    for response in (
        client.post(
            "/api/eval-runs/",
            {
                "project": str(project.pk),
                "dataset": str(dataset.pk),
                "name": "Next",
                "targets": [{"mode": "recorded"}],
            },
            format="json",
        ),
        client.post(f"/api/eval-runs/{prior.pk}/run/"),
    ):
        assert response.status_code == 400, response.data
        assert criterion.name in str(response.data) and "return" in str(response.data)
    prior.refresh_from_db()
    assert prior.status == "completed" and prior.summary["scored"] == 0
    assert EvalRun.objects.filter(project=project).count() == 1
