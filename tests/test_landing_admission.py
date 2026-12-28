import uuid
from datetime import timedelta

import pytest
from django.utils import timezone
from factories import make_project
from job_queue import queued

from overbae.models import Dataset, DatasetImport
from overbae.services.datasets import admission, dispatch, imports
from overbae.tasks.datasets import land

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("capacity")]


def queue(project):
    dataset = dispatch.create_dataset(
        project=project, user=None, name="pending", source={"rows": [{"value": 1}]}
    )
    return dataset.imports.get()


def lapse(run):
    DatasetImport.objects.filter(pk=run.pk).update(
        lease_until=timezone.now() - timedelta(seconds=1)
    )
    admission.reconcile()


def test_one_project_runs_one_import_and_leaves_the_other_places_to_other_projects(settings):
    settings.WORKER_COMPUTE = [["compute-interactive"]] * 2
    noisy, quiet = make_project(), make_project()
    first, later, other = queue(noisy), queue(noisy), queue(quiet)
    admission.dispatch()
    messages = queued(land)
    assert {message["task_id"] for message in messages} == {str(first.pk), str(other.pk)}
    waits = queue(make_project())
    held = {message["task_id"]: message["owner"] for message in messages}
    assert imports.claim(first.pk, held[str(first.pk)])
    imports.fail(DatasetImport.objects.get(pk=first.pk), "import_failed", "Bad rows")
    admission.reconcile()
    # The project that has had no import goes before the one that has.
    assert queued(land)[-1]["task_id"] == str(waits.pk)
    assert DatasetImport.objects.get(pk=later.pk).state == "queued"


def test_an_admission_that_waited_too_long_is_given_a_new_owner():
    run = queue(make_project())
    admission.dispatch()
    lapse(run)
    old, new = queued(land)
    assert imports.claim(run.pk, old["owner"]) is None
    assert imports.claim(run.pk, new["owner"]).owner == uuid.UUID(new["owner"])


def test_admission_fills_the_compute_processes_up_to_the_configured_ceiling(settings):
    settings.DATASET_LANDING_MAX_IN_FLIGHT = 4
    interactive = ["compute-interactive"]
    settings.WORKER_COMPUTE = [interactive] * 6
    for _ in range(6):
        queue(make_project())
    assert admission.dispatch()["admitted"] == 4
    settings.WORKER_COMPUTE = [interactive, interactive, ["compute-batch"]]
    assert admission.dispatch()["admitted"] == 0
    assert Dataset.objects.filter(imports__state="queued").count() == 2
