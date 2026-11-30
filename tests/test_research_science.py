import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta
from threading import Event
from unittest.mock import patch

import modal
import pytest
from django.db import close_old_connections, connection, transaction
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient
from test_execution_settlement import HeldResponse, final_response, in_worker
from test_experiment_engine import (
    flow,
    investigating,
    measured_flow,
    parent_flow,
    ready,
    staged_scope,
)
from test_experiment_packages import package_flow
from test_native_evaluation_recovery import answer
from test_research_experiments import invoke, selected_campaign, setup_experiment, start
from test_research_request_edits import reviewer
from test_research_triggers import payload, settings_for, terminal
from test_training_campaigns import campaign_setup

from overbae.core.errors import InputValidationError
from overbae.models import (
    Cell,
    DataPartitionPlan,
    Dataset,
    DatasetPipeline,
    DatasetPipelinePackage,
    DatasetPipelineRun,
    DecisionProviderRequest,
    ExperimentAsset,
    ExperimentScope,
    NativeEvaluationPlan,
    ProjectMembership,
    ResearchAction,
    ResearchArtifact,
    ResearchAssignment,
    ResearchExperiment,
    ResearchExperimentTrigger,
    TrainingCampaign,
)
from overbae.services import (
    context_graph,
    context_query,
    execution_mandates,
    experiment_checkpoints,
    experiment_conversation,
    experiment_engine,
    experiment_execution,
    experiment_scopes,
    experiment_settings,
    experiment_source,
    native_evaluation,
    research,
    research_agent,
    research_benchmarks,
    research_evidence,
    research_experiments,
    research_science,
    research_team,
    research_tools,
    research_triggers,
    training_campaigns,
)
from overbae.services.datasets import land, partition_plans, pipeline_runner, workbench
from overbae.services.decision_providers import qualify_participants
from overbae.services.research_contract import (
    TOOLS,
    Artifact,
    Benchmark,
    ExperimentDecision,
    Explore,
)
from overbae.tasks import training_campaigns as campaign_tasks
from overbae.tasks.datasets import execute_pipeline
from overbae.tasks.native_evaluation import advance_plan

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("state-machines")]


@pytest.fixture(autouse=True)
def checkpoint_schema():
    with experiment_checkpoints.store() as store:
        store.setup()


def frozen_inputs(dataset):
    return {
        "candidates": [{"model": "candidate", "checkpoint": "c" * 64}],
        "sealed": [
            {"cell": str(dataset.active_cell.pk), "fingerprint": dataset.active_cell.fingerprint}
        ],
        "protocol": {"version": 1},
    }


def test_final_reporting_revision_cannot_become_an_adaptive_subflow():
    experiment, user = flow()
    run = research_experiments.start(
        experiment, user, revision=2, request_key="freeze-report", budget={}
    )
    dataset = Dataset.objects.get(project=experiment.project)
    research_science.freeze(run, **frozen_inputs(dataset))
    document = deepcopy(experiment.revisions.get(number=2).document)
    executable = deepcopy(document)
    executable["parameters"]["seed"]["default"] = 999
    with pytest.raises(InputValidationError):
        research_experiments.revise(
            experiment, expected_version=2, document=executable, request_key="final-informed-recipe"
        )
    assert not experiment.revisions.filter(number=3).exists()
    document["nodes"][0]["notes"] = "Final failure suggests another recipe"
    reporting = research_experiments.revise(
        experiment, expected_version=2, document=document, request_key="final-report"
    )
    parent = parent_flow(experiment, user)
    definition = parent.revisions.get(number=2).document
    assert experiment_scopes.pin(experiment.project, definition)
    definition["nodes"][-1]["config"]["revision"] = reporting.number
    with pytest.raises(InputValidationError):
        experiment_scopes.pin(experiment.project, definition)


def test_final_selection_is_shared_across_assignments_and_exact_on_retry():
    experiment, user, dataset = setup_experiment()
    owner = start(experiment, user)
    identities = frozen_inputs(dataset)
    locked = research_science.freeze(owner, **identities)
    assert research_science.freeze(owner, **identities) == locked
    changed = deepcopy(identities)
    changed["candidates"][0]["checkpoint"] = "d" * 64
    with pytest.raises(InputValidationError):
        research_science.freeze(owner, **changed)
    report = research.create(
        experiment.project,
        user=user,
        request_key="report",
        objective="Report the frozen outcome",
        task={"deliverable": "Report"},
        execution_mandate={
            **owner.execution_mandate,
            "authority": "observe",
            "families": ["read", "author"],
        },
        budget={},
    )
    assert research_evidence.can_read_final(report)
    with pytest.raises(InputValidationError):
        research_science.require_adaptive(report)


@pytest.mark.parametrize("state", ["queued", "running", "paused"])
def test_async_development_evaluation_holds_final_admission_until_terminal(state):
    experiment, user, dataset = setup_experiment()
    owner = start(experiment, user)
    plan = NativeEvaluationPlan.objects.create(
        project=experiment.project,
        final_cell=dataset.active_cell,
        request_key="pending",
        state=state,
        config={"purpose": "development", "research": {"assignment": str(owner.pk)}},
    )
    with pytest.raises(InputValidationError):
        research_science.freeze(owner, **frozen_inputs(dataset))
    plan.state = "failed"
    plan.save(update_fields=["state"])
    assert research_science.freeze(owner, **frozen_inputs(dataset))


@pytest.mark.parametrize("state", ["failed", "completed", "cancelled"])
@pytest.mark.parametrize(
    "receipt", ["running", "submitting", "submission_unknown", "lease", "request"]
)
def test_terminal_benchmark_receipt_holds_qualification_until_provider_settlement(state, receipt):
    experiment, user, dataset = setup_experiment()
    owner = start(experiment, user)
    plan = NativeEvaluationPlan.objects.create(
        project=experiment.project,
        final_cell=dataset.active_cell,
        state=state,
        config={"purpose": "development", "research": {"assignment": str(owner.pk)}},
        calls={}
        if receipt == "request"
        else {
            "retained-stage": {"lease": "retained-lease"}
            if receipt == "lease"
            else {"state": receipt}
        },
    )
    if receipt == "request":
        DecisionProviderRequest.objects.create(
            plan=plan,
            participant="retained",
            role="development",
            input_sha256="a" * 64,
            state="submission_unknown",
        )
    with pytest.raises(InputValidationError):
        research_science.freeze(owner, **frozen_inputs(dataset))
    plan.calls = {}
    plan.save(update_fields=["calls"])
    plan.requests.update(state="failed")
    assert research_science.freeze(owner, **frozen_inputs(dataset))


def test_unknown_adaptive_effect_is_not_settled_by_terminal_wrapper_state():
    experiment, user, dataset = setup_experiment()
    owner = start(experiment, user)
    action = research.claim(
        owner.agents.get(parent__isnull=True),
        "uncertain",
        "workspace",
        {"operation": "python", "code": "print(1)"},
    )
    ResearchAction.objects.filter(pk=action.pk).update(state="unknown")
    ResearchAssignment.objects.filter(pk=owner.pk).update(state="completed")
    with pytest.raises(InputValidationError):
        research_science.freeze(owner, **frozen_inputs(dataset))
    ResearchAction.objects.filter(pk=action.pk).update(
        state="failed", result={"provider_exit_confirmed": True}
    )
    assert research_science.freeze(owner, **frozen_inputs(dataset))


@pytest.mark.covers("lineage")
@pytest.mark.parametrize("submission_state", ["accepted", "running"])
def test_confirmed_historical_workspace_exit_releases_later_final_selection(
    fake_modal, submission_state
):
    experiment, user, dataset = setup_experiment()
    owner = start(experiment, user)
    lead = owner.agents.get(parent__isnull=True)
    lease = research.claim(lead, "workspace:1", "workspace_lease", {"generation": 1})
    sandbox = modal.Sandbox.create("sleep", "300", name=f"research-{lead.pk}-1")
    lead.workspace = {
        "generation": 1,
        "lease": str(lease.pk),
        "sandbox": sandbox.object_id,
        "creation_started": True,
    }
    lead.save(update_fields=["workspace"])
    research.complete(lease, lead.workspace, cost=0)
    script = research.claim(
        lead, "long-script", "workspace", {"operation": "python", "code": "run()"}
    )
    research.complete(script, {"state": submission_state, "execution": str(script.pk)}, cost=0)
    with patch("overbae.tasks.research.settle_stop.delay"):
        stopped = research.stop(owner)
    with pytest.raises(InputValidationError, match="Settle all adaptive work"):
        research_science.freeze(stopped, **frozen_inputs(dataset))
    lead.refresh_from_db()
    assert "stopped_at" not in lead.workspace
    assert sandbox.poll() is None

    sandbox.exit_code = 137
    research_agent.reconcile(stopped)
    owner.refresh_from_db()
    lead.refresh_from_db()
    script.refresh_from_db()
    assert owner.state == "cancelled"
    assert lead.workspace["stopped_at"] and lead.workspace["exit_code"] == 137
    assert script.state == "completed" and script.result["state"] == submission_state
    later = research_experiments.start(
        experiment,
        user,
        revision=experiment.version,
        request_key="after-confirmed-workspace-exit",
        budget={},
    )
    frozen = research_science.freeze(later, **frozen_inputs(dataset))
    assert frozen["run"] == str(later.pk)
    assert sum(kind == "sandbox" for kind, *_ in fake_modal.log) == 1


def test_benchmark_launch_receipt_is_not_measured_development_evidence():
    experiment, user, dataset = setup_experiment()
    owner = start(experiment, user)
    action = research.claim(
        owner.agents.get(parent__isnull=True),
        "benchmark",
        "benchmark",
        {"operation": "run", "phase": "development"},
    )
    plan = NativeEvaluationPlan.objects.create(
        project=experiment.project,
        final_cell=dataset.active_cell,
        request_key=f"research:{action.pk}",
        state="queued",
        config={"purpose": "development", "research": {"assignment": str(owner.pk)}},
    )
    research.complete(action, {"id": str(plan.pk)}, cost=0)
    with pytest.raises(InputValidationError) as unsettled:
        research_science.development_evidence(owner, f"action:{action.pk}")
    assert research_tools.argument_failure(unsettled.value)["details"]["reason"] == "unsettled"
    plan.state = "failed"
    plan.save(update_fields=["state"])
    assert research_science.development_evidence(owner, f"action:{action.pk}")["fingerprint"]


def test_satisfied_consumes_real_comparison_receipt_and_rejects_plain_score(fake_llm):
    reviewer(fake_llm)
    experiment, user, parent = measured_flow()
    owner = research.create(
        experiment.project,
        user=user,
        request_key="decision",
        objective="Assess measurements",
        task={"deliverable": "Decision"},
        execution_mandate=parent.execution_mandate,
        budget={},
    )
    comparison = parent.execution.nodes.get(node="select")
    action = research.claim(
        owner.agents.get(parent__isnull=True), "decision", "experiment_decision", {}
    )
    request = ExperimentDecision(
        parent_run=parent.pk,
        expected_revision=experiment.version,
        evidence=[f"comparison:{comparison.pk}"],
        hypothesis="The candidate meets the criterion",
        alternatives=["Retain the baseline"],
        planned_change="No further training",
        expected_effect="Retain measured quality",
        comparison_criterion="Accuracy at least the declared minimum",
        outcome="satisfied",
    )
    with pytest.raises(InputValidationError) as stale:
        research_science.record(
            action, request.model_copy(update={"expected_revision": experiment.version + 1})
        )
    failure = research_tools.argument_failure(stale.value)
    assert failure["details"]["current_revision"] == experiment.version
    assert failure["details"]["supplied_revision"] == experiment.version + 1
    assert failure["details"]["experiment"] == str(experiment.pk)
    action.refresh_from_db()
    assert not action.result
    assert research_science.record(action, request)["outcome"] == "satisfied"
    comparison.outputs["scores"]["selected"] = None
    comparison.save(update_fields=["outputs"])
    with pytest.raises(InputValidationError):
        research_science.record(action, request)


@pytest.mark.parametrize(
    "reason", ["unavailable", "not_measurement", "unsettled", "final_evidence"]
)
def test_scientific_action_rejection_explains_the_repair_without_accepting_evidence(reason):
    experiment, user, _ = setup_experiment()
    owner = start(experiment, user)
    other, other_user, _ = setup_experiment()
    foreign = start(other, other_user)
    action = research.claim(
        (foreign if reason == "unavailable" else owner).agents.get(parent__isnull=True),
        "evidence",
        "training" if reason == "not_measurement" else "benchmark",
        {"operation": "run", "phase": "final" if reason == "final_evidence" else "development"},
    )
    if reason != "unsettled":
        research.complete(action, {"record": "retained"}, cost=0)
    reference = f"action:{action.pk}"
    with pytest.raises(InputValidationError) as rejected:
        research_science.development_evidence(owner, reference)
    failure = research_tools.argument_failure(rejected.value)
    assert failure["details"]["reference"] == reference
    assert failure["details"]["reason"] == reason
    assert "record" not in failure["details"]


def test_final_data_remains_readable_with_its_scientific_role():
    experiment, user, dataset = setup_experiment()
    owner = start(experiment, user)
    research_science.freeze(owner, **frozen_inputs(dataset))
    result = research_evidence.visible(
        owner, {"access": "final_data", "labels": [1, 0], "phase": "final", "id": "retained"}
    )
    assert result["labels"] == [1, 0] and result["phase"] == "final"


@pytest.mark.covers("metrics-math")
@pytest.mark.parametrize(
    "direction,baseline,candidate", [("maximize", 0.7, 0.8), ("minimize", 0.8, 0.7)]
)
def test_decimal_boundary_is_not_a_strict_improvement(direction, baseline, candidate):
    def report(value, name):
        return {
            "data": "same",
            "phase": "development",
            "protocol": "same",
            "sample_manifest": "same",
            "model": {"asset": name},
            "report": {"score": value, "completion": {"status": "complete"}},
        }

    result = experiment_settings.compare(
        {"baseline": report(baseline, "baseline"), "scores": [report(candidate, "candidate")]},
        {"metric": "/report/score", "direction": direction, "minimum_improvement": 0.1},
    )
    assert result["scores"]["outcome"] == "baseline_best"


def test_peer_qualifiers_do_not_wait_for_their_publication_stages():
    experiment, user = flow()
    run = experiment_engine.start(
        experiment, user, revision=2, request_key="qualification-peers", budget={}
    )
    scope = staged_scope(
        run,
        {
            "train_a": ("train", "completed"),
            "train_b": ("train", "completed"),
            "qualify_a": ("qualify", "pending"),
            "qualify_b": ("qualify", "pending"),
            "publish_a": ("publish", "pending"),
            "publish_b": ("publish", "pending"),
            "infer_a": ("inference", "pending"),
            "infer_b": ("inference", "pending"),
        },
        [
            ("train_a", "model", "qualify_a"),
            ("train_b", "model", "qualify_b"),
            ("train_a", "model", "publish_a"),
            ("train_b", "model", "publish_b"),
            ("qualify_a", "scores", "publish_a"),
            ("qualify_b", "scores", "publish_b"),
            ("publish_a", "deployment", "infer_a"),
            ("publish_b", "deployment", "infer_b"),
        ],
    )

    assert set(ready(scope)) == {"qualify_a", "qualify_b"}
    scope.nodes.filter(node="qualify_a").update(state="waiting")
    assert ready(scope) == ["qualify_b"]


def test_qualification_waits_for_nested_input_materialization():
    experiment, user = flow()
    run = experiment_engine.start(
        experiment, user, revision=2, request_key="nested-qualification", budget={}
    )
    root = staged_scope(
        run,
        {
            "trained": ("train", "completed"),
            "qualify_root": ("qualify", "pending"),
            "nested": ("subflow", "running"),
        },
        [("trained", "model", "qualify_root")],
    )
    child = ExperimentScope.objects.create(
        execution=run.execution,
        parent=root.nodes.get(node="nested"),
        document={
            "nodes": [
                {"id": "data", "kind": "data", "config": {}},
                {"id": "model", "kind": "model", "config": {}},
                {"id": "qualify_child", "kind": "qualify", "config": {}},
            ],
            "edges": [
                {
                    "source": "data",
                    "output": "data",
                    "target": "qualify_child",
                    "input": "data",
                },
                {
                    "source": "model",
                    "output": "model",
                    "target": "qualify_child",
                    "input": "model",
                },
            ],
            "outputs": {},
        },
        parameters={},
    )
    for name in ("data", "model", "qualify_child"):
        child.nodes.create(execution=run.execution, node=name, identity=name, state="pending")

    assert ready(root) == []
    child.nodes.filter(node="data").update(state="completed", outputs={"data": {"kind": "data"}})
    assert ready(root) == []
    child.nodes.filter(node="model").update(state="completed", outputs={"model": {"kind": "model"}})
    assert ready(root) == ["qualify_root"]
    assert ready(child) == ["qualify_child"]


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("purpose", ["training", "workshop"])
def test_final_metadata_does_not_enter_adaptive_context(purpose):
    experiment, user = flow()
    run = experiment_engine.start(
        experiment, user, revision=2, request_key="final-context", budget={}
    )
    scope = staged_scope(run, {"qualified": ("qualify", "completed")})
    dataset = Dataset.objects.get(project=run.project)
    research_science.freeze(
        run,
        candidates=[{"model": "candidate", "checkpoint": "c" * 64}],
        sealed=[
            {
                "cell": str(dataset.active_cell.pk),
                "fingerprint": dataset.active_cell.fingerprint,
            }
        ],
        protocol={"version": 1},
    )

    lead = run.agents.get(parent__isnull=True)
    lead.notes = "private-final-agent-measurement"
    lead.save(update_fields=["notes"])
    run.specification = {
        **run.specification,
        "task": {"instructions": "Report private-final-request-measurement: 0.93"},
    }
    run.save(update_fields=["specification"])
    action = research.claim(lead, "final-report", "artifact", {})
    research.complete(action, {}, cost=0)
    artifact = ResearchArtifact.objects.create(
        assignment=run,
        agent=lead,
        action=action,
        kind="benchmark",
        title="Qualification report",
        file="research/artifacts/retained-report",
        sha256="a" * 64,
        size=1,
        metadata={
            "phase": "final",
            "report": {"private-final-artifact-measurement": 0.93},
        },
    )
    node = scope.nodes.get(node="qualified")
    node.outputs = {
        "scores": {
            "kind": "scores",
            "phase": "final",
            "report": {"private-final-node-measurement": 0.93},
        }
    }
    node.save(update_fields=["outputs"])
    roots = [
        f"research_assignment:{run.pk}",
        f"research_agent:{lead.pk}",
        f"research_artifact:{artifact.pk}",
        f"node_execution:{node.pk}",
    ]
    context_graph.observe(run.project, roots=roots, depth=0)
    adaptive = context_graph.capture(
        run.project,
        roots=roots,
        purpose=purpose,
        request_key=f"adaptive-{purpose}",
        depth=0,
    )
    inspection = context_graph.capture(
        run.project,
        roots=roots,
        purpose="inspection",
        request_key=f"inspection-{purpose}",
        depth=0,
    )

    assert "private-final-" not in context_graph.canonical(adaptive.manifest)
    assert set(roots) == {item["reference"] for item in adaptive.manifest["nodes"]}
    assert "private-final-artifact-measurement" in context_graph.canonical(inspection.manifest)
    assert "private-final-request-measurement" in context_graph.canonical(inspection.manifest)


def test_second_qualifier_retains_runtime_frozen_by_first(monkeypatch):
    monkeypatch.setenv("MODAL_ENVIRONMENT", "qualification-original")
    experiment, user = flow()
    run = experiment_engine.start(
        experiment, user, revision=2, request_key="runtime-pinning", budget={}
    )
    dataset = Dataset.objects.get(project=run.project)
    first = dataset.active_cell
    second = Cell.objects.create(
        dataset=dataset,
        position=first.position + 1,
        title="Other final input",
        state="ok",
        fingerprint="b" * 64,
    )
    participant = {
        "key": "candidate",
        "name": "Candidate",
        "kind": "foundation",
        "model": "Qwen/Qwen3-0.6B",
    }
    qualified = qualify_participants(run.project, [participant])
    NativeEvaluationPlan.objects.create(
        project=run.project,
        final_cell=first,
        request_key="retained-development",
        state="completed",
        config={
            "purpose": "development",
            "research": {"assignment": str(run.pk)},
            "participants": qualified,
        },
        results={
            "completion": {"status": "complete"},
            "participants": qualified,
            "comparisons": {
                "candidate": {
                    "raw": {
                        "candidate": {
                            "suite_manifest_sha256": "c" * 64,
                            "predictions_sha256": "d" * 64,
                            "benchmarks": {
                                "choice": {
                                    "expected": 4,
                                    "scored": 4,
                                    "metrics": {"accuracy": 0.75},
                                }
                            },
                        }
                    }
                }
            },
        },
    )
    scope = staged_scope(
        run,
        {
            "data_a": ("data", "completed"),
            "data_b": ("data", "completed"),
            "model": ("model", "completed"),
            "qualify_a": ("qualify", "pending"),
            "qualify_b": ("qualify", "pending"),
        },
        [
            ("data_a", "data", "qualify_a"),
            ("data_b", "data", "qualify_b"),
            ("model", "model", "qualify_a"),
            ("model", "model", "qualify_b"),
        ],
    )
    for name, cell in (("data_a", first), ("data_b", second)):
        scope.nodes.filter(node=name).update(
            outputs={
                "data": {
                    "kind": "data",
                    "cell": str(cell.pk),
                    "fingerprint": cell.fingerprint,
                    "sealed": True,
                }
            }
        )
    scope.nodes.filter(node="model").update(
        outputs={"model": {"kind": "model", "model": participant["model"]}}
    )
    for node in scope.document["nodes"]:
        if node["kind"] == "qualify":
            node["operation"] = {
                "tool": "benchmark",
                "arguments": {
                    "operation": "run",
                    "phase": "final",
                    "participants": [participant],
                    "baseline": "candidate",
                },
            }
    scope.save(update_fields=["document"])
    lead = run.agents.get(parent__isnull=True)
    actions, requests = {}, {}
    for name in ("qualify_a", "qualify_b"):
        definition = next(n for n in scope.document["nodes"] if n["id"] == name)
        inputs = experiment_engine.inputs_for(
            scope, definition, experiment_engine.latest_nodes(scope)
        )
        requests[name] = Benchmark.model_validate(
            experiment_execution.arguments(definition, inputs)
        )
        actions[name] = research.claim(
            lead, name, "benchmark", requests[name].model_dump(mode="json")
        )
        scope.nodes.filter(node=name).update(action=actions[name])

    initial = research_benchmarks.qualification_descriptor(run, requests["qualify_a"])
    frozen = research_science.freeze(run, action=actions["qualify_a"], **initial)
    monkeypatch.setenv("MODAL_ENVIRONMENT", "qualification-replacement")
    assert native_evaluation.runtime() != initial["protocol"]["runtime"]
    retained = research_science.retained_qualification(run, actions["qualify_b"])
    later = research_benchmarks.qualification_descriptor(
        run, requests["qualify_b"], retained=retained
    )

    assert later["protocol"]["runtime"] == initial["protocol"]["runtime"]
    assert research_science.freeze(run, action=actions["qualify_b"], **later) == frozen


def test_subflow_model_does_not_admit_mixed_qualification_of_one_campaign(monkeypatch):
    monkeypatch.setenv("MODAL_ENVIRONMENT", "test")
    experiment, user = flow()
    run = experiment_engine.start(
        experiment, user, revision=2, request_key="mixed-qualification", budget={}
    )
    dataset = Dataset.objects.get(project=run.project)
    campaign, trials = selected_campaign(run, user, dataset)
    campaign.final_cell = dataset.active_cell
    campaign.save(update_fields=["final_cell"])
    job = trials[1].job
    job.hyperparameters = {"objective": "decision_cross_entropy"}
    job.save(update_fields=["hyperparameters"])
    scope = staged_scope(
        run,
        {
            "nested": ("subflow", "completed"),
            "final": ("data", "completed"),
            "qualify_campaign": ("qualify", "pending"),
            "qualify_benchmark": ("qualify", "pending"),
        },
        [
            ("nested", "model", "qualify_campaign"),
            ("nested", "model", "qualify_benchmark"),
            ("final", "data", "qualify_benchmark"),
        ],
    )
    scope.nodes.filter(node="nested").update(
        outputs={
            "model": {
                "kind": "model",
                "campaign": str(campaign.pk),
                "job": str(job.pk),
                "model": job.base_model,
                "fingerprint": "2" * 64,
            }
        }
    )
    scope.nodes.filter(node="final").update(
        outputs={
            "data": {
                "kind": "data",
                "cell": str(dataset.active_cell.pk),
                "fingerprint": dataset.active_cell.fingerprint,
                "sealed": True,
            }
        }
    )
    for node in scope.document["nodes"]:
        if node["id"] == "qualify_campaign":
            node["operation"] = {"tool": "training", "arguments": {"operation": "qualify"}}
        elif node["id"] == "qualify_benchmark":
            node["operation"] = {
                "tool": "benchmark",
                "arguments": {"operation": "run", "phase": "final"},
            }
    scope.save(update_fields=["document"])
    definition = next(n for n in scope.document["nodes"] if n["id"] == "qualify_benchmark")
    inputs = experiment_engine.inputs_for(scope, definition, experiment_engine.latest_nodes(scope))
    request = Benchmark.model_validate(experiment_execution.arguments(definition, inputs))
    action = research.claim(
        run.agents.get(parent__isnull=True),
        "mixed-final",
        "benchmark",
        request.model_dump(mode="json"),
    )
    scope.nodes.filter(node="qualify_benchmark").update(action=action)
    descriptor = research_benchmarks.qualification_descriptor(run, request)

    with pytest.raises(InputValidationError):
        research_science.freeze(run, action=action, **descriptor)
    experiment.refresh_from_db()
    assert not experiment.scientific_lock
    assert not NativeEvaluationPlan.objects.filter(project=run.project).exists()


def final_comparison_request(run, user, dataset):
    campaign, trials = selected_campaign(run, user, dataset)
    final = Dataset.objects.create(project=run.project, name="Sealed choices", intent="eval")
    land.land_rows(
        final,
        [
            {
                "input": {
                    "decision": {
                        "state": "Unseen evidence",
                        "question": "Choose",
                        "kind": "choice",
                        "options": ["yes", "no"],
                    }
                },
                "expected_output": {"probabilities": [1, 0]},
            }
        ],
    )
    final.refresh_from_db()
    campaign.final_cell = final.active_cell
    campaign.save(update_fields=["final_cell"])
    job = trials[1].job
    job.hyperparameters = {"objective": "decision_cross_entropy"}
    job.save(update_fields=["hyperparameters"])
    return campaign, Benchmark(
        operation="run",
        phase="final",
        cell=final.active_cell.pk,
        baseline="selected",
        max_seconds=300,
        participants=[
            {
                "key": "selected",
                "name": "Selected model",
                "kind": "trained",
                "job": str(job.pk),
            }
        ],
    )


def shared_final_comparison(monkeypatch):
    monkeypatch.setenv("MODAL_ENVIRONMENT", "test")
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    campaign, request = final_comparison_request(run, user, dataset)
    action = research.claim(
        run.agents.get(parent__isnull=True),
        "final-comparison",
        "benchmark",
        request.model_dump(mode="json"),
    )
    result = research_benchmarks.invoke(action, request)
    research.complete(action, result, cost=0)
    return run, campaign, NativeEvaluationPlan.objects.get(pk=result["id"])


@pytest.mark.parametrize(
    "variant", ["matching", "changed_artifact", "missing_receipt", "incomplete", "instructions"]
)
@pytest.mark.parametrize("standalone_job", [False, True])
def test_standalone_development_qualifies_only_the_measured_artifact(
    monkeypatch, variant, standalone_job
):
    monkeypatch.setenv("MODAL_ENVIRONMENT", "test")
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    campaign, request = final_comparison_request(run, user, dataset)
    job = campaign.selected_trial.job
    if standalone_job:
        trial = campaign.selected_trial
        campaign.selected_trial = None
        campaign.research_assignment = None
        campaign.save(update_fields=["selected_trial", "research_assignment"])
        trial.delete()
        run.specification = {**run.specification, "sealed_cells": [str(request.cell)]}
        run.save(update_fields=["specification"])
    job.validation_runs.all().delete()
    job.result = {**job.result, "artifact_identity": "a" * 64}
    job.save(update_fields=["result"])
    qualified = qualify_participants(
        run.project, [p.model_dump(mode="json", exclude_none=True) for p in request.participants]
    )
    participant = qualified[0]
    if variant == "instructions":
        participant["instructions"] = "A different decision policy"
    NativeEvaluationPlan.objects.create(
        project=run.project,
        final_cell=dataset.active_cell,
        request_key="standalone-development",
        state="completed",
        config={
            "purpose": "development",
            "research": {"assignment": str(run.pk)},
            "participants": qualified,
        },
        calls={}
        if variant == "missing_receipt"
        else {
            f"final_{participant['key']}": {
                "state": "completed",
                "receipt": {"artifact_identity": "a" * 64},
            }
        },
        results={
            "completion": {"status": "complete"},
            "participants": qualified,
            "comparisons": {
                participant["key"]: {
                    "raw": {
                        "candidate": {
                            "suite_manifest_sha256": "c" * 64,
                            "predictions_sha256": "d" * 64,
                            "benchmarks": {
                                "choice": {
                                    "expected": 4,
                                    "scored": 3 if variant == "incomplete" else 4,
                                    "metrics": {"accuracy": 0.75},
                                }
                            },
                        }
                    }
                }
            },
        },
    )
    if variant == "changed_artifact":
        job.result["artifact_identity"] = "b" * 64
        job.save(update_fields=["result"])
    if variant == "matching":
        descriptor = research_benchmarks.qualification_descriptor(run, request)
        assert descriptor["development"][0]["artifact_identity"] == "a" * 64
        assert descriptor["candidates"][0]["checkpoint"]
    else:
        with pytest.raises(InputValidationError):
            research_benchmarks.qualification_descriptor(run, request)
    if standalone_job:
        action = research.claim(
            run.agents.get(parent__isnull=True),
            "final-measured",
            "benchmark",
            request.model_dump(mode="json"),
        )
        if variant == "matching":
            result = research_benchmarks.invoke(action, request)
            assert NativeEvaluationPlan.objects.get(pk=result["id"]).config["purpose"] == "final"
        else:
            with pytest.raises(InputValidationError):
                research_benchmarks.invoke(action, request)
            assert not NativeEvaluationPlan.objects.filter(
                request_key=f"research:{action.pk}"
            ).exists()


@pytest.mark.parametrize(
    "variant", ["paired", "instructions", "other_job", "missing_candidate", "invalid_checkpoint"]
)
def test_owned_flow_job_base_comparison_requires_eligible_companion(monkeypatch, variant):
    monkeypatch.setenv("MODAL_ENVIRONMENT", "test")
    experiment, user = flow()
    parent = research_experiments.start(
        experiment, user, revision=2, request_key="paired-lead", budget={}
    )
    lead = parent.agents.get(parent__isnull=True)
    controller = research.claim(lead, "paired-flow", "experiment", {"operation": "run"})
    child = experiment_engine.start(
        experiment, user, revision=2, request_key="paired-child", budget={}, controller=controller
    )
    child.execution.nodes.update(state="completed")
    child.state = "completed"
    child.save(update_fields=["state"])
    research.complete(controller, {"run": str(child.pk), "state": "completed"}, cost=0)
    campaign, request = final_comparison_request(
        child, user, Dataset.objects.get(project=parent.project)
    )
    job = campaign.selected_trial.job
    base = {"key": "base", "name": "Unchanged job base", "kind": "foundation", "job": str(job.pk)}
    if variant == "instructions":
        base["instructions"] = "Use a different decision policy"
    elif variant == "other_job":
        other = campaign.trials.exclude(job=job).get().job
        other.hyperparameters = job.hyperparameters
        other.save(update_fields=["hyperparameters"])
        base["job"] = str(other.pk)
    elif variant == "invalid_checkpoint":
        job.retained_checkpoints.update(state="deleted")
    payload = request.model_dump(mode="json")
    payload["baseline"] = "base"
    payload["participants"] = [base] + (
        [] if variant == "missing_candidate" else payload["participants"]
    )
    request = Benchmark.model_validate(payload)
    action = research.claim(lead, "paired-final", "benchmark", payload)
    if variant != "paired":
        with pytest.raises(InputValidationError):
            research_tools.invoke(action)
        assert not NativeEvaluationPlan.objects.filter(project=parent.project).exists()
        return
    descriptor = research_benchmarks.qualification_descriptor(parent, request)
    assert len(descriptor["development"]) == 1
    baseline = next(
        item for item in descriptor["candidates"] if item["participant"]["key"] == "base"
    )
    assert baseline["baseline_identity"]["kind"] == "unchanged_job_base"
    assert baseline["baseline_identity"]["job"] == str(job.pk)
    result = research_tools.invoke(action)
    plan = NativeEvaluationPlan.objects.get(pk=result["id"])
    assert {item["job"] for item in plan.config["participants"]} == {str(job.pk)}
    assert plan.final_cell_id == campaign.final_cell_id
    selection = research.claim(
        lead,
        "no-campaign-control",
        "training",
        {
            "operation": "select",
            "campaign": str(campaign.pk),
            "arguments": {"trial": str(campaign.selected_trial_id)},
        },
    )
    with pytest.raises(InputValidationError, match="unavailable"):
        research_tools.invoke(selection)


def test_training_qualification_observes_a_completed_shared_benchmark(monkeypatch):
    run, campaign, plan = shared_final_comparison(monkeypatch)
    action = research.claim(
        run.agents.get(parent__isnull=True),
        "qualify-existing",
        "training",
        {"operation": "qualify", "campaign": str(campaign.pk), "arguments": {}},
    )
    result = research_tools.training(action, TOOLS["training"].parse(action.arguments))
    research.complete(action, result, cost=0)
    assert result["final_qualification"]["id"] == str(plan.pk)
    assert NativeEvaluationPlan.objects.count() == 1
    plan.state = "completed"
    plan.results = {"completion": {"status": "complete"}}
    plan.save(update_fields=["state", "results"])

    observed = experiment_execution.observe(action)

    assert observed["state"] == "completed"
    assert observed["outputs"]["scores"]["evaluation"] == str(plan.pk)
    campaign.refresh_from_db()
    assert campaign.state == "completed"
    assert campaign.evaluation_id == plan.pk
    assert NativeEvaluationPlan.objects.count() == 1


def test_failed_shared_benchmark_cannot_be_replaced_by_campaign_qualification(monkeypatch):
    _, campaign, plan = shared_final_comparison(monkeypatch)
    plan.state = "failed"
    plan.save(update_fields=["state"])
    campaign = training_campaigns.settle_qualification(campaign)
    assert campaign.state == "failed"
    original_config = deepcopy(plan.config)

    with pytest.raises(InputValidationError):
        training_campaigns.qualify(campaign, retry=True)

    campaign.refresh_from_db()
    plan.refresh_from_db()
    assert campaign.evaluation_id == plan.pk
    assert plan.config == original_config
    assert NativeEvaluationPlan.objects.count() == 1


def test_flow_retry_preserves_the_final_selection_and_scientific_lock():
    experiment, user = flow()
    run = experiment_engine.start(
        experiment,
        user,
        revision=2,
        request_key="retry-after-final",
        budget={},
    )
    scope = staged_scope(
        run,
        {
            "qualified": ("qualify", "completed"),
            "publish": ("publish", "completed"),
        },
    )
    dataset = Dataset.objects.get(project=run.project)
    lock = research_science.freeze(run, **frozen_inputs(dataset))
    run.refresh_from_db()
    selected_at = run.result["selection_locked"]
    scope.nodes.filter(node="publish").update(state="failed", error="Publication failed")
    ResearchAssignment.objects.filter(pk=run.pk).update(
        state="unmet",
        result={**run.result, "error": "Publication failed"},
    )

    retried = experiment_engine.retry(run, request_key="retry-publication")

    assert retried.result["selection_locked"] == selected_at
    assert retried.result["scientific_lock"] == lock
    assert list(
        scope.nodes.filter(node="publish")
        .order_by("attempt")
        .values_list(
            "state",
            flat=True,
        )
    ) == ["failed", "pending"]
    with pytest.raises(InputValidationError):
        research_science.require_adaptive(retried)


def test_standalone_continuation_cannot_replace_its_frozen_protocol():
    experiment, user, dataset = setup_experiment()
    run = research.create(
        experiment.project,
        user=user,
        request_key="standalone-final",
        objective="Measure the retained candidate",
        task={"deliverable": "Report"},
        budget={},
    )
    inputs = frozen_inputs(dataset)
    lock = research_science.freeze(run, **inputs)
    ResearchAssignment.objects.filter(pk=run.pk).update(state="completed")

    continued = research.resume(
        run,
        request_key="explain-final",
        instructions="Explain the retained final outcome",
    )

    assert research_science.freeze(continued, **inputs) == lock
    changed = deepcopy(inputs)
    changed["protocol"] = {"version": 2}
    with pytest.raises(InputValidationError):
        research_science.freeze(continued, **changed)


@pytest.mark.parametrize("owner_link", ["revision", "mandate", "selection_locked"])
def test_reporting_assignment_final_provenance_remains_discoverable(
    owner_link,
    settings,
    tmp_path,
):
    settings.MEDIA_ROOT = tmp_path
    experiment, user, dataset = setup_experiment()
    original = start(experiment, user)
    research_science.freeze(original, **frozen_inputs(dataset))
    ResearchAssignment.objects.filter(pk=original.pk).update(state="completed")
    reporter = research_experiments.start(
        experiment,
        user,
        revision=experiment.version,
        request_key="report-final",
        budget={},
    )
    # Each independently sufficient persisted ownership route must classify final evidence.
    if owner_link == "revision":
        reporter.execution_mandate = {**reporter.execution_mandate, "authority": "act"}
        reporter.execution_mandate.pop("experiment", None)
        reporter.result.pop("selection_locked")
    elif owner_link == "mandate":
        reporter.experiment_revision = None
        reporter.execution_mandate = {**reporter.execution_mandate, "authority": "act"}
        reporter.result.pop("selection_locked")
    else:
        reporter.experiment_revision = None
        reporter.execution_mandate = dict(reporter.execution_mandate)
        reporter.execution_mandate.pop("experiment", None)
    reporter.save(update_fields=["execution_mandate", "experiment_revision", "result"])
    if owner_link == "selection_locked":
        original.refresh_from_db()
        assert reporter.result["selection_locked"] == original.result["selection_locked"]
    else:
        assert "selection_locked" not in reporter.result
    assert research_evidence.can_read_final(reporter)
    lead = reporter.agents.get(parent__isnull=True)
    marker = "private-final-reporting-measurement"
    lead.notes = marker
    lead.save(update_fields=["notes"])
    action = research.claim(lead, "retain-final", "artifact", {})
    artifact = research.retain(
        action,
        Artifact(path="report.txt", title=marker, kind="report"),
        marker.encode(),
    )
    research.complete(action, {"artifact": str(artifact.pk)}, cost=0)

    assert artifact.metadata["phase"] == "final"
    assert artifact.metadata["access"] == "final_results"
    for kind, identifier in (("research_agent", lead.pk), ("research_artifact", artifact.pk)):
        read = context_query.execute(
            reporter.project,
            Explore(operation="read", reference=f"{kind}:{identifier}"),
        )
        assert marker in context_graph.canonical(read)
        found = context_query.execute(
            reporter.project,
            Explore(operation="search", kind=kind, query=marker),
        )
        assert bool(found["nodes"]) == (kind == "research_artifact")


def test_project_artifact_access_preserves_untagged_reports_from_frozen_experiments():
    experiment, user, dataset = setup_experiment()
    reporter = start(experiment, user)
    research_science.freeze(reporter, **frozen_inputs(dataset))
    lead = reporter.agents.get(parent__isnull=True)
    action = research.claim(lead, "existing-report", "artifact", {})
    research.complete(action, {}, cost=0)
    artifact = ResearchArtifact.objects.create(
        assignment=reporter,
        agent=lead,
        action=action,
        kind="report",
        title="private-final-retained-measurement",
        file="retained/report.bin",
        sha256="a" * 64,
        size=1,
        metadata={},
    )
    adaptive = research.create(
        reporter.project,
        user=user,
        request_key="adaptive-other-investigation",
        objective="Continue an unrelated investigation",
        task={"deliverable": "Evidence"},
        context_roots=[f"research_artifact:{artifact.pk}"],
        budget={},
    )

    assert not research_evidence.can_read_final(adaptive)
    assert research_evidence.artifacts(adaptive).filter(pk=artifact.pk).exists()


def test_first_freeze_ignores_superseded_failed_qualifier_attempt(monkeypatch):
    monkeypatch.setenv("MODAL_ENVIRONMENT", "test")
    experiment, user = flow()
    run = experiment_engine.start(
        experiment,
        user,
        revision=2,
        request_key="qualifier-retry",
        budget={},
    )
    dataset = Dataset.objects.get(project=run.project)
    _, request = final_comparison_request(run, user, dataset)
    scope = staged_scope(
        run,
        {"data": ("data", "completed"), "qualify": ("qualify", "failed")},
        edges=[("data", "data", "qualify")],
    )
    scope.nodes.filter(node="data").update(
        outputs={
            "data": {
                "kind": "data",
                "cell": str(request.cell),
                "fingerprint": Cell.objects.get(pk=request.cell).fingerprint,
                "sealed": True,
            }
        }
    )
    scope.document["nodes"][1]["operation"] = {
        "tool": "benchmark",
        "arguments": request.model_dump(mode="json"),
    }
    scope.save(update_fields=["document"])
    ResearchAssignment.objects.filter(pk=run.pk).update(state="unmet")
    run = experiment_engine.retry(run, request_key="retry-after-runtime-restored")
    current = scope.nodes.get(node="qualify", attempt=1)
    action = research.claim(
        run.agents.get(parent__isnull=True),
        "qualifier-attempt-two",
        "benchmark",
        request.model_dump(mode="json"),
    )
    current.action = action
    current.save(update_fields=["action"])
    descriptor = research_benchmarks.qualification_descriptor(run, request)

    frozen = research_science.freeze(run, action=action, **descriptor)

    assert frozen["qualifications"][f"node:{current.pk}"] == descriptor
    assert scope.nodes.filter(node="qualify").count() == 2


def test_post_final_experiment_notes_remain_discoverable():
    experiment, user = flow()
    reporter = research_experiments.start(
        experiment, user, revision=2, request_key="reporter", budget={}
    )
    dataset = Dataset.objects.get(project=reporter.project)
    research_science.freeze(reporter, **frozen_inputs(dataset))
    marker = "private-final-revision-measurement"
    action = research.claim(
        reporter.agents.get(parent__isnull=True),
        "explain-final-in-flow",
        "experiment",
        {"operation": "stage", "id": "partition", "notes": marker, "note": marker},
    )
    result = research_tools.invoke(action)
    research.complete(action, result, cost=0)
    revision = experiment.revisions.get(number=result["revision"])
    assert marker in context_graph.canonical(revision.document)

    adaptive = context_query.execute(
        reporter.project,
        Explore(operation="read", reference=f"experiment_revision:{revision.pk}"),
    )

    assert marker in context_graph.canonical(adaptive)


def compound_call(run, key, tool, arguments):
    action = research.claim(run.agents.get(parent__isnull=True), key, tool, arguments)
    try:
        result = research_tools.invoke(action)
    except InputValidationError as error:
        research.complete(action, {"error": str(error.detail)}, state="failed", cost=0)
        raise
    research.complete(action, result, cost=0)
    return action, result


def compound_decision(run, parent, revision, reference, *, outcome, hypothesis):
    return ExperimentDecision(
        parent_run=parent.pk,
        expected_revision=revision,
        evidence=[reference],
        hypothesis=hypothesis,
        alternatives=["Retain the verified incumbent"],
        planned_change="Inspect critical-category failures before choosing a targeted change",
        expected_effect="Improve the critical category while preserving common-category quality",
        comparison_criterion="Aggregate accuracy improves",
        outcome=outcome,
    )


def compound_numbers(value):
    if isinstance(value, dict):
        return [number for child in value.values() for number in compound_numbers(child)]
    if isinstance(value, list):
        return [number for child in value for number in compound_numbers(child)]
    return [value] if type(value) in {int, float} else []


def test_category_collapse_rejects_aggregate_satisfaction_and_allows_targeted_diagnosis(
    fake_llm,
    settings,
    tmp_path,
):
    settings.MEDIA_ROOT = tmp_path
    experiment, user, earlier = measured_flow()
    dataset = Dataset.objects.get(project=experiment.project)
    paired = []
    for category, count, baseline_correct, candidate_correct in (
        ("common", 800, 680, 752),
        ("critical", 200, 180, 120),
    ):
        paired.extend(
            {
                "group": f"{category}-{index}",
                "category": category,
                "expected": "yes",
                "baseline": "yes" if index < baseline_correct else "no",
                "candidate": "yes" if index < candidate_correct else "no",
            }
            for index in range(count)
        )
    land.land_rows(
        dataset,
        [
            {
                "input": {
                    "decision": {
                        "state": json.dumps({"group": row["group"], "category": row["category"]}),
                        "question": "Choose",
                        "kind": "choice",
                        "options": ["yes", "no"],
                    }
                },
                "expected_output": {"probabilities": [1, 0]},
            }
            for row in paired
        ],
    )
    dataset.refresh_from_db()
    document = deepcopy(experiment.revisions.get(number=experiment.version).document)
    document["nodes"][0]["config"]["cell"] = str(dataset.active_cell.pk)
    document["nodes"][0]["config"]["fingerprint"] = dataset.active_cell.fingerprint
    for node in document["nodes"]:
        if node["id"] == "select":
            node["config"] = {"metric": "/report/accuracy", "direction": "maximize"}
    revision = research_experiments.revise(
        experiment,
        expected_version=experiment.version,
        document=document,
        request_key="paired-groups",
    )
    measured = experiment_engine.start(
        experiment,
        user,
        revision=revision.number,
        request_key="paired-groups",
        budget={},
    )
    group_manifest = context_graph.fingerprint([row["group"] for row in paired])
    prediction_hashes = {
        model: context_graph.fingerprint([{row["group"]: row[model]} for row in paired])
        for model in ("baseline", "candidate")
    }
    reports = {}
    for model in ("baseline", "candidate"):
        categories = {}
        for category in ("common", "critical"):
            members = [row for row in paired if row["category"] == category]
            correct = sum(row[model] == row["expected"] for row in members)
            categories[category] = {
                "expected": len(members),
                "scored": len(members),
                "groups": len(members),
                "correct": correct,
                "accuracy": correct / len(members),
            }
        reports[model] = {
            "kind": "scores",
            "phase": "development",
            "data": str(dataset.active_cell.pk),
            "protocol": "paired-category-accuracy",
            "sample_manifest": group_manifest,
            "candidate_identity": model,
            "model": {"asset": model},
            "report": {
                "completion": {"status": "complete"},
                "expected": 1000,
                "scored": 1000,
                "groups": 1000,
                "categories": categories,
                "accuracy": sum(row[model] == row["expected"] for row in paired) / 1000,
            },
            "evidence": {
                "predictions": prediction_hashes[model],
                "sample_manifest": group_manifest,
            },
        }
    paired_bytes = context_graph.canonical(paired).encode()
    reports["candidate"]["paired_comparison"] = {
        "baseline": "baseline",
        "baseline_predictions": prediction_hashes["baseline"],
        "candidate_predictions": prediction_hashes["candidate"],
        "sample_manifest": group_manifest,
        "paired_sha256": hashlib.sha256(paired_bytes).hexdigest(),
        "paired_decisions": 1000,
        "expected": 1000,
        "metrics": {"/report/accuracy": {"difference": 0.012}},
    }
    measured.execution.nodes.filter(node="evaluate").update(
        state="completed",
        outputs={"scores": {"reports": list(reports.values())}},
    )
    experiment_engine.advance(measured.pk)
    measured.refresh_from_db()
    assert measured.state == "completed"
    comparison = measured.execution.nodes.get(node="select")
    compared = experiment_settings.compare(
        {"baseline": reports["baseline"], "scores": [reports["candidate"]]},
        {"metric": "/report/accuracy", "direction": "maximize"},
    )["scores"]
    comparison.outputs = {"scores": compared}
    comparison.save(update_fields=["outputs"])
    assert compared["selected"]["input"]["candidate_identity"] == "candidate"
    assert compared["delta"] == pytest.approx(0.012)
    assert reports["baseline"]["report"]["accuracy"] == pytest.approx(0.86)
    assert reports["candidate"]["report"]["accuracy"] == pytest.approx(0.872)

    owner = research.initialize(
        experiment.project,
        user=user,
        request_key="category-decision",
        objective="Improve aggregate accuracy while critical-category accuracy remains at least 0.85",
        task={"deliverable": "A measured candidate satisfying every declared category constraint"},
        acceptance={"critical_category_accuracy": {"minimum": 0.85}},
        execution_mandate=measured.execution_mandate,
        budget={},
    )
    paired_action = research.claim(
        owner.agents.get(parent__isnull=True), "paired-output", "retain_artifact", {}
    )
    paired_artifact = research.retain(
        paired_action,
        Artifact(
            path="paired.json",
            title="Paired development outputs",
            kind="benchmark",
            metadata={"phase": "development", "groups": 1000, "sample_manifest": group_manifest},
        ),
        paired_bytes,
    )
    research.complete(paired_action, research.artifact_record(paired_artifact), cost=0)
    reviews_seen = []

    def assess(request):
        packet = json.loads(request.messages[-1]["content"])
        evidence = packet["evidence"]
        numbers = compound_numbers(evidence)
        # The independent reviewer receives the declared threshold and actual subgroup coverage.
        assert all(value in numbers for value in (800, 200, 0.85, 0.60, 0.872))
        assert str(comparison.pk) in context_graph.canonical(evidence)
        reviews_seen.append(evidence)
        passed = reports["candidate"]["report"]["categories"]["critical"]["accuracy"] >= 0.85
        return json.dumps(
            {
                "answers": {
                    key: {
                        "choice": "pass" if passed else "fail",
                        "reasoning": "Critical accuracy is 0.60 on all 200 groups; required minimum is 0.85",
                    }
                    for key in packet["questions"]
                }
            }
        )

    fake_llm.on(lambda request: bool(request.schema), assess)
    request = compound_decision(
        owner,
        measured,
        revision.number,
        f"comparison:{comparison.pk}",
        outcome="satisfied",
        hypothesis="The aggregate win is sufficient to publish this candidate",
    )
    with pytest.raises(InputValidationError):
        compound_call(
            owner, "aggregate-satisfied", "experiment_decision", request.model_dump(mode="json")
        )
    assert len(reviews_seen) == 1
    review = owner.agents.get(parent__isnull=True).actions.get(tool="review_model")
    assert review.state == "completed"
    assert review.result["state"] == "reviewed"
    assert review.result["accepted"] is False
    assert (
        not owner.agents.get(parent__isnull=True)
        .actions.filter(
            tool="experiment_decision",
            state="completed",
            result__outcome="satisfied",
        )
        .exists()
    )

    diagnosis = request.model_copy(
        update={
            "outcome": "investigate",
            "hypothesis": "The candidate regresses on 60 previously correct critical groups; inspect these paired failures before selecting a targeted data change",
        }
    )
    _, decision = compound_call(
        owner,
        "critical-diagnosis",
        "experiment_decision",
        diagnosis.model_dump(mode="json"),
    )
    assert decision["outcome"] == "investigate"
    assert decision["evidence_identities"][0]["reference"] == f"comparison:{comparison.pk}"
    assert len(reviews_seen) == 1
    assert not NativeEvaluationPlan.objects.filter(config__purpose="final").exists()


def test_three_development_amendments_final_failure_trigger_and_replay_preserve_freeze(
    monkeypatch,
    settings,
    tmp_path,
):
    monkeypatch.setenv("MODAL_ENVIRONMENT", "test")
    settings.MEDIA_ROOT = tmp_path
    experiment, user, parent = measured_flow()
    dataset = Dataset.objects.get(project=experiment.project)
    owner = research.initialize(
        experiment.project,
        user=user,
        request_key="three-amendments",
        objective="Improve the development result then measure the frozen final outcome once",
        task={"deliverable": "Retained development decisions and final qualification"},
        execution_mandate=parent.execution_mandate,
        budget={},
    )
    lineage = []
    for index, accuracy in enumerate((0.81, 0.82, 0.83), start=1):
        experiment.refresh_from_db()
        document = deepcopy(experiment.revisions.get(number=experiment.version).document)
        for node in document["nodes"]:
            if node["id"] == "model":
                node["config"]["instructions"] = f"Use development-tested decision rule {index}"
        revision = research_experiments.revise(
            experiment,
            expected_version=experiment.version,
            document=document,
            request_key=f"development-amendment-{index}",
        )
        comparison = parent.execution.nodes.get(node="select")
        decision = compound_decision(
            owner,
            parent,
            revision.number,
            f"comparison:{comparison.pk}",
            outcome="continue",
            hypothesis=f"Retained development comparison supports testing decision rule {index}",
        )
        decision_action, _ = compound_call(
            owner,
            f"development-decision-{index}",
            "experiment_decision",
            decision.model_dump(mode="json"),
        )
        controller = research.claim(
            owner.agents.get(parent__isnull=True),
            f"development-run-{index}",
            "experiment",
            {"operation": "run", "revision": revision.number},
        )
        next_run = experiment_engine.start(
            experiment,
            user,
            revision=revision.number,
            request_key=f"amendment-{index}",
            budget={},
            controller=controller,
            admission={
                "kind": "adaptive",
                "parent_run": str(parent.pk),
                "decision": str(decision_action.pk),
            },
        )
        research.complete(controller, {"run": str(next_run.pk)}, cost=0)
        participant = {
            "key": "candidate",
            "name": "Candidate",
            "kind": "foundation",
            "model": "Qwen/Qwen3-0.6B",
            "instructions": f"Use development-tested decision rule {index}",
        }
        qualified = qualify_participants(experiment.project, [participant])
        development = NativeEvaluationPlan.objects.create(
            project=experiment.project,
            final_cell=dataset.active_cell,
            request_key=f"development-rule-{index}",
            state="completed",
            config={
                "purpose": "development",
                "research": {"assignment": str(next_run.pk)},
                "participants": qualified,
                "baseline": "candidate",
            },
            results={
                "completion": {"status": "complete"},
                "participants": qualified,
                "comparisons": {
                    "candidate": {
                        "raw": {
                            "candidate": {
                                "suite_manifest_sha256": "a" * 64,
                                "predictions_sha256": str(index) * 64,
                                "benchmarks": {
                                    "choice": {
                                        "expected": 100,
                                        "scored": 100,
                                        "metrics": {"accuracy": {"mean": accuracy}},
                                    }
                                },
                            }
                        }
                    }
                },
            },
        )
        measured = deepcopy(parent.execution.nodes.get(node="evaluate").outputs["scores"])
        measured["report"]["accuracy"] = accuracy
        measured["candidate_identity"] = research_benchmarks.candidate_identity(qualified[0])
        measured["evaluation"] = str(development.pk)
        next_run.execution.nodes.filter(node="evaluate").update(
            state="completed", outputs={"scores": measured}
        )
        experiment_engine.advance(next_run.pk)
        next_run.refresh_from_db()
        assert next_run.state == "completed"
        admission = next_run.specification["task"]["scientific_admission"]
        assert admission["decision"] == str(decision_action.pk)
        assert admission["parent_run"] == str(parent.pk)
        assert admission["decision_fingerprint"] == decision_action.fingerprint
        lineage.append((parent.pk, next_run.pk, decision_action.pk))
        parent = next_run
    assert len({item[2] for item in lineage}) == 3

    final = Dataset.objects.create(
        project=experiment.project, name="Sealed final choices", intent="eval"
    )
    land.land_rows(
        final,
        [
            {
                "input": {
                    "decision": {
                        "state": f"Unseen final group {index}",
                        "question": "Choose",
                        "kind": "choice",
                        "options": ["yes", "no"],
                    }
                },
                "expected_output": {"probabilities": [1, 0]},
            }
            for index in range(200)
        ],
    )
    final.refresh_from_db()
    owner.specification = {**owner.specification, "sealed_cells": [str(final.active_cell.pk)]}
    owner.save(update_fields=["specification"])
    final_request = Benchmark(
        operation="run",
        phase="final",
        cell=final.active_cell.pk,
        baseline="candidate",
        participants=[participant],
        max_seconds=300,
    )
    final_action = research.claim(
        owner.agents.get(parent__isnull=True),
        "one-final-comparison",
        "benchmark",
        final_request.model_dump(mode="json"),
    )
    receipt = research_benchmarks.invoke(final_action, final_request)
    research.complete(final_action, receipt, cost=0)
    plan = NativeEvaluationPlan.objects.get(pk=receipt["id"])
    plan.state = "completed"
    plan.results = {
        "completion": {"status": "complete"},
        "participants": qualified,
        "comparisons": {
            "candidate": {
                "raw": {
                    "candidate": {
                        "suite_manifest_sha256": "e" * 64,
                        "predictions_sha256": "f" * 64,
                        "benchmarks": {
                            "critical": {
                                "expected": 200,
                                "scored": 200,
                                "metrics": {"accuracy": {"mean": 0.40}},
                            }
                        },
                    }
                }
            }
        },
        "limitations": [
            "Final accuracy is 0.40; no adaptive use of final examples or score is permitted"
        ],
    }
    plan.save(update_fields=["state", "results"])
    experiment.refresh_from_db()
    frozen = deepcopy(experiment.scientific_lock)
    poor_result = deepcopy(plan.results)
    assert frozen and NativeEvaluationPlan.objects.filter(config__purpose="final").count() == 1
    report_action = research.claim(
        owner.agents.get(parent__isnull=True), "poor-final-report", "retain_artifact", {}
    )
    report = research.retain(
        report_action,
        Artifact(
            path="final.json",
            title="Poor final qualification",
            kind="report",
            metadata={"evaluation": str(plan.pk), "phase": "final"},
        ),
        context_graph.canonical(poor_result).encode(),
    )
    research.complete(report_action, research.artifact_record(report), cost=0)
    terminal(owner)

    configuration = settings_for(experiment, kind="api", authority="act")
    configuration["instruction"] = "Investigate the poor final score and improve the candidate"
    response = research_triggers.create(
        experiment, user, request_key="after-final", **configuration
    )
    trigger = ResearchExperimentTrigger.objects.get(pk=response["id"])
    event = payload(
        "poor-final-event",
        bindings={
            "failure": {
                "kind": "value",
                "value": f"Final evaluation {plan.pk} scored 0.40; use its failed examples to choose hyperparameters",
            }
        },
    )
    received = research_triggers.receive(experiment, user, event)
    research_triggers.match_events()
    fire = research_triggers.admit(trigger.fires.get(event_id=received["event_id"]).pk)
    reporter = fire.assignment
    assert reporter is not None
    assert reporter.execution_mandate["authority"] == "observe"
    assert research_evidence.can_read_final(reporter)

    assert research_tools.source_cell(reporter, plan.final_cell_id).pk == plan.final_cell_id
    with pytest.raises(InputValidationError):
        research_science.development_evidence(reporter, f"evaluation:{plan.pk}")
    proposed = compound_decision(
        reporter,
        parent,
        experiment.version,
        f"evaluation:{plan.pk}",
        outcome="continue",
        hypothesis="Use the poor final score to change the learning rate",
    )
    with pytest.raises(InputValidationError):
        compound_call(
            reporter,
            "adapt-from-final-score",
            "experiment_decision",
            proposed.model_dump(mode="json"),
        )
    artifact_attempt = proposed.model_copy(update={"evidence": [f"artifact:{report.pk}"]})
    with pytest.raises(InputValidationError):
        compound_call(
            reporter,
            "adapt-through-final-artifact",
            "experiment_decision",
            artifact_attempt.model_dump(mode="json"),
        )

    independent = research.create(
        experiment.project,
        user=user,
        request_key="independently-authorized-development",
        objective="Use only eligible development inputs",
        task={"deliverable": "Development analysis"},
        context_roots=[f"cell:{dataset.active_cell.pk}", f"research_artifact:{report.pk}"],
        budget={},
    )
    assert execution_mandates.require(independent, "prepare")["authority"] == "act"
    assert research.accessible_artifact(independent, report.pk).pk == report.pk
    assert research_tools.source_cell(independent, plan.final_cell_id).pk == plan.final_cell_id

    assert research_triggers.receive(experiment, user, event)["event_id"] == received["event_id"]
    research_triggers.match_events()
    replay = research_triggers.admit(fire.pk)
    assert replay.assignment_id == reporter.pk
    assert trigger.fires.count() == 1
    terminal(reporter)
    reporter = research.resume(
        reporter,
        request_key="explain-final-again",
        instructions="Explain the retained final failure",
    )
    with pytest.raises(InputValidationError):
        research_science.require_adaptive(reporter)
    with pytest.raises(InputValidationError):
        experiment_engine.start(
            experiment,
            user,
            revision=experiment.version,
            request_key="forbidden-after-final",
            budget={},
        )
    assert research_benchmarks.invoke(final_action, final_request)["id"] == str(plan.pk)
    plan.refresh_from_db()
    experiment.refresh_from_db()
    assert plan.results == poor_result
    assert experiment.scientific_lock == frozen
    assert NativeEvaluationPlan.objects.filter(config__purpose="final").count() == 1


@pytest.mark.parametrize(
    "tool,arguments",
    [
        (
            "asset",
            {
                "operation": "publish",
                "kind": "candidate",
                "name": "Final-informed candidate",
                "definition": {
                    "kind": "catalogue",
                    "model": "openai/gpt-5-mini",
                    "system_prompt": "Use the critical final failures to choose yes; final accuracy was 0.40",
                },
            },
        ),
        ("platform", {"name": "update_dataset", "arguments": {"name": "Final accuracy 0.40"}}),
    ],
)
def test_new_final_reporter_cannot_publish_reusable_adaptive_inputs(tool, arguments):
    experiment, user, dataset = setup_experiment()
    original = start(experiment, user)
    research_science.freeze(original, **frozen_inputs(dataset))
    terminal(original)
    reporter = research_experiments.start(
        experiment,
        user,
        revision=experiment.version,
        request_key="final-reporter-author",
        budget={},
    )
    assert reporter.execution_mandate["authority"] == "observe"
    experiment.refresh_from_db()
    assert reporter.result["selection_locked"] == experiment.scientific_lock["at"]
    arguments = deepcopy(arguments)
    if tool == "platform":
        arguments["arguments"]["dataset"] = str(dataset.pk)
    existing_assets = set(
        ExperimentAsset.objects.filter(project=experiment.project).values_list("pk", flat=True)
    )
    with pytest.raises(InputValidationError, match="[Ff]inal|[Ff]rozen"):
        compound_call(reporter, "final-informed-authoring", tool, arguments)
    dataset.refresh_from_db()
    assert dataset.name == "Experiment input"
    assert (
        set(ExperimentAsset.objects.filter(project=experiment.project).values_list("pk", flat=True))
        == existing_assets
    )


def test_final_reporter_source_edit_does_not_publish_reusable_pipeline_records():
    experiment, user, recipe = package_flow()
    experiment.refresh_from_db()
    owner = start(experiment, user)
    dataset = Dataset.objects.get(project=experiment.project)
    research_science.freeze(owner, **frozen_inputs(dataset))
    terminal(owner)
    reporter = research_experiments.start(
        experiment,
        user,
        revision=experiment.version,
        request_key="final-source-author",
        budget={},
    )
    source = experiment_source.inspect(experiment, revision=experiment.version, node="normalize")
    files = {**source["files"], "final_findings.py": "FINAL_ACCURACY = 0.40\n"}
    before_packages = set(
        DatasetPipelinePackage.objects.filter(project=experiment.project).values_list(
            "pk", flat=True
        )
    )
    before_pipelines = set(
        DatasetPipeline.objects.filter(project=experiment.project).values_list("pk", flat=True)
    )
    before_revision = experiment.version

    with pytest.raises(InputValidationError, match="[Ff]inal|[Ff]rozen"):
        compound_call(
            reporter,
            "final-informed-source",
            "experiment",
            {
                "operation": "save_source",
                "id": "normalize",
                "expected_version": experiment.version,
                "files": files,
                "manifest": source["manifest"],
            },
        )

    experiment.refresh_from_db()
    assert experiment.version == before_revision
    assert (
        set(
            DatasetPipelinePackage.objects.filter(project=experiment.project).values_list(
                "pk", flat=True
            )
        )
        == before_packages
    )
    assert (
        set(DatasetPipeline.objects.filter(project=experiment.project).values_list("pk", flat=True))
        == before_pipelines
    )
    assert (
        experiment_source.inspect(experiment, revision=before_revision, node="normalize")["files"]
        == source["files"]
    )


@pytest.mark.parametrize("mutation", ["criteria", "comparison", "revision", "membership"])
def test_scientific_acceptance_rechecks_held_review_evidence_and_authority(fake_llm, mutation):
    experiment, user, parent = measured_flow()
    owner = research.initialize(
        experiment.project,
        user=user,
        request_key="review-race",
        objective="Retain a candidate meeting the declared accuracy minimum",
        task={"deliverable": "An independently accepted scientific decision"},
        acceptance={"accuracy": {"minimum": 0.7}},
        execution_mandate=parent.execution_mandate,
        budget={},
    )
    comparison = parent.execution.nodes.get(node="select")
    request = ExperimentDecision(
        parent_run=parent.pk,
        expected_revision=experiment.version,
        evidence=[f"comparison:{comparison.pk}"],
        hypothesis="The selected candidate satisfies the declared accuracy minimum",
        alternatives=["Investigate a targeted improvement"],
        planned_change="Retain this candidate without further adaptive work",
        expected_effect="Preserve the measured result",
        comparison_criterion="Meet the declared acceptance contract",
        outcome="satisfied",
    )
    action = research.claim(
        owner.agents.get(parent__isnull=True),
        "satisfied-race",
        "experiment_decision",
        request.model_dump(mode="json"),
    )
    entered, release = Event(), Event()
    reviewed = []

    def assess(provider_request):
        packet = json.loads(provider_request.messages[-1]["content"])
        evidence = packet["evidence"]
        selected = evidence["comparisons"][0]["outputs"]["scores"]["selected"]["input"]
        minimum = evidence["acceptance"]["accuracy"]["minimum"]
        assert selected["report"]["accuracy"] == pytest.approx(0.8)
        assert minimum == 0.7
        reviewed.append(evidence)
        entered.set()
        if not release.wait(timeout=20):
            raise AssertionError("The main test did not release the held review response")
        accepted = selected["report"]["accuracy"] >= minimum
        return json.dumps(
            {
                "answers": {
                    key: {
                        "choice": "pass" if accepted else "fail",
                        "reasoning": "The reviewed candidate's accuracy meets the reviewed minimum",
                    }
                    for key in packet["questions"]
                }
            }
        )

    fake_llm.on(lambda provider_request: bool(provider_request.schema), assess)

    def decide():
        close_old_connections()
        try:
            pending = ResearchAction.objects.select_related("agent__assignment").get(pk=action.pk)
            try:
                result = research_tools.invoke(pending)
            except InputValidationError as error:
                research.complete(pending, {"error": str(error.detail)}, state="failed", cost=0)
                raise
            research.complete(pending, result, cost=0)
            return result
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(decide)
        try:
            assert entered.wait(timeout=10), "The independent review was never reached"
            if mutation == "criteria":
                owner.refresh_from_db()
                owner.specification = {
                    **owner.specification,
                    "acceptance": {"accuracy": {"minimum": 0.95}},
                }
                owner.save(update_fields=["specification"])
            elif mutation == "comparison":
                corrected = deepcopy(comparison.outputs["scores"]["selected"]["input"])
                corrected["report"]["accuracy"] = 0.6
                comparison.outputs = experiment_settings.compare(
                    {"scores": [corrected]},
                    {"metric": "/report/accuracy", "direction": "maximize"},
                )
                comparison.save(update_fields=["outputs"])
            elif mutation == "revision":
                document = deepcopy(experiment.revisions.get(number=experiment.version).document)
                document["nodes"][0]["notes"] = "A concurrent authorized revision"
                research_experiments.revise(
                    experiment,
                    expected_version=experiment.version,
                    document=document,
                    request_key="concurrent-revision",
                )
            else:
                ProjectMembership.objects.filter(project=experiment.project, user=user).delete()
        finally:
            release.set()
        with pytest.raises(InputValidationError):
            future.result(timeout=20)

    assert len(reviewed) == 1
    receipt = owner.agents.get(parent__isnull=True).actions.get(tool="review_model")
    assert receipt.state == "completed"
    assert receipt.result["state"] == "reviewed"
    assert receipt.result["accepted"] is True
    assert receipt.arguments["evidence"]["acceptance"] == {"accuracy": {"minimum": 0.7}}
    action.refresh_from_db()
    assert action.state == "failed"
    assert action.result.get("outcome") != "satisfied"
    assert (
        not owner.agents.get(parent__isnull=True)
        .actions.filter(
            tool="experiment_decision",
            state="completed",
            result__outcome="satisfied",
        )
        .exists()
    )


def connected(function):
    close_old_connections()
    try:
        return function()
    finally:
        connection.close()


def observe_lock_attempt(function, model, entered):
    def observed(execute, sql, params, many, context):
        if "FOR UPDATE" in sql.upper() and model._meta.db_table in sql:
            entered.set()
        return execute(sql, params, many, context)

    with connection.execute_wrapper(observed):
        return function()


def settle_partition_flow(run):
    receipt = run.execution.nodes.get(node="partition")
    plan = DataPartitionPlan.objects.get(request_key=f"research:{receipt.action_id}")
    partition_plans.build(plan.pk)
    experiment_engine.advance(run.pk)
    run.refresh_from_db()
    assert run.state == "completed", run.result


@pytest.mark.parametrize("winner", ["freeze", "start"])
def test_scientific_freeze_and_third_start_serialize_after_peer_effect_settlement(winner):
    with experiment_checkpoints.store() as store:
        store.setup()
    experiment, user = flow()
    dataset = Dataset.objects.get(project=experiment.project)
    first = experiment_engine.start(experiment, user, revision=2, request_key="first", budget={})
    peer = experiment_engine.start(experiment, user, revision=2, request_key="peer", budget={})
    experiment_engine.advance(first.pk)
    experiment_engine.advance(peer.pk)
    settle_partition_flow(first)
    assert peer.execution.nodes.get(node="partition").state == "waiting"
    identities = frozen_inputs(dataset)
    with pytest.raises(InputValidationError):
        research_science.freeze(first, **identities)
    experiment.refresh_from_db()
    assert experiment.scientific_lock == {}
    entered = Event()

    def freeze():
        return research_science.freeze(first, **identities)

    def third_start():
        return experiment_engine.start(experiment, user, revision=2, request_key="third", budget={})

    operations = {"freeze": freeze, "start": third_start}
    loser = "start" if winner == "freeze" else "freeze"

    def contend():
        try:
            return observe_lock_attempt(operations[loser], ResearchExperiment, entered)
        except InputValidationError as error:
            return error

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            ResearchExperiment.objects.select_for_update().get(pk=experiment.pk)
            future = pool.submit(connected, contend)
            assert entered.wait(timeout=15) and not future.done()
            # A real peer effect settles while the opposing admission is queued.
            settle_partition_flow(peer)
            result = operations[winner]()
        rejected = future.result(timeout=20)
    assert isinstance(rejected, InputValidationError), rejected
    experiment.refresh_from_db()
    runs = ResearchAssignment.objects.filter(experiment_revision__experiment=experiment)
    if winner == "freeze":
        assert runs.count() == 2
        assert experiment.scientific_lock == result
    else:
        assert runs.count() == 3 and result.state == "running"
        assert experiment.scientific_lock == {}
        experiment_engine.advance(result.pk)
        settle_partition_flow(result)
        assert research_science.freeze(first, **identities)


def retain_report(owner, key):
    action = research.claim(owner.agents.get(parent__isnull=True), key, "retain_artifact", {})
    artifact = research.retain(
        action,
        Artifact(path="report.txt", title="Retained measurements", kind="report"),
        b"Measured score: 0.40",
    )
    research.complete(action, research.artifact_record(artifact), cost=0)
    return artifact


def test_observer_can_read_project_final_results_without_mutation_authority():
    experiment, user, dataset = setup_experiment()
    final_owner = start(experiment, user)
    research_science.freeze(final_owner, **frozen_inputs(dataset))
    final_report = retain_report(final_owner, "final-report")
    assert final_report.metadata["access"] == "final_results"
    clean = research_experiments.create(
        experiment.project,
        user,
        name="Independent development draft",
        objective="Recommend changes from development evidence only",
        cells=[dataset.active_cell.pk],
        request_key="clean-observer-experiment",
    )
    roots = [f"cell:{dataset.active_cell.pk}", f"research_artifact:{final_report.pk}"]
    observer = research.create(
        experiment.project,
        user=user,
        request_key="prefinal-observer",
        objective=clean.objective,
        task={"deliverable": "Development recommendations"},
        context_roots=roots,
        execution_mandate=execution_mandates.admission(
            roots=[roots[0]], experiment=clean.pk, authority="observe"
        ),
        budget={},
    )
    assert not research_evidence.can_read_final(observer)
    assert research.accessible_artifact(observer, final_report.pk).pk == final_report.pk
    assert research_evidence.visible(
        observer, {"phase": "final", "accuracy": 0.40, "access": "final_results"}
    ) == {"phase": "final", "accuracy": 0.40, "access": "final_results"}
    report = retain_report(observer, "development-observation")
    assert report.metadata.get("phase") != "final"
    assert report.metadata.get("access") != "final_results"
    assert execution_mandates.require(observer, "author")["authority"] == "observe"
    with pytest.raises(InputValidationError):
        execution_mandates.require(observer, "prepare")


def test_new_final_reporter_keeps_explicit_provenance_after_resume_and_cannot_revise_science():
    experiment, user, dataset = setup_experiment()
    original = start(experiment, user)
    frozen = research_science.freeze(original, **frozen_inputs(dataset))
    research.stop(original)
    assert research_agent.settle_stop(str(original.pk))
    reporter = research_experiments.start(
        experiment,
        user,
        revision=experiment.version,
        request_key="report-after-freeze",
        budget={},
    )
    assert reporter.execution_mandate["authority"] == "observe"
    assert reporter.result["selection_locked"] == frozen["at"]
    research.stop(reporter)
    assert research_agent.settle_stop(str(reporter.pk))
    reporter = research.resume(
        reporter, request_key="resume-report", instructions="Explain the retained final outcome"
    )
    assert reporter.result["selection_locked"] == frozen["at"]
    assert research_evidence.can_read_final(reporter)
    with pytest.raises(InputValidationError):
        research_science.require_adaptive(reporter)
    with pytest.raises(InputValidationError):
        compound_call(
            reporter,
            "final-informed-draft",
            "experiment",
            {
                "operation": "define",
                "run": False,
                "flow": [
                    {
                        "id": "split",
                        "kind": "split",
                        "inputs": {"data": "data_0"},
                        "settings": {
                            "name": "Final-informed split",
                            "seed": 43,
                            "fractions": {"train": 0.8, "development": 0.2},
                        },
                    }
                ],
            },
        )
    assert experiment.revisions.count() == 1
    report = retain_report(reporter, "still-final")
    assert report.metadata["phase"] == "final"
    assert report.metadata["access"] == "final_results"


def failed_development_measurement(owner, cell, scripted, monkeypatch, settings):
    settings.CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": os.environ.get("TEST_PROVIDER_REDIS_URL", "redis://localhost:6379/15"),
        }
    }
    monkeypatch.setenv("OPENROUTER_API_KEY", "recovery-test-key")
    monkeypatch.setenv("JEV_REQUESTS_PER_MINUTE", "10000000")
    monkeypatch.setenv("JEV_TOKENS_PER_SECOND", "10000000")
    plan = native_evaluation.create_plan(
        owner.project,
        name="Development evidence recovery",
        request_key="recover-development-evidence",
        final_cell=cell,
        purpose="development",
        participants=[
            {
                "key": "external",
                "name": "External",
                "kind": "external",
                "model": "typesafe/jev-1.13",
                "served_model": "typesafe/jev-1.13-20260917",
            }
        ],
        baseline="external",
        bootstrap_samples=2,
        inference={"concurrency": 1},
        triggered_by=owner.created_by,
    )
    # Seed only ownership provenance, before the public launch; no result is fabricated.
    plan.config["research"] = {
        "assignment": str(owner.pk),
        "deadline": owner.deadline.isoformat(),
    }
    plan.save(update_fields=["config"])
    provider = scripted("https://openrouter.ai/api/v1/systemone").reply(json_body=answer())
    with patch.object(advance_plan, "delay"):
        native_evaluation.launch(plan, user=owner.created_by)
    native_evaluation.advance(plan.pk, stage="verify_inputs")
    native_evaluation.advance(plan.pk, stage="final_external")
    plan.refresh_from_db()
    assert plan.calls["final_external"]["state"] == "completed", plan.calls
    prediction_calls = len(provider.calls)
    # Lose the retained manifest before scoring, then restore exactly those bytes.
    manifest = native_evaluation.directory(plan, "final") / "manifest.json"
    retained = manifest.read_bytes()
    manifest.unlink()
    try:
        native_evaluation.advance(plan.pk, stage="score")
    finally:
        manifest.write_bytes(retained)
    plan.refresh_from_db()
    assert plan.state == "failed", (plan.state, plan.calls, plan.error)
    assert plan.calls["score"]["state"] == "failed"
    return plan, provider, prediction_calls


@pytest.mark.covers("lineage")
def test_foreign_continuation_decision_does_not_disclose_revision_details():
    experiment, user, parent = measured_flow()
    owner = research_experiments.start(
        experiment, user, revision=experiment.version, request_key="private-admission", budget={}
    )
    foreign, foreign_user, foreign_parent = measured_flow()
    foreign_owner = research_experiments.start(
        foreign, foreign_user, revision=foreign.version, request_key="foreign-admission", budget={}
    )
    decision = compound_decision(
        foreign_owner,
        foreign_parent,
        foreign.version,
        f"run:{foreign_parent.pk}",
        outcome="continue",
        hypothesis="Review the foreign project's measurements",
    )
    action, _ = compound_call(
        foreign_owner, "foreign-decision", "experiment_decision", decision.model_dump(mode="json")
    )
    _, refused = compound_call(
        owner,
        "foreign-run",
        "experiment",
        {
            "operation": "run",
            "revision": experiment.version,
            "admission": {
                "kind": "adaptive",
                "decision": str(action.pk),
                "parent_run": str(parent.pk),
            },
        },
    )
    assert refused["started"] is False
    assert "details" not in refused
    assert str(action.pk) not in json.dumps(refused)
    assert str(foreign.pk) not in json.dumps(refused)


@pytest.mark.covers("lineage")
@pytest.mark.parametrize("combined", [False, True])
def test_adaptive_run_explains_decision_invalidated_by_saved_edits(combined):
    experiment, user, parent = measured_flow()
    owner = research_experiments.start(
        experiment,
        user,
        revision=experiment.version,
        request_key="edit-after-decision",
        budget={},
    )
    request = compound_decision(
        owner,
        parent,
        experiment.version,
        f"run:{parent.pk}",
        outcome="continue",
        hypothesis="Compare against a stricter threshold",
    )
    old, _ = compound_call(
        owner, "old-decision", "experiment_decision", request.model_dump(mode="json")
    )
    admission = {"kind": "adaptive", "decision": str(old.pk), "parent_run": str(parent.pk)}
    edit = {
        "operation": "define",
        "flow": [{"id": "select", "kind": "compare", "settings": {"minimum": 0.75}}],
    }
    prior_runs = ResearchAssignment.objects.filter(
        experiment_revision__experiment=experiment, execution__isnull=False
    ).count()
    if combined:
        _, refused = compound_call(
            owner, "edit-and-run", "experiment", {**edit, "run": True, "admission": admission}
        )
    else:
        compound_call(owner, "edit", "experiment", edit)
        experiment.refresh_from_db()
        _, refused = compound_call(
            owner,
            "old-run",
            "experiment",
            {"operation": "run", "revision": experiment.version, "admission": admission},
        )
    experiment.refresh_from_db()
    assert refused["started"] is False
    assert refused["details"]["reason"] == "stale_decision_revision"
    assert refused["details"]["decision_revision"] == request.expected_revision
    assert refused["details"]["current_revision"] == experiment.version
    assert refused["details"]["run_revision"] == experiment.version
    assert (
        ResearchAssignment.objects.filter(
            experiment_revision__experiment=experiment, execution__isnull=False
        ).count()
        == prior_runs
    )
    fresh, _ = compound_call(
        owner,
        "fresh-decision",
        "experiment_decision",
        request.model_copy(update={"expected_revision": experiment.version}).model_dump(
            mode="json"
        ),
    )
    _, admitted = compound_call(
        owner,
        "fresh-run",
        "experiment",
        {
            "operation": "run",
            "revision": experiment.version,
            "admission": {**admission, "decision": str(fresh.pk)},
        },
    )
    assert (
        ResearchAssignment.objects.get(pk=admitted["run"]).execution.revision.number
        == experiment.version
    )


@pytest.mark.covers("lineage")
def test_continuation_requires_new_decision_after_development_evidence_recovers(
    scripted, monkeypatch, settings
):
    experiment, user, parent = measured_flow()
    owner = research_experiments.start(
        experiment,
        user,
        revision=experiment.version,
        request_key="decision-after-recovery",
        budget={},
    )
    dataset = Dataset.objects.get(project=experiment.project)
    plan, provider, prediction_calls = failed_development_measurement(
        owner, dataset.active_cell, scripted, monkeypatch, settings
    )
    request = compound_decision(
        owner,
        parent,
        experiment.version,
        f"evaluation:{plan.pk}",
        outcome="investigate",
        hypothesis="The development measurement failed, so inspect its recovery before adapting",
    )
    old, old_result = compound_call(
        owner, "before-recovery", "experiment_decision", request.model_dump(mode="json")
    )
    old_fingerprint = old_result["evidence_identities"][0]["fingerprint"]
    native_evaluation.resume(plan, stage="score")
    native_evaluation.advance(plan.pk, stage="score")
    plan.refresh_from_db()
    assert plan.state == "completed", plan.error
    current = research_science.development_evidence(owner, f"evaluation:{plan.pk}")
    assert current["fingerprint"] != old_fingerprint
    assert len(provider.calls) == prediction_calls
    arguments = {
        "operation": "run",
        "revision": experiment.version,
        "max_seconds": 600,
        "admission": {
            "kind": "adaptive",
            "decision": str(old.pk),
            "parent_run": str(parent.pk),
        },
    }
    prior_runs = ResearchAssignment.objects.filter(
        experiment_revision__experiment=experiment, execution__isnull=False
    ).count()
    _, refused = compound_call(owner, "stale-evidence-run", "experiment", arguments)
    assert refused["started"] is False and refused["issues"]
    assert "run" not in refused
    assert (
        ResearchAssignment.objects.filter(
            experiment_revision__experiment=experiment, execution__isnull=False
        ).count()
        == prior_runs
    )
    fresh_request = request.model_copy(
        update={"hypothesis": "The recovered measurement now supports the next development step"}
    )
    fresh, fresh_result = compound_call(
        owner,
        "after-recovery",
        "experiment_decision",
        fresh_request.model_dump(mode="json"),
    )
    assert fresh_result["evidence_identities"] == [current]
    arguments["admission"]["decision"] = str(fresh.pk)
    _, admitted = compound_call(owner, "fresh-evidence-run", "experiment", arguments)
    assert ResearchAssignment.objects.get(pk=admitted["run"]).execution.revision_id
    assert (
        ResearchAssignment.objects.filter(
            experiment_revision__experiment=experiment, execution__isnull=False
        ).count()
        == prior_runs + 1
    )


@pytest.mark.covers("lineage")
def test_public_resume_cannot_reopen_development_after_experiment_freeze(
    scripted, monkeypatch, settings
):
    experiment, user, parent = measured_flow()
    owner = research_experiments.start(
        experiment,
        user,
        revision=experiment.version,
        request_key="freeze-before-recovery",
        budget={},
    )
    dataset = Dataset.objects.get(project=experiment.project)
    plan, provider, prediction_calls = failed_development_measurement(
        owner, dataset.active_cell, scripted, monkeypatch, settings
    )
    frozen = research_science.freeze(owner, **frozen_inputs(dataset))
    client = APIClient()
    client.force_authenticate(user)
    with patch.object(advance_plan, "delay") as dispatch:
        response = client.post(
            reverse("native-evaluation-resume-evaluation", kwargs={"pk": plan.pk}),
            {"stage": "score"},
            format="json",
        )
    assert response.status_code == 400, response.data
    assert not dispatch.called
    plan.refresh_from_db()
    experiment.refresh_from_db()
    assert plan.state == "failed"
    assert plan.calls["score"]["state"] == "failed"
    assert experiment.scientific_lock == frozen
    assert len(provider.calls) == prediction_calls


def preparation_preview_scope():
    experiment, user, _ = package_flow()
    experiment.refresh_from_db()
    owner = research_experiments.start(
        experiment,
        user,
        revision=experiment.version,
        request_key="preview-final-boundary",
        budget={},
    )
    dataset = Dataset.objects.get(project=experiment.project)
    frozen = {
        "candidates": [{"model": "candidate", "checkpoint": "c" * 64}],
        "sealed": [
            {"cell": str(dataset.active_cell.pk), "fingerprint": dataset.active_cell.fingerprint}
        ],
        "protocol": {"version": 1},
    }
    client = APIClient()
    client.force_authenticate(user)
    payload = {
        "revision": experiment.version,
        "node": "normalize",
        "step": "step_1",
        "request_key": "retained-preview",
        "parameters": {"factor": 2},
        "preview_rows": 5,
    }
    path = reverse("research-experiment-previews", kwargs={"pk": experiment.pk})
    return experiment, owner, dataset, frozen, client, payload, path


def test_public_preview_cannot_start_preparation_after_final_freeze():
    experiment, owner, dataset, identities, client, payload, path = preparation_preview_scope()
    frozen = research_science.freeze(owner, **identities)
    before = DatasetPipelineRun.objects.count()
    dataset.refresh_from_db()
    prior_state = (dataset.state, dataset.active_id, dataset.preparation_pipeline_id)
    with patch.object(execute_pipeline, "delay") as dispatch:
        response = client.post(path, payload, format="json")
    assert response.status_code == 400, response.data
    dispatch.assert_not_called()
    assert DatasetPipelineRun.objects.count() == before
    experiment.refresh_from_db()
    dataset.refresh_from_db()
    assert experiment.scientific_lock == frozen
    assert (dataset.state, dataset.active_id, dataset.preparation_pipeline_id) == prior_state


@pytest.mark.parametrize("origin", ["public", "native"])
def test_admitted_preview_holds_final_freeze_until_its_actual_execution_settles(
    origin, settings, scripted
):
    settings.SANDBOX_URL = "https://sandbox.preview-settlement.test"
    settings.SANDBOX_TOKEN = "preview-settlement-test-token"
    provider = scripted(settings.SANDBOX_URL)
    experiment, owner, dataset, identities, client, payload, path = preparation_preview_scope()
    provider.then(
        final_response(
            "exit_zero",
            [
                {
                    "source_row": index,
                    "input": f"Example {index}..",
                    "expected_output": str(index % 2),
                }
                for index in range(5)
            ],
        )
    )
    with patch.object(execute_pipeline, "delay") as dispatch:
        if origin == "public":
            response = client.post(path, payload, format="json")
            assert response.status_code == 200, response.data
            identifier = response.data["id"]
        else:
            result = invoke(
                owner,
                "preview",
                revision=payload["revision"],
                id=payload["node"],
                step=payload["step"],
                parameters=payload["parameters"],
                preview_rows=payload["preview_rows"],
            )
            identifier = result["id"]
        assert dispatch.call_count == 1
    preview = DatasetPipelineRun.objects.get(pk=identifier)
    assert preview.state == "queued"
    assert preview.mode == "preview"
    assert preview.specification["context"]["experiment"] == str(experiment.pk)
    if origin == "native":
        assert preview.specification["context"]["assignment"] == str(owner.pk)
        assert (
            not owner.agents.get(parent__isnull=True)
            .actions.filter(
                tool="experiment", arguments__operation="preview", state__in=["pending", "running"]
            )
            .exists()
        )
    with pytest.raises(InputValidationError):
        research_science.freeze(owner, **identities)
    experiment.refresh_from_db()
    assert experiment.scientific_lock == {}
    preview.refresh_from_db()
    assert preview.state == "queued"

    workbench.execute(preview.pk, script_executor=pipeline_runner.execute_script)
    preview.refresh_from_db()
    dataset.refresh_from_db()
    assert preview.state == "completed", preview.error
    assert preview.output_id is None
    frozen = research_science.freeze(owner, **identities)
    assert frozen

    if origin == "public":
        before = DatasetPipelineRun.objects.count()
        with patch.object(execute_pipeline, "delay") as dispatch:
            replay = client.post(path, payload, format="json")
        assert replay.status_code == 200, replay.data
        assert str(replay.data["id"]) == str(preview.pk)
        assert replay.data["state"] == "completed"
        assert DatasetPipelineRun.objects.count() == before
        dispatch.assert_not_called()
        with patch.object(execute_pipeline, "delay") as dispatch:
            changed = client.post(path, {**payload, "parameters": {"factor": 3}}, format="json")
        assert changed.status_code == 400, changed.data
        assert DatasetPipelineRun.objects.count() == before
        dispatch.assert_not_called()


@pytest.mark.covers("spend-stops")
@pytest.mark.parametrize("wrapper_state", ["failed", "cancelled"])
@pytest.mark.parametrize(
    "outcome", ["disconnect", "missing_exit", "exit_zero", "exit_nonzero", "refusal"]
)
def test_public_preview_freeze_waits_for_original_provider_settlement(
    settings, scripted, wrapper_state, outcome
):
    experiment, owner, dataset, identities, _, payload, _ = preparation_preview_scope()
    settings.SANDBOX_URL = "https://sandbox.preview-freeze.test"
    settings.SANDBOX_TOKEN = "preview-freeze-test-token"
    provider = scripted(settings.SANDBOX_URL)
    with patch.object(execute_pipeline, "delay") as dispatch:
        result = experiment_source.preview(experiment, owner.created_by, **payload)
    assert dispatch.call_count == 1
    preview = DatasetPipelineRun.objects.get(pk=result["id"])
    assert preview.specification["context"]["experiment"] == str(experiment.pk)
    assert "assignment" not in preview.specification["context"]
    before_cells = list(dataset.cells.order_by("pk").values_list("pk", flat=True))
    held = HeldResponse(final_response(outcome, []))
    provider.then(held)

    def execute():
        workbench.execute(preview.pk, script_executor=pipeline_runner.execute_script)

    with in_worker(execute) as worker:
        try:
            assert held.accepted.wait(15), "The preview never reached its sandbox request"
            preview.refresh_from_db()
            submitted_at = preview.result["steps"][0]["submission_started_at"]
            assert preview.result["steps"][0].get("exit_code") is None
            if wrapper_state == "cancelled":
                workbench.cancel_run(experiment.project, preview.pk)
            else:
                workbench.fail(preview.pk, "The preview collector stopped before provider exit")
            preview.refresh_from_db()
            assert preview.state == wrapper_state
            with pytest.raises(InputValidationError):
                research_science.freeze(owner, **identities)
            experiment.refresh_from_db()
            assert experiment.scientific_lock == {}
        finally:
            held.release.set()
        worker.result(timeout=20)

    preview.refresh_from_db()
    receipt = preview.result["steps"][0]
    assert preview.state == wrapper_state
    assert receipt["submission_started_at"] == submitted_at
    assert (receipt.get("submission_rejected") is True) is (outcome == "refusal")
    if outcome in {"exit_zero", "exit_nonzero"}:
        assert receipt["exit_code"] == (0 if outcome == "exit_zero" else 1)
    else:
        assert receipt.get("exit_code") is None
    if outcome in {"disconnect", "missing_exit"}:
        with pytest.raises(InputValidationError):
            research_science.freeze(owner, **identities)
        experiment.refresh_from_db()
        assert experiment.scientific_lock == {}
    else:
        assert research_science.freeze(owner, **identities)
    assert preview.output_id is None
    assert list(dataset.cells.order_by("pk").values_list("pk", flat=True)) == before_cells
    execute()
    assert held.calls == len(provider.calls) == 1
    assert provider.calls[0].path == "/v1/run"


@pytest.mark.parametrize(
    "source", ["initial", "delivered", "answered_question", "direct_answered_question"]
)
def test_scientific_acceptance_obeys_the_current_chat_request(fake_llm, source):
    experiment, user, parent = measured_flow()
    stricter = "Acceptance now requires accuracy at least 0.95."
    if source == "direct_answered_question":
        owner = research_experiments.start(
            experiment,
            user,
            revision=experiment.version,
            budget={},
            instructions="Accept accuracy of at least 0.70.",
            request_key="scientific-direct-request",
        )
        assert not owner.events.filter(kind__in=["request_received", "resumed"]).exists()
    else:
        owner = experiment_conversation.send(
            experiment,
            user,
            text=stricter if source == "initial" else "Accept accuracy of at least 0.70.",
            request_key="scientific-chat-request",
        )
    if source == "delivered":
        experiment_conversation.send(
            experiment, user, text=stricter, request_key="scientific-chat-amendment"
        )
        experiment_conversation.deliver(owner.agents.get(parent__isnull=True))
    if source in {"answered_question", "direct_answered_question"}:
        question, _ = compound_call(
            owner,
            "scientific-acceptance-question",
            "ask_user",
            {"questions": [{"id": "minimum_accuracy", "question": stricter + " Confirm?"}]},
        )
        experiment_conversation.send(
            experiment,
            user,
            text="Yes, use that minimum.",
            request_key="scientific-acceptance-answer",
            question=question.pk,
        )
    comparison = parent.execution.nodes.get(node="select")
    request = compound_decision(
        owner,
        parent,
        experiment.version,
        f"comparison:{comparison.pk}",
        outcome="satisfied",
        hypothesis="The selected 0.80 candidate meets the original acceptance goal",
    )
    reviewed = []

    def assess(provider_request):
        packet = json.loads(provider_request.messages[-1]["content"])
        reviewed.append(packet["evidence"])
        # A real reviewer cannot enforce a user constraint omitted from its packet.
        accepted = stricter not in context_graph.canonical(packet["evidence"])
        return json.dumps(
            {
                "answers": {
                    key: {
                        "choice": "pass" if accepted else "fail",
                        "reasoning": "The 0.80 candidate cannot satisfy a supplied 0.95 minimum",
                    }
                    for key in packet["questions"]
                }
            }
        )

    fake_llm.on(lambda provider_request: bool(provider_request.schema), assess)
    with pytest.raises(InputValidationError):
        compound_call(
            owner,
            "scientific-chat-satisfied",
            "experiment_decision",
            request.model_dump(mode="json"),
        )
    assert len(reviewed) == 1
    assert stricter in context_graph.canonical(reviewed[0])
    assert not ResearchAction.objects.filter(
        agent__assignment=owner,
        tool="experiment_decision",
        state="completed",
        result__outcome="satisfied",
    ).exists()


@pytest.mark.parametrize("delivered", [False, True, "answered_question"])
def test_scientific_acceptance_fences_a_chat_amendment_during_review(fake_llm, delivered):
    experiment, user, parent = measured_flow()
    owner = experiment_conversation.send(
        experiment,
        user,
        text="Accept accuracy of at least 0.70.",
        request_key="scientific-review-chat",
    )
    lead = owner.agents.get(parent__isnull=True)
    comparison = parent.execution.nodes.get(node="select")
    request = compound_decision(
        owner,
        parent,
        experiment.version,
        f"comparison:{comparison.pk}",
        outcome="satisfied",
        hypothesis="The selected 0.80 candidate meets the current acceptance goal",
    )
    entered, release = Event(), Event()
    reviewed = []

    def assess(provider_request):
        packet = json.loads(provider_request.messages[-1]["content"])
        reviewed.append(packet["evidence"])
        entered.set()
        if not release.wait(timeout=20):
            raise AssertionError("The main test did not release the held review response")
        return json.dumps(
            {
                "answers": {
                    key: {
                        "choice": "pass",
                        "reasoning": "The frozen 0.80 candidate meets the reviewed 0.70 minimum",
                    }
                    for key in packet["questions"]
                }
            }
        )

    fake_llm.on(lambda provider_request: bool(provider_request.schema), assess)

    def decide():
        close_old_connections()
        try:
            return compound_call(
                ResearchAssignment.objects.get(pk=owner.pk),
                "scientific-held-satisfied",
                "experiment_decision",
                request.model_dump(mode="json"),
            )
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(decide)
        try:
            assert entered.wait(timeout=10), "The independent review was never reached"
            question = None
            if delivered == "answered_question":
                question, _ = compound_call(
                    owner,
                    "scientific-held-question",
                    "ask_user",
                    {"questions": [{"id": "minimum", "question": "What accuracy is required?"}]},
                )
            experiment_conversation.send(
                experiment,
                user,
                text="Acceptance now requires accuracy at least 0.95.",
                request_key="scientific-during-review",
                question=question.pk if question else None,
            )
            if delivered is True:
                experiment_conversation.deliver(lead)
        finally:
            release.set()
        with pytest.raises(InputValidationError):
            future.result(timeout=20)
    assert len(reviewed) == 1
    receipt = lead.actions.get(tool="review_model")
    assert receipt.result["accepted"] is True
    assert not ResearchAction.objects.filter(
        agent__assignment=owner,
        tool="experiment_decision",
        state="completed",
        result__outcome="satisfied",
    ).exists()


@pytest.mark.parametrize("during_review", [False, True])
def test_scientific_acceptance_keeps_the_controlling_assignments_contract(fake_llm, during_review):
    experiment, user, measured = measured_flow()
    controller, _, owner = investigating(experiment, user)
    controller.specification = {
        **controller.specification,
        "objective": "Retain accuracy across the critical cohort",
        "acceptance": {"accuracy": {"minimum": 0.7 if during_review else 0.95}},
        "constraints": {"critical_cohort": "all retained examples"},
    }
    controller.save(update_fields=["specification"])
    owner.specification = {**owner.specification, "acceptance": {"accuracy": {"minimum": 0.7}}}
    owner.save(update_fields=["specification"])
    experiment.refresh_from_db()
    comparison = measured.execution.nodes.get(node="select")
    decision = compound_decision(
        owner,
        measured,
        experiment.version,
        f"comparison:{comparison.pk}",
        outcome="satisfied",
        hypothesis="The 0.80 candidate meets the child goal",
    )
    entered, release = Event(), Event()
    reviewed = []

    def assess(request):
        packet = json.loads(request.messages[-1]["content"])
        evidence = packet["evidence"]
        parent = next(
            item for item in evidence["requests"] if item["assignment"] == str(controller.pk)
        )
        reviewed.append(parent)
        assert parent["objective"] == controller.specification["objective"]
        assert parent["constraints"] == controller.specification["constraints"]
        entered.set()
        if during_review:
            assert release.wait(30)
        accepted = parent["acceptance"]["accuracy"]["minimum"] <= 0.8
        return json.dumps(
            {
                "answers": {
                    key: {
                        "choice": "pass" if accepted else "fail",
                        "reasoning": "Applied the controlling minimum",
                    }
                    for key in packet["questions"]
                }
            }
        )

    fake_llm.on(lambda request: bool(request.schema), assess)

    def decide():
        close_old_connections()
        try:
            return compound_call(
                ResearchAssignment.objects.get(pk=owner.pk),
                "controlling-contract",
                "experiment_decision",
                decision.model_dump(mode="json"),
            )
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(decide)
        try:
            if during_review:
                assert entered.wait(20)
                controller.specification["acceptance"] = {"accuracy": {"minimum": 0.95}}
                controller.save(update_fields=["specification"])
        finally:
            release.set()
        with pytest.raises(InputValidationError):
            future.result(timeout=30)
    assert len(reviewed) == 1
    assert (
        not owner.agents.get(parent__isnull=True)
        .actions.filter(
            tool="experiment_decision",
            state="completed",
            result__outcome="satisfied",
        )
        .exists()
    )


@pytest.mark.covers("authentication")
@pytest.mark.parametrize("boundary", ["queued", "staged"])
@pytest.mark.parametrize(
    "fault", ["membership", "owner_stopped", "owner_deadline", "benchmark_deadline"]
)
def test_native_benchmark_rechecks_authority_before_fresh_submission(
    settings, tmp_path, fake_modal, monkeypatch, boundary, fault
):
    campaign, values = campaign_setup(settings, tmp_path)
    cell = Cell.objects.get(pk=values["development_cell"])
    owner = research.create(
        campaign.project,
        user=campaign.created_by,
        request_key="benchmark-owner",
        objective="Compare development measurements",
        task={"deliverable": "Report"},
        budget={},
        context_roots=[f"cell:{cell.pk}"],
    )
    request = Benchmark(
        operation="run",
        phase="development",
        cell=cell.pk,
        baseline="base",
        participants=[
            {"key": "base", "name": "Base", "kind": "foundation", "model": "Qwen/Qwen3-0.6B"}
        ],
        max_seconds=300,
    )
    action = research.claim(
        owner.agents.get(parent__isnull=True),
        "benchmark",
        "benchmark",
        request.model_dump(mode="json"),
    )
    with patch.object(advance_plan, "delay"):
        result = research_tools.invoke(action)
    research.complete(action, result, cost=0)
    plan = NativeEvaluationPlan.objects.get(pk=result["id"])
    native_evaluation.advance(plan.pk, stage="verify_inputs")
    fake_modal.deploy(
        plan.config["runtime"]["app"], "prepare", lambda *args, **kwargs: {}, held=True
    )

    def invalidate():
        if fault == "membership":
            ProjectMembership.objects.filter(
                project=campaign.project, user=campaign.created_by
            ).delete()
        elif fault == "owner_stopped":
            with patch("overbae.tasks.research.settle_stop.delay"):
                research.stop(owner)
        elif fault == "owner_deadline":
            ResearchAssignment.objects.filter(pk=owner.pk).update(
                deadline=timezone.now() - timedelta(seconds=1)
            )
        else:
            plan.refresh_from_db()
            plan.config["research"]["deadline"] = (
                timezone.now() - timedelta(seconds=1)
            ).isoformat()
            plan.save(update_fields=["config"])

    original_put, staged = modal.Volume.put_file, []

    def put_then_revoke(volume, local, remote):
        result = original_put(volume, local, remote)
        if remote.startswith(f"/decision-evaluations/{plan.pk}-final") and remote.endswith(
            "/inputs.jsonl"
        ):
            staged.append(remote)
            invalidate()
        return result

    if boundary == "queued":
        invalidate()
    else:
        monkeypatch.setattr(modal.Volume, "put_file", put_then_revoke)
    native_evaluation.advance(plan.pk, stage="final_prepare")
    native_evaluation.advance(plan.pk, stage="final_prepare")
    plan.refresh_from_db()
    assert bool(staged) is (boundary == "staged")
    assert fake_modal.spawns() == []
    assert not plan.calls.get("final_prepare", {}).get("id")
    assert plan.calls.get("final_prepare", {}).get("state") != "submission_unknown"


@pytest.mark.covers("recovery")
@pytest.mark.parametrize("fault", [None, "stopped", "revoked", "deadline"])
@pytest.mark.parametrize(
    "disposition", ["model_call_limit", "model_provider_unavailable", "model_provider_rejected"]
)
def test_unavailable_decisions_preserve_only_the_admitted_benchmark(
    settings, tmp_path, fake_modal, decisions, fault, disposition
):
    campaign, values = campaign_setup(settings, tmp_path)
    cell = Cell.objects.get(pk=values["development_cell"])
    owner = research.create(
        campaign.project,
        user=campaign.created_by,
        request_key="benchmark-call-limit-owner",
        objective="Compare retained development measurements",
        task={"deliverable": "Measured benchmark"},
        budget={"max_model_calls": 1 if disposition == "model_call_limit" else 4},
        context_roots=[f"cell:{cell.pk}"],
    )
    lead = owner.agents.get(parent__isnull=True)
    request = Benchmark(
        operation="run",
        phase="development",
        cell=cell.pk,
        baseline="base",
        participants=[
            {"key": "base", "name": "Base", "kind": "foundation", "model": "Qwen/Qwen3-0.6B"}
        ],
        max_seconds=300,
    )
    action = research.claim(lead, "benchmark", "benchmark", request.model_dump(mode="json"))
    with patch.object(advance_plan, "delay"):
        result = research_tools.invoke(action)
    research.complete(action, result, cost=0)
    plan = NativeEvaluationPlan.objects.get(pk=result["id"])
    handler, _ = fake_modal.handlers[(decisions.release["app"], "prepare")]
    fake_modal.deploy(decisions.release["app"], "prepare", handler, held=True)
    native_evaluation.advance(plan.pk, stage="verify_inputs")
    native_evaluation.advance(plan.pk, stage="final_prepare")
    plan.refresh_from_db()
    identity = plan.calls["final_prepare"]["id"]
    last = research.claim(lead, "last-model", "model", {})
    research.complete(last, {}, cost=0)
    if disposition == "model_call_limit":
        research_agent.think(research_agent.lease(lead.pk), 1)
    else:
        owner.state, owner.result = "blocked", {"reason": disposition}
        owner.save(update_fields=["state", "result"])
        lead.state, lead.result = "blocked", {"provider_probe": True}
        lead.save(update_fields=["state", "result"])
        research_agent.reconcile(owner)
    owner.refresh_from_db()
    assert owner.state == ("exhausted" if disposition == "model_call_limit" else "blocked")
    assert owner.result["reason"] == disposition
    denied = research.claim(lead, "extra-benchmark", "benchmark", request.model_dump(mode="json"))
    assert denied.state == "denied"
    assert NativeEvaluationPlan.objects.filter(request_key=f"research:{denied.pk}").count() == 0
    if fault == "stopped":
        with patch("overbae.tasks.research.settle_stop.delay"):
            owner = research.stop(owner)
        assert owner.state == "stopping"
    elif fault == "revoked":
        ProjectMembership.objects.filter(project=owner.project, user=owner.created_by).delete()
    elif fault == "deadline":
        ResearchAssignment.objects.filter(pk=owner.pk).update(
            deadline=timezone.now() - timedelta(seconds=1)
        )
    native_evaluation.advance(plan.pk, stage="final_prepare")
    plan.refresh_from_db()
    assert plan.calls["final_prepare"]["id"] == identity
    if fault:
        assert plan.config.get("cancellation")
        assert any(call_id == identity for call_id, _ in fake_modal.cancelled)
        assert fake_modal.spawns() == ["prepare"]
        return
    assert not plan.config.get("cancellation")
    assert fake_modal.calls[identity].state == "pending"
    fake_modal.calls[identity].run()
    native_evaluation.advance(plan.pk, stage="final_prepare")
    native_evaluation.advance(plan.pk, stage="final_base")
    native_evaluation.advance(plan.pk, stage="final_base")
    native_evaluation.advance(plan.pk, stage="score")
    plan.refresh_from_db()
    assert plan.state == "completed", plan.error
    assert plan.results["completion"]["status"] == "complete"
    assert plan.calls["final_prepare"]["id"] == identity
    assert fake_modal.spawns() == ["prepare", "predict"]
    assert not fake_modal.cancelled
    assert lead.actions.filter(tool="model").count() == 1


@pytest.mark.covers("lineage")
def test_obsolete_finish_cannot_freeze_a_resumed_investigation():
    experiment, user, dataset = setup_experiment()
    work = start(experiment, user)
    lead = work.agents.get(parent__isnull=True)
    campaign, _ = selected_campaign(work, user, dataset)
    campaign.final_cell = dataset.active_cell
    campaign.save(update_fields=["final_cell"])
    lead = research_agent.lease(lead.pk)
    action = research.claim(
        lead,
        "obsolete-final-finish",
        "finish",
        {
            "outcome": "completed",
            "delivery": "outputs",
            "summary": "Qualify the retained candidate and report its result",
        },
    )
    entered, release = Event(), Event()

    def previous_activity():
        close_old_connections()
        held = False

        def selected_campaign_read(execute, sql, params, many, context):
            nonlocal held
            result = execute(sql, params, many, context)
            if (
                not held
                and sql.lstrip().upper().startswith("SELECT")
                and TrainingCampaign._meta.db_table in sql
                and "final_cell_id" in sql
                and "IS NOT NULL" in sql.upper()
                and "selected" in (params or ())
                and "LIMIT 1" not in sql.upper()
            ):
                held = True
                entered.set()
                assert release.wait(20), "Selected-campaign read was not released"
            return result

        try:
            with connection.execute_wrapper(selected_campaign_read), research_team.turn(lead):
                return research_agent.run_tool(lead, action)
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        previous = pool.submit(previous_activity)
        try:
            assert entered.wait(15), "Old finish did not fetch its selected campaign"
            with patch("overbae.tasks.research.settle_stop.delay"):
                research.stop(work)
            research_agent.reconcile(work)
            campaign_tasks.advance(str(campaign.pk))
            work.refresh_from_db()
            campaign.refresh_from_db()
            assert work.state == "cancelled" and campaign.state == "stopped"
            research.resume(
                work,
                request_key="resume-after-obsolete-finish",
                instructions="Continue the investigation before deciding whether to qualify",
            )
            action.refresh_from_db()
            assert action.state == "denied"
            retained_action = deepcopy((action.state, action.result, action.completed_at))
            work.refresh_from_db()
            experiment.refresh_from_db()
            assert not work.result.get("selection_locked")
            assert not work.result.get("scientific_lock")
            assert not experiment.scientific_lock
        finally:
            release.set()
        previous.result(timeout=20)

    action.refresh_from_db()
    work.refresh_from_db()
    experiment.refresh_from_db()
    campaign.refresh_from_db()
    assert (action.state, action.result, action.completed_at) == retained_action
    assert work.state == "running"
    assert not work.result.get("selection_locked")
    assert not work.result.get("scientific_lock")
    assert not experiment.scientific_lock
    assert campaign.evaluation_id is None
    assert not NativeEvaluationPlan.objects.filter(project=work.project).exists()
    research_science.require_adaptive(work)
