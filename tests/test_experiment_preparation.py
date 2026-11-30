import base64
import hashlib
import inspect
import io
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from copy import deepcopy
from datetime import timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import modal
import pytest
from django.db import close_old_connections, connection, connections
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from factories import make_project, make_user
from test_research_experiments import continuation, execute_saved, invoke, start
from test_research_team import invoke as invoke_native
from test_research_team import specialist
from test_transform_spec import PASSENGERS, SPEC

from modal_shared.modelfam import serve_image_key
from modal_shared.stacks import worker_cls_name
from overbae.core.errors import DatasetError, InputValidationError
from overbae.models import (
    DataPartitionMember,
    DataPartitionPlan,
    Dataset,
    DatasetPipelineRun,
    DeployedModel,
    InferenceRequest,
    Project,
    ResearchAction,
    ResearchArtifact,
    ResearchAssignment,
    ResearchEvent,
)
from overbae.services import (
    context_graph,
    execution_mandates,
    experiment_conversation,
    experiment_dispatch,
    experiment_engine,
    experiment_execution,
    experiment_partitions,
    experiment_plans,
    experiment_scopes,
    inference_requests,
    research,
    research_acceptance,
    research_agent,
    research_evidence,
    research_experiments,
    research_orchestration,
    research_serving,
    research_tools,
)
from overbae.services.datasets import (
    attachments,
    exploration,
    land,
    lineage,
    partition_plans,
    paths,
    pipeline_runner,
    prepare,
    rows,
    store,
    workbench,
)
from overbae.services.research_contract import Artifact, Delegate, Explore, Finish
from sandbox.protocol import header_bytes
from tests.fakes.llm import tool_call
from tests.workshop_script_fixtures import (
    execute_fixture,
    identity_script,
    rename_script,
    retained_package,
)

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("lineage")]


@pytest.fixture(autouse=True)
def capture_queues():
    with (
        patch("overbae.tasks.datasets.execute_pipeline.delay"),
        patch("overbae.tasks.data_partitions.build_plan.delay") as partitions,
    ):
        yield partitions


def experiment_on(dataset, user, key="draft"):
    return research_experiments.create(
        dataset.project,
        user,
        name="Survival",
        objective="Train a model that predicts survival",
        cells=[dataset.source.pk],
        request_key=key,
    )


def passengers():
    user = make_user()
    project = make_project(member=user)
    dataset = Dataset.objects.create(project=project, name="Passengers")
    land.land_rows(dataset, PASSENGERS, user=user)
    dataset.refresh_from_db()
    return dataset, user


def prepare_and_partition(run, spec, split=None):
    """Stage a transform spec and its partition, run the flow and settle both stages."""
    prepared = invoke(
        run,
        "stage",
        id="prepare",
        kind="transform",
        inputs={"data": "data_0"},
        settings={"spec": spec},
    )
    assert prepared["ready"], prepared
    split = invoke(
        run, "stage", id="split", kind="split", inputs={"data": "prepare"}, settings=split or {}
    )
    assert split["ready"], split
    child = execute_saved(run, split["revision"])
    receipt = child.execution.nodes.get(node="prepare")
    native = DatasetPipelineRun.objects.get(request_key=f"research:{receipt.action_id}")
    with CaptureQueriesContext(connection) as queries:
        workbench.execute(native.pk, script_executor=pipeline_runner.execute_script)
    native.refresh_from_db()
    assert native.state == "completed", native.error
    # Publishing holds the project's row before it writes a version: a work-starting operation
    # locks that row and then reads datasets, and the other order deadlocks the two.
    statements = [query["sql"] for query in queries]
    held = next(
        i for i, sql in enumerate(statements) if "overbae_project" in sql and "FOR KEY SHARE" in sql
    )
    assert held < next(i for i, sql in enumerate(statements) if 'INSERT INTO "overbae_cell"' in sql)
    experiment_engine.advance(child.pk)
    experiment_engine.advance(child.pk)
    plan = DataPartitionPlan.objects.filter(source_cell=native.output).get()
    partition_plans.build(plan.pk)
    plan.refresh_from_db()
    assert plan.state == "completed", plan.error
    experiment_engine.advance(child.pk)
    child.refresh_from_db()
    assert child.state == "completed", child.result
    return split, plan


def execute_reusing(run, revision):
    """Run the saved flow again, reusing what the project's first completed flow run retained."""
    source = (
        type(run)
        .objects.filter(
            project=run.project, state="completed", specification__task__execution="flow"
        )
        .earliest("created_at")
    )
    receipt = invoke(
        run,
        "run",
        revision=revision,
        max_seconds=600,
        reuse_run=str(source.pk),
        admission=continuation(run, source),
    )
    assert "run" in receipt, receipt
    return type(run).objects.get(pk=receipt["run"])


def keys(cell):
    return set().union(*lineage.stream(cell))


def test_a_transform_spec_stage_prepares_and_its_partition_follows_the_spec():
    dataset, user = passengers()
    run = start(experiment_on(dataset, user), user)
    split, plan = prepare_and_partition(run, SPEC)
    assert plan.recipe["group_by"] == ["ticket_group"]
    assert plan.recipe["stratify_by"] == "decision.target_probabilities"
    members = {member.role: member.cell for member in plan.members.select_related("cell")}
    assert sum(cell.rows for cell in members.values()) == 40
    assert members["train"].intent_report["train"]["format"] == "decision"
    # No ticket group is in two partitions.
    tickets = {
        role: {value for kind, value in keys(cell) if kind == "ticket_group"}
        for role, cell in members.items()
    }
    assert not tickets["train"] & tickets["final"] and not tickets["train"] & tickets["development"]
    # The raw file now holds sealed rows; the saved flow that prepares it stays runnable.
    _, denied = research_tools.denied_cells(run)
    assert str(dataset.source.pk) in denied
    flow = invoke(run, "inspect")
    assert flow["ready"], flow


def test_a_flow_with_a_second_source_prepares_its_partitioned_file_again():
    dataset, user = passengers()
    other = Dataset.objects.create(project=dataset.project, name="Holdout")
    land.land_rows(other, PASSENGERS[:8], user=user)
    other.refresh_from_db()
    experiment = research_experiments.create(
        dataset.project,
        user,
        name="Survival",
        objective="Train a model that predicts survival",
        cells=[dataset.source.pk, other.source.pk],
        request_key="two",
    )
    run = start(experiment, user)
    split, plan = prepare_and_partition(run, SPEC)
    # The file now holds sealed rows, so the rerun's readable sources no longer list it; the
    # platform still prepares it, and no agent reads what it wrote before.
    completed_child = type(run).objects.get(
        project=run.project, state="completed", specification__task__execution="flow"
    )
    again = execute_saved(run, split["revision"], admission=continuation(run, completed_child))
    assert again.specification["context_roots"] == [f"cell:{other.source.pk}"]
    prepared = again.execution.nodes.get(node="prepare")
    assert prepared.state != "failed", prepared.error
    # Reused from the first run, the partition's training rows are this run's own stage
    # output: the stage that trains on them is admitted to them.
    reused = execute_reusing(run, split["revision"])
    train = plan.members.get(role="train").cell
    assert reused.execution.nodes.get(node="split").reused_from_id is not None
    assert research_tools.source_cell(reused, train.pk) == train


def test_a_flow_whose_input_names_the_label_is_held_before_it_runs():
    user = make_user()
    project = make_project(member=user)
    dataset = Dataset.objects.create(project=project, name="Requests")
    land.land_rows(
        dataset,
        [
            {"queue": queue, "note": f"{index} routed to {queue} team", "words": index % 7}
            for index in range(60)
            for queue in ("payments", "account")
        ],
        user=user,
    )
    dataset.refresh_from_db()
    run = start(experiment_on(dataset, user), user)
    spec = {
        "target": {
            "column": "queue",
            "question": "Which queue handles this request?",
            "options": [{"value": "payments"}, {"value": "account"}],
        },
        "inputs": [{"name": "note", "sql": '"note"'}, {"name": "words", "sql": '"words"'}],
    }
    held = invoke(
        run,
        "stage",
        id="prepare",
        kind="transform",
        inputs={"data": "data_0"},
        settings={"spec": spec},
    )
    assert held["ready"] is False
    assert any("input note names the row's own queue value" in issue for issue in held["issues"])
    assert not DatasetPipelineRun.objects.exists()
    spec["inputs"] = spec["inputs"][1:]
    spec["excluded"] = [{"column": "note", "reason": "outcome"}]
    kept = invoke(run, "stage", id="prepare", settings={"spec": spec})
    assert kept["ready"] is True, kept["issues"]


def test_a_source_with_held_out_rows_may_stay_in_a_flow_that_does_not_read_it():
    dataset, user = passengers()
    run = start(experiment_on(dataset, user), user)
    prepare_and_partition(run, SPEC)
    # Picked again from the inventory, the file is a stage of the new flow before anything
    # reads it; a flow that trains on the partitions already made may leave it there.
    document = deepcopy(experiment_on(dataset, user, key="again").revisions.get(number=1).document)
    pinned = experiment_partitions.pin(dataset.project, deepcopy(document))
    assert pinned["nodes"][0]["config"]["_metadata_only"] is True
    document["outputs"] = {"rows": {"node": "data_0", "port": "data"}}
    with pytest.raises(InputValidationError, match="held out for final evaluation"):
        experiment_partitions.pin(dataset.project, document)


@pytest.mark.covers("privacy")
def test_rows_one_partition_sealed_stay_sealed_when_the_file_is_prepared_again():
    dataset, user = passengers()
    first = start(experiment_on(dataset, user), user)
    _, sealed = prepare_and_partition(first, SPEC)
    held = keys(sealed.members.get(role="final").cell)
    changed = deepcopy(SPEC)
    changed["inputs"] = changed["inputs"][:2]
    changed["excluded"] += [
        {"column": "SibSp", "reason": "unusable"},
        {"column": "Parch", "reason": "unusable"},
    ]
    second = start(experiment_on(dataset, user, key="again"), user)
    refused = invoke(
        second,
        "stage",
        id="unverified",
        kind="transform",
        inputs={"data": "data_0"},
        settings={"spec": changed},
    )
    assert not refused["ready"]
    assert any("previously verified preparation" in issue for issue in refused["issues"])
    invoke(second, "remove", stages=["unverified"])
    _, plan = prepare_and_partition(second, SPEC)
    assert plan.report["inherited_final_rows"] == sealed.members.get(role="final").cell.rows
    raw = {key for key in held if key[1].startswith("record:v1:")}
    for member in plan.members.exclude(role="final").select_related("cell"):
        assert not keys(member.cell) & raw
    # What was prepared from the sealed rows is no more readable than they are.
    _, denied = research_tools.denied_cells(second)
    assert str(plan.source_cell_id) in denied


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("interruption", ["publication_failure", "cancelled"])
def test_interrupted_partition_does_not_publish_any_new_members(interruption):
    dataset, _ = passengers()
    plan = partition_plans.request_plan(
        dataset.project,
        name="Interrupted partition",
        request_key="interrupted-partition",
        source_cell=dataset.source,
        recipe={"seed": 7, "fractions": {"train": 0.5, "final": 0.5}},
    )
    if interruption == "publication_failure":
        destination = paths.media_root() / "data-partitions" / str(plan.pk) / "assignments.jsonl"
        destination.mkdir(parents=True)

    def cancel_before_publication(execute, sql, params, many, context):
        if (
            interruption == "cancelled"
            and sql.startswith(f'UPDATE "{DataPartitionPlan._meta.db_table}"')
            and any(
                isinstance(value := getattr(parameter, "obj", None), dict)
                and value.get("progress", {}).get("stage") == "writing"
                for parameter in params
            )
        ):
            partition_plans.cancel(plan)
        return execute(sql, params, many, context)

    with connection.execute_wrapper(cancel_before_publication):
        partition_plans.build(plan.pk)
    plan.refresh_from_db()
    assert plan.state == ("failed" if interruption == "publication_failure" else "cancelled")
    assert not plan.members.exists()
    assert not Dataset.objects.filter(source_spec__partition_plan=str(plan.pk)).exists()


def test_a_spec_that_does_not_fit_the_source_keeps_the_flow_from_running():
    dataset, user = passengers()
    run = start(experiment_on(dataset, user), user)
    spec = deepcopy(SPEC)
    spec["target"]["options"] = spec["target"]["options"][:1] + [{"value": "9", "label": "Other"}]
    spec["inputs"].append({"name": "leak", "sql": '"Outcome"'})
    staged = invoke(
        run,
        "stage",
        id="prepare",
        kind="transform",
        inputs={"data": "data_0"},
        settings={"spec": spec},
    )
    assert not staged["ready"]
    issue = next(item for item in staged["issues"] if item.startswith("prepare:"))
    assert "inputs.leak" in issue and '["1"]' in issue


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("probe", ["target", "filter", "cast"])
def test_held_out_preparation_rejects_new_value_and_failure_probes(probe):
    dataset, user = passengers()
    first = start(experiment_on(dataset, user), user)
    prepare_and_partition(first, SPEC)
    source = dataset.source
    owner = start(experiment_on(dataset, user, key="probe"), user)
    spec = deepcopy(SPEC)
    if probe == "target":
        spec["target"]["options"] = [
            {"value": "probe-a", "label": "First"},
            {"value": "probe-b", "label": "Second"},
        ]
    elif probe == "filter":
        spec["filter"] = "\"Age\" = '20'"
    else:
        spec["inputs"][1]["sql"] = (
            "CAST(CASE WHEN \"Age\" = '20' THEN 'invalid' ELSE '1' END AS INTEGER)"
        )
    before = set(DatasetPipelineRun.objects.values_list("pk", flat=True))
    staged = invoke(
        owner,
        "stage",
        id="probe",
        kind="transform",
        inputs={"data": "data_0"},
        settings={"spec": spec},
    )
    assert not staged["ready"]
    assert any("previously verified preparation" in issue for issue in staged["issues"])
    adaptive = preparation_research(dataset, user, key=f"direct-{probe}")
    action = research.claim(
        adaptive.agents.get(parent__isnull=True),
        f"direct-{probe}",
        "platform",
        {
            "name": "prepare_dataset",
            "arguments": {
                "dataset": str(dataset.pk),
                "source_cell": str(source.pk),
                "source_fingerprint": source.fingerprint,
                "spec": spec,
            },
        },
    )
    with pytest.raises(
        (DatasetError, InputValidationError), match="previously verified preparation"
    ):
        research_tools.invoke(action)
    assert set(DatasetPipelineRun.objects.values_list("pk", flat=True)) == before


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("copy_kind", ["attachment", "derive", "uploaded_transform"])
def test_copied_sources_preserve_final_sealing_and_partition_membership(copy_kind):
    dataset, user = passengers()
    owner = start(experiment_on(dataset, user), user)
    source = dataset.source
    if copy_kind == "derive":
        sparse = workbench.submit(
            dataset,
            user,
            source_cell=source.pk,
            source_fingerprint=source.fingerprint,
            request_key="sparse-source",
            imported_rows=[
                row for row in store.iter_rows(rows.frame_path(source)) if row["source_row"] % 2
            ],
            provenance="Keep odd source rows",
        )
        workbench.execute(sparse.pk)
        sparse.refresh_from_db()
        assert sparse.state == "completed", sparse.error
        source = sparse.output
    first = partition_plans.request_plan(
        dataset.project,
        name="Original final holdout",
        request_key="original-final-holdout",
        source_cell=source,
        recipe={"seed": 7, "fractions": {"train": 0.5, "final": 0.5}},
    )
    partition_plans.build(first.pk)
    first.refresh_from_db()
    assert first.state == "completed", first.error
    final = first.members.select_related("cell__dataset").get(role="final").cell
    held = keys(final)
    assert held
    if copy_kind == "attachment":
        dataset.refresh_from_db()
        copied = attachments.commit(
            dataset, land.Landing([{**PASSENGERS[0], "Name": "Added passenger"}])
        )
    elif copy_kind == "derive":
        derived = exploration.request(
            dataset.project,
            source_cell=source,
            name="Derived source",
            request_key="derived-sealed-source",
            kind="derive",
        )
        exploration.advance(derived.pk)
        derived.refresh_from_db()
        assert derived.state == "completed", derived.error
        copied = derived.output_dataset.active_cell
    else:
        uploaded = Dataset.objects.create(project=dataset.project, name="Uploaded source")
        land.land_rows(uploaded, PASSENGERS, user=user)
        uploaded.refresh_from_db()
        assert uploaded.source.fingerprint == source.fingerprint
        recipe = workbench.save_pipeline(
            dataset.project,
            user,
            name="Renamed copy",
            request_key="renamed-copy",
            package=retained_package(
                dataset.project, user, [rename_script({"Sex": "passenger_sex"})]
            ),
        )
        transformed = workbench.submit(
            uploaded,
            user,
            source_cell=uploaded.source.pk,
            source_fingerprint=uploaded.source.fingerprint,
            request_key="transformed-upload",
            pipeline=recipe.pk,
        )
        workbench.execute(transformed.pk, script_executor=execute_fixture)
        transformed.refresh_from_db()
        assert transformed.state == "completed", transformed.error
        copied = transformed.output
    assert copied.fingerprint != source.fingerprint
    assert held & keys(copied)
    with pytest.raises(research_tools.SealedSourceError):
        research_tools.source_cell(owner, copied.pk)
    train = first.members.select_related("cell__dataset").get(role="train").cell
    assert research_tools.source_cell(owner, train.pk) == train
    successor = partition_plans.request_plan(
        dataset.project,
        name="Copied source partition",
        request_key="partition-copied-source",
        source_cell=copied,
        recipe={"seed": 37, "fractions": {"train": 0.5, "final": 0.5}},
    )
    partition_plans.build(successor.pk)
    successor.refresh_from_db()
    assert successor.state == "completed", successor.error
    assert successor.report["inherited_final_rows"] >= final.rows
    assert held <= keys(successor.members.get(role="final").cell)
    assert not held & keys(successor.members.get(role="train").cell)


@pytest.mark.covers("privacy")
def test_the_same_file_uploaded_again_is_prepared_without_showing_its_rows():
    dataset, user = passengers()
    first = start(experiment_on(dataset, user), user)
    _, sealed = prepare_and_partition(first, SPEC)
    held = keys(sealed.members.get(role="final").cell)
    again = Dataset.objects.create(project=dataset.project, name="Passengers again")
    land.land_rows(again, PASSENGERS, user=user)
    again.refresh_from_db()
    assert again.source.fingerprint == dataset.source.fingerprint
    second = start(experiment_on(again, user, key="again"), user)
    (described,) = research_tools.approved_inputs(second)
    assert described["access"] == "platform_only"
    assert "profile" not in described
    with pytest.raises(research_tools.SealedSourceError):
        research_tools.source_cell(second, again.source.pk)
    _, plan = prepare_and_partition(second, SPEC, {"recipe": sealed.recipe})
    assert plan.report["inherited_final_rows"] == sealed.members.get(role="final").cell.rows
    raw = {key for key in held if key[1].startswith("record:v1:")}
    for member in plan.members.exclude(role="final").select_related("cell"):
        assert not keys(member.cell) & raw


@pytest.mark.covers("privacy")
def test_platform_only_context_does_not_expose_small_column_values_or_statistics():
    user = make_user()
    project = make_project(member=user)
    dataset = Dataset.objects.create(project=project, name="Private observations")
    observations = [
        {"prompt": f"withheld-observation-{index}", "measurement": 731023 + index}
        for index in range(20)
    ]
    land.land_rows(dataset, observations, user=user)
    dataset.refresh_from_db()
    partition = partition_plans.request_plan(
        project,
        name="Held-out observations",
        request_key="private-observations",
        source_cell=dataset.source,
        recipe={"seed": 7, "fractions": {"train": 0.5, "final": 0.5}},
    )
    partition_plans.build(partition.pk)
    partition.refresh_from_db()
    assert partition.state == "completed", partition.error
    owner = start(experiment_on(dataset, user), user)
    (described,) = research_tools.approved_inputs(owner)
    assert described["access"] == "platform_only"
    assert described["schema"] and described["readable_partitions"]
    assert "profile" not in described
    context = json.dumps(described)
    for row in observations:
        assert row["prompt"] not in context
        assert str(row["measurement"]) not in context
    with pytest.raises(research_tools.SealedSourceError):
        research_tools.source_cell(owner, dataset.source.pk)
    uploaded = Dataset.objects.create(project=project, name="Uploaded observations")
    land.land_rows(uploaded, observations, user=user)
    uploaded.refresh_from_db()
    other = start(experiment_on(uploaded, user, key="copied-observations"), user)
    for path in ("", "/stats/profile/columns/prompt/values"):
        page = research_tools.visible_context(
            other, Explore(operation="read", reference=f"cell:{uploaded.source.pk}", path=path)
        )
        context = json.dumps(page, default=str)
        for row in observations:
            assert row["prompt"] not in context
            assert str(row["measurement"]) not in context


@pytest.mark.covers("authentication")
@pytest.mark.parametrize("grant", ["empty", "unrelated"])
@pytest.mark.parametrize("controlled", [False, True])
def test_hidden_platform_source_requires_effective_mandate_grant(grant, controlled):
    dataset, user = passengers()
    experiment = experiment_on(dataset, user)
    author = start(experiment, user)
    staged = invoke(
        author,
        "stage",
        id="prepare",
        kind="transform",
        inputs={"data": "data_0"},
        settings={"spec": SPEC},
    )
    assert staged["ready"], staged
    source = dataset.source
    verified = prepare.prepare(
        dataset,
        user,
        source_cell=source.pk,
        source_fingerprint=source.fingerprint,
        spec=SPEC,
        request_key="verified-before-holdout",
    )
    workbench.execute(verified.pk, script_executor=pipeline_runner.execute_script)
    verified.refresh_from_db()
    assert verified.state == "completed", verified.error
    partition = partition_plans.request_plan(
        experiment.project,
        source_cell=source,
        recipe={"seed": 37, "fractions": {"train": 0.6, "development": 0.2, "final": 0.2}},
        name="Seal part of the raw source",
        request_key="sealed-before-new-admission",
    )
    partition_plans.build(partition.pk)
    partition.refresh_from_db()
    assert partition.state == "completed", partition.error
    _, pinned, _ = experiment_plans.definition(experiment, staged["revision"], {})
    assert list(experiment_scopes.data_roots(pinned)) == []
    assert list(experiment_scopes.platform_sources(pinned)) == [str(source.pk)]
    other = Dataset.objects.create(project=experiment.project, name="Different admitted source")
    land.land_rows(other, [{"text": "This is unrelated to the passengers"}], user=user)
    other.refresh_from_db()
    assert other.active_cell.fingerprint != source.fingerprint
    roots = [] if grant == "empty" else [f"cell:{other.active_cell.pk}"]
    mandate = execution_mandates.admission(
        roots=roots,
        experiment=experiment.pk,
        families=["read", "author", "prepare"],
    )
    controller = (
        research.claim(
            author.agents.get(parent__isnull=True),
            "controlled-hidden-source",
            "experiment",
            {"operation": "run"},
        )
        if controlled
        else None
    )
    with pytest.raises(InputValidationError):
        experiment_engine.start(
            experiment,
            user,
            revision=staged["revision"],
            request_key="ungranted-hidden-source",
            budget={},
            execution_mandate=mandate,
            controller=controller,
        )
    assert not ResearchAssignment.objects.filter(
        project=experiment.project,
        request_key=f"flow:{experiment.pk}:ungranted-hidden-source",
    ).exists()
    assert list(
        DatasetPipelineRun.objects.filter(dataset__project=experiment.project).values_list(
            "pk", flat=True
        )
    ) == [verified.pk]

    admitted = experiment_engine.start(
        experiment,
        user,
        revision=staged["revision"],
        request_key="granted-hidden-source",
        budget={},
        execution_mandate=execution_mandates.admission(
            roots=[f"cell:{source.pk}"],
            experiment=experiment.pk,
            families=["read", "author", "prepare"],
        ),
        controller=controller,
    )
    assert admitted.specification["context_roots"] == []
    assert admitted.specification["task"]["platform_sources"] == [str(source.pk)]
    with pytest.raises(InputValidationError, match="Sealed qualification"):
        research_tools.source_cell(admitted, source.pk)


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("last_input", ["middle", "source"])
def test_every_published_pipeline_step_preserves_earlier_final_members(last_input):
    dataset, user = passengers()
    owner = start(experiment_on(dataset, user), user)
    source = dataset.source
    first = partition_plans.request_plan(
        dataset.project,
        name="Original final holdout",
        request_key="before-multiple-publications",
        source_cell=source,
        recipe={"seed": 7, "fractions": {"train": 0.5, "final": 0.5}},
    )
    partition_plans.build(first.pk)
    first.refresh_from_db()
    assert first.state == "completed", first.error
    final = first.members.select_related("cell__dataset").get(role="final").cell
    held = keys(final)
    recipe = workbench.save_pipeline(
        dataset.project,
        user,
        name="Retained intermediate versions",
        request_key="multiple-publication-recipe",
        package=retained_package(
            dataset.project,
            user,
            [
                rename_script({"Sex": "passenger_sex"}, id="middle", input="source"),
                rename_script({"Age": "passenger_age"}, id="last", input=last_input),
            ],
        ),
    )
    run = workbench.submit(
        dataset,
        user,
        source_cell=source.pk,
        source_fingerprint=source.fingerprint,
        request_key="multiple-publications",
        pipeline=recipe.pk,
    )
    workbench.execute(run.pk, script_executor=execute_fixture)
    run.refresh_from_db()
    assert run.state == "completed", run.error
    outputs = [dataset.cells.get(pk=step["output_cell"]) for step in run.result["steps"]]
    assert len({source.fingerprint, *(cell.fingerprint for cell in outputs)}) == 3
    for cell in outputs:
        assert held <= keys(cell)
        with pytest.raises(research_tools.SealedSourceError):
            research_tools.source_cell(owner, cell.pk)
    train = first.members.select_related("cell__dataset").get(role="train").cell
    assert research_tools.source_cell(owner, train.pk) == train
    successor = partition_plans.request_plan(
        dataset.project,
        name="Repartition intermediate publication",
        request_key="repartition-intermediate",
        source_cell=outputs[0],
        recipe={"seed": 37, "fractions": {"train": 0.5, "final": 0.5}},
    )
    partition_plans.build(successor.pk)
    successor.refresh_from_db()
    assert successor.state == "completed", successor.error
    assert successor.report["inherited_final_rows"] == final.rows
    assert held <= keys(successor.members.get(role="final").cell)
    assert not held & keys(successor.members.get(role="train").cell)


def preparation_research(dataset, user, *, key):
    return research.create(
        dataset.project,
        user=user,
        request_key=key,
        objective="Prepare the admitted data",
        task={"deliverable": "Verified prepared data"},
        context_roots=[f"cell:{dataset.source.pk}"],
        budget={},
    )


def preparation_platform_call(owner, key, operation, **arguments):
    action = research.claim(
        owner.agents.get(parent__isnull=True),
        key,
        "platform",
        {"name": operation, "arguments": arguments},
    )
    result = research_tools.invoke(action)
    research.complete(action, result, cost=0)
    return result


def seal_preparation_source(dataset, key):
    plan = partition_plans.request_plan(
        dataset.project,
        name="Source holdout",
        request_key=key,
        source_cell=dataset.source,
        recipe={"seed": 7, "fractions": {"train": 0.5, "final": 0.5}},
    )
    partition_plans.build(plan.pk)
    plan.refresh_from_db()
    assert plan.state == "completed", plan.error
    return plan


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("damage", ["missing_checks", "different_output"])
def test_an_incomplete_preparation_receipt_cannot_authorize_sealed_replay(damage):
    dataset, user = passengers()
    verified = prepare.prepare(
        dataset,
        user,
        source_cell=dataset.source.pk,
        source_fingerprint=dataset.source.fingerprint,
        spec=SPEC,
        request_key="verified-preparation",
    )
    workbench.execute(verified.pk, script_executor=pipeline_runner.execute_script)
    verified.refresh_from_db()
    assert verified.state == "completed", verified.error
    # An independent source partition keeps the source sealed even when a damaged
    # publication receipt can no longer establish the prepared output's lineage.
    seal_preparation_source(dataset, "independent-source-holdout")
    damaged = deepcopy(verified.result)
    if damage == "missing_checks":
        damaged["steps"][0].pop("preparation")
    else:
        damaged["steps"][0]["output_fingerprint"] = "0" * 64
    DatasetPipelineRun.objects.filter(pk=verified.pk).update(result=damaged)
    owner = preparation_research(dataset, user, key="damaged-proof")
    with pytest.raises(research_tools.SealedSourceError):
        research_tools.source_cell(owner, dataset.source.pk)
    before = set(DatasetPipelineRun.objects.values_list("pk", flat=True))
    with pytest.raises(DatasetError) as refused:
        preparation_platform_call(
            owner,
            "replay-with-damaged-proof",
            "prepare_dataset",
            dataset=str(dataset.pk),
            source_cell=str(dataset.source.pk),
            source_fingerprint=dataset.source.fingerprint,
            spec=SPEC,
        )
    assert refused.value.code == "sealed_preparation"
    assert set(DatasetPipelineRun.objects.values_list("pk", flat=True)) == before


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("recipe_kind", ["custom", "compiled"])
def test_a_queued_research_preparation_cannot_probe_a_newly_sealed_source(
    recipe_kind, settings, scripted
):
    dataset, user = passengers()
    owner = preparation_research(dataset, user, key="queued-preparation")
    arguments = {
        "dataset": str(dataset.pk),
        "source_cell": str(dataset.source.pk),
        "source_fingerprint": dataset.source.fingerprint,
    }
    if recipe_kind == "compiled":
        name = "prepare_dataset"
        arguments["spec"] = SPEC
    else:
        name = "run_dataset_pipeline"
        pipeline = workbench.save_pipeline(
            dataset.project,
            user,
            name="Queued custom preparation",
            request_key="queued-custom-recipe",
            package=retained_package(dataset.project, user, [identity_script()]),
            dataset=dataset,
        )
        arguments["pipeline"] = str(pipeline.pk)
    submitted = preparation_platform_call(owner, "queued-before-sealing", name, **arguments)
    native = DatasetPipelineRun.objects.get(pk=submitted["run"]["id"])
    assert native.state == "queued"
    seal_preparation_source(dataset, "sealed-after-queueing")
    if recipe_kind == "compiled":
        replay = prepare.prepare(
            dataset, user, source_cell=dataset.source.pk, spec=SPEC, request_key=native.request_key
        )
        assert replay.pk == native.pk
        changed = deepcopy(SPEC)
        changed["target"]["question"] = "A different preparation"
        with pytest.raises(DatasetError) as conflict:
            prepare.prepare(
                dataset,
                user,
                source_cell=dataset.source.pk,
                spec=changed,
                request_key=native.request_key,
            )
        assert conflict.value.code == "conflict"
    settings.SANDBOX_URL = "https://sandbox.sealed-preparation.test"
    settings.SANDBOX_TOKEN = "sealed-preparation-test-token"
    sandbox = scripted(settings.SANDBOX_URL)
    sandbox.then(lambda _: pytest.fail("Newly sealed research work reached the sandbox"))
    workbench.execute(native.pk, script_executor=pipeline_runner.execute_script)
    workbench.execute(native.pk, script_executor=pipeline_runner.execute_script)
    native.refresh_from_db()
    assert native.state == "failed"
    assert native.output_id is None
    assert sandbox.calls == []
    assert not any(step.get("submission_started_at") for step in native.result.get("steps", []))


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("outcome", ["completed", "provider_error"])
def test_verified_replay_replies_keep_source_examples_checks_and_runtime_errors_private(
    outcome, settings, scripted
):
    dataset, user = passengers()
    spec = deepcopy(SPEC)
    spec["inputs"].append({"name": "sex", "sql": '"Sex"'})
    spec["excluded"] = [item for item in spec["excluded"] if item["column"] != "Sex"]
    first = start(experiment_on(dataset, user), user)
    _, sealed = prepare_and_partition(first, spec)
    verified = DatasetPipelineRun.objects.get(output_id=sealed.source_cell_id)
    assert verified.result["steps"][-1]["preparation"]["labels"]
    assert verified.result["steps"][-1]["preparation"]["flagged"]

    again = Dataset.objects.create(project=dataset.project, name="Replay source")
    land.land_rows(again, PASSENGERS, user=user)
    again.refresh_from_db()
    owner = start(experiment_on(again, user, key="private-replay"), user)
    staged = invoke(
        owner,
        "stage",
        id="prepare",
        kind="transform",
        inputs={"data": "data_0"},
        settings={"spec": spec},
    )
    assert staged["ready"], staged
    split = invoke(owner, "stage", id="split", kind="split", inputs={"data": "prepare"})
    assert split["ready"], split
    child = execute_saved(owner, split["revision"])
    node = child.execution.nodes.select_related("action").get(node="prepare")
    native = DatasetPipelineRun.objects.get(request_key=f"research:{node.action_id}")
    assert any(column.get("examples") for column in native.result["source_columns"])
    replies = [node.action.result]
    replies.append(
        preparation_platform_call(
            owner, "queued-replay-status", "get_job", kind="dataset_pipeline", id=str(native.pk)
        )
    )

    private_error = "private-source-runtime-detail-734"
    sandbox = None
    if outcome == "provider_error":
        settings.SANDBOX_URL = "https://sandbox.sealed-preparation.test"
        settings.SANDBOX_TOKEN = "sealed-preparation-test-token"
        sandbox = scripted(settings.SANDBOX_URL)
        body = header_bytes(
            {"ok": False, "exit_code": 1, "seconds": 0.25, "stdout": "", "error": private_error}
        )
        sandbox.then(lambda _: (200, {"content-type": "application/octet-stream"}, body))
    workbench.execute(native.pk, script_executor=pipeline_runner.execute_script)
    native.refresh_from_db()
    if outcome == "completed":
        assert native.state == "completed", native.error
        assert native.result["steps"][-1]["preparation"]["labels"]
        assert native.result["steps"][-1]["preparation"]["flagged"]
    else:
        assert native.state == "failed"
        assert private_error in native.error
        assert sandbox.calls
    replies.append(
        preparation_platform_call(
            owner, "settled-replay-status", "get_job", kind="dataset_pipeline", id=str(native.pk)
        )
    )
    experiment_engine.advance(child.pk)
    observed = invoke(owner, "inspect")
    flow = next(run for run in observed["flow_runs"] if run["run"] == str(child.pk))
    assert "data_checks" not in flow
    replies.append(flow)
    for reply in replies:
        encoded = json.dumps(reply)
        assert '"examples"' not in encoded
        assert '"source_columns"' not in encoded
        assert '"labels"' not in encoded
        assert '"agreeing_rows"' not in encoded
        assert "female" not in encoded and "male" not in encoded
        assert private_error not in encoded


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("probe", ["stratify", "group", "holdout"])
def test_native_research_cannot_probe_a_held_out_ancestor_with_partition_parameters(
    probe, capture_queues
):
    dataset, user = passengers()
    sealed = seal_preparation_source(dataset, "seal-before-partition-probe")
    final = sealed.members.select_related("cell__dataset").get(role="final").cell
    hidden = next(store.iter_rows(rows.frame_path(final)))["PassengerId"]
    recipe = deepcopy(sealed.recipe)
    if probe == "stratify":
        recipe["stratify_by"] = "PassengerId"
    elif probe == "group":
        recipe["group_by"] = ["Ticket"]
    else:
        recipe["holdouts"] = [{"field": "PassengerId", "values": [hidden], "role": "train"}]
    owner = preparation_research(dataset, user, key="partition-probe")
    before = set(DataPartitionPlan.objects.values_list("pk", flat=True))
    with pytest.raises(InputValidationError):
        preparation_platform_call(
            owner,
            "probe",
            "create_data_partition",
            name="Partition probe",
            source_cell=str(dataset.source.pk),
            recipe=recipe,
        )
    assert set(DataPartitionPlan.objects.values_list("pk", flat=True)) == before
    capture_queues.assert_not_called()


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("probe", ["stratify", "group", "holdout"])
def test_a_queued_native_partition_cannot_probe_a_newly_sealed_source(probe, capture_queues):
    dataset, user = passengers()
    owner = preparation_research(dataset, user, key="partition-before-sealing")
    recipe = {"seed": 19, "fractions": {"train": 0.5, "final": 0.5}}
    if probe == "stratify":
        recipe["stratify_by"] = "PassengerId"
    elif probe == "group":
        recipe["group_by"] = ["Ticket"]
    else:
        recipe["holdouts"] = [{"field": "PassengerId", "values": [100], "role": "train"}]
    submitted = preparation_platform_call(
        owner,
        "queued",
        "create_data_partition",
        name="Queued partition",
        source_cell=str(dataset.source.pk),
        recipe=recipe,
    )
    plan = DataPartitionPlan.objects.get(pk=submitted["workflow"]["id"])
    assert plan.state == "queued"
    capture_queues.assert_called_once_with(str(plan.pk))
    seal_preparation_source(dataset, "sealed-after-partition-queue")
    partition_plans.build(plan.pk)
    plan.refresh_from_db()
    assert plan.state == "failed"
    assert not plan.members.exists()
    assert not (paths.media_root() / "data-partitions" / str(plan.pk)).exists()
    observed = preparation_platform_call(
        owner, "failed-status", "get_job", kind="data_partition", id=str(plan.pk)
    )
    assert observed["status"] == "failed"
    assert observed["progress"]["error"] and observed["progress"]["error"] != plan.error


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("alias", [False, True])
def test_native_research_replays_the_exact_verified_partition_and_keeps_final_rows_sealed(alias):
    dataset, user = passengers()
    sealed = seal_preparation_source(dataset, "verified-partition")
    final = sealed.members.select_related("cell__dataset").get(role="final").cell
    held = {key for key in keys(final) if key[1].startswith("record:v1:")}
    if alias:
        original = dataset
        dataset = Dataset.objects.create(project=original.project, name="Same observations")
        land.land_rows(dataset, PASSENGERS, user=user)
        dataset.refresh_from_db()
        assert dataset.source.fingerprint == original.source.fingerprint
    owner = preparation_research(dataset, user, key="exact-partition-replay")
    with pytest.raises(research_tools.SealedSourceError):
        research_tools.source_cell(owner, dataset.source.pk)
    submitted = preparation_platform_call(
        owner,
        "replay",
        "create_data_partition",
        name="Exact partition replay",
        source_cell=str(dataset.source.pk),
        recipe=sealed.recipe,
    )
    plan = DataPartitionPlan.objects.get(pk=submitted["workflow"]["id"])
    partition_plans.build(plan.pk)
    plan.refresh_from_db()
    assert plan.state == "completed", plan.error
    assert plan.report["inherited_final_rows"] == final.rows
    members = {member.role: member.cell for member in plan.members.select_related("cell__dataset")}
    assert held <= keys(members["final"])
    assert not held & keys(members["train"])
    assert research_tools.source_cell(owner, members["train"].pk) == members["train"]
    with pytest.raises(research_tools.SealedSourceError):
        research_tools.source_cell(owner, members["final"].pk)


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("outcome", ["completed", "failed"])
def test_native_partition_create_retry_and_status_hide_newly_sealed_reports_and_errors(outcome):
    dataset, user = passengers()
    owner = preparation_research(dataset, user, key="partition-projection")
    recipe = {
        "seed": 7,
        "fractions": {"train": 0.5, "final": 0.5},
        "stratify_by": "Ticket" if outcome == "completed" else "unavailable-column-detail",
    }
    action = research.claim(
        owner.agents.get(parent__isnull=True),
        "partition",
        "platform",
        {
            "name": "create_data_partition",
            "arguments": {
                "name": "Partition with retained details",
                "source_cell": str(dataset.source.pk),
                "recipe": recipe,
            },
        },
    )
    submitted = research_tools.invoke(action)
    plan = DataPartitionPlan.objects.get(pk=submitted["workflow"]["id"])
    partition_plans.build(plan.pk)
    plan.refresh_from_db()
    assert plan.state == outcome, plan.error
    if outcome == "completed":
        assert plan.report["strata"]["final"]
    else:
        assert "unavailable-column-detail" in plan.error
        seal_preparation_source(dataset, "seal-retained-error-source")
    # The first response was lost before the action settled; its retry returns the same work.
    repeated = research_tools.invoke(action)
    research.complete(action, repeated, cost=0)
    assert repeated["workflow"]["id"] == str(plan.pk)
    observed = preparation_platform_call(
        owner, "partition-status", "get_job", kind="data_partition", id=str(plan.pk)
    )
    for reply in (repeated, observed):
        progress = reply["progress"]
        assert progress["state"] == outcome
        assert "strata" not in progress["report"]
        if outcome == "failed":
            assert progress["error"] and plan.error not in json.dumps(reply)
        for member in progress["members"]:
            assert not {"profile", "stats", "examples", "data"} & member["cell"].keys()
    evidence = research_tools.work_evidence(owner)
    if outcome == "failed":
        assert plan.error not in json.dumps(evidence)


@pytest.mark.covers("privacy")
def test_a_flow_reuses_verified_partition_members_from_a_source_fingerprint_alias():
    dataset, user = passengers()
    sealed = seal_preparation_source(dataset, "flow-source-holdout")
    again = Dataset.objects.create(project=dataset.project, name="Same source for a flow")
    land.land_rows(again, PASSENGERS, user=user)
    again.refresh_from_db()
    owner = start(experiment_on(again, user, key="alias-flow"), user)
    staged = invoke(
        owner,
        "stage",
        id="split",
        kind="split",
        inputs={"data": "data_0"},
        settings={"recipe": sealed.recipe},
    )
    assert staged["ready"], staged
    child = execute_saved(owner, staged["revision"])
    experiment_engine.advance(child.pk)
    split = child.execution.nodes.get(node="split")
    assert split.state == "completed", split.error
    assert DataPartitionPlan.objects.count() == 1
    for member in sealed.members.all():
        assert split.outputs[member.role]["cell"] == str(member.cell_id)


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("record_kind", ["prepare", "get_job", "inspect_source"])
def test_retained_source_replies_are_projected_again_after_the_source_is_sealed(record_kind):
    user = make_user()
    project = make_project(member=user)
    dataset = Dataset.objects.create(project=project, name="Retained source replies")
    hidden = "withheld-source-value-731023"
    land.land_rows(dataset, [{**row, "Sex": hidden} for row in PASSENGERS], user=user)
    dataset.refresh_from_db()
    owner = preparation_research(dataset, user, key="retained-source-replies")
    lead = owner.agents.get(parent__isnull=True)
    submitted = invoke_native(
        lead,
        "platform",
        {
            "name": "prepare_dataset",
            "arguments": {
                "dataset": str(dataset.pk),
                "source_cell": str(dataset.source.pk),
                "source_fingerprint": dataset.source.fingerprint,
                "spec": SPEC,
            },
        },
        key="queued-source-preparation",
    )
    retained = submitted
    if record_kind == "get_job":
        retained = invoke_native(
            lead,
            "platform",
            {
                "name": "get_job",
                "arguments": {"kind": "dataset_pipeline", "id": submitted.result["run"]["id"]},
            },
            key="unsealed-job-status",
        )
    elif record_kind == "inspect_source":
        retained = invoke_native(
            lead,
            "inspect_source",
            {"cell": str(dataset.source.pk), "limit": 1},
            key="unsealed-source-read",
        )
    assert hidden in json.dumps(retained.result)
    cached_inspection = invoke_native(
        lead,
        "inspect_action",
        {"action": str(retained.pk), "limit": 32000},
        key="unsealed-cached-inspection",
    )
    cached_history = invoke_native(
        lead,
        "history",
        {"tool": retained.tool, "limit": 20},
        key="unsealed-cached-history",
    )
    nested_inspection = invoke_native(
        lead,
        "inspect_action",
        {"action": str(cached_history.pk), "limit": 32000},
        key="unsealed-cached-history-inspection",
    )
    lead.messages = [
        *research_agent.messages(lead, tools=[]),
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": retained.request_key,
                    "type": "function",
                    "function": {
                        "name": retained.tool,
                        "arguments": json.dumps(retained.arguments),
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": retained.request_key,
            "content": json.dumps(research_agent.tool_observation(retained)),
        },
    ]
    lead.save(update_fields=["messages"])
    assert hidden in json.dumps(lead.messages)
    prior = [retained, cached_inspection, cached_history, nested_inspection]
    saved = {action.pk: deepcopy(action.result) for action in prior}
    assert all(hidden in json.dumps(action.result) for action in prior)
    partition = seal_preparation_source(dataset, "seal-retained-source-replies")
    assert hidden in json.dumps(
        next(store.iter_rows(rows.frame_path(partition.members.get(role="final").cell)))
    )

    assert hidden not in json.dumps(research_agent.messages(lead, tools=[]))
    assert hidden in json.dumps(lead.messages)
    for index, action in enumerate(prior):
        retrieved = invoke_native(
            lead,
            "inspect_action",
            {"action": str(action.pk), "limit": 32000},
            key=f"sealed-inspection-{index}",
        )
        assert hidden not in json.dumps(retrieved.result), action.tool
        assert hidden not in json.dumps(research_agent.tool_content(action)), action.tool
        action.refresh_from_db()
        assert action.result == saved[action.pk]
    history = invoke_native(
        lead, "history", {"tool": retained.tool, "limit": 20}, key="sealed-history"
    )
    assert hidden not in json.dumps(history.result)
    searched = invoke_native(
        lead,
        "history",
        {"tool": retained.tool, "query": hidden, "limit": 20},
        key="sealed-hidden-value-search",
    )
    assert searched.result["actions"] == []
    assert searched.result["next_offset"] is None
    run = DatasetPipelineRun.objects.get(pk=submitted.result["run"]["id"])
    assert run.state == "queued"
    assert hidden in json.dumps(run.result)


@pytest.mark.covers("privacy")
def test_exported_source_bytes_cannot_be_reopened_after_the_source_is_sealed():
    dataset, user = passengers()
    owner = preparation_research(dataset, user, key="retained-source-export")
    lead = owner.agents.get(parent__isnull=True)
    exported = invoke_native(
        lead,
        "platform",
        {
            "name": "export_data",
            "arguments": {"source_cell": str(dataset.source.pk), "format": "jsonl"},
        },
        key="unsealed-data-export",
    )
    artifact_id = exported.result["outputs"]["artifact"]["artifact"]
    artifact = ResearchArtifact.objects.get(pk=artifact_id)
    before = research.artifact_bytes(
        research.accessible_artifact(owner, artifact_id), limit=artifact.size
    )
    assert b'"PassengerId"' in before
    cached = invoke_native(
        lead,
        "inspect_action",
        {"action": artifact_id, "limit": 32000},
        key="unsealed-export-inspection",
    )
    cached_result = deepcopy(cached.result)
    assert '"PassengerId"' in json.loads(cached.result["text"])["text"]
    partition = seal_preparation_source(dataset, "seal-retained-data-export")
    final_row = next(store.iter_rows(rows.frame_path(partition.members.get(role="final").cell)))
    private_record = next(
        line
        for line in before.decode().splitlines()
        if json.loads(line)["PassengerId"] == final_row["PassengerId"]
    )

    for index, identifier in enumerate([artifact_id, str(cached.pk)]):
        retrieved = invoke_native(
            lead,
            "inspect_action",
            {"action": identifier, "limit": 32000},
            key=f"sealed-export-inspection-{index}",
        )
        assert private_record not in json.dumps(retrieved.result)
        assert "PassengerId" not in json.dumps(retrieved.result)
    assert "PassengerId" not in json.dumps(research_agent.tool_content(cached))
    with pytest.raises(InputValidationError):
        research.artifact_bytes(
            research.accessible_artifact(owner, artifact_id), limit=artifact.size
        )
    cached.refresh_from_db()
    artifact.refresh_from_db()
    assert cached.result == cached_result
    assert research.artifact_bytes(artifact, limit=artifact.size) == before


@pytest.mark.covers("privacy")
def test_helper_inspections_reapply_sealing_to_nested_and_cached_source_receipts():
    user = make_user()
    project = make_project(member=user)
    dataset = Dataset.objects.create(project=project, name="Helper source inspection")
    hidden = "withheld-helper-source-917223"
    land.land_rows(dataset, [{**row, "Sex": hidden} for row in PASSENGERS], user=user)
    dataset.refresh_from_db()
    owner = preparation_research(dataset, user, key="helper-source-inspection")
    lead = owner.agents.get(parent__isnull=True)
    helper = specialist(lead)
    source_read = invoke_native(
        helper, "inspect_source", {"cell": str(dataset.source.pk), "limit": 1}
    )
    nested_read = invoke_native(
        helper, "inspect_action", {"action": str(source_read.pk), "limit": 32000}
    )
    cached = invoke_native(lead, "inspect_agent", {"agent": str(helper.pk)})
    assert hidden in json.dumps(nested_read.result)
    assert hidden in json.dumps(cached.result)
    raw_results = {action.pk: deepcopy(action.result) for action in (nested_read, cached)}
    lead.messages = [
        *research_agent.messages(lead, tools=[]),
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": cached.request_key,
                    "type": "function",
                    "function": {
                        "name": "inspect_agent",
                        "arguments": json.dumps(cached.arguments),
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": cached.request_key,
            "content": json.dumps(research_agent.tool_observation(cached)),
        },
    ]
    lead.save(update_fields=["messages"])
    assert hidden in json.dumps(lead.messages)
    partition = seal_preparation_source(dataset, "seal-helper-source-inspection")
    assert hidden in json.dumps(
        next(store.iter_rows(rows.frame_path(partition.members.get(role="final").cell)))
    )

    fresh = invoke_native(lead, "inspect_agent", {"agent": str(helper.pk)})
    reopened = invoke_native(lead, "inspect_action", {"action": str(cached.pk), "limit": 32000})
    assert hidden not in json.dumps(fresh.result)
    assert hidden not in json.dumps(reopened.result)
    assert hidden not in json.dumps(research_agent.tool_content(cached))
    assert hidden not in json.dumps(research_agent.messages(lead, tools=[]))
    for action in (nested_read, cached):
        action.refresh_from_db()
        assert action.result == raw_results[action.pk]


@pytest.fixture
def research_source_sandbox(fake_modal, monkeypatch):
    """The external session/file APIs with provider-owned bytes, memory and snapshots."""
    snapshots, mounts, terminations, deferred = {}, [], [], set()
    session_calls = []
    original_terminate = modal.Sandbox.terminate

    def process(value=None, *, error=None):
        return SimpleNamespace(
            stdout=io.StringIO(json.dumps(value) if value is not None else ""),
            stderr=io.StringIO(error or ""),
            wait=lambda: int(error is not None),
        )

    def path(value):
        value = str(value)
        return value if value.startswith("/") else "/workspace/work/" + value

    class WrittenFile(io.StringIO):
        def __init__(self, sandbox, name):
            super().__init__()
            self.sandbox, self.name = sandbox, name

        def close(self):
            if not self.closed:
                self.sandbox.files[self.name] = self.getvalue().encode()
            super().close()

    def execute(*arguments, sandbox, **kwargs):
        if arguments[:2] == ("du", "-sb"):
            return SimpleNamespace(
                stdout=io.StringIO(f"{sum(map(len, sandbox.files.values()))} /workspace\n"),
                stderr=io.StringIO(),
                wait=lambda: 0,
            )
        if arguments[:2] == ("python", "-c"):
            if len(arguments) == 6:
                destination, temporary, digest = arguments[3:]
                data = sandbox.files.pop(temporary)
                assert hashlib.sha256(data).hexdigest() == digest
                sandbox.files[destination] = data
                return process({"path": destination, "sha256": digest, "bytes": len(data)})
            if len(arguments) == 3 and "kernel.json" in arguments[2]:
                sandbox.__dict__.pop("kernel", None)
                return process()
            raise AssertionError(f"Unimplemented sandbox command: {arguments!r}")
        assert arguments[:3] == ("python", "-m", "agent_runtime.session"), arguments
        operation = arguments[5]
        payload = json.loads(base64.b64decode(arguments[7])) if len(arguments) > 6 else None
        session_calls.append((sandbox.object_id, operation, deepcopy(payload)))
        if operation == "ensure":
            return process({"ready": True})
        if operation == "file":
            name = path(payload["path"])
            if payload["operation"] == "write":
                sandbox.files[name] = payload["text"].encode()
                return process({"path": payload["path"], "bytes": len(sandbox.files[name])})
            assert payload["operation"] == "read", payload
            if name not in sandbox.files:
                return process(error="FileNotFoundError")
            return process({"base64": base64.b64encode(sandbox.files[name]).decode()})
        assert operation == "request", operation
        if payload["operation"] == "health":
            return process({"active": None})
        assert payload["operation"] == "submit", payload

        def open_file(name, mode="r", *args, **options):
            name = path(name)
            if mode == "w":
                return WrittenFile(sandbox, name)
            assert mode == "r", mode
            if name not in sandbox.files:
                raise FileNotFoundError(name)
            return io.StringIO(sandbox.files[name].decode())

        namespace = sandbox.__dict__.setdefault("kernel", {"open": open_file})
        output = io.StringIO()
        error = None
        with redirect_stdout(output):
            try:
                exec(payload["code"], namespace)
            except Exception as exc:
                error = type(exc).__name__
        return process(
            {
                "state": "completed",
                "exit_code": int(error is not None),
                "output": output.getvalue(),
                "error": error,
            }
        )

    def snapshot_directory(sandbox, root, **kwargs):
        assert root == "/workspace"
        identity = f"im-source-snapshot-{len(snapshots)}"
        snapshots[identity] = deepcopy(sandbox.files)
        return SimpleNamespace(object_id=identity)

    def mount_image(sandbox, root, image):
        assert root == "/workspace"
        mounts.append((sandbox.object_id, image.object_id))
        sandbox.files.update(deepcopy(snapshots[image.object_id]))

    def terminate(sandbox, **kwargs):
        terminations.append(sandbox.object_id)
        if sandbox.object_id not in deferred:
            original_terminate(sandbox, **kwargs)

    fake_modal.sandbox_exec_handler = execute
    monkeypatch.setattr(modal.Sandbox, "snapshot_directory", snapshot_directory, raising=False)
    monkeypatch.setattr(modal.Sandbox, "mount_image", mount_image, raising=False)
    monkeypatch.setattr(modal.Sandbox, "terminate", terminate)
    return SimpleNamespace(
        cloud=fake_modal,
        snapshots=snapshots,
        mounts=mounts,
        terminations=terminations,
        deferred=deferred,
        calls=session_calls,
    )


def stage_private_source(lead, dataset, transfer):
    if transfer == "artifact":
        exported = invoke_native(
            lead,
            "platform",
            {
                "name": "export_data",
                "arguments": {"source_cell": str(dataset.source.pk), "format": "jsonl"},
            },
        )
        return invoke_native(
            lead,
            "fetch_artifact",
            {"artifact": exported.result["outputs"]["artifact"]["artifact"]},
        ).result["path"]
    arguments = {"cell": str(dataset.source.pk)}
    if transfer == "original":
        data = b"original-withheld-source-917223\n"
        identity = hashlib.sha256(data).hexdigest()
        original = paths.source_path(dataset.pk, identity)
        original.parent.mkdir(parents=True, exist_ok=True)
        original.write_bytes(data)
        dataset.source_spec = {
            **dataset.source_spec,
            "sources": [{"id": identity, "filename": "source.txt"}],
        }
        dataset.save(update_fields=["source_spec"])
        arguments["original"] = identity
    else:
        arguments["export"] = True
    return invoke_native(lead, "inspect_source", arguments).result["path"]


def copy_source_and_checkpoint(lead, staged_path):
    copied = invoke_native(
        lead,
        "workspace",
        {
            "operation": "python",
            "code": (
                f"with open({staged_path!r}) as source:\n"
                "    source_memory = source.read()\n"
                "with open('copied.jsonl', 'w') as destination:\n"
                "    destination.write(source_memory)\n"
                "print(source_memory)\n"
            ),
        },
    )
    assert copied.result["exit_code"] == 0
    invoke_native(
        lead,
        "workspace",
        {"operation": "write", "path": "notes.md", "text": "Source inspection complete"},
    )
    lead.refresh_from_db()
    assert lead.workspace.get("snapshot"), lead.workspace
    return deepcopy(lead.workspace["snapshot"])


def assert_fresh_source_workspace(lead):
    checked = invoke_native(
        lead,
        "workspace",
        {
            "operation": "python",
            "code": (
                "print('source_memory' in globals())\n"
                "try:\n"
                "    with open('copied.jsonl') as source:\n"
                "        print(source.read())\n"
                "except FileNotFoundError:\n"
                "    print('copy_absent')\n"
            ),
        },
    )
    assert checked.result["exit_code"] == 0, checked.result
    assert checked.result["output"].splitlines() == ["False", "copy_absent"]


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("transfer", ["export", "original", "artifact"])
@pytest.mark.parametrize("provided_sandbox", [False, True])
def test_source_sealing_fences_workspace_bytes_copies_memory_and_snapshot(
    research_source_sandbox, transfer, provided_sandbox
):
    provider = research_source_sandbox
    dataset, user = passengers()
    owner = preparation_research(dataset, user, key="source-workspace-fence")
    lead = owner.agents.get(parent__isnull=True)
    staged_path = stage_private_source(lead, dataset, transfer)
    before = invoke_native(lead, "workspace", {"operation": "read", "path": staged_path})
    assert before.result["text"]
    snapshot = copy_source_and_checkpoint(lead, staged_path)
    old = provider.cloud.sandboxes[lead.workspace["sandbox"]]
    assert old.files["/workspace/work/copied.jsonl"] == old.files[staged_path]
    assert provider.snapshots[snapshot["image"]][staged_path] == old.files[staged_path]
    seal_preparation_source(dataset, "seal-workspace-source")
    previous_calls = len(provider.calls)
    read = research.claim(
        lead, "sealed-workspace-read", "workspace", {"operation": "read", "path": staged_path}
    )

    with pytest.raises(InputValidationError):
        research_tools.invoke(read, workspace=old if provided_sandbox else None)

    assert old.object_id in provider.terminations
    assert old.poll() is not None
    assert not [
        call
        for call in provider.calls[previous_calls:]
        if call[0] == old.object_id and call[2] and call[2].get("operation") != "health"
    ]
    assert_fresh_source_workspace(lead)
    lead.refresh_from_db()
    assert lead.workspace["sandbox"] != old.object_id
    assert not provider.mounts
    with pytest.raises(InputValidationError):
        invoke_native(lead, "workspace", {"operation": "read", "path": staged_path})


@pytest.mark.covers("privacy")
def test_unknown_workspace_exit_keeps_the_original_identity_and_blocks_reads_and_python(
    research_source_sandbox,
):
    provider = research_source_sandbox
    dataset, user = passengers()
    owner = preparation_research(dataset, user, key="source-workspace-unknown-exit")
    lead = owner.agents.get(parent__isnull=True)
    staged_path = stage_private_source(lead, dataset, "export")
    copy_source_and_checkpoint(lead, staged_path)
    old = provider.cloud.sandboxes[lead.workspace["sandbox"]]
    provider.deferred.add(old.object_id)
    seal_preparation_source(dataset, "seal-workspace-unknown-exit")
    previous_calls = len(provider.calls)
    for index, arguments in enumerate(
        [
            {"operation": "read", "path": "copied.jsonl"},
            {"operation": "python", "code": "print(source_memory)"},
        ]
    ):
        action = research.claim(lead, f"await-workspace-exit-{index}", "workspace", arguments)
        with pytest.raises(InputValidationError):
            research_tools.invoke(action, workspace=old)
        lead.refresh_from_db()
        assert lead.workspace["sandbox"] == old.object_id
        assert lead.workspace.get("snapshot")
        assert provider.snapshots[lead.workspace["snapshot"]["image"]][staged_path]
        assert old.poll() is None
        assert len(provider.cloud.sandboxes) == 1
    assert not [
        call
        for call in provider.calls[previous_calls:]
        if call[2] and call[2].get("operation") != "health"
    ]
    assert old.object_id in provider.terminations

    # The provider finally confirms the original sandbox exited.
    old.exit_code = 137
    provider.deferred.remove(old.object_id)
    with pytest.raises(InputValidationError):
        invoke_native(lead, "workspace", {"operation": "read", "path": "copied.jsonl"})
    lead.refresh_from_db()
    assert not lead.workspace.get("snapshot")
    assert_fresh_source_workspace(lead)
    lead.refresh_from_db()
    assert lead.workspace["sandbox"] != old.object_id
    assert not provider.mounts


@pytest.mark.covers("privacy")
def test_sealed_source_snapshot_is_not_restored_after_the_original_workspace_expired(
    research_source_sandbox,
):
    provider = research_source_sandbox
    dataset, user = passengers()
    owner = preparation_research(dataset, user, key="source-workspace-expired")
    lead = owner.agents.get(parent__isnull=True)
    staged_path = stage_private_source(lead, dataset, "export")
    copy_source_and_checkpoint(lead, staged_path)
    old = provider.cloud.sandboxes[lead.workspace["sandbox"]]
    old.exit_code = 0
    seal_preparation_source(dataset, "seal-expired-workspace-source")

    with pytest.raises(InputValidationError):
        invoke_native(lead, "workspace", {"operation": "read", "path": "copied.jsonl"})

    assert len(provider.cloud.sandboxes) == 1
    assert_fresh_source_workspace(lead)
    lead.refresh_from_db()
    assert lead.workspace["sandbox"] != old.object_id
    assert not provider.mounts


@pytest.mark.covers("privacy")
def test_concurrent_native_partition_publication_never_exposes_partial_training_rows():
    dataset, user = passengers()
    owner = preparation_research(dataset, user, key="concurrent-partitions")
    plans = []
    for key, role in (("first", "train"), ("second", "final")):
        submitted = preparation_platform_call(
            owner,
            key,
            "create_data_partition",
            name=key,
            source_cell=str(dataset.source.pk),
            recipe={
                "seed": 7,
                "fractions": {"train": 0.5, "final": 0.5},
                "holdouts": [{"field": "PassengerId", "values": [100], "role": role}],
            },
        )
        plans.append(DataPartitionPlan.objects.get(pk=submitted["workflow"]["id"]))
    first, second = plans
    first_train_written, release_first, contender_entered = Event(), Event(), Event()
    contender_boundary = []

    def build_first():
        close_old_connections()
        train_inserted = False

        def observe(execute, sql, params, many, context):
            nonlocal train_inserted
            if train_inserted and not first_train_written.is_set() and sql.startswith("SELECT"):
                first_train_written.set()
                assert release_first.wait(20), "The first partition was not released"
            result = execute(sql, params, many, context)
            if sql.startswith(f'INSERT INTO "{DataPartitionMember._meta.db_table}"'):
                train_inserted = train_inserted or "train" in params
            return result

        try:
            with connection.execute_wrapper(observe):
                partition_plans.build(first.pk)
        finally:
            connections.close_all()

    def build_second():
        close_old_connections()

        def observe(execute, sql, params, many, context):
            # A serialized publisher waits before its project lock. The old publisher
            # reaches a final insert while the first plan's train member is visible.
            if (
                not contender_entered.is_set()
                and "FOR UPDATE" in sql
                and f'"{Project._meta.db_table}"' in sql
                and f'"{DataPartitionPlan._meta.db_table}"' not in sql
            ):
                contender_boundary.append("project")
                contender_entered.set()
            result = execute(sql, params, many, context)
            if (
                not contender_entered.is_set()
                and sql.startswith(f'INSERT INTO "{DataPartitionMember._meta.db_table}"')
                and "final" in params
            ):
                contender_boundary.append("final")
                contender_entered.set()
            return result

        try:
            with connection.execute_wrapper(observe):
                partition_plans.build(second.pk)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first_future = pool.submit(build_first)
        second_future = None
        try:
            assert first_train_written.wait(20), "The first partition did not reach publication"
            second_future = pool.submit(build_second)
            assert contender_entered.wait(20), "The competing partition did not reach publication"
            if contender_boundary == ["final"]:
                second_future.result(timeout=30)
            visible = list(first.members.select_related("cell__dataset"))
        finally:
            release_first.set()
        first_future.result(timeout=30)
        if second_future is not None:
            second_future.result(timeout=30)

    assert visible == []
    first.refresh_from_db()
    second.refresh_from_db()
    assert first.state == "completed", first.error
    assert second.state == "failed"
    assert not second.members.exists()
    final = first.members.select_related("cell__dataset").get(role="final").cell
    held = keys(final)
    train = first.members.select_related("cell__dataset").get(role="train").cell
    assert not keys(train) & held
    assert research_tools.source_cell(owner, train.pk) == train


@pytest.mark.covers("privacy")
def test_partition_publication_rechecks_final_rows_after_assignment_was_prepared(tmp_path):
    dataset, _ = passengers()
    stale = partition_plans.request_plan(
        dataset.project,
        name="Already assigned partition",
        request_key="stale-assignment",
        source_cell=dataset.source,
        recipe={"seed": 7, "fractions": {"train": 0.5, "final": 0.5}},
    )
    assignments = tmp_path / "assignments.jsonl"
    assignments.write_text(
        "".join(
            json.dumps({"row": index, "group": index, "role": "train" if index < 20 else "final"})
            + "\n"
            for index in range(len(PASSENGERS))
        )
    )
    assigned, release = Event(), Event()

    def build_stale():
        close_old_connections()

        def observe(execute, sql, params, many, context):
            if (
                not assigned.is_set()
                and sql.startswith(f'UPDATE "{DataPartitionPlan._meta.db_table}"')
                and any(
                    isinstance(value := getattr(parameter, "obj", None), dict)
                    and value.get("progress", {}).get("stage") == "writing"
                    for parameter in params
                )
            ):
                assigned.set()
                assert release.wait(20), "The stale partition was not released"
            return execute(sql, params, many, context)

        try:
            with connection.execute_wrapper(observe):
                partition_plans.build(stale.pk, assignment_file=assignments)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(build_stale)
        try:
            assert assigned.wait(20), "The partition did not finish preparing its assignments"
            sealed = partition_plans.request_plan(
                dataset.project,
                name="New final rows",
                request_key="seal-after-assignment",
                source_cell=dataset.source,
                recipe={
                    "seed": 7,
                    "fractions": {"train": 0.5, "final": 0.5},
                    "holdouts": [{"field": "PassengerId", "values": [100], "role": "final"}],
                },
            )
            partition_plans.build(sealed.pk)
            sealed.refresh_from_db()
            assert sealed.state == "completed", sealed.error
        finally:
            release.set()
        future.result(timeout=30)
    stale.refresh_from_db()
    assert stale.state == "failed"
    assert not stale.members.exists()
    assert sealed.members.get(role="final").cell.rows > 0


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("state", ["failed", "cancelled"])
def test_retained_interrupted_partition_seals_final_but_cannot_admit_training_members(state):
    dataset, user = passengers()
    owner = preparation_research(dataset, user, key="historical-partition-members")
    interrupted = seal_preparation_source(dataset, "historical-interrupted-partition")
    # Durable state left by older workers after member commits but before plan completion.
    DataPartitionPlan.objects.filter(pk=interrupted.pk).update(state=state, report={})
    interrupted.refresh_from_db()
    members = {
        member.role: member.cell for member in interrupted.members.select_related("cell__dataset")
    }
    held = keys(members["final"])
    with pytest.raises(research_tools.SealedSourceError):
        research_tools.source_cell(owner, dataset.source.pk)
    with pytest.raises(research_tools.SealedSourceError):
        research_tools.source_cell(owner, members["final"].pk)
    for platform_reads in (False, True):
        with pytest.raises(InputValidationError):
            research_tools.source_cell(owner, members["train"].pk, platform_reads=platform_reads)
    successor = partition_plans.request_plan(
        dataset.project,
        name="Later partition",
        request_key="after-historical-interruption",
        source_cell=dataset.source,
        recipe={"seed": 37, "fractions": {"train": 0.5, "final": 0.5}},
    )
    partition_plans.build(successor.pk)
    successor.refresh_from_db()
    assert successor.state == "completed", successor.error
    assert successor.report["inherited_final_rows"] == members["final"].rows
    assert held <= keys(successor.members.get(role="final").cell)
    assert not held & keys(successor.members.get(role="train").cell)


def source_with_private_value(key):
    user = make_user()
    project = make_project(member=user)
    dataset = Dataset.objects.create(project=project, name=key)
    hidden = "withheld-mediated-source-517239"
    land.land_rows(dataset, [{**row, "Sex": hidden} for row in PASSENGERS], user=user)
    dataset.refresh_from_db()
    owner = preparation_research(dataset, user, key=key)
    return dataset, owner, owner.agents.get(parent__isnull=True), hidden


@pytest.mark.covers("privacy")
def test_native_action_context_read_projects_a_retained_source_error_after_sealing():
    dataset, owner, lead, hidden = source_with_private_value("context-source-error")
    spec = deepcopy(SPEC)
    spec["target"]["column"] = "Sex"
    spec["excluded"].append({"column": "Survived", "reason": "outcome"})
    failed = research.claim(
        lead,
        "unlisted-target-value",
        "platform",
        {
            "name": "prepare_dataset",
            "arguments": {
                "dataset": str(dataset.pk),
                "source_cell": str(dataset.source.pk),
                "source_fingerprint": dataset.source.fingerprint,
                "spec": spec,
            },
        },
    )
    research_agent.run_tool(lead, failed)
    failed.refresh_from_db()
    assert failed.state == "failed"
    assert hidden in failed.result["error"]
    reference = f"research_action:{failed.pk}"
    before = invoke_native(lead, "explore_context", {"operation": "read", "reference": reference})
    assert hidden in before.result["content"]
    seal_preparation_source(dataset, "seal-context-source-error")

    after = invoke_native(lead, "explore_context", {"operation": "read", "reference": reference})
    error_page = invoke_native(
        lead, "explore_context", {"operation": "read", "reference": reference, "path": "/error"}
    )
    assert hidden not in json.dumps(after.result)
    assert hidden not in json.dumps(error_page.result)
    assert hidden not in json.dumps(research_agent.tool_content(before))
    assert json.loads(after.result["content"])["state"] == "failed"
    failed.refresh_from_db()
    assert hidden in failed.result["error"]


@pytest.mark.covers("privacy")
def test_cached_workspace_output_keeps_its_source_dependency_after_the_workspace_is_discarded(
    research_source_sandbox,
):
    dataset, owner, lead, hidden = source_with_private_value("cached-workspace-source")
    staged_path = stage_private_source(lead, dataset, "export")
    printed = invoke_native(
        lead,
        "workspace",
        {
            "operation": "python",
            "code": (
                f"with open({staged_path!r}) as source:\n"
                "    source_memory = source.read()\n"
                "with open('retained-copy.jsonl', 'w') as destination:\n"
                "    destination.write(source_memory)\n"
                "print(source_memory)"
            ),
        },
    )
    assert hidden in printed.result["output"]
    retained = deepcopy(printed.result)
    cached = invoke_native(lead, "inspect_action", {"action": str(printed.pk), "limit": 32000})
    assert hidden in cached.result["text"]
    copied = invoke_native(
        lead,
        "retain_artifact",
        {
            "path": "retained-copy.jsonl",
            "title": "Retained source copy",
            "kind": "data",
            "metadata": {"source_cells": []},
        },
    )
    artifact_id = copied.result["id"]
    artifact_page = invoke_native(lead, "inspect_action", {"action": artifact_id, "limit": 32000})
    assert hidden in artifact_page.result["text"]
    helper = specialist(lead)
    staged_copy = invoke_native(helper, "fetch_artifact", {"artifact": artifact_id})
    assert staged_copy.result["bytes"] > 0
    lead.messages = [
        *research_agent.messages(lead, tools=[]),
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": printed.request_key,
                    "type": "function",
                    "function": {"name": "workspace", "arguments": json.dumps(printed.arguments)},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": printed.request_key,
            "content": json.dumps(research_agent.tool_observation(printed)),
        },
    ]
    lead.save(update_fields=["messages"])
    seal_preparation_source(dataset, "seal-cached-workspace-source")
    with pytest.raises(InputValidationError):
        invoke_native(lead, "workspace", {"operation": "read", "path": staged_path})
    assert_fresh_source_workspace(lead)

    with pytest.raises(InputValidationError):
        invoke_native(lead, "fetch_artifact", {"artifact": artifact_id})
    with pytest.raises(InputValidationError):
        invoke_native(
            helper, "workspace", {"operation": "read", "path": staged_copy.result["path"]}
        )
    assert not research_evidence.artifacts(owner).filter(pk=artifact_id).exists()
    artifact_after = invoke_native(lead, "inspect_action", {"action": artifact_id, "limit": 32000})
    assert hidden not in json.dumps(artifact_after.result)
    for action in (printed, cached, artifact_page):
        reopened = invoke_native(lead, "inspect_action", {"action": str(action.pk), "limit": 32000})
        assert hidden not in json.dumps(reopened.result)
        assert hidden not in json.dumps(research_agent.tool_content(action))
    history = invoke_native(lead, "history", {"tool": "workspace", "query": hidden})
    assert history.result["actions"] == []
    assert hidden not in json.dumps(research_agent.messages(lead, tools=[]))
    printed.refresh_from_db()
    assert printed.result == retained


@pytest.mark.covers("privacy")
def test_source_bound_helper_findings_are_projected_in_native_evidence_after_sealing():
    dataset, owner, lead, hidden = source_with_private_value("helper-finding-source")
    helper = research.delegate(
        lead,
        Delegate(
            request_key="describe-source-values",
            role="data",
            responsibility="describe-source-values",
            task="Inspect source values",
            deliverables=[
                {"name": "values", "kind": "finding", "acceptance": "Cite source evidence"}
            ],
        ),
    )
    inspected = invoke_native(
        helper, "inspect_source", {"cell": str(dataset.source.pk), "limit": 1}
    )
    finished = invoke_native(
        helper,
        "finish",
        {
            "outcome": "completed",
            "summary": f"The source contains {hidden}",
            "deliverables": [
                {
                    "name": "values",
                    "findings": [
                        {
                            "kind": "observation",
                            "statement": f"Sex has value {hidden}",
                            "evidence": [{"kind": "action", "id": str(inspected.pk)}],
                        }
                    ],
                }
            ],
        },
    )
    helper.refresh_from_db()
    assert helper.state == "completed", finished.result
    assert hidden in json.dumps(research_agent.evidence(lead))
    cached_finish = invoke_native(
        lead, "inspect_action", {"action": str(finished.pk), "limit": 32000}
    )
    assert hidden in cached_finish.result["text"]
    raw_result = deepcopy(helper.result)
    seal_preparation_source(dataset, "seal-helper-finding-source")

    assert hidden not in json.dumps(research_agent.evidence(lead))
    assert hidden not in json.dumps(research_agent.messages(lead, tools=[]))
    inspected_helper = invoke_native(lead, "inspect_agent", {"agent": str(helper.pk)})
    assert hidden not in json.dumps(inspected_helper.result)
    packet = research_agent.tool_observation(inspected_helper)["data"]
    assert packet["agent"] == str(helper.pk)
    assert packet["state"] == "completed"
    for action in (finished, cached_finish):
        reopened = invoke_native(lead, "inspect_action", {"action": str(action.pk), "limit": 32000})
        assert hidden not in json.dumps(reopened.result)
    history = invoke_native(lead, "history", {"tool": "finish", "query": hidden})
    assert history.result["actions"] == []
    helper.refresh_from_db()
    assert helper.result == raw_result


@pytest.mark.covers("privacy")
def test_sealed_job_and_helper_projections_preserve_operational_identities_and_states():
    dataset, owner, lead, _ = source_with_private_value("sealed-safe-status")
    helper = specialist(lead)
    inspected = invoke_native(
        helper, "inspect_source", {"cell": str(dataset.source.pk), "limit": 1}
    )
    submitted = invoke_native(
        lead,
        "platform",
        {
            "name": "create_data_partition",
            "arguments": {
                "name": "Native split",
                "source_cell": str(dataset.source.pk),
                "recipe": {"seed": 19, "fractions": {"train": 0.5, "final": 0.5}},
            },
        },
    )
    plan = DataPartitionPlan.objects.get(pk=submitted.result["workflow"]["id"])
    partition_plans.build(plan.pk)
    plan.refresh_from_db()
    assert plan.state == "completed", plan.error
    job = invoke_native(
        lead,
        "platform",
        {"name": "get_job", "arguments": {"kind": "data_partition", "id": str(plan.pk)}},
    )
    helper_view = invoke_native(lead, "inspect_agent", {"agent": str(helper.pk)})

    job_packet = research_agent.tool_observation(job)["data"]
    assert job_packet["id"] == str(plan.pk)
    assert job_packet["kind"] == "data_partition"
    assert job_packet["status"] == "completed"
    assert job_packet["progress"]["state"] == "completed"
    helper_packet = research_agent.tool_observation(helper_view)["data"]
    assert helper_packet["agent"] == str(helper.pk)
    assert helper_packet["state"] == helper.state
    retained = next(item for item in helper_packet["actions"] if item["id"] == str(inspected.pk))
    assert retained["state"] == "completed"
    assert retained["result"]["access"] == "sealed_data"


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("historical", [False, True])
def test_source_failures_in_facts_and_verified_artifacts_follow_current_access(historical):
    dataset, owner, lead, hidden = source_with_private_value("verified-record-source")
    spec = deepcopy(SPEC)
    spec["target"]["column"] = "Sex"
    spec["excluded"].append({"column": "Survived", "reason": "outcome"})
    failed = research.claim(
        lead,
        "source-diagnostic",
        "platform",
        {
            "name": "prepare_dataset",
            "arguments": {
                "dataset": str(dataset.pk),
                "source_cell": str(dataset.source.pk),
                "source_fingerprint": dataset.source.fingerprint,
                "spec": spec,
            },
        },
    )
    research_agent.run_tool(lead, failed)
    failed.refresh_from_db()
    assert failed.state == "failed" and hidden in failed.result["error"]
    cached = invoke_native(lead, "review", {"operation": "facts"})
    assert hidden in json.dumps(cached.result)
    action = research.claim(lead, "verified-record", "finish", {"outcome": "unmet"})
    artifact = research_acceptance.retain_manifest(action)
    assert hidden.encode() in research.artifact_bytes(artifact, limit=1000000)
    if historical:
        artifact.metadata.pop("source_cells", None)
        artifact.save(update_fields=["metadata"])

    seal_preparation_source(dataset, "seal-verified-record-source")

    fresh = invoke_native(lead, "review", {"operation": "facts"})
    assert hidden not in json.dumps(fresh.result)
    assert hidden not in json.dumps(research_agent.tool_content(cached))
    failure = next(
        item for item in fresh.result["execution_failures"] if item["receipt"] == str(failed.pk)
    )
    assert failure["state"] == "failed"
    inspected = invoke_native(lead, "inspect_action", {"action": str(cached.pk), "limit": 32000})
    assert hidden not in json.dumps(inspected.result)
    with pytest.raises(InputValidationError, match="approved inputs"):
        invoke_native(lead, "fetch_artifact", {"artifact": str(artifact.pk)})
    failed.refresh_from_db()
    cached.refresh_from_db()
    assert hidden in failed.result["error"]
    assert hidden in json.dumps(cached.result)
    assert hidden.encode() in research.artifact_bytes(artifact, limit=1000000)


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("invalid", [False, True])
@pytest.mark.parametrize("historical", [False, True])
def test_flow_report_source_diagnostics_are_withheld_without_hiding_safe_status_reports(
    invalid, historical
):
    dataset, owner, _, hidden = source_with_private_value("flow-receipt-source")
    experiment = experiment_on(dataset, owner.created_by)
    document = deepcopy(experiment.revisions.get(number=1).document)
    schema = {"type": "object"}
    if invalid:
        schema["properties"] = {"Sex": {"enum": ["permitted"]}}
    document["nodes"].append(
        {
            "id": "check",
            "kind": "check_data",
            "title": "Check source",
            "position": {"x": 500, "y": 0},
            "config": {},
            "operation": {
                "tool": "platform",
                "arguments": {"name": "check_data", "arguments": {"row_schema": schema}},
            },
        }
    )
    document["edges"] = [{"source": "data_0", "target": "check", "output": "data", "input": "data"}]
    document["outputs"] = {"checked": {"node": "check", "port": "data"}}
    revision = research_experiments.revise(
        experiment, expected_version=1, document=document, request_key="source-check"
    )
    parent = start(experiment, owner.created_by)
    run = execute_saved(parent, revision.number)
    run.refresh_from_db()
    assert run.state == ("unmet" if invalid else "completed")
    node = run.execution.nodes.get(node="check")
    assert (hidden in node.error) is invalid
    experiment_dispatch.reconcile(parent)
    artifact = parent.artifacts.get(metadata__flow_run=str(run.pk))
    assert (hidden.encode() in research.artifact_bytes(artifact, limit=1000000)) is invalid
    if historical:
        artifact.metadata.pop("source_cells", None)
        artifact.save(update_fields=["metadata"])
    lead = parent.agents.get(parent__isnull=True)
    cached = invoke_native(lead, "review", {"operation": "facts"})

    seal_preparation_source(dataset, "seal-flow-receipt-source")

    observed = experiment_dispatch.observations(parent)
    assert hidden not in json.dumps(observed)
    assert observed[0]["state"] == run.state
    checked = next(item for item in observed[0]["nodes"] if item["node"] == "check")
    assert checked["state"] == node.state
    assert hidden not in json.dumps(research_agent.tool_content(cached))
    if invalid:
        with pytest.raises(InputValidationError, match="approved inputs"):
            invoke_native(lead, "fetch_artifact", {"artifact": str(artifact.pk)})
        node.refresh_from_db()
        assert hidden in node.error
        assert hidden.encode() in research.artifact_bytes(artifact, limit=1000000)
    else:
        assert research.accessible_artifact(parent, artifact.pk).pk == artifact.pk


def frozen_serving_example(fake_modal, *, bound=True):
    user = make_user()
    project = make_project(member=user)
    dataset = Dataset.objects.create(project=project, name="frozen-serving-source")
    hidden = "withheld-serving-source-517239"
    land.land_rows(
        dataset, [{"input": {"Sex": hidden, "case": index}} for index in range(8)], user=user
    )
    dataset.refresh_from_db()
    example = {
        "id": "source-example",
        "cell": str(dataset.source.pk),
        "cell_fingerprint": dataset.source.fingerprint,
        "input_sha256": hashlib.sha256(hidden.encode()).hexdigest(),
        "row": 0,
        "input_path": ["Sex"],
        "requirements": ["Return the supplied value"],
    }
    owner = research.create(
        dataset.project,
        user=user,
        request_key="frozen-serving-report",
        objective="Inspect the frozen serving example",
        task={"deliverable": "Verified serving result"},
        context_roots=[f"cell:{dataset.source.pk}"],
        acceptance={"serving_examples": [example]},
        budget={},
    )
    lead = owner.agents.get(parent__isnull=True)
    history = research_agent.messages(lead, tools=[])
    base_path = ".base_models/source-fixture"
    base_identity = "a" * 64
    model = DeployedModel.objects.create(
        project=owner.project,
        model_id="frozen-example-model",
        base_model_id="Qwen/Qwen3-0.6B",
        status="ready",
        gpu_type="L4",
        max_model_len=512,
        weights_path=f"/weights/{base_path}",
        adapter_path="/weights/example-adapter",
        serving_runtime={
            "lease": {
                "assignment": str(owner.pk),
                "allocation": str(uuid4()),
                "environment": "test",
                "max_requests": 1,
                "execution_seconds": 600,
                "deadline": (timezone.now() + timedelta(seconds=120)).isoformat(),
                "staged_base": {"path": base_path, "identity": base_identity},
            },
        },
    )
    fake_modal.files[f"{base_path}/.base-manifest.json"] = json.dumps(
        {"identity": base_identity}
    ).encode()

    def respond(**request):
        body = json.loads(request["body"])
        assert body["messages"][-1] == {"role": "user", "content": hidden}
        return {
            "status": 200,
            "body": json.dumps(
                {
                    "choices": [{"message": {"content": hidden}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                    "model": model.model_id,
                }
            ),
        }

    worker = worker_cls_name(model.gpu_type, serve_image_key(model.base_model_id), enable_lora=True)
    fake_modal.deploy("overmind-inference", f"{worker}.infer", respond)
    arguments = {
        "operation": "infer",
        "deployment": str(model.pk),
        "max_tokens": 32,
        **(
            {"example": example["id"]}
            if bound
            else {"messages": [{"role": "user", "content": hidden}]}
        ),
    }
    action = research.claim(lead, "native-source-inference", "serving", arguments)
    with patch("overbae.tasks.inference_requests.inspect_inference_request.apply_async"):
        submitted = research_tools.invoke(action)
        request = InferenceRequest.objects.get(pk=submitted["id"])
        inference_requests.advance(request.pk)
        inference_requests.advance(request.pk)
    request.refresh_from_db()
    assert request.state == "succeeded", request.error_code
    assert request.result["content"] == hidden
    assert (request.payload.get("research_source") == example) is bound
    # Recover after provider completion and before committing the native tool reply.
    result = research_tools.invoke(action)
    research.complete(action, result, cost=0)
    assert action.result["result"]["content"] == hidden
    return dataset, owner, lead, request, action, hidden, history


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("bound", [False, True])
@pytest.mark.parametrize("historical", [False, True])
def test_frozen_serving_examples_follow_current_access_in_reports_and_cached_replies(
    fake_modal, bound, historical
):
    dataset, owner, lead, request, action, hidden, history = frozen_serving_example(
        fake_modal, bound=bound
    )
    cached_serving = invoke_native(lead, "serving", {"operation": "inspect"})
    cached_facts = invoke_native(lead, "review", {"operation": "facts"})
    finish = research.claim(lead, "serving-verified-record", "finish", {"outcome": "unmet"})
    artifact = research_acceptance.retain_manifest(finish)
    assert hidden.encode() in research.artifact_bytes(artifact, limit=1000000)
    if historical:
        artifact.metadata.pop("source_cells", None)
        artifact.save(update_fields=["metadata"])
    cached = (action, cached_serving, cached_facts)
    for retained in cached:
        history.extend(
            [
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": retained.request_key,
                            "type": "function",
                            "function": {
                                "name": retained.tool,
                                "arguments": json.dumps(retained.arguments),
                            },
                        }
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": retained.request_key,
                    "content": json.dumps(research_agent.tool_observation(retained)),
                },
            ]
        )
    lead.messages = history
    lead.save(update_fields=["messages"])
    seal_preparation_source(dataset, "seal-frozen-serving-source")

    facts = invoke_native(lead, "review", {"operation": "facts"})
    inference = facts.result["serving"][0]["inferences"][0]
    assert inference["id"] == str(request.pk)
    assert inference["state"] == "succeeded"
    assert (hidden in json.dumps(facts.result)) is not bound
    serving = research_serving.describe(owner)[0]
    assert serving["deployment"] == str(request.deployment_id)
    assert serving["requests"][0]["id"] == str(request.pk)
    assert serving["requests"][0]["status"] == "succeeded"
    assert (hidden in json.dumps(serving)) is not bound
    projected = research_evidence.action_result(owner, action)
    assert projected["id"] == str(request.pk)
    assert projected["status"] == "succeeded"
    assert projected["provider_call_id"] == request.remote_id
    for retained in cached:
        assert (hidden in json.dumps(research_agent.tool_content(retained))) is not bound
        inspected = invoke_native(
            lead, "inspect_action", {"action": str(retained.pk), "limit": 32000}
        )
        assert (hidden in json.dumps(inspected.result)) is not bound
    messages = research_agent.messages(lead, tools=[])
    for retained in cached:
        message = next(
            item for item in messages if item.get("tool_call_id") == retained.request_key
        )
        assert (hidden in message["content"]) is not bound
    if bound:
        with pytest.raises(InputValidationError, match="approved inputs"):
            invoke_native(lead, "fetch_artifact", {"artifact": str(artifact.pk)})
    else:
        assert research.accessible_artifact(owner, artifact.pk).pk == artifact.pk
    request.refresh_from_db()
    action.refresh_from_db()
    assert request.payload["messages"][-1]["content"] == hidden
    assert request.result["content"] == hidden
    assert action.result["result"]["content"] == hidden
    assert hidden.encode() in research.artifact_bytes(artifact, limit=1000000)


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("tool", ["inspect_source", "workspace"])
@pytest.mark.parametrize("seal_during_review", [False, True])
@pytest.mark.django_db(transaction=True)
def test_answer_reviewer_uses_current_source_access_for_retained_reads_and_code(
    fake_llm, research_source_sandbox, tool, seal_during_review
):
    dataset, previous, _, hidden = source_with_private_value("answer-review-source")
    owner = experiment_conversation.send(
        experiment_on(dataset, previous.created_by),
        previous.created_by,
        text="Describe the source observations",
        request_key="source-answer",
    )
    lead = owner.agents.get(parent__isnull=True)
    if tool == "inspect_source":
        retained = invoke_native(lead, tool, {"cell": str(dataset.source.pk), "limit": 1})
    else:
        path = stage_private_source(lead, dataset, "export")
        retained = invoke_native(
            lead,
            tool,
            {
                "operation": "python",
                "code": f"with open({path!r}) as source:\n    print(source.read())\nprint({hidden!r})",
            },
        )
    assert hidden in json.dumps(retained.result)
    original = deepcopy(retained.result)
    if not seal_during_review:
        seal_preparation_source(dataset, "seal-answer-review-source")
        if tool == "workspace":
            with pytest.raises(InputValidationError, match="newly sealed"):
                invoke_native(lead, "workspace", {"operation": "read", "path": path})

    entered, release = Event(), Event()

    def review(request):
        packet = json.loads(request.messages[-1]["content"])
        if seal_during_review:
            entered.set()
            assert release.wait(20), "The source-sealing barrier was not released"
        return json.dumps(
            {
                "answers": {
                    key: {
                        "choice": "fail",
                        "reasoning": hidden if seal_during_review else "The answer needs revision",
                    }
                    for key in packet["questions"]
                }
            }
        )

    fake_llm.on(lambda request: bool(request.schema), review)

    def finish_answer():
        close_old_connections()
        try:
            return invoke_native(
                lead,
                "finish",
                {
                    "delivery": "answer",
                    "outcome": "completed",
                    "summary": "Source details are sealed.",
                },
            )
        finally:
            close_old_connections()

    if seal_during_review:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(finish_answer)
            try:
                assert entered.wait(15), "The reviewer did not receive its evidence"
                seal_preparation_source(dataset, "seal-answer-review-source")
            finally:
                release.set()
            finished = future.result(timeout=20)
    else:
        finished = finish_answer()
    assert finished.result["accepted"] is False
    packet = json.loads(fake_llm.requests[-1].messages[-1]["content"])
    assert "answer_fidelity" in packet["questions"]
    assert (hidden in json.dumps(packet)) is seal_during_review
    assert hidden not in json.dumps(finished.result)
    reviewed = lead.actions.get(tool="review_model")
    inspected = invoke_native(lead, "inspect_action", {"action": str(reviewed.pk), "limit": 32000})
    assert hidden not in json.dumps(inspected.result)
    assert hidden not in json.dumps(research_agent.tool_content(reviewed))
    if seal_during_review:
        assert hidden in reviewed.result["raw"]
    retained.refresh_from_db()
    assert retained.result == original


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("review_kind", ["inference", "report", "operation"])
@pytest.mark.parametrize("seal_during_review", [False, True])
def test_source_bearing_reviews_reapply_access_to_delayed_and_cached_results(
    fake_llm, fake_modal, research_source_sandbox, review_kind, seal_during_review
):
    dataset, owner, lead, request, _serving, hidden, history = frozen_serving_example(fake_modal)
    request_payload, request_result = deepcopy(request.payload), deepcopy(request.result)
    artifact = None
    if review_kind == "report":
        stage_private_source(lead, dataset, "export")
        invoke_native(
            lead,
            "workspace",
            {"operation": "write", "path": "source-report.md", "text": hidden},
        )
        retained = invoke_native(
            lead,
            "retain_artifact",
            {"path": "source-report.md", "title": "Source report", "kind": "report"},
        )
        artifact = ResearchArtifact.objects.get(pk=retained.result["id"])

    entered, release = Event(), Event()

    def judge(call):
        packet = json.loads(call.messages[-1]["content"])
        assert hidden in json.dumps(packet)
        if seal_during_review:
            entered.set()
            assert release.wait(20), "The review response was not released"
        return json.dumps(
            {
                "answers": {
                    key: {"choice": "fail", "reasoning": hidden} for key in packet["questions"]
                }
            }
        )

    fake_llm.on(lambda call: bool(call.schema), judge)

    def review():
        close_old_connections()
        try:
            if review_kind == "operation":
                scope = {
                    "id": "serving-operation",
                    "text": "Report what the serving operation returned",
                    "started_at": owner.created_at,
                }
                result = research_acceptance.check_answer(
                    lead,
                    scope,
                    Finish(delivery="answer", outcome="unmet", summary="The inference completed."),
                    research_acceptance.operation_evidence(lead, scope),
                    "operate",
                )
                return result, None
            arguments = (
                {"operation": "inference", "inference": str(request.pk)}
                if review_kind == "inference"
                else {"operation": "report", "artifact": str(artifact.pk)}
            )
            action = invoke_native(lead, "review", arguments, key="source-review")
            return action.result, action
        finally:
            close_old_connections()

    if seal_during_review:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(review)
            try:
                assert entered.wait(15), "The reviewer did not receive its evidence"
                seal_preparation_source(dataset, "seal-delayed-review")
            finally:
                release.set()
            result, wrapper = future.result(timeout=20)
        assert hidden not in json.dumps(result)
        assert result["accepted"] is False
    else:
        result, wrapper = review()
        assert hidden in json.dumps(result)

    reviewer = lead.actions.get(tool="review_model")
    assert hidden in reviewer.result["raw"]
    cached = [reviewer, *([wrapper] if wrapper else [])]
    if not seal_during_review:
        cached.extend(
            [
                invoke_native(lead, "review", {"operation": "facts"}),
                invoke_native(lead, "inspect_action", {"action": str(reviewer.pk), "limit": 32000}),
            ]
        )
        for retained in cached:
            if retained.pk == reviewer.pk:
                continue
            history.extend(
                [
                    {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "id": retained.request_key,
                                "type": "function",
                                "function": {
                                    "name": retained.tool,
                                    "arguments": json.dumps(retained.arguments),
                                },
                            }
                        ],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": retained.request_key,
                        "content": json.dumps(research_agent.tool_observation(retained)),
                    },
                ]
            )
        # Internal reviewers reach the transcript through receipts and state updates.
        update = research_agent.state_update(history, research_agent.state(lead))
        assert update is not None and hidden in json.dumps(update)
        history.append({"role": "user", "content": json.dumps(update)})
        lead.messages = history
        lead.save(update_fields=["messages"])
        seal_preparation_source(dataset, "seal-cached-review")

    originals = {retained.pk: deepcopy(retained.result) for retained in cached}
    for retained in cached:
        inspected = invoke_native(
            lead, "inspect_action", {"action": str(retained.pk), "limit": 32000}
        )
        assert hidden not in json.dumps(inspected.result)
        assert hidden not in json.dumps(research_agent.tool_content(retained))
    assert hidden not in json.dumps(research_agent.state(lead))
    assert hidden not in json.dumps(research_agent.messages(lead, tools=[]))
    assert hidden not in json.dumps(research_acceptance.facts(owner))
    for retained in cached:
        retained.refresh_from_db()
        assert retained.result == originals[retained.pk]
    # Old receipts may carry an empty source hint without a projected-evidence snapshot.
    reviewer.arguments.pop("evidence_source_cells", None)
    reviewer.arguments["source_cells"] = []
    reviewer.save(update_fields=["arguments"])
    historical = research_evidence.action_result(owner, reviewer)
    assert historical["accepted"] is False and historical["error"] == "source_access_changed"
    assert hidden not in json.dumps(historical)
    if review_kind in {"inference", "report"}:
        # Even an empty evidence snapshot cannot erase the retained subject's dependency.
        reviewer.arguments["evidence_source_cells"] = []
        reviewer.save(update_fields=["arguments"])
        subject = research_evidence.action_result(owner, reviewer)
        assert subject["accepted"] is False and subject["error"] == "source_access_changed"
        assert hidden not in json.dumps(subject)
    request.refresh_from_db()
    assert request.payload == request_payload and request.result == request_result
    if artifact:
        assert research.artifact_bytes(artifact, limit=artifact.size).decode() == hidden


@pytest.mark.covers("privacy")
def test_saved_notes_are_projected_for_fresh_teammates_and_cached_native_delivery():
    dataset, owner, lead, hidden = source_with_private_value("remember-source")
    author = specialist(lead, "note-author")
    recipient = specialist(lead, "fresh-note-recipient")
    invoke_native(author, "inspect_source", {"cell": str(dataset.source.pk), "limit": 1})
    remembered = invoke_native(author, "remember", {"text": f"Observed value: {hidden}"})
    public = "Review the schema before choosing a model"
    invoke_native(recipient, "remember", {"text": public})
    author.refresh_from_db()
    recipient.refresh_from_db()
    cached = invoke_native(lead, "inspect_agent", {"agent": str(author.pk), "after": 1000})
    assert hidden in cached.result["notes"]
    assert cached.result["actions"] == []
    raw_arguments = deepcopy(remembered.arguments)
    raw_result = deepcopy(cached.result)
    author.messages = [
        {"role": "system", "content": "Retained system"},
        {
            "role": "user",
            "content": json.dumps(
                {"state_update": {"working_brief": research_agent.state(author)["working_brief"]}}
            ),
        },
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": remembered.request_key,
                    "type": "function",
                    "function": {"name": "remember", "arguments": json.dumps(raw_arguments)},
                }
            ],
            "_responses_output": [
                {
                    "type": "function_call",
                    "id": "fc_saved_notes",
                    "call_id": remembered.request_key,
                    "name": "remember",
                    "arguments": json.dumps(raw_arguments),
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": remembered.request_key,
            "content": json.dumps(research_agent.tool_observation(remembered)),
        },
    ]
    author.save(update_fields=["messages"])
    retained_messages = deepcopy(author.messages)
    seal_preparation_source(dataset, "seal-remember-source")

    delivered = invoke_native(recipient, "inspect_agent", {"agent": str(author.pk), "after": 1000})
    assert delivered.result["actions"] == []
    assert hidden not in json.dumps(research_agent.tool_observation(delivered))
    public = "Use only readable evidence for the next investigation"
    invoke_native(recipient, "remember", {"text": public})
    recipient.refresh_from_db()
    after_redaction = invoke_native(
        lead, "inspect_agent", {"agent": str(recipient.pk), "after": 1000}
    )
    assert after_redaction.result["notes"] == public
    assert hidden not in json.dumps(research_agent.tool_observation(cached))
    assert hidden not in json.dumps(research_agent.state(author)["working_brief"])
    assert hidden not in json.dumps(research_agent.messages(author, tools=[]))
    reopened = invoke_native(
        recipient, "inspect_action", {"action": str(remembered.pk), "limit": 32000}
    )
    assert hidden not in json.dumps(reopened.result)
    history = invoke_native(recipient, "history", {"tool": "remember", "query": hidden})
    assert history.result["actions"] == []
    public_view = invoke_native(
        author, "inspect_agent", {"agent": str(recipient.pk), "after": 1000}
    )
    assert public_view.result["notes"] == public
    assert research_agent.state(recipient)["working_brief"]["working_notes"]["text"] == public
    assert hidden not in json.dumps([item["notes"] for item in research.describe(owner)["agents"]])

    author.refresh_from_db()
    remembered.refresh_from_db()
    cached.refresh_from_db()
    assert author.notes == f"Observed value: {hidden}"
    assert author.messages == retained_messages
    assert remembered.arguments == raw_arguments
    assert cached.result == raw_result


@pytest.mark.covers("privacy")
def test_helper_followup_notes_retain_the_followup_authors_source_dependencies():
    dataset, _, lead, hidden = source_with_private_value("followup-note-source")
    helper = specialist(lead, "resumed-note-helper")
    recipient = specialist(lead, "fresh-followup-recipient")
    invoke_native(helper, "remember", {"text": "Check the input contract"})
    invoke_native(lead, "inspect_source", {"cell": str(dataset.source.pk), "limit": 1})
    invoke_native(
        lead,
        "manage_agent",
        {"agent": str(helper.pk), "operation": "stop", "reason": "Review the findings"},
    )
    resumed = invoke_native(
        lead,
        "manage_agent",
        {"agent": str(helper.pk), "operation": "resume", "reason": f"Investigate {hidden}"},
    )
    helper.refresh_from_db()
    retained_notes = helper.notes
    assert hidden in retained_notes
    seal_preparation_source(dataset, "seal-followup-note-source")

    delivered = invoke_native(recipient, "inspect_agent", {"agent": str(helper.pk), "after": 1000})
    assert hidden not in json.dumps(research_agent.tool_observation(delivered))
    assert hidden not in json.dumps(research_agent.state(helper)["working_brief"])
    reopened = invoke_native(
        recipient, "inspect_action", {"action": str(resumed.pk), "limit": 32000}
    )
    assert hidden not in json.dumps(reopened.result)
    helper.refresh_from_db()
    assert helper.notes == retained_notes


@pytest.mark.covers("privacy")
def test_unresolved_note_versions_are_withheld_without_mutating_the_retained_note():
    dataset, _, lead, hidden = source_with_private_value("unresolved-note-source")
    helper = specialist(lead, "historical-note-helper")
    recipient = specialist(lead, "fresh-historical-recipient")
    helper.notes = hidden
    helper.save(update_fields=["notes"])
    before = invoke_native(recipient, "inspect_agent", {"agent": str(helper.pk), "after": 1000})
    assert before.result["notes"] == ""
    seal_preparation_source(dataset, "seal-unresolved-note-source")

    after = invoke_native(recipient, "inspect_agent", {"agent": str(helper.pk), "after": 1000})
    assert hidden not in json.dumps(research_agent.tool_observation(after))
    assert hidden not in json.dumps(research_agent.state(helper)["working_brief"])
    helper.refresh_from_db()
    assert helper.notes == hidden


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("read_before_sealing", [False, True])
def test_native_note_authorship_distinguishes_sealed_metadata_from_prior_source_reads(
    fake_llm, read_before_sealing
):
    dataset, _, lead, hidden = source_with_private_value("model-note-source")
    author = specialist(lead, "model-note-author")
    recipient = specialist(lead, "model-note-recipient")
    if read_before_sealing:
        invoke_native(author, "inspect_source", {"cell": str(dataset.source.pk), "limit": 1})
    seal_preparation_source(dataset, "seal-model-note-source")
    public = "Read the input contract before choosing a model"
    fake_llm.on(
        lambda request: bool(request.body.get("tools")),
        {"content": None, "tool_calls": [tool_call("remember", {"text": public})]},
    )
    leased = research_agent.lease(author.pk)
    assert leased is not None
    research_agent.think(leased, 1)
    assert research_agent.run_tools(leased)
    remembered = author.actions.get(tool="remember")
    assert remembered.state == "completed", remembered.result
    calls = [request for request in fake_llm.requests if request.body.get("tools")]
    assert len(calls) == 1
    assert hidden not in json.dumps(calls[0].body["messages"])
    delivered = invoke_native(recipient, "inspect_agent", {"agent": str(author.pk), "after": 1000})
    assert delivered.result["notes"] == public
    author.refresh_from_db()
    assert research_agent.state(author)["working_brief"]["working_notes"]["text"] == public


@pytest.mark.covers("privacy")
def test_queued_agent_messages_recheck_sources_before_first_and_cached_delivery():
    dataset, owner, lead, hidden = source_with_private_value("queued-message-source")
    author = specialist(lead, "message-author")
    recipient = specialist(lead, "fresh-message-recipient")
    public_author = specialist(lead, "public-message-author")
    invoke_native(author, "inspect_source", {"cell": str(dataset.source.pk), "limit": 1})
    sent = invoke_native(
        author, "message_agent", {"agent": str(recipient.pk), "message": f"Observed {hidden}"}
    )
    invoke_native(author, "message_agent", {"agent": str(lead.pk), "message": f"Observed {hidden}"})
    public = "Review the current input contract"
    invoke_native(public_author, "message_agent", {"agent": str(recipient.pk), "message": public})
    cached = invoke_native(lead, "inbox", {"operation": "read"})
    assert hidden in json.dumps(cached.result)
    lead.messages = [
        {"role": "system", "content": "Retained system"},
        {
            "role": "user",
            "content": json.dumps({"state_update": {"observations": {"inbox": cached.result}}}),
        },
    ]
    lead.save(update_fields=["messages"])
    author.messages = [
        {"role": "system", "content": "Retained system"},
        {"role": "user", "content": "Send the observed finding"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": sent.request_key,
                    "type": "function",
                    "function": {"name": "message_agent", "arguments": json.dumps(sent.arguments)},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": sent.request_key,
            "content": json.dumps(research_agent.tool_observation(sent)),
        },
    ]
    author.save(update_fields=["messages"])
    raw_event = deepcopy(owner.events.get(pk=sent.result["event"]).payload)
    raw_action = deepcopy(sent.result)
    raw_messages = deepcopy(author.messages)
    seal_preparation_source(dataset, "seal-queued-message-source")

    delivered = invoke_native(recipient, "inbox", {"operation": "read"})
    packet = research_agent.tool_observation(delivered)
    assert hidden not in json.dumps(packet)
    assert public in json.dumps(packet)
    followup = "The sealed inbox contains no actionable source detail"
    invoke_native(recipient, "remember", {"text": followup})
    remembered = invoke_native(
        public_author, "inspect_agent", {"agent": str(recipient.pk), "after": 1000}
    )
    assert remembered.result["notes"] == followup
    invoke_native(recipient, "message_agent", {"agent": str(public_author.pk), "message": followup})
    public_inbox = invoke_native(public_author, "inbox", {"operation": "read"})
    assert followup in json.dumps(research_agent.tool_observation(public_inbox))
    assert {message["event"] for message in delivered.result["messages"]} == {
        event.pk
        for event in owner.events.filter(kind="agent_message", payload__recipient=str(recipient.pk))
    }
    assert hidden not in json.dumps(research_agent.tool_observation(cached))
    assert hidden not in json.dumps(research_agent.messages(recipient, tools=[]))
    assert hidden not in json.dumps(research_agent.messages(lead, tools=[]))
    assert hidden not in json.dumps(research_agent.messages(author, tools=[]))
    history = invoke_native(recipient, "history", {"tool": "message_agent", "query": hidden})
    assert history.result["actions"] == []
    reopened = invoke_native(recipient, "inspect_action", {"action": str(sent.pk), "limit": 32000})
    assert hidden not in json.dumps(reopened.result)

    sent.refresh_from_db()
    author.refresh_from_db()
    assert owner.events.get(pk=sent.result["event"]).payload == raw_event
    assert sent.result == raw_action
    assert author.messages == raw_messages


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("outcome", ["unmet", "blocked"])
def test_uncited_helper_completion_keeps_its_authors_source_provenance(outcome):
    dataset, owner, lead, hidden = source_with_private_value("uncited-helper-publication")
    author = specialist(lead, "uncited-finding-author")
    public_author = specialist(lead, "public-finding-author")
    recipient = specialist(lead, "fresh-finding-recipient")
    invoke_native(author, "inspect_source", {"cell": str(dataset.source.pk), "limit": 1})
    finished = invoke_native(
        author, "finish", {"outcome": outcome, "summary": f"Observed {hidden}"}
    )
    public = "The declared deliverable remains unavailable"
    invoke_native(public_author, "finish", {"outcome": outcome, "summary": public})
    cached = invoke_native(lead, "inspect_action", {"action": str(finished.pk), "limit": 32000})
    assert hidden in cached.result["text"]
    author.refresh_from_db()
    stored = deepcopy(author.result)
    original_arguments = deepcopy(finished.arguments)
    author.messages = [
        {"role": "system", "content": "Retained system"},
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": finished.request_key,
                    "type": "function",
                    "function": {"name": "finish", "arguments": json.dumps(finished.arguments)},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": finished.request_key,
            "content": json.dumps(research_agent.tool_observation(finished)),
        },
    ]
    author.save(update_fields=["messages"])
    original_messages = deepcopy(author.messages)
    seal_preparation_source(dataset, "seal-uncited-helper-publication")

    observed = research_agent.evidence(lead)
    assert hidden not in json.dumps(observed)
    assert public in json.dumps(observed)
    delivered = invoke_native(recipient, "inspect_agent", {"agent": str(author.pk), "after": 1000})
    assert hidden not in json.dumps(research_agent.tool_observation(delivered))
    assert delivered.result["state"] == outcome
    for action in (finished, cached):
        reopened = invoke_native(lead, "inspect_action", {"action": str(action.pk), "limit": 32000})
        assert hidden not in json.dumps(reopened.result)
    assert (
        invoke_native(lead, "history", {"tool": "finish", "query": hidden}).result["actions"] == []
    )
    assert hidden not in json.dumps(research_agent.messages(author, tools=[]))
    author.refresh_from_db()
    finished.refresh_from_db()
    assert author.result == stored
    assert author.messages == original_messages
    assert finished.arguments == original_arguments


@pytest.mark.covers("privacy")
def test_delegated_instructions_are_projected_before_first_and_cached_delivery():
    dataset, owner, lead, hidden = source_with_private_value("delegated-source-publication")
    public = invoke_native(
        lead,
        "delegate",
        {
            "request_key": "public-instructions",
            "role": "data",
            "responsibility": "public-instructions",
            "task": "Inspect the declared interface",
            "deliverables": [
                {"name": "finding", "kind": "finding", "acceptance": "Describe the interface"}
            ],
        },
    )
    public_helper = owner.agents.get(pk=public.result["agent"])
    invoke_native(lead, "inspect_source", {"cell": str(dataset.source.pk), "limit": 1})
    delegated = invoke_native(
        lead,
        "delegate",
        {
            "request_key": "source-instructions",
            "role": "data",
            "responsibility": "source-instructions",
            "task": f"Investigate {hidden}",
            "deliverables": [
                {"name": "finding", "kind": "finding", "acceptance": f"Explain {hidden}"}
            ],
        },
    )
    helper = owner.agents.get(pk=delegated.result["agent"])
    cached_packet = research_agent.messages(helper, tools=[])
    assert hidden in json.dumps(cached_packet)
    helper.messages = cached_packet
    helper.save(update_fields=["messages"])
    raw_task, raw_order = helper.task, deepcopy(helper.work_order)
    raw_event = deepcopy(owner.events.get(kind="delegated", agent=helper).payload)
    cached = invoke_native(public_helper, "inspect_agent", {"agent": str(helper.pk), "after": 1000})
    assert hidden in json.dumps(cached.result)
    seal_preparation_source(dataset, "seal-delegated-source-publication")

    assert hidden not in json.dumps(research_agent.packet(helper))
    assert hidden not in json.dumps(research_agent.messages(helper, tools=[]))
    assert hidden not in json.dumps(research_agent.evidence(lead))
    assert "Inspect the declared interface" in json.dumps(research_agent.packet(public_helper))
    for action in (delegated, cached):
        reopened = invoke_native(
            public_helper, "inspect_action", {"action": str(action.pk), "limit": 32000}
        )
        assert hidden not in json.dumps(reopened.result)
    delivered = invoke_native(
        public_helper, "inspect_agent", {"agent": str(helper.pk), "after": 1000}
    )
    assert hidden not in json.dumps(research_agent.tool_observation(delivered))
    assert delivered.result["agent"] == str(helper.pk)
    assert (
        invoke_native(lead, "history", {"tool": "delegate", "query": hidden}).result["actions"]
        == []
    )
    context = invoke_native(
        public_helper,
        "explore_context",
        {
            "operation": "read",
            "reference": f"research_agent:{helper.pk}",
        },
    )
    assert hidden not in json.dumps(context.result)
    helper.refresh_from_db()
    delegated.refresh_from_db()
    assert helper.task == raw_task
    assert helper.work_order == raw_order
    assert helper.messages == cached_packet
    assert owner.events.get(kind="delegated", agent=helper).payload == raw_event
    assert hidden in json.dumps(delegated.arguments)


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("operation", ["write", "python"])
def test_explicitly_authored_artifact_keeps_unstaged_source_observations(
    research_source_sandbox, operation
):
    dataset, owner, lead, hidden = source_with_private_value("unstaged-authored-publication")
    public_author = specialist(lead, "public-report-author")
    recipient = specialist(lead, "fresh-artifact-recipient")
    public_recipient = specialist(lead, "fresh-public-artifact-recipient")
    public = "This report describes the declared public interface"
    invoke_native(
        public_author, "workspace", {"operation": "write", "path": "public.txt", "text": public}
    )
    public_artifact = invoke_native(
        public_author,
        "retain_artifact",
        {
            "path": "public.txt",
            "title": "Public report",
            "kind": "report",
        },
    )
    invoke_native(lead, "inspect_source", {"cell": str(dataset.source.pk), "limit": 1})
    written = invoke_native(
        lead,
        "workspace",
        {
            "operation": operation,
            **(
                {"path": "finding.txt", "text": hidden}
                if operation == "write"
                else {
                    "code": f"with open('finding.txt', 'w') as report:\n    report.write({hidden!r})\nprint({hidden!r})",
                }
            ),
        },
    )
    retained = invoke_native(
        lead,
        "retain_artifact",
        {
            "path": "finding.txt",
            "title": "Authored finding",
            "kind": "report",
            "metadata": {"source_cells": []},
        },
    )
    artifact = ResearchArtifact.objects.get(pk=retained.result["id"])
    assert research.artifact_bytes(artifact, limit=1000000) == hidden.encode()
    cached = invoke_native(lead, "inspect_action", {"action": str(artifact.pk), "limit": 32000})
    assert hidden in cached.result["text"]
    raw_metadata = deepcopy(artifact.metadata)
    raw_written = deepcopy(written.arguments)
    lead.messages = [
        {"role": "system", "content": "Retained system"},
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": written.request_key,
                    "type": "function",
                    "function": {"name": "workspace", "arguments": json.dumps(written.arguments)},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": written.request_key,
            "content": json.dumps(research_agent.tool_observation(written)),
        },
    ]
    lead.save(update_fields=["messages"])
    original_messages = deepcopy(lead.messages)
    seal_preparation_source(dataset, "seal-unstaged-authored-publication")

    with pytest.raises(InputValidationError):
        invoke_native(recipient, "fetch_artifact", {"artifact": str(artifact.pk)})
    assert not research_evidence.artifacts(owner).filter(pk=artifact.pk).exists()
    for action in (written, retained, cached):
        reopened = invoke_native(
            recipient, "inspect_action", {"action": str(action.pk), "limit": 32000}
        )
        assert hidden not in json.dumps(reopened.result)
    assert hidden not in json.dumps(research_agent.messages(lead, tools=[]))
    assert (
        invoke_native(recipient, "history", {"tool": "workspace", "query": hidden}).result[
            "actions"
        ]
        == []
    )
    with pytest.raises(InputValidationError):
        invoke_native(lead, "workspace", {"operation": "read", "path": "finding.txt"})
    public_fetch = invoke_native(
        public_recipient, "fetch_artifact", {"artifact": public_artifact.result["id"]}
    )
    readable = invoke_native(
        public_recipient, "workspace", {"operation": "read", "path": public_fetch.result["path"]}
    )
    assert readable.result["text"] == public
    artifact.refresh_from_db()
    written.refresh_from_db()
    assert artifact.metadata == raw_metadata
    assert research.artifact_bytes(artifact, limit=1000000) == hidden.encode()
    assert written.arguments == raw_written
    lead.refresh_from_db()
    assert lead.messages == original_messages


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("footprint", ["absent", None, {}], ids=["absent", "null", "object"])
def test_unprovenanced_native_artifact_fails_closed_without_tainting_native_reports(
    research_source_sandbox,
    footprint,
):
    dataset, owner, lead, hidden = source_with_private_value("historical-authored-publication")
    recipient = specialist(lead, "historical-artifact-recipient")
    invoke_native(lead, "inspect_source", {"cell": str(dataset.source.pk), "limit": 1})
    invoke_native(lead, "workspace", {"operation": "write", "path": "finding.txt", "text": hidden})
    retained = invoke_native(
        lead,
        "retain_artifact",
        {
            "path": "finding.txt",
            "title": "Historical finding",
            "kind": "report",
            "metadata": {"source_cells": [], "authored_source_cells": []},
        },
    )
    artifact = ResearchArtifact.objects.get(pk=retained.result["id"])
    # Historical native publications retained only staged-byte sources; request metadata is not proof.
    retained.result.pop("authored_source_cells", None)
    if footprint != "absent":
        retained.result["authored_source_cells"] = footprint
    retained.result["source_cells"] = []
    artifact.metadata = {**artifact.metadata, "source_cells": [], "authored_source_cells": []}
    artifact.save(update_fields=["metadata"])
    retained.result["metadata"] = deepcopy(artifact.metadata)
    retained.save(update_fields=["result"])
    cached = invoke_native(
        recipient, "inspect_action", {"action": str(artifact.pk), "limit": 32000}
    )
    assert hidden in cached.result["text"]
    original_metadata, original_result = deepcopy(artifact.metadata), deepcopy(retained.result)

    native_action = research.claim(lead, "public-native-report", "artifact", {})
    native = research.retain(
        native_action,
        Artifact(
            path="platform://research/public-record", title="Native public report", kind="report"
        ),
        b"Public native execution record",
    )
    research.complete(native_action, research.artifact_record(native), cost=0)
    seal_preparation_source(dataset, "seal-historical-authored-publication")

    with pytest.raises(InputValidationError):
        invoke_native(recipient, "fetch_artifact", {"artifact": str(artifact.pk)})
    assert not research_evidence.artifacts(owner).filter(pk=artifact.pk).exists()
    for reference in (retained.pk, cached.pk, artifact.pk):
        reopened = invoke_native(
            recipient, "inspect_action", {"action": str(reference), "limit": 32000}
        )
        assert hidden not in json.dumps(reopened.result)
    assert research.accessible_artifact(owner, native.pk).pk == native.pk
    assert research.artifact_bytes(native, limit=1000000) == b"Public native execution record"
    artifact.refresh_from_db()
    retained.refresh_from_db()
    assert artifact.metadata == original_metadata
    assert retained.result == original_result
    assert research.artifact_bytes(artifact, limit=1000000) == hidden.encode()


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("collection", ["agent", "native_poll", "provider_error"])
def test_delayed_workspace_authorship_survives_collection_and_failure(
    research_source_sandbox, collection
):
    provider = research_source_sandbox
    dataset, owner, lead, hidden = source_with_private_value("delayed-workspace-authorship")
    recipient = specialist(lead, "fresh-receipt-reader")
    public_author = specialist(lead, "public-workspace-author")
    public = "The declared public interface remains readable"
    invoke_native(lead, "inspect_source", {"cell": str(dataset.source.pk), "limit": 1})

    original = provider.cloud.sandbox_exec_handler
    responses, released, failures = {}, set(), set()

    def process(value):
        return SimpleNamespace(
            stdout=io.StringIO(json.dumps(value)),
            stderr=io.StringIO(),
            wait=lambda: 0,
        )

    def delayed_session(*arguments, sandbox, **kwargs):
        if (
            arguments[:3] == ("python", "-m", "agent_runtime.session")
            and len(arguments) > 6
            and arguments[5] == "request"
        ):
            payload = json.loads(base64.b64decode(arguments[7]))
            identifier = payload.get("execution")
            if payload["operation"] == "submit":
                # The vendor has accepted and executed the code; its status/result
                # can be held independently from the submission acknowledgement.
                result = original(*arguments, sandbox=sandbox, **kwargs)
                responses[identifier] = json.loads(result.stdout.read())
                if identifier in failures:
                    raise OSError("Provider accepted the operation but lost its response")
                return process({"state": "running", "execution": identifier})
            if payload["operation"] == "status":
                return process(
                    responses[identifier]
                    if identifier in released
                    else {"state": "running", "execution": identifier}
                )
        return original(*arguments, sandbox=sandbox, **kwargs)

    provider.cloud.sandbox_exec_handler = delayed_session
    private_action = research.claim(
        lead,
        "delayed-private-python",
        "workspace",
        {"operation": "python", "code": f"print({hidden!r})", "timeout": 1},
    )
    public_action = research.claim(
        public_author,
        "delayed-public-python",
        "workspace",
        {"operation": "python", "code": f"print({public!r})", "timeout": 1},
    )
    if collection == "provider_error":
        failures.add(str(private_action.pk))

    for agent, action in ((lead, private_action), (public_author, public_action)):
        research_agent.run_tool(agent, action)
        action.refresh_from_db()

    assert private_action.state == ("unknown" if collection == "provider_error" else "completed")
    assert public_action.result["state"] == "running"
    released.update(responses)
    for agent, action in ((lead, private_action), (public_author, public_action)):
        if collection == "provider_error" and action.pk == private_action.pk:
            continue
        if collection == "native_poll":
            experiment_execution.poll(action)
        else:
            research_agent.observe(agent)
        action.refresh_from_db()
        assert action.result["state"] == "completed"

    cached = invoke_native(
        recipient, "inspect_action", {"action": str(private_action.pk), "limit": 32000}
    )
    assert hidden in cached.result["text"]
    raw_arguments = deepcopy(private_action.arguments)
    raw_result = deepcopy(private_action.result)
    lead.messages = [
        {"role": "system", "content": "Retained system"},
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": private_action.request_key,
                    "type": "function",
                    "function": {
                        "name": "workspace",
                        "arguments": json.dumps(private_action.arguments),
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": private_action.request_key,
            "content": json.dumps(research_agent.tool_observation(private_action)),
        },
    ]
    lead.save(update_fields=["messages"])
    raw_messages = deepcopy(lead.messages)
    seal_preparation_source(dataset, "seal-delayed-workspace-authorship")

    for action in (private_action, cached):
        reopened = invoke_native(
            recipient, "inspect_action", {"action": str(action.pk), "limit": 32000}
        )
        assert hidden not in json.dumps(reopened.result)
    assert hidden not in json.dumps(research_agent.tool_content(cached))
    assert hidden not in json.dumps(research_agent.messages(lead, tools=[]))
    assert not invoke_native(recipient, "history", {"tool": "workspace", "query": hidden}).result[
        "actions"
    ]
    readable = invoke_native(
        recipient, "inspect_action", {"action": str(public_action.pk), "limit": 32000}
    )
    assert public in readable.result["text"]
    assert public in json.dumps(research_agent.tool_content(public_action))
    private_action.refresh_from_db()
    lead.refresh_from_db()
    assert private_action.arguments == raw_arguments
    assert private_action.result == raw_result
    assert lead.messages == raw_messages


def retain_source_tool_history(author, action):
    author.messages = [
        {"role": "system", "content": "Retained system"},
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": action.request_key,
                    "type": "function",
                    "function": {
                        "name": action.tool,
                        "arguments": json.dumps(action.arguments),
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": action.request_key,
            "content": json.dumps(research_agent.tool_observation(action)),
        },
    ]
    author.save(update_fields=["messages"])


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("proposed", ["workspace", "remember", "invalid_workspace"])
def test_delayed_model_authorship_survives_sealing_and_clean_workspace(
    fake_llm, research_source_sandbox, proposed
):
    dataset, owner, lead, hidden = source_with_private_value("delayed-model-authorship")
    author = specialist(lead, "delayed-model-author")
    recipient = specialist(lead, "delayed-model-reader")
    read = invoke_native(author, "inspect_source", {"cell": str(dataset.source.pk), "limit": 1})
    invoke_native(author, "workspace", {"operation": "write", "path": "prior.txt", "text": hidden})
    retain_source_tool_history(author, read)
    author.refresh_from_db()
    original_workspace = author.workspace["sandbox"]
    public = "Fresh public work completed"
    requests = []
    sent, release = Event(), Event()

    def response(request):
        requests.append(deepcopy(request.body))
        if len(requests) == 1:
            sent.set()
            assert release.wait(20), "The pending model response was not released"
            arguments = (
                {"text": hidden}
                if proposed == "remember"
                else {"operation": "python", "code": f"print({hidden!r})"}
            )
            if proposed == "invalid_workspace":
                arguments.update(timeout="not-an-integer", access="sealed_data")
            call = tool_call("remember" if proposed == "remember" else "workspace", arguments)
            call["id"] = "private-delayed-response"
            return {"content": f"Observed {hidden}", "tool_calls": [call]}
        call = tool_call("workspace", {"operation": "python", "code": f"print({public!r})"})
        call["id"] = "public-fresh-response"
        return {"content": "Running the public check", "tool_calls": [call]}

    fake_llm.on(lambda request: bool(request.body.get("tools")), response)
    leased = research_agent.lease(author.pk)
    assert leased is not None

    def think_private():
        close_old_connections()
        try:
            research_agent.think(leased, "private-delayed")
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(think_private)
        try:
            assert sent.wait(15), "The private model request did not reach the provider"
            assert hidden in json.dumps(requests[0]["messages"])
            seal_preparation_source(dataset, "seal-delayed-model-authorship")
            blocked = research.claim(
                author, "sealed-prior-read", "workspace", {"operation": "read", "path": "prior.txt"}
            )
            research_agent.run_tool(blocked.agent, blocked)
            blocked.refresh_from_db()
            assert blocked.state == "failed", blocked.result
            author.refresh_from_db()
            assert author.workspace.get("stopped_at")
            assert research_source_sandbox.cloud.sandboxes[original_workspace].poll() is not None
        finally:
            release.set()
        pending.result(timeout=20)
    leased.refresh_from_db()
    research_agent.run_tools(leased)
    private = author.actions.get(request_key="private-delayed-response")
    if proposed != "remember":
        assert private.state == "failed", private.result
    else:
        delivered = invoke_native(
            recipient, "inspect_agent", {"agent": str(author.pk), "after": 1000}
        )
        assert hidden not in json.dumps(delivered.result)
    inspected = invoke_native(recipient, "inspect_action", {"action": str(private.pk)})
    assert hidden not in json.dumps(inspected.result)
    assert hidden not in json.dumps(research_agent.messages(leased, tools=[]))

    research_agent.think(leased, "public-fresh")
    assert len(requests) == 2
    assert hidden not in json.dumps(requests[-1])
    assert research_agent.run_tools(leased)
    public_action = author.actions.get(request_key="public-fresh-response")
    assert public_action.result["output"].strip() == public, public_action.result
    author.refresh_from_db()
    assert author.workspace["sandbox"] != original_workspace
    observed = invoke_native(recipient, "inspect_action", {"action": str(public_action.pk)})
    assert public in observed.result["text"]
    assert len(requests) == 2
    original_model = author.actions.get(request_key="model:private-delayed")
    assert hidden in original_model.result["text"]
    assert hidden in json.dumps(private.arguments)


@pytest.mark.covers("privacy")
@pytest.mark.parametrize(
    "envelope,private_tool",
    [
        ("reasoning_details", None),
        ("reasoning_details", "remember"),
        ("reasoning_details", "manage_agent"),
        ("_responses_output", None),
        ("_responses_output", "remember"),
    ],
)
def test_model_replay_redacts_private_assistant_text_and_provider_envelopes(
    fake_llm, private_tool, envelope
):
    dataset, owner, lead, hidden = source_with_private_value("assistant-envelope-authorship")
    author = (
        lead if private_tool == "manage_agent" else specialist(lead, "assistant-envelope-author")
    )
    recipient = specialist(lead, "assistant-envelope-reader")
    child = (
        specialist(author, "assistant-envelope-child") if private_tool == "manage_agent" else None
    )
    read = invoke_native(author, "inspect_source", {"cell": str(dataset.source.pk), "limit": 1})
    retain_source_tool_history(author, read)
    public = "The input contract remains available"
    requests = []

    def response(request):
        requests.append(deepcopy(request.body))
        if len(requests) == 1:
            assert hidden in json.dumps(request.body)
            result = {"content": f"The observed value was {hidden}"}
            if private_tool:
                arguments = (
                    {"agent": str(child.pk), "operation": "resume", "reason": hidden}
                    if child is not None
                    else {"text": hidden}
                )
                call = tool_call(private_tool, arguments)
                call["id"] = "private-envelope-call"
                result["tool_calls"] = [call]
            result[envelope] = (
                [{"type": "reasoning.text", "text": hidden}]
                if envelope == "reasoning_details"
                else [
                    {
                        "type": "message",
                        "id": "private-message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": hidden}],
                    },
                    {"type": "reasoning", "id": "private-reasoning", "encrypted_content": hidden},
                ]
            )
            return result
        call = tool_call("remember", {"text": public})
        call["id"] = "public-envelope-call"
        return {"content": public, "tool_calls": [call]}

    fake_llm.on(lambda request: bool(request.body.get("tools")), response)
    leased = research_agent.lease(author.pk)
    assert leased is not None
    research_agent.think(leased, "private-envelope")
    if private_tool:
        assert research_agent.run_tools(leased)
    model = author.actions.get(request_key="model:private-envelope")
    stored = deepcopy(model.usage["assistant_message"])
    assert envelope in stored, stored
    assert hidden in json.dumps(stored[envelope])
    seal_preparation_source(dataset, "seal-assistant-envelope")

    research_agent.think(leased, "public-envelope")
    assert len(requests) == 2
    assert hidden not in json.dumps(requests[-1])
    assert research_agent.run_tools(leased)
    assert len(requests) == 2
    delivered = invoke_native(recipient, "inspect_agent", {"agent": str(author.pk), "after": 1000})
    assert delivered.result["notes"] == public
    inspected = invoke_native(recipient, "inspect_action", {"action": str(model.pk)})
    assert hidden not in json.dumps(inspected.result)
    model.refresh_from_db()
    assert model.usage["assistant_message"] == stored


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("collector", ["agent", "native_poll"])
def test_admitted_python_retains_later_inputs_from_its_original_workspace(
    research_source_sandbox, collector
):
    provider = research_source_sandbox
    dataset, owner, lead, _ = source_with_private_value("late-workspace-input")
    recipient = specialist(lead, "late-workspace-input-reader")
    public = "The earlier completed result is public"
    public_action = invoke_native(
        lead, "workspace", {"operation": "python", "code": f"print({public!r})"}
    )
    original = provider.cloud.sandbox_exec_handler
    pending, completed = {}, {}
    release = False

    def process(value):
        return SimpleNamespace(
            stdout=io.StringIO(json.dumps(value)), stderr=io.StringIO(), wait=lambda: 0
        )

    def delayed_session(*arguments, sandbox, **kwargs):
        if (
            arguments[:3] == ("python", "-m", "agent_runtime.session")
            and len(arguments) > 6
            and arguments[5] == "request"
        ):
            payload = json.loads(base64.b64decode(arguments[7]))
            identifier = payload.get("execution")
            if payload["operation"] == "submit":
                # Execution is admitted but its interpreter thread has not started;
                # its Python timeout begins at execution, independently of delivery.
                pending[identifier] = (arguments, sandbox, kwargs)
                return process({"state": "accepted", "execution": identifier})
            if payload["operation"] == "status":
                if release and identifier not in completed:
                    saved, original_sandbox, options = pending[identifier]
                    returned = original(*saved, sandbox=original_sandbox, **options)
                    completed[identifier] = json.loads(returned.stdout.read())
                return process(
                    completed.get(identifier, {"state": "accepted", "execution": identifier})
                )
        return original(*arguments, sandbox=sandbox, **kwargs)

    provider.cloud.sandbox_exec_handler = delayed_session
    path = f"/workspace/inputs/originals/{dataset.source.pk}/source.txt"
    private_action = research.claim(
        lead,
        "consume-later-staged-input",
        "workspace",
        {
            "operation": "python",
            "code": f"with open({path!r}) as source:\n    print(source.read())",
            "timeout": 1,
        },
    )
    research_agent.run_tool(lead, private_action)
    private_action.refresh_from_db()
    assert private_action.result["state"] == "accepted"
    lead.refresh_from_db()
    original_workspace = lead.workspace["sandbox"]

    assert stage_private_source(lead, dataset, "original") == path
    hidden = "original-withheld-source-917223"
    release = True
    if collector == "agent":
        research_agent.observe(lead)
    else:
        experiment_execution.poll(private_action)
    private_action.refresh_from_db()
    assert private_action.result["state"] == "completed"
    assert hidden in private_action.result["output"]
    cached = invoke_native(recipient, "inspect_action", {"action": str(private_action.pk)})
    assert hidden in cached.result["text"]
    seal_preparation_source(dataset, "seal-later-staged-input")

    for retained in (private_action, cached):
        reopened = invoke_native(recipient, "inspect_action", {"action": str(retained.pk)})
        assert hidden not in json.dumps(reopened.result)
    earlier = invoke_native(recipient, "inspect_action", {"action": str(public_action.pk)})
    assert public in earlier.result["text"]
    with pytest.raises(InputValidationError):
        invoke_native(lead, "workspace", {"operation": "read", "path": path})
    # Normal synchronous provider behavior resumes for the clean replacement.
    provider.cloud.sandbox_exec_handler = original
    fresh = invoke_native(
        lead, "workspace", {"operation": "python", "code": "print('Fresh public workspace')"}
    )
    assert fresh.result["output"].strip() == "Fresh public workspace"
    lead.refresh_from_db()
    assert lead.workspace["sandbox"] != original_workspace
    reopened = invoke_native(recipient, "inspect_action", {"action": str(private_action.pk)})
    assert hidden not in json.dumps(reopened.result)
    earlier = invoke_native(recipient, "inspect_action", {"action": str(public_action.pk)})
    assert public in earlier.result["text"]


@pytest.mark.covers("privacy")
def test_long_native_history_cannot_drop_an_unresolved_authored_source():
    user = make_user()
    project = make_project(member=user)
    earlier = Dataset.objects.create(project=project, name="Earlier sealed source")
    later = Dataset.objects.create(project=project, name="Later readable source")
    hidden = "late-history-source-value-82714"
    land.land_rows(earlier, PASSENGERS, user=user)
    land.land_rows(later, [{**row, "Sex": hidden} for row in PASSENGERS], user=user)
    earlier.refresh_from_db()
    later.refresh_from_db()
    owner = research.create(
        project,
        user=user,
        request_key="long-native-history",
        objective="Review the admitted input semantics",
        task={"deliverable": "Source audit"},
        context_roots=[f"cell:{earlier.source.pk}", f"cell:{later.source.pk}"],
        budget={},
    )
    author = owner.agents.get(parent__isnull=True)
    recipient = specialist(author, "long-history-recipient")
    seal_preparation_source(earlier, "seal-before-long-history")

    # The later source read falls beyond the bounded retained-history scan.
    for index in range(201):
        invoke_native(author, "inbox", {"operation": "read"}, key=f"public-inbox-{index}")
    observed = invoke_native(author, "inspect_source", {"cell": str(later.source.pk), "limit": 1})
    assert hidden in json.dumps(observed.result)
    remembered = invoke_native(author, "remember", {"text": f"Observed value: {hidden}"})
    assert remembered.state == "completed"
    seal_preparation_source(later, "seal-late-history-source")

    delivered = invoke_native(recipient, "inspect_agent", {"agent": str(author.pk), "after": 1000})
    assert hidden not in json.dumps(research_agent.tool_observation(delivered))
    author.refresh_from_db()
    assert hidden not in json.dumps(research_agent.state(author)["working_brief"])
    assert hidden in author.notes


@pytest.mark.covers("privacy")
def test_completed_workspace_history_does_not_block_new_input_or_execution(
    research_source_sandbox,
):
    dataset, user = passengers()
    owner = research.create(
        dataset.project,
        user=user,
        request_key="completed-workspace-history",
        objective="Inspect the public source contract",
        task={"deliverable": "Source audit"},
        context_roots=[f"cell:{dataset.source.pk}"],
        budget={},
    )
    lead = owner.agents.get(parent__isnull=True)
    initial = invoke_native(
        lead, "workspace", {"operation": "python", "code": "print('Public workspace ready')"}
    )
    assert initial.result["exit_code"] == 0
    lead.refresh_from_db()
    workspace = deepcopy(lead.workspace)
    completed = ResearchAction.objects.bulk_create(
        [
            ResearchAction(
                agent=lead,
                request_key=f"earlier-completed-python-{index}",
                fingerprint=initial.fingerprint,
                tool=initial.tool,
                arguments=initial.arguments,
                state="completed",
                result=initial.result,
                started_at=initial.started_at,
                completed_at=initial.completed_at,
                cost_usd=0,
            )
            for index in range(201)
        ]
    )
    ResearchEvent.objects.bulk_create(
        [
            ResearchEvent(
                assignment=owner,
                agent=lead,
                kind=kind,
                payload={
                    "action": str(action.pk),
                    "model": None,
                    "source_cells": [],
                    **(
                        {"sandbox": workspace["sandbox"], "lease": workspace["lease"]}
                        if kind == "workspace_inputs"
                        else {}
                    ),
                },
            )
            for action in completed
            for kind in ("authoring_sources", "workspace_inputs")
        ]
    )

    staged = invoke_native(lead, "inspect_source", {"cell": str(dataset.source.pk), "export": True})
    result = invoke_native(
        lead,
        "workspace",
        {
            "operation": "python",
            "code": (
                f"with open({staged.result['path']!r}) as source:\n"
                "    print(bool(source.read()))\n"
                "print('Public execution after retained history')"
            ),
        },
    )
    assert result.result["exit_code"] == 0
    assert result.result["output"].splitlines() == [
        "True",
        "Public execution after retained history",
    ]
    lead.refresh_from_db()
    assert lead.workspace["sandbox"] == workspace["sandbox"]
    assert lead.workspace["lease"] == workspace["lease"]


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("result_hint", ["missing", "empty"])
def test_historical_workspace_literals_require_complete_source_provenance(
    research_source_sandbox, result_hint
):
    dataset, owner, author, hidden = source_with_private_value("historical-workspace-literal")
    recipient = specialist(author, "historical-workspace-reader")
    public_author = specialist(author, "proven-public-workspace-author")
    public = "The public interface remains readable"
    public_action = invoke_native(
        public_author, "workspace", {"operation": "python", "code": f"print({public!r})"}
    )
    invoke_native(author, "inspect_source", {"cell": str(dataset.source.pk), "limit": 1})
    private_action = invoke_native(
        author, "workspace", {"operation": "python", "code": f"print({hidden!r})"}
    )
    assert hidden in private_action.result["output"]

    # Before immutable receipts, bounded reads did not enter staged-input hints;
    # delayed collectors replaced the result and removed even those hints.
    owner.events.filter(
        kind__in=["authoring_sources", "workspace_inputs"],
        payload__action=str(private_action.pk),
    ).delete()
    private_action.result.pop("source_cells", None)
    if result_hint == "empty":
        private_action.result["source_cells"] = []
    private_action.save(update_fields=["result"])
    raw_arguments, raw_result = deepcopy(private_action.arguments), deepcopy(private_action.result)
    cached = invoke_native(
        recipient, "inspect_action", {"action": str(private_action.pk), "limit": 32000}
    )
    assert hidden in cached.result["text"]
    seal_preparation_source(dataset, "seal-historical-workspace-literal")

    for action in (private_action, cached):
        reopened = invoke_native(
            recipient, "inspect_action", {"action": str(action.pk), "limit": 32000}
        )
        assert hidden not in json.dumps(reopened.result)
        assert hidden not in json.dumps(research_agent.tool_content(action))
    history = invoke_native(recipient, "history", {"tool": "workspace", "query": hidden})
    assert history.result["actions"] == []
    readable = invoke_native(
        recipient, "inspect_action", {"action": str(public_action.pk), "limit": 32000}
    )
    assert public in readable.result["text"]
    assert public in json.dumps(research_agent.tool_content(public_action))
    private_action.refresh_from_db()
    assert private_action.arguments == raw_arguments
    assert private_action.result == raw_result


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("path", ["", "/notes", "/notes/missing"])
@pytest.mark.parametrize("historical", [False, True])
def test_context_note_pages_keep_their_version_when_source_access_changes(path, historical):
    dataset, owner, lead, hidden = source_with_private_value("graph-note-source")
    author = specialist(lead, "graph-note-author")
    reader = specialist(lead, "graph-note-reader")
    public_author = specialist(lead, "graph-public-author")
    public = "Inspect the declared interface"
    invoke_native(public_author, "remember", {"text": public})
    invoke_native(author, "inspect_source", {"cell": str(dataset.source.pk), "limit": 1})
    invoke_native(author, "remember", {"text": f"Observed value: {hidden}"})
    arguments = {
        "operation": "read",
        "reference": f"research_agent:{author.pk}",
        "path": path,
    }
    cached = invoke_native(reader, "explore_context", arguments)
    assert hidden in cached.result["content"]
    if historical:
        cached.result.pop("note_read", None)
        cached.save(update_fields=["result"])
    retained_result = deepcopy(cached.result)
    retain_source_tool_history(reader, cached)
    retained_messages = deepcopy(reader.messages)
    seal_preparation_source(dataset, "seal-graph-note-source")

    fresh = specialist(lead, "fresh-graph-note-reader")
    delivered = invoke_native(fresh, "explore_context", arguments)
    assert hidden not in json.dumps(delivered.result)
    assert hidden not in json.dumps(research_agent.tool_observation(delivered))
    assert hidden not in json.dumps(research_agent.tool_observation(cached))
    assert hidden not in json.dumps(research_agent.messages(reader, tools=[]))
    reopened = invoke_native(fresh, "inspect_action", {"action": str(cached.pk), "limit": 32000})
    assert hidden not in json.dumps(reopened.result)
    history = invoke_native(fresh, "history", {"tool": "explore_context", "query": hidden})
    assert history.result["actions"] == []

    control = invoke_native(
        fresh,
        "explore_context",
        {
            "operation": "read",
            "reference": f"research_agent:{public_author.pk}",
            "path": "/notes",
        },
    )
    assert json.loads(control.result["content"]) == public
    assert public in json.dumps(research_agent.tool_observation(control))
    state = invoke_native(
        fresh,
        "explore_context",
        {
            "operation": "read",
            "reference": f"research_agent:{author.pk}",
            "path": "/state",
        },
    )
    author.refresh_from_db()
    assert json.loads(state.result["content"]) == author.state
    assert state.result == research_evidence.action_result(owner, state)
    assert hidden in author.notes

    # A later clean version cannot supply provenance for an earlier cached page.
    replacement = "Use only the declared schema"
    invoke_native(author, "remember", {"text": replacement})
    current = invoke_native(
        fresh,
        "explore_context",
        {
            "operation": "read",
            "reference": f"research_agent:{author.pk}",
            "path": "/notes",
        },
    )
    assert json.loads(current.result["content"]) == replacement
    assert replacement in json.dumps(research_agent.tool_observation(current))
    assert hidden not in json.dumps(research_agent.tool_observation(cached))
    assert hidden not in json.dumps(research_agent.messages(reader, tools=[]))
    reopened = invoke_native(fresh, "inspect_action", {"action": str(cached.pk), "limit": 32000})
    assert hidden not in json.dumps(reopened.result)
    assert (
        invoke_native(fresh, "history", {"tool": "explore_context", "query": hidden}).result[
            "actions"
        ]
        == []
    )
    author.refresh_from_db()
    reader.refresh_from_db()
    cached.refresh_from_db()
    assert author.notes == replacement
    assert reader.messages == retained_messages
    assert cached.result == retained_result


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("historical", [False, True])
def test_partial_context_note_receipts_cannot_borrow_replacement_provenance(historical):
    dataset, owner, lead, hidden = source_with_private_value("partial-graph-note-source")
    author = specialist(lead, "partial-note-author")
    reader = specialist(lead, "partial-note-reader")
    invoke_native(author, "inspect_source", {"cell": str(dataset.source.pk), "limit": 1})
    private_note = (hidden + " ") * 40
    invoke_native(author, "remember", {"text": private_note})
    first = invoke_native(
        reader,
        "explore_context",
        {
            "operation": "read",
            "reference": f"research_agent:{author.pk}",
            "path": "/notes",
            "length": 100,
        },
    )
    second = invoke_native(reader, "explore_context", first.result["continuation"])
    assert first.result["offset"] == 0
    assert second.result["offset"] == first.result["next_offset"]
    assert hidden in first.result["content"] and hidden in second.result["content"]
    for action in (first, second):
        if historical:
            action.result.pop("note_read", None)
            action.save(update_fields=["result"])
    retained = [deepcopy(action.result) for action in (first, second)]
    old_continuation = deepcopy(second.result["continuation"])
    seal_preparation_source(dataset, "seal-partial-graph-note-source")

    replacement = "Inspect readable development evidence"
    invoke_native(author, "remember", {"text": replacement})
    fresh = specialist(lead, "fresh-partial-note-reader")
    restarted = invoke_native(fresh, "explore_context", old_continuation)
    assert restarted.result["restarted"]
    assert restarted.result["offset"] == 0
    assert json.loads(restarted.result["content"]) == replacement
    assert replacement in json.dumps(research_agent.tool_observation(restarted))
    for action, original in zip((first, second), retained, strict=True):
        assert hidden not in json.dumps(research_agent.tool_observation(action))
        reopened = invoke_native(
            fresh, "inspect_action", {"action": str(action.pk), "limit": 32000}
        )
        assert hidden not in json.dumps(reopened.result)
        action.refresh_from_db()
        assert action.result == original
    assert (
        invoke_native(fresh, "history", {"tool": "explore_context", "query": hidden}).result[
            "actions"
        ]
        == []
    )


@pytest.mark.covers("privacy")
def test_historical_context_state_page_does_not_inherit_private_notes():
    dataset, owner, lead, hidden = source_with_private_value("safe-graph-state-source")
    author = specialist(lead, "safe-state-author")
    reader = specialist(lead, "safe-state-reader")
    invoke_native(author, "inspect_source", {"cell": str(dataset.source.pk), "limit": 1})
    invoke_native(author, "remember", {"text": hidden})
    state = invoke_native(
        reader,
        "explore_context",
        {
            "operation": "read",
            "reference": f"research_agent:{author.pk}",
            "path": "/state",
        },
    )
    state.result.pop("note_read", None)
    state.result.pop("delegation_read", None)
    state.save(update_fields=["result"])
    original = deepcopy(state.result)
    seal_preparation_source(dataset, "seal-safe-graph-state-source")

    assert research_evidence.action_result(owner, state) == original
    assert research_agent.tool_observation(state)["data"]["content"] == original["content"]
    author.refresh_from_db()
    assert author.notes == hidden


@pytest.mark.covers("privacy")
@pytest.mark.parametrize(
    ("path", "length"),
    [("", 6000), ("/task", 100), ("/work_order/deliverables/0/acceptance", 100), ("/state", 4000)],
)
@pytest.mark.parametrize("historical", [False, True])
def test_context_delegation_pages_bind_authored_fields_and_identity_labels(
    path, length, historical
):
    dataset, owner, lead, hidden = source_with_private_value("graph-delegation-source")
    reader = specialist(lead, "graph-delegation-reader")
    controls = [
        invoke_native(
            reader,
            "explore_context",
            {"operation": "read", "reference": f"research_agent:{subject.pk}", "path": safe_path},
        )
        for subject, safe_path in ((reader, "/task"), (reader, "/state"), (lead, "/task"))
    ]
    invoke_native(lead, "inspect_source", {"cell": str(dataset.source.pk), "limit": 1})
    delegated = invoke_native(
        lead,
        "delegate",
        {
            "request_key": "graph-private-delegation",
            "role": "data",
            "responsibility": "graph-private-delegation",
            "task": f"Investigate {(hidden + ' ') * 12}",
            "deliverables": [
                {
                    "name": "finding",
                    "kind": "finding",
                    "acceptance": f"Explain {(hidden + ' ') * 12}",
                }
            ],
        },
    )
    helper = owner.agents.get(pk=delegated.result["agent"])
    assert helper.notes == ""
    arguments = {
        "operation": "read",
        "reference": f"research_agent:{helper.pk}",
        "path": path,
        "length": length,
    }
    first = invoke_native(reader, "explore_context", arguments)
    cached = [first]
    if first.result["continuation"] is not None:
        cached.append(invoke_native(reader, "explore_context", first.result["continuation"]))
    for action in cached:
        assert hidden in json.dumps(action.result)
        if historical:
            action.result.pop("note_read", None)
            action.result.pop("delegation_read", None)
            action.save(update_fields=["result"])
    retained = [deepcopy(action.result) for action in cached]
    retain_source_tool_history(reader, first)
    raw_messages = deepcopy(reader.messages)
    seal_preparation_source(dataset, "seal-graph-delegation-source")

    fresh = specialist(lead, "fresh-graph-delegation-reader")
    delivered = invoke_native(fresh, "explore_context", arguments)
    assert hidden not in json.dumps(delivered.result)
    assert hidden not in json.dumps(research_agent.tool_observation(delivered))
    for control in controls:
        assert research_evidence.action_result(owner, control) == control.result
    for action in cached:
        assert hidden not in json.dumps(research_agent.tool_observation(action))
        reopened = invoke_native(
            fresh, "inspect_action", {"action": str(action.pk), "limit": 32000}
        )
        assert hidden not in json.dumps(reopened.result)
    assert hidden not in json.dumps(research_agent.messages(reader, tools=[]))
    assert not invoke_native(fresh, "history", {"tool": "explore_context", "query": hidden}).result[
        "actions"
    ]

    # Historical pages remain bound to their event when the live record changes.
    helper.task = "Inspect the declared interface"
    helper.work_order = {}
    helper.save(update_fields=["task", "work_order"])
    for action, original in zip(cached, retained, strict=True):
        assert hidden not in json.dumps(research_agent.tool_observation(action))
        action.refresh_from_db()
        assert action.result == original
    for safe_path in ("/task", "/state"):
        control = invoke_native(
            fresh,
            "explore_context",
            {"operation": "read", "reference": f"research_agent:{reader.pk}", "path": safe_path},
        )
        assert control.result == research_evidence.action_result(owner, control)
        assert control.result["content"]
    reader.refresh_from_db()
    assert reader.messages == raw_messages


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("path", ["", "/state"])
def test_context_metadata_pages_remain_readable_after_final_selection(path):
    dataset, owner, lead, hidden = source_with_private_value("graph-final-metadata-source")
    author = specialist(lead, "graph-final-metadata-author")
    reader = specialist(lead, "graph-final-metadata-reader")
    invoke_native(author, "inspect_source", {"cell": str(dataset.source.pk), "limit": 1})
    invoke_native(author, "remember", {"text": hidden})
    seal_preparation_source(dataset, "seal-graph-final-metadata-source")
    owner.result = {**owner.result, "selection_locked": "2026-11-27T00:00:00Z"}
    owner.save(update_fields=["result"])

    page = invoke_native(
        reader,
        "explore_context",
        {"operation": "read", "reference": f"research_agent:{author.pk}", "path": path},
    )
    author.refresh_from_db()
    content = json.loads(page.result["content"])
    assert (content["state"] if path == "" else content) == author.state
    assert hidden not in json.dumps(page.result)
    assert page.result == research_evidence.action_result(owner, page)
    assert research_agent.tool_observation(page)["data"]["content"] == page.result["content"]
    assert author.notes == hidden


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("operation", ["search", "traverse"])
def test_cached_context_identities_project_private_delegation_labels(operation):
    dataset, owner, lead, hidden = source_with_private_value("graph-identity-source")
    reader = specialist(lead, "graph-identity-reader")
    public = reader.task
    invoke_native(lead, "inspect_source", {"cell": str(dataset.source.pk), "limit": 1})
    delegated = invoke_native(
        lead,
        "delegate",
        {
            "request_key": "graph-identity-private-helper",
            "role": "data",
            "responsibility": "graph-identity-private-helper",
            "task": f"Investigate {hidden}",
            "deliverables": [
                {"name": "finding", "kind": "finding", "acceptance": "Describe the interface"}
            ],
        },
    )
    helper = owner.agents.get(pk=delegated.result["agent"])
    arguments = {
        "operation": operation,
        "kind": "research_agent",
        **(
            {"reference": f"research_agent:{lead.pk}", "direction": "incoming"}
            if operation == "traverse"
            else {}
        ),
    }
    cached = invoke_native(reader, "explore_context", arguments)
    assert hidden in json.dumps(cached.result)
    assert public in json.dumps(cached.result)
    retained = deepcopy(cached.result)
    retain_source_tool_history(reader, cached)
    raw_messages = deepcopy(reader.messages)
    seal_preparation_source(dataset, "seal-graph-identity-source")

    for result in (
        research_agent.tool_observation(cached),
        research_evidence.visible(owner, {"context": {"nodes": retained["nodes"]}}),
        research_agent.messages(reader, tools=[]),
    ):
        assert hidden not in json.dumps(result)
        assert public in json.dumps(result)
    fresh = specialist(lead, "fresh-graph-identity-reader")
    reopened = invoke_native(fresh, "inspect_action", {"action": str(cached.pk), "limit": 32000})
    assert hidden not in json.dumps(reopened.result)
    assert public in json.dumps(reopened.result)
    delivered = invoke_native(fresh, "explore_context", arguments)
    assert hidden not in json.dumps(delivered.result)
    assert public in json.dumps(delivered.result)
    assert not invoke_native(fresh, "history", {"tool": "explore_context", "query": hidden}).result[
        "actions"
    ]

    helper.task = "Read the public interface"
    helper.save(update_fields=["task"])
    projected = research_agent.tool_observation(cached)
    assert hidden not in json.dumps(projected)
    assert public in json.dumps(projected)
    cached.refresh_from_db()
    reader.refresh_from_db()
    assert cached.result == retained
    assert reader.messages == raw_messages


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("path", ["", "/notes", "/notes/missing"])
def test_shared_context_notes_apply_the_readers_source_selector(fake_llm, path):
    private, author_work, author, hidden = source_with_private_value("selector-private")
    public = Dataset.objects.create(project=private.project, name="Selector public input")
    land.land_rows(public, PASSENGERS, user=author_work.created_by)
    public.refresh_from_db()
    reader_work = preparation_research(public, author_work.created_by, key="selector-reader")
    reader = reader_work.agents.get(parent__isnull=True)
    public_note = "Compare the admitted input columns"
    invoke_native(reader, "inspect_source", {"cell": str(public.source.pk), "limit": 1})
    invoke_native(reader, "remember", {"text": public_note})
    invoke_native(author, "inspect_source", {"cell": str(private.source.pk), "limit": 1})
    remembered = invoke_native(author, "remember", {"text": hidden})
    author.refresh_from_db()
    original_note = author.notes
    original_arguments = deepcopy(remembered.arguments)

    denied = research.claim(
        reader,
        "selector-source-denial",
        "inspect_source",
        {"cell": str(private.source.pk), "limit": 1},
    )
    with pytest.raises(InputValidationError):
        research_tools.invoke(denied)
    research.complete(denied, {"error": "source_not_permitted"}, state="denied", cost=0)
    query = {"operation": "read", "reference": f"research_agent:{author.pk}", "path": path}
    cached = invoke_native(author, "explore_context", query)
    assert hidden in cached.result["content"]
    original_result = deepcopy(cached.result)
    # An exact retained page is reprojected for its current consumer, without replacing
    # its provenance with the author's current notes.
    assert hidden not in json.dumps(research_evidence.action_result(reader_work, cached))
    fresh = invoke_native(reader, "explore_context", query)
    assert hidden not in json.dumps(fresh.result)
    retain_source_tool_history(reader, fresh)
    retained_messages = deepcopy(reader.messages)
    state = invoke_native(
        reader,
        "explore_context",
        {"operation": "read", "reference": f"research_agent:{author.pk}", "path": "/state"},
    )
    assert json.loads(state.result["content"]) == author.state
    control = invoke_native(
        reader,
        "explore_context",
        {"operation": "read", "reference": f"research_agent:{reader.pk}", "path": "/notes"},
    )
    assert json.loads(control.result["content"]) == public_note
    reader.refresh_from_db()
    assert research_agent.state(reader)["working_brief"]["working_notes"]["text"] == public_note
    assert hidden not in json.dumps(research_agent.messages(reader, tools=[]))

    reader.refresh_from_db()
    assert reader.messages == retained_messages
    fake_llm.on(
        lambda request: bool(request.body.get("tools")),
        {"content": None, "tool_calls": [tool_call("remember", {"text": public_note})]},
    )
    leased = research_agent.lease(reader.pk)
    assert leased is not None
    research_agent.think(leased, 1)
    requests = [request for request in fake_llm.requests if request.body.get("tools")]
    assert len(requests) == 1
    assert hidden not in json.dumps(requests[0].body["messages"])
    assert public_note in json.dumps(requests[0].body["messages"])

    author.refresh_from_db()
    remembered.refresh_from_db()
    cached.refresh_from_db()
    assert author.notes == original_note
    assert remembered.arguments == original_arguments
    assert cached.result == original_result


@pytest.mark.covers("privacy")
def test_shared_delegation_context_applies_the_readers_source_selector():
    private, author_work, author, hidden = source_with_private_value("selector-delegation-private")
    public = Dataset.objects.create(project=private.project, name="Delegation public input")
    land.land_rows(public, PASSENGERS, user=author_work.created_by)
    public.refresh_from_db()
    reader_work = preparation_research(
        public, author_work.created_by, key="selector-delegation-reader"
    )
    reader = reader_work.agents.get(parent__isnull=True)
    invoke_native(author, "inspect_source", {"cell": str(private.source.pk), "limit": 1})
    delegated = invoke_native(
        author,
        "delegate",
        {
            "request_key": "selector-private-delegation",
            "role": "data",
            "responsibility": "inspect-input",
            "task": hidden,
            "deliverables": [
                {"name": "audit", "kind": "report", "acceptance": "Cite the inspected input"}
            ],
        },
    )
    helper = author_work.agents.get(pk=delegated.result["agent"])
    query = {"operation": "read", "reference": f"research_agent:{helper.pk}", "path": "/task"}
    cached = invoke_native(author, "explore_context", query)
    assert hidden in cached.result["content"]
    original_result = deepcopy(cached.result)
    assert hidden not in json.dumps(research_evidence.action_result(reader_work, cached))
    delivered = invoke_native(reader, "explore_context", query)
    assert hidden not in json.dumps(delivered.result)
    searched = invoke_native(
        reader,
        "explore_context",
        {"operation": "search", "kind": "research_agent", "query": str(helper.pk)},
    )
    assert any(
        node["reference"] == f"research_agent:{helper.pk}" for node in searched.result["nodes"]
    )
    assert hidden not in json.dumps(searched.result)
    cached.refresh_from_db()
    assert cached.result == original_result


@pytest.mark.covers("privacy")
def test_exact_artifact_grant_does_not_grant_separate_notes_or_source_cells(
    research_source_sandbox,
):
    private, author_work, author, hidden = source_with_private_value("selector-artifact-private")
    public = Dataset.objects.create(project=private.project, name="Artifact public input")
    land.land_rows(public, PASSENGERS, user=author_work.created_by)
    public.refresh_from_db()
    invoke_native(author, "inspect_source", {"cell": str(private.source.pk), "limit": 1})
    invoke_native(author, "remember", {"text": hidden})
    invoke_native(
        author, "workspace", {"operation": "write", "path": "finding.txt", "text": hidden}
    )
    published = invoke_native(
        author,
        "retain_artifact",
        {"path": "finding.txt", "title": hidden, "kind": "report"},
    )
    artifact = ResearchArtifact.objects.get(pk=published.result["id"])
    roots = [f"cell:{public.source.pk}", f"research_artifact:{artifact.pk}"]
    reader_work = research.create(
        private.project,
        user=author_work.created_by,
        request_key="selector-artifact-reader",
        objective="Inspect the admitted immutable report",
        task={"deliverable": "Review the report"},
        context_roots=roots,
        execution_mandate=execution_mandates.admission(roots=roots),
        budget={},
    )
    reader = reader_work.agents.get(parent__isnull=True)
    denied = research.claim(
        reader,
        "selector-source-denial",
        "inspect_source",
        {"cell": str(private.source.pk), "limit": 1},
    )
    with pytest.raises(InputValidationError):
        research_tools.invoke(denied)
    research.complete(denied, {"error": "source_not_permitted"}, state="denied", cost=0)
    page = invoke_native(
        reader,
        "explore_context",
        {"operation": "read", "reference": f"research_artifact:{artifact.pk}", "path": "/title"},
    )
    assert json.loads(page.result["content"]) == hidden
    assert hidden in json.dumps(research_agent.tool_observation(page))
    fetched = invoke_native(reader, "fetch_artifact", {"artifact": str(artifact.pk)})
    content = invoke_native(
        reader, "workspace", {"operation": "read", "path": fetched.result["path"]}
    )
    assert content.result["text"] == hidden
    shared_note = invoke_native(
        reader,
        "explore_context",
        {"operation": "read", "reference": f"research_agent:{author.pk}", "path": "/notes"},
    )
    assert hidden not in json.dumps(shared_note.result)
    own_note = invoke_native(reader, "remember", {"text": hidden})
    reader.refresh_from_db()
    assert reader.notes == hidden
    assert research_agent.state(reader)["working_brief"]["working_notes"]["text"] == ""
    retain_source_tool_history(reader, own_note)
    replay = research_agent.messages(reader, tools=[])
    replay_call = next(
        call
        for message in replay
        for call in message.get("tool_calls", [])
        if call["id"] == own_note.request_key
    )
    assert hidden not in replay_call["function"]["arguments"]
    assert research.artifact_bytes(artifact, limit=artifact.size) == hidden.encode()


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("access", ["source", "artifact"])
def test_model_admission_retries_a_projection_sealed_before_admission(
    fake_llm, research_source_sandbox, access
):
    private, author_work, author, hidden = source_with_private_value(f"model-admission-{access}")
    reader_work, reader = author_work, author
    read_tool = "inspect_source"
    read_arguments = {"cell": str(private.source.pk), "limit": 1}
    if access == "artifact":
        invoke_native(author, "inspect_source", read_arguments)
        invoke_native(
            author, "workspace", {"operation": "write", "path": "finding.txt", "text": hidden}
        )
        published = invoke_native(
            author,
            "retain_artifact",
            {"path": "finding.txt", "title": hidden, "kind": "report"},
        )
        artifact = ResearchArtifact.objects.get(pk=published.result["id"])
        public = Dataset.objects.create(project=private.project, name="Admitted public input")
        land.land_rows(public, PASSENGERS, user=author_work.created_by)
        public.refresh_from_db()
        roots = [f"cell:{public.source.pk}", f"research_artifact:{artifact.pk}"]
        reader_work = research.create(
            private.project,
            user=author_work.created_by,
            request_key="model-admission-artifact-reader",
            objective="Inspect the admitted immutable report",
            task={"deliverable": "Review the report"},
            context_roots=roots,
            execution_mandate=execution_mandates.admission(roots=roots),
            budget={},
        )
        reader = reader_work.agents.get(parent__isnull=True)
        denied = research.claim(reader, "ungranted-source", "inspect_source", read_arguments)
        with pytest.raises(InputValidationError):
            research_tools.invoke(denied)
        research.complete(denied, {"error": "source_not_permitted"}, state="denied", cost=0)
        read_tool = "explore_context"
        read_arguments = {
            "operation": "read",
            "reference": f"research_artifact:{artifact.pk}",
            "path": "/title",
        }

    requests = []

    def respond(request):
        assert not connection.in_atomic_block, "The provider was invoked under database locks"
        requests.append(deepcopy(request.body))
        if len(requests) == 1:
            call = tool_call(read_tool, read_arguments)
            call["id"] = "model-admission-readable-input"
            return {"tool_calls": [call]}
        if len(requests) == 2:
            assert hidden in json.dumps(request.body["messages"])
            return {"content": hidden if access == "source" else "The admitted report was read"}
        return {"content": "Current source projection received"}

    fake_llm.on(lambda request: bool(request.body.get("tools")), respond)
    research_orchestration.advance(reader.pk)
    assert len(requests) == 2
    reader.refresh_from_db()
    read = reader.actions.get(request_key="model-admission-readable-input")
    original_result = deepcopy(read.result)
    assert hidden in json.dumps(original_result)
    original_messages = deepcopy(reader.messages)
    original_models = list(
        reader.actions.filter(tool="model")
        .order_by("created_at", "pk")
        .values("id", "arguments", "result", "usage", "cost_usd", "reservation_usd")
    )
    assert str(private.source.pk) in original_models[-1]["arguments"]["source_cells"]
    if access == "artifact":
        assert research.artifact_bytes(artifact, limit=artifact.size) == hidden.encode()

    entered, release = Event(), Event()

    def pending_turn():
        close_old_connections()
        held = False

        def before_admission_lock(execute, sql, params, many, context):
            nonlocal held
            if (
                not held
                and "FOR UPDATE" in sql.upper()
                and ResearchAssignment._meta.db_table in sql
                and any(
                    frame.function == "admit_model" and frame.filename == research_agent.__file__
                    for frame in inspect.stack(context=0)
                )
            ):
                held = True
                entered.set()
                assert release.wait(20), "Model admission was not released"
            return execute(sql, params, many, context)

        try:
            with connection.execute_wrapper(before_admission_lock):
                return research_orchestration.advance(reader.pk)
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(pending_turn)
        try:
            assert entered.wait(15), "Prepared request did not reach model admission"
            assert len(requests) == 2
            research.create(
                private.project,
                user=author_work.created_by,
                request_key=f"seal-before-model-admission-{access}",
                objective="Reserve this input for qualification",
                task={"deliverable": "Retain the sealed source boundary"},
                context_roots=[f"agent:{private.project_id}"],
                sealed_cells=[str(private.source.pk)],
                budget={},
            )
            assert not connection.in_atomic_block
            assert str(private.source.pk) in research_tools.source_boundary(reader_work)[1]
        finally:
            release.set()
        disposition = pending.result(timeout=20)

    assert len(requests) == 2, "A source sealed before admission reached the provider"
    assert disposition == {"state": "wait", "seconds": 5}
    reader.refresh_from_db()
    reader_work.refresh_from_db()
    assert reader.state == "ready" and reader_work.state == "running"
    assert reader.lease is None and reader.lease_expires_at is None
    assert reader.messages == original_messages
    assert research.model_calls(reader_work) == len(original_models)
    assert (
        list(
            reader.actions.filter(tool="model")
            .order_by("created_at", "pk")
            .values("id", "arguments", "result", "usage", "cost_usd", "reservation_usd")
        )
        == original_models
    )
    read.refresh_from_db()
    assert read.result == original_result

    research_orchestration.advance(reader.pk)
    assert len(requests) == 3
    assert hidden not in json.dumps(requests[-1])
    admitted = reader.actions.filter(tool="model").latest("created_at")
    sent = requests[-1]["messages"]
    retained = admitted.arguments
    reconstructed = (
        original_messages + retained["appended"]
        if retained["request"]["extends_transcript"]
        else retained["appended"]
    )
    assert reconstructed == sent
    assert retained["request"]["fingerprint"] == context_graph.fingerprint(sent)
    assert retained["request"]["tools_fingerprint"] == context_graph.fingerprint(
        requests[-1]["tools"]
    )
    assert research.model_calls(reader_work) == len(original_models) + 1
    read.refresh_from_db()
    assert read.result == original_result
