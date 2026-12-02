"""The feed shows one row per dataset preparation and per experiment run, credited to who
acted; the platform's own experiment runs connect no coding agent."""

import pytest
from conftest import frozen_dataset
from mcp_fixtures import call_tool, mcp_context

from overbae.models import Activity, ActivityClient, ExperimentRun
from overbae.services import activity
from overbae.services.experiments import records, runs
from overbae.services.mcp.catalog import CATALOG
from overbae.services.mcp.context import EXPERIMENT, MCPContext, PlatformCredential
from overbae.services.mcp.resources import resource_link

pytestmark = [pytest.mark.django_db, pytest.mark.covers("live-console")]

ROWS = [{"input": "hi", "expected_output": "hello"}, {"input": "bye", "expected_output": "ciao"}]


def test_an_experiment_s_tool_calls_are_its_own_and_connect_no_agent():
    person = mcp_context(["read", "write"])
    experiment = records.create(person.project, person.user, name="Replies")
    context = MCPContext(
        user=person.user,
        token=PlatformCredential(person.project.pk),
        project=person.project,
        client_name=EXPERIMENT,
        experiment=experiment,
    )
    dataset = frozen_dataset(person.project, ROWS)
    assert not call_tool("list_datasets", {}, context).isError
    renamed = call_tool("update_dataset", {"dataset": str(dataset.pk), "name": "tickets"}, context)
    assert not renamed.isError
    assert not Activity.objects.filter(kind="agent_connected").exists()
    assert not ActivityClient.objects.exists()
    updated = Activity.objects.get(action="Updated dataset")
    assert (updated.actor_kind, updated.actor_name) == ("overmind", "Experiment")


def _succeeded(context, tool, dataset, **output):
    links = [resource_link("datasets", str(dataset.pk), dataset.name)]
    activity.mcp_succeeded(
        tool,
        CATALOG.get(tool).definition,
        {"dataset": str(dataset.pk), "resource_links": links, **output},
        context,
    )


def test_a_preparation_is_one_row_from_its_first_script_to_its_publication():
    context = mcp_context(["read", "write"], client_name="codex")
    dataset = frozen_dataset(context.project, ROWS, name="tickets")
    job = {"kind": "dataset_pipeline", "id": "run", "status": "queued"}
    _succeeded(context, "save_dataset_pipeline", dataset)
    _succeeded(context, "run_dataset_pipeline", dataset, run={"mode": "preview"}, job=job)
    _succeeded(context, "run_dataset_pipeline", dataset, run={"mode": "publish"}, job=job)
    rows = Activity.objects.filter(project=context.project).exclude(
        kind__in=["agent_connected", "source_ready"]
    )
    [row] = rows
    assert (row.action, row.status, row.actor_name) == ("Preparing", "running", "Codex")
    assert row.assets == [{"kind": "dataset", "id": str(dataset.pk), "label": "tickets"}]

    activity.update_task(context.project.pk, "dataset_preparation", dataset.pk, "failed")
    _succeeded(context, "run_dataset_pipeline", dataset, run={"mode": "publish"}, job=job)
    activity.prepared(dataset)
    [row] = rows.all()
    assert (row.kind, row.status, row.actor_name) == ("preparation_published", "completed", "Codex")
    project = context.project.pk
    feed = activity.feed(activity.visible(context.user, [project], project))
    assert feed["results"][0]["sequence_key"].endswith(str(dataset.pk))

    # The next change to the recipe is the next preparation.
    _succeeded(context, "save_dataset_pipeline", dataset)
    assert list(rows.order_by("created_at").values_list("status", flat=True)) == [
        "completed",
        "running",
    ]


def test_a_preview_opens_no_preparation():
    context = mcp_context(["read", "write"], client_name="codex")
    dataset = frozen_dataset(context.project, ROWS, name="tickets")
    job = {"kind": "dataset_pipeline", "id": "run", "status": "queued"}
    _succeeded(context, "run_dataset_pipeline", dataset, run={"mode": "preview"}, job=job)
    assert not Activity.objects.filter(project=context.project, kind="task_requested").exists()


def test_an_experiment_run_is_one_row_that_ends_with_the_run(eager, monkeypatch):
    from overbae.tasks.assistant import run_turn

    monkeypatch.setattr(run_turn, "delay", lambda *args: None)
    context = mcp_context(["read", "write"])
    cell = frozen_dataset(context.project, ROWS).active_cell
    node = {"id": "data", "kind": "data", "settings": {"cell": str(cell.pk)}}
    check = {
        "id": "check",
        "kind": "check_data",
        "inputs": {"data": ["data.data"]},
        "settings": {"schema": {"type": "object", "required": ["missing"]}},
    }
    document = {"nodes": [node, check], "outputs": [{"node": "check", "port": "report"}]}
    experiment = records.create(context.project, context.user, name="Replies", document=document)
    run = runs.start(experiment, context.user, origin="assistant")
    run.refresh_from_db()
    assert run.state == ExperimentRun.State.UNMET
    row = Activity.objects.get(task_kind="experiment_run")
    assert (row.action, row.status, row.actor_name) == (
        "Started a run of",
        "failed",
        "Overmind assistant",
    )
    assert row.assets == [{"kind": "experiment", "id": str(experiment.pk), "label": "Replies"}]
    runs.retry(run, context.user)
    row.refresh_from_db()
    assert row.status == "failed"
    assert Activity.objects.filter(task_kind="experiment_run").count() == 1
