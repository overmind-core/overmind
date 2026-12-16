"""Shared source landing dispatch for REST and MCP."""

from __future__ import annotations

import uuid

import pytest
from job_queue import land_sources

from overbae.core.errors import DatasetError
from overbae.models import Dataset, DatasetLandingWork, Project, User
from overbae.services.datasets import admission, dispatch

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("work-once")]

ROWS = [{"question": "q1", "answer": "a1"}]


def _project() -> Project:
    return Project.objects.create(name="P", slug=f"p-{uuid.uuid4().hex[:8]}")


def _user() -> User:
    return User.objects.create_user(
        email=f"u-{uuid.uuid4().hex[:6]}@test.com",
        password="pw",
        clerk_user_id=f"clerk_{uuid.uuid4().hex}",
    )


def _dataset(project, *, state=Dataset.State.IDLE, name="ds") -> Dataset:
    return Dataset.objects.create(project=project, name=name, state=state)


def test_create_dataset_with_traces_lands_and_queues():
    project, user = _project(), _user()
    source = {"traces": {"trace_ids": ["abc"]}}
    dataset = dispatch.create_dataset(project=project, user=user, name="from traces", source=source)
    assert dataset.state == Dataset.State.LANDING
    assert dataset.intent == Dataset.Intent.PENDING
    assert dataset.source_kind == Dataset.SourceKind.TRACES
    work = DatasetLandingWork.objects.get(dataset=dataset)
    assert work.inputs["source"] == source
    assert work.inputs["user_id"] == str(user.id)


def test_create_dataset_with_two_source_keys_raises():
    project, user = _project(), _user()
    with pytest.raises(DatasetError):
        dispatch.create_dataset(
            project=project,
            user=user,
            name="ds",
            source={"traces": {"trace_ids": ["a"]}, "rows": ROWS},
        )


def test_a_landing_fills_both_split_datasets_once():
    project = _project()
    train = _dataset(project, state=Dataset.State.LANDING)
    evaluation = _dataset(project, state=Dataset.State.LANDING)
    admission.enqueue(
        {
            "dataset_id": str(train.id),
            "source": {"rows": [{"question": "one"}, {"question": "two"}]},
            "split": {
                "eval_dataset_id": str(evaluation.id),
                "eval_percent": 50,
                "position": "head",
            },
        },
        uuid.uuid4(),
    )
    land_sources()
    for dataset in (train, evaluation):
        dataset.refresh_from_db()
        assert dataset.state == Dataset.State.IDLE
        assert dataset.error == ""
        assert dataset.source.rows == 1
