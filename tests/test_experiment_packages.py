import io
import json
import zipfile
from copy import deepcopy
from unittest.mock import patch

import pytest
from django.utils import timezone
from factories import make_project, make_user
from mcp_fixtures import call_tool, mcp_context
from rest_framework.test import APIClient
from test_experiment_engine import flow
from test_research_experiments import case, invoke
from test_research_experiments import start as start_agent
from test_training_execution import execution_setup

from overbae.core.errors import DatasetError, InputValidationError
from overbae.models import (
    Cell,
    Dataset,
    DatasetPipelinePackage,
    DatasetPipelineRun,
    ExperimentExecution,
    ResearchAction,
    ResearchAssignment,
    ResearchWake,
)
from overbae.services import (
    execution_mandates,
    experiment_checkpoints,
    experiment_engine,
    experiment_source,
    research_experiments,
    research_wakes,
    training_execution,
)
from overbae.services.datasets import (
    land,
    partition_plans,
    pipeline_packages,
    pipeline_runner,
    workbench,
)
from overbae.services.mcp.context import MCPContext, PlatformCredential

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


def test_source_edit_is_immutable_idempotent_and_rejects_stale_writes():

    experiment, user, recipe = package_flow()
    experiment.refresh_from_db()
    original = experiment_source.inspect(experiment, revision=3, node="normalize")
    edited = {**original["files"], "helper.py": "def factor():\n    return 2\n"}
    arguments = dict(
        expected_version=3,
        node="normalize",
        files=edited,
        manifest=original["manifest"],
        request_key="edit",
    )
    saved = experiment_source.save(experiment, user, **arguments)
    replay = experiment_source.save(experiment, user, **arguments)
    assert saved == replay
    assert saved["revision"] == 4 and saved["pipeline"] != str(recipe.pk)
    assert (
        experiment_source.inspect(experiment, revision=3, node="normalize")["files"]
        == original["files"]
    )
    with pytest.raises(InputValidationError, match="experiment changed"):
        experiment_source.save(experiment, user, **{**arguments, "request_key": "stale"})
    with pytest.raises(DatasetError, match="different pipeline"):
        experiment_source.save(
            experiment, user, **{**arguments, "files": {"normalize.py": "pass\n"}}
        )
    assert experiment.revisions.count() == 4
    before = research_experiments.node_identity(
        experiment.revisions.get(number=3).document, "normalize"
    )
    after = research_experiments.node_identity(
        experiment.revisions.get(number=4).document, "normalize"
    )
    assert before != after


def test_cell_preview_runs_only_dependency_closure_without_publication():

    experiment, user, _ = package_flow()
    experiment.refresh_from_db()
    source = experiment_source.inspect(experiment, revision=3, node="normalize")
    manifest = deepcopy(source["manifest"])
    first = manifest["steps"][0]
    first["id"] = "normalize"
    manifest["steps"] += [
        {**first, "id": "unrelated", "input": "source", "entrypoint": "never.py"},
        {**first, "id": "final", "input": "normalize"},
    ]
    saved = experiment_source.save(
        experiment,
        user,
        expected_version=3,
        node="normalize",
        files={**source["files"], "never.py": "raise RuntimeError('unrelated branch ran')\n"},
        manifest=manifest,
        request_key="branches",
    )
    cell = experiment.revisions.get(number=3).document["nodes"][0]["config"]["cell"]

    dataset = Cell.objects.select_related("dataset").get(pk=cell).dataset
    original_active, original_pipeline = dataset.active_cell.pk, dataset.preparation_pipeline_id
    arguments = dict(
        revision=saved["revision"],
        node="normalize",
        step="final",
        request_key="preview",
        parameters={"factor": 2},
        preview_rows=5,
    )
    preview = experiment_source.preview(experiment, user, **arguments)
    assert experiment_source.preview(experiment, user, **arguments)["id"] == preview["id"]
    run = DatasetPipelineRun.objects.get(pk=preview["id"])
    workbench.execute(run.pk, script_executor=pipeline_runner.execute_script)
    run.refresh_from_db()
    dataset.refresh_from_db()
    assert run.state == "completed", run.error
    assert run.output_id is None
    assert (
        dataset.active_id == original_active
        and dataset.preparation_pipeline_id == original_pipeline
    )
    assert [step["id"] for step in run.pipeline.steps] == ["normalize", "final"]
    assert experiment_source.previews(experiment, node="normalize")[0]["state"] == "completed"
    assert experiment_source.previews(experiment, node="missing") == []


def test_preview_admits_published_partition_sources_without_publication():

    experiment, user, _ = package_flow()
    original = Cell.objects.get(
        pk=experiment.revisions.get(number=3).document["nodes"][0]["config"]["cell"]
    )
    plan = partition_plans.request_plan(
        experiment.project,
        source_cell=original,
        recipe={"seed": 37, "fractions": {"train": 0.6, "development": 0.2, "final": 0.2}},
        name="Reserved",
        request_key="reserved",
    )
    partition_plans.build(plan.pk)
    preview = experiment_source.preview(
        experiment,
        user,
        revision=3,
        node="normalize",
        step="step_1",
        request_key="partitioned-preview",
        parameters={"factor": 1},
    )
    run = DatasetPipelineRun.objects.get(pk=preview["id"])
    assert run.source_id == original.pk and run.source_fingerprint == original.fingerprint
    assert run.mode == "preview" and run.output_id is None


def test_source_endpoints_preserve_whitespace_and_project_scope():

    experiment, user, _ = package_flow()
    client = APIClient()
    client.force_authenticate(user)
    path = f"/api/research-experiments/{experiment.pk}/"
    response = client.get(path + "source/", {"revision": 3, "node": "normalize"})
    assert response.status_code == 200, response.data
    files = {
        **response.data["files"],
        "helper.py": "\n# retained leading and trailing whitespace\n\n",
    }
    saved = client.post(
        path + "save-source/",
        {
            "expected_version": 3,
            "node": "normalize",
            "files": files,
            "manifest": response.data["manifest"],
            "request_key": "api",
        },
        format="json",
    )
    assert saved.status_code == 200, saved.data
    assert saved.data["files"] == files
    client.force_authenticate(make_user())
    assert client.get(path + "source/", {"revision": 4, "node": "normalize"}).status_code == 404


@pytest.mark.parametrize("nested", [False, True])
def test_training_source_edits_leave_active_program_and_historical_run_pinned(nested):
    job, arguments = execution_setup()
    active = training_execution.begin(job, **arguments)
    user = make_user()
    experiment = research_experiments.create(
        job.project,
        user,
        name="Program revisions",
        objective="Retain training source",
        cells=[job.cell_id],
        request_key="program",
    )
    document = deepcopy(experiment.revisions.get(number=1).document)
    document["nodes"] += [
        {
            "id": "program",
            "kind": "program",
            "title": "Training source",
            "position": {"x": 0, "y": 100},
            "config": {"files": active.program.files, "manifest": active.program.manifest},
        },
        {
            "id": "train",
            "kind": "train",
            "title": "Train",
            "position": {"x": 300, "y": 100},
            "config": {},
        },
    ]
    document["edges"] = [
        {"source": "data_0", "output": "data", "target": "train", "input": "data"},
        {"source": "program", "output": "program", "target": "train", "input": "program"},
    ]
    node = "train"
    identity_node = "train"
    if nested:
        document = {
            "nodes": [
                {
                    "id": "candidates",
                    "kind": "map",
                    "title": "Variants",
                    "position": {"x": 0, "y": 0},
                    "config": {"recipe": document, "bindings": [{}], "keys": ["candidate"]},
                }
            ],
            "edges": [],
        }
        node = "candidates/train"
        identity_node = "candidates"
    version = research_experiments.revise(
        experiment, expected_version=1, document=document, request_key="source"
    )
    assignment = ResearchAssignment.objects.create(
        project=job.project,
        created_by=user,
        context=arguments["context"],
        experiment_revision=version,
        request_key="historical",
        specification={},
        deadline=timezone.now(),
    )
    execution = ExperimentExecution.objects.create(
        assignment=assignment, revision=version, document=version.document
    )
    changed = {"train.py": "print('next run')\n"}
    saved = experiment_source.save(
        experiment,
        user,
        expected_version=2,
        node=node,
        files=changed,
        manifest=active.program.manifest,
        request_key="edit-program",
    )
    assert saved["files"] == changed and saved["owner"] == "program"
    active.refresh_from_db()
    assert active.program.files == {"train.py": "print('fixture')\n"}
    old = experiment_source.inspect(experiment, revision=2, node=node, run=execution.pk)
    assert old["files"] == active.program.files and not old["editable"]
    assert experiment.revisions.get(number=2).document == version.document
    before, _ = experiment_source.locate(version.document, node)
    after, _ = experiment_source.locate(experiment.revisions.get(number=3).document, node)
    assert research_experiments.node_identity(
        before, "data_0"
    ) == research_experiments.node_identity(after, "data_0")
    assert research_experiments.node_identity(
        version.document, identity_node
    ) != research_experiments.node_identity(
        experiment.revisions.get(number=3).document, identity_node
    )
    with pytest.raises(InputValidationError, match="run is unavailable"):
        experiment_source.inspect(experiment, revision=3, node=node, run=execution.pk)


def test_mcp_source_pagination_edit_and_tenancy_share_revision_contract():
    experiment, user, _ = package_flow()
    context = MCPContext(
        user=user, project=experiment.project, token=PlatformCredential(experiment.project_id)
    )
    source = call_tool(
        "inspect_experiment",
        {"experiment": str(experiment.pk), "node": "normalize", "file": "normalize.py", "limit": 7},
        context,
    ).structuredContent["experiment"]
    assert source["file"]["next_offset"] == 7
    assert source["inventory"][0]["sha256"]
    retained = experiment_source.inspect(experiment, revision=3, node="normalize")
    result = call_tool(
        "save_experiment_source",
        {
            "experiment": str(experiment.pk),
            "node": "normalize",
            "expected_version": 3,
            "files": {**retained["files"], "helpers.py": "x = 1\n"},
            "manifest": retained["manifest"],
            "request_key": "mcp-source",
        },
        context,
    ).structuredContent["experiment"]
    assert result["revision"] == 4
    assert "files" not in result
    experiment.refresh_from_db()
    run = start_agent(experiment, user)
    native = invoke(run, "source", id="normalize", file="normalize.py", offset=7, limit=7)
    assert native["file"]["content"] == retained["files"]["normalize.py"][7:14]
    assert "files" not in native
    files = {**retained["files"], "helpers.py": "x = 2\n"}
    edited = invoke(
        run,
        "save_source",
        id="normalize",
        expected_version=4,
        files=files,
        manifest=retained["manifest"],
    )
    assert edited["revision"] == 5 and "files" not in edited
    assert experiment_source.inspect(experiment, revision=5, node="normalize")["files"] == files
    foreign = call_tool(
        "inspect_experiment", {"experiment": str(experiment.pk), "node": "normalize"}, mcp_context()
    )
    assert foreign.isError
    assert foreign.structuredContent["error"]["code"] == "experiment_not_found"


@pytest.mark.covers("authentication")
def test_native_preview_cannot_read_a_source_added_by_a_later_user_revision():
    experiment, user, _ = package_flow()
    experiment.refresh_from_db()
    allowed_revision = experiment.version
    original = experiment.revisions.get(number=allowed_revision)
    original_input = next(node for node in original.document["nodes"] if node["kind"] == "data")
    allowed = Cell.objects.get(pk=original_input["config"]["cell"])
    owner = research_experiments.start(
        experiment,
        user,
        revision=allowed_revision,
        request_key="preview-only-original-input",
        budget={},
        execution_mandate=execution_mandates.admission(
            roots=[f"cell:{allowed.pk}"],
            experiment=experiment.pk,
            families=["read", "author", "prepare"],
        ),
    )
    other = Dataset.objects.create(project=experiment.project, name="Unadmitted preview input")
    land.land_rows(other, [case(900, "different unadmitted source")], user=user)
    other.refresh_from_db()
    excluded = other.active_cell
    assert excluded.fingerprint != allowed.fingerprint
    document = deepcopy(original.document)
    node = next(item for item in document["nodes"] if item["id"] == original_input["id"])
    node["config"] = {
        "cell": str(excluded.pk),
        "fingerprint": excluded.fingerprint,
        "dataset": str(other.pk),
        "version": excluded.position,
    }
    revision = research_experiments.revise(
        experiment,
        expected_version=allowed_revision,
        document=document,
        request_key="user-selected-other-source",
    )
    with patch("overbae.tasks.datasets.execute_pipeline.delay") as enqueue:
        own = invoke(
            owner,
            "preview",
            revision=allowed_revision,
            id="normalize",
            step="step_1",
            parameters={"factor": 1},
            preview_rows=3,
        )
        retained = DatasetPipelineRun.objects.get(pk=own["id"])
        assert retained.source_id == allowed.pk
        assert retained.source_fingerprint == allowed.fingerprint
        assert retained.mode == "preview"
        assert enqueue.call_count == 1
        enqueue.reset_mock()
        before = DatasetPipelineRun.objects.count()
        with pytest.raises(InputValidationError, match="admitted execution mandate"):
            invoke(
                owner,
                "preview",
                revision=revision.number,
                id="normalize",
                step="step_1",
                parameters={"factor": 1},
                preview_rows=3,
            )
        assert DatasetPipelineRun.objects.count() == before
        assert not DatasetPipelineRun.objects.filter(source=excluded).exists()
        enqueue.assert_not_called()
    owner.refresh_from_db()
    assert {item["id"] for item in owner.execution_mandate["sources"]} == {str(allowed.pk)}
