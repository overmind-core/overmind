"""A dataset made with ``prepare`` starts the Workshop agent once, when its source lands."""

import uuid

import pytest
from factories import make_project, make_user
from job_queue import land_sources, run_jobs
from rest_framework.test import APIClient

from overbae.models import BillingTelemetry, Dataset, DatasetImport, WorkshopTask
from overbae.services.datasets import dispatch, files
from overbae.services.workshop_agent import lifecycle
from overbae.services.workshop_agent.contracts import StartTask
from overbae.tasks.datasets import prepare_landed

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("work-once")]

ROWS = [{"question": f"q{n}", "answer": f"a{n}"} for n in range(4)]


@pytest.fixture
def project():
    return make_project(member=make_user())


def post(project, path="", **body):
    client = APIClient()
    client.force_authenticate(project.owner)
    response = client.post(
        f"/api/datasets/{path}",
        {"name": "Support", "project": str(project.pk), "source": {"rows": ROWS}, **body},
        format="json",
    )
    assert response.status_code == 201, response.content
    return response.data


def land_and_prepare():
    land_sources()
    run_jobs(prepare_landed)


def test_a_requested_preparation_starts_once_after_the_source_lands(project):
    dataset = post(project, intent="eval", brief="Keep refunds only.", prepare=True)
    plain = post(project, intent="eval", brief="Keep refunds only.")
    assert not WorkshopTask.objects.exists()
    land_and_prepare()
    task = WorkshopTask.objects.get()
    assert (str(task.dataset_id), task.created_by) == (dataset["id"], project.owner)
    assert task.objective == "Prepare this dataset for evaluation.\n\nKeep refunds only."
    assert Dataset.objects.get(pk=plain["id"]).source is not None
    WorkshopTask.objects.update(state="completed")
    prepare_landed(dataset["id"], str(project.owner_id))
    assert WorkshopTask.objects.count() == 1


def test_each_half_of_a_split_is_prepared_for_its_own_use(project):
    pair = post(project, "split/", eval_percent=50, position="tail", prepare=True)
    land_and_prepare()
    objectives = {
        str(task.dataset_id): task.objective.split(".")[0] for task in WorkshopTask.objects.all()
    }
    assert objectives == {
        pair["train"]["id"]: "Prepare this dataset for training",
        pair["eval"]["id"]: "Prepare this dataset for evaluation",
    }


def test_a_file_that_replaces_a_failed_source_keeps_the_request(project):
    def upload(content):
        upload_id, _ = files.begin_upload("rows.csv")
        files.append_chunk(upload_id, 0, content)
        files.inspect_upload(upload_id, size=files.upload_received(upload_id))
        return {"uploads": [upload_id]}

    dataset = Dataset.objects.get(
        pk=post(project, intent="train", source=upload(b"q,a\n1,2\n"), prepare=True)["id"]
    )
    run = DatasetImport.objects.get(dataset=dataset)
    files.upload_data_path(run.inputs["source"]["uploads"][0]).write_bytes(b"changed")
    land_and_prepare()
    dataset.refresh_from_db()
    assert dataset.state == "error" and not WorkshopTask.objects.exists()
    dispatch.attach_source(dataset, project.owner, upload(b"q,a\n1,2\n3,4\n"))
    land_and_prepare()
    assert WorkshopTask.objects.get().dataset_id == dataset.pk


def test_the_users_own_request_comes_first(project):
    dataset = Dataset.objects.get(pk=post(project, intent="train", prepare=True)["id"])
    own = lifecycle.start(
        lifecycle.NativeGrant(project, project.owner),
        StartTask(dataset=dataset.pk, objective="Count the rows", request_key=uuid.uuid4().hex),
    )
    land_and_prepare()
    assert WorkshopTask.objects.get().pk == own.pk


@pytest.mark.parametrize(("credits", "started"), [(0, 0), (5, 1)])
def test_a_project_without_credits_is_not_prepared(project, settings, credits, started):
    settings.STRIPE_SECRET_KEY = "test-billing-enabled"
    BillingTelemetry.objects.filter(user=project.owner).delete()
    if credits:
        BillingTelemetry.objects.create(user=project.owner, amount=credits)
    post(project, intent="train", prepare=True)
    land_and_prepare()
    assert WorkshopTask.objects.count() == started
