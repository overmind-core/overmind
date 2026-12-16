import hashlib
import json
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from factories import look_at_training
from job_queue import queued
from rest_framework.test import APIClient
from starlette.testclient import TestClient
from test_data_first_workflow import workspace
from test_mcp_research_journey import call

from modal_shared.training_data import materialize_files, row_key
from overbae.jobs import enqueue
from overbae.models import APIToken, FinetuningJob
from overbae.services import training_submission
from overbae.services.mcp.server import create_mcp_application
from overbae.services.training_transfer import select_rows, stage_data
from overbae.tasks.finetuning import export_training, submit_training

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("lineage")]


def test_an_active_transfer_shows_its_measured_rows_in_console_and_mcp_and_is_left_alone(tmp_path):
    project, _, dataset = workspace()
    user = project.memberships.select_related("user").first().user
    key, _ = APIToken.create_for_user(user, project=project)
    job = FinetuningJob.objects.create(
        project=project,
        dataset=dataset,
        base_model="fixture",
        status="preparing",
        provider="modal",
        requested_configuration={"runtime": {"environment": "test"}},
    )
    training_submission.claim(job)
    rows = [{"messages": [{"role": "assistant", "content": str(index)}]} for index in range(3000)]
    paths = {}
    for name, items in (("data", rows + rows[:2]), ("val", rows[-2:])):
        paths[name] = tmp_path / f"{name}.source"
        paths[name].write_text("".join(json.dumps(row) + "\n" for row in items))
    tokens = tmp_path / "tokens.jsonl"
    tokens.write_text(
        "".join(
            json.dumps({"key": row_key(row), "input_ids": [index]}) + "\n"
            for index, row in enumerate(rows)
        )
    )
    preparation = SimpleNamespace(
        id="fixture-preparation",
        report={"artifact_sha256": hashlib.sha256(tokens.read_bytes()).hexdigest()},
    )
    collected = []

    class Volume:
        frame = None

        @contextmanager
        def batch_upload(self):
            yield self

        def put_file(self, source, destination):
            (tmp_path / destination.rsplit("/", 1)[-1]).write_bytes(source.read_bytes())

        def read_file(self, path):
            yield json.dumps(self.frame).encode()

    volume = Volume()
    rest = APIClient()
    rest.force_authenticate(user)
    enqueue(submit_training, job.pk, {}, {})

    with TestClient(create_mcp_application()) as mcp:

        def report(frame):
            volume.frame = frame
            with patch("modal.Volume.from_name", return_value=volume):
                look_at_training(job)
            job.refresh_from_db()
            response = rest.get(f"/api/finetuning-jobs/{job.pk}/loss-curves/")
            assert response.status_code == 200
            receipt = call(
                mcp,
                key,
                "get_job",
                {"project_id": str(project.pk), "kind": "finetune_job", "id": str(job.pk)},
            )
            assert response.data["progress"]["diagnostics"] == receipt["progress"]["diagnostics"]
            detail = receipt["progress"]["diagnostics"]
            assert detail["stage"] == frame["stage"]
            assert detail["completed"] == frame["completed"]
            assert detail["files_completed"] == 2
            operation = receipt["details"]["operation"]
            assert operation["stage"] == frame["stage"]
            assert operation["completed"] == frame["completed"]
            collected.append(frame)

        class Provider:
            def remote(self, *, selections, **kwargs):
                materialize_files(
                    tokens,
                    preparation.report["artifact_sha256"],
                    [
                        (tmp_path / f"selected-{name}.keys", tmp_path / f"{name}.out", spec)
                        for name, spec in selections.items()
                    ],
                    progress=report,
                )

        with patch(
            "modal.Function.from_name",
            side_effect=AssertionError("Status must not invoke provider functions"),
        ):
            selections = select_rows(paths, tmp_path, progress=lambda *_: None)
            stage_data(job, tmp_path, selections, "fixture-run", preparation, volume, Provider())
    assert len(queued(submit_training)) == 1 and not queued(export_training)
    assert collected[-1]["completed"] == 3004
    assert [
        json.loads(line)["input_ids"][0]
        for line in (tmp_path / "data.out").read_text().splitlines()
    ] == list(range(3000)) + [0, 1]
    assert [
        json.loads(line)["input_ids"][0] for line in (tmp_path / "val.out").read_text().splitlines()
    ] == [2998, 2999]
