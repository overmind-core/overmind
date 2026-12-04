import json
import time
from copy import deepcopy
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import connection
from django.utils import timezone
from jsonschema import ValidationError, validate
from test_training_campaigns import campaign_setup, proposal
from test_training_execution import event, execution_setup, running
from test_training_live_campaign import join_result, revoke_creator, worker_result

from modal_shared.training_control import default_limits
from modal_shared.training_release import identity
from overbae.api.serializers import FinetuningJobSerializer
from overbae.core.errors import InputValidationError
from overbae.models import (
    BillingTelemetry,
    Cell,
    ContextSnapshot,
    FinetuningJob,
    Project,
    ProjectMembership,
    ResearchAssignment,
    User,
)
from overbae.services import (
    execution_mandates,
    native_training,
    research,
    training_agent,
    training_campaigns,
    training_execution,
    training_supervisor,
)
from overbae.services.context_graph import fingerprint
from overbae.services.datasets import partition_plans
from overbae.tasks.training_agent import run_episode

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


def owner(job):
    job.triggered_by = User.objects.create_user(email="training-agent@example.test")
    job.save(update_fields=["triggered_by"])
    job.project.owner = job.triggered_by
    job.project.save(update_fields=["owner"])
    ProjectMembership.objects.create(project=job.project, user=job.triggered_by)


def test_context_keeps_task_contract_and_links_without_repeating_telemetry():
    snapshot = ContextSnapshot(
        project=Project.objects.create(name="Training context", slug="training-context"),
        fingerprint="immutable",
        manifest={
            "roots": ["training_run:job"],
            "nodes": [
                {
                    "reference": "training_run:job",
                    "facts": {
                        "objective": "decision",
                        "configuration": {"seed": 713, "max_steps": 200},
                        "progress": {"events": ["redundant"] * 10000},
                    },
                },
                {"reference": "cell:train", "facts": {"identity": "frozen-data"}},
            ],
            "edges": [{"source": "training_run:job", "target": "cell:train"}],
        },
    )
    packet = training_agent.context_packet(snapshot)
    assert packet["nodes"][0]["facts"] == {
        "objective": "decision",
        "configuration": {"seed": 713, "max_steps": 200},
    }
    assert packet["nodes"][1]["facts"]["identity"] == "frozen-data"
    assert packet["edges"] == snapshot.manifest["edges"]
    assert packet["omitted_facts"] == {"training_run:job": ["progress"]}
    assert snapshot.manifest["nodes"][0]["facts"]["progress"]


def test_late_parameter_change_requires_time_to_measure_its_effect():
    execution = running()
    owner(execution.job)
    execution.configuration.update(max_steps=200, monitoring={"interval_steps": 50})
    execution.save(update_fields=["configuration"])
    training_execution.observe(
        execution,
        generation=1,
        events=[
            event(
                2,
                "validation",
                {
                    "sample_fingerprint": "a" * 64,
                    "configuration_revision": 0,
                    "metrics": {"hard_label_accuracy": 0.8},
                    "coverage": {"complete": True, "expected": 10, "evaluated": 10},
                },
                step=150,
            )
        ],
    )
    episode = training_agent.claim(
        training_agent.enqueue(
            execution.job,
            execution=execution,
            reason="review",
            request_key="late-review",
            evidence={"event:2": {"hard_label_accuracy": 0.8}},
        )
    )
    decision = training_agent.ReviewDecision(
        action="set_learning_rate",
        value=0.00005,
        rationale="Development accuracy decreased",
        evidence=["event:2"],
        expected_effect="Improve development accuracy",
        verification_metric="hard_label_accuracy",
    )
    with pytest.raises(InputValidationError, match="two remaining development checks"):
        training_agent.accept(episode, decision, {"response_cost": 0.01})
    assert not execution.controls.exists()


def test_setup_authors_an_immutable_program_without_executing_model_code_in_the_backend(fake_llm):
    job, arguments = execution_setup()
    owner(job)
    job.requested_configuration = {"runtime": identity(Path(__file__).resolve().parents[1])}
    job.save(update_fields=["requested_configuration"])
    source = "raise AssertionError('This must only execute in an isolated qualification runtime')\n"

    def author(request):
        def check_strict_schema(value):
            if isinstance(value, dict):
                if value.get("type") == "object":
                    assert value.get("additionalProperties") is False
                    assert set(value.get("required", [])) == set(value.get("properties", {}))
                for child in value.values():
                    check_strict_schema(child)
            elif isinstance(value, list):
                for child in value:
                    check_strict_schema(child)

        check_strict_schema(request.schema)
        proposal = {
            "rationale": "Use the frozen objective and development data",
            "evidence": [f"training_run:{job.pk}"],
            "files": [{"path": "train.py", "source": source}],
            "entrypoint": "train.py",
            "controls": ["stop"],
            "checks": ["Frozen examples retain their labels"],
            "parameters": {
                "learning_rate": None,
                "warmup_ratio": 0.1,
                "weight_decay": None,
                "max_grad_norm": None,
            },
        }
        validate(proposal, request.schema)
        return json.dumps(proposal)

    fake_llm.on(
        lambda request: request.schema_name == "ProgramProposal",
        author,
    )
    episode = training_agent.enqueue(job, reason="setup", request_key="setup")
    result = training_agent.run(episode)
    assert result.state == "completed"
    program = job.project.trainingprogram_set.get(pk=result.result["program"])
    assert program.files["train.py"] == source
    assert program.manifest["parameters"] == {"warmup_ratio": 0.1}
    assert training_agent.run(episode) is None
    assert len(fake_llm.requests) == 1
    assert not job.executions.exists()


def test_rejected_program_is_retained_and_repaired_with_a_separate_bounded_episode(fake_llm):
    job, arguments = execution_setup()
    owner(job)
    job.hyperparameters = {"execution_limits": arguments["limits"]}
    job.requested_configuration = {"runtime": identity(Path(__file__).resolve().parents[1])}
    job.save(update_fields=["hyperparameters", "requested_configuration"])
    proposal = {
        "rationale": "Frozen task",
        "evidence": [f"training_run:{job.pk}"],
        "files": [{"path": "train.py", "source": "print('retained')\n"}],
        "entrypoint": "train.py",
        "controls": ["checkpoint"],
        "checks": ["Finite optimizer step"],
        "parameters": {},
    }
    fake_llm.on(lambda request: request.schema_name == "ProgramProposal", json.dumps(proposal))
    assert native_training.author(job) is None
    original = job.agent_runs.get()
    with pytest.raises(InputValidationError, match="include stop"):
        training_agent.run(original)
    original.refresh_from_db()
    assert json.loads(original.result["rejected_proposal"])["files"] == proposal["files"]
    assert original.usage
    assert native_training.author(job) is None
    repair = job.agent_runs.get(state="queued")
    assert (
        repair.input["evidence"]["invalid_proposal"]["proposal"]
        == original.result["rejected_proposal"]
    )
    fake_llm.on(
        lambda request: request.schema_name == "ProgramProposal",
        json.dumps({**proposal, "controls": ["stop"]}),
    )
    training_agent.run(repair)
    program = native_training.author(job)
    assert program.files["train.py"] == proposal["files"][0]["source"]
    assert job.agent_runs.count() == 2


def test_review_uses_observed_evidence_and_queues_a_bounded_change_without_claiming_it_applied(
    fake_llm,
):
    execution = running()
    owner(execution.job)
    training_execution.observe(
        execution,
        generation=1,
        events=[
            event(
                2,
                "validation",
                {
                    "sample_fingerprint": "a" * 64,
                    "configuration_revision": 0,
                    "metrics": {"eval_loss": 1.2},
                    "coverage": {"complete": True, "expected": 10, "evaluated": 10},
                },
                step=10,
            )
        ],
    )

    def review(request):
        decision = {
            "action": "set_learning_rate",
            "checkpoint": None,
            "value": 0.00005,
            "rationale": "Comparable development checks show worsening loss",
            "evidence": ["validation:3"],
            "expected_effect": "Reduce update magnitude",
            "verification_metric": "eval_loss",
        }
        with pytest.raises(ValidationError):
            validate({**decision, "evidence": ["invented:event"]}, request.schema)
        with pytest.raises(ValidationError):
            validate({**decision, "verification_metric": "unmeasured_metric"}, request.schema)
        validate(decision, request.schema)
        return json.dumps(decision)

    fake_llm.on(lambda request: request.schema_name == "ReviewDecision", review)
    episode = training_agent.enqueue(
        execution.job,
        execution=execution,
        reason="review",
        request_key="review-3",
        evidence={"validation:3": {"eval_loss": 1.2}},
    )
    result = training_agent.run(episode)
    control = execution.controls.get(pk=result.result["control"])
    assert control.state == "requested"
    execution.refresh_from_db()
    assert execution.configuration["learning_rate"] == 0.0001
    assert "validation:3" in fake_llm.requests[0].text


def test_user_stop_wins_over_a_model_response_that_arrives_late():
    execution = running()
    owner(execution.job)
    episode = training_agent.claim(
        training_agent.enqueue(
            execution.job,
            execution=execution,
            reason="review",
            request_key="review",
            evidence={"validation:2": {"eval_loss": 1.3}},
        )
    )
    training_execution.request_control(
        execution,
        request_key="user-stop",
        expected_revision=0,
        operation="stop",
        arguments={},
        origin="user",
        reason="Stop",
    )
    decision = training_agent.ReviewDecision(
        action="set_learning_rate",
        value=0.00005,
        rationale="Reduce update magnitude",
        evidence=["validation:2"],
        expected_effect="Improve stability",
        verification_metric="eval_loss",
    )
    result = training_agent.accept(episode, decision, {"response_cost": 0.01})
    assert result.state == "cancelled"
    assert list(execution.controls.values_list("operation", flat=True)) == ["stop"]


def test_optimizer_completion_wins_over_an_agent_stop_that_arrives_late():
    execution = running()
    owner(execution.job)
    execution.configuration["max_steps"] = 20
    execution.save(update_fields=["configuration"])
    episode = training_agent.claim(
        training_agent.enqueue(
            execution.job,
            execution=execution,
            reason="review",
            request_key="review",
            evidence={"validation:2": {"eval_loss": 1.3}},
        )
    )
    training_execution.observe(
        execution, generation=1, events=[event(2, "metrics", {"loss": 1.4}, step=20)]
    )
    decision = training_agent.ReviewDecision(
        action="stop",
        value=None,
        rationale="Retain the best checkpoint",
        evidence=["validation:2"],
        expected_effect="Finish training",
        verification_metric="eval_loss",
    )
    result = training_agent.accept(episode, decision, {"response_cost": 0.01})
    assert result.state == "cancelled"
    assert result.usage["response_cost"] == 0.01
    assert not execution.controls.exists()
    execution.refresh_from_db()
    assert execution.state == "running"


def test_repair_cannot_drop_the_original_programs_runtime_controls():
    execution = running()
    owner(execution.job)
    execution.job.requested_configuration = {"runtime": execution.program.manifest["runtime"]}
    execution.job.save(update_fields=["requested_configuration"])
    execution.state = "failed"
    execution.save(update_fields=["state"])
    episode = training_agent.claim(
        training_agent.enqueue(
            execution.job,
            execution=execution,
            reason="repair",
            request_key="repair",
            evidence={"qualification_failure": {"error": "Missing dependency"}},
        )
    )
    proposal = training_agent.ProgramProposal(
        rationale="Remove the failing import",
        evidence=["qualification_failure"],
        files=[training_agent.SourceFile(path="train.py", source="print('repaired')\n")],
        entrypoint="train.py",
        controls=["stop"],
        checks=["Optimizer qualification"],
    )
    with pytest.raises(InputValidationError, match="controls"):
        training_agent.accept(episode, proposal, {"response_cost": 0.01})
    assert execution.job.project.trainingprogram_set.count() == 1


def test_repair_prompt_reuses_identical_source_without_discarding_retained_evidence(fake_llm):
    execution = running()
    owner(execution.job)
    execution.job.requested_configuration = {
        "runtime": identity(Path(__file__).resolve().parents[1])
    }
    execution.job.save(update_fields=["requested_configuration"])
    execution.state = "failed"
    execution.save(update_fields=["state"])
    evidence = {
        "original_program": {
            "files": execution.program.files,
            "manifest": execution.program.manifest,
        },
        "failed_program": execution.program.files,
        "failure": {"error": "KeyError: loss"},
    }
    episode = training_agent.enqueue(
        execution.job,
        execution=execution,
        reason="repair",
        request_key="compact-repair",
        evidence=evidence,
    )

    def repair(request):
        packet = json.loads(next(m["content"] for m in request.messages if m["role"] == "user"))
        assert packet["evidence"]["failed_program"] == {"same_as": "original_program.files"}
        assert packet["evidence"]["original_program"]["files"] == execution.program.files
        assert "reference_program" not in packet
        return json.dumps(
            {
                "rationale": "Correct the callback",
                "evidence": ["failure"],
                "files": [{"path": "train.py", "source": "print('repaired')\n"}],
                "entrypoint": "train.py",
                "controls": execution.program.manifest["controls"],
                "checks": ["Loss-bearing telemetry"],
                "parameters": {},
            }
        )

    fake_llm.on(lambda request: request.schema_name == "ProgramProposal", repair)
    assert training_agent.run(episode).state == "completed"
    episode.refresh_from_db()
    assert episode.input["evidence"] == evidence


def test_delayed_applied_receipt_before_stop_retains_the_real_configuration_revision():
    execution = running()
    change = training_execution.request_control(
        execution,
        request_key="change",
        expected_revision=0,
        operation="set_learning_rate",
        arguments={"value": 0.00005},
        origin="agent",
        reason="Development degradation",
    )
    stop = training_execution.request_control(
        execution,
        request_key="stop",
        expected_revision=0,
        operation="stop",
        arguments={},
        origin="user",
        reason="Stop",
    )
    config = {"learning_rate": 0.00005, "max_grad_norm": 1.0}
    events = [
        event(
            index + 2,
            "command",
            {
                "id": str(control.pk),
                "fingerprint": control.fingerprint,
                "generation": 1,
                "state": "applied",
                "at_optimizer_boundary": True,
                "configuration": config,
                "revision": index + 1,
            },
            step=10 + index,
        )
        for index, control in enumerate([change, stop])
    ]
    observed = training_execution.observe(
        execution, generation=1, events=[*events, event(4, "state", {"state": "stopped"}, step=11)]
    )
    assert observed.revision == 2 and observed.state == "stopped"
    assert observed.configuration == config


def test_repair_receives_the_pinned_batching_and_monitoring_dependencies(fake_llm):
    execution = running()
    owner(execution.job)
    runtime = {**identity(Path(__file__).resolve().parents[1]), "environment": "test"}
    execution.configuration["objective"] = "decision_cross_entropy"
    execution.state = "failed"
    execution.save(update_fields=["configuration", "state"])
    execution.job.requested_configuration = {"runtime": runtime}
    execution.job.save(update_fields=["requested_configuration"])
    episode = training_agent.enqueue(
        execution.job,
        execution=execution,
        reason="repair",
        request_key="batch-contract-repair",
        evidence={"failure": {"error": "KeyError: target_probabilities"}},
    )
    controls = execution.program.manifest["controls"]

    def repair(request):
        packet = json.loads(next(m["content"] for m in request.messages if m["role"] == "user"))
        sources = packet["reference_sources"]["files"]
        assert "DecisionCollator" in sources["decision_readout.py"]
        assert "RowSelection" in sources["native_monitor.py"]
        assert packet["runtime"]["release"] == runtime["release"]
        return json.dumps(
            {
                "rationale": "Use the actual collated target and monitor contract",
                "evidence": ["failure"],
                "files": [{"path": "train.py", "source": "print('corrected')\n"}],
                "entrypoint": "train.py",
                "controls": controls,
                "checks": ["Qualification must exercise the real collated batch"],
                "parameters": {},
            }
        )

    fake_llm.on(lambda request: request.schema_name == "ProgramProposal", repair)
    assert training_agent.run(episode).state == "completed"


@pytest.mark.parametrize("cost_limit", [None, 2.0])
def test_authoring_preserves_full_response_capacity_without_a_money_cap(fake_llm, cost_limit):
    for entry in fake_llm.catalog():
        fake_llm.prices[entry["id"]] = {"prompt": "0.0000025", "completion": "0.000015"}
    job, arguments = execution_setup()
    owner(job)
    job.hyperparameters["execution_limits"]["max_cost_usd"] = cost_limit
    job.requested_configuration = {"runtime": identity(Path(__file__).resolve().parents[1])}
    job.save(update_fields=["hyperparameters", "requested_configuration"])
    episode = training_agent.enqueue(job, reason="setup", request_key="affordable-authoring")

    def author(request):
        assert (
            request.body["max_tokens"] == 16000
            if cost_limit is None
            else 1024 <= request.body["max_tokens"] < 16000
        )
        return json.dumps(
            {
                "rationale": "A short complete program fits the allowance",
                "evidence": [f"training_run:{job.pk}"],
                "files": [{"path": "train.py", "source": "print('retained')\n"}],
                "entrypoint": "train.py",
                "controls": ["stop"],
                "checks": ["Independent qualification"],
                "parameters": {},
            }
        )

    fake_llm.on(lambda request: request.schema_name == "ProgramProposal", author)
    assert training_agent.run(episode).state == "completed"
    episode.refresh_from_db()
    assert episode.input["cost_reservation_usd"] > 0
    if cost_limit is not None:
        assert episode.input["cost_reservation_usd"] <= 0.40
    assert episode.input["max_output_tokens"] == fake_llm.requests[-1].body["max_tokens"]


def test_exhausted_authoring_allowance_makes_no_model_call(fake_llm):
    job, arguments = execution_setup()
    owner(job)
    job.hyperparameters["execution_limits"]["max_cost_usd"] = 0.001
    job.requested_configuration = {"runtime": identity(Path(__file__).resolve().parents[1])}
    job.save(update_fields=["hyperparameters", "requested_configuration"])
    episode = training_agent.enqueue(job, reason="setup", request_key="unaffordable-authoring")
    with pytest.raises(InputValidationError, match="allowance is exhausted"):
        training_agent.run(episode)
    assert not fake_llm.requests


def test_reasserting_a_frozen_recipe_is_allowed_but_changing_it_is_rejected():
    configuration = {"learning_rate": 0.0001}
    assert training_agent.validate_parameters(configuration, {"learning_rate": 0.0001}) == {
        "learning_rate": 0.0001
    }
    with pytest.raises(InputValidationError, match="frozen user constraints"):
        training_agent.validate_parameters(configuration, {"learning_rate": 0.0002})


def queued_research_authoring(settings, tmp_path):
    seed, values = campaign_setup(settings, tmp_path)
    roots = [f"cell:{values[key]}" for key in ("train_cell", "development_cell")]
    parent = research.create(
        seed.project,
        user=seed.created_by,
        request_key="training-authority-parent",
        objective="Author the admitted training procedure",
        task={"deliverable": "A retained training program"},
        context_roots=roots,
        execution_mandate=execution_mandates.admission(roots=roots),
        budget={"max_seconds": 60},
    )
    campaign = training_campaigns.create(
        seed.project,
        user=seed.created_by,
        research_assignment=parent,
        **{**values, "request_key": "training-authority-campaign"},
    )
    trial = training_campaigns.propose(
        campaign,
        proposal=proposal(
            procedure="authored",
            implementation="Inspect trainable gradients with the retained data contract",
        ),
        request_key="training-authority-trial",
    )
    with patch("overbae.tasks.training_agent.run_episode.delay") as dispatched:
        assert native_training.author(trial.job) is None
    episode = trial.job.agent_runs.get(reason="setup")
    dispatched.assert_called_once_with(str(episode.pk))
    return parent, campaign, episode


def authoring_response(episode):
    return {
        "content": json.dumps(
            {
                "rationale": "Use the admitted task and frozen inputs",
                "evidence": [f"training_run:{episode.job_id}"],
                "files": [{"path": "train.py", "source": "print('retained authored program')\n"}],
                "entrypoint": "train.py",
                "controls": ["stop"],
                "checks": ["Frozen examples retain their labels"],
                "parameters": {},
            }
        ),
        "usage": {"cost": 0.02},
    }


def change_authoring_parent(parent, campaign, boundary, time_machine):
    if boundary == "stop":
        with patch("overbae.tasks.research.settle_stop.delay"):
            research.stop(parent)
    elif boundary == "deadline":
        time_machine.shift(61)
    elif boundary == "membership":
        revoke_creator(campaign)


@pytest.mark.covers("authentication")
@pytest.mark.parametrize("boundary", ["current", "stop", "deadline", "membership"])
def test_queued_training_authoring_rechecks_its_research_parent(
    settings, tmp_path, fake_llm, time_machine, boundary
):
    time_machine.move_to(timezone.now(), tick=False)
    parent, campaign, episode = queued_research_authoring(settings, tmp_path)
    programs = set(campaign.project.trainingprogram_set.values_list("pk", flat=True))
    fake_llm.on(
        lambda request: request.schema_name == "ProgramProposal", authoring_response(episode)
    )
    change_authoring_parent(parent, campaign, boundary, time_machine)
    episode.job.refresh_from_db()
    assert episode.job.status != "cancelled"
    with patch("overbae.tasks.finetuning.run_finetuning.delay") as launched:
        run_episode(str(episode.pk))
    episode.refresh_from_db()
    requests = [
        request for request in fake_llm.requests if request.schema_name == "ProgramProposal"
    ]
    if boundary == "current":
        assert episode.state == "completed" and len(requests) == 1
        assert campaign.project.trainingprogram_set.filter(pk=episode.result["program"]).exists()
        launched.assert_called_once_with(job_id=str(episode.job_id))
    else:
        assert episode.state == "cancelled" and not requests
        assert episode.result["reason"] == "execution_authority_unavailable"
        assert set(campaign.project.trainingprogram_set.values_list("pk", flat=True)) == programs
        launched.assert_not_called()
    assert not episode.job.executions.exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.covers("authentication")
@pytest.mark.parametrize("boundary", ["current", "stop", "deadline", "membership"])
def test_late_training_authoring_retains_usage_without_reviving_its_research_parent(
    settings, tmp_path, fake_llm, time_machine, boundary
):
    time_machine.move_to(timezone.now(), tick=False)
    parent, campaign, episode = queued_research_authoring(settings, tmp_path)
    programs = set(campaign.project.trainingprogram_set.values_list("pk", flat=True))
    entered, release = Event(), Event()

    def answer(request):
        entered.set()
        assert release.wait(20), "Training authoring response was not released"
        return authoring_response(episode)

    fake_llm.on(lambda request: request.schema_name == "ProgramProposal", answer)
    with patch("overbae.tasks.finetuning.run_finetuning.delay") as launched:
        worker, outcome = worker_result(lambda: run_episode(str(episode.pk)))
        try:
            assert entered.wait(15), "Training authoring did not reach its provider"
            change_authoring_parent(parent, campaign, boundary, time_machine)
        finally:
            release.set()
            succeeded, result = join_result(worker, outcome)
        if not succeeded:
            raise result
    episode.refresh_from_db()
    parent.refresh_from_db()
    key = str(episode.job_id)
    assert episode.usage["response_cost"] == pytest.approx(0.02)
    assert BillingTelemetry.objects.filter(cause_kind="finetune_job", cause_id=key).count() == 1
    if boundary == "current":
        assert episode.state == "completed"
        assert campaign.project.trainingprogram_set.filter(pk=episode.result["program"]).exists()
        launched.assert_called_once_with(job_id=str(episode.job_id))
    else:
        assert episode.state == "cancelled"
        assert episode.result["accepted"] is False
        assert episode.result["reason"] == "execution_authority_unavailable"
        assert set(campaign.project.trainingprogram_set.values_list("pk", flat=True)) == programs
        launched.assert_not_called()
    if boundary == "stop":
        assert parent.state == "stopping"
    retained = deepcopy(episode.result)
    assert training_agent.run(episode) is None
    episode.refresh_from_db()
    assert episode.result == retained
    assert BillingTelemetry.objects.filter(cause_kind="finetune_job", cause_id=key).count() == 1
    assert len([r for r in fake_llm.requests if r.schema_name == "ProgramProposal"]) == 1
    assert not episode.job.executions.exists()


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("role", ["train", "development"])
def test_queued_training_authoring_does_not_disclose_newly_sealed_inputs(
    settings, tmp_path, fake_llm, time_machine, role
):
    time_machine.move_to(timezone.now(), tick=False)
    _, campaign, episode = queued_research_authoring(settings, tmp_path)
    source = Cell.objects.select_related("dataset").get(
        pk=campaign.specification["inputs"][role]["cell"]
    )
    original_input = deepcopy(episode.input)
    original_snapshot = deepcopy(episode.context.manifest)
    plan = partition_plans.request_plan(
        campaign.project,
        name="Retained source holdout",
        request_key=f"authoring-holdout-{role}",
        source_cell=source,
        recipe={"seed": 7, "fractions": {"train": 0.5, "final": 0.5}},
    )
    partition_plans.build(plan.pk)
    plan.refresh_from_db()
    assert plan.state == "completed", plan.error
    before = set(campaign.project.trainingprogram_set.values_list("pk", flat=True))
    fake_llm.on(
        lambda request: request.schema_name == "ProgramProposal", authoring_response(episode)
    )
    with patch("overbae.tasks.finetuning.run_finetuning.delay") as launched:
        run_episode(str(episode.pk))
        run_episode(str(episode.pk))
    episode.refresh_from_db()
    assert episode.state == "cancelled"
    assert episode.result["reason"] == "input_access_changed"
    assert not [
        request for request in fake_llm.requests if request.schema_name == "ProgramProposal"
    ]
    assert episode.input == original_input and episode.context.manifest == original_snapshot
    assert set(campaign.project.trainingprogram_set.values_list("pk", flat=True)) == before
    assert not episode.job.executions.exists()
    launched.assert_not_called()


def queued_standalone_authoring(settings, tmp_path):
    seed, values = campaign_setup(settings, tmp_path)
    train = Cell.objects.select_related("dataset").get(pk=values["train_cell"])
    development = Cell.objects.select_related("dataset").get(pk=values["development_cell"])
    serializer = FinetuningJobSerializer(
        data={
            "project": str(seed.project_id),
            "dataset": str(train.dataset_id),
            "cell": str(train.pk),
            "validation_dataset": str(development.dataset_id),
            "validation_cell": str(development.pk),
            "validation_enabled": True,
            "base_model": values["allowed_models"][0],
            "hyperparameters": {"execution_limits": default_limits(), "max_steps": 20},
            "eval_model_before": False,
            "eval_model_after": False,
            "request_key": "standalone-authority",
        },
        context={
            "request": SimpleNamespace(user=seed.created_by),
            "training_runtime": seed.runtime,
        },
    )
    serializer.is_valid(raise_exception=True)
    job = serializer.save(triggered_by=seed.created_by)
    assert getattr(job, "trial", None) is None
    with patch("overbae.tasks.training_agent.run_episode.delay") as dispatched:
        assert native_training.author(job) is None
    episode = job.agent_runs.get(reason="setup")
    dispatched.assert_called_once_with(str(episode.pk))
    return seed, episode


@pytest.mark.covers("authentication")
@pytest.mark.parametrize("revoked", [False, True])
def test_queued_standalone_authoring_rechecks_its_retained_owner(
    settings, tmp_path, fake_llm, revoked
):
    seed, episode = queued_standalone_authoring(settings, tmp_path)
    fake_llm.on(
        lambda request: request.schema_name == "ProgramProposal", authoring_response(episode)
    )
    if revoked:
        revoke_creator(seed)
    with patch("overbae.tasks.finetuning.run_finetuning.delay") as launched:
        run_episode(str(episode.pk))
    episode.refresh_from_db()
    if revoked:
        assert episode.state == "cancelled"
        assert episode.result["reason"] == "execution_authority_unavailable"
        assert not fake_llm.requests
        assert not seed.project.trainingprogram_set.exists()
        assert not BillingTelemetry.objects.filter(
            cause_kind="finetune_job", cause_id=str(episode.job_id)
        ).exists()
        launched.assert_not_called()
    else:
        assert episode.state == "completed" and len(fake_llm.requests) == 1
        assert seed.project.trainingprogram_set.filter(pk=episode.result["program"]).exists()
        launched.assert_called_once_with(job_id=str(episode.job_id))
    assert not episode.job.executions.exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.covers("authentication")
@pytest.mark.parametrize("revoked", [False, True])
def test_late_standalone_authoring_rechecks_its_owner_and_settles_usage_once(
    settings, tmp_path, fake_llm, revoked
):
    seed, episode = queued_standalone_authoring(settings, tmp_path)
    entered, release = Event(), Event()

    def answer(request):
        entered.set()
        assert release.wait(20), "Standalone authoring response was not released"
        return authoring_response(episode)

    fake_llm.on(lambda request: request.schema_name == "ProgramProposal", answer)
    with patch("overbae.tasks.finetuning.run_finetuning.delay") as launched:
        worker, outcome = worker_result(lambda: run_episode(str(episode.pk)))
        try:
            assert entered.wait(15), "Standalone authoring did not reach its provider"
            if revoked:
                revoke_creator(seed)
        finally:
            release.set()
            succeeded, result = join_result(worker, outcome)
        if not succeeded:
            raise result
    episode.refresh_from_db()
    if revoked:
        assert episode.state == "cancelled"
        assert episode.result["accepted"] is False
        assert episode.result["reason"] == "execution_authority_unavailable"
        assert not seed.project.trainingprogram_set.exists()
        launched.assert_not_called()
    else:
        assert episode.state == "completed"
        assert seed.project.trainingprogram_set.filter(pk=episode.result["program"]).exists()
        launched.assert_called_once_with(job_id=str(episode.job_id))
    assert episode.usage["response_cost"] == pytest.approx(0.02)
    assert (
        BillingTelemetry.objects.filter(
            cause_kind="finetune_job", cause_id=str(episode.job_id)
        ).count()
        == 1
    )
    retained = deepcopy(episode.result)
    assert training_agent.run(episode) is None
    episode.refresh_from_db()
    assert episode.result == retained and len(fake_llm.requests) == 1
    assert (
        BillingTelemetry.objects.filter(
            cause_kind="finetune_job", cause_id=str(episode.job_id)
        ).count()
        == 1
    )
    assert not episode.job.executions.exists()


def serialize_authoring_with(episode, *, first_lock, concurrent):
    held, release, other_started = Event(), Event(), Event()
    backends = {}

    def worker(name, work):
        with connection.cursor() as cursor:
            cursor.execute("SET statement_timeout = '10s'")
            cursor.execute("SELECT pg_backend_pid()")
            backends[name] = cursor.fetchone()[0]
        if name == "other":
            other_started.set()
        return work()

    def claim():
        def hold(execute, sql, params, many, context):
            result = execute(sql, params, many, context)
            if (
                not held.is_set()
                and sql.startswith("SELECT")
                and f'FROM "{first_lock._meta.db_table}"' in sql
                and "FOR UPDATE" in sql
            ):
                held.set()
                assert release.wait(20), "Authoring row lock was not released"
            return result

        with connection.execute_wrapper(hold):
            return training_agent.claim(episode)

    native, native_result = worker_result(lambda: worker("native", claim))
    other = None
    try:
        assert held.wait(10), "Authoring did not acquire its first owner lock"
        other, other_result = worker_result(lambda: worker("other", concurrent))
        assert other_started.wait(5)
        deadline = time.monotonic() + 5
        while True:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT %s = ANY(pg_blocking_pids(%s))",
                    [backends["native"], backends["other"]],
                )
                if cursor.fetchone()[0]:
                    break
            assert time.monotonic() < deadline, "Concurrent owner did not wait on authoring"
            time.sleep(0.01)
    finally:
        release.set()
        native_succeeded, claimed = join_result(native, native_result)
        if other is not None:
            other_succeeded, concurrent_result = join_result(other, other_result)
    if not native_succeeded:
        raise claimed
    if not other_succeeded:
        raise concurrent_result
    assert claimed.state == "running"
    return concurrent_result


@pytest.mark.django_db(transaction=True)
def test_training_authority_and_qualification_take_the_parent_before_campaign(settings, tmp_path):
    parent, campaign, episode = queued_research_authoring(settings, tmp_path)
    assert parent.experiment_revision_id is None
    assert not parent.execution_mandate.get("experiment")

    def qualify():
        with pytest.raises(InputValidationError, match="Settle all adaptive work"):
            training_campaigns.qualify(campaign)

    serialize_authoring_with(episode, first_lock=ResearchAssignment, concurrent=qualify)
    campaign.refresh_from_db()
    parent.refresh_from_db()
    assert campaign.state == "running" and campaign.evaluation_id is None
    assert not parent.result.get("selection_locked")
    assert not episode.job.executions.exists()


@pytest.mark.django_db(transaction=True)
def test_training_authority_and_supervision_take_the_job_before_execution(
    settings, tmp_path, fake_llm
):
    _, setup = queued_standalone_authoring(settings, tmp_path)
    fake_llm.on(lambda request: request.schema_name == "ProgramProposal", authoring_response(setup))
    result = training_agent.run(setup)
    program = setup.job.project.trainingprogram_set.get(pk=result.result["program"])
    execution = training_execution.begin(
        setup.job,
        program=program,
        context=program.context,
        request_key="standalone-supervision",
        configuration=setup.job.hyperparameters,
        limits=setup.job.hyperparameters["execution_limits"],
    )
    execution = training_execution.observe(
        execution,
        generation=1,
        events=[
            event(
                1,
                "qualification",
                {
                    "identity": execution.qualification["identity"],
                    "state": "passed",
                    "evidence": {"optimizer": {"finite": True}},
                },
            ),
            event(2, "state", {"state": "running"}),
        ],
    )
    episode = training_agent.enqueue(
        setup.job,
        execution=execution,
        reason="review",
        request_key="standalone-review",
        evidence={"event:2": {"state": "running"}},
    )
    assert (
        serialize_authoring_with(
            episode,
            first_lock=FinetuningJob,
            concurrent=lambda: training_supervisor.inspect(execution),
        )
        is None
    )
    assert not execution.controls.exists()
    assert setup.job.executions.count() == 1
    assert len(fake_llm.requests) == 1


@pytest.mark.parametrize("stopped", [False, True])
def test_terminal_assessment_retains_diagnosis_without_restarting(fake_llm, stopped):
    execution = running()
    owner(execution.job)
    execution.job.status = "succeeded"
    execution.job.save(update_fields=["status"])
    if stopped:
        training_execution.request_control(
            execution,
            request_key="user-stop",
            expected_revision=0,
            operation="stop",
            origin="user",
            arguments={},
            reason="User cancelled",
        )
        execution.job.status = "cancelled"
        execution.job.save(update_fields=["status"])
    execution = training_execution.observe(
        execution,
        generation=1,
        events=[
            event(
                2,
                "state",
                {
                    "state": "stopped" if stopped else "succeeded",
                    "artifact": {"files": {"weights": {"bytes": 1, "sha256": "a" * 64}}},
                    "identity": fingerprint(
                        {"files": {"weights": {"bytes": 1, "sha256": "a" * 64}}}
                    ),
                },
            ),
        ],
    )
    episode = training_supervisor.inspect(execution)
    fake_llm.on(
        lambda request: request.schema_name == "OutcomeAssessment",
        json.dumps(
            {
                "outcome": "cancelled" if stopped else "inconclusive",
                "rationale": "No comparable quality measurements retained",
                "evidence": ["execution"],
                "uncertainty": "Quality unmeasured",
                "remediation": "none",
                "parameters": {},
                "checkpoint": None,
                "expected_effect": "",
                "verification": "",
            }
        ),
    )
    result = training_agent.run(episode)
    assert result.state == "completed"
    assert result.result["executed"] is False
    assert result.result["selected_artifact"] is None
    assert result.result["outcome"] == ("cancelled" if stopped else "inconclusive")
    assert not execution.controls.filter(origin="agent").exists()
    training_supervisor.inspect(execution)
    execution.refresh_from_db()
    assert execution.monitoring["final_assessment"]["state"] == "completed"


def test_generation_selection_can_finish_with_a_retained_model(fake_llm):
    execution = running()
    owner(execution.job)
    execution.program.manifest["controls"].append("finish")
    execution.program.save(update_fields=["manifest"])
    execution.configuration["monitoring"] = {"selection": "generation"}
    execution.save(update_fields=["configuration"])
    training_execution.observe(
        execution,
        generation=1,
        events=[
            event(
                2,
                "validation",
                {
                    "sample_fingerprint": "a" * 64,
                    "configuration_revision": 0,
                    "metrics": {"generation/accuracy": 0.8},
                    "coverage": {"complete": True, "expected": 10, "evaluated": 10},
                },
                step=10,
            )
        ],
    )
    fake_llm.on(
        lambda request: request.schema_name == "ReviewDecision",
        json.dumps(
            {
                "action": "finish",
                "checkpoint": None,
                "value": None,
                "rationale": "Retain the selected measured checkpoint before further deterioration",
                "evidence": ["event:2"],
                "expected_effect": "Retain the selected model",
                "verification_metric": "generation/accuracy",
            }
        ),
    )
    episode = training_agent.enqueue(
        execution.job,
        execution=execution,
        reason="review",
        request_key="finish-generation",
        evidence={"event:2": {"generation/accuracy": 0.8}},
    )
    result = training_agent.run(episode)
    assert result.state == "completed", result.error
    assert execution.controls.get().operation == "finish"


@pytest.mark.parametrize(
    "later", ["recovered", "regressing", "changed_population", "returned_population"]
)
def test_review_rechecks_its_development_evidence_before_intervening(later):
    execution = running()
    owner(execution.job)
    execution.configuration.update(max_steps=1000, monitoring={"max_checks": 20})
    execution.save(update_fields=["configuration"])

    def check(sequence, value, sample="a" * 64):
        return event(
            sequence,
            "validation",
            {
                "sample_fingerprint": sample,
                "configuration_revision": 0,
                "metrics": {"eval_loss": value},
                "coverage": {"complete": True, "expected": 10, "evaluated": 10},
            },
            step=(sequence - 1) * 50,
        )

    execution = training_execution.observe(
        execution,
        generation=1,
        events=[check(2, 0.5, "b" * 64)]
        + [check(i + 3, value) for i, value in enumerate([1.0, 0.8, 1.2, 1.3])],
    )
    episode = training_agent.claim(training_supervisor.inspect(execution))
    training_execution.observe(
        execution,
        generation=1,
        events=[
            check(
                7,
                0.7 if later == "recovered" else 1.4,
                "b" * 64
                if later == "returned_population"
                else "c" * 64
                if later == "changed_population"
                else "a" * 64,
            )
        ],
    )
    decision = training_agent.ReviewDecision(
        action="set_learning_rate",
        value=0.00005,
        rationale="Two comparable checks deteriorated",
        evidence=["event:6"],
        expected_effect="Reduce development loss",
        verification_metric="eval_loss",
    )
    if later == "regressing":
        training_agent.accept(episode, decision, {})
        verification = execution.controls.get().verification
        assert verification["reviewed_sequence"] == 6
        assert verification["after_sequence"] == 7
        assert verification["before"] == 1.4
    else:
        with pytest.raises(InputValidationError, match="review it before intervening"):
            training_agent.accept(episode, decision, {})
        assert not execution.controls.exists()
