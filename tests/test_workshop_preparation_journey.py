import pytest
from mcp_fixtures import call_tool

from overbae.core.errors import DatasetError
from overbae.models import DatasetPipelineRun
from overbae.services import operational_progress
from overbae.services.datasets import (
    attachments,
    exploration,
    export,
    land,
    lineage,
    partition_plans,
    pipeline_runner,
    store,
    use,
    workbench,
)
from overbae.services.datasets import (
    rows as dataset_rows,
)
from overbae.services.mcp.catalog import CATALOG
from tests.test_reusable_workshop_journey import call, execute, source, workspace
from tests.workshop_script_fixtures import (
    execute_fixture,
    identity_script,
    retained_package,
    script_step,
)

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("lineage")]


def decision_step(**settings):
    return script_step(
        "def transform(rows, parameters):\n"
        "    for row in rows:\n"
        "        yield {'source_row': row['source_row'], 'decision': {\n"
        "            'state': str(row['value']), 'question': 'Is this positive?',\n"
        "            'kind': 'choice', 'options': ['No', 'Yes'],\n"
        "            'target_probabilities': [0.0, 1.0], 'target_semantics': 'categorical_gold'}}\n",
        columns=["value"],
        output_schema={"source_row": "integer", "decision": "object"},
        **settings,
    )


def test_partition_canvas_replaces_corrected_process_and_preserves_pinned_inputs():
    project, client, context = workspace()
    dataset = source(client, project, "Decision source", [{"value": i} for i in range(40)])
    original = dataset.active_cell
    package = retained_package(project, context.user, [decision_step(consumer="decision_train")])
    recipe = call(
        context, "save_dataset_pipeline", name="Decisions", request_key="recipe", package=package
    )["pipeline"]
    first = execute(context, dataset, recipe, "initial", source_cell=original)
    selected_first = dataset.cells.get(pk=first["details"]["output_cell"])
    selected_first.used_at = selected_first.created_at
    selected_first.save(update_fields=["used_at"])
    final = execute(context, dataset, recipe, "final", source_cell=original)
    dataset.refresh_from_db()
    selected = dataset.active_cell
    plan = partition_plans.request_plan(
        project,
        name="Holdouts",
        request_key="partition",
        source_cell=selected,
        recipe={
            "fractions": {"train": 0.7, "development": 0.1, "calibration": 0.1, "final": 0.1},
            "seed": 7,
        },
    )
    partition_plans.build(plan.pk)
    plan.refresh_from_db()
    assert plan.state == "completed", plan.error
    member = plan.members.select_related("cell__dataset").get(role="train")
    use.require_training_partition(member.cell)
    inspected = call(
        context,
        "read_project_operation",
        operation="inspect_dataset_contract",
        parameters={"cell": str(selected.pk), "consumer": "decision_train"},
    )["result"]["training_partition"]
    assert inspected["eligible"] is False and [
        v["cell"] for v in inspected["training_versions"]
    ] == [str(member.cell_id)]
    assert inspected["train_instead"]["cell"] == str(member.cell_id)
    assert str(member.cell_id) in inspected["reason"]
    assert inspected["training_versions"][0]["overlap"]["content_and_declared_groups"] == 0
    publication = inspected["training_versions"][0]["publication"]
    assert publication["run"] == final["id"]
    assert publication["consumer_check"] == {"consumer": "decision_train", "passed": True}
    fit = inspected["model_context_fit"]
    assert fit["matching_foundations"] >= 1
    assert all(
        length >= fit["required_estimated_tokens"]
        for candidate in fit["candidates"]
        for length in candidate["methods"].values()
    )
    for reserved in [
        selected,
        *[m.cell for m in plan.members.select_related("cell").exclude(role="train")],
    ]:
        with pytest.raises(DatasetError, match="reserved evaluation data"):
            use.require_training_partition(reserved)
    response = client.get(f"/api/datasets/{member.cell.dataset_id}/preparation/")
    assert response.status_code == 200, response.data
    process = response.data
    ids = {node["cell"]["id"] for node in process["nodes"]}
    assert str(original.pk) in ids
    assert str(selected.pk) in ids
    assert first["details"]["output_cell"] not in ids
    assert {node["role"] for node in process["nodes"] if node["role"]} == {
        "train",
        "development",
        "calibration",
        "final",
    }
    assert len(ids) == 6
    assert any(node["cell"]["script"] for node in process["nodes"])
    assert process["selected"] == str(member.cell_id)
    mcp = call(context, "inspect_dataset_workbench", dataset=str(member.cell.dataset_id))
    assert {node["cell"] for node in mcp["preparation"]["nodes"]} == ids
    assert mcp["preparation"]["selected"] == process["selected"]
    assert len(mcp["preparation"]["edges"]) == 5
    selected_first.refresh_from_db()
    assert (
        selected_first.fingerprint
        == DatasetPipelineRun.objects.get(output=selected_first).result["steps"][0][
            "output_fingerprint"
        ]
    )
    assert final["details"]["output_cell"] == str(selected.pk)


def test_transforming_a_partition_preserves_its_training_restriction():
    project, client, context = workspace()
    data = source(
        client,
        project,
        "Partitioned values",
        [{"value": i, "conversation_id": f"case-{i}"} for i in range(40)],
    )
    plan = partition_plans.request_plan(
        project,
        name="Independent holdouts",
        request_key="role-lineage",
        source_cell=data.active_cell,
        recipe={"seed": 1, "fractions": {"train": 0.7, "development": 0.15, "final": 0.15}},
    )
    partition_plans.build(plan.pk)
    recipe = call(
        context,
        "save_dataset_pipeline",
        name="Decision representation",
        request_key="derive-partition",
        package=retained_package(project, context.user, [decision_step()]),
    )["pipeline"]
    members = list(
        plan.members.filter(role__in=["train", "development"]).select_related("cell__dataset")
    )
    assert {member.role for member in members} == {"train", "development"}
    for member in members:
        job = execute(
            context, member.cell.dataset, recipe, "derive-" + member.role, source_cell=member.cell
        )
        output = member.cell.dataset.cells.get(pk=job["details"]["output_cell"])
        assert output.fingerprint != member.cell.fingerprint
        contract = call(
            context,
            "read_project_operation",
            operation="inspect_dataset_contract",
            parameters={"consumer": "decision_train", "cell": str(output.pk)},
        )["result"]["training_partition"]
        assert contract["source_partitions"] == [
            {
                "cell": str(output.pk),
                "role": member.role,
                "partition": str(plan.pk),
                "source_cell": str(member.cell_id),
            }
        ]
        conversation = next(store.iter_rows(dataset_rows.frame_path(member.cell)))[
            "conversation_id"
        ]
        reimport = source(
            client,
            project,
            "Relanded " + member.role,
            [{"value": "changed representation", "conversation_id": conversation}],
        )
        if member.role == "train":
            use.require_training_partition(reimport.active_cell)
            use.require_training_partition(output)
        else:
            with pytest.raises(DatasetError, match="reserved evaluation data"):
                use.require_training_partition(output)
            use.require_training_partition(reimport.active_cell)


def test_a_later_split_trains_despite_an_earlier_holdout():
    project, client, _context = workspace()
    data = source(
        client,
        project,
        "Repeated passengers",
        [{"value": i, "conversation_id": f"case-{i}"} for i in range(40)],
    )
    earlier = partition_plans.request_plan(
        project,
        name="Earlier holdout",
        request_key="earlier-holdout",
        source_cell=data.active_cell,
        recipe={"seed": 1, "fractions": {"train": 0.5, "development": 0.5}},
    )
    later = partition_plans.request_plan(
        project,
        name="Later split",
        request_key="later-split",
        source_cell=data.active_cell,
        recipe={"seed": 2, "fractions": {"train": 0.8, "development": 0.2}},
    )
    partition_plans.build(earlier.pk)
    partition_plans.build(later.pk)
    held = earlier.members.select_related("cell__dataset").get(role="development")
    train = later.members.select_related("cell__dataset").get(role="train")

    def identities(cell):
        return {row["conversation_id"] for row in store.iter_rows(dataset_rows.frame_path(cell))}

    assert identities(held.cell) & identities(train.cell)
    use.require_training_partition(train.cell)
    earlier_train = earlier.members.get(role="train")
    with pytest.raises(DatasetError, match="reserved evaluation data") as caught:
        use.require_training_partition(held.cell)
    assert str(earlier_train.cell_id) in str(caught.value)


def test_worker_redelivery_never_replays_claimed_work_and_expiry_preserves_source():
    project, client, context = workspace()
    dataset = source(client, project, "Interrupted source", [{"value": 1}])
    original = dataset.active_cell
    recipe = call(
        context,
        "save_dataset_pipeline",
        name="Interrupted decisions",
        request_key="interrupted-recipe",
        package=retained_package(project, context.user, [decision_step()]),
    )["pipeline"]
    receipt = call(
        context,
        "run_dataset_pipeline",
        dataset=str(dataset.pk),
        pipeline=recipe["id"],
        source_cell=str(original.pk),
        source_fingerprint=original.fingerprint,
        request_key="interrupted-run",
    )
    run = DatasetPipelineRun.objects.get(pk=receipt["run"]["id"])
    from datetime import timedelta

    from django.utils import timezone

    from overbae.tasks.datasets import execute_pipeline

    # A claimed run is never run by a redelivered message, and a run lost three times fails.
    for handoffs in (1, 2, 2):
        DatasetPipelineRun.objects.filter(pk=run.pk).update(
            state="running", lease_until=timezone.now() - timedelta(seconds=1)
        )
        execute_pipeline(str(run.pk))
        workbench.expire_runs()
        run.refresh_from_db()
        assert run.handoffs == handoffs
    assert run.state == "failed"
    assert run.output_id is None
    dataset.refresh_from_db()
    assert dataset.active_cell.pk == original.pk
    assert dataset.cells.count() == 1
    repeated = call(
        context,
        "run_dataset_pipeline",
        dataset=str(dataset.pk),
        pipeline=recipe["id"],
        source_cell=str(original.pk),
        source_fingerprint=original.fingerprint,
        request_key="interrupted-run",
    )
    assert repeated["run"]["id"] == str(run.pk)
    assert repeated["run"]["state"] == "failed"


def test_runner_heartbeat_survives_long_measurement_without_claiming_progress(monkeypatch):
    project, client, context = workspace()
    dataset = source(client, project, "Long measurement", [{"value": 1}])
    recipe = call(
        context,
        "save_dataset_pipeline",
        name="Measured decisions",
        request_key="measurement-recipe",
        package=retained_package(project, context.user, [decision_step()]),
    )["pipeline"]
    submitted = call(
        context,
        "run_dataset_pipeline",
        dataset=str(dataset.pk),
        pipeline=recipe["id"],
        source_cell=str(dataset.active_cell.pk),
        source_fingerprint=dataset.active_cell.fingerprint,
        request_key="measurement-run",
    )
    run_id = submitted["run"]["id"]
    measure = workbench.measure.describe_frame
    observed = []

    def slow_measurement(*args, **kwargs):
        previous = workbench.runner_status()["last_heartbeat_at"]
        progress = operational_progress.latest(project.pk, "dataset_pipeline", run_id)
        pipeline_runner.heartbeat()
        status = workbench.runner_status()
        observed.append(status)
        assert status["status"] == "ready"
        assert status["last_heartbeat_at"] > previous
        assert (
            operational_progress.latest(project.pk, "dataset_pipeline", run_id)["last_progress_at"]
            == progress["last_progress_at"]
        )
        return measure(*args, **kwargs)

    pipeline_runner.heartbeat()
    monkeypatch.setattr(pipeline_runner, "execute_script", execute_fixture)
    monkeypatch.setattr(workbench.measure, "describe_frame", slow_measurement)
    from overbae.tasks.datasets import execute_pipeline

    execute_pipeline(str(run_id))
    run = DatasetPipelineRun.objects.get(pk=run_id)
    assert run.state == "completed", run.error
    assert len(observed) == 1
    assert workbench.runner_status()["status"] == "ready"


def test_nested_decision_errors_fail_preview_before_full_publication():
    project, client, context = workspace()
    dataset = source(client, project, "Bad target", [{"value": 1}])
    step = decision_step(consumer="decision_train")
    step["code"] = step["code"].replace("[0.0, 1.0]", "[0.4, 0.4]")
    recipe = call(
        context,
        "save_dataset_pipeline",
        name="Invalid target",
        request_key="bad-target",
        package=retained_package(project, context.user, [step]),
    )["pipeline"]
    result = execute(context, dataset, recipe, "preview-invalid", mode="preview")
    assert result["status"] == "failed"
    assert "normalized" in result["details"]["error"]
    assert dataset.cells.count() == 1


def test_preparation_does_not_trust_claimed_cross_project_source():
    project, client, context = workspace()
    dataset = source(client, project, "Forged parent", [{"value": 1}])
    dataset.source_spec = {
        "source_cell": "00000000-0000-0000-0000-000000000001",
        "partition_plan": "00000000-0000-0000-0000-000000000002",
    }
    dataset.save(update_fields=["source_spec"])
    response = client.get(f"/api/datasets/{dataset.pk}/preparation/")
    assert response.status_code == 200, response.data
    assert [node["cell"]["id"] for node in response.data["nodes"]] == [str(dataset.active_cell.pk)]
    assert response.data["edges"] == []


def test_preparation_follows_attached_sources_and_derived_datasets():
    project, client, context = workspace()
    dataset = source(client, project, "Combined sources", [{"value": 1}])
    original = dataset.active_cell
    added = attachments.commit(dataset, land.Landing([{"value": 2}]))
    operation = exploration.request(
        project, source_cell=added, name="Derived source", request_key="derive", kind="derive"
    )
    exploration.advance(operation.pk)
    operation.refresh_from_db()
    assert operation.state == "completed", operation.error
    response = client.get(f"/api/datasets/{operation.output_dataset_id}/preparation/")
    assert response.status_code == 200, response.data
    assert {node["cell"]["id"] for node in response.data["nodes"]} == {
        str(original.pk),
        str(added.pk),
        str(operation.output_dataset.active_cell.pk),
    }
    assert len(response.data["edges"]) == 2


def test_preparation_includes_successful_sibling_deliverables():
    project, client, context = workspace()
    dataset = source(client, project, "Branch source", [{"value": 1}])
    recipe = call(
        context,
        "save_dataset_pipeline",
        name="Two deliverables",
        request_key="branches",
        package=retained_package(
            project,
            context.user,
            [
                decision_step(id="first", input="source"),
                decision_step(id="second", input="source"),
            ],
        ),
    )["pipeline"]
    result = execute(context, dataset, recipe, "branches")
    assert result["status"] == "completed", result
    response = client.get(f"/api/datasets/{dataset.pk}/preparation/")
    assert response.status_code == 200, response.data
    assert len(response.data["nodes"]) == 3
    assert len(response.data["edges"]) == 2


def test_batched_empty_branch_still_executes_its_retained_script():
    project, client, context = workspace()
    dataset = source(client, project, "Empty branch", [{"value": 1}])
    recipe = call(
        context,
        "save_dataset_pipeline",
        name="Empty branch execution",
        request_key="empty",
        package=retained_package(
            project,
            context.user,
            [
                script_step(
                    "def transform(rows, parameters):\n    return []\n",
                    id="empty",
                    output_schema={"value": "integer", "source_row": "integer"},
                ),
                script_step(
                    "def transform(rows, parameters):\n    raise ValueError('The empty branch executed')\n",
                    input="empty",
                    batch_rows=4,
                ),
            ],
        ),
    )["pipeline"]
    result = execute(context, dataset, recipe, "empty")
    assert result["status"] == "failed", result
    assert "The empty branch executed" in result["details"]["error"]
    assert dataset.cells.count() == 1


def test_retained_scripts_have_a_dataset_home_and_retries_do_not_restore_old_work():
    project, client, context = workspace()
    dataset = source(client, project, "Preparation", [{"value": 1}])
    original = dataset.active_cell
    package = retained_package(project, context.user, [identity_script()])
    args = dict(dataset=str(dataset.pk), name="Preserve", request_key="home", package=package)
    recipe = call(context, "save_dataset_pipeline", **args)["pipeline"]
    assert (
        call(context, "inspect_dataset_workbench", dataset=str(dataset.pk))["current_pipeline"]
        == recipe["id"]
    )
    first = execute(context, dataset, recipe, "first", source_cell=original)
    assert first["status"] == "completed", first["details"]["error"]
    revised = call(
        context,
        "save_dataset_pipeline",
        dataset=str(dataset.pk),
        name="Corrected",
        request_key="correction",
        package=package,
        pipeline=recipe["pipeline_id"],
        expected_revision=recipe["revision"],
    )["pipeline"]
    call(context, "save_dataset_pipeline", **args)
    assert (
        call(context, "inspect_dataset_workbench", dataset=str(dataset.pk))["current_pipeline"]
        == revised["id"]
    )
    execute(context, dataset, revised, "corrected", source_cell=original)
    response = client.get(f"/api/datasets/{dataset.pk}/preparation/")
    assert response.status_code == 200, response.data
    assert first["details"]["output_cell"] not in {n["cell"]["id"] for n in response.data["nodes"]}
    assert response.data["nodes"][0]["cell"]["script"]


def test_corrected_cell_diffs_use_actual_input_not_the_previous_attempt():
    project, client, context = workspace()
    dataset = source(client, project, "Corrected rows", [{"value": 1}])
    original = dataset.active_cell
    for number in (999, 2):
        recipe = call(
            context,
            "save_dataset_pipeline",
            dataset=str(dataset.pk),
            name="Change value",
            request_key=f"change-{number}",
            package=retained_package(
                project,
                context.user,
                [
                    script_step(
                        f'def transform(rows, parameters):\n    for row in rows:\n        yield {{"source_row": row["source_row"], "value": {number}}}\n'
                    )
                ],
            ),
        )["pipeline"]
        result = execute(context, dataset, recipe, f"run-{number}", source_cell=original)
        assert result["status"] == "completed", result["details"]["error"]
    dataset.refresh_from_db()
    result = client.get(
        f"/api/datasets/{dataset.pk}/rows/", {"cell": str(dataset.active_cell.pk), "diff": "1"}
    )
    assert result.status_code == 200, result.data
    assert result.data["marks"][0]["before"]["value"] == 1


def test_workshop_surfaces_omit_retired_checks_but_keep_execution_receipts():
    project, client, context = workspace()
    dataset = source(client, project, "Retained preparation", [{"value": 1}])
    for name in ("inspect_dataset_preparation", "record_dataset_findings"):
        assert name not in {tool.name for tool in CATALOG.tools(frozenset({"read", "write"}))}
        result = call_tool(name, {"dataset": str(dataset.pk)}, context)
        assert result.isError
        assert result.structuredContent["error"]["code"] == "invalid_tool"
    assert client.get(f"/api/datasets/{dataset.pk}/preparation-checks/").status_code == 404
    assert (
        client.post(
            f"/api/datasets/{dataset.pk}/preparation-findings/", {}, format="json"
        ).status_code
        == 404
    )
    recipe = call(
        context,
        "save_dataset_pipeline",
        dataset=str(dataset.pk),
        name="Keep rows",
        request_key="keep-rows",
        package=retained_package(
            project, context.user, [identity_script(checks={"preserve_rows": True})]
        ),
    )["pipeline"]
    result = execute(context, dataset, recipe, "publish")
    assert result["status"] == "completed", result
    assert result["details"]["result"]["steps"][0]["check_results"]["passed"]["preserve_rows"]
    detail = client.get(f"/api/datasets/{dataset.pk}/")
    assert detail.status_code == 200
    assert "preparation_status" not in detail.data
    assert all("preparation_status" not in cell for cell in detail.data["cells"])
    mcp = call(context, "inspect_dataset", dataset=str(dataset.pk))
    assert "preparation_status" not in mcp
    assert all("preparation_status" not in cell for cell in mcp["cells"])
    process = call(context, "inspect_dataset_workbench", dataset=str(dataset.pk))
    assert "preparation_status" not in process
    assert len(process["preparation"]["nodes"]) == 2
    assert process["current_pipeline"] == recipe["id"]


@pytest.mark.covers("recovery")
def test_a_running_script_holds_a_lease_a_lost_worker_lets_lapse_within_minutes():
    from datetime import timedelta

    from django.utils import timezone

    from overbae.services.datasets import heartbeat

    project, client, context = workspace()
    dataset = source(client, project, "Leased source", [{"value": 1}])
    recipe = call(
        context,
        "save_dataset_pipeline",
        name="Leased decisions",
        request_key="leased-recipe",
        package=retained_package(project, context.user, [decision_step()]),
    )["pipeline"]
    receipt = call(
        context,
        "run_dataset_pipeline",
        dataset=str(dataset.pk),
        pipeline=recipe["id"],
        source_cell=str(dataset.active_cell.pk),
        source_fingerprint=dataset.active_cell.fingerprint,
        request_key="leased-run",
    )
    DatasetPipelineRun.objects.filter(pk=receipt["run"]["id"], state="running").update(
        state="queued"
    )
    left = []

    def observing(run, *args, **kwargs):
        lease = DatasetPipelineRun.objects.get(pk=run.pk).lease_until
        left.append(lease - timezone.now())
        return execute_fixture(run, *args, **kwargs)

    workbench.execute(receipt["run"]["id"], script_executor=observing)
    assert left
    assert all(timedelta(0) < lease <= timedelta(seconds=heartbeat.STALE_SECONDS) for lease in left)
    assert DatasetPipelineRun.objects.get(pk=receipt["run"]["id"]).state == "completed"


@pytest.mark.parametrize("empty", [False, True])
def test_workshop_public_schema_preserves_user_identity_and_private_lineage(empty):
    project, client, context = workspace()
    dataset = source(client, project, "Projection", [{"source_row": "upstream-id", "value": 17}])
    original = dataset.active_cell
    assert (
        list(store.iter_rows(dataset_rows.frame_path(original)))[0]["source_row"] == "upstream-id"
    )
    step = script_step(
        "def transform(rows, parameters):\n"
        + (
            "    return []\n"
            if empty
            else "    for row in rows:\n        yield {'value':row['value'], 'source_row':row['source_row'], '_overmind_parent_rows':[row['_overmind_row_id']]}\n"
        ),
        output_schema={"source_row": "string", "value": "integer"},
        public_columns=["value", "source_row"],
    )
    recipe = call(
        context,
        "save_dataset_pipeline",
        name="Projection",
        request_key="projection",
        package=retained_package(project, context.user, [step]),
    )["pipeline"]
    result = execute(context, dataset, recipe, "publish-projection")
    assert result["status"] == "completed", result
    cell = dataset.cells.get(pk=result["details"]["output_cell"])
    assert [c["name"] for c in cell.columns] == ["value", "source_row"]
    assert list(export.iter_csv(dataset_rows.frame_path(cell))) == (
        ["value,source_row\r\n"] if empty else ["value,source_row\r\n", "17,upstream-id\r\n"]
    )
    assert list(store.iter_rows(dataset_rows.frame_path(cell))) == (
        [] if empty else [{"value": 17, "source_row": "upstream-id"}]
    )
    if not empty:
        assert lineage.read(original)[0][1] <= lineage.read(cell)[0][1]
