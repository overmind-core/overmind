import os
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Event
from unittest.mock import patch

import modal
import pytest
from django.db import close_old_connections, connection, transaction
from django.urls import reverse
from rest_framework.test import APIClient
from test_execution_settlement import final_response
from test_experiment_engine import (
    flow,
    parent_flow,
    ready,
    staged_scope,
)
from test_experiment_packages import package_flow
from test_native_evaluation_recovery import answer
from test_research_experiments import invoke, selected_campaign, setup_experiment, start
from test_research_triggers import terminal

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
    ResearchAction,
    ResearchArtifact,
    ResearchAssignment,
    ResearchExperiment,
    TrainingCampaign,
)
from overbae.services import (
    context_graph,
    context_query,
    execution_mandates,
    experiment_checkpoints,
    experiment_engine,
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
    research_tools,
)
from overbae.services.datasets import land, partition_plans, pipeline_runner, workbench
from overbae.services.decision_providers import qualify_participants
from overbae.services.research_contract import (
    Artifact,
    Benchmark,
    ExperimentDecision,
    Explore,
)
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
    run.specification["sealed_cells"] = [
        *run.specification.get("sealed_cells", []),
        str(final.active_cell.pk),
    ]
    run.save(update_fields=["specification"])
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
    job = campaign.selected
    if standalone_job:
        # The job stands alone: no campaign of this run keeps it.
        campaign.trials.all().delete()
        TrainingCampaign.objects.filter(pk=campaign.pk).delete()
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
