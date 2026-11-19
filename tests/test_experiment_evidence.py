from copy import deepcopy

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError
from test_experiment_engine import flow
from test_training_campaigns import campaign_setup, proposal

from overbae.core.errors import InputValidationError
from overbae.models import Cell, NativeEvaluationPlan, ResearchAction
from overbae.services import (
    experiment_checkpoints,
    experiment_engine,
    experiment_execution,
    experiment_interfaces,
    experiment_reuse,
    experiment_settings,
    research,
    research_acceptance,
    research_agent,
    research_benchmarks,
    research_experiments,
    research_team,
    research_tools,
    training_campaigns,
)
from overbae.services.research_contract import Benchmark, Campaign, Finish

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("state-machines")]


def test_native_benchmark_scores_compare_all_models_and_reuse_exact_completed_evidence():
    experiment, user = flow()
    run = experiment_engine.start(experiment, user, revision=2, request_key="measure", budget={})
    action = research.claim(run.agents.get(parent__isnull=True), "measure", "benchmark", {})
    plan = NativeEvaluationPlan.objects.create(
        project=experiment.project,
        final_cell=Cell.objects.get(dataset__project=experiment.project),
        state="completed",
        request_key=f"research:{action.pk}",
        config={"purpose": "development", "research": {"assignment": str(run.pk)}},
        results={
            "participants": [{"key": name, "model": name} for name in ("base", "better")],
            "comparisons": {
                name: {
                    "raw": {
                        "candidate": {
                            "benchmarks": {
                                "cases": {
                                    "metrics": {"rougeL": {"mean": value}},
                                    "scored": 16,
                                    "expected": 16,
                                }
                            }
                        }
                    }
                }
                for name, value in (("base", 0.4), ("better", 0.6))
            },
            "completion": {"status": "complete"},
        },
    )
    research.complete(action, {"id": str(plan.pk)}, cost=0)
    action.refresh_from_db()
    binding = experiment_execution.observe(action)["outputs"]["scores"]
    selected = experiment_settings.compare(
        {"scores": [binding]}, {"metric": "/report/metrics/rougeL/mean", "direction": "maximize"}
    )["scores"]["selected"]
    assert selected["input"]["participant"]["key"] == "better"
    assert selected["value"] == 0.6
    assert experiment_reuse.retained(experiment.project, binding)
    altered = deepcopy(binding)
    altered["fingerprint"] = "f" * 64
    assert not experiment_reuse.retained(experiment.project, altered)
    altered = deepcopy(binding)
    altered["report"]["completion"]["status"] = "partial"
    assert not experiment_reuse.retained(experiment.project, altered)
    for report in altered["reports"]:
        report["report"]["completion"]["status"] = "partial"
    with pytest.raises(InputValidationError, match="complete evaluation coverage"):
        experiment_settings.compare(
            {"scores": [altered]},
            {"metric": "/report/metrics/rougeL/mean", "direction": "maximize"},
        )
    plan.state = "failed"
    plan.save(update_fields=["state"])
    assert not experiment_reuse.retained(experiment.project, binding)


def test_comparison_rejects_a_metric_absent_from_the_upstream_generation_protocol():
    document = {
        "nodes": [
            {
                "id": "measure",
                "kind": "evaluate",
                "config": {},
                "operation": {
                    "tool": "benchmark",
                    "arguments": {"operation": "run", "generation": {"kind": "rouge"}},
                },
            },
            {"id": "compare", "kind": "compare", "config": {"metric": "/report/rougeL"}},
        ],
        "edges": [
            {"source": "measure", "output": "scores", "target": "compare", "input": "scores"}
        ],
    }
    with pytest.raises(InputValidationError, match="per-participant ROUGE"):
        experiment_interfaces.validate(document)
    document["nodes"][-1]["config"]["metric"] = "/report/metrics/rougeL/mean"
    experiment_interfaces.validate(document)


def test_benchmark_observation_follows_child_flow_without_granting_control():
    experiment, user = flow()
    parent = research.create(
        experiment.project,
        user=user,
        request_key="benchmark-parent",
        objective="Review benchmark",
        task={"deliverable": "Verified comparison"},
        budget={},
    )
    lead = parent.agents.get(parent__isnull=True)
    controller = research.claim(lead, "flow", "experiment", {"operation": "run"})
    child = experiment_engine.start(
        experiment,
        user,
        revision=2,
        request_key="child",
        budget={},
        controller=controller,
    )
    plan = NativeEvaluationPlan.objects.create(
        project=experiment.project,
        final_cell=Cell.objects.get(dataset__project=experiment.project),
        config={
            "participants": [],
            "baseline": "base",
            "purpose": "development",
            "generation": {"max_tokens": 256, "temperature": 0},
            "research": {"assignment": str(child.pk)},
        },
        results={
            "participants": [{"key": "base", "model": "Qwen/Qwen3-0.6B"}],
            "comparisons": {
                "base": {
                    "raw": {
                        "candidate": {
                            "benchmarks": {
                                "cases": {
                                    "scored": 16,
                                    "expected": 16,
                                    "metrics": {"rougeL": {"mean": 0.4}},
                                }
                            },
                            "predictions_sha256": "a" * 64,
                        }
                    }
                }
            },
            "completion": {"status": "complete"},
        },
    )
    for agent in [lead, lead.children.get(role="evaluation")]:
        action = research.claim(agent, "inspect-benchmark", "benchmark", {})
        seen = research_benchmarks.invoke(
            action, Benchmark(operation="inspect", evaluation=plan.pk)
        )
        assert seen[0]["results"]["participants"][0]["benchmarks"]["cases"]["scored"] == 16
        assert seen[0]["results"]["participants"][0]["predictions_sha256"] == "a" * 64
        assert research_agent.evidence(agent)["benchmarks"][0]["id"] == str(plan.pk)
        facts = research_acceptance.facts(agent.assignment)
        assert len(facts["benchmarks"]) == 1
        assert facts["benchmarks"][0]["generation"] == {"max_tokens": 256, "temperature": 0}
        assert facts["benchmarks"][0]["id"] == str(plan.pk)
        with pytest.raises(InputValidationError):
            research_benchmarks.invoke(action, Benchmark(operation="stop", evaluation=plan.pk))
    child.specification["task"]["controller_action"] = "unrelated"
    child.save(update_fields=["specification"])
    assert research_acceptance.facts(parent)["benchmarks"] == []
    with pytest.raises(InputValidationError, match="owned"):
        research_benchmarks.invoke(action, Benchmark(operation="inspect", evaluation=plan.pk))


@pytest.fixture(autouse=True)
def checkpoint_schema():
    with experiment_checkpoints.store() as store:
        store.setup()


def retained_training(settings, tmp_path, *, controller=None):
    campaign, arguments = campaign_setup(settings, tmp_path)
    cells = [Cell.objects.get(pk=arguments[name]) for name in ("train_cell", "development_cell")]
    experiment = research_experiments.create(
        campaign.project,
        campaign.created_by,
        name="Retained training",
        objective="Train and review",
        cells=[cell.pk for cell in cells],
        request_key="retained",
    )
    document = deepcopy(experiment.revisions.get(number=1).document)
    document["nodes"] += [
        {
            "id": "model",
            "kind": "model",
            "title": "Candidate",
            "position": {"x": 0, "y": 200},
            "config": {"model": "Cloudflare/clef-flash"},
        },
        {
            "id": "train",
            "kind": "train",
            "title": "Training",
            "position": {"x": 400, "y": 0},
            "config": {"trial": {k: v for k, v in proposal().items() if k != "base_model"}},
            "operation": {
                "tool": "training",
                "arguments": {
                    "operation": "create",
                    "arguments": {
                        k: v
                        for k, v in arguments.items()
                        if k
                        not in {"request_key", "train_cell", "development_cell", "allowed_models"}
                    },
                },
            },
        },
    ]
    document["edges"] = [
        {"source": source, "target": "train", "output": output, "input": port}
        for source, output, port in [
            ("data_0", "data", "data"),
            ("data_1", "data", "development"),
            ("model", "model", "model"),
        ]
    ]
    document["outputs"] = {"candidate": {"node": "train", "port": "model"}}
    research_experiments.revise(
        experiment, expected_version=1, document=document, request_key="train"
    )
    run = experiment_engine.start(
        experiment,
        campaign.created_by,
        revision=2,
        request_key="first",
        budget={},
        controller=controller,
    )
    campaign.research_assignment = run
    campaign.save(update_fields=["research_assignment"])
    trial = training_campaigns.propose(campaign, proposal=proposal(), request_key="retained")
    trial.job.status = "succeeded"
    trial.job.result = {"checkpoint_selection": "1:20", "artifact_identity": "a" * 64}
    trial.job.save(update_fields=["status", "result"])
    trial.job.retained_checkpoints.create(
        key="1:20",
        attempt=1,
        step=20,
        state="available",
        identity="a" * 64,
        verification={"reload_verified": True},
    )
    trial.job.validation_runs.create(
        key="1:20",
        attempt=1,
        step=20,
        stream="development",
        state="completed",
        metrics={"eval_loss": 0.2},
        coverage={"expected": 4, "scored": 4},
        receipt_fingerprint="b" * 64,
    )
    campaign = training_campaigns.select(campaign, trial_id=trial.pk)
    evidence = training_campaigns.selection_evidence(trial, campaign.specification["metric"])
    binding = {
        "kind": "model",
        "model": trial.job.base_model,
        "job": str(trial.job_id),
        "campaign": str(campaign.pk),
        "checkpoint": evidence["checkpoint"],
        "fingerprint": evidence["checkpoint"]["identity"],
    }
    run.execution.nodes.filter(node="train").update(state="completed", outputs={"model": binding})
    experiment_engine.advance(run.pk)
    run.refresh_from_db()
    assert run.state == "completed", run.result
    return experiment, run, campaign


@pytest.mark.parametrize("changed", [None, "recipe", "checkpoint", "forced"])
def test_training_reuse_requires_unchanged_recipe_and_verified_checkpoint(
    settings, tmp_path, changed
):
    experiment, original, campaign = retained_training(settings, tmp_path)
    document = deepcopy(experiment.revisions.get(number=2).document)
    if changed == "recipe":
        document["nodes"][-1]["config"]["trial"]["hyperparameters"]["learning_rate"] = 0.0001
    if changed == "checkpoint":
        campaign.selected_trial.job.retained_checkpoints.update(state="deleted")
    research_experiments.revise(
        experiment, expected_version=2, document=document, request_key="repair"
    )
    replay = experiment_engine.start(
        experiment,
        original.created_by,
        revision=3,
        request_key="repair",
        reuse_run=original.pk,
        rerun_from=["train"] if changed == "forced" else [],
        budget={},
    )
    node = replay.execution.nodes.get(node="train")
    if changed:
        assert node.state == "pending"
        assert node.reused_from_id is None
    else:
        assert node.reused_from_id == original.execution.nodes.get(node="train").pk
        inspect = research.claim(
            replay.agents.get(parent__isnull=True),
            "inspect",
            "training",
            {"operation": "inspect", "campaign": str(campaign.pk)},
        )
        inspected = research_tools.training(inspect, Campaign.model_validate(inspect.arguments))
        assert inspected["campaign"]["id"] == str(campaign.pk)
        experiment_engine.advance(replay.pk)
        replay.refresh_from_db()
        assert replay.state == "completed"
        assert replay.result["outputs"] == original.result["outputs"]
        assert not replay.campaigns.exists()
        assert not ResearchAction.objects.filter(
            agent__assignment=replay, tool="training", arguments__operation="create"
        ).exists()


def test_review_follows_owned_flow_campaigns_but_not_unrelated_project_work(settings, tmp_path):
    experiment, run, campaign = retained_training(settings, tmp_path)
    parent = research.create(
        experiment.project,
        user=run.created_by,
        request_key="lead",
        objective="Review exact flow outputs",
        task={"deliverable": "Independent review"},
        budget={},
    )
    lead = parent.agents.get(parent__isnull=True)
    evaluator = lead.children.get(role="evaluation")
    receipt = research.claim(lead, "flow", "experiment", {"operation": "run"})
    request = Finish(
        outcome="unmet",
        summary="Review retained training",
        reviewed_campaigns=[campaign.pk],
        verification_verdict="insufficient",
    )
    review = research.claim(evaluator, "review", "finish", request.model_dump(mode="json"))
    assert not research_agent.evidence(evaluator)["campaigns"]
    with pytest.raises(InputValidationError):
        research_team.prepare_handoff(review, request)
    run.specification["task"].update(
        controller_assignment=str(parent.pk), controller_action=str(receipt.pk)
    )
    run.save(update_fields=["specification"])
    assert research_agent.evidence(evaluator)["campaigns"][0]["id"] == str(campaign.pk)
    observed = research_team.prepare_handoff(review, request)
    assert observed["verification"]["campaigns"][0]["id"] == str(campaign.pk)
    campaign.refresh_from_db()
    assert campaign.research_assignment_id == run.pk


def test_reused_checkpoint_is_revalidated_at_consumption(settings, tmp_path):
    experiment, original, campaign = retained_training(settings, tmp_path)
    replay = experiment_engine.start(
        experiment,
        original.created_by,
        revision=2,
        request_key="reuse",
        reuse_run=original.pk,
        budget={},
    )
    binding = replay.execution.nodes.get(node="train").outputs["model"]
    args = {"operation": "inspect", "campaign": str(campaign.pk)}
    experiment_execution.validate_native_bindings(replay, "training", args, {"model": binding})
    campaign.selected_trial.job.retained_checkpoints.update(state="deleted")
    with pytest.raises(InputValidationError, match="checkpoint"):
        experiment_execution.validate_native_bindings(replay, "training", args, {"model": binding})


def test_reused_campaign_does_not_grant_recipe_mutation(settings, tmp_path):
    experiment, original, campaign = retained_training(settings, tmp_path)
    replay = experiment_engine.start(
        experiment,
        original.created_by,
        revision=2,
        request_key="reuse",
        reuse_run=original.pk,
        budget={},
    )
    action = research.claim(
        replay.agents.get(parent__isnull=True),
        "mutate",
        "training",
        {"operation": "select", "campaign": str(campaign.pk)},
    )
    with pytest.raises(InputValidationError, match="read-only"):
        research_tools.training(action, Campaign.model_validate(action.arguments))


def test_qualification_requires_declared_development_selection_and_its_exact_model(
    settings, tmp_path
):
    experiment, original, campaign = retained_training(settings, tmp_path)
    document = deepcopy(experiment.revisions.get(number=2).document)
    document["nodes"] += [
        {
            "id": "development",
            "kind": "evaluate",
            "title": "Development",
            "position": {"x": 600, "y": 0},
            "config": {},
            "operation": {"tool": "training", "arguments": {"operation": "inspect"}},
        },
        {
            "id": "select",
            "kind": "compare",
            "title": "Select",
            "position": {"x": 800, "y": 0},
            "config": {"metric": "/report/eval_loss", "direction": "minimize"},
        },
        {
            "id": "final",
            "kind": "qualify",
            "title": "Qualify",
            "position": {"x": 1000, "y": 0},
            "config": {},
            "operation": {"tool": "training", "arguments": {"operation": "qualify"}},
        },
    ]
    document["edges"] += [
        {"source": "train", "target": "development", "output": "model", "input": "model"},
        {"source": "development", "target": "select", "output": "scores", "input": "scores"},
        {"source": "train", "target": "final", "output": "model", "input": "model"},
    ]
    with pytest.raises(InputValidationError, match="qualification must depend"):
        experiment_interfaces.validate(document, executable=True)
    document["edges"][-1]["source"] = "select"
    experiment_interfaces.validate(document, executable=True)
    binding = original.result["outputs"]["candidate"]
    measured = {
        "kind": "scores",
        "phase": "development",
        "data": str(campaign.selected_trial.job.validation_cell_id),
        "protocol": "verified-protocol",
        "report": {"eval_loss": 0.2, "completion": {"status": "complete"}},
        "model": binding,
    }
    selected = experiment_settings.compare({"scores": [measured]}, document["nodes"][-2]["config"])
    assert selected["model"] == binding
    assert selected["scores"]["selected"]["input"] == measured


def test_execution_contract_omits_money_allocations_and_preserves_timeouts(settings, tmp_path):
    experiment, original, _ = retained_training(settings, tmp_path)
    parent = research.create(
        experiment.project,
        user=original.created_by,
        request_key="limits",
        objective="Plan within available resources",
        task={"deliverable": "Comparison"},
        budget={},
    )
    lead = parent.agents.get(parent__isnull=True)
    research.claim(lead, "admitted-work", "workspace", {}, reservation=5)
    schema = next(
        item["function"]["parameters"]
        for item in research_agent.definitions(lead)
        if item["function"]["name"] == "experiment"
    )
    validator = Draft202012Validator(schema)
    assert "max_cost_usd" not in schema["properties"]
    assert not validator.is_valid({"operation": "run", "revision": 1, "max_seconds": 0})
    assert validator.is_valid({"operation": "run", "revision": 1, "max_seconds": 60})
    assert validator.is_valid({"operation": "inspect"})


@pytest.mark.parametrize("key", ["model_1", "Model", "prepare", "valid-model"])
def test_benchmark_participant_constraints_are_available_before_execution(key):
    request = {
        "operation": "run",
        "participants": [{"key": key, "name": "Candidate", "kind": "foundation", "model": "model"}],
        "baseline": key,
    }
    advertised = Draft202012Validator(Benchmark.model_json_schema())
    if key == "valid-model":
        assert advertised.is_valid(request)
        assert Benchmark.model_validate(request).participants[0].key == key
    else:
        assert not advertised.is_valid(request)
        with pytest.raises(ValidationError):
            Benchmark.model_validate(request)


@pytest.mark.parametrize("model", [None, "selected", "different"])
def test_explicit_benchmark_participants_do_not_require_an_optional_model_edge(model):
    args = {"operation": "run", "participants": [{"kind": "foundation", "model": "selected"}]}
    inputs = {"model": {"model": model}} if model else {}
    if model == "different":
        with pytest.raises(InputValidationError, match="connected model"):
            experiment_execution.validate_native_bindings(None, "benchmark", args, inputs)
    else:
        experiment_execution.validate_native_bindings(None, "benchmark", args, inputs)


def test_native_benchmark_catalog_is_available_before_planning_and_every_model_is_admissible():
    from test_research_experiments import setup_experiment, start

    from overbae.services.decision_providers import qualify_participants

    experiment, user, _ = setup_experiment()
    work = start(experiment, user)
    lead = work.agents.get(parent__isnull=True)
    schema = next(
        t["function"]["parameters"]
        for t in research_agent.definitions(lead)
        if t["function"]["name"] == "benchmark"
    )
    assert Draft202012Validator(schema).is_valid({"operation": "catalog"})
    assert not Draft202012Validator(schema).is_valid({"operation": "run"})
    action = research.claim(lead, "native-catalog", "benchmark", {"operation": "catalog"})
    options = research_tools.invoke(action)["models"]
    assert len(options) >= 4
    assert options == sorted(options, key=lambda item: (item["parameters_b"], item["model"]))
    for option in options:
        assert (
            qualify_participants(
                work.project,
                [
                    {
                        "key": "candidate",
                        "name": option["name"],
                        "kind": "foundation",
                        "model": option["model"],
                    }
                ],
                tool_calls=True,
            )[0]["model"]
            == option["model"]
        )
