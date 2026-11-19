import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from jsonschema import ValidationError, validate
from test_training_execution import event, execution_setup, running

from modal_shared.training_release import identity
from overbae.core.errors import InputValidationError
from overbae.models import User
from overbae.services import native_training, training_agent, training_execution

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


def owner(job):
    job.triggered_by = User.objects.create_user(email="training-agent@example.test")
    job.save(update_fields=["triggered_by"])


def test_context_keeps_task_contract_and_links_without_repeating_telemetry():
    snapshot = SimpleNamespace(
        pk="snapshot",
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
