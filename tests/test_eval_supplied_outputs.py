import pytest
from conftest import EVAL_ROWS, frozen_dataset
from factories import make_matrix_row, make_project

from overbae.innermind import runs
from overbae.models import EvalRun

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("lineage")]


def supplied_run(source="def evaluate(span):\n    return span.output == span.expected\n"):
    project = make_project()
    dataset = frozen_dataset(project, EVAL_ROWS, contract="eval")
    matrix = make_matrix_row(
        project,
        type="deterministic",
        source=source,
    )
    return runs.create_run(
        project=project,
        cell=dataset.active_cell,
        mode=EvalRun.Mode.PROVIDED,
        matrix=[matrix.snapshot()],
    )


def test_supplied_prediction_admission_retries_keep_original_receipts_and_reject_changes():
    run = supplied_run()
    runs.provide_outputs(run, {0: ("retained", "source-trace")})
    receipt = run.rows.get(row_index=0)
    runs.provide_outputs(run, {0: ("retained", "source-trace")})
    assert run.rows.get(row_index=0).pk == receipt.pk
    with pytest.raises(runs.RunError):
        runs.provide_outputs(run, {0: ("different", "source-trace"), 1: ("later", "")})
    assert run.rows.count() == 1
    assert run.rows.get(row_index=0).output == "retained"
    with pytest.raises(runs.RunError):
        runs.provide_outputs(run, {0: ("retained", "changed-trace")})


def test_supplied_numeric_prediction_retries_match_postgres_json_semantics():
    run = supplied_run()
    output = {"large": 1e20, "small": 1e-20, "nested": [True, 1.0]}
    runs.provide_outputs(run, {0: (output, "")})
    receipt = run.rows.get(row_index=0)
    runs.provide_outputs(run, {0: (output, "")})
    assert run.rows.get(row_index=0).pk == receipt.pk
    with pytest.raises(runs.RunError):
        runs.provide_outputs(run, {0: ({**output, "nested": [1, 1]}, "")})


@pytest.mark.parametrize("complete", [False, True])
def test_supplied_prediction_coverage_survives_scoring_and_duplicate_delivery(fake_llm, complete):
    run = supplied_run()
    selected = runs.selected_rows(run)
    outputs = {row.index: (row.expected_output, row.source_trace_id) for row in selected}
    if not complete:
        outputs.pop(selected[-1].index)
    runs.provide_outputs(run, outputs)
    assert runs.start(run.pk) == "score"
    runs.provide_outputs(run, outputs)
    if not complete:
        with pytest.raises(runs.RunError):
            runs.provide_outputs(run, {selected[-1].index: ("late answer", "")})
    assert run.rows.count() == len(selected)
    token = runs.hand_to_scoring(run.pk)
    assert runs.score(run.pk, token)
    run.refresh_from_db()
    assert run.summary["rows"] == len(selected)
    assert run.summary["degraded"] == (0 if complete else 1)
    assert run.summary["trust"]["trusted"] is complete
    assert not runs.score(run.pk, token)
    assert run.scores.count() == len(outputs)
    assert fake_llm.tokens_served == 0


@pytest.mark.parametrize(
    "wrong",
    [
        "mode",
        "row",
        "boolean_row",
        "project",
        "dataset",
        "project_alias",
        "dataset_alias",
        "cell_alias",
    ],
)
def test_supplied_predictions_reject_incompatible_native_inputs(wrong):
    run = supplied_run()
    if wrong.startswith(("project", "dataset", "cell")):
        fields = {"project": run.project}
        other = make_project()
        if wrong == "project":
            fields["project"] = other
        elif wrong == "project_alias":
            fields["project_id"] = other.pk
        elif wrong == "dataset_alias":
            fields.update(dataset=run.cell.dataset, dataset_id=frozen_dataset(other, EVAL_ROWS).pk)
        elif wrong == "cell_alias":
            fields["cell_id"] = frozen_dataset(other, EVAL_ROWS).active_cell.pk
        else:
            fields["dataset"] = frozen_dataset(other, EVAL_ROWS)
        with pytest.raises(runs.RunError):
            runs.create_run(cell=run.cell, mode=run.mode, matrix=run.matrix, **fields)
    else:
        if wrong == "mode":
            run.mode = EvalRun.Mode.RECORDED
            run.save(update_fields=["mode"])
        index = True if wrong == "boolean_row" else 99 if wrong == "row" else 0
        with pytest.raises(runs.RunError):
            runs.provide_outputs(run, {index: ("outside admitted inputs", "")})
        assert not run.rows.exists()


@pytest.mark.parametrize("another_scorer", [False, True])
def test_supplied_predictions_with_scorer_errors_cannot_report_trusted_coverage(another_scorer):
    run = supplied_run("def evaluate(span):\n    return 1 / int(span.output)\n")
    if another_scorer:
        valid = make_matrix_row(
            run.project,
            name="Always scored",
            type="deterministic",
            source="def evaluate(span):\n    return True\n",
        )
        run.matrix.append(valid.snapshot())
        run.save(update_fields=["matrix"])
    rows = runs.selected_rows(run)
    outputs = {row.index: ("1", "") for row in rows}
    outputs[rows[-1].index] = ("0", "")
    runs.provide_outputs(run, outputs)
    assert runs.start(run.pk) == "score"
    assert runs.score(run.pk, runs.hand_to_scoring(run.pk))
    run.refresh_from_db()
    assert run.status == EvalRun.Status.COMPLETED
    assert run.summary["rows"] == len(rows)
    assert run.summary["scored"] == len(rows) - (0 if another_scorer else 1)
    assert sum(metric["errors"] for metric in run.summary["metrics"].values()) == 1
    assert run.summary["trust"]["trusted"] is False
