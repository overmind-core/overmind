"""A check never freezes a version; creating the consumer's row does, once."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from conftest import EVAL_ROWS, TRAIN_ROWS, frozen_dataset
from factories import make_matrix_row

from overbae.api.serializers import FinetuningJobSerializer
from overbae.core.errors import DatasetError
from overbae.modal.model_registry import finetuning_catalog
from overbae.models import (
    Capability,
    Cell,
    Dataset,
    EvalSet,
    Project,
    ProjectMembership,
    User,
)
from overbae.services.datasets import use

pytestmark = [pytest.mark.django_db, pytest.mark.covers("lineage")]


def _setup():
    project = Project.objects.create(name="P", slug=f"p-{uuid.uuid4().hex[:8]}")
    capability = Capability.objects.create(project=project, name="Cap", slug="cap")
    user = User.objects.create_user(email=f"u-{uuid.uuid4().hex[:6]}@test.com", password="pw")
    ProjectMembership.objects.create(user=user, project=project)
    train = frozen_dataset(project, TRAIN_ROWS, capability=capability, contract="train")
    evaluation = frozen_dataset(project, EVAL_ROWS, capability=capability, contract="eval")
    return project, capability, user, train, evaluation


def _job(project, capability, user, train, evaluation, **fields):
    eval_set = EvalSet.objects.create(
        project=project, capability=capability, name="Test evaluations"
    )
    eval_set.rows.add(make_matrix_row(project, capability=capability))
    return FinetuningJobSerializer(
        data={
            "project": str(project.id),
            "capability": str(capability.id),
            "dataset": str(train.id),
            "eval_dataset": str(evaluation.id),
            "eval_set": str(eval_set.id),
            "base_model": next(
                m["id"] for tier in finetuning_catalog("modal").values() for m in tier
            ),
            "hyperparameters": {"training_type": {"type": "Lora"}},
            **fields,
        },
        context={"request": SimpleNamespace(user=user)},
    )


def _used(*datasets: Dataset) -> list[bool]:
    return [c.used_at is not None for d in datasets for c in Cell.objects.filter(dataset=d)]


def test_a_check_changes_nothing_and_a_use_freezes_once():
    _project, _capability, _user, train, evaluation = _setup()
    assert use.check(train, "train") == train.active_cell
    assert _used(train, evaluation) == [False, False]
    cell = use.use(train, "train")
    first = cell.used_at
    assert first is not None and use.use(train, "train").used_at == first


def test_a_check_refuses_the_wrong_intent_in_words():
    _project, _capability, _user, train, _evaluation = _setup()
    with pytest.raises(DatasetError, match="is a train dataset; this needs eval"):
        use.check(train, "eval")


def test_a_refused_training_launch_leaves_every_version_unused():
    setup = _setup()
    serializer = _job(*setup, base_model="not/a-model")
    assert not serializer.is_valid()
    assert "base_model" in serializer.errors
    assert _used(setup[3], setup[4]) == [False, False]


def test_a_training_job_pins_and_freezes_the_versions_it_was_checked_on():
    project, capability, user, train, evaluation = _setup()
    pinned = evaluation.active_cell
    from conftest import import_version

    from overbae.services.datasets import paths, store

    later = import_version(
        evaluation, store.head(paths.cell_path(evaluation.pk, evaluation.source.pk), 1)
    )
    evaluation.refresh_from_db()
    assert evaluation.active_cell == later
    serializer = _job(project, capability, user, train, evaluation, eval_cell=str(pinned.id))
    assert serializer.is_valid(), serializer.errors
    job = serializer.save(triggered_by=user)
    assert (job.cell, job.eval_cell) == (train.active_cell, pinned)
    later.refresh_from_db()
    assert _used(train) == [True] and job.eval_cell.used_at is not None
    assert later.used_at is None
