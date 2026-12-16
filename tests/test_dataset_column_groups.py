"""Dropped files land one dataset per set of columns, and one per workbook sheet."""

import io
import json

import pytest
from job_queue import land_sources
from openpyxl import Workbook
from rest_framework.test import APIClient

from overbae.models import Dataset, Project, ProjectMembership, User
from overbae.services.datasets import files, paths, store

pytestmark = pytest.mark.covers("data-logic")


def _upload(name, content):
    upload_id, _ = files.begin_upload(name)
    files.append_chunk(upload_id, 0, content)
    files.inspect_upload(upload_id, size=len(content))
    return upload_id


def _workbook():
    workbook = Workbook()
    workbook.active.title = "orders"
    workbook.active.append(["order", "total"])
    workbook.active.append(["A1", 3])
    refunds = workbook.create_sheet("refunds")
    refunds.append(["order", "total"])
    refunds.append(["A1", -3])
    refunds.append(["A2", -1])
    stream = io.BytesIO()
    workbook.save(stream)
    return stream.getvalue()


@pytest.fixture
def client_project(db):
    user = User.objects.create_user(email="groups@test.com", password="pw", clerk_user_id="groups")
    project = Project.objects.create(name="Groups", slug="groups")
    ProjectMembership.objects.create(user=user, project=project)
    client = APIClient()
    client.force_authenticate(user)
    return client, project


@pytest.mark.django_db(transaction=True)
def test_each_set_of_columns_and_each_sheet_lands_as_its_own_dataset(client_project):
    client, project = client_project
    ids = [
        _upload("questions.csv", b"input,output\nq1,a1\n"),
        _upload("labels.csv", b"text,label\nhello,greeting\n"),
        _upload("book.xlsx", _workbook()),
        # Same names in another order and case, and integers where the first file has text.
        _upload("more.jsonl", json.dumps({"Output": 2, "input": "q2"}).encode() + b"\n"),
    ]
    response = client.post(
        "/api/datasets/",
        {"project": str(project.id), "name": "Dropped", "source": {"uploads": ids}},
        format="json",
    )
    land_sources()
    assert response.status_code == 201, response.data
    primary = Dataset.objects.get(pk=response.data["id"])
    listed = primary.source_spec["column_groups"]
    assert listed[0]["dataset"] == str(primary.pk)
    landed = [Dataset.objects.get(pk=item["dataset"]) for item in listed]
    assert [(d.name, d.state, d.source.rows) for d in landed] == [
        ("Dropped", Dataset.State.IDLE, 2),
        ("labels", Dataset.State.IDLE, 1),
        ("book · orders", Dataset.State.IDLE, 1),
        ("book · refunds", Dataset.State.IDLE, 2),
    ]
    assert [[f["filename"] for f in item["files"]] for item in listed] == [
        ["questions.csv", "more.jsonl"],
        ["labels.csv"],
        ["book.xlsx"],
        ["book.xlsx"],
    ]
    assert listed[3]["files"][0]["sheet"] == "refunds"
    # One column per name, spelled as the first file spells it.
    rows = list(store.iter_rows(paths.cell_path(primary.pk, primary.source.pk)))
    assert [(row["input"], row["output"]) for row in rows] == [("q1", "a1"), ("q2", 2)]
    assert "Output" not in rows[1]
    assert all(d.source_spec["column_groups"] == listed for d in landed)
    assert {d.project_id for d in landed} == {project.id}
    assert all(not files.upload_data_path(upload_id).exists() for upload_id in ids)


@pytest.mark.django_db(transaction=True)
def test_a_split_of_files_with_different_columns_is_refused(client_project):
    client, project = client_project
    ids = [_upload("a.csv", b"input\none\ntwo\n"), _upload("b.csv", b"text\none\ntwo\n")]
    response = client.post(
        "/api/datasets/split/",
        {
            "project": str(project.id),
            "name": "Mixed",
            "source": {"uploads": ids},
            "eval_percent": 50,
            "position": "tail",
        },
        format="json",
    )
    land_sources()
    assert response.status_code == 201, response.data
    train = Dataset.objects.get(pk=response.data["train"]["id"])
    assert train.state == Dataset.State.ERROR
    assert "2 different sets of columns" in train.error
    assert Dataset.objects.filter(project=project).count() == 2
