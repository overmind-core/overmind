import json
from copy import deepcopy
from unittest.mock import patch

import pytest
from test_experiment_engine import admit_node
from test_research_experiments import semantics_verdict
from test_training_campaigns import campaign_setup

from overbae.core.errors import InputValidationError
from overbae.models import TrainingProgram
from overbae.services import (
    experiment_execution,
    experiment_training,
    native_training,
    research_evidence,
    research_experiments,
    training_agent,
    training_campaigns,
    training_execution,
    training_provider,
)
from overbae.tasks.training_campaigns import advance as advance_campaign

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


@pytest.mark.parametrize("verified", [False, True])
def test_single_trial_returns_published_model_without_claiming_measured_selection(
    settings, tmp_path, fake_llm, verified
):
    _, _, run, receipt = authored_flow(settings, tmp_path, fake_llm)
    action = receipt.action
    campaign = run.campaigns.get(pk=action.result["id"])
    node = next(item for item in receipt.scope.document["nodes"] if item["id"] == "train")
    with patch("overbae.tasks.training_campaigns.advance.delay"):
        experiment_training.advance(action, node)
    trial = campaign.trials.get()
    job = trial.job
    job.status = "succeeded"
    job.result = {"checkpoint_selection": "1:8", "artifact_identity": "b" * 64}
    job.save(update_fields=["status", "result"])
    checkpoint = job.retained_checkpoints.create(
        key="1:8",
        attempt=1,
        step=8,
        state="available",
        identity="a" * 64,
        verification={"reload_verified": verified},
    )
    assert not training_campaigns.selection_evidence(trial, "eval_loss")["eligible"]
    with patch("overbae.tasks.training_campaigns.advance.delay"):
        result = experiment_training.advance(action, node)
    if verified:
        assert result["state"] == "completed", result
        assert result["outputs"]["model"]["job"] == str(job.pk)
        assert result["outputs"]["model"]["fingerprint"] == checkpoint.identity
        binding = result["outputs"]["model"]
        assert research_evidence.verified_model(run.project, binding)
        assert not research_evidence.verified_model(
            run.project, {**binding, "fingerprint": "c" * 64}
        )
        experiment_execution.validate_native_bindings(
            run,
            "benchmark",
            {"operation": "run", "participants": [{"kind": "trained", "job": str(job.pk)}]},
            {"model": binding},
        )
        with pytest.raises(InputValidationError, match="selected candidate"):
            experiment_execution.validate_native_bindings(
                run,
                "training",
                {"operation": "qualify", "campaign": str(campaign.pk)},
                {"model": binding},
            )
    else:
        assert result["state"] == "failed", result
        assert not result["outputs"]
    campaign.refresh_from_db()
    assert campaign.selected_trial_id is None
    assert campaign.trials.count() == 1
    campaign.specification["budget"]["max_decisions"] = 0
    campaign.save(update_fields=["specification"])
    advance_campaign(str(campaign.pk))
    campaign.refresh_from_db()
    assert campaign.state == "exhausted"
    assert not training_campaigns.pending_work([run.pk])
    assert campaign.trials.count() == 1
    assert experiment_training.advance(action, node) == result


def authored_flow(settings, tmp_path, fake_llm, *, explicit_program=True, mismatched_runtime=False):
    fake_llm.on(lambda request: bool(request.schema), semantics_verdict("pass"))
    campaign, values = campaign_setup(settings, tmp_path)
    values["budget"] = {**values["budget"], "max_trials": 1, "max_concurrent_trials": 1}
    experiment = research_experiments.create(
        campaign.project,
        campaign.created_by,
        name="Connected training program",
        objective="Execute the authored training recipe",
        cells=[values[key] for key in ("train_cell", "development_cell")],
        request_key="program-flow",
    )
    document = deepcopy(experiment.revisions.get(number=1).document)
    document["nodes"] += [
        {
            "id": "program",
            "kind": "program",
            "title": "Authored implementation",
            "position": {"x": 0, "y": 200},
            "config": {
                "files": {"train.py": "from training_runtime import train\ntrain()\n"},
                "manifest": {
                    "entrypoint": "train.py",
                    "runtime": {"release": "wrong"} if mismatched_runtime else campaign.runtime,
                    "objective": "decision",
                    "controls": ["stop", "checkpoint", "evaluate"],
                    "parameters": {},
                },
            },
        },
        {
            "id": "train",
            "kind": "train",
            "title": "Retained implementation",
            "position": {"x": 300, "y": 0},
            "config": {
                "model": {"model": "Cloudflare/clef-flash"},
                "trial": {
                    "name": "Retained implementation",
                    "rationale": "Use the exact authored implementation",
                    "implementation": "Preserve the native runtime and reproducible recipe",
                    "procedure": "authored",
                    "hyperparameters": {},
                    "max_seconds": 300,
                },
            },
            "operation": {
                "tool": "training",
                "arguments": {
                    "operation": "create",
                    "arguments": {
                        key: value
                        for key, value in values.items()
                        if key
                        not in {"request_key", "train_cell", "development_cell", "allowed_models"}
                    },
                },
            },
        },
    ]
    document["edges"] = [
        {"source": source, "output": port, "target": "train", "input": target}
        for source, port, target in (
            ("data_0", "data", "data"),
            ("data_1", "data", "development"),
            ("program", "program", "program"),
        )
    ]
    if not explicit_program:
        document["nodes"] = [node for node in document["nodes"] if node["id"] != "program"]
        document["edges"] = [edge for edge in document["edges"] if edge["source"] != "program"]
    document["outputs"] = {"model": {"node": "train", "port": "model"}}
    revision = research_experiments.revise(
        experiment, expected_version=1, document=document, request_key="authored"
    )
    run, receipt = admit_node(
        experiment, campaign.created_by, revision=revision.number, node="train"
    )
    return experiment, revision, run, receipt


@pytest.mark.parametrize("mismatched_runtime", [False, True])
def test_connected_program_is_retained_once_and_bound_to_the_exact_campaign(
    settings, tmp_path, mismatched_runtime, fake_llm, fake_modal, sft
):
    experiment, revision, run, receipt = authored_flow(
        settings, tmp_path, fake_llm, mismatched_runtime=mismatched_runtime
    )
    action = receipt.action
    campaign = run.campaigns.get(pk=action.result["id"])
    node = next(node for node in receipt.scope.document["nodes"] if node["id"] == "train")
    if mismatched_runtime:
        with pytest.raises(InputValidationError, match="different training runtime"):
            experiment_training.advance(action, node)
        assert not campaign.trials.exists()
        assert not TrainingProgram.objects.exists()
        return
    with patch("overbae.tasks.training_campaigns.advance.delay"):
        first = experiment_training.advance(action, node)
        second = experiment_training.advance(action, node)
    assert first["outputs"] == second["outputs"] == {}
    trial = campaign.trials.get()
    program = TrainingProgram.objects.get()
    assert program.context_id == campaign.context_id
    assert program.files == action.experiment_inputs["program"]["files"]
    assert trial.proposal["program"] == str(program.pk)
    assert trial.proposal["procedure"] == "authored"
    execution = training_execution.begin(
        trial.job,
        program=program,
        context=program.context,
        request_key="saved-program-provider-intent",
        configuration=trial.job.hyperparameters,
        limits=trial.job.hyperparameters["execution_limits"],
    )
    arguments = {
        "run_id": str(trial.job_id),
        "engine_environment": {
            "UNSLOTH_IMAGE": "default",
            "BASE_MODEL_PATH": "/weights/.base_models/fixture",
        },
        "gpu_type": "H100",
        "gpu_count": 1,
    }
    staged = training_provider.stage(execution, **arguments)
    contract = json.loads(fake_modal.files[f"{staged['volume']}:execution.json"])
    assert contract["identity"] == program.fingerprint
    assert (
        fake_modal.files[f"{staged['volume']}:program/train.py"].decode()
        == program.files["train.py"]
    )
    changed = deepcopy(revision.document)
    next(node for node in changed["nodes"] if node["id"] == "program")["config"]["files"] = {
        "train.py": "print('next revision')\n"
    }
    research_experiments.revise(
        experiment, expected_version=revision.number, document=changed, request_key="next-program"
    )
    restaged = training_provider.stage(execution, **arguments)
    assert restaged["contract"] == staged["contract"]
    assert (
        fake_modal.files[f"{restaged['volume']}:program/train.py"].decode()
        == program.files["train.py"]
    )
    program.refresh_from_db()
    assert program.files == action.experiment_inputs["program"]["files"]


@pytest.mark.covers("lineage")
@pytest.mark.parametrize("explicit_program", [False, True])
def test_authored_flow_recovery_respects_its_admitted_program(
    settings, tmp_path, fake_llm, fake_modal, sft, explicit_program
):
    experiment, revision, run, receipt = authored_flow(
        settings, tmp_path, fake_llm, explicit_program=explicit_program
    )
    action = receipt.action
    campaign = run.campaigns.get(pk=action.result["id"])
    node = next(node for node in receipt.scope.document["nodes"] if node["id"] == "train")
    with patch("overbae.tasks.training_campaigns.advance.delay"):
        experiment_training.advance(action, node)
    trial = campaign.trials.get()
    job = trial.job

    def proposal(source, evidence):
        return json.dumps(
            {
                "rationale": "Preserve the admitted procedure and frozen recipe",
                "evidence": evidence,
                "files": [{"path": "train.py", "source": source}],
                "entrypoint": "train.py",
                "controls": ["stop", "checkpoint", "evaluate"],
                "checks": ["Run isolated optimizer qualification"],
                "parameters": {},
            }
        )

    program = native_training.author(job)
    if not explicit_program:
        assert program is None
        setup = job.agent_runs.get(reason="setup")
        fake_llm.on(
            lambda request: request.schema_name == "ProgramProposal",
            proposal("from training_runtime import train\ntrain()\n", [f"training_run:{job.pk}"]),
        )
        assert training_agent.run(setup).state == "completed"
        program = native_training.author(job)
    original = program.fingerprint
    execution = training_execution.begin(
        job,
        program=program,
        context=program.context,
        request_key="program-recovery",
        configuration=job.hyperparameters,
        limits=job.hyperparameters["execution_limits"],
    )
    staged = training_provider.stage(
        execution,
        run_id=str(job.pk),
        engine_environment={
            "UNSLOTH_IMAGE": "default",
            "BASE_MODEL_PATH": "/weights/.base_models/fixture",
        },
        gpu_type="H100",
        gpu_count=1,
    )
    provider_id = training_provider.launch(execution, staged)
    execution.refresh_from_db()
    sandbox = fake_modal.sandboxes[provider_id]
    sft.emit(
        sandbox,
        "qualification",
        {
            "identity": execution.qualification["identity"],
            "state": "failed",
            "error": "The program import failed before optimizer startup",
            "evidence": {"import_error": "train is unavailable"},
        },
    )
    sft.emit(sandbox, "state", {"state": "failed", "error": "Program import failed"})
    fake_modal.files[f"{staged['volume']}:stdout.log"] = b"ImportError: train is unavailable"
    sandbox.exit_code = 1
    execution = training_provider.poll(execution)
    assert execution.state == "failed" and execution.submission["exit_confirmed_at"]
    assert not execution.observations.filter(kind="metrics").exists()
    assert training_provider.remaining_allowance(job)["max_seconds"] >= 60
    calls = len(fake_llm.requests)
    programs = set(TrainingProgram.objects.values_list("pk", flat=True))
    fake_llm.on(
        lambda request: request.schema_name == "ProgramProposal",
        proposal("from training_runtime.engine import train\ntrain()\n", ["qualification_failure"]),
    )
    snapshot = native_training.poll(f"training:{execution.pk}")
    if explicit_program:
        assert snapshot.state == "failed"
        assert not job.agent_runs.filter(reason="repair").exists()
        queued = training_agent.enqueue(
            job,
            execution=execution,
            reason="repair",
            request_key=f"repair:{execution.pk}",
            evidence={"qualification_failure": execution.qualification},
        )
        assert training_agent.run(queued) is None
        queued.refresh_from_db()
        assert queued.state == "cancelled" and queued.result["model_call_not_started"]
        assert len(fake_llm.requests) == calls
        assert set(TrainingProgram.objects.values_list("pk", flat=True)) == programs
        assert native_training.recover_execution(execution) == (None, False)
        assert job.executions.count() == len(fake_modal.sandboxes) == 1
        assert trial.proposal["program"] == str(program.pk)
        assert program.files == action.experiment_inputs["program"]["files"]
    else:
        assert snapshot.state == "running" and snapshot.phase == "reviewing_recovery"
        repair = job.agent_runs.get(reason="repair")
        assert training_agent.run(repair).state == "completed"
        successor, waiting = native_training.recover_execution(execution)
        assert not waiting and successor.program.fingerprint != original
        assert successor.generation == 2 and successor.qualification["state"] == "pending"
        assert job.executions.count() == len(fake_modal.sandboxes) == 2
        assert len(fake_llm.requests) == calls + 1
    experiment.refresh_from_db()
    assert experiment.version == revision.number
    assert job.executions.get(generation=1).program.fingerprint == original


def test_agent_training_contracts_do_not_request_money_allocations():
    from overbae.services import experiment_compiler
    from overbae.services.training_campaign_contract import ResearchCampaignDecision

    contracts = experiment_compiler.authoring_contract()
    train = next(item for item in contracts if item["kind"] == "train")
    advertised = json.dumps([train, ResearchCampaignDecision.model_json_schema()])
    assert "max_cost_usd" not in advertised
    assert "allocation_usd" not in advertised
    assert "evaluation_reserve_usd" not in advertised
    assert "max_seconds" in advertised
