from copy import deepcopy

import pytest
from test_research_experiments import invoke, setup_experiment, start
from test_training_campaigns import campaign_setup

from overbae.core.errors import InputValidationError
from overbae.models import (
    Cell,
    ExperimentExecution,
    ExperimentNodeExecution,
    ExperimentScope,
    FinetuningJob,
    NativeEvaluationPlan,
)
from overbae.services import (
    experiment_conversation,
    experiment_engine,
    experiment_execution,
    experiment_preflight,
    research,
    research_experiments,
)
from overbae.services.datasets import land
from overbae.services.decision_providers import qualify_participants

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


def training_document(experiment, *, allocated=3):
    document = deepcopy(experiment.revisions.get(number=1).document)
    document["nodes"].extend(
        [
            {
                "id": "train",
                "kind": "train",
                "title": "Train Qwen",
                "position": {"x": 300, "y": 0},
                "config": {
                    "model": {"model": "Qwen/Qwen2.5-0.5B-Instruct"},
                    "trial": {
                        "name": "Candidate",
                        "hyperparameters": {},
                        "rationale": "Test adaptation",
                        "allocation_usd": allocated,
                        "max_seconds": 600,
                    },
                },
                "operation": {
                    "tool": "training",
                    "arguments": {
                        "operation": "create",
                        "arguments": {
                            "task": "Classify the supplied cases",
                            "metric": "/eval_loss",
                            "direction": "minimize",
                            "budget": {
                                "max_cost_usd": 4,
                                "evaluation_reserve_usd": 1,
                                "max_seconds": 1800,
                                "max_trials": 1,
                                "max_decisions": 1,
                            },
                        },
                    },
                },
            },
            {
                "id": "benchmark",
                "kind": "evaluate",
                "title": "Compare Qwen",
                "config": {},
                "position": {"x": 600, "y": 0},
                "operation": {
                    "tool": "benchmark",
                    "arguments": {
                        "operation": "run",
                        "baseline": "base",
                        "participants": [
                            {
                                "key": "base",
                                "name": "Base Qwen",
                                "kind": "foundation",
                                "model": "Qwen/Qwen2.5-0.5B-Instruct",
                            },
                        ],
                    },
                },
            },
        ]
    )
    document["edges"] = [
        {"source": "data_0", "output": "data", "target": "train", "input": "data"},
        {"source": "data_0", "output": "data", "target": "train", "input": "development"},
        {"source": "data_0", "output": "data", "target": "benchmark", "input": "data"},
        {"source": "train", "output": "model", "target": "benchmark", "input": "model"},
    ]
    document["outputs"] = {"comparison": {"node": "benchmark", "port": "scores"}}
    return document


def test_drafting_reports_configuration_and_input_errors_together_before_execution():
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    document = training_document(experiment)
    document["nodes"][-2]["config"]["trial"]["hyperparameters"]["batch_size"] = 3
    result = invoke(run, "plan", revision=1, document=document)
    assert not result["validation"]["ready"]
    errors = "\n".join(result["validation"]["errors"])
    assert "power of two" in errors
    assert "benchmark:" in errors and str(dataset.active_cell.pk) in errors
    assert not run.campaigns.exists()
    assert not NativeEvaluationPlan.objects.exists()
    assert experiment.revisions.get(number=result["revision"]).document["nodes"]


@pytest.mark.parametrize("named", [False, True])
def test_future_checkpoint_binds_once_with_the_baseline_preserved(named):
    experiment, _, dataset = setup_experiment()
    land.land_rows(
        dataset,
        [
            {
                "input": {
                    "decision": {
                        "state": "observed",
                        "question": "Choose",
                        "kind": "choice",
                        "options": ["yes", "no"],
                    }
                },
                "expected_output": {"probabilities": [1, 0]},
            }
        ],
    )
    dataset.refresh_from_db()
    document = training_document(experiment)
    document["nodes"][0]["config"] = {
        "cell": str(dataset.active_cell.pk),
        "fingerprint": dataset.active_cell.fingerprint,
    }
    benchmark = document["nodes"][-1]
    if named:
        benchmark["operation"]["arguments"]["participants"].append(
            {"key": "tuned", "name": "Tuned Qwen", "kind": "trained"}
        )

    document = research_experiments.validate_document(experiment.project, document)
    assert experiment_preflight.readiness(experiment.project, document) == {
        "ready": True,
        "errors": [],
    }
    job = FinetuningJob.objects.create(
        project=experiment.project,
        dataset=dataset,
        base_model="Qwen/Qwen2.5-0.5B-Instruct",
        hyperparameters={"objective": "decision_cross_entropy"},
    )
    inputs = {
        "data": {"cell": str(dataset.active_cell.pk)},
        "model": {"model": job.base_model, "job": str(job.pk)},
    }
    args = experiment_execution.arguments(benchmark, inputs)
    selected = qualify_participants(experiment.project, args["participants"])
    assert args["baseline"] == "base"
    assert len(selected) == 2
    assert selected[1]["job"] == str(job.pk)
    assert selected[1]["key"] == ("tuned" if named else "candidate")
    repeated = experiment_execution.arguments(
        {**benchmark, "operation": {"tool": "benchmark", "arguments": args}}, inputs
    )
    assert repeated == args
    with pytest.raises(InputValidationError, match="connected model output"):
        experiment_preflight.validate(
            experiment.project,
            {
                **document,
                "edges": [e for e in document["edges"] if e["input"] != "model"],
                "nodes": [
                    *document["nodes"][:-1],
                    {
                        **benchmark,
                        "operation": {
                            "tool": "benchmark",
                            "arguments": {
                                **benchmark["operation"]["arguments"],
                                "participants": [
                                    {"key": "tuned", "kind": "trained", "name": "Unbound"}
                                ],
                                "baseline": "tuned",
                            },
                        },
                    },
                ],
            },
        )


@pytest.mark.parametrize("retained", [False, True])
def test_invalid_native_monitoring_is_reported_without_repeating_admission(
    settings, tmp_path, retained
):
    campaign, values = campaign_setup(settings, tmp_path)
    experiment = research_experiments.create(
        campaign.project,
        campaign.created_by,
        name="Native training",
        objective="Train a decision model",
        cells=[values["train_cell"], values["development_cell"]],
        request_key="native",
    )
    document = training_document(experiment)
    document["nodes"] = [document["nodes"][0], document["nodes"][-2]]
    node = document["nodes"][-1]
    node["config"]["model"] = {"model": "Cloudflare/clef-flash"}
    node["config"]["trial"]["hyperparameters"] = {
        "monitoring": {"generation": {"kind": "classification", "labels": ["yes", "no"]}}
    }
    document["nodes"].append(
        {
            "id": "development",
            "kind": "data",
            "title": "Development",
            "position": {"x": 0, "y": 200},
            "config": {
                "cell": values["development_cell"],
                "fingerprint": campaign.specification["inputs"]["development"]["fingerprint"],
            },
        }
    )
    document["edges"] = [
        {"source": "data_0", "output": "data", "target": "train", "input": "data"},
        {"source": "development", "output": "data", "target": "train", "input": "development"},
    ]
    document["outputs"] = {"model": {"node": "train", "port": "model"}}
    run = start(experiment, campaign.created_by)
    if not retained:
        result = invoke(run, "plan", revision=1, document=document)
        assert not result["validation"]["ready"]
        assert "probability metrics" in " ".join(result["validation"]["errors"])
        assert not run.campaigns.exists()
        return

    # Replay a waiting receipt admitted before objective-aware draft validation.
    execution = ExperimentExecution.objects.create(
        assignment=run,
        revision=experiment.revisions.get(number=1),
        document=document,
        fingerprint="retained",
    )
    scope = ExperimentScope.objects.create(
        execution=execution,
        document={
            "nodes": [node],
            "edges": [],
            "outputs": document["outputs"],
            "parameters": {},
        },
    )
    campaign.research_assignment = run
    campaign.save(update_fields=["research_assignment"])
    action = research.claim(
        run.agents.get(parent__isnull=True), "retained-create", "training", {"operation": "create"}
    )
    action.experiment_inputs = {"model": node["config"]["model"]}
    action.save(update_fields=["experiment_inputs"])
    research.complete(action, {"id": str(campaign.pk)}, cost=0)
    receipt = ExperimentNodeExecution.objects.create(
        execution=execution,
        scope=scope,
        node="train",
        identity="retained",
        state="waiting",
        action=action,
    )
    activity = next(
        item
        for item in experiment_conversation.conversation(experiment)
        if item["id"] == f"{run.pk}:{receipt.pk}"
    )
    assert activity["status"] == "preparing"
    for _ in range(2):
        assert experiment_engine.inspect_scope(scope) == []
    receipt.refresh_from_db()
    assert receipt.state == "failed"
    assert "probability metrics" in receipt.error
    assert not campaign.trials.exists()
    assert not FinetuningJob.objects.exists()


def test_resolved_training_inputs_apply_the_same_monitoring_contract_before_claim(
    settings, tmp_path
):
    campaign, values = campaign_setup(settings, tmp_path)
    experiment = research_experiments.create(
        campaign.project,
        campaign.created_by,
        name="Resolved training",
        objective="Train a decision model",
        cells=[values["train_cell"], values["development_cell"]],
        request_key="resolved-training",
    )
    node = training_document(experiment)["nodes"][-2]
    node["config"]["model"] = {"model": "Cloudflare/clef-flash"}
    node["config"]["trial"]["hyperparameters"] = {
        "monitoring": {"generation": {"kind": "classification", "labels": ["yes", "no"]}}
    }
    run = start(experiment, campaign.created_by)
    lead = run.agents.get(parent__isnull=True)
    inputs = {
        port: experiment_execution.cell_output(Cell.objects.get(pk=values[key]))
        for port, key in [("data", "train_cell"), ("development", "development_cell")]
    }
    inputs["model"] = {"kind": "model", "model": "Cloudflare/clef-flash"}
    with pytest.raises(InputValidationError, match="probability metrics"):
        experiment_execution.submit(
            lead, experiment.revisions.get(number=1), node, inputs, key="resolved-submit"
        )
    assert not lead.actions.filter(request_key="resolved-submit").exists()
    assert not run.campaigns.exists()
    assert not FinetuningJob.objects.exists()
