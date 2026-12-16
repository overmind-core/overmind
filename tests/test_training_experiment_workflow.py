import pytest

from modal_shared.decision_checkpoint_policy import select_checkpoint, validate_policy
from modal_shared.runtime_profile import representative_order
from overbae.core.errors import InputValidationError
from overbae.models import (
    Dataset,
    FinetuningJob,
    Project,
    ProjectMembership,
    TrainingExperiment,
    User,
)
from overbae.services import training_experiments
from overbae.services.datasets import land

pytestmark = [pytest.mark.django_db, pytest.mark.covers("work-once")]


def data(project, name):
    dataset = Dataset.objects.create(
        project=project,
        name=name,
    )
    land.land_rows(
        dataset,
        [
            {
                "decision": {
                    "state": f"{name} {i}",
                    "question": "Select",
                    "kind": "choice",
                    "options": ["a", "b"],
                    "target_probabilities": [1, 0],
                }
            }
            for i in range(30)
        ],
    )
    dataset.refresh_from_db()
    return dataset


def test_retained_checkpoint_policy_requires_development_and_refuses_final_selection():

    for value in [
        {"fractions": [0.5, 1], "selection": "final_accuracy"},
        {"fractions": [0, 1], "selection": "last"},
        {"fractions": [1], "selection": "development_loss"},
    ]:
        with pytest.raises(ValueError):
            validate_policy(value, has_development=False)


def test_checkpoint_selection_excludes_unverified_artifacts_and_uses_development_only():

    policy = {"fractions": [0.5, 1], "selection": "development_loss"}
    records = [
        {
            "step": 10,
            "development_loss": 0.2,
            "final_accuracy": 0,
            "reload_verification": {"decisions": 3, "max_absolute_error": 0, "tolerance": 1e-4},
        },
        {
            "step": 20,
            "development_loss": 0.3,
            "final_accuracy": 1,
            "reload_verification": {"decisions": 3, "max_absolute_error": 0, "tolerance": 1e-4},
        },
    ]
    assert select_checkpoint(policy, records)["step"] == 10
    records[0]["reload_verification"]["max_absolute_error"] = 1
    with pytest.raises(ValueError, match="reload"):
        select_checkpoint(policy, records)


def test_profile_sampling_spans_length_distribution_without_duplicate_observations():

    lengths = [8] * 9900 + [4096] * 100
    order, report = representative_order(lengths, samples=64, batch_size=8, seed=9)
    assert len(order) == len(lengths) and len(set(order)) == len(lengths)
    assert min(lengths[i] for i in order[:64]) == 8
    assert max(lengths[i] for i in order[:64]) == 4096
    assert report["selected_rows"] == 64
    assert report["quality_evidence"] is False


def test_experiment_reports_missing_native_artifact_instead_of_completion(settings, monkeypatch):
    settings.FINETUNING_BACKEND = "modal"
    monkeypatch.setenv("MODAL_ENVIRONMENT", "test")
    project = Project.objects.create(name="Verified outputs")
    user = User.objects.create_user(email="verified-outputs@example.com")
    ProjectMembership.objects.create(project=project, user=user)
    source = data(project, "train")
    experiment = TrainingExperiment.objects.create(
        project=project,
        name="Outputs",
        request_key="outputs",
        variants=[{"name": "candidate"}],
        state="launched",
    )
    FinetuningJob.objects.create(
        project=project,
        dataset=source,
        cell=source.active_cell,
        group_id=experiment.pk,
        status="succeeded",
        base_model="Qwen/Qwen3.5-4B",
        hyperparameters={"objective": "decision_cross_entropy"},
    )
    experiment.refresh_from_db()
    training_experiments.reconcile(experiment)
    experiment.refresh_from_db()
    assert experiment.state == "incomplete"
    FinetuningJob.objects.filter(group_id=experiment.pk).update(
        result={
            "artifact_identity": "sealed",
            "reload_verification": {"decisions": 3, "max_absolute_error": 0, "tolerance": 1e-4},
        }
    )
    training_experiments.reconcile(experiment)
    experiment.refresh_from_db()
    assert experiment.state == "completed"


def test_retired_training_experiment_cannot_prepare_or_launch_jobs():
    project = Project.objects.create(name="Archive")
    group = TrainingExperiment.objects.create(
        project=project, name="Archived", request_key="legacy", state="retired"
    )
    for operation in (
        lambda: training_experiments.create(
            project, user=None, name="New", purpose="Test", request_key="new", variants=[]
        ),
        lambda: training_experiments.request_preparation(group),
        lambda: training_experiments.prepare(group),
        lambda: training_experiments.launch(group, user=None),
        lambda: training_experiments.create_profile(
            project,
            user=None,
            name="Profile",
            request_key="profile",
            variant={},
            max_steps=1,
            max_seconds=1,
        ),
    ):
        with pytest.raises(InputValidationError, match="retired"):
            operation()
    assert not FinetuningJob.objects.filter(project=project).exists()
    assert training_experiments.describe(group)["state"] == "retired"
