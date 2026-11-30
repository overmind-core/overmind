import json
from urllib.parse import urlparse

import httpx
import pytest
from factories import make_project, make_user
from fakes.llm import tool_call
from test_experiment_engine import checkpoint_schema as checkpoint_schema
from test_transform_spec import PASSENGERS, SPEC

from modal_shared.training_monitoring import fingerprint
from overbae.models import (
    APIToken,
    DataPartitionPlan,
    Dataset,
    NativeEvaluationPlan,
    ResearchAction,
    ResearchAssignment,
    ResearchExperiment,
    TrainingCampaign,
)
from overbae.services import research_orchestration
from overbae.services.datasets import land
from overbae.services.training_campaign_contract import CampaignDecision
from overbae.tasks.research import advance

from .datasets import until
from .stack import settle

pytestmark = pytest.mark.covers("experiment")

FLOW = [
    {
        "id": "prepare",
        "kind": "transform",
        "inputs": {"data": "data_0"},
        "settings": {"spec": SPEC},
    },
    {"id": "split", "kind": "split", "inputs": {"data": "prepare"}},
]


@pytest.fixture
def lead_turns(monkeypatch):
    """A deployment runs each of the lead's turns in its Temporal workflow. Here a wake is
    recorded and ``run()`` gives the lead the turns it was woken for."""
    woken = []
    monkeypatch.setattr(advance, "delay", lambda agent, wake=True: woken.append(agent))

    def run():
        while woken:
            research_orchestration.advance(woken.pop(0))

    return run


def test_a_request_on_home_becomes_a_flow_the_platform_runs(
    rest_for, live_api, worker, fake_llm, lead_turns, checkpoint_schema, sft, fake_modal, beat
):
    user = make_user()
    project = make_project(member=user)
    dataset = Dataset.objects.create(project=project, name="Passengers")
    land.land_rows(dataset, PASSENGERS, user=user)
    dataset.refresh_from_db()
    key, _ = APIToken.create_for_user(user, project=project)
    rest = rest_for(key)

    def lead(request):
        # Its first call defines the whole flow and starts it; woken when the flow has
        # settled, it reports what the flow produced.
        if not ResearchAction.objects.filter(tool="experiment").exists():
            call = tool_call("experiment", {"operation": "define", "run": True, "flow": FLOW})
        else:
            call = tool_call(
                "finish",
                {
                    "delivery": "outputs",
                    "outcome": "completed",
                    "summary": "Prepared 40 passengers and split them by ticket group.",
                },
            )
        return {"content": None, "tool_calls": [call]}

    def review(request):
        questions = json.loads(request.messages[-1]["content"])["questions"]
        return json.dumps(
            {"answers": {name: {"choice": "pass", "reasoning": "Checked"} for name in questions}}
        )

    fake_llm.on(lambda request: bool(request.body.get("tools")), lead)
    fake_llm.on(
        lambda request: (
            bool(request.schema) and "questions" in json.loads(request.messages[-1]["content"])
        ),
        review,
    )

    sent = {
        "project": str(project.pk),
        "name": "Survival",
        "objective": "Prepare this data to predict survival",
        "cells": [str(dataset.source.pk)],
        "request_key": "home-send",
    }
    created = rest.request("POST", "/api/research-experiments/", json=sent)
    path = f"/api/research-experiments/{created['id']}/"
    # Send again: the same experiment and the same run.
    assert rest.request("POST", "/api/research-experiments/", json=sent)["id"] == created["id"]

    def finished():
        lead_turns()
        shown = rest.request("GET", path)
        return shown if shown["state"] in {"completed", "unmet", "blocked"} else None

    shown = settle(worker, finished, timeout=90)
    assert shown["state"] == "completed", shown["record"]["runs"]
    chat, flow = (
        next(run for run in shown["record"]["runs"] if bool(run.get("execution")) is by_flow)
        for by_flow in (False, True)
    )
    assert {node["node"]: node["state"] for node in flow["nodes"] if node["current"]} == {
        "data_0": "completed",
        "prepare": "completed",
        "split": "completed",
    }
    # One model call reached Run; nothing the provider did not report is filled in.
    assert chat["metrics"]["model_calls_before_run"] == 1
    assert chat["metrics"]["seconds_to_run"] is not None

    plan = DataPartitionPlan.objects.get(project=project)
    members = {member.role: member.cell.rows for member in plan.members.select_related("cell")}
    assert sum(members.values()) == len(PASSENGERS) and members["final"] > 0
    assert plan.recipe["group_by"] == ["ticket_group"]

    said = [(message["role"], message["status"]) for message in shown["messages"]]
    assert said[0] == ("user", "delivered") and ("assistant", "completed") in said
    replies = [m["text"] for m in shown["messages"] if m["role"] == "assistant"]
    assert len(replies) == 2
    assert replies[-1].startswith("Prepared 40 passengers and split them by ticket group.")
    for member in plan.members.exclude(role="final"):
        assert f"cell={member.cell_id}" in replies[-1]
    # The live chat carries the same conversation.
    with httpx.stream(
        "GET", f"{live_api.url}{path}events/", headers={"X-Api-Key": key}, timeout=20
    ) as stream:
        frame = next(line for line in stream.iter_lines() if line.startswith("data: "))
    assert [m["id"] for m in json.loads(frame[6:])["messages"]] == [
        m["id"] for m in shown["messages"]
    ]

    exercise_active_training_followup(
        rest=rest,
        path=path,
        project=project,
        chat=chat,
        flow=flow,
        plan=plan,
        fake_llm=fake_llm,
        fake_modal=fake_modal,
        sft=sft,
        beat=beat,
        lead_turns=lead_turns,
        worker=worker,
    )


def exercise_active_training_followup(
    *, rest, path, project, chat, flow, plan, fake_llm, fake_modal, sft, beat, lead_turns, worker
):
    assignment = ResearchAssignment.objects.get(pk=chat["id"])
    agent = assignment.agents.get(parent__isnull=True)
    experiment = ResearchExperiment.objects.get(pk=assignment.experiment_revision.experiment_id)
    stopping = False
    turn = 0
    train_stage = {
        "id": "train",
        "kind": "train",
        "inputs": {"data": "split.train", "development": "split.development"},
        "settings": {
            "model": "Cloudflare/clef-flash",
            "task": "Predict passenger survival",
            "hyperparameters": {
                "max_steps": 200,
                "monitoring": {
                    "mode": "steps",
                    "interval_steps": 2,
                    "selection": "development_loss",
                },
            },
        },
    }

    def action(key):
        return ResearchAction.objects.filter(
            agent=agent, request_key=key, state="completed"
        ).first()

    def lead(request):
        nonlocal turn
        turn += 1
        experiment.refresh_from_db()
        if not action("journey-add-train"):
            name, key, arguments = (
                "experiment",
                "journey-add-train",
                {"operation": "define", "run": False, "flow": [train_stage]},
            )
        elif not action("journey-training-decision"):
            name, key, arguments = (
                "experiment_decision",
                "journey-training-decision",
                {
                    "parent_run": flow["id"],
                    "expected_revision": experiment.version,
                    "evidence": [f"run:{flow['id']}"],
                    "hypothesis": "The verified prepared split supports the requested supervised training",
                    "alternatives": ["Keep the prepared dataset without fitting a model"],
                    "planned_change": "Add one Clef Flash train stage on the retained train and development split",
                    "expected_effect": "Retain comparable development measurements during fitting",
                    "comparison_criterion": "Compare eval_loss on the same development sample at successive steps",
                    "outcome": "continue",
                },
            )
        elif not action("journey-start-train"):
            name, key, arguments = (
                "experiment",
                "journey-start-train",
                {
                    "operation": "run",
                    "revision": experiment.version,
                    "reuse_run": flow["id"],
                    "admission": {
                        "kind": "adaptive",
                        "parent_run": flow["id"],
                        "decision": str(action("journey-training-decision").pk),
                    },
                },
            )
        elif stopping and not action("journey-stop-train"):
            campaign = TrainingCampaign.objects.get(project=project)
            name, key, arguments = (
                "training",
                "journey-stop-train",
                {"operation": "stop", "campaign": str(campaign.pk)},
            )
        elif (
            stopping and TrainingCampaign.objects.filter(project=project, state="stopped").exists()
        ):
            if not action("journey-inspect-development"):
                campaign = TrainingCampaign.objects.get(project=project)
                name, key, arguments = (
                    "training",
                    "journey-inspect-development",
                    {"operation": "inspect", "campaign": str(campaign.pk)},
                )
            else:
                retained = action("journey-inspect-development").result["campaign"]["trials"][0][
                    "development"
                ]
                first, last = sorted(retained, key=lambda check: check["step"])
                assert first["sample_fingerprint"] == last["sample_fingerprint"]
                name, key, arguments = (
                    "finish",
                    f"journey-report-{turn}",
                    {
                        "delivery": "answer",
                        "outcome": "completed",
                        "summary": (
                            "Stopped training. Development loss fell from "
                            f"{first['metrics']['eval_loss']} at step {first['step']} to "
                            f"{last['metrics']['eval_loss']} at step {last['step']} "
                            "on the same retained sample."
                        ),
                    },
                )
        else:
            name, key, arguments = (
                "wait",
                f"journey-wait-{turn}",
                {
                    "seconds": 60,
                    "reason": "Await admitted training observations or stop confirmation",
                },
            )
        call = tool_call(name, arguments)
        call["id"] = key
        return {"content": None, "tool_calls": [call]}

    def planner(request):
        packet = json.loads(request.messages[-1]["content"])
        return CampaignDecision(
            action="wait",
            proposal=None,
            rationale="Observe the one configured trial while it is active",
            evidence=[f"campaign:{packet['campaign']['id']}"],
        ).model_dump_json()

    fake_llm.on(lambda request: bool(request.body.get("tools")), lead)
    fake_llm.on(
        lambda request: request.schema_name in {"CampaignDecision", "ResearchCampaignDecision"},
        planner,
    )
    tasks = (
        "overbae.tasks.training_preparation.reconcile",
        "overbae.tasks.training_agent.reconcile",
        "overbae.tasks.finetuning_reconciler.reconcile_finetuning_jobs",
        "overbae.tasks.training_campaigns.reconcile",
    )
    start_message = {
        "text": "Train Clef Flash to predict survival on the prepared split for up to 200 steps and monitor development loss every 2 steps. Do not qualify on final data.",
        "request_key": "train-prepared-passengers",
    }
    rest.request("POST", path + "messages/", json=start_message)
    rest.request("POST", path + "messages/", json=start_message)

    def tick(*names):
        lead_turns()
        beat(*names)
        lead_turns()

    until(tick, lambda: fake_modal.pending("prepare_"), *tasks)
    fake_modal.release("prepare_")
    until(tick, lambda: bool(fake_modal.sandboxes), *tasks)
    campaign = TrainingCampaign.objects.get(project=project)
    trial = campaign.trials.select_related("job__validation_cell").get()
    job = trial.job
    until(tick, lambda: job.executions.filter(state="running").exists(), *tasks)
    campaign.refresh_from_db()
    assert campaign.state == "running"
    assert campaign.trials.count() == 1
    assert DataPartitionPlan.objects.filter(project=project).count() == 1
    assert job.cell_id == plan.members.get(role="train").cell_id
    assert job.validation_cell_id == plan.members.get(role="development").cell_id
    assert campaign.final_cell_id == plan.members.get(role="final").cell_id
    assert not NativeEvaluationPlan.objects.filter(
        project=project, config__purpose="final"
    ).exists()
    execution = job.executions.get(state="running")
    sandbox = fake_modal.sandboxes[execution.provider_id]
    volume, contract = sft.execution(sandbox)
    sample = job.validation_cell.fingerprint
    count = job.validation_cell.rows
    checks = [
        {
            "key": f"{execution.generation}:development:{step}",
            "attempt": execution.generation,
            "stream": "development",
            "step": step,
            "state": "completed",
            "policy_fingerprint": fingerprint(contract["configuration"]["monitoring"]),
            "sample_fingerprint": sample,
            "metrics": {"eval_loss": loss},
            "coverage": {"expected": count, "scored": count},
        }
        for step, loss in ((2, 0.8), (4, 0.4))
    ]

    class DevelopmentReceipts:
        def handle(self, method, url, body, headers):
            parsed = urlparse(url)
            if parsed.netloc != "sandbox.test" or parsed.path != f"/{sandbox.object_id}/monitoring":
                return None
            return (
                200,
                {"content-type": "application/json"},
                json.dumps({"checks": checks}).encode(),
            )

    fake_llm.network.vendors.insert(0, DevelopmentReceipts())
    fake_modal.files[f"{volume}:workspace/monitoring.json"] = json.dumps(
        {"checks": checks}
    ).encode()
    for check in checks:
        sft.emit(
            sandbox,
            "validation",
            {
                "sample_fingerprint": sample,
                "configuration_revision": execution.revision,
                "metrics": check["metrics"],
                "coverage": {"expected": count, "evaluated": count, "complete": True},
            },
            step=check["step"],
        )
    until(tick, lambda: job.validation_runs.filter(state="completed").count() == 2, *tasks)
    observed = rest.request("GET", f"/api/finetuning-jobs/{job.pk}/monitoring/")
    by_step = {check["step"]: check for check in observed["checks"]}
    assert [by_step[step]["metrics"]["eval_loss"] for step in (2, 4)] == [0.8, 0.4]
    assert {by_step[step]["sample_fingerprint"] for step in (2, 4)} == {sample}
    assert all(check.receipt_fingerprint for check in job.validation_runs.all())

    stopping = True
    stop_message = {
        "text": "Stop training now. Report the change in measured development loss and leave final qualification unused.",
        "request_key": "stop-and-compare-development",
    }
    rest.request("POST", path + "messages/", json=stop_message)
    rest.request("POST", path + "messages/", json=stop_message)

    def finished():
        tick(*tasks)
        shown = rest.request("GET", path)
        campaign.refresh_from_db()
        return shown if shown["state"] == "completed" and campaign.state == "stopped" else None

    shown = settle(worker, finished, timeout=90)
    job.refresh_from_db()
    assert job.status == "cancelled"
    assert sandbox.exit_code is not None
    assert campaign.trials.count() == 1 and not campaign.evaluation_id
    assert action("journey-stop-train") is not None
    final_answer = [
        message["text"] for message in shown["messages"] if message["role"] == "assistant"
    ][-1]
    assert "0.8 at step 2 to 0.4 at step 4" in final_answer
    inspected = action("journey-inspect-development").result["campaign"]["trials"][0]["development"]
    assert {check["receipt"] for check in inspected} == set(
        job.validation_runs.values_list("receipt_fingerprint", flat=True)
    )
    assert not NativeEvaluationPlan.objects.filter(
        project=project, config__purpose="final"
    ).exists()
    assert assignment.user_messages.filter(text=stop_message["text"]).count() == 1
    assert {check.step: check.metrics["eval_loss"] for check in job.validation_runs.all()} == {
        2: 0.8,
        4: 0.4,
    }
