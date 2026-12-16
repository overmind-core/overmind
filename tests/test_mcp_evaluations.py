from __future__ import annotations

import json
import uuid

import pytest
from asgiref.sync import async_to_sync
from factories import make_matrix_row
from mcp.shared.exceptions import McpError
from mcp_fixtures import call_tool, mcp_context

from overbae.innermind import runs
from overbae.models import (
    Capability,
    Cell,
    Dataset,
    EvalMatrix,
    EvalRun,
    EvalRunRow,
    EvalScore,
)
from overbae.services.datasets import paths, store
from overbae.services.mcp.catalog import CATALOG
from overbae.services.mcp.context import MCPContext, bind_context
from overbae.services.mcp.resources import read_resource

pytestmark = [pytest.mark.django_db, pytest.mark.covers("mcp-surface")]

EVALUATION_TOOLS = {
    "create_eval_matrix_row",
    "delete_eval_matrix_row",
    "create_eval_set",
    "check_evaluation_readiness",
    "run_evaluation",
    "compare_evaluations",
}
EXACT_MATCH = "def evaluate(span):\n    return span.output == span.expected\n"


def _call(name: str, arguments: dict, context: MCPContext):
    return call_tool(name, arguments, context)


def _read(context: MCPContext, uri: str) -> dict:
    with bind_context(context):
        return json.loads(async_to_sync(read_resource)(uri)[0].content)


def _dataset(context: MCPContext, rows: int = 2) -> Dataset:
    dataset = Dataset.objects.create(
        project=context.project,
        name="Eval",
    )
    cell = Cell.objects.create(
        dataset=dataset,
        position=0,
        title="source",
        state=Cell.State.OK,
        rows=rows,
        intent_report={"eval": {"ok": True, "reason": ""}},
        capability_report={"ok": True, "reason": ""},
    )
    path = paths.cell_path(dataset.id, cell.id)
    store.write_rows(
        path,
        [{"source_row": i, "input": f"q{i}", "expected_output": f"a{i}"} for i in range(rows)],
    )
    cell.fingerprint = store.file_sha256(path)
    cell.save(update_fields=["fingerprint"])
    dataset.active = cell
    dataset.save(update_fields=["active"])
    return dataset


def _writer() -> MCPContext:
    return mcp_context(permission=["read", "write"])


@pytest.mark.covers("authentication")
def test_catalog_exposes_evaluation_tools_and_hides_writes_from_readers():
    assert {definition.name for definition in CATALOG.definitions()} >= EVALUATION_TOOLS
    readable = {tool.name for tool in CATALOG.tools(frozenset({"read"}))}
    assert readable & EVALUATION_TOOLS == {"check_evaluation_readiness", "compare_evaluations"}

    result = _call(
        "create_eval_matrix_row", {"name": "Hidden", "type": "llm", "source": "x"}, mcp_context()
    )
    assert result.structuredContent["error"]["code"] == "permission_denied"
    result = _call("delete_eval_matrix_row", {"row": "Hidden"}, mcp_context())
    assert result.structuredContent["error"]["code"] == "permission_denied"


def test_matrix_rows_are_created_and_deleted_but_never_edited():
    context = _writer()
    capability = Capability.objects.create(project=context.project, name="Support", slug="support")

    created = _call(
        "create_eval_matrix_row",
        {
            "name": "Exact",
            "type": "deterministic",
            "source": EXACT_MATCH,
            "capability": capability.slug,
        },
        context,
    )
    escaping = _call(
        "create_eval_matrix_row",
        {
            "name": "Escape",
            "type": "deterministic",
            "source": "import os\ndef evaluate(span):\n    return os.getcwd()\n",
        },
        context,
    )
    edit = _call(
        "create_eval_matrix_row",
        {"row": "Exact", "name": "Exact", "type": "llm", "source": "x"},
        context,
    )

    assert created.structuredContent["row"]["capability"] == "support"
    assert created.structuredContent["row"]["definition_source"] == "custom"
    assert escaping.structuredContent["error"]["code"] == "eval_matrix_row_invalid"
    assert not EvalMatrix.objects.filter(name="Escape").exists()
    assert edit.isError

    row = EvalMatrix.objects.get(name="Exact")
    eval_set = _call(
        "create_eval_set",
        {"name": "Quality", "capability": "support", "rows": ["Exact"]},
        context,
    )
    deleted = _call("delete_eval_matrix_row", {"row": "Exact", "capability": "support"}, context)

    assert deleted.structuredContent["row"]["id"] == str(row.id)
    assert not EvalMatrix.objects.filter(id=row.id).exists()
    assert _read(context, eval_set.structuredContent["resource_links"][0]["uri"])["rows"] == []
    missing = _call("delete_eval_matrix_row", {"row": "Exact"}, context)
    assert missing.structuredContent["error"]["code"] == "eval_matrix_row_not_found"


@pytest.mark.covers("tenancy")
def test_matrix_rows_cannot_be_deleted_across_projects():
    context = _writer()
    other = _writer()
    row = make_matrix_row(other.project, "Theirs")

    result = _call("delete_eval_matrix_row", {"row": str(row.id)}, context)

    assert result.structuredContent["error"]["code"] == "eval_matrix_row_not_found"
    assert EvalMatrix.objects.filter(id=row.id).exists()


def test_eval_sets_are_project_scoped_and_can_be_activated():
    context = _writer()
    capability = Capability.objects.create(project=context.project, name="Support", slug="support")
    row = make_matrix_row(context.project, "Accuracy")

    result = _call(
        "create_eval_set",
        {"name": "Quality", "capability": "support", "rows": ["Accuracy"], "activate": True},
        context,
    )

    assert result.structuredContent["eval_set"]["active"] is True
    capability.refresh_from_db()
    assert capability.active_eval_set.rows.get() == row
    resource = _read(context, result.structuredContent["resource_links"][0]["uri"])
    assert [entry["name"] for entry in resource["rows"]] == ["Accuracy"]
    other = _writer()
    with bind_context(other), pytest.raises(McpError):
        async_to_sync(read_resource)(result.structuredContent["resource_links"][0]["uri"])
    foreign = _call("create_eval_set", {"name": "Foreign", "rows": [str(row.id)]}, other)
    assert foreign.structuredContent["error"]["code"] == "eval_matrix_row_not_found"


def _completed_run(context, dataset, label, row_scores, *, group, is_baseline=False) -> EvalRun:
    row = make_matrix_row(context.project, f"Exact {label}")
    run = runs.create_run(
        project=context.project,
        name=label,
        cell=dataset.active_cell,
        mode=EvalRun.Mode.RECORDED,
        matrix=[row.snapshot()],
        group=group,
        is_baseline=is_baseline,
        params={"label": label},
    )
    for index, score in enumerate(row_scores):
        EvalRunRow.objects.create(run=run, row_index=index, output="x", state="done")
        EvalScore.objects.create(
            project=context.project,
            source_type=EvalScore.SourceType.DATASET_ROW,
            source_id=f"{run.cell_id}:{index}",
            run=run,
            score=score,
            metrics={"Exact": {"type": "llm", "score": score}},
        )
    runs.finish(run)
    return run


def test_compare_pairs_rows_against_the_group_baseline():
    context = mcp_context()
    dataset = _dataset(context)
    group = uuid.uuid4()
    _completed_run(context, dataset, "Base", [0.5, 1.0], group=group, is_baseline=True)
    candidate = _completed_run(context, dataset, "Mini", [1.0, 1.0], group=group)

    output = _call("compare_evaluations", {"run": str(candidate.id)}, context).structuredContent

    assert output["coverage"] == {"observed_rows": 2, "baseline_scored": 2, "candidate_scored": 2}
    assert output["overall"]["status"] == "improved"
    assert output["overall"]["delta"] == pytest.approx(0.25)
    assert (output["paired"], output["wins"], output["losses"], output["ties"]) == (2, 1, 0, 1)
    alone = _completed_run(context, dataset, "Alone", [1.0], group=uuid.uuid4())
    missing = _call("compare_evaluations", {"run": str(alone.id)}, context)
    assert missing.structuredContent["error"]["code"] == "evaluation_not_ready"


def test_native_workshop_dataset_rejects_chat_generation_in_rest_and_mcp():
    from conftest import import_version
    from factories import auth_client

    from overbae.services.datasets import land
    from overbae.services.datasets.examples import prepare_examples

    context = _writer()
    dataset = Dataset.objects.create(
        project=context.project,
        name="Native",
    )
    land.land_rows(
        dataset,
        [{"state": "", "question": "Choose", "kind": "noul", "options": [], "target": [0.7]}],
    )
    prepared = prepare_examples(
        store.read_frame(paths.cell_path(dataset.pk, dataset.source.pk)), "eval"
    )
    import_version(dataset, prepared.to_dict(orient="records"))
    dataset.refresh_from_db()
    cell = dataset.active_cell
    assert cell.intent_report["eval"]["ok"]
    make_matrix_row(context.project, "Match", type="deterministic", source=EXACT_MATCH)
    payload = {
        "dataset": str(dataset.pk),
        "cell": str(cell.pk),
        "targets": [{"mode": "generate", "model_name": "gpt-4.1"}],
    }
    readiness = _call("check_evaluation_readiness", payload, context).structuredContent
    assert not readiness["ready"]
    assert not readiness["dataset"]["cell"]["fits"]
    assert "native probability" in readiness["dataset"]["cell"]["reason"]
    rejected = _call("run_evaluation", {**payload, "name": "Native"}, context)
    assert rejected.isError
    assert rejected.structuredContent["error"]["code"] == "evaluation_not_ready"
    response = auth_client(context.user).post(
        "/api/eval-runs/",
        {**payload, "name": "Native", "project": str(context.project.pk)},
        format="json",
    )
    assert response.status_code == 400, response.data
    assert "native probability" in str(response.data)
    with pytest.raises(runs.RunError, match="native probability"):
        runs.create_run(
            cell=cell, mode="generate", matrix=runs.freeze_matrix(project=context.project)
        )
    assert not EvalRun.objects.filter(dataset=dataset).exists()


def test_a_refused_target_names_its_position_and_field():
    context = _writer()
    dataset = _dataset(context)
    refused = _call(
        "check_evaluation_readiness",
        {
            "dataset": str(dataset.pk),
            "targets": [{"mode": "recorded"}, {"mode": "generate", "model_ref": str(uuid.uuid4())}],
        },
        context,
    )
    fields = refused.structuredContent["error"]["fields"]
    assert fields["targets"].startswith("targets[1].model_ref: ")
