import io
import json
import zipfile
from copy import deepcopy
from unittest.mock import patch

import pytest
from factories import make_project
from test_experiment_engine import flow

from overbae.core.errors import DatasetError, InputValidationError
from overbae.models import (
    DatasetPipelinePackage,
    DatasetPipelineRun,
    ResearchAction,
    ResearchAssignment,
    ResearchWake,
)
from overbae.services import (
    experiment_checkpoints,
    experiment_engine,
    research_experiments,
    research_wakes,
)
from overbae.services.datasets import pipeline_packages, pipeline_runner, workbench

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("sandbox")]


@pytest.fixture(autouse=True)
def capture_pipeline_queue():
    with experiment_checkpoints.store() as store:
        store.setup()
    with patch("overbae.tasks.datasets.execute_pipeline.delay"):
        yield


def package_flow(*, runtime=None):
    experiment, user = flow()
    document = deepcopy(experiment.revisions.get(number=2).document)
    runtime = runtime or pipeline_packages.runtime_id()
    manifest = {
        "version": 1,
        "runtime": runtime,
        "parameters": {"factor": "integer"},
        "steps": [
            {
                "name": "Normalize",
                "entrypoint": "normalize.py",
                "input_schema": {"input": "string", "expected_output": "string"},
                "output_schema": {
                    "source_row": "integer",
                    "input": "string",
                    "expected_output": "string",
                },
                "checks": {"preserve_rows": True},
            }
        ],
    }
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        archive.writestr(
            "normalize.py",
            (
                "import json, sys\n"
                "with open(sys.argv[1]) as source, open(sys.argv[2], 'w') as output, open(sys.argv[3]) as settings:\n"
                "    parameters = json.load(settings)\n"
                "    for line in source:\n"
                "        row = json.loads(line)\n"
                "        row['input'] += '.' * parameters['factor']\n"
                "        output.write(json.dumps(row) + '\\n')\n"
            ),
        )
    stream.seek(0)
    package = pipeline_packages.save(experiment.project, user, stream, runtime=runtime)
    recipe = workbench.save_pipeline(
        experiment.project, user, name="Normalize", package=package.pk, request_key="normalize"
    )
    document["parameters"] = {"factor": {"type": "integer", "default": 1}}
    document["nodes"][1] = {
        "id": "normalize",
        "kind": "transform",
        "title": "Normalize",
        "position": {"x": 500, "y": 0},
        "config": {},
        "operation": {
            "tool": "platform",
            "arguments": {
                "name": "run_dataset_pipeline",
                "arguments": {
                    "pipeline": str(recipe.pk),
                    "parameters": {"factor": {"$parameter": "factor"}},
                },
            },
        },
    }
    document["edges"] = [
        {"source": "data_0", "target": "normalize", "output": "data", "input": "data"}
    ]
    document["outputs"] = {"normalized": {"node": "normalize", "port": "data"}}
    research_experiments.revise(
        experiment, expected_version=2, document=document, request_key="normalize"
    )
    return experiment, user, recipe


def start(experiment, user, key, **kwargs):
    return experiment_engine.start(
        experiment, user, revision=3, request_key=key, budget={}, **kwargs
    )


def settle(run):
    experiment_engine.advance(run.pk)
    receipt = run.execution.nodes.get(node="normalize")
    native = DatasetPipelineRun.objects.get(request_key=f"research:{receipt.action_id}")
    workbench.execute(native.pk, script_executor=pipeline_runner.execute_script)
    experiment_engine.advance(run.pk)
    run.refresh_from_db()
    assert run.state == "completed", run.result
    native.refresh_from_db()
    return receipt, native


def test_package_execution_reuses_exact_definition_and_invalidates_changed_parameters():
    experiment, user, recipe = package_flow()
    first = start(experiment, user, "first")
    previous, native = settle(first)
    assert native.result["definition"] == workbench.execution_definition(recipe)
    second = start(experiment, user, "reuse", reuse_run=first.pk)
    experiment_engine.advance(second.pk)
    second.refresh_from_db()
    assert second.state == "completed"
    assert second.execution.nodes.get(node="normalize").reused_from_id == previous.pk
    assert DatasetPipelineRun.objects.count() == 1
    third = start(experiment, user, "reuse-again", reuse_run=second.pk)
    experiment_engine.advance(third.pk)
    third.refresh_from_db()
    assert third.state == "completed"
    assert DatasetPipelineRun.objects.count() == 1
    changed = start(experiment, user, "changed", reuse_run=first.pk, parameters={"factor": 2})
    current, _ = settle(changed)
    assert current.reused_from_id is None
    assert (
        changed.result["outputs"]["normalized"]["fingerprint"]
        != first.result["outputs"]["normalized"]["fingerprint"]
    )
    assert DatasetPipelineRun.objects.count() == 2
    assert not ResearchAction.objects.filter(tool="model").exists()


def test_package_reuse_requires_native_definition_receipt():
    experiment, user, _ = package_flow()
    first = start(experiment, user, "first")
    _, native = settle(first)
    native.result.pop("definition")
    native.save(update_fields=["result"])
    second = start(experiment, user, "historical", reuse_run=first.pk)
    assert second.execution.nodes.get(node="normalize").reused_from_id is None
    settle(second)
    assert DatasetPipelineRun.objects.count() == 2


def test_nested_package_reuse_checks_child_definition_receipts():
    child, user, _ = package_flow()
    parent = research_experiments.create(
        child.project,
        user,
        name="Package composition",
        objective="Reuse normalized data",
        cells=[child.revisions.get(number=3).document["nodes"][0]["config"]["cell"]],
        request_key="composition",
    )
    document = {
        "nodes": [
            {
                "id": "child",
                "kind": "subflow",
                "title": "Normalize data",
                "position": {"x": 0, "y": 0},
                "config": {
                    "experiment": str(child.pk),
                    "revision": 3,
                    "outputs": {"data": "normalized"},
                },
            }
        ],
        "edges": [],
        "outputs": {"normalized": {"node": "child", "port": "data"}},
    }
    research_experiments.revise(
        parent, expected_version=1, document=document, request_key="compose"
    )
    first = experiment_engine.start(parent, user, revision=2, request_key="first", budget={})
    _, native = settle(first)
    native.result.pop("definition")
    native.save(update_fields=["result"])
    second = experiment_engine.start(
        parent,
        user,
        revision=2,
        request_key="again",
        budget={},
        reuse_run=first.pk,
    )
    assert second.execution.nodes.get(node="child").reused_from_id is None
    settle(second)
    assert DatasetPipelineRun.objects.count() == 2


@pytest.mark.parametrize(
    "fault", ["retired_runtime", "corrupt_bytes", "foreign_package", "wrong_parameter"]
)
def test_package_contract_rejected_before_flow_admission(fault):
    experiment, user, recipe = package_flow(
        runtime="sha256:" + "a" * 64 if fault == "retired_runtime" else None
    )
    if fault == "corrupt_bytes":
        with recipe.package.bundle.open("wb") as output:
            output.write(b"changed bytes")
    elif fault == "foreign_package":
        recipe.package.project = make_project()
        recipe.package.save(update_fields=["project"])
    elif fault == "wrong_parameter":
        document = experiment.revisions.get(number=3).document
        document["parameters"]["factor"] = {"type": "string", "default": "wrong"}
        experiment.revisions.filter(number=3).update(document=document)
    before = ResearchAssignment.objects.count()
    with pytest.raises(InputValidationError):
        start(experiment, user, "rejected")
    assert ResearchAssignment.objects.count() == before
    assert DatasetPipelineRun.objects.count() == 0


def test_admitted_retry_is_stable_but_new_work_revalidates_package_bytes():
    experiment, user, recipe = package_flow()
    first = start(experiment, user, "first")
    with recipe.package.bundle.open("wb") as output:
        output.write(b"changed after admission")
    assert start(experiment, user, "first").pk == first.pk
    experiment_engine.advance(first.pk)
    first.refresh_from_db()
    assert first.state == "unmet"
    assert first.execution.nodes.get(node="normalize").state == "failed"
    assert DatasetPipelineRun.objects.count() == 0
    with pytest.raises((DatasetError, InputValidationError)):
        start(experiment, user, "new")


@pytest.mark.parametrize("fault", ["replaced_code", "foreign_package"])
def test_native_worker_enforces_admitted_definition_before_executing(fault):
    experiment, user, recipe = package_flow()
    run = start(experiment, user, "queued")
    experiment_engine.advance(run.pk)
    native = DatasetPipelineRun.objects.get()
    admitted = deepcopy(native.result["definition"])
    generation = (
        ResearchWake.objects.filter(assignment=run).values_list("generation", flat=True).first()
        or 0
    )
    if fault == "foreign_package":
        DatasetPipelinePackage.objects.filter(pk=recipe.package_id).update(project=make_project())
    else:
        files = pipeline_packages.files(recipe.package)
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            archive.writestr("manifest.json", json.dumps(recipe.package.manifest))
            for name, content in files.items():
                if name != "manifest.json":
                    archive.writestr(name, content.replace("'.'", "'changed'"))
        stream.seek(0)
        replacement = pipeline_packages.save(experiment.project, user, stream)
        assert replacement.pk != recipe.package_id
        replacement.delete()
        DatasetPipelinePackage.objects.filter(pk=recipe.package_id).update(
            sha256=replacement.sha256,
            inventory=replacement.inventory,
            bundle=replacement.bundle.name,
            size=replacement.size,
        )
    workbench.execute(native.pk, script_executor=pipeline_runner.execute_script)
    native.refresh_from_db()
    assert native.state == "failed"
    assert native.output_id is None
    assert native.result["definition"] == admitted
    wake = ResearchWake.objects.get(assignment=run)
    assert wake.generation > generation
    generation = wake.generation
    workbench.fail(native.pk, "Duplicate failure delivery")
    wake.refresh_from_db()
    assert wake.generation == generation
    with patch("overbae.tasks.research.advance_flow.delay") as dispatched:
        research_wakes.deliver()
    dispatched.assert_any_call(str(run.pk))
    experiment_engine.advance(run.pk)
    run.refresh_from_db()
    assert run.state == "unmet"
