import os
import tempfile
import time
from datetime import timedelta

import pytest
from django.utils import timezone
from factories import make_project
from job_queue import run_jobs

from overbae.jobs import enqueue
from overbae.models import Cell, Dataset, DatasetPipelineRun
from overbae.services.datasets import pipeline_run, pipeline_runner
from overbae.tasks.datasets import execute_pipeline

pytestmark = pytest.mark.covers("capacity")


def test_scratch_reclaims_dead_workers_but_preserves_active_runs(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    abandoned = tmp_path / "workshop-abandoned"
    abandoned.mkdir()
    (abandoned / "output").write_bytes(b"incomplete")
    os.utime(abandoned, (time.time() - 120, time.time() - 120))
    with pipeline_runner.scratch() as active:
        assert not abandoned.exists()
        retained = active / "retained"
        retained.write_bytes(b"active")
        os.utime(active, (time.time() - 120, time.time() - 120))
        with pipeline_runner.scratch() as competing:
            assert retained.read_bytes() == b"active"
            assert competing != active
        assert not competing.exists()
    assert not active.exists()
    with pytest.raises(ValueError), pipeline_runner.scratch() as failed:
        raise ValueError("cancelled")
    assert not failed.exists()


def waiting_run(project, key):
    dataset = Dataset.objects.create(project=project, name=key)
    cell = Cell.objects.create(dataset=dataset, position=0)
    return DatasetPipelineRun.objects.create(dataset=dataset, source=cell, request_key=key)


@pytest.mark.django_db
def test_a_project_runs_its_limit_and_never_holds_up_another_project(settings):
    settings.WORKSHOP_PROJECT_CONCURRENCY = 2
    project = make_project()
    running = [waiting_run(project, key) for key in ("one", "two")]
    for run in running:
        DatasetPipelineRun.objects.filter(pk=run.pk).update(
            state="running", lease_until=timezone.now() + timedelta(minutes=1)
        )
    third, other = waiting_run(project, "three"), waiting_run(make_project(), "other")
    for run in (third, other):
        pipeline_run.execute(run.pk)
        run.refresh_from_db()
    # The other project's run was taken, and failed because it has no recipe.
    assert third.state == "queued" and other.state != "queued"
    # A run whose worker was lost gives its place back when its lease lapses.
    DatasetPipelineRun.objects.filter(pk=running[0].pk).update(
        lease_until=timezone.now() - timedelta(seconds=1)
    )
    pipeline_run.execute(third.pk)
    third.refresh_from_db()
    assert third.state != "queued"


@pytest.mark.django_db
def test_a_run_that_ends_starts_the_next_waiting_run_of_its_project():
    project = make_project()
    runs = [waiting_run(project, key) for key in ("one", "two", "three")]
    enqueue(execute_pipeline, runs[0].pk)
    run_jobs(execute_pipeline)
    assert not DatasetPipelineRun.objects.filter(dataset__project=project, state="queued").exists()
