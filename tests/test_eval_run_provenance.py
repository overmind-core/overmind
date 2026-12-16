"""A run pins a frozen version; the serializer names it so the console can link back."""

from __future__ import annotations

import uuid

import pytest
from conftest import EVAL_ROWS, frozen_dataset
from django.utils import timezone

from overbae.api.eval_serializers import EvalRunSerializer
from overbae.core.errors import InputValidationError
from overbae.innermind import runs
from overbae.models import EvalRun, EvalRunRow, Project
from overbae.services.platform_operations import evaluation_jobs
from overbae.services.platform_operations.contracts import Caller

pytestmark = [pytest.mark.django_db, pytest.mark.covers("lineage")]


@pytest.fixture
def project() -> Project:
    return Project.objects.create(name="P", slug=f"p-{uuid.uuid4().hex[:8]}")


def test_version_info_names_the_pinned_version(project):
    dataset = frozen_dataset(project, EVAL_ROWS, name="graded set", contract="eval")
    version = dataset.active_cell
    run = EvalRun.objects.create(project=project, name="e", dataset=dataset, cell=version)
    data = EvalRunSerializer(run).data
    assert data["dataset_name"] == "graded set"
    assert data["cell_info"] == {
        "id": str(version.id),
        "version": "1.0",
        "title": "Source",
        "rows": 2,
        "fingerprint": version.fingerprint,
        "dataset_id": str(dataset.id),
    }


def test_version_info_null_without_a_pin(project):
    dataset = frozen_dataset(project, EVAL_ROWS, contract="eval")
    run = EvalRun.objects.create(project=project, name="e", dataset=dataset)
    assert EvalRunSerializer(run).data["cell_info"] is None
    bare = EvalRun.objects.create(project=project, name="e2", dataset=None)
    assert EvalRunSerializer(bare).data["cell_info"] is None


def test_repair_grades_only_missing_criteria_on_the_frozen_row(project):
    dataset = frozen_dataset(project, EVAL_ROWS, contract="eval")
    cell = dataset.active_cell
    matrix = [{"type": "llm", "name": key, "source": key} for key in ("correct", "complete")]
    source = EvalRun.objects.create(
        project=project,
        name="original",
        dataset=dataset,
        cell=cell,
        matrix=matrix,
        status=EvalRun.Status.COMPLETED,
        mode=EvalRun.Mode.GENERATE,
    )
    prediction = {"role": "assistant", "content": "original output"}
    EvalRunRow.objects.create(run=source, row_index=0, output=prediction)
    source.scores.create(
        project=project,
        source_type="dataset_row",
        source_id=f"{cell.pk}:0",
        metrics={"correct": {"score": 1.0}},
        score=1.0,
    )
    caller = Caller(project, timezone.now())
    args = evaluation_jobs.RepairCells(run=source.pk, row_index=0)
    proposal = evaluation_jobs.repair_plan(caller, args)["plan"]
    assert proposal["criteria"] == matrix[1:]
    with pytest.raises(InputValidationError, match="missing generated"):
        evaluation_jobs.repair_plan(caller, args.model_copy(update={"mode": "regenerate_missing"}))
    repair = runs.repair_row(
        source, 0, regenerate=False, request_key="repair", user=None, matrix=proposal["criteria"]
    )
    assert repair.rows.get().output == prediction
    assert [r.index for r in runs.selected_rows(repair)] == [0]
    with pytest.raises(runs.RunError, match="pinned"):
        runs.relaunch(source)
    repair.scores.create(
        project=project,
        source_type="dataset_row",
        source_id=f"{cell.pk}:0",
        metrics={"complete": {"score": 0.0}},
        score=0.0,
    )
    repair.status = EvalRun.Status.COMPLETED
    repair.save(update_fields=["status"])
    result = evaluation_jobs.scores(
        caller, evaluation_jobs.ScorePage(run=source.pk, view="coverage")
    )
    assert [r["fully_paired"] for r in result["rows"]] == [False, False]
    assert [r["effectively_paired"] for r in result["rows"]] == [True, False]
    assert source.rows.get().output == prediction
    assert source.scores.get().metrics == {"correct": {"score": 1.0}}
