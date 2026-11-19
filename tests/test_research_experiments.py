import json
import uuid
from copy import deepcopy
from datetime import timedelta

import pytest
from django.utils import timezone
from factories import make_project, make_user
from pydantic import ValidationError as ContractError
from rest_framework.test import APIClient

from overbae.core.errors import InputValidationError
from overbae.models import (
    DataPartitionPlan,
    Dataset,
    DeployedModel,
    FinetuningJob,
    NativeEvaluationPlan,
    ResearchAssignment,
    TrainingCampaign,
    TrainingTrial,
)
from overbae.services import (
    context_graph,
    experiment_checkpoints,
    experiment_compiler,
    experiment_engine,
    experiment_execution,
    experiment_settings,
    research,
    research_acceptance,
    research_agent,
    research_benchmarks,
    research_experiments,
    research_team,
    research_tools,
    research_workspace,
    training_campaigns,
)
from overbae.services.datasets import land, partition_plans
from overbae.services.research_contract import Artifact, Benchmark, Finish

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


def setup_experiment():
    user = make_user()
    project = make_project(member=user)
    dataset = Dataset.objects.create(project=project, name="Experiment input", intent="train")
    land.land_rows(dataset, [{"input": f"case {i}", "expected_output": "yes"} for i in range(40)])
    dataset.refresh_from_db()
    experiment = research_experiments.create(
        project,
        user,
        name="Contract experiment",
        objective="Prepare and measure the selected data",
        cells=[dataset.active_cell.pk],
        request_key="draft",
    )
    return experiment, user, dataset


def start(experiment, user):
    return research_experiments.start(
        experiment, user, revision=experiment.version, request_key="run", budget={}
    )


def invoke(run, operation, **kwargs):
    lead = run.agents.get(parent__isnull=True)
    action = research.claim(
        lead, str(uuid.uuid4()), "experiment", {"operation": operation, **kwargs}
    )
    result = research_tools.invoke(action)
    research.complete(action, result, cost=0)
    return result


def execute_saved(run, revision):
    with experiment_checkpoints.store() as store:
        store.setup()
    receipt = invoke(run, "run", revision=revision, max_seconds=600)
    child = ResearchAssignment.objects.get(pk=receipt["run"])
    experiment_engine.advance(child.pk)
    return child


def split_document(experiment):
    document = deepcopy(experiment.revisions.latest("number").document)
    document["nodes"].append(
        {
            "id": "split",
            "kind": "split",
            "title": "Train and development",
            "position": {"x": 500, "y": 80},
            "config": {},
            "operation": {
                "tool": "platform",
                "arguments": {
                    "name": "create_data_partition",
                    "arguments": {
                        "name": "Named split",
                        "recipe": {"seed": 37, "fractions": {"train": 0.8, "development": 0.2}},
                    },
                },
            },
        }
    )
    document["edges"] = [{"source": "data_0", "target": "split", "output": "data", "input": "data"}]
    return document


def test_draft_revision_is_usable_immutable_and_idempotent():
    experiment, user, dataset = setup_experiment()
    assert experiment.version == 1
    assert str(research_experiments.sources(experiment.project)[0]["id"]) == str(
        dataset.active_cell.pk
    )
    assert not ResearchAssignment.objects.exists()
    repeated = research_experiments.create(
        experiment.project,
        user,
        name=experiment.name,
        objective=experiment.objective,
        cells=[dataset.active_cell.pk],
        request_key="draft",
    )
    assert repeated.pk == experiment.pk
    original = deepcopy(experiment.revisions.get(number=1).document)
    document = deepcopy(original)
    document["nodes"][0]["title"] = "Renamed input"
    research_experiments.revise(
        experiment, expected_version=1, document=document, request_key="save"
    )
    assert experiment.revisions.get(number=1).document == original
    with pytest.raises(InputValidationError, match="changed"):
        research_experiments.revise(
            experiment, expected_version=1, document=original, request_key="stale"
        )
    with pytest.raises(InputValidationError, match="different"):
        research_experiments.create(
            experiment.project,
            user,
            name="Other",
            objective=experiment.objective,
            cells=[dataset.active_cell.pk],
            request_key="draft",
        )


@pytest.mark.parametrize(
    ("outcome", "failure"),
    [
        ("completed", None),
        ("completed", "record_fidelity"),
        ("completed", "deliverable_coverage"),
        ("completed", "task_semantics"),
        ("unmet", None),
        ("unmet", "record_fidelity"),
        ("unmet", "stopping_basis"),
        ("blocked", "record_fidelity"),
    ],
)
def test_completion_checks_report_bytes_and_claims_in_one_reusable_assessment(
    fake_llm, outcome, failure
):
    experiment, user, _ = setup_experiment()
    run = start(experiment, user)
    if outcome != "completed":
        run.specification["acceptance"]["serving_examples"] = [{"id": "unexecuted-example"}]
        run.save(update_fields=["specification"])
    lead = run.agents.get(parent__isnull=True)
    action = research.claim(lead, "report", "retain_artifact", {})
    report = research.retain(
        action,
        Artifact(path="result.md", title="Evidence", kind="report"),
        b"Exact retained report text for the independent assessment.\n",
    )
    research.complete(action, research.artifact_record(report), cost=0)
    subject = {"artifact": str(report.pk), "sha256": report.sha256}
    prior_review = research.claim(
        lead, "prior-artifact-review", "review_model", {"subject": subject}
    )
    research.complete(
        prior_review,
        {
            "subject": subject,
            "accepted": True,
            "criteria": {"record_fidelity": {"choice": "pass"}},
        },
        cost=0,
    )
    rejected = research.claim(lead, "rejected-qualification", "training", {"operation": "qualify"})
    research.complete(
        rejected, {"error": "No qualification allowance remains"}, state="failed", cost=0
    )

    def assess(request):
        payload = json.loads(request.messages[-1]["content"])
        evidence = payload["evidence"]
        expected = {"record_fidelity"}
        if outcome == "completed":
            expected.update({"deliverable_coverage", "task_semantics"})
        else:
            expected.add("stopping_basis")
        assert set(payload["questions"]) == expected
        assert evidence["reports"] == [
            {
                "artifact": str(report.pk),
                "sha256": report.sha256,
                "text": "Exact retained report text for the independent assessment.\n",
            }
        ]
        assert evidence["completion_claims"]["summary"] == "Retained the measured result"
        assert evidence["artifact_reviews"][0]["receipt"] == str(prior_review.pk)
        assert evidence["artifact_reviews"][0]["subject"] == subject
        assert evidence["verified_records"]["execution_failures"][0]["receipt"] == str(rejected.pk)
        assert (
            evidence["verified_records"]["execution_failures"][0]["error"]
            == "No qualification allowance remains"
        )
        return json.dumps(
            {
                "answers": {
                    key: {
                        "choice": "fail" if key == failure else "pass",
                        "reasoning": "Evidence checked",
                    }
                    for key in expected
                }
            }
        )

    fake_llm.on(lambda request: bool(request.schema), assess)
    completion = Finish(
        outcome=outcome, summary="Retained the measured result", artifacts=[report.pk]
    )
    for _ in range(2):
        if failure:
            with pytest.raises(InputValidationError, match="Completion acceptance failed"):
                research_acceptance.check_completion(lead, [report], completion)
        else:
            reviews = research_acceptance.check_completion(lead, [report], completion)
            assert all(review["accepted"] for review in reviews)
    assert lead.actions.filter(tool="review_model").count() == 2


def test_completion_reviewer_receives_retained_discovery_without_source_rows(fake_llm):
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    lead = run.agents.get(parent__isnull=True)
    receipts = []
    for tool, arguments in (
        ("platform", {"name": "get_model_catalog"}),
        ("inspect_source", {"cell": str(dataset.active_cell.pk), "limit": 1}),
    ):
        action = research.claim(lead, tool, tool, arguments)
        research.complete(action, research_tools.invoke(action), cost=0)
        action.refresh_from_db()
        receipts.append(action)
    unrelated = ResearchAssignment.objects.create(
        project=run.project,
        created_by=user,
        context=run.context,
        request_key="unrelated",
        fingerprint="b" * 64,
        specification=run.specification,
        deadline=run.deadline,
    )
    assert research_acceptance.discovery_facts(unrelated) == []
    assert [r["receipt"] for r in research_acceptance.discovery_facts(run)] == [
        str(a.pk) for a in receipts
    ]

    partition = partition_plans.request_plan(
        run.project,
        name="Available continuation",
        request_key="continuation",
        source_cell=dataset.active_cell,
        recipe={"seed": 12, "fractions": {"train": 0.6, "development": 0.2, "final": 0.2}},
    )
    partition_plans.build(partition.pk)

    def assess(request):
        payload = json.loads(request.messages[-1]["content"])
        available = payload["evidence"]["verified_records"]["input_partitions"]
        assert [item["partition"] for item in available] == [str(partition.pk)]
        assert {item["role"]: item["access"] for item in available[0]["members"]} == {
            "train": "readable",
            "development": "readable",
            "final": "sealed",
        }
        assert "case 0" not in json.dumps(available)
        observed = payload["evidence"]["verified_records"]["discovery"]
        assert [item["receipt"] for item in observed] == [str(a.pk) for a in receipts]
        assert observed[0]["observed"] == receipts[0].result
        assert observed[1]["observed"]["retained_cell"]["rows"] == 40
        assert observed[1]["observed"]["dataset"]["id"] == str(dataset.pk)
        assert "rows" not in observed[1]["observed"]
        assert "case 0" not in json.dumps(observed)
        return json.dumps(
            {
                "answers": {
                    name: {"choice": "pass", "reasoning": "Discovery receipts verified"}
                    for name in payload["questions"]
                }
            }
        )

    fake_llm.on(lambda request: bool(request.schema), assess)
    result = research_acceptance.check_completion(
        lead, [], Finish(outcome="blocked", summary="Inspected catalogue and source")
    )
    assert all(review["accepted"] for review in result)


def test_partial_node_revision_preserves_other_inputs_and_checks_complete_graph():
    experiment, user, _ = setup_experiment()
    run = start(experiment, user)
    original = deepcopy(experiment.revisions.get(number=1).document)
    document = split_document(experiment)
    revision = invoke(
        run,
        "revise",
        revision=1,
        nodes=[document["nodes"][-1]],
        edges=document["edges"],
        outputs={"training": {"node": "split", "port": "train"}},
    )["revision"]
    saved = experiment.revisions.get(number=revision).document
    assert saved["nodes"][0] == original["nodes"][0]
    assert saved["edges"] == document["edges"]
    assert saved["outputs"] == {"training": {"node": "split", "port": "train"}}
    updated = deepcopy(saved["nodes"][-1])
    updated["notes"] = "Keep the existing input identity and connection"
    next_revision = invoke(run, "revise", revision=revision, nodes=[updated])["revision"]
    latest = experiment.revisions.get(number=next_revision).document
    assert latest["edges"] == saved["edges"]
    assert latest["nodes"][0] == original["nodes"][0]
    assert research_experiments.node_identity(
        latest, updated["id"]
    ) == research_experiments.node_identity(saved, updated["id"])
    assert experiment.revisions.get(number=revision).document == saved
    with pytest.raises(InputValidationError, match="changed"):
        invoke(run, "revise", revision=revision, nodes=[updated])
    bad_edge = {**saved["edges"][0], "source": "missing"}
    with pytest.raises(InputValidationError, match="compatible ports"):
        invoke(run, "revise", revision=next_revision, edges=[bad_edge])
    with pytest.raises(ContractError):
        invoke(run, "revise", revision=next_revision, nodes=[updated, updated])


def test_node_contract_rejection_identifies_the_repair_without_echoing_inputs():
    experiment, user, _ = setup_experiment()
    run = start(experiment, user)
    node = {
        "id": "train_0",
        "kind": "train",
        "title": "Native training",
        "position": {"x": 400, "y": 80},
        "operation": {
            "tool": "training",
            "arguments": {"operation": "create", "task": "private request content"},
        },
    }
    with pytest.raises(InputValidationError, match=r"train_0.*operation.arguments.task") as error:
        invoke(run, "revise", revision=1, nodes=[node])
    assert "private request content" not in str(error.value)
    node["operation"]["arguments"] = {
        "operation": "create",
        "arguments": {"task": "private request content"},
    }
    revised = invoke(run, "revise", revision=1, nodes=[node])
    saved = experiment.revisions.get(number=revised["revision"]).document
    assert saved["nodes"][-1]["operation"] == node["operation"]
    assert not run.campaigns.exists()


def test_agent_dispatches_saved_partition_and_completion_requires_its_receipt():
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    revision = invoke(run, "revise", revision=1, document=split_document(experiment))["revision"]
    child = execute_saved(run, revision)
    partition = child.execution.nodes.get(node="split")
    action_id = partition.action_id
    plan = DataPartitionPlan.objects.get()
    partition_plans.build(plan.pk)
    experiment_engine.advance(child.pk)
    partition.refresh_from_db()
    assert partition.action_id == action_id
    assert partition.state == "completed"
    assert set(partition.outputs) == {"train", "development"}
    assert sum(m.cell.rows for m in plan.members.select_related("cell")) == dataset.active_cell.rows
    assert all(value["fingerprint"] for value in partition.outputs.values())
    research_experiments.require_outputs(run)
    changed = deepcopy(experiment.revisions.get(number=revision).document)
    changed["nodes"][1]["operation"]["arguments"]["arguments"]["recipe"]["seed"] = 9
    invoke(run, "revise", revision=revision, document=changed)
    with pytest.raises(InputValidationError, match="current saved flow"):
        research_experiments.require_outputs(run)


def test_invalid_node_reports_the_actionable_native_argument_error_before_launch():
    experiment, user, _ = setup_experiment()
    run = start(experiment, user)
    document = split_document(experiment)
    document["nodes"][1]["operation"]["arguments"]["arguments"]["recipe"]["seed"] = -1
    revision = invoke(run, "revise", revision=1, document=document)["revision"]
    with pytest.raises(InputValidationError, match="recipe.seed"):
        execute_saved(run, revision)
    assert not ResearchAssignment.objects.filter(execution__isnull=False).exists()
    assert not DataPartitionPlan.objects.exists()


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("workspace", {"operation": "read", "path": "notes.md"}),
        ("training", {"operation": "propose"}),
        ("training", {"operation": "experiment"}),
    ],
)
def test_edges_bind_exact_source_and_wrong_tool_cannot_claim_training(tool, arguments):
    experiment, user, _ = setup_experiment()
    run = start(experiment, user)
    document = split_document(experiment)
    document["nodes"][1]["operation"]["arguments"]["arguments"]["source_cell"] = str(uuid.uuid4())
    revision = invoke(run, "revise", revision=1, document=document)["revision"]
    with pytest.raises(InputValidationError, match="source_cell"):
        execute_saved(run, revision)
    assert not ResearchAssignment.objects.filter(execution__isnull=False).exists()
    assert not DataPartitionPlan.objects.exists()
    document["nodes"][1]["kind"] = "train"
    document["nodes"][1]["operation"] = {"tool": tool, "arguments": arguments}
    with pytest.raises(ContractError):
        invoke(run, "revise", revision=revision, document=document)


@pytest.mark.parametrize("tool", ["workspace", "training"])
def test_training_from_scratch_does_not_require_a_base_model(tool):
    experiment, _, _ = setup_experiment()
    document = split_document(experiment)
    node = document["nodes"][1]
    node.update(
        kind="train",
        config={"outputs": {"model": {"path": "model.bin", "kind": "model"}}},
        operation={
            "tool": tool,
            "arguments": {"operation": "python", "code": "model.fit(X, y)"}
            if tool == "workspace"
            else {"operation": "create"},
        },
    )
    if tool == "workspace":
        experiment_compiler.compile_document(document, {})
    else:
        with pytest.raises(InputValidationError, match="development data and a model"):
            experiment_compiler.compile_document(document, {})
    document["edges"] = []
    with pytest.raises(InputValidationError, match="Connect"):
        experiment_compiler.compile_document(document, {})


@pytest.mark.parametrize("metric", ["/eval_loss", "eval_loss"])
def test_native_score_selector_is_checked_before_admitting_any_work(metric):
    experiment, user, _ = setup_experiment()
    document = split_document(experiment)
    document["nodes"] += [
        {
            "id": "measure",
            "kind": "evaluate",
            "title": "Development checks",
            "position": {"x": 600, "y": 0},
            "operation": {"tool": "training", "arguments": {"operation": "inspect"}},
        },
        {
            "id": "compare",
            "kind": "compare",
            "title": "Select measured result",
            "position": {"x": 900, "y": 0},
            "config": {"metric": metric, "direction": "minimize"},
        },
    ]
    document["edges"].append(
        {"source": "measure", "target": "compare", "output": "scores", "input": "scores"}
    )
    research_experiments.revise(
        experiment, expected_version=1, document=document, request_key="measured-selection"
    )
    with pytest.raises(InputValidationError, match="/report/eval_loss"):
        experiment_engine.start(
            experiment, user, revision=2, request_key="invalid-selector", budget={}
        )
    assert not ResearchAssignment.objects.exists()
    assert not DataPartitionPlan.objects.exists()
    document["nodes"][-1]["config"]["metric"] = "/report/eval_loss"
    with pytest.raises(InputValidationError, match="measure: connect model"):
        experiment_compiler.compile_document(document, {})


def test_run_admission_is_idempotent_and_user_edits_preserve_its_revision():
    experiment, user, _ = setup_experiment()
    run = start(experiment, user)
    assert start(experiment, user).pk == run.pk
    assert ResearchAssignment.objects.count() == 1
    saved = research_experiments.revise(
        experiment,
        expected_version=1,
        document=experiment.revisions.get(number=1).document,
        request_key="during-run",
    )
    assert saved.number == 2
    assert research_experiments.current_revision(run).number == 1
    with pytest.raises(InputValidationError, match="active run"):
        research_experiments.start(experiment, user, revision=1, request_key="second", budget={})
    with pytest.raises(InputValidationError, match="current saved flow"):
        research_experiments.require_outputs(run)


def test_semantic_changes_invalidate_downstream_but_layout_does_not():
    experiment, _, _ = setup_experiment()
    before = split_document(experiment)
    moved = deepcopy(before)
    moved["nodes"][0].update(title="New name", position={"x": 200, "y": 200}, notes="A note")
    assert research_experiments.node_identity(
        before, "split"
    ) == research_experiments.node_identity(moved, "split")
    moved["nodes"][0]["config"]["fingerprint"] = "b" * 64
    assert research_experiments.node_identity(
        before, "split"
    ) != research_experiments.node_identity(moved, "split")
    before["edges"].append(
        {"source": "split", "target": "data_0", "output": "train", "input": "data"}
    )
    with pytest.raises(InputValidationError):
        research_experiments.validate_document(experiment.project, before)


@pytest.mark.parametrize(
    "result",
    [
        {"state": "completed", "exit_code": 1},
        {"state": "completed", "exit_code": 0, "timed_out": True},
        {"state": "completed"},
        {"state": "running"},
    ],
)
def test_unsuccessful_or_unmeasured_python_never_releases_outputs(result):
    experiment, user, _ = setup_experiment()
    run = start(experiment, user)
    action = research.claim(
        run.agents.get(parent__isnull=True),
        "python",
        "workspace",
        {"operation": "python", "code": "raise ValueError()"},
    )
    research.complete(action, result, cost=0)
    assert experiment_execution.observe(action)["outputs"] == {}
    assert experiment_execution.observe(action)["state"] != "completed"


def test_authored_output_requires_execution_and_exact_input_provenance():
    experiment, user, _ = setup_experiment()
    run = start(experiment, user)
    lead = run.agents.get(parent__isnull=True)
    document = split_document(experiment)
    node = document["nodes"][1]
    node.update(
        kind="transform",
        operation={"tool": "workspace", "arguments": {"operation": "python", "code": "result = 1"}},
    )
    revision = research_experiments.revise(
        experiment, agent=lead, expected_version=1, document=document, request_key="compute"
    )
    inputs = {
        "data": experiment_execution.cell_output(
            Dataset.objects.get(project=run.project).active_cell
        )
    }
    action = research.claim(lead, "compute", "workspace", node["operation"]["arguments"])
    action.experiment_revision, action.experiment_node = revision, node["id"]
    action.experiment_inputs, action.started_at = inputs, timezone.now()
    action.save()
    research.complete(action, {"state": "running"}, cost=0)
    poll = research.claim(
        lead, "poll", "workspace", {"operation": "status", "execution": str(action.pk)}
    )
    research.complete(poll, {"state": "running"}, cost=0)
    research.complete(action, {"state": "completed", "exit_code": 0}, cost=0)
    assert experiment_execution.observe(action)["state"] == "awaiting_output"
    retention = research.claim(lead, "retained", "retain_artifact", {})
    artifact = research.retain(
        retention,
        Artifact(
            path="derived.json",
            title="Derived rows",
            kind="data",
            metadata={
                "producer_action": str(action.pk),
                "inputs_fingerprint": context_graph.fingerprint(inputs),
            },
        ),
        b'[{"result":1}]',
    )
    observed = experiment_execution.retain_outputs(action, {"data": artifact.pk})
    assert observed["state"] == "completed"
    assert observed["outputs"]["data"]["fingerprint"] == artifact.sha256
    assert observed["outputs"]["data"]["verification"] == "retained_bytes"
    facts = research_acceptance.facts(run)
    retained = next(
        item for item in facts["experiment_outputs"] if item["action"] == str(action.pk)
    )
    assert retained["current"] is True
    assert retained["outputs"] == observed["outputs"]
    assert facts["retained_artifacts"][0]["sha256"] == artifact.sha256


def test_agent_inspection_does_not_include_prior_run_payloads():
    experiment, user, _ = setup_experiment()
    first = start(experiment, user)
    ResearchAssignment.objects.filter(pk=first.pk).update(
        state="completed", result={"sensitive_history": "prior rows"}
    )
    second = research_experiments.start(experiment, user, revision=1, request_key="next", budget={})
    observed = invoke(second, "inspect")
    assert observed["run"]["id"] == str(second.pk)
    assert "prior rows" not in str(observed)
    assert "runs" not in observed


def test_api_budget_validation_and_project_isolation():
    experiment, user, _ = setup_experiment()
    client = APIClient()
    client.force_authenticate(user)
    response = client.post(
        f"/api/research-experiments/{experiment.pk}/run/",
        {"revision": 1, "request_key": "invalid", "budget": {"max_cost_usd": -1}},
        format="json",
    )
    assert response.status_code == 400
    assert not ResearchAssignment.objects.exists()
    other = make_user()
    client.force_authenticate(other)
    assert client.get(f"/api/research-experiments/{experiment.pk}/").status_code == 404
    assert (
        client.get("/api/research-experiments/", {"project": str(experiment.project_id)}).data[
            "count"
        ]
        == 0
    )


@pytest.mark.parametrize("operation", ["outputs", "execute"])
def test_individual_node_execution_is_not_an_agent_tool(operation):
    experiment, user, _ = setup_experiment()
    run = start(experiment, user)
    with pytest.raises(ContractError):
        invoke(run, operation, revision=1, node="data_0")
    assert not run.agents.get(parent__isnull=True).actions.filter(tool="workspace").exists()
    assert not ResearchAssignment.objects.filter(execution__isnull=False).exists()


def test_sealing_final_data_does_not_prevent_editing_its_retained_graph():
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    document = split_document(experiment)
    document["nodes"][1]["operation"]["arguments"]["arguments"]["recipe"]["fractions"] = {
        "train": 0.7,
        "development": 0.2,
        "final": 0.1,
    }
    revision = invoke(run, "revise", revision=1, document=document)["revision"]
    child = execute_saved(run, revision)
    partition_plans.build(DataPartitionPlan.objects.get().pk)
    experiment_engine.advance(child.pk)
    document["nodes"][1]["notes"] = "Partition retained; continue with training"
    assert invoke(run, "revise", revision=revision, document=document)["revision"] == revision + 1
    outputs = child.execution.nodes.get(node="split").outputs
    assert outputs["final"]["sealed"]
    research_experiments.require_outputs(run)
    for cell in (dataset.active_cell.pk, outputs["final"]["cell"]):
        with pytest.raises(InputValidationError):
            research_tools.source_cell(run, cell)


def test_unknown_node_acknowledgement_is_reconciled_without_resubmitting():
    experiment, user, _ = setup_experiment()
    run = start(experiment, user)
    revision = invoke(run, "revise", revision=1, document=split_document(experiment))["revision"]
    child = execute_saved(run, revision)
    action = child.execution.nodes.get(node="split").action
    action.state = "unknown"
    action.save(update_fields=["state"])
    experiment_engine.advance(child.pk)
    assert child.execution.nodes.get(node="split").action_id == action.pk
    with pytest.raises(InputValidationError):
        experiment_engine.retry(child, request_key="retry-unknown")
    assert DataPartitionPlan.objects.count() == 1


@pytest.mark.parametrize("operation", ["qualify", "inspect", "workspace"])
def test_sealed_graph_edge_is_only_available_to_native_qualification(operation):
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    document = split_document(experiment)
    document["nodes"][1]["operation"]["arguments"]["arguments"]["recipe"]["fractions"] = {
        "train": 0.7,
        "development": 0.2,
        "final": 0.1,
    }
    revision = invoke(run, "revise", revision=1, document=document)["revision"]
    child = execute_saved(run, revision)
    partition_plans.build(DataPartitionPlan.objects.get().pk)
    experiment_engine.advance(child.pk)
    node = {"id": "qualify", "kind": "qualify" if operation == "qualify" else "evaluate"}
    scope = child.execution.scopes.get(parent__isnull=True)
    scope.document["nodes"].append(node)
    scope.document["edges"].append(
        {"source": "split", "output": "final", "target": "qualify", "input": "data"}
    )
    receipts = experiment_engine.latest_nodes(scope)
    if operation != "qualify":
        with pytest.raises(InputValidationError, match="Sealed data"):
            experiment_engine.inputs_for(scope, node, receipts)
        return
    inputs = experiment_engine.inputs_for(scope, node, receipts)
    final = inputs["data"]
    campaign, _ = selected_campaign(child, user, dataset)
    campaign.final_cell_id = final["cell"]
    campaign.save(update_fields=["final_cell"])
    trial = campaign.selected_trial
    inputs["model"] = {
        "job": str(trial.job_id),
        "campaign": str(campaign.pk),
        "model": trial.job.base_model,
        "fingerprint": "2" * 64,
        "checkpoint": training_campaigns.selection_evidence(
            trial, campaign.specification["metric"]
        )["checkpoint"],
    }
    args = {"operation": "qualify", "campaign": str(campaign.pk)}
    experiment_execution.validate_native_bindings(child, "training", args, inputs)
    for field, value in (("cell", str(dataset.active_cell.pk)), ("fingerprint", "f" * 64)):
        with pytest.raises(InputValidationError, match="exact sealed final"):
            experiment_execution.validate_native_bindings(
                child, "training", args, {**inputs, "data": {**final, field: value}}
            )
    with pytest.raises(InputValidationError):
        research_tools.source_cell(child, final["cell"])


def test_source_query_rejects_missing_or_invalid_project():
    _, user, _ = setup_experiment()
    client = APIClient()
    client.force_authenticate(user)
    for params in ({}, {"project": "not-a-project"}):
        assert client.get("/api/research-experiments/sources/", params).status_code == 400


def selected_campaign(run, user, dataset):
    campaign = TrainingCampaign.objects.create(
        project=run.project,
        created_by=user,
        context=run.context,
        request_key="selection",
        fingerprint="a" * 64,
        specification={
            "metric": "eval_loss",
            "task": "Compare retained candidates",
            "direction": "minimize",
            "budget": {
                "max_cost_usd": 10,
                "max_seconds": 3600,
                "max_trials": 2,
                "evaluation_reserve_usd": 1,
            },
        },
        runtime={},
        deadline=run.deadline,
        research_assignment=run,
    )
    trials = []
    for i in range(2):
        job = FinetuningJob.objects.create(
            project=run.project,
            dataset=dataset,
            cell=dataset.active_cell,
            status="succeeded",
            base_model="Cloudflare/clef-flash",
            result={"checkpoint_selection": "1:20"},
        )
        job.retained_checkpoints.create(
            key="1:20",
            attempt=1,
            step=20,
            state="available",
            identity=str(i + 1) * 64,
            verification={"reload_verified": True},
        )
        job.validation_runs.create(
            key="1:20",
            attempt=1,
            step=20,
            stream="development",
            state="completed",
            metrics={"eval_loss": 0.2 + i * 0.1},
            coverage={"expected": 4, "scored": 4},
            receipt_fingerprint="c" * 64,
        )
        trials.append(
            TrainingTrial.objects.create(
                campaign=campaign,
                job=job,
                request_key=f"trial-{i}",
                fingerprint=str(i + 1) * 64,
                proposal={},
                reservation_usd=0,
            )
        )
    campaign = training_campaigns.select(campaign, trial_id=trials[1].pk)
    return campaign, trials


def test_report_facts_retain_measurements_when_campaign_ends_without_selection():
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    campaign, trials = selected_campaign(run, user, dataset)
    campaign.selected_trial = None
    campaign.state = "exhausted"
    campaign.save(update_fields=["selected_trial", "state"])
    trials[0].job.status = "failed"
    trials[0].job.save(update_fields=["status"])

    record = research_acceptance.facts(run)["campaigns"][0]
    assert record["selected"] is None
    measured = {trial["job"]: trial for trial in record["trials"]}
    failed = measured[str(trials[0].job_id)]
    assert failed["state"] == "failed"
    assert failed["training_trajectory"][0]["metrics"]["eval_loss"] == 0.2
    assert failed["training_trajectory"][0]["coverage"] == {"expected": 4, "scored": 4}
    assert measured[str(trials[1].job_id)]["published_checkpoint"]["value"] == pytest.approx(0.3)


@pytest.mark.parametrize("field", ["dataset", "source_cell", "source_fingerprint"])
def test_native_transform_repairs_conflicting_binding_by_using_connected_input(field):
    data = {"cell": str(uuid.uuid4()), "dataset": str(uuid.uuid4()), "fingerprint": "a" * 64}
    node = {
        "operation": {
            "tool": "platform",
            "arguments": {"name": "run_dataset_pipeline", "arguments": {field: "stale"}},
        }
    }
    with pytest.raises(InputValidationError, match=f"Remove arguments.{field}"):
        experiment_execution.arguments(node, {"data": data})
    del node["operation"]["arguments"]["arguments"][field]
    bound = experiment_execution.arguments(node, {"data": data})["arguments"]
    assert bound == {
        "dataset": data["dataset"],
        "source_cell": data["cell"],
        "source_fingerprint": data["fingerprint"],
    }


def test_report_costs_exclude_reservations_and_retain_unknown_failed_attempts():
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    _, trials = selected_campaign(run, user, dataset)
    lead = run.agents.get(parent__isnull=True)
    allocation = research.claim(lead, "budget", "campaign_allocation", {}, 3)
    research.complete(allocation, {})
    model = research.claim(lead, "measured", "model", {}, 0.25)
    research.complete(model, {}, cost=0.125)
    trials[0].job.cost_usd = 0.5
    trials[0].job.save(update_fields=["cost_usd"])
    trials[1].job.status = "failed"
    trials[1].job.save(update_fields=["status"])
    facts = research_acceptance.facts(run)
    assert facts["timing"]["through"] == model.completed_at.isoformat()
    assert facts["timing"]["elapsed_seconds"] == pytest.approx(
        (model.completed_at - run.created_at).total_seconds()
    )
    costs = facts["costs"]
    assert costs["known_recorded_usd"] == 0.625
    assert costs["all_in_actual_usd"] is None
    assert costs["training_jobs_without_charge"] == 1
    assert costs["unsettled_action_count"] == 1
    snapshot = research.claim(lead, "cost-snapshot", "review", {"operation": "facts"})
    research.complete(snapshot, research_tools.invoke(snapshot), cost=0)
    reporting = research.claim(lead, "reporting", "model", {}, 0.5)
    research.complete(reporting, {}, cost=0.25)
    later = research_acceptance.facts(run)
    assert later["costs"]["known_recorded_usd"] == 0.875
    assert later["cost_snapshots"][0]["receipt"] == str(snapshot.pk)
    assert later["cost_snapshots"][0]["costs"]["known_recorded_usd"] == 0.625


def test_train_receipt_only_releases_its_exact_selected_trial():
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    campaign, trials = selected_campaign(run, user, dataset)
    lead = run.agents.get(parent__isnull=True)
    for operation, trial, expected in (
        ("propose", trials[1], False),
        ("create", trials[1], False),
        ("select", trials[0], False),
        ("select", trials[1], True),
    ):
        action = research.claim(
            lead,
            str(uuid.uuid4()),
            "training",
            {
                "operation": operation,
                "campaign": str(campaign.pk),
                "arguments": {"trial": str(trial.pk)},
            },
        )
        result = (
            {"campaign": str(campaign.pk), "trial": str(trial.pk), "job": str(trial.job_id)}
            if operation == "propose"
            else research_tools.campaign_packet(campaign)
            if operation == "select"
            else training_campaigns.describe(campaign)
        )
        research.complete(action, result, cost=0)
        outputs = experiment_execution.observe(action)["outputs"]
        assert bool(outputs) is expected
        if expected:
            assert outputs["model"]["fingerprint"] == "2" * 64
            campaign.state = "running"
            campaign.save(update_fields=["state"])
            training_campaigns.select(campaign, trial_id=trials[0].pk)
            assert experiment_execution.observe(action)["outputs"] == outputs
            campaign.state = "completed"
            campaign.save(update_fields=["state"])
            assert experiment_execution.observe(action)["outputs"] == outputs


def test_shared_final_benchmark_binds_selected_campaign_and_prevents_duplicate_qualification(
    monkeypatch,
):
    monkeypatch.setenv("MODAL_ENVIRONMENT", "test")
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    campaign, trials = selected_campaign(run, user, dataset)
    final = Dataset.objects.create(project=run.project, name="Sealed decisions", intent="eval")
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
    lead = run.agents.get(parent__isnull=True)
    request = Benchmark(
        operation="run",
        phase="final",
        cell=final.active_cell.pk,
        baseline="selected",
        participants=[
            {
                "key": "selected",
                "name": "Selected model",
                "kind": "trained",
                "job": str(job.pk),
            }
        ],
        max_seconds=300,
    )
    receipt = research_benchmarks.invoke(
        research.claim(lead, "final-comparison", "benchmark", {}), request
    )
    campaign.refresh_from_db()
    assert campaign.state == "evaluating"
    assert str(campaign.evaluation_id) == receipt["id"]
    training_campaigns.qualify(campaign)
    assert NativeEvaluationPlan.objects.count() == 1
    with pytest.raises(InputValidationError, match="already been admitted"):
        research_benchmarks.invoke(
            research.claim(lead, "repeat-comparison", "benchmark", {}), request
        )


def test_development_only_study_is_reviewable_without_claiming_final_qualification():
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    campaign, _ = selected_campaign(run, user, dataset)
    evaluator = run.agents.get(role="evaluation")
    action = research.claim(evaluator, "review-development", "finish", {})
    request = Finish(
        outcome="unmet",
        summary="Development-only evidence",
        reviewed_campaigns=[campaign.pk],
        verification_verdict="passed",
    )
    binding = research_team.prepare_handoff(action, request)["verification"]["campaigns"][0]
    assert binding["state"] == "selected"
    assert binding["evaluation"] == "None"
    campaign.final_cell = dataset.active_cell
    campaign.save(update_fields=["final_cell"])
    with pytest.raises(InputValidationError, match="completed qualification"):
        research_team.prepare_handoff(action, request)


def test_multimodel_campaign_selection_must_match_the_connected_model():
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    campaign, trials = selected_campaign(run, user, dataset)
    cell = dataset.active_cell
    binding = {"cell": str(cell.pk), "fingerprint": cell.fingerprint}
    campaign.specification.update(
        inputs={"train": binding, "development": binding},
        allowed_models=["Cloudflare/clef-flash", "Qwen/Qwen3.5-0.8B"],
    )
    campaign.save(update_fields=["specification"])
    args = {
        "operation": "select",
        "campaign": str(campaign.pk),
        "arguments": {"trial": str(trials[1].pk)},
    }
    inputs = {
        "data": binding,
        "development": binding,
        "model": {"model": "Cloudflare/clef-flash"},
    }
    experiment_execution.validate_native_bindings(run, "training", args, inputs)
    inputs["model"]["model"] = "Qwen/Qwen3.5-0.8B"
    with pytest.raises(InputValidationError, match="Selected trial"):
        experiment_execution.validate_native_bindings(run, "training", args, inputs)


def test_final_selection_can_be_rebound_without_changing_the_qualified_candidate():
    experiment, user, dataset = setup_experiment()
    run = experiment_engine.start(experiment, user, revision=1, request_key="native", budget={})
    campaign, trials = selected_campaign(run, user, dataset)
    campaign.specification.update(
        task="Qualify the selected candidate",
        direction="minimize",
        budget={
            "max_cost_usd": 10,
            "max_seconds": 3600,
            "max_trials": 2,
            "evaluation_reserve_usd": 1,
        },
    )
    campaign.state = "completed"
    campaign.save(update_fields=["state", "specification"])
    run.result = {"selection_locked": True}
    run.save(update_fields=["result"])
    lead = run.agents.get(parent__isnull=True)
    for trial in (trials[1], trials[0]):
        action = research.claim(
            lead,
            str(uuid.uuid4()),
            "training",
            {
                "operation": "select",
                "campaign": str(campaign.pk),
                "arguments": {"trial": str(trial.pk)},
            },
        )
        if trial == trials[0]:
            with pytest.raises(InputValidationError, match="locked"):
                research_tools.invoke(action)
        else:
            research.complete(action, research_tools.invoke(action), cost=0)
            assert experiment_execution.observe(action)["outputs"]["model"]["job"] == str(
                trial.job_id
            )
    campaign.refresh_from_db()
    assert campaign.selected_trial_id == trials[1].pk
    assert campaign.state == "completed"


def test_independent_evaluator_starts_on_native_measurements():
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    evaluator = run.agents.get(role="evaluation")
    assert not research_team.ready(evaluator)
    selected_campaign(run, user, dataset)
    assert research_team.ready(evaluator)


def test_qualification_receipt_keeps_its_failed_attempt_after_a_retry():
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    campaign, _ = selected_campaign(run, user, dataset)
    attempts = [
        NativeEvaluationPlan.objects.create(
            project=run.project,
            final_cell=dataset.active_cell,
            request_key=f"campaign:{campaign.pk}:final:{i}",
            state=state,
        )
        for i, state in enumerate(("failed", "completed"))
    ]
    action = research.claim(
        run.agents.get(parent__isnull=True),
        "qualify",
        "training",
        {"operation": "qualify", "campaign": str(campaign.pk)},
    )
    research.complete(action, {"final_qualification": {"id": str(attempts[0].pk)}}, cost=0)
    campaign.evaluation = attempts[1]
    campaign.save(update_fields=["evaluation"])
    assert experiment_execution.observe(action) == {"state": "failed", "outputs": {}}


def test_deployment_receipt_cannot_claim_a_later_generation():
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    campaign, trials = selected_campaign(run, user, dataset)
    model = DeployedModel.objects.create(
        project=run.project,
        finetuning_job=trials[1].job,
        model_id="experiment-model",
        status="ready",
        serving_runtime={
            "lease": {
                "assignment": str(run.pk),
                "allocation": str(uuid.uuid4()),
                "deadline": (timezone.now() + timedelta(minutes=10)).isoformat(),
            }
        },
    )
    action = research.claim(
        run.agents.get(parent__isnull=True),
        "deploy",
        "serving",
        {"operation": "deploy", "campaign": str(campaign.pk)},
    )
    research.complete(
        action,
        [
            {
                "deployment": str(model.pk),
                "job": str(model.finetuning_job_id),
                "generation": str(model.deployment_generation),
                "lease": model.serving_runtime["lease"],
            }
        ],
        cost=0,
    )
    assert experiment_execution.observe(action)["outputs"]["deployment"]["generation"] == str(
        model.deployment_generation
    )
    model.deployment_generation = uuid.uuid4()
    model.serving_runtime["lease"]["allocation"] = str(uuid.uuid4())
    model.save(update_fields=["deployment_generation", "serving_runtime"])
    assert experiment_execution.observe(action) == {"state": "superseded", "outputs": {}}


def test_qualification_without_final_data_does_not_lock_further_research():
    experiment, user, dataset = setup_experiment()
    run = experiment_engine.start(experiment, user, revision=1, request_key="native", budget={})
    campaign, _ = selected_campaign(run, user, dataset)
    lead = run.agents.get(parent__isnull=True)
    action = research.claim(
        lead, "qualify", "training", {"operation": "qualify", "campaign": str(campaign.pk)}
    )
    with pytest.raises(InputValidationError, match="sealed final"):
        research_tools.invoke(action)
    run.refresh_from_db()
    assert not run.result.get("selection_locked")


def test_retained_input_identity_is_verified_before_workspace_staging():
    experiment, user, _ = setup_experiment()
    run = start(experiment, user)
    lead = run.agents.get(parent__isnull=True)
    action = research.claim(lead, "retained", "retain_artifact", {})
    artifact = research.retain(
        action, Artifact(path="data.json", title="Data", kind="data"), b"[1,2,3]"
    )
    with pytest.raises(InputValidationError, match="differs"):
        research_workspace.stage_artifact(lead, artifact.pk, fingerprint="f" * 64)
    with artifact.file.open("wb") as file:
        file.write(b"[9,9,9]")
    with pytest.raises(InputValidationError, match="no longer"):
        research_workspace.stage_artifact(lead, artifact.pk)


def test_source_model_cannot_override_authoritative_training_binding():
    experiment, user, _ = setup_experiment()
    run = start(experiment, user)
    document = deepcopy(experiment.revisions.get(number=1).document)
    document["nodes"] += [
        {
            "id": "model",
            "kind": "model",
            "title": "Base",
            "position": {"x": 400, "y": 0},
            "config": {"model": "base-A", "campaign": str(uuid.uuid4()), "job": str(uuid.uuid4())},
        },
        {
            "id": "qualify",
            "kind": "qualify",
            "title": "Qualify",
            "position": {"x": 800, "y": 0},
            "operation": {"tool": "training", "arguments": {"operation": "qualify"}},
        },
    ]
    document["edges"] = [
        {"source": "model", "output": "model", "target": "qualify", "input": "model"}
    ]
    revision = invoke(run, "revise", revision=1, document=document)["revision"]
    with pytest.raises(InputValidationError, match="model.catalogue.*model.checkpoint"):
        execute_saved(run, revision)
    assert ResearchAssignment.objects.count() == 1
    assert not run.campaigns.exists()


def test_conversation_packet_tracks_current_workflow_after_agent_revision():
    experiment, user, _ = setup_experiment()
    run = start(experiment, user)
    lead = run.agents.get(parent__isnull=True)
    lead.messages = research_agent.messages(lead)
    original = json.loads(lead.messages[1]["content"])
    assert original["experiment"]["revision"] == 1
    document = split_document(experiment)
    revision = invoke(run, "revise", revision=1, document=document)["revision"]
    current = json.loads(research_agent.messages(lead)[1]["content"])
    assert current["experiment"]["revision"] == revision
    assert current["experiment"]["document"] == experiment.revisions.get(number=revision).document
    latest = json.loads(research_agent.messages(lead)[-1]["content"])
    assert latest["working_brief"]["objective"] == original["working_brief"]["objective"]


def test_home_send_starts_once_and_rejects_changed_retry(
    django_capture_on_commit_callbacks, monkeypatch
):
    from overbae.tasks.research import advance

    experiment, user, dataset = setup_experiment()
    sent = []
    monkeypatch.setattr(advance, "delay", lambda identifier: sent.append(identifier))
    client = APIClient()
    client.force_authenticate(user)
    body = {
        "project": str(experiment.project_id),
        "name": "Train and compare",
        "objective": "Train and compare this data",
        "cells": [str(dataset.active_cell.pk)],
        "request_key": "home-send",
    }
    with django_capture_on_commit_callbacks(execute=True):
        response = client.post("/api/research-experiments/", body, format="json")
    assert response.status_code == 201, response.data
    identifier = response.data["id"]
    assert response.data["state"] == "running"
    assert len(sent) == 1
    assert response.data["messages"][0]["text"] == body["objective"]
    repeated = client.post("/api/research-experiments/", body, format="json")
    assert repeated.status_code == 201, repeated.data
    assert repeated.data["id"] == identifier
    assert ResearchAssignment.objects.count() == 1
    assert ResearchAssignment.objects.get().user_messages.count() == 1
    body["objective"] = "Changed request"
    rejected = client.post("/api/research-experiments/", body, format="json")
    assert rejected.status_code == 400


def test_queued_followup_prevents_terminal_transition():
    from overbae.services import experiment_conversation

    experiment, user, _ = setup_experiment()
    run = experiment_conversation.send(
        experiment, user, text=experiment.objective, request_key="initial"
    )
    experiment_conversation.send(
        experiment, user, text="Use a fresh internal partition", request_key="followup"
    )
    lead = run.agents.get(parent__isnull=True)
    scope = research.claim(lead, "scope", "request_scope", {"mode": "continue"})
    research.complete(scope, research_tools.invoke(scope), cost=0)
    action = research.claim(lead, "finish", "finish", {})
    with pytest.raises(InputValidationError, match="follow-up is queued"):
        research_tools.finish(action, Finish(outcome="blocked", summary="No usable partition"))
    run.refresh_from_db()
    assert run.state == "running"
    experiment_conversation.deliver(lead)
    assert research_team.inbox(lead)["messages"][0]["message"] == "Use a fresh internal partition"


def test_followups_are_ordered_editable_and_delivered_only_to_lead():
    from overbae.services import experiment_conversation, research_team

    experiment, user, _ = setup_experiment()
    run = experiment_conversation.send(
        experiment, user, text=experiment.objective, request_key="initial"
    )
    lead = run.agents.get(parent__isnull=True)
    scope = research.claim(lead, "scope", "request_scope", {"mode": "continue"})
    research.complete(scope, research_tools.invoke(scope), cost=0)
    helper = run.agents.exclude(pk=lead.pk).get()
    for key in ("one", "two", "three"):
        experiment_conversation.send(experiment, user, text=key, request_key=key)
    first, second, third = list(run.user_messages.filter(state="pending").order_by("position"))
    change = {
        "message": str(third.pk),
        "command": "move",
        "revision": third.revision,
        "position": 0,
        "request_key": "move",
    }
    experiment_conversation.control(experiment, **change)
    experiment_conversation.control(experiment, **change)
    third.refresh_from_db()
    experiment_conversation.control(
        experiment,
        message=str(third.pk),
        command="edit",
        revision=third.revision,
        text="Compare the baseline first",
        request_key="edit",
    )
    second.refresh_from_db()
    experiment_conversation.control(
        experiment,
        message=str(second.pk),
        command="remove",
        revision=second.revision,
        request_key="remove",
    )
    experiment_conversation.deliver(helper)
    assert not research_team.inbox(helper)["messages"]
    experiment_conversation.deliver(lead)
    assert research_team.inbox(lead)["messages"][0]["message"] == "Compare the baseline first"
    third.refresh_from_db()
    with pytest.raises(InputValidationError, match="delivered"):
        experiment_conversation.control(
            experiment,
            message=str(third.pk),
            command="edit",
            revision=third.revision,
            text="Too late",
            request_key="late-edit",
        )
    experiment_conversation.deliver(lead)
    experiment_conversation.deliver(lead)
    assert [m["message"] for m in research_team.inbox(lead)["messages"]] == [
        "Compare the baseline first",
        "one",
    ]


@pytest.mark.parametrize("resource", ["deadline", "calls"])
def test_chat_followup_renews_exhausted_resources_without_losing_evidence(
    resource, django_capture_on_commit_callbacks, monkeypatch, settings
):
    from overbae.services import experiment_conversation
    from overbae.tasks.research import advance

    experiment, user, _ = setup_experiment()
    run = experiment_conversation.send(
        experiment, user, text=experiment.objective, request_key="initial"
    )
    lead = run.agents.get(parent__isnull=True)
    action = research.claim(lead, "prior-model", "model", {})
    research.complete(action, {"text": "Retained findings"}, cost=10)
    run.state = {"deadline": "completed", "calls": "exhausted"}[resource]
    run.result = {"reason": "model_call_limit" if resource == "calls" else resource}
    run.completed_at = timezone.now()
    if resource == "deadline":
        run.deadline = timezone.now() - timedelta(hours=1)
    if resource == "calls":
        run.specification["budget"]["max_model_calls"] = 1
    run.save()
    run.agents.update(state="cancelled", completed_at=run.completed_at)
    previous_deadline = run.deadline
    previous_context = run.context_id
    previous_revision = run.experiment_revision_id
    previous_cost = research.allowance(run)["committed_usd"]
    with pytest.raises(InputValidationError):
        research.resume(run, request_key="strict-resume", instructions="Continue")

    sent = []
    monkeypatch.setattr(advance, "delay", lambda identifier: sent.append(identifier))
    client = APIClient()
    client.force_authenticate(user)
    path = f"/api/research-experiments/{experiment.pk}/messages/"
    body = {"text": "Continue from the retained findings", "request_key": "followup"}
    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(path, body, format="json")
    assert response.status_code == 200, response.data
    assert sent == [str(lead.pk)]
    run.refresh_from_db()
    lead.refresh_from_db()
    allowance = research.allowance(run, lead)
    assert run.state == "running"
    assert run.context_id == previous_context
    assert run.experiment_revision_id == previous_revision
    assert allowance["committed_usd"] == previous_cost
    assert allowance["remaining_seconds"] > 14000
    assert allowance["model_calls_remaining"] >= 120
    assert "Retained findings" in str(response.data["messages"])
    assert (
        run.events.get(kind="resumed").payload["previous_deadline"] == previous_deadline.isoformat()
    )
    assert run.events.get(kind="resumed").payload["previous_result"]["reason"] == (
        "model_call_limit" if resource == "calls" else resource
    )
    assert run.user_messages.get(request_key="followup").state == "delivered"
    deadline, specification = run.deadline, run.specification
    repeated = client.post(path, body, format="json")
    assert repeated.status_code == 200, repeated.data
    run.refresh_from_db()
    assert run.deadline == deadline
    assert run.specification == specification
    assert ResearchAssignment.objects.count() == 1
    assert run.events.filter(kind="resumed").count() == 1
    body["text"] = "Different request"
    assert client.post(path, body, format="json").status_code == 400


def test_conversation_retains_public_activity_without_model_request_or_private_reasoning():
    from overbae.services import experiment_conversation

    experiment, user, _ = setup_experiment()
    run = experiment_conversation.send(
        experiment, user, text=experiment.objective, request_key="initial"
    )
    lead = run.agents.get(parent__isnull=True)
    scope = research.claim(lead, "scope", "request_scope", {"mode": "continue"})
    research.complete(scope, research_tools.invoke(scope), cost=0)
    call = research.claim(
        lead, "model", "model", {"messages": [{"role": "system", "content": "private prompt"}]}
    )
    research.complete(
        call, {"text": "Inspecting the selected data", "reasoning": "private reasoning"}, cost=0
    )
    python = research.claim(
        lead, "python", "workspace", {"operation": "python", "code": "print(1)"}
    )
    research.complete(python, {"exit_code": 0, "raw": "hidden output"}, cost=0)
    helper = run.agents.get(parent__isnull=False)
    internal = research.claim(helper, "internal", "model", {})
    research.complete(internal, {"text": "I will ask the lead for a handoff"}, cost=0)
    note = research.claim(lead, "note", "remember", {"text": "Working notes"})
    research.complete(note, {"saved": True}, cost=0)
    schema = research.claim(
        lead, "schema", "platform", {"name": "run_dataset_pipeline", "describe": True}
    )
    research.complete(schema, {"schema": {}}, cost=0)
    lease = research.claim(lead, "lease", "workspace_lease", {})
    pending = research.claim(lead, "message", "message_agent", {})
    failed = research.claim(lead, "note-failure", "remember", {"text": "Working notes"})
    research.complete(failed, {"error": "Notes could not be saved"}, state="failed", cost=0)
    transcript = experiment_conversation.conversation(experiment)
    assert any(item["text"] == "Inspecting the selected data" for item in transcript)
    assert any(item.get("code") == "print(1)" for item in transcript)
    assert "private" not in str(transcript)
    assert "hidden output" not in str(transcript)
    assert "I will ask the lead" not in str(transcript)
    assert not any(item["id"].endswith(str(note.pk)) for item in transcript)
    assert not any(item["id"].endswith(str(schema.pk)) for item in transcript)
    assert not any(item["id"].endswith(str(lease.pk)) for item in transcript)
    assert not any(item["id"].endswith(str(pending.pk)) for item in transcript)
    assert any(item.get("error") == "Notes could not be saved" for item in transcript)
    assert helper.actions.get(pk=internal.pk).result["text"]


def test_conversation_preserves_outcome_links_and_does_not_repeat_final_response():
    from overbae.services import experiment_conversation

    experiment, user, _ = setup_experiment()
    run = experiment_conversation.send(
        experiment, user, text=experiment.objective, request_key="initial"
    )
    summary = "Selected `eval_loss` checkpoint. [Training](#node=train_model)"
    run.state = "completed"
    run.result = {"summary": summary}
    run.completed_at = timezone.now()
    run.save()
    assert experiment_conversation.conversation(experiment)[-1]["text"] == summary
    lead = run.agents.get(parent__isnull=True)
    call = lead.actions.create(
        request_key="final",
        fingerprint="f" * 64,
        tool="model",
        state="completed",
        result={"text": summary},
    )
    transcript = experiment_conversation.conversation(experiment)
    assert [item["text"] for item in transcript if item["role"] == "assistant"] == [summary]
    assert any(item["id"].endswith(str(call.pk)) for item in transcript)
    run.result = {"reason": "admission_denied", "error": "The remaining allowance is insufficient."}
    run.completed_at = timezone.now()
    run.save(update_fields=["result", "completed_at"])
    assert experiment_conversation.conversation(experiment)[-1]["text"] == run.result["error"]


def test_experiment_chat_is_project_scoped():
    experiment, _, _ = setup_experiment()
    outsider = make_user()
    client = APIClient()
    client.force_authenticate(outsider)
    response = client.post(
        f"/api/research-experiments/{experiment.pk}/messages/",
        {"text": "Run", "request_key": "other"},
        format="json",
    )
    assert response.status_code == 404
    assert not ResearchAssignment.objects.exists()


def test_lead_can_investigate_before_planning_but_cannot_launch_jobs():
    from overbae.services import research_agent

    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    lead = run.agents.get(parent__isnull=True)
    available = research_agent.definitions(lead)
    assert (
        "execute" not in available[0]["function"]["parameters"]["properties"]["operation"]["enum"]
    )
    discovery = research.claim(lead, "capabilities", "platform", {"name": "get_model_catalog"})
    assert research_agent.run_tools(lead)
    discovery.refresh_from_db()
    assert discovery.state == "completed"
    assert discovery.result["models"]
    source = research.claim(
        lead, "source-schema", "inspect_source", {"cell": str(dataset.active_cell.pk), "limit": 1}
    )
    assert research_agent.run_tools(lead)
    source.refresh_from_db()
    assert source.state == "completed"
    assert source.result["rows"]
    assert source.result["schema"]
    workbench = research.claim(
        lead,
        "existing-pipelines",
        "platform",
        {"name": "inspect_dataset_workbench", "arguments": {"dataset": str(dataset.pk)}},
    )
    assert research_agent.run_tools(lead)
    workbench.refresh_from_db()
    assert workbench.state == "completed", workbench.result
    publication = research.claim(
        lead,
        "premature-pipeline",
        "platform",
        {"name": "run_dataset_pipeline", "arguments": {}},
    )
    assert research_agent.run_tools(lead)
    publication.refresh_from_db()
    assert publication.state == "failed"
    assert "experiment.plan" in publication.result["error"]
    contract = research.claim(lead, "benchmark-catalogue", "benchmark", {"operation": "catalog"})
    assert research_agent.run_tools(lead)
    contract.refresh_from_db()
    assert contract.state == "completed"
    premature_benchmark = research.claim(
        lead, "premature-benchmark", "benchmark", {"operation": "run"}
    )
    assert research_agent.run_tools(lead)
    premature_benchmark.refresh_from_db()
    assert premature_benchmark.state == "failed"
    premature = research.claim(lead, "premature", "training", {"operation": "create"})
    assert research_agent.run_tools(lead)
    premature.refresh_from_db()
    assert premature.state == "failed"
    helper = run.agents.get(role="evaluation")
    assert research_agent.lease(helper.pk) is None
    partial = research.claim(lead, "partial", "experiment", {"operation": "revise", "revision": 1})
    assert research_agent.run_tools(lead)
    partial.refresh_from_db()
    assert partial.state == "failed"

    document = deepcopy(experiment.revisions.latest("number").document)
    document["nodes"].extend(
        [
            {
                "id": "train",
                "kind": "train",
                "title": "Train candidate",
                "position": {"x": 500, "y": 80},
            },
            {
                "id": "evaluate",
                "kind": "evaluate",
                "title": "Measure candidate",
                "position": {"x": 900, "y": 80},
            },
        ]
    )
    document["edges"] = [
        {"source": "data_0", "target": "train", "output": "data", "input": "data"},
        {"source": "train", "target": "evaluate", "output": "model", "input": "model"},
    ]
    document["outputs"] = {"measurement": {"node": "evaluate", "port": "scores"}}
    revision = research.claim(
        lead,
        "draft-flow",
        "experiment",
        {
            "operation": "plan",
            "revision": 1,
            "document": document,
        },
    )
    assert research_agent.run_tools(lead)
    revision.refresh_from_db()
    assert revision.state == "completed", revision.result
    saved = research_experiments.describe(experiment)
    assert len(saved["document"]["edges"]) == 2
    assert saved["document"]["outputs"] == document["outputs"]
    assert all(node["operation"] is None for node in saved["document"]["nodes"])
    assert saved["runs"][0]["nodes"] == []
    assert not run.artifacts.exists()
    assert "platform" in {tool["function"]["name"] for tool in research_agent.definitions(lead)}
    assert "platform" in {
        tool["function"]["name"]
        for tool in research_agent.definitions(run.agents.get(role="evaluation"))
    }


@pytest.mark.parametrize("fault", ["duplicate", "incompatible", "unused", "source_outcome"])
def test_invalid_plan_reports_wiring_error_and_cannot_unlock_execution(fault):
    from overbae.services import research_agent

    experiment, user, _ = setup_experiment()
    run = start(experiment, user)
    lead = research_agent.lease(run.agents.get(parent__isnull=True).pk)
    document = split_document(experiment)
    document["outputs"] = {"training": {"node": "split", "port": "train"}}
    expected = ["split.data"]
    if fault == "duplicate":
        document["edges"].append(dict(document["edges"][0]))
    elif fault == "incompatible":
        document["edges"][0]["input"] = "model"
        expected = ["data_0.data", "split.model", "target inputs", "data"]
    elif fault == "unused":
        document["nodes"].append(
            {"id": "unused_model", "kind": "model", "title": "Base", "position": {"x": 0, "y": 0}}
        )
        expected = ["unused_model", "Connect or remove"]
    else:
        document["outputs"] = {"input": {"node": "data_0", "port": "data"}}
        expected = ["data_0", "source inputs"]
    action = research.claim(lead, "planning-call", "model", {})
    research_agent.accept_model_response(
        action,
        lead.lease,
        [],
        "Drafting the complete experiment",
        [
            {
                "id": "invalid-plan",
                "type": "function",
                "function": {
                    "name": "experiment",
                    "arguments": json.dumps(
                        {
                            "operation": "plan",
                            "revision": 1,
                            "document": document,
                        }
                    ),
                },
            }
        ],
        {"response_cost": 0},
    )
    rejected = lead.actions.get(request_key="invalid-plan")
    assert rejected.state == "failed"
    assert all(part in rejected.result["details"][0]["message"] for part in expected)
    assert research_agent.needs_plan(lead)
    assert experiment.revisions.count() == 1


def test_historical_run_revises_its_own_draft_without_overwriting_newer_history():
    experiment, user, _ = setup_experiment()
    newer = split_document(experiment)
    saved = research_experiments.revise(
        experiment, expected_version=1, document=newer, request_key="later"
    )
    run = start(experiment, user)
    lead = run.agents.get(parent__isnull=True)
    original = research_experiments.current_revision(run)
    assert original.number == 1
    revised = research_experiments.revise(
        experiment, agent=lead, expected_version=1, document=newer, request_key="rerun-plan"
    )
    assert revised.number > saved.number
    assert research_experiments.current_revision(run).pk == revised.pk
    with pytest.raises(InputValidationError, match="changed"):
        research_experiments.revise(
            experiment, agent=lead, expected_version=1, document=newer, request_key="stale"
        )
    saved.refresh_from_db()
    assert saved.document["nodes"][-1]["title"] == "Train and development"


@pytest.mark.parametrize("fault", [None, "incomplete", "different_sample"])
def test_native_development_node_binds_measured_checks_to_selected_model(fault):
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    campaign, trials = selected_campaign(run, user, dataset)
    trial = trials[1]
    trial.job.validation_cell = dataset.active_cell
    trial.job.save(update_fields=["validation_cell"])
    inputs = {
        "model": {
            "job": str(trial.job_id),
            "campaign": str(campaign.pk),
            "model": trial.job.base_model,
            "fingerprint": "2" * 64,
            "checkpoint": training_campaigns.selection_evidence(
                trial, campaign.specification["metric"]
            )["checkpoint"],
        },
        "data": {"cell": str(dataset.active_cell.pk)},
    }
    node = {"operation": {"tool": "training", "arguments": {"operation": "inspect"}}}
    args = experiment_execution.arguments(node, inputs)
    campaign.state = "running"
    campaign.save(update_fields=["state"])
    training_campaigns.select(campaign, trial_id=trials[0].pk)
    experiment_execution.validate_native_bindings(run, "training", args, inputs)
    with pytest.raises(InputValidationError, match="selected candidate"):
        experiment_execution.validate_native_bindings(
            run, "training", {**args, "operation": "qualify"}, inputs
        )
    with pytest.raises(InputValidationError, match="checkpoint"):
        experiment_execution.validate_native_bindings(
            run, "training", args, {**inputs, "model": {**inputs["model"], "fingerprint": "wrong"}}
        )
    lead = run.agents.get(parent__isnull=True)
    action = research.claim(lead, "measured-development", "training", args)
    action.experiment_inputs = inputs
    action.save()
    campaign.specification.update(
        task="Verify development",
        direction="minimize",
        budget={
            "max_cost_usd": 10,
            "max_seconds": 3600,
            "max_trials": 2,
            "evaluation_reserve_usd": 1,
        },
    )
    campaign.save(update_fields=["specification"])
    research.complete(action, training_campaigns.describe(campaign), cost=0)
    trial.job.validation_runs.update(policy_fingerprint="a" * 64, sample_fingerprint="b" * 64)
    trial.job.validation_runs.create(
        key="1:0",
        attempt=1,
        step=0,
        stream="development",
        state="completed",
        metrics={"eval_loss": 0.6},
        coverage={"expected": 4, "scored": 3 if fault == "incomplete" else 4},
        policy_fingerprint="a" * 64,
        sample_fingerprint=("c" if fault == "different_sample" else "b") * 64,
        receipt_fingerprint="d" * 64,
    )
    scores = experiment_execution.observe(action)["outputs"]["scores"]
    policy = {"metric": "/report/eval_loss", "direction": "minimize"}
    if fault:
        with pytest.raises(InputValidationError, match="coverage|protocol"):
            experiment_settings.compare({"scores": [scores]}, policy)
    else:
        selected = experiment_settings.compare({"scores": [scores]}, policy)["scores"]["selected"]
        assert selected["value"] == pytest.approx(0.3)
        assert selected["input"]["checkpoint"] == {"attempt": 1, "step": 20}
        assert selected["input"]["job"] == str(trial.job_id)
    assert scores["job"] == str(trial.job_id)
    with pytest.raises(InputValidationError, match="exact development"):
        experiment_execution.validate_native_bindings(
            run, "training", args, {**inputs, "data": {"cell": str(uuid.uuid4())}}
        )


def test_training_notifications_wait_for_measurements_or_terminal_jobs():
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    campaign, trials = selected_campaign(run, user, dataset)
    job = trials[0].job
    job.status = "preparing"
    job.save(update_fields=["status"])
    before = research_agent.training_evidence(campaign)
    job.status = "running"
    job.save(update_fields=["status"])
    assert research_agent.training_evidence(campaign) == before
    check = job.validation_runs.create(
        key="1:40",
        attempt=1,
        step=40,
        stream="development",
        state="running",
        metrics={"eval_loss": 0.4},
        coverage={"expected": 4, "scored": 4},
        receipt_fingerprint="d" * 64,
    )
    assert research_agent.training_evidence(campaign) == before
    check.state = "completed"
    check.save(update_fields=["state"])
    measured = research_agent.training_evidence(campaign)
    assert measured != before
    job.status = "failed"
    job.save(update_fields=["status"])
    assert research_agent.training_evidence(campaign) != measured


@pytest.mark.parametrize("envelope", ["direct", "campaign", "experiment"])
def test_large_training_receipts_keep_exact_checkpoint_scores_visible(envelope):
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    campaign, trials = selected_campaign(run, user, dataset)
    campaign.specification.update(
        task="Measure candidate",
        direction="minimize",
        budget={
            "max_cost_usd": 5,
            "max_trials": 2,
            "max_model_calls": 10,
            "evaluation_reserve_usd": 1,
        },
    )
    result = training_campaigns.describe(campaign)
    result["runtime"]["sources"] = {f"module_{i}.py": "source\n" * 1000 for i in range(20)}
    lead = run.agents.get(parent__isnull=True)
    packet = result
    if envelope != "direct":
        packet = {
            "campaign": result,
            "context": {"runtime": result["runtime"]},
            "failures": [],
            "final_qualification": {"id": "qualification", "state": "completed"},
        }
    if envelope == "experiment":
        packet = {"action": "native-receipt", "state": "completed", "outputs": {}, "result": packet}
    action = research.claim(
        lead,
        "inspect-campaign",
        "experiment" if envelope == "experiment" else "training",
        {"operation": "execute" if envelope == "experiment" else "inspect"},
    )
    research.complete(action, packet, cost=0)
    response = research_agent.tool_observation(action)
    assert response["receipt"] == str(action.pk)
    assert response["compacted"] is True
    visible = response["data"]
    if envelope == "experiment":
        assert visible["action"] == "native-receipt"
        visible = visible["result"]
    if envelope != "direct":
        assert visible["final_qualification"]["state"] == "completed"
        visible = visible["campaign"]
    assert visible["selected_trial"] == str(trials[1].pk)
    assert visible["trials"][1]["selection"]["checkpoint"]["step"] == 20
    assert visible["trials"][1]["selection"]["value"] == pytest.approx(0.3)
    assert visible["trials"][0]["development"][0]["metrics"]["eval_loss"] == 0.2
    action.refresh_from_db()
    assert action.result == packet


def test_large_acceptance_facts_keep_attributed_measurements_readable():
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    selected_campaign(run, user, dataset)
    lead = run.agents.get(parent__isnull=True)
    action = research.claim(lead, "facts", "review", {"operation": "facts"})
    packet = research_acceptance.facts(run)
    packet["campaigns"][0]["selected"]["executions"] = [{"configuration": "x" * 20000}]
    packet["campaigns"][0]["trials"][0]["training_trajectory"][0]["metrics"]["diagnostics"] = {
        str(i): "x" * 500 for i in range(50)
    }
    packet["transformations"] = [
        {
            "run": "published-run",
            "state": "completed",
            "source": {"id": "source"},
            "output": {"id": "output"},
            "package": {"id": "package", "sha256": "d" * 64},
            "entrypoints": [{"path": "prepare.py", "content": "input = row['user_input']"}],
        }
    ]
    research.complete(action, packet, cost=0)
    response = research_agent.tool_observation(action)
    assert response["receipt"] == str(action.pk)
    visible = response["data"]
    assert "preview" not in visible
    assert (
        visible["campaigns"][0]["trials"][0]["training_trajectory"][0]["metrics"]["eval_loss"]
        == 0.2
    )
    assert visible["transformations"][0]["entrypoints"][0]["content"] == "input = row['user_input']"
    assert visible["costs"] == packet["costs"]
    assert visible["timing"] == packet["timing"]
    action.refresh_from_db()
    assert action.result == packet


def test_incomplete_drafts_cannot_run_and_removing_them_preserves_history():
    experiment, user, _ = setup_experiment()
    run = start(experiment, user)
    document = split_document(experiment)
    draft = {**document["nodes"][-1], "id": "old_split", "operation": None}
    document["nodes"].append(draft)
    document["edges"].append({**document["edges"][0], "target": "old_split"})
    revision = invoke(run, "revise", revision=1, document=document)["revision"]
    with pytest.raises(InputValidationError, match="Configure"):
        execute_saved(run, revision)
    assert not DataPartitionPlan.objects.exists()
    saved = invoke(run, "revise", revision=revision, remove_nodes=["old_split"])
    latest = experiment.revisions.get(number=saved["revision"]).document
    assert all(edge["target"] != "old_split" for edge in latest["edges"])
    child = execute_saved(run, saved["revision"])
    partition_plans.build(DataPartitionPlan.objects.get().pk)
    experiment_engine.advance(child.pk)
    research_experiments.require_outputs(run)
    assert DataPartitionPlan.objects.count() == 1
    assert any(
        node["id"] == "old_split"
        for node in experiment.revisions.get(number=revision).document["nodes"]
    )
    with pytest.raises(InputValidationError, match="unknown"):
        invoke(run, "revise", revision=saved["revision"], remove_nodes=["missing"])


@pytest.mark.parametrize("verification_kind", ["evaluation", "model"])
def test_campaign_report_does_not_repeat_scientific_verification(verification_kind):
    experiment, user, dataset = setup_experiment()
    run = research.create(
        experiment.project,
        user=user,
        request_key="campaign-report",
        objective="Review the retained campaign",
        task={"deliverable": "Verified campaign report"},
        budget={},
    )
    campaign, _ = selected_campaign(run, user, dataset)
    campaign.state = "completed"
    campaign.save(update_fields=["state"])
    lead = run.agents.get(parent__isnull=True)
    evaluator = run.agents.get(role="evaluation")
    facts = research.claim(evaluator, "facts", "review", {"operation": "facts"})
    research.complete(facts, research_tools.invoke(facts), cost=0)
    proof_retention = research.claim(evaluator, "verification", "retain_artifact", {})
    proof = research.retain(
        proof_retention,
        Artifact(path="verification.md", title="Verification", kind=verification_kind),
        b"Independent evidence assessment",
    )
    research.complete(proof_retention, research.artifact_record(proof), cost=0)
    assessment = research.claim(
        evaluator,
        "verify",
        "finish",
        {
            "outcome": "completed",
            "summary": "Verified the exact campaign",
            "artifacts": [str(proof.pk)],
            "reviewed_campaigns": [str(campaign.pk)],
            "verification_verdict": "passed",
            "deliverables": [
                {
                    "name": "verification",
                    "artifacts": [str(proof.pk)],
                    "findings": [
                        {
                            "kind": "observation",
                            "statement": "The retained campaign is qualified",
                            "evidence": [{"kind": "action", "id": str(facts.pk)}],
                        }
                    ],
                }
            ],
        },
    )
    research.complete(assessment, research_tools.invoke(assessment), cost=0)
    inspected = research.claim(
        lead, "read-handoff", "inspect_action", {"action": str(assessment.pk)}
    )
    research.complete(inspected, research_tools.invoke(inspected), cost=0)
    acceptance = research.claim(
        lead,
        "accept",
        "review_handoff",
        {
            "agent": str(evaluator.pk),
            "handoff": str(assessment.pk),
            "decision": "accepted",
            "rationale": "Checked campaign identity and qualification evidence",
            "evidence": [{"kind": "action", "id": str(inspected.pk)}],
        },
    )
    research.complete(acceptance, research_tools.invoke(acceptance), cost=0)
    retention = research.claim(lead, "report", "retain_artifact", {})
    report = research.retain(
        retention,
        Artifact(path="report.md", title="Report", kind="report"),
        b"Report to review separately",
    )
    research_team.require_verification(run, [report])
    if verification_kind == "evaluation":
        research_team.require_verification(run, [report, proof])
        proof.sha256 = "0" * 64
        with pytest.raises(InputValidationError, match="independent evaluation"):
            research_team.require_verification(run, [report, proof])
    else:
        with pytest.raises(InputValidationError, match="independent evaluation"):
            research_team.require_verification(run, [report, proof])
    model_retention = research.claim(lead, "new-model", "retain_artifact", {})
    model = research.retain(
        model_retention,
        Artifact(path="model.bin", title="Another model", kind="model"),
        b"Different candidate",
    )
    with pytest.raises(InputValidationError, match="independent evaluation"):
        research_team.require_verification(run, [report, model])


def test_acceptance_facts_distinguish_published_checkpoint_from_trained_endpoint():
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    _, trials = selected_campaign(run, user, dataset)
    trials[1].job.validation_runs.create(
        key="1:40",
        attempt=1,
        step=40,
        stream="development",
        state="completed",
        metrics={"eval_loss": 0.7},
        coverage={"expected": 4, "scored": 4},
        receipt_fingerprint="d" * 64,
    )
    selected = research_acceptance.facts(run)["campaigns"][0]["selected"]
    assert selected["published_checkpoint"]["checkpoint"]["step"] == 20
    assert selected["published_checkpoint"]["value"] == pytest.approx(0.3)
    assert selected["training_trajectory"][-1]["step"] == 40
    assert selected["training_trajectory"][-1]["metrics"]["eval_loss"] == 0.7


def test_flow_executes_once_after_model_cost_without_a_money_allocation():
    experiment, user, _ = setup_experiment()
    run = start(experiment, user)
    document = split_document(experiment)
    document["outputs"] = {"training": {"node": "split", "port": "train"}}
    revision = invoke(run, "plan", revision=1, document=document)["revision"]
    lead = run.agents.get(parent__isnull=True)
    model = research.claim(lead, "model-before-launch", "model", {}, 0.3)
    research.complete(model, {}, cost=0.2)
    action = research.claim(
        lead,
        "launch-once",
        "experiment",
        {
            "operation": "run",
            "revision": revision,
            "max_seconds": 600,
        },
    )
    result = research_tools.invoke(action)
    research.complete(action, result, cost=0)
    child = ResearchAssignment.objects.get(pk=result["run"])
    assert "admitted_max_cost_usd" not in result
    assert "max_cost_usd" not in child.specification["budget"]
    assert float(research.allowance(run)["committed_usd"]) == pytest.approx(0.2)
    assert research.claim(lead, "launch-once", "experiment", action.arguments).result["run"] == str(
        child.pk
    )
    assert lead.actions.filter(tool="flow_allocation").count() == 1
    with experiment_checkpoints.store() as store:
        store.setup()
    experiment_engine.advance(child.pk)
    partition_plans.build(DataPartitionPlan.objects.get().pk)
    experiment_engine.advance(child.pk)
    child.refresh_from_db()
    assert child.state == "completed"


def test_model_references_are_saved_inline_without_rewriting_old_revision():
    experiment, user, _ = setup_experiment()
    original = deepcopy(experiment.revisions.get(number=1).document)
    document = deepcopy(original)
    document["nodes"].extend(
        [
            {
                "id": "base",
                "kind": "model",
                "title": "Base",
                "position": {"x": 0, "y": 0},
                "config": {"model": "Qwen/Qwen3-0.6B"},
            },
            {
                "id": "measure",
                "kind": "evaluate",
                "title": "Measure",
                "position": {"x": 400, "y": 0},
                "config": {},
            },
        ]
    )
    document["edges"] = [
        {"source": "base", "target": "measure", "input": "model", "output": "model"}
    ]
    saved = research_experiments.revise(
        experiment, expected_version=1, document=document, request_key="inline"
    )
    assert not any(node["kind"] == "model" for node in saved.document["nodes"])
    assert saved.document["nodes"][-1]["config"]["model"] == {"model": "Qwen/Qwen3-0.6B"}
    assert saved.document["edges"] == []
    assert experiment.revisions.get(number=1).document == original
    contradictory = deepcopy(saved.document)
    contradictory["nodes"].append(document["nodes"][-2])
    contradictory["nodes"][-2]["config"]["model"] = {"model": "Other"}
    contradictory["edges"] = document["edges"]
    with pytest.raises(InputValidationError, match="once"):
        research_experiments.validate_document(experiment.project, contradictory)


def test_running_flow_progress_does_not_wake_the_lead_until_actionable_evidence():
    baseline = {
        "flow_runs": [
            {"run": "flow", "state": "running", "nodes": [{"node": "split", "state": "pending"}]}
        ]
    }
    progress = deepcopy(baseline)
    progress["flow_runs"][0]["nodes"][0]["state"] = "completed"
    assert research_agent.evidence_identity(baseline) == research_agent.evidence_identity(progress)
    progress["flow_runs"][0]["state"] = "completed"
    assert research_agent.evidence_identity(baseline) != research_agent.evidence_identity(progress)
    progress = deepcopy(baseline)
    progress["flow_runs"][0]["failed_nodes"] = ["split"]
    assert research_agent.evidence_identity(baseline) != research_agent.evidence_identity(progress)


def test_run_phase_tracks_drafting_execution_and_verification_from_owned_flow():
    experiment, user, _ = setup_experiment()
    run = start(experiment, user)
    assert research_experiments.run_record(run)["phase"] == "drafting"
    document = split_document(experiment)
    document["outputs"] = {"training": {"node": "split", "port": "train"}}
    revision = invoke(run, "plan", revision=1, document=document)["revision"]
    assert research_experiments.run_record(run)["phase"] == "drafting"
    child = execute_saved(run, revision)
    record = research_experiments.run_record(run)
    assert record["phase"] == "executing"
    assert record["flow_run"] == str(child.pk)
    assert research_experiments.run_record(child)["controller"] == str(run.pk)
    partition_plans.build(DataPartitionPlan.objects.get().pk)
    experiment_engine.advance(child.pk)
    child.refresh_from_db()
    assert child.state == "completed"
    assert research_experiments.run_record(run)["phase"] == "verifying"
    client = APIClient()
    client.force_authenticate(user)
    path = f"/api/research-experiments/{experiment.pk}/"
    assert client.get(path).data["state"] == "running"
    run.state = "unmet"
    run.save(update_fields=["state"])
    assert client.get(path).data["state"] == "unmet"


def test_chat_accepts_duplicate_partition_source_as_metadata_only():
    experiment, user, dataset = setup_experiment()
    partition = partition_plans.request_plan(
        dataset.project,
        name="Retained split",
        request_key="retained-split",
        source_cell=dataset.active_cell,
        recipe={"seed": 12, "fractions": {"train": 0.6, "development": 0.2, "final": 0.2}},
    )
    partition_plans.build(partition.pk)
    duplicate = Dataset.objects.create(project=dataset.project, name="Reimport", intent="train")
    land.land_rows(duplicate, [{"input": f"case {i}", "expected_output": "yes"} for i in range(40)])
    duplicate.refresh_from_db()
    assert duplicate.active_cell.fingerprint == dataset.active_cell.fingerprint
    experiment = research_experiments.create(
        dataset.project,
        user,
        name="Reimport chat",
        objective="Explore training data",
        cells=[duplicate.active_cell.pk],
        request_key="reimport-chat",
    )
    run = research_experiments.start(
        experiment,
        user,
        revision=1,
        request_key="chat",
        budget={},
        scoped=True,
    )
    available = research_tools.input_partitions(run)
    assert [item["partition"] for item in available] == [str(partition.pk)]
    for member in partition.members.select_related("cell"):
        if member.role == "final":
            with pytest.raises(InputValidationError, match="Sealed"):
                research_tools.source_cell(run, member.cell_id)
        else:
            assert research_tools.source_cell(run, member.cell_id).pk == member.cell_id
    with pytest.raises(InputValidationError, match="Sealed"):
        research_tools.source_cell(run, duplicate.active_cell.pk)
