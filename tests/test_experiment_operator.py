import json
from copy import deepcopy
from unittest.mock import patch

import pytest
from rest_framework.test import APIClient
from test_experiment_engine import checkpoint_schema as checkpoint_schema
from test_experiment_engine import flow
from test_research_team import invoke

from overbae.core.errors import InputValidationError
from overbae.models import DataPartitionPlan, Dataset, ResearchAgent
from overbae.services import (
    experiment_conversation,
    experiment_engine,
    experiment_operator,
    experiment_reports,
    research,
    research_agent,
    research_experiments,
    research_sdk,
    research_tools,
)
from overbae.services.datasets import partition_plans, rows
from overbae.services.mcp import tools_experiments
from overbae.services.mcp.context import MCPContext, PlatformCredential
from overbae.services.mcp.contracts.experiments import InspectExperiment, StartExperimentRun

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("state-machines")]


def split(identifier, title, source, output="data"):
    return (
        {
            "id": identifier,
            "kind": "split",
            "title": title,
            "position": {"x": 900, "y": 0},
            "config": {},
            "operation": {
                "tool": "platform",
                "arguments": {
                    "name": "create_data_partition",
                    "arguments": {
                        "name": title,
                        "recipe": {"seed": 5, "fractions": {"train": 0.8, "development": 0.2}},
                    },
                },
            },
        },
        {"source": source, "target": identifier, "output": output, "input": "data"},
    )


def extended(*stage):
    experiment, user = flow()
    document = deepcopy(experiment.revisions.get(number=2).document)
    node, edge = split(*stage)
    document["nodes"].append(node)
    document["edges"].append(edge)
    research_experiments.revise(
        experiment, expected_version=2, document=document, request_key="extended"
    )
    return experiment, user


def supervised(experiment, user, *, revision=2, autonomy="suggest"):
    run = experiment_engine.start(
        experiment, user, revision=revision, request_key="watched", budget={}, operator=autonomy
    )
    operator = experiment_operator.current(experiment)
    return run, operator.agents.get(parent__isnull=True)


def plan_of(run, node):
    receipt = run.execution.nodes.filter(node=node).order_by("-attempt").first()
    return DataPartitionPlan.objects.get(pk=receipt.action.result["workflow"]["id"])


def fail(run, node):
    """Build the stage's partition from an unreadable source, then restore the source."""
    frame = rows.frame_path(Dataset.objects.get(name="Cases").active_cell)
    retained = frame.read_bytes()
    frame.write_bytes(b"corrupted retained input")
    partition_plans.build(plan_of(run, node).pk)
    frame.write_bytes(retained)


def identity(agent):
    return research_agent.evidence_identity(research_agent.evidence(agent))


def stand_by(agent):
    ResearchAgent.objects.filter(pk=agent.pk).update(state="ready")
    experiment_operator.stand_by(agent, identity(agent))


def standing(agent):
    return research_sdk.waiting(ResearchAgent.objects.select_related("assignment").get(pk=agent.pk))


def test_operator_sleeps_through_progress_and_wakes_for_a_failed_stage_and_a_settled_run():
    experiment, user = extended("audit", "Audit", "data_0")
    run, agent = supervised(experiment, user, revision=3)
    # A new operator takes its first turn when the run starts.
    assert agent.state == "ready"
    stand_by(agent)
    experiment_engine.advance(run.pk)
    assert standing(agent)
    seen = identity(agent)
    fail(run, "audit")
    experiment_engine.advance(run.pk)
    run.refresh_from_db()
    assert run.state == "running"
    assert not standing(agent)
    failed = next(
        node
        for node in research_agent.evidence(agent)["supervised_runs"][0]["nodes"]
        if node["node"] == "audit"
    )
    assert failed["state"] == "failed" and failed["error"]
    assert failed["report"]["failure"]["code"] == "operation_failed"
    # A turn that began before the failure cannot put the operator to sleep over it.
    ResearchAgent.objects.filter(pk=agent.pk).update(state="ready")
    experiment_operator.stand_by(agent, seen)
    assert not standing(agent)
    stand_by(agent)
    assert standing(agent)
    partition_plans.build(plan_of(run, "partition").pk)
    experiment_engine.advance(run.pk)
    run.refresh_from_db()
    assert run.state == "unmet"
    assert not standing(agent)


def test_finished_stages_report_their_failure_class_in_the_run_events():
    experiment, user = extended("inner", "Inner", "partition", "train")
    run = experiment_engine.start(experiment, user, revision=3, request_key="classes", budget={})
    experiment_engine.advance(run.pk)
    fail(run, "partition")
    experiment_engine.advance(run.pk)
    run.refresh_from_db()
    assert run.state == "unmet"
    reports = {node.node: node.report for node in run.execution.nodes.all()}
    assert "failure" not in reports["data_0"]
    assert reports["partition"]["failure"] == {"code": "operation_failed", "retryable": None}
    assert reports["inner"]["failure"] == {"code": "upstream_failed", "retryable": True}
    assert reports["partition"]["duration_seconds"] is not None
    finished = [
        (event.payload["node"], event.payload["state"], event.payload.get("failure"))
        for event in run.events.filter(kind="flow_node").order_by("pk")
        if event.payload["state"] != "waiting"
    ]
    assert finished == [
        ("data_0", "completed", None),
        ("partition", "failed", "operation_failed"),
        ("inner", "cancelled", "upstream_failed"),
    ]
    assert not experiment_operator.operators(experiment).exists()


def test_a_failed_program_stage_reports_what_it_raised():
    experiment, user = flow()
    run = experiment_engine.start(experiment, user, revision=2, request_key="program", budget={})
    action = research.claim(
        run.agents.get(parent__isnull=True),
        "program",
        "workspace",
        {"operation": "python", "code": "1 / 0", "timeout": 30},
    )
    raised = {"ename": "ZeroDivisionError", "evalue": "division by zero", "traceback": []}
    research.complete(
        action,
        {
            "state": "completed",
            "exit_code": 1,
            "error": "ZeroDivisionError",
            "output": json.dumps({"type": "stream", "content": {"text": "starting"}})
            + "\n"
            + json.dumps({"type": "error", "content": raised}),
        },
        cost=0,
    )
    node = run.execution.nodes.get(node="partition")
    node.action = action
    node.save(update_fields=["action"])
    experiment_engine.retain(node, state="failed", error=experiment_reports.workspace_error(action))
    assert node.error == "ZeroDivisionError: division by zero"
    assert node.report["failure"] == {"code": "code_error", "retryable": False, "exit_code": 1}


def test_operator_under_suggest_records_its_finding_and_changes_nothing():
    experiment, user = flow()
    run, agent = supervised(experiment, user)
    experiment_engine.advance(run.pk)
    fail(run, "partition")
    experiment_engine.advance(run.pk)
    stage = invoke(
        agent, "supervise", {"operation": "inspect", "run": str(run.pk), "node": "partition"}
    ).result
    assert stage["report"]["failure"]["code"] == "operation_failed"
    assert stage["definition"]["operation"]["arguments"]["name"] == "create_data_partition"
    assert stage["inputs"]["data"]["cell"]
    invoke(
        agent,
        "supervise",
        {
            "operation": "note",
            "run": str(run.pk),
            "node": "partition",
            "kind": "suggestion",
            "severity": "error",
            "summary": "The source frame could not be read.",
            "proposal": "Land the source again, then retry the partition stage.",
        },
    )
    for tool, arguments in (
        ("supervise", {"operation": "retry", "run": str(run.pk)}),
        ("experiment", {"operation": "remove", "stages": ["partition"]}),
    ):
        action = research.claim(agent, f"refused-{tool}", tool, arguments)
        with pytest.raises(InputValidationError, match="suggest"):
            research_tools.invoke(action)
    run.refresh_from_db()
    experiment.refresh_from_db()
    assert run.state == "unmet" and experiment.version == 2
    context = MCPContext(
        user=user, token=PlatformCredential(experiment.project_id), project=experiment.project
    )
    journal = tools_experiments.invoke(
        "inspect_experiment",
        InspectExperiment.model_validate({"experiment": str(experiment.pk), "operator": True}),
        context,
    ).experiment["entries"]
    assert [(entry["entry"], entry["kind"], entry["node"]) for entry in journal] == [
        ("note", "suggestion", "partition")
    ]
    assert journal[0]["proposal"].startswith("Land the source again")


def test_operator_under_remediate_retries_the_failed_stage_and_the_run_completes():
    experiment, user = flow()
    run, agent = supervised(experiment, user, autonomy="remediate")
    experiment_engine.advance(run.pk)
    fail(run, "partition")
    experiment_engine.advance(run.pk)
    run.refresh_from_db()
    assert run.state == "unmet"
    with patch("overbae.tasks.research.advance_flow.delay") as dispatched:
        invoke(agent, "supervise", {"operation": "retry", "run": str(run.pk)})
    assert [call.args for call in dispatched.call_args_list] == [(str(run.pk),)]
    experiment_engine.advance(run.pk)
    partition_plans.build(plan_of(run, "partition").pk)
    experiment_engine.advance(run.pk)
    run.refresh_from_db()
    assert run.state == "completed"
    assert [
        (entry["entry"], entry["operation"], entry["run"])
        for entry in experiment_operator.journal(experiment)["entries"]
    ] == [("action", "retry", str(run.pk))]


def test_operator_stands_by_until_its_deadline_when_nothing_is_running():
    experiment, user = flow()
    run, agent = supervised(experiment, user)
    experiment_engine.advance(run.pk)
    fail(run, "partition")
    experiment_engine.advance(run.pk)
    leased = research_agent.lease(agent.pk)
    waited = invoke(leased, "wait", {"seconds": 5, "reason": "Nothing more to do"}).result
    assert waited["after"] == leased.assignment.deadline.isoformat()
    assert standing(agent)


def test_operator_cannot_stand_by_over_a_change_it_has_not_read():
    experiment, user = flow()
    run, agent = supervised(experiment, user)
    experiment_engine.advance(run.pk)
    leased = research_agent.lease(agent.pk)
    invoke(leased, "supervise", {"operation": "inspect"})
    fail(run, "partition")
    experiment_engine.advance(run.pk)
    held = invoke(leased, "wait", {"seconds": 5, "reason": "Nothing more to do"}).result
    assert held["running"] is False
    assert not standing(agent)
    overview = invoke(leased, "supervise", {"operation": "inspect"}).result
    assert overview["supervised_runs"][0]["state"] == "unmet"
    invoke(leased, "wait", {"seconds": 5, "reason": "Nothing more to do"})
    assert standing(agent)


@pytest.mark.parametrize("surface", ["rest", "mcp", "mcp-unsupervised", "chat"])
def test_a_run_gets_the_experiment_operator_from_every_surface_that_asks_for_one(surface):
    experiment, user = flow()
    client = APIClient()
    client.force_authenticate(user)
    path = f"/api/research-experiments/{experiment.pk}/"
    revision = 2
    with patch("overbae.tasks.research.advance_flow.delay"):
        if surface == "chat":
            chat = experiment_conversation.send(
                experiment, user, text="Update the partition note", request_key="chat"
            )
            lead = chat.agents.get(parent__isnull=True)
            draft = invoke(
                lead,
                "experiment",
                {
                    "operation": "define",
                    "flow": [{"id": "partition", "notes": "Use the saved seed"}],
                    "run": True,
                },
            ).result
            revision = draft["revision"]
            assert revision == 3 and draft["ready"] and draft["started"] is False
            assert (
                invoke(lead, "experiment", {"operation": "run", "revision": revision}).result[
                    "started"
                ]
                is False
            )
            invoke(
                lead,
                "finish",
                {"delivery": "definition", "outcome": "completed", "summary": "Saved the note."},
            )
            chat.refresh_from_db()
            assert chat.state == "completed"
            experiment.refresh_from_db()
            assert any(
                "Would you like to run this flow?" in message["text"]
                for message in experiment_conversation.conversation(experiment)
            )
            assert not experiment.revisions.filter(runs__execution__isnull=False).exists()
            assert not experiment_operator.operators(experiment).exists()
        plan = client.post(path + "plan/", {"revision": revision, "parameters": {}}, format="json")
        payload = {
            "revision": revision,
            "plan_fingerprint": plan.data["fingerprint"],
            "request_key": "surface",
        }
        if surface in {"rest", "chat"}:
            response = client.post(path + "run/", payload, format="json")
            assert response.status_code == 200, response.data
            if surface == "chat":
                assert not any(
                    "Would you like to run this flow?" in message["text"]
                    for message in response.data["messages"]
                )
        else:
            if surface == "mcp":
                payload["operator"] = "remediate"
            tools_experiments.invoke(
                "start_experiment_run",
                StartExperimentRun.model_validate({"experiment": str(experiment.pk), **payload}),
                MCPContext(
                    user=user,
                    token=PlatformCredential(experiment.project_id),
                    project=experiment.project,
                ),
            )
    operators = list(experiment_operator.operators(experiment))
    if surface == "mcp-unsupervised":
        assert operators == []
        return
    assert len(operators) == 1
    assert experiment_operator.autonomy(operators[0]) == (
        "remediate" if surface == "mcp" else "suggest"
    )
    # The operator is not the experiment's chat lead and holds no run of its own.
    assert operators[0].experiment_revision_id is None
    supervised = research_agent.evidence(operators[0].agents.get())["supervised_runs"]
    assert len(supervised) == 1 and supervised[0]["revision"] == revision


def test_retry_uses_the_target_runs_autonomy_not_a_newer_runs_permission():
    experiment, user = flow()
    run, agent = supervised(experiment, user, autonomy="suggest")
    experiment_engine.advance(run.pk)
    fail(run, "partition")
    experiment_engine.advance(run.pk)
    experiment_engine.start(
        experiment,
        user,
        revision=2,
        request_key="newer-remediation",
        budget={},
        operator="remediate",
    )
    action = research.claim(
        agent, "retry-older", "supervise", {"operation": "retry", "run": str(run.pk)}
    )
    with pytest.raises(InputValidationError, match="suggest"):
        research_tools.invoke(action)
    run.refresh_from_db()
    assert run.state == "unmet"
    assert run.execution.nodes.filter(node="partition").count() == 1


def test_retry_cannot_reopen_adaptation_after_experiment_qualification():
    experiment, user = flow()
    run, agent = supervised(experiment, user, autonomy="remediate")
    experiment_engine.advance(run.pk)
    fail(run, "partition")
    experiment_engine.advance(run.pk)
    experiment.scientific_lock = {"at": "2026-12-02T00:00:00Z", "phase": "final"}
    experiment.save(update_fields=["scientific_lock"])
    with pytest.raises(InputValidationError, match="Final qualification"):
        experiment_engine.retry(run, request_key="post-qualification")
    run.refresh_from_db()
    assert run.state == "unmet"
    assert not run.events.filter(kind="flow_retry").exists()


def test_suggest_operator_cannot_bypass_supervision_through_native_platform_mutation():
    experiment, user = flow()
    run, agent = supervised(experiment, user, autonomy="suggest")
    dataset = Dataset.objects.get(project=experiment.project, name="Cases")
    action = research.claim(
        agent,
        "direct-update",
        "platform",
        {
            "name": "update_dataset",
            "arguments": {"dataset": str(dataset.pk), "name": "Unauthorized repair"},
        },
    )
    with pytest.raises(InputValidationError, match="suggest"):
        research_tools.invoke(action)
    dataset.refresh_from_db()
    assert dataset.name == "Cases"


def test_operator_wakes_for_an_older_active_run_outside_the_recent_history():
    experiment, user = flow()
    old, agent = supervised(experiment, user)
    for number in range(experiment_operator.RECENT):
        experiment_engine.start(
            experiment,
            user,
            revision=2,
            request_key=f"concurrent-{number}",
            budget={},
            operator="suggest",
        )
    stand_by(agent)
    experiment_engine.advance(old.pk)
    fail(old, "partition")
    experiment_engine.advance(old.pk)
    assert not standing(agent)
    observed = experiment_operator.observations(agent.assignment)
    failed = next(item for item in observed if item["run"] == str(old.pk))
    assert failed["state"] == "unmet"
    assert failed["failed_nodes"] == ["partition"]


def test_suggest_operator_cannot_resume_work_through_team_tools():
    experiment, user = flow()
    _, agent = supervised(experiment, user, autonomy="suggest")
    action = research.claim(
        agent,
        "resume-helper",
        "manage_agent",
        {"agent": str(agent.pk), "operation": "resume", "reason": "Repair the failed stage"},
    )
    with pytest.raises(InputValidationError, match="suggest"):
        research_tools.invoke(action)


def test_activity_pages_retained_operator_events_without_crossing_experiments():
    experiment, user = flow()
    run, agent = supervised(experiment, user)
    for index in range(51):
        research.event(
            agent.assignment,
            "operator_note",
            {
                "run": str(run.pk),
                "node": "partition",
                "kind": "observation",
                "summary": f"Recorded observation {index}",
                "proposal": "",
                "severity": "info",
            },
            agent,
        )
    ResearchAgent.objects.filter(pk=agent.pk).update(state="waiting")
    client = APIClient()
    client.force_authenticate(user)
    url = f"/api/research-experiments/{experiment.pk}/activity/"
    first = client.get(url)
    assert first.status_code == 200
    assert first.data["agents"][0]["state"] == "waiting"
    assert first.data["agents"][0]["assignment"] == str(agent.assignment_id)
    assert len(first.data["entries"]) == 50
    assert first.data["entries"][0]["summary"] == "Recorded observation 50"
    second = client.get(url, {"before": first.data["next_before"]})
    assert [entry["summary"] for entry in second.data["entries"]] == ["Recorded observation 0"]
    assert second.data["next_before"] is None
    foreign = type(experiment).objects.create(
        project=experiment.project,
        created_by=user,
        name="Unrelated",
        objective="Other flow",
        request_key="unrelated",
    )
    isolated = client.get(f"/api/research-experiments/{foreign.pk}/activity/")
    assert isolated.status_code == 200
    assert isolated.data["entries"] == isolated.data["agents"] == []
