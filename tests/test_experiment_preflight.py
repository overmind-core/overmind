from copy import deepcopy

import pytest
from test_experiment_engine import admit_node
from test_experiment_preparation import experiment_on, passengers
from test_research_experiments import invoke, save, setup_experiment, start
from test_training_campaigns import campaign_setup
from test_transform_spec import SPEC

from overbae.core.errors import InputValidationError
from overbae.models import (
    Cell,
    ExperimentNodeExecution,
    FinetuningJob,
    NativeEvaluationPlan,
)
from overbae.services import (
    experiment_conversation,
    experiment_engine,
    experiment_execution,
    experiment_preflight,
    research_experiments,
    research_science,
)
from overbae.services.datasets import land, partition_plans
from overbae.services.decision_providers import qualify_participants

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


@pytest.fixture(autouse=True)
def openrouter(fake_llm):
    fake_llm.catalog_payload = [
        {
            "id": "openai/gpt-4o",
            "name": "GPT-4o",
            "supported_parameters": ["logprobs", "top_logprobs"],
            "pricing": {"prompt": "0.000001", "completion": "0.000002"},
            "architecture": {"modality": "text->text"},
        }
    ]
    return fake_llm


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
                    "model": {"model": "Qwen/Qwen3.5-0.8B"},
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
                                "max_concurrent_trials": 1,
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
                                "name": "GPT-4o",
                                "kind": "external",
                                "model": "openai/gpt-4o",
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
    revision = save(run, document)
    result = invoke(run, "inspect")
    assert not result["ready"] and result["revision"] == revision
    errors = "\n".join(result["issues"])
    assert "power of two" in errors
    assert "benchmark:" in errors and str(dataset.active_cell.pk) in errors
    assert not run.campaigns.exists()
    assert not NativeEvaluationPlan.objects.exists()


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
                # The same version feeds the train stage, which reads conversations.
                "messages": [
                    {"role": "user", "content": "Choose"},
                    {"role": "assistant", "content": "yes"},
                ],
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
        base_model="Qwen/Qwen3.5-0.8B",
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
    settings, tmp_path, retained, fake_llm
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
    if not retained:
        run = start(experiment, campaign.created_by)
        save(run, document)
        result = invoke(run, "inspect")
        assert not result["ready"]
        assert "probability metrics" in " ".join(result["issues"])
        assert not run.campaigns.exists()
        return

    node["config"]["trial"]["hyperparameters"] = {}
    revision = research_experiments.revise(
        experiment, expected_version=1, document=document, request_key="admit-training"
    )
    run, receipt = admit_node(
        experiment, campaign.created_by, revision=revision.number, node="train"
    )
    scope = receipt.scope
    campaign = run.campaigns.get(pk=receipt.action.result["id"])
    # A retained campaign can predate objective-aware recipe validation.
    campaign.specification["defaults"]["monitoring"] = {
        "generation": {"kind": "classification", "labels": ["yes", "no"]}
    }
    campaign.save(update_fields=["specification"])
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
    scope.document["nodes"].append({"id": "qualify", "kind": "qualify", "config": {}})
    scope.document["edges"].append(
        {"source": "train", "output": "model", "target": "qualify", "input": "model"}
    )
    scope.save(update_fields=["document"])
    dependent = ExperimentNodeExecution.objects.create(
        execution=receipt.execution, scope=scope, node="qualify", identity="blocked-qualification"
    )
    assert research_science.pending(run, dependent)
    experiment_engine.inspect_scope(scope)
    dependent.refresh_from_db()
    assert dependent.state == "cancelled"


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


def test_retained_final_partition_can_bind_training_without_a_read_restriction():
    experiment, _, dataset = setup_experiment()
    plan = partition_plans.request_plan(
        experiment.project,
        name="Retained split",
        request_key="retained-split",
        source_cell=dataset.active_cell,
        recipe={"seed": 7, "fractions": {"train": 0.6, "development": 0.2, "final": 0.2}},
    )
    partition_plans.build(plan.pk)
    cells = {member.role: member.cell for member in plan.members.select_related("cell__dataset")}
    inputs = {
        port: experiment_execution.cell_output(cells[role])
        for port, role in [("data", "train"), ("development", "development"), ("final", "final")]
    }
    inputs["model"] = {"kind": "model", "model": "Cloudflare/clef-flash"}
    node = {"operation": {"tool": "training", "arguments": {"operation": "create"}}}
    arguments = experiment_execution.arguments(node, inputs)
    assert arguments["arguments"]["final_cell"] == str(cells["final"].pk)
    assert not inputs["data"]["sealed"]
    inputs["final"] = inputs["data"]
    with pytest.raises(InputValidationError, match="final|Final"):
        experiment_execution.arguments(node, inputs)


@pytest.mark.parametrize(
    ("defaults", "recipe", "ready"),
    [
        ({}, {"monitoring": {"initial": False}}, False),
        ({}, {"pre_training_baseline": False}, True),
        ({"monitoring": {"initial": False}}, {"pre_training_baseline": True}, False),
    ],
)
def test_fresh_decision_preparation_validates_training_recipe_before_execution(
    defaults, recipe, ready
):
    dataset, user = passengers()
    experiment = experiment_on(dataset, user)
    run = start(experiment, user)
    assert invoke(
        run,
        "stage",
        id="prepare",
        kind="transform",
        inputs={"data": "data_0"},
        settings={"spec": SPEC},
    )["ready"]
    assert invoke(run, "stage", id="split", kind="split", inputs={"data": "prepare"})["ready"]
    result = invoke(
        run,
        "stage",
        id="train",
        kind="train",
        inputs={"data": "split.train", "development": "split.development"},
        settings={
            "model": "OvermindLab/qwen-3.5-0.8B-decision",
            "task": "Predict survival from passenger features",
            "defaults": defaults,
            "hyperparameters": recipe,
        },
    )
    assert result["ready"] is ready, result["issues"]
    if not ready:
        assert any("pre_training_baseline" in issue for issue in result["issues"])
    assert not run.campaigns.exists()
    assert not FinetuningJob.objects.filter(project=run.project).exists()
