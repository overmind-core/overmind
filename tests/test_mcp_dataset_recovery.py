from __future__ import annotations

import uuid

import pytest
from django.utils import timezone
from job_queue import queued
from mcp_fixtures import call_tool, mcp_context

from overbae.models import Dataset, DatasetImport
from overbae.services.datasets import admission, imports
from overbae.tasks.datasets import follow_landing, land

pytestmark = [pytest.mark.django_db, pytest.mark.covers("recovery")]


@pytest.mark.parametrize("recover_split", [False, True])
def test_inspection_leads_to_source_recovery_through_existing_tool(monkeypatch, recover_split):
    context = mcp_context(("read", "write"))
    dataset = Dataset.objects.create(
        project=context.project,
        name="Retained source",
        source_kind=Dataset.SourceKind.TRACES,
        state=Dataset.State.LANDING,
    )
    inputs = {
        "dataset_id": str(dataset.pk),
        "source": {"traces": {"trace_ids": [uuid.uuid4().hex]}},
        "user_id": str(context.user.pk),
        "infer_capability": False,
    }
    target = dataset
    if recover_split:
        target = Dataset.objects.create(
            project=context.project,
            name="Retained eval source",
            source_kind=Dataset.SourceKind.TRACES,
            state=Dataset.State.LANDING,
        )
        inputs["split"] = {
            "eval_dataset_id": str(target.pk),
            "eval_percent": 20,
            "position": "tail",
        }
    receipt = imports.enqueue(dataset, inputs)
    admission.dispatch()
    claim = imports.claim(receipt.pk, queued(land)[-1]["owner"])
    assert claim is not None
    imports.fail(claim, "import_failed", "The import worker stopped.")

    target.refresh_from_db()
    assert target.state == Dataset.State.ERROR
    inspected = call_tool("inspect_dataset", {"dataset": str(target.pk)}, context)
    assert not inspected.isError, inspected.structuredContent
    actions = inspected.structuredContent["next_actions"]
    assert len(actions) == 1
    action = actions[0]
    assert action["tool"] == "resume_dataset_import"
    recovered = call_tool(action["tool"], action["arguments"], context)

    assert not recovered.isError, recovered.structuredContent
    assert recovered.structuredContent["dataset"]["id"] == str(target.pk)
    assert recovered.structuredContent["dataset"]["state"] == "landing"
    assert recovered.structuredContent["job"]["kind"] == "dataset_run"
    assert recovered.structuredContent["job"]["id"] == str(target.pk)
    assert queued(follow_landing) == [{"task_id": str(receipt.pk)}]
    receipt.refresh_from_db()
    assert receipt.inputs["source"] == inputs["source"]
    assert receipt.state == DatasetImport.State.QUEUED
    dataset.refresh_from_db()
    assert dataset.state == Dataset.State.LANDING


def test_inspection_does_not_suggest_a_refused_action_after_import_attempts_are_exhausted():
    context = mcp_context(("read", "write"))
    dataset = Dataset.objects.create(
        project=context.project,
        name="Stopped source",
        source_kind=Dataset.SourceKind.TRACES,
        state=Dataset.State.ERROR,
        error="The import attempt limit was reached. Its source is retained.",
    )
    DatasetImport.objects.create(
        project=context.project,
        dataset=dataset,
        state=DatasetImport.State.BLOCKED,
        attempts=imports.MAX_ATTEMPTS,
        queued_at=timezone.now(),
    )

    inspected = call_tool("inspect_dataset", {"dataset": str(dataset.pk)}, context)

    assert not inspected.isError, inspected.structuredContent
    assert inspected.structuredContent["next_actions"] == []
    assert inspected.structuredContent["error"]
