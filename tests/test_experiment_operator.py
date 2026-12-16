import json

import pytest
from test_experiment_history import definition, receipt, retained_scope
from test_research_team import assignment

from overbae.models import ResearchAgent
from overbae.services import experiment_engine, experiment_operator, experiment_reports, research

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


def test_a_failed_program_stage_reports_what_it_raised():
    run, lead = assignment()
    action = research.claim(
        lead,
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
    _, scope = retained_scope([definition("program", "transform")], owner=run)
    node = receipt(scope, "program", action=action)
    experiment_engine.retain(node, state="failed", error=experiment_reports.workspace_error(action))
    assert node.error == "ZeroDivisionError: division by zero"
    assert node.report["failure"] == {"code": "code_error", "retryable": False, "exit_code": 1}


def test_activity_pages_retained_operator_events_without_crossing_experiments():
    run, agent = assignment()
    _, scope = retained_scope([definition("partition", "split")], owner=run)
    experiment = scope.execution.revision.experiment
    run.specification["task"] = {"operator": True, "experiment": str(experiment.pk)}
    run.save(update_fields=["specification"])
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
    first = experiment_operator.activity(experiment)
    assert first["agents"][0]["state"] == "waiting"
    assert first["agents"][0]["assignment"] == str(agent.assignment_id)
    assert len(first["entries"]) == 50
    assert first["entries"][0]["summary"] == "Recorded observation 50"
    second = experiment_operator.activity(experiment, before=first["next_before"])
    assert [entry["summary"] for entry in second["entries"]] == ["Recorded observation 0"]
    assert second["next_before"] is None
    foreign = type(experiment).objects.create(
        project=experiment.project,
        created_by=run.created_by,
        name="Unrelated",
        objective="Other flow",
        request_key="unrelated",
    )
    isolated = experiment_operator.activity(foreign)
    assert isolated["entries"] == isolated["agents"] == []
