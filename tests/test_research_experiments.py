import json
import uuid
from copy import deepcopy
from datetime import timedelta
from unittest.mock import patch

import pytest
from conftest import frozen_dataset
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from factories import make_project, make_user
from pydantic import ValidationError as ContractError
from rest_framework.test import APIClient

from modal_shared.serving.artifacts import digest_json
from overbae.core.errors import InputValidationError
from overbae.modal.model_registry import get_hf_base
from overbae.models import (
    DataPartitionPlan,
    Dataset,
    DatasetPipeline,
    DeployedModel,
    EvalSet,
    FinetuningJob,
    InferenceRequest,
    NativeEvaluationPlan,
    ResearchAction,
    ResearchAssignment,
    ResearchEvent,
    TrainingCampaign,
    TrainingTrial,
)
from overbae.services import (
    context_graph,
    deployment,
    experiment_checkpoints,
    experiment_compiler,
    experiment_conversation,
    experiment_engine,
    experiment_execution,
    experiment_preflight,
    experiment_settings,
    research,
    research_acceptance,
    research_agent,
    research_benchmarks,
    research_evidence,
    research_experiments,
    research_notes,
    research_serving,
    research_team,
    research_tools,
    research_workspace,
    training_campaigns,
)
from overbae.services.datasets import land, partition_plans
from overbae.services.research_contract import Artifact, Benchmark, Finish, Serving

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


def case(index, answer="yes"):
    """A row a trainer and an evaluator can both read."""
    return {
        "input": f"case {index}",
        "expected_output": answer,
        "messages": [
            {"role": "user", "content": f"case {index}"},
            {"role": "assistant", "content": answer},
        ],
    }


def setup_experiment():
    user = make_user()
    project = make_project(member=user)
    dataset = Dataset.objects.create(project=project, name="Experiment input", intent="train")
    land.land_rows(dataset, [case(i) for i in range(40)])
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


def test_experiment_can_start_without_attached_data():
    user = make_user()
    project = make_project(member=user)
    experiment = research_experiments.create(
        project,
        user,
        name="Explore the project",
        objective="Find a useful experiment",
        cells=[],
        request_key="no-data",
    )

    assert experiment.revisions.get(number=1).document["nodes"] == []
    run = research_experiments.start(
        experiment, user, revision=experiment.version, request_key="start", budget={}
    )
    assert run.specification["context_roots"] == []


@pytest.mark.parametrize("partitioned", [False, True])
def test_chat_attachment_grants_the_selected_canvas_source(partitioned):
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    lead = run.agents.get(parent__isnull=True)
    lead.messages = research_agent.messages(lead)
    extra = Dataset.objects.create(project=experiment.project, name="More cases", intent="train")
    land.land_rows(extra, [case(i) for i in range(10)])
    extra.refresh_from_db()
    if partitioned:
        partition = partition_plans.request_plan(
            experiment.project,
            name="Attached split",
            request_key="attached-split",
            source_cell=extra.active_cell,
            recipe={"seed": 3, "fractions": {"train": 0.6, "development": 0.2, "final": 0.2}},
        )
        partition_plans.build(partition.pk)
    document = deepcopy(experiment.revisions.get(number=experiment.version).document)
    document["nodes"].append(
        {
            "id": "attached",
            "kind": "data",
            "title": extra.name,
            "position": {"x": 80, "y": 400},
            "config": {"cell": str(extra.active_cell.pk)},
        }
    )
    research_experiments.revise(
        experiment,
        expected_version=experiment.version,
        document=document,
        request_key="attach",
    )
    experiment_conversation.send(
        experiment, user, text="Use the attached cases", request_key="followup"
    )
    run.refresh_from_db()
    assert f"cell:{extra.active_cell.pk}" in run.specification["context_roots"]
    assert any(
        source["kind"] == "cell" and source["id"] == str(extra.active_cell.pk)
        for source in run.execution_mandate["sources"]
    )
    lead.assignment = run
    updated = research_agent.messages(lead)
    update = json.loads(updated[-1]["content"])["state_update"]
    assert "inputs" in update
    assert any(
        item["cell"] == str(extra.active_cell.pk)
        or item.get("attached_source", {}).get("cell") == str(extra.active_cell.pk)
        for item in update["inputs"]
    )
    if not partitioned:
        assert research_tools.source_cell(run, extra.active_cell.pk).pk == extra.active_cell.pk
        return
    inputs = research_tools.approved_inputs(run)
    assert any(
        item["cell"] == str(extra.active_cell.pk) and item["access"] == "readable"
        for item in inputs
    )
    final = partition.members.get(role="final")
    document["nodes"][-1]["config"]["cell"] = str(final.cell_id)
    experiment.refresh_from_db()
    research_experiments.revise(
        experiment,
        expected_version=experiment.version,
        document=document,
        request_key="attach-final",
    )
    experiment_conversation.send(
        experiment, user, text="Read this too", request_key="final-followup"
    )
    run.refresh_from_db()
    assert f"cell:{final.cell_id}" in run.specification["context_roots"]
    assert research_tools.source_cell(run, final.cell_id).pk == final.cell_id


def start(experiment, user):
    return research_experiments.start(
        experiment, user, revision=experiment.version, request_key="run", budget={}
    )


def investigation(experiment, user):
    """Adaptive research in the experiment's project: a lead and its independent evaluator."""
    return research.create(
        experiment.project,
        user=user,
        request_key="investigation",
        objective="Study the retained candidates",
        task={"deliverable": "Verified findings"},
        budget={},
    )


def invoke(run, operation, **kwargs):
    lead = run.agents.get(parent__isnull=True)
    action = research.claim(
        lead, str(uuid.uuid4()), "experiment", {"operation": operation, **kwargs}
    )
    result = research_tools.invoke(action)
    research.complete(action, result, cost=0)
    return result


def save(run, document):
    """Save a whole document as the run's lead, the way the Console saves one, and return its
    revision. Agents build flows a stage at a time; tests of execution start from a document."""
    return research_experiments.revise(
        run.experiment_revision.experiment,
        expected_version=research_experiments.current_revision(run).number,
        document=document,
        request_key=str(uuid.uuid4()),
        agent=run.agents.get(parent__isnull=True),
    ).number


def continuation(run, parent):
    lead = run.agents.get(parent__isnull=True)
    action = research.claim(
        lead,
        str(uuid.uuid4()),
        "experiment_decision",
        {
            "parent_run": str(parent.pk),
            "expected_revision": research_experiments.current_revision(run).number,
            "evidence": [f"run:{parent.pk}"],
            "hypothesis": "The retained source and completed stages support the next measurement",
            "alternatives": ["Keep the previous result"],
            "planned_change": "Execute the current saved recipe",
            "expected_effect": "Retain the newly requested outputs",
            "comparison_criterion": "Complete outputs on the admitted source identities",
            "outcome": "continue",
        },
    )
    research.complete(action, research_tools.invoke(action), cost=0)
    return {"kind": "adaptive", "parent_run": str(parent.pk), "decision": str(action.pk)}


def execute_saved(run, revision, *, admission=None):
    with experiment_checkpoints.store() as store:
        store.setup()
    receipt = invoke(run, "run", revision=revision, max_seconds=600, admission=admission)
    assert "run" in receipt, receipt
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


def test_stage_wires_a_flow_from_its_kind_inputs_and_settings():
    experiment, user, _ = setup_experiment()
    run = start(experiment, user)
    original = deepcopy(experiment.revisions.get(number=1).document)
    added = invoke(
        run,
        "stage",
        id="split",
        kind="split",
        inputs={"data": "data_0"},
        settings={
            "name": "Named split",
            "seed": 37,
            "fractions": {"train": 0.8, "development": 0.2},
        },
    )
    saved = experiment.revisions.get(number=added["revision"]).document
    # Everything a node carries beyond the stage follows from it.
    assert saved["nodes"][0] == original["nodes"][0]
    assert saved["edges"] == [
        {"source": "data_0", "output": "data", "target": "split", "input": "data"}
    ]
    assert saved["nodes"][1]["operation"] == {
        "tool": "platform",
        "arguments": {
            "name": "create_data_partition",
            "arguments": {
                "name": "Named split",
                "recipe": {
                    "seed": 37,
                    "fractions": {"train": 0.8, "development": 0.2},
                    "group_by": [],
                    "stratify_by": None,
                    "holdouts": [],
                },
            },
        },
    }
    assert saved["outputs"] == {
        "split_train": {"node": "split", "port": "train"},
        "split_development": {"node": "split", "port": "development"},
    }
    assert added["ready"] and added["stage"] == "split"
    # Renaming leaves the saved configuration, and so the stage's identity, untouched.
    renamed = invoke(run, "stage", id="split", notes="Keep the existing input and connection")
    latest = experiment.revisions.get(number=renamed["revision"]).document
    assert latest["edges"] == saved["edges"]
    assert research_experiments.node_identity(
        latest, "split"
    ) == research_experiments.node_identity(saved, "split")
    assert renamed["changed"] == [
        {"path": ["notes"], "before": None, "after": "Keep the existing input and connection"}
    ]
    # Settings merge into the stage; nothing else about it moves.
    reseeded = invoke(run, "stage", id="split", settings={"recipe": {"seed": 9}})
    assert reseeded["changed"] == [
        {"path": ["settings", "recipe", "seed"], "before": 37, "after": 9}
    ]
    with pytest.raises(InputValidationError, match="no stage missing"):
        invoke(run, "stage", id="split", inputs={"data": "missing"})
    with pytest.raises(InputValidationError, match="split has no input source"):
        invoke(run, "stage", id="split", inputs={"source": "data_0"})
    assert experiment.revisions.count() == reseeded["revision"]


def test_adding_benchmark_models_only_saves_the_target_stage(fake_llm):
    experiment, user, _ = setup_experiment()
    data = frozen_dataset(
        experiment.project,
        [
            {"input": "Question one", "expected_output": "First answer"},
            {"input": "Question two", "expected_output": "Second answer"},
        ],
        contract="train",
    )
    eval_set = EvalSet.objects.create(
        project=experiment.project,
        name="Answer checks",
        criteria=[
            {
                "name": "Has an answer",
                "type": "deterministic",
                "source": "def evaluate(span):\n    return bool(span.output)",
            }
        ],
    )
    model_ids = ["google/gemini-2.5-flash", "openai/gpt-4o-mini", "anthropic/claude-sonnet-4"]
    fake_llm.catalog_payload = [{"id": model, "name": model} for model in model_ids]
    participants = [
        {"key": model.split("/")[0], "kind": "external", "name": model, "model": model}
        for model in model_ids
    ]
    run = start(experiment, user)
    invoke(run, "stage", id="eval_data", kind="data", settings={"cell": str(data.active_cell.pk)})
    split = invoke(
        run,
        "stage",
        id="eval_split",
        kind="split",
        inputs={"data": "eval_data.data"},
        settings={"name": "Evaluation split", "fractions": {"train": 0.5, "development": 0.5}},
    )
    settings = next(stage["settings"] for stage in split["stages"] if stage["id"] == "eval_split")
    partition = partition_plans.request_plan(
        experiment.project,
        name=settings["name"],
        request_key="evaluation-partition",
        source_cell=data.active_cell,
        recipe=settings["recipe"],
    )
    partition_plans.build(partition.pk)
    partition.refresh_from_db()
    assert partition.state == "completed", partition.error
    created = invoke(
        run,
        "stage",
        id="comparison",
        kind="evaluate",
        inputs={"data": "eval_split.development"},
        settings={
            "eval_set": str(eval_set.pk),
            "participants": participants[:1],
            "baseline": participants[0]["key"],
        },
    )
    assert created["ready"], created["issues"]
    original = deepcopy(experiment.revisions.get(number=created["revision"]).document)
    edited = invoke(run, "stage", id="comparison", settings={"participants": participants})
    comparison = next(node for node in original["nodes"] if node["id"] == "comparison")
    comparison["operation"]["arguments"]["participants"] = participants
    assert edited["stage"] == "comparison"
    assert edited["revision"] == created["revision"] + 1
    assert experiment.revisions.get(number=edited["revision"]).document == original
    assert not ResearchAssignment.objects.filter(
        experiment_revision__experiment=experiment, execution__isnull=False
    ).exists()


def test_a_train_stage_reserves_the_sealed_data_its_model_is_qualified_on():
    experiment, user, _ = setup_experiment()
    run = start(experiment, user)

    def staged(result, identifier):
        return next(item for item in result["stages"] if item["id"] == identifier)

    invoke(run, "stage", id="split", kind="split", inputs={"data": "data_0"})
    trained = invoke(
        run,
        "stage",
        id="train",
        kind="train",
        inputs={"data": "split.train"},
        settings={"model": "Cloudflare/clef-flash", "task": "Classify the case"},
    )
    # The author wires what the model learns from; the platform keeps the reservation.
    assert staged(trained, "train")["inputs"] == {
        "data": "split.train",
        "development": "split.development",
    }
    assert staged(trained, "train")["reserved"] == {"final": "split.final"}
    kept = invoke(run, "stage", id="train", inputs={"final": None})
    assert kept["revision"] == trained["revision"]
    qualified = invoke(run, "stage", id="qualify", kind="qualify", inputs={"model": "train"})
    assert staged(qualified, "qualify")["inputs"] == {
        "model": "train.model",
        "data": "split.final",
    }
    assert not [issue for issue in qualified["issues"] if issue.startswith("qualify")]
    selection = invoke(run, "stage", id="qualify", inputs={"data": "split.development"})
    assert selection["ready"] is False
    assert [issue for issue in selection["issues"] if issue.startswith("qualify")]
    assert staged(selection, "train")["reserved"] == {"final": "split.final"}
    invoke(run, "stage", id="qualify", inputs={"data": "split.final"})
    exported = invoke(
        run,
        "stage",
        id="export",
        kind="export_data",
        inputs={"data": "split.final"},
        settings={"format": "jsonl"},
    )
    assert not [issue for issue in exported["issues"] if issue.startswith("export")]
    assert staged(exported, "train")["reserved"] == {"final": "split.final"}


def test_arms_are_compared_from_their_own_qualify_stages():
    experiment, user, _ = setup_experiment()
    run = start(experiment, user)
    invoke(run, "stage", id="split", kind="split", inputs={"data": "data_0"})
    for arm in ("full", "half"):
        invoke(
            run,
            "stage",
            id=f"train_{arm}",
            kind="train",
            inputs={"data": "split.train"},
            settings={"model": "Cloudflare/clef-flash", "task": "Classify the case"},
        )
        qualified = invoke(
            run, "stage", id=f"qualify_{arm}", kind="qualify", inputs={"model": f"train_{arm}"}
        )
    assert not [issue for issue in qualified["issues"] if issue.startswith("qualify")]
    # Each qualify stage is its own evaluation: ranking them is refused when it is staged.
    compared = invoke(
        run,
        "stage",
        id="compare",
        kind="compare",
        inputs={"scores": ["qualify_full.scores", "qualify_half.scores"]},
        settings={"metric": "/report/accuracy", "direction": "maximize"},
    )
    assert compared["ready"] is False
    assert [issue for issue in compared["issues"] if issue.startswith("compare")]
    invoke(run, "remove", stages=["compare"])
    # Sealed data admits one comparison: a shared one cannot follow the arms' own.
    shared = invoke(
        run,
        "stage",
        id="paired",
        kind="qualify",
        inputs={"data": "split.final", "model": "train_full"},
        settings={
            "operation": "benchmark.run",
            "name": "Paired",
            "phase": "final",
            "baseline": "half",
            "participants": [
                {"key": arm, "kind": "trained", "name": arm, "job": str(uuid.uuid4())}
                for arm in ("half", "full")
            ],
        },
    )
    assert shared["ready"] is False
    assert [issue for issue in shared["issues"] if issue.startswith("paired")]


def test_an_arm_trained_off_the_partition_reserves_that_partitions_sealed_data():
    user = make_user()
    project = make_project(member=user)
    cells = []
    for name in ("All cases", "Half of the cases"):
        dataset = Dataset.objects.create(project=project, name=name, intent="train")
        land.land_rows(dataset, [case(i) for i in range(40)])
        dataset.refresh_from_db()
        cells.append(dataset.active_cell.pk)
    experiment = research_experiments.create(
        project, user, name="Arms", objective="Compare arms", cells=cells, request_key="draft"
    )
    run = start(experiment, user)
    invoke(run, "stage", id="split", kind="split", inputs={"data": "data_0"})
    settings = {"model": "Cloudflare/clef-flash", "task": "Classify the case"}
    # An arm given other data is still selected on the partition, and qualified on its final.
    selected = invoke(
        run,
        "stage",
        id="half",
        kind="train",
        inputs={"data": "data_1", "development": "split.development"},
        settings=settings,
    )
    # With one partition in the flow there is no other sealed data to mean.
    alone = invoke(
        run, "stage", id="other", kind="train", inputs={"data": "data_1"}, settings=settings
    )
    for result, identifier in ((selected, "half"), (alone, "other")):
        arm = next(item for item in result["stages"] if item["id"] == identifier)
        assert arm["reserved"] == {"final": "split.final"}


def test_a_train_stage_on_rows_no_trainer_reads_is_told_when_it_is_written():
    user = make_user()
    project = make_project(member=user)
    dataset = Dataset.objects.create(project=project, name="Applications", intent="train")
    land.land_rows(dataset, [{"age": 30 + i, "approved": i % 2} for i in range(40)])
    dataset.refresh_from_db()
    experiment = research_experiments.create(
        project,
        user,
        name="Unprepared",
        objective="Train on the applications",
        cells=[dataset.active_cell.pk],
        request_key="draft",
    )
    run = start(experiment, user)
    invoke(run, "stage", id="split", kind="split", inputs={"data": "data_0"})
    # The partition is cut when the flow runs; its rows are the ones it is cut from.
    trained = invoke(
        run,
        "stage",
        id="train",
        kind="train",
        inputs={"data": "split.train"},
        settings={"model": "Cloudflare/clef-flash", "task": "Predict approval"},
    )
    assert trained["ready"] is False
    assert [issue for issue in trained["issues"] if issue.startswith("train: Applications")]


def test_a_train_stage_on_a_dataset_not_declared_for_training_is_told_when_it_is_written():
    user = make_user()
    project = make_project(member=user)
    dataset = Dataset.objects.create(project=project, name="Uploaded")
    land.land_rows(dataset, [case(i) for i in range(40)])
    dataset.refresh_from_db()
    experiment = research_experiments.create(
        project,
        user,
        name="Undeclared",
        objective="Train on the upload",
        cells=[dataset.active_cell.pk],
        request_key="draft",
    )
    run = start(experiment, user)
    # Admission checks the dataset's declared use with its rows; so does the stage call.
    trained = invoke(
        run,
        "stage",
        id="train",
        kind="train",
        inputs={"data": "data_0"},
        settings={"model": "Cloudflare/clef-flash", "task": "Classify the case"},
    )
    assert trained["ready"] is False
    assert [issue for issue in trained["issues"] if issue.startswith("train: Uploaded is a")]


def test_a_partition_member_named_by_its_cell_names_the_partition_output():
    experiment, user, _ = setup_experiment()
    run = start(experiment, user)
    split = invoke(run, "stage", id="split", kind="split", inputs={"data": "data_0"})
    child = execute_saved(run, split["revision"])
    plan = DataPartitionPlan.objects.get()
    partition_plans.build(plan.pk)
    experiment_engine.advance(child.pk)
    members = {member.role: str(member.cell_id) for member in plan.members.all()}
    trained = invoke(
        run,
        "stage",
        id="train",
        kind="train",
        inputs={"data": members["train"], "final": members["final"]},
        settings={"model": "Cloudflare/clef-flash", "task": "Classify the case"},
    )
    stage = next(item for item in trained["stages"] if item["id"] == "train")
    assert stage["inputs"]["data"] == "split.train"
    assert stage["reserved"] == {"final": "split.final"}
    retained = invoke(
        run, "stage", id="final-data", kind="data", settings={"cell": members["final"]}
    )
    assert any(item["id"] == "final-data" for item in retained["stages"])
    assert str(research_tools.source_cell(run, members["final"]).pk) == members["final"]
    assert retained["revision"] > trained["revision"]
    assert experiment.revisions.count() == retained["revision"]


def test_partition_creation_does_not_revoke_access_to_original_training_data():
    experiment, user, _ = setup_experiment()
    run = start(experiment, user)
    split = invoke(run, "stage", id="split", kind="split", inputs={"data": "data_0"})
    child = execute_saved(run, split["revision"])
    partition_plans.build(DataPartitionPlan.objects.get().pk)
    experiment_engine.advance(child.pk)
    trained = invoke(
        run,
        "stage",
        id="train",
        kind="train",
        inputs={"data": "data_0"},
        settings={"model": "Cloudflare/clef-flash", "task": "Classify the case"},
    )
    assert trained["ready"] is False
    assert not any(issue.startswith("train: data_0 holds") for issue in trained["issues"])
    assert research_tools.source_cell(run, DataPartitionPlan.objects.get().source_cell_id)


def test_a_train_stage_whose_rows_are_held_out_for_its_final_evaluation_is_told_so():
    user = make_user()
    project = make_project(member=user)
    dataset = Dataset.objects.create(project=project, name="Experiment input", intent="train")
    land.land_rows(dataset, [case(i) for i in range(40)])
    # A "subset" drawn from every row instead of from the partition's train output.
    subset = Dataset.objects.create(project=project, name="Subset", intent="train")
    land.land_rows(subset, [case(i) for i in range(39)])
    experiment = research_experiments.create(
        project,
        user,
        name="Two arms",
        objective="Train on all rows and on a subset",
        cells=[
            Dataset.objects.get(pk=dataset.pk).active_cell.pk,
            Dataset.objects.get(pk=subset.pk).active_cell.pk,
        ],
        request_key="draft",
    )
    run = start(experiment, user)
    split = invoke(run, "stage", id="split", kind="split", inputs={"data": "data_0"})
    child = execute_saved(run, split["revision"])
    partition_plans.build(DataPartitionPlan.objects.get().pk)
    experiment_engine.advance(child.pk)
    trained = invoke(
        run,
        "stage",
        id="train",
        kind="train",
        inputs={"data": "data_1", "development": "split.development"},
        settings={"model": "Cloudflare/clef-flash", "task": "Classify the case"},
    )
    assert trained["ready"] is False
    assert [issue for issue in trained["issues"] if "held out for final evaluation" in issue]


def test_a_train_stage_reserving_data_that_is_no_partitions_final_member_is_told_so():
    user = make_user()
    project = make_project(member=user)
    cells = []
    for name in ("Training rows", "Hand-made holdout"):
        dataset = Dataset.objects.create(project=project, name=name, intent="train")
        land.land_rows(dataset, [case(i) for i in range(40)])
        cells.append(Dataset.objects.get(pk=dataset.pk).active_cell.pk)
    experiment = research_experiments.create(
        project,
        user,
        name="Unsealed holdout",
        objective="Train and qualify",
        cells=cells,
        request_key="draft",
    )
    run = start(experiment, user)
    trained = invoke(
        run,
        "stage",
        id="train",
        kind="train",
        inputs={"data": "data_0", "final": "data_1"},
        settings={"model": "Cloudflare/clef-flash", "task": "Classify the case"},
    )
    assert trained["ready"] is False
    assert [issue for issue in trained["issues"] if "not a partition's final member" in issue]


def partitioned_run(experiment, user):
    """A run whose flow has cut its data into train and development partitions."""
    run = start(experiment, user)
    split = invoke(
        run,
        "stage",
        id="split",
        kind="split",
        inputs={"data": "data_0"},
        settings={"fractions": {"train": 0.8, "development": 0.2}},
    )
    child = execute_saved(run, split["revision"])
    partition_plans.build(DataPartitionPlan.objects.get().pk)
    experiment_engine.advance(child.pk)
    return run, child


def test_a_node_whose_operation_returned_a_list_is_still_described():
    experiment, user, _ = setup_experiment()
    _, child = partitioned_run(experiment, user)
    node = child.execution.nodes.get(node="split")
    ResearchAction.objects.filter(pk=node.action_id).update(result=[{"deployment": "retained"}])
    described = next(
        item for item in research_experiments.run_record(child)["nodes"] if item["node"] == "split"
    )
    assert described["result"] == {"records": [{"deployment": "retained"}]}


def test_a_receipt_is_read_by_its_flow_run_and_a_wrong_identifier_answers_with_what_exists():
    experiment, user, _ = setup_experiment()
    run, child = partitioned_run(experiment, user)
    lead = run.agents.get(parent__isnull=True)
    research_agent.reconcile(run)
    receipt = run.artifacts.get(metadata__flow_run=str(child.pk))

    def call(tool, arguments):
        return research_tools.invoke(research.claim(lead, str(uuid.uuid4()), tool, arguments))

    assert str(receipt.pk) in call("inspect_action", {"action": str(child.pk)})["text"]
    missed = json.loads(call("inspect_action", {"action": str(uuid.uuid4())})["text"])
    assert missed["found"] is False and missed["artifacts"]
    # A review names an artifact; given a receipt of a call it says what it reviews instead.
    partition = child.execution.nodes.get(node="split").action_id
    unreviewed = call("review", {"operation": "data", "artifact": str(partition)})
    assert unreviewed["reviewed"] is False and "inspect_action" in unreviewed["identifier"]


def test_a_stage_reading_an_existing_partition_is_checked_like_the_data_it_yields():
    experiment, user, _ = setup_experiment()
    run, prepared = partitioned_run(experiment, user)
    staged = invoke(
        run,
        "stage",
        id="evaluate",
        kind="evaluate",
        inputs={"data": "split.development"},
        settings={
            "name": "Development check",
            "participants": [
                {"key": "base", "name": "Base", "kind": "foundation", "model": "Qwen/Qwen3-0.6B"}
            ],
            "baseline": "base",
        },
    )
    # These rows are no benchmark suite. The stage says so when written, not when it starts.
    assert staged["ready"] is False
    assert [issue for issue in staged["issues"] if "split.development" in issue]


def test_an_inference_stage_is_asked_in_one_form():
    experiment, user, _ = setup_experiment()
    run = start(experiment, user)
    decision = {"kind": "choice", "state": "{}", "question": "Approve?", "options": ["0", "1"]}
    document = deepcopy(experiment.revisions.latest("number").document)
    document["nodes"].append(
        {
            "id": "inference",
            "kind": "inference",
            "title": "Predict",
            "position": {"x": 500, "y": 80},
            "config": {},
            "operation": {
                "tool": "serving",
                "arguments": {"operation": "infer", "decisions": [decision], "example": "one"},
            },
        }
    )
    problems = experiment_preflight.issues(run.project, document)
    assert [issue for issue in problems if issue.startswith("inference")]
    del document["nodes"][-1]["operation"]["arguments"]["example"]
    assert not experiment_preflight.issues(run.project, document)


def test_an_operation_answer_is_reviewed_with_the_flow_run_states_the_lead_is_sent():
    experiment, user, _ = setup_experiment()
    run, child = partitioned_run(experiment, user)
    child.refresh_from_db()
    evidence = research_acceptance.operation_evidence(
        run.agents.get(parent__isnull=True), {"started_at": run.created_at}
    )
    assert [(item["run"], item["state"]) for item in evidence["flow_runs"]] == [
        (str(child.pk), child.state)
    ]


def test_unknown_setting_is_named_without_echoing_its_value():
    experiment, user, _ = setup_experiment()
    run = start(experiment, user)
    with pytest.raises(InputValidationError, match="train has no setting prompt") as error:
        invoke(
            run,
            "stage",
            id="train_0",
            kind="train",
            inputs={"data": "data_0"},
            settings={"task": "Predict the label", "prompt": "private request content"},
        )
    assert "private request content" not in str(error.value)
    assert not run.campaigns.exists() and experiment.revisions.count() == 1


def test_agent_dispatches_saved_partition_and_completion_requires_its_receipt():
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    revision = save(run, split_document(experiment))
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
    save(run, changed)
    with pytest.raises(InputValidationError, match="current saved flow"):
        research_experiments.require_outputs(run)


def test_a_run_that_adds_a_stage_keeps_the_results_of_the_stages_it_left_unchanged():
    experiment, user, _ = setup_experiment()
    run = start(experiment, user)
    document = split_document(experiment)
    document["outputs"] = {"training": {"node": "split", "port": "train"}}
    first = execute_saved(run, save(run, document))
    partition_plans.build(DataPartitionPlan.objects.get().pk)
    experiment_engine.advance(first.pk)
    first.refresh_from_db()
    assert first.state == "completed", first.result
    added = invoke(
        run,
        "stage",
        id="export",
        kind="export_data",
        inputs={"data": "split.train"},
        settings={"format": "jsonl"},
    )
    second = execute_saved(run, added["revision"], admission=continuation(run, first))
    kept = second.execution.nodes.get(node="split")
    # What the new stage takes further is what the first run produced, not a second cut of it.
    assert kept.reused_from_id == first.execution.nodes.get(node="split").pk
    assert DataPartitionPlan.objects.count() == 1
    second.refresh_from_db()
    assert second.state == "completed", second.result
    again = execute_saved(run, added["revision"], admission=continuation(run, second))
    assert again.pk != second.pk and DataPartitionPlan.objects.count() == 1
    forced = invoke(
        run, "run", rerun_from=["split"], max_seconds=600, admission=continuation(run, again)
    )
    experiment_engine.advance(forced["run"])
    assert DataPartitionPlan.objects.count() == 2


def test_invalid_node_reports_the_actionable_native_argument_error_before_launch():
    experiment, user, _ = setup_experiment()
    run = start(experiment, user)
    document = split_document(experiment)
    document["nodes"][1]["operation"]["arguments"]["arguments"]["recipe"]["seed"] = -1
    revision = save(run, document)
    refused = invoke(run, "run", revision=revision)
    # A flow that is not ready is an answer about the flow: nothing is admitted.
    assert refused["started"] is False and "recipe.seed" in refused["issues"][0]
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
    revision = save(run, document)
    refused = invoke(run, "run", revision=revision)
    assert refused["started"] is False and "source_cell" in refused["issues"][0]
    assert not ResearchAssignment.objects.filter(execution__isnull=False).exists()
    assert not DataPartitionPlan.objects.exists()
    document["nodes"][1]["kind"] = "train"
    document["nodes"][1]["operation"] = {"tool": tool, "arguments": arguments}
    with pytest.raises(InputValidationError, match="compatible ports"):
        save(run, document)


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


def test_a_data_node_bound_by_its_cell_alone_records_the_cells_fingerprint():
    experiment, _, dataset = setup_experiment()
    document = split_document(experiment)
    document["nodes"][0]["config"].pop("fingerprint")
    saved = research_experiments.revise(
        experiment, expected_version=1, document=document, request_key="by-cell"
    )
    assert saved.document["nodes"][0]["config"]["fingerprint"] == dataset.active_cell.fingerprint


def test_nested_cell_identity_is_rejected_before_input_admission_and_can_be_corrected():
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    identity = {
        "cell": str(dataset.active_cell.pk),
        "dataset": str(dataset.pk),
        "fingerprint": dataset.active_cell.fingerprint,
    }
    with pytest.raises(InputValidationError):
        invoke(run, "stage", id="published", kind="data", settings={"cell": identity})
    assert experiment.revisions.count() == 1
    invoke(run, "stage", id="published", kind="data", settings={"cell": identity["cell"]})
    saved = research_experiments.current_revision(run)
    assert (
        next(node for node in saved.document["nodes"] if node["id"] == "published")["config"]
        == identity
    )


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
    revision = save(run, document)
    child = execute_saved(run, revision)
    partition_plans.build(DataPartitionPlan.objects.get().pk)
    experiment_engine.advance(child.pk)
    document["nodes"][1]["notes"] = "Partition retained; continue with training"
    assert save(run, document) == revision + 1
    outputs = child.execution.nodes.get(node="split").outputs
    assert outputs["final"]["sealed"]
    research_experiments.require_outputs(run)
    for cell in (dataset.active_cell.pk, outputs["final"]["cell"]):
        assert str(research_tools.source_cell(run, cell).pk) == str(cell)


def test_unknown_node_acknowledgement_is_reconciled_without_resubmitting():
    experiment, user, _ = setup_experiment()
    run = start(experiment, user)
    revision = save(run, split_document(experiment))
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
def test_final_graph_data_is_readable_and_qualification_retains_exact_identity(operation):
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    document = split_document(experiment)
    document["nodes"][1]["operation"]["arguments"]["arguments"]["recipe"]["fractions"] = {
        "train": 0.7,
        "development": 0.2,
        "final": 0.1,
    }
    revision = save(run, document)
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
    inputs = experiment_engine.inputs_for(scope, node, receipts)
    final = inputs["data"]
    assert str(research_tools.source_cell(child, final["cell"]).pk) == final["cell"]
    links = experiment_conversation.delivered_outputs(experiment, {"final": final})
    assert final["cell"] in str(links)
    if operation != "qualify":
        return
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
    assert str(research_tools.source_cell(child, final["cell"]).pk) == final["cell"]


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


@pytest.mark.parametrize("later_run", [False, True])
def test_shared_final_benchmark_binds_selected_campaign_and_prevents_duplicate_qualification(
    monkeypatch, later_run
):
    monkeypatch.setenv("MODAL_ENVIRONMENT", "test")
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    campaign, trials = selected_campaign(run, user, dataset)
    if later_run:
        # A later run of the experiment compares what a stopped earlier run trained, on the
        # final data that run reserved.
        ResearchAssignment.objects.filter(pk=run.pk).update(
            state="cancelled", completed_at=timezone.now()
        )
        run = research_experiments.start(
            experiment, user, revision=experiment.version, request_key="later", budget={}
        )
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
        research.claim(lead, "final-comparison", "benchmark", request.model_dump(mode="json")),
        request,
    )
    campaign.refresh_from_db()
    assert campaign.state == "evaluating"
    assert str(campaign.evaluation_id) == receipt["id"]
    training_campaigns.qualify(campaign)
    assert NativeEvaluationPlan.objects.count() == 1
    with pytest.raises(InputValidationError, match="already been admitted"):
        research_benchmarks.invoke(
            research.claim(lead, "repeat-comparison", "benchmark", request.model_dump(mode="json")),
            request,
        )


def test_development_only_study_is_reviewable_without_claiming_final_qualification():
    experiment, user, dataset = setup_experiment()
    run = investigation(experiment, user)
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
    campaign.decision_owner = "research"
    campaign.decision_agent = lead
    campaign.save(update_fields=["decision_owner", "decision_agent"])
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
    run = investigation(experiment, user)
    evaluator = run.agents.get(role="evaluation")
    assert not research_team.ready(evaluator)
    selected_campaign(run, user, dataset)
    assert research_team.ready(evaluator)


def test_qualification_receipt_keeps_its_failed_attempt_after_a_retry():
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    campaign, _ = selected_campaign(run, user, dataset)
    campaign.final_cell = dataset.active_cell
    campaign.save(update_fields=["final_cell"])
    participants = [
        {"key": "candidate", "kind": "trained", "job": str(campaign.selected_trial.job_id)}
    ]
    attempts = [
        NativeEvaluationPlan.objects.create(
            project=run.project,
            final_cell=dataset.active_cell,
            request_key=f"campaign:{campaign.pk}:final:{i}",
            state=state,
            config={"participants": participants},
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
    observed = experiment_execution.observe(action)
    assert observed["state"] == "failed" and observed["outputs"] == {}
    action.refresh_from_db()
    assert action.result["final_qualification"]["id"] == str(attempts[0].pk)


def test_a_qualify_stage_completes_on_a_campaign_its_evaluation_has_closed():
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    campaign, _ = selected_campaign(run, user, dataset)
    campaign.final_cell = dataset.active_cell
    campaign.save(update_fields=["final_cell"])
    participants = [
        {"key": "candidate", "kind": "trained", "job": str(campaign.selected_trial.job_id)}
    ]
    evaluation = NativeEvaluationPlan.objects.create(
        project=run.project,
        final_cell=dataset.active_cell,
        request_key=f"campaign:{campaign.pk}:final:0",
        state="completed",
        config={"participants": participants},
        results={"completion": {"status": "complete"}},
    )
    TrainingCampaign.objects.filter(pk=campaign.pk).update(
        evaluation=evaluation, state="evaluating"
    )
    action = research.claim(
        run.agents.get(parent__isnull=True),
        "qualify",
        "training",
        {"operation": "qualify", "campaign": str(campaign.pk)},
    )
    research.complete(action, {"final_qualification": {"id": str(evaluation.pk)}}, cost=0)
    # The evaluation ended before the campaign recorded it: the stage closes the campaign
    # first, so what runs next reads a qualified campaign.
    assert experiment_execution.observe(action)["state"] == "completed"
    campaign.refresh_from_db()
    assert campaign.state == "completed"


@pytest.mark.parametrize(("outcome", "kept"), [("unmet", True), ("cancelled", False)])
def test_a_run_that_settles_unmet_keeps_the_model_it_trained(outcome, kept):
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    campaign, _ = selected_campaign(run, user, dataset)
    run.state, run.completed_at = outcome, timezone.now()
    run.save(update_fields=["state", "completed_at"])
    research_agent.reconcile(run)
    campaign.refresh_from_db()
    assert (campaign.state == "selected") == kept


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


@pytest.mark.parametrize("status", ["ready", "failed", None])
def test_deploy_stage_uses_the_checkpoints_standard_deployment(status):
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    campaign, trials = selected_campaign(run, user, dataset)
    campaign.state = "completed"
    campaign.save(update_fields=["state"])
    job = trials[1].job
    job.remote_job_id = "training:standard"
    job.save(update_fields=["remote_job_id"])
    if status:
        DeployedModel.objects.create(
            project=run.project, finetuning_job=job, model_id="trained-model", status=status
        )
    lead = run.agents.get(parent__isnull=True)
    action = research.claim(
        lead, "deploy", "serving", {"operation": "deploy", "campaign": str(campaign.pk)}
    )
    result = research_serving.invoke(action, Serving.model_validate(action.arguments))
    research.complete(action, result, cost=0)

    model = DeployedModel.objects.get(finetuning_job=job)
    assert "lease" not in model.serving_runtime
    assert [item["deployment"] for item in result] == [str(model.pk)]
    observed = experiment_execution.observe(action)
    if status == "ready":
        assert observed["outputs"]["deployment"]["deployment"] == str(model.pk)
    else:
        assert model.status in deployment.ACTIVE_STATUSES
        assert observed["state"] == model.status


@pytest.mark.parametrize("status", [None, "failed", "deleted"])
@pytest.mark.parametrize(
    "limits", [{"execution_seconds": 600, "ttl_seconds": 3600}, {"ttl_seconds": 180}]
)
def test_explicit_serving_limits_own_the_first_deployment_and_retries(fake_modal, status, limits):
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    campaign, trials = selected_campaign(run, user, dataset)
    campaign.state = "completed"
    campaign.save(update_fields=["state"])
    job = trials[1].job
    job.provider = "modal"
    job.base_model = "LiquidAI/LFM2.5-230M"
    job.remote_job_id = "training:bounded"
    job.save(update_fields=["provider", "base_model", "remote_job_id"])
    base = get_hf_base(job.base_model)
    manifest = {"repo": base}
    manifest["identity"] = digest_json(manifest)
    fake_modal.files[f".base_models/{base.replace('/', '--')}/.base-manifest.json"] = json.dumps(
        manifest
    ).encode()
    if status:
        DeployedModel.objects.create(
            project=run.project, finetuning_job=job, model_id="trained-model", status=status
        )
    lead = run.agents.get(parent__isnull=True)
    action = research.claim(
        lead,
        "bounded-deploy",
        "serving",
        {"operation": "deploy", "campaign": str(campaign.pk), **limits},
    )
    request = Serving.model_validate(action.arguments)
    result = research_serving.invoke(action, request)
    model = DeployedModel.objects.get(finetuning_job=job)
    lease = model.serving_runtime.get("lease")
    assert lease is not None
    assert lease["assignment"] == str(run.pk)
    assert lease["execution_seconds"] == request.execution_seconds
    assert lease["ttl_seconds"] == request.ttl_seconds
    generation = model.deployment_generation
    assert research_serving.invoke(action, request) == result
    model.refresh_from_db()
    assert model.deployment_generation == generation
    assert model.serving_runtime["lease"]["allocation"] == lease["allocation"]
    assert research_serving.deployments(run).get().pk == model.pk


@pytest.mark.parametrize("status", ["ready", "queued"])
@pytest.mark.parametrize("leased", [False, True])
def test_explicit_serving_limits_do_not_reuse_a_deployment_exceeding_them(status, leased):
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    campaign, trials = selected_campaign(run, user, dataset)
    campaign.state = "completed"
    campaign.save(update_fields=["state"])
    model = DeployedModel.objects.create(
        project=run.project,
        finetuning_job=trials[1].job,
        model_id="persistent-model",
        status=status,
        serving_runtime={
            "lease": {
                "assignment": str(run.pk),
                "allocation": str(uuid.uuid4()),
                "ttl_seconds": 3600,
                "deadline": (timezone.now() + timedelta(hours=1)).isoformat(),
            }
        }
        if leased
        else {},
    )
    generation = model.deployment_generation
    runtime = deepcopy(model.serving_runtime)
    action = research.claim(
        run.agents.get(parent__isnull=True),
        "bounded-deploy",
        "serving",
        {"operation": "deploy", "campaign": str(campaign.pk), "ttl_seconds": 180},
    )
    with pytest.raises(InputValidationError):
        research_serving.invoke(action, Serving.model_validate(action.arguments))
    model.refresh_from_db()
    assert model.deployment_generation == generation
    assert model.status == status
    assert model.serving_runtime == runtime
    assert not ResearchAction.objects.filter(agent=action.agent, tool="serving_allocation").exists()


def test_completion_facts_carry_a_deployment_state_and_the_lease_it_served_under():
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    _, trials = selected_campaign(run, user, dataset)
    deadline = (timezone.now() - timedelta(seconds=5)).isoformat()
    DeployedModel.objects.create(
        project=run.project,
        finetuning_job=trials[1].job,
        model_id="experiment-model",
        status="ready",
        serving_runtime={
            "lease": {
                "assignment": str(run.pk),
                "allocation": str(uuid.uuid4()),
                "ttl_seconds": 180,
                "deadline": deadline,
            }
        },
    )
    (served,) = research_acceptance.facts(run)["serving"]
    # A reply that says how long a deployment served, and that it closed, is checked on these.
    assert served["state"] == "closed"
    assert served["lease"] == {"ttl_seconds": 180, "deadline": deadline, "closed_at": None}


def test_a_deployment_that_answered_nothing_holds_completion_and_says_what_to_send(fake_llm):
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    _, trials = selected_campaign(run, user, dataset)
    model = DeployedModel.objects.create(
        project=run.project,
        finetuning_job=trials[1].job,
        model_id="experiment-model",
        status="ready",
        serving_runtime={
            "lease": {
                "assignment": str(run.pk),
                "allocation": str(uuid.uuid4()),
                "ttl_seconds": 1800,
                "deadline": (timezone.now() + timedelta(minutes=20)).isoformat(),
            }
        },
    )

    (held,) = research_acceptance.serving_gaps(run)
    assert str(model.pk) in held and "serving(operation=infer)" in held
    # Closed after its one request failed, it delivers nothing and holds nothing.
    InferenceRequest.objects.create(
        project=run.project,
        deployment=model,
        request_key="failed",
        fingerprint="f" * 64,
        payload={"source": "research", "messages": [{"role": "user", "content": "Hello"}]},
        state="failed",
        next_poll_at=timezone.now(),
        deadline=timezone.now(),
    )
    model.serving_runtime["lease"]["closed_at"] = timezone.now().isoformat()
    model.save(update_fields=["serving_runtime"])
    assert research_acceptance.serving_gaps(run) == []
    # A deployment that answered in full holds nothing. How good a chat model's reply is
    # belongs to its benchmark.
    serving = DeployedModel.objects.create(
        project=run.project,
        finetuning_job=trials[0].job,
        model_id="experiment-model-again",
        status="ready",
        serving_runtime={
            "lease": {
                "assignment": str(run.pk),
                "allocation": str(uuid.uuid4()),
                "ttl_seconds": 1800,
                "deadline": (timezone.now() + timedelta(minutes=20)).isoformat(),
            }
        },
    )
    InferenceRequest.objects.create(
        project=run.project,
        deployment=serving,
        request_key="answered",
        fingerprint="a" * 64,
        payload={"source": "research", "messages": [{"role": "user", "content": "Hello"}]},
        result={"content": "Log in and open Refunds."},
        state="succeeded",
        next_poll_at=timezone.now(),
        deadline=timezone.now(),
    )
    assert research_acceptance.serving_gaps(run) == []
    assert not fake_llm.requests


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
    revision = save(run, document)
    refused = invoke(run, "run", revision=revision)
    assert refused["started"] is False
    assert "model.catalogue" in refused["issues"][0] and "model.checkpoint" in refused["issues"][0]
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
    revision = save(run, document)
    history = research_agent.messages(lead)
    # The first packet is never rewritten; the new revision arrives as a state update.
    assert history[: len(lead.messages)] == lead.messages
    update = json.loads(history[-1]["content"])["state_update"]
    assert update["experiment"]["revision"] == revision
    # An agent reads the flow as stages; the saved document is the Console's view of it.
    assert [stage["id"] for stage in update["experiment"]["stages"]] == ["data_0", "split"]
    assert update["experiment"]["stages"][1]["inputs"] == {"data": "data_0.data"}
    assert "working_brief" not in update
    current = research_agent.shown(history)
    assert current["working_brief"]["objective"] == original["working_brief"]["objective"]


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
    sent_objective = body["objective"]
    body["objective"] = "Changed request"
    rejected = client.post("/api/research-experiments/", body, format="json")
    assert rejected.status_code == 400
    created = ResearchAssignment.objects.get().experiment_revision.experiment
    document = created.revisions.get(number=1).document
    document["nodes"][0]["title"] = "Renamed input"
    body.update(objective=sent_objective, document=document)
    redefined = client.post("/api/research-experiments/", body, format="json")
    assert redefined.status_code == 400
    created.refresh_from_db()
    assert created.version == 1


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
    action = research.claim(lead, "finish", "finish", {})
    held = research_tools.finish(action, Finish(outcome="blocked", summary="No usable partition"))
    assert held["accepted"] is False
    run.refresh_from_db()
    assert run.state == "running"
    experiment_conversation.deliver(lead)
    assert research_team.inbox(lead)["messages"][0]["message"] == "Use a fresh internal partition"


def test_followups_are_ordered_and_editable_until_they_are_delivered():
    from overbae.services import experiment_conversation, research_team

    experiment, user, _ = setup_experiment()
    run = experiment_conversation.send(
        experiment, user, text=experiment.objective, request_key="initial"
    )
    lead = run.agents.get(parent__isnull=True)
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


def test_conversation_lists_every_call_without_the_model_request_or_private_reasoning():
    from overbae.services import experiment_conversation

    experiment, user, _ = setup_experiment()
    run = experiment_conversation.send(
        experiment, user, text=experiment.objective, request_key="initial"
    )
    lead = run.agents.get(parent__isnull=True)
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
    note = research.claim(lead, "note", "remember", {"text": "Working notes"})
    research.complete(note, {"saved": True}, cost=0)
    schema = research.claim(
        lead, "schema", "platform", {"name": "run_dataset_pipeline", "describe": True}
    )
    research.complete(schema, {"schema": {}}, cost=0)
    lease = research.claim(lead, "lease", "workspace_lease", {})
    failed = research.claim(lead, "note-failure", "remember", {"text": "Working notes"})
    research.complete(failed, {"error": "Notes could not be saved"}, state="failed", cost=0)
    transcript = experiment_conversation.conversation(experiment)
    assert any(item["text"] == "Inspecting the selected data" for item in transcript)
    assert any(item.get("code") == "print(1)" for item in transcript)
    assert "private" not in str(transcript)
    assert "hidden output" not in str(transcript)
    assert any(item["id"].endswith(str(note.pk)) for item in transcript)
    assert any(item["id"].endswith(str(schema.pk)) for item in transcript)
    assert not any(item["id"].endswith(str(lease.pk)) for item in transcript)
    assert any(item.get("error") == "Notes could not be saved" for item in transcript)


def test_a_model_request_in_hand_shows_what_it_has_written_and_thought_so_far():
    from overbae.services import experiment_conversation

    experiment, user, _ = setup_experiment()
    run = experiment_conversation.send(
        experiment, user, text=experiment.objective, request_key="initial"
    )
    lead = run.agents.get(parent__isnull=True)
    call = research.claim(lead, "model", "model", {})

    def shown():
        return {
            item["role"]: item
            for item in experiment_conversation.conversation(experiment)
            if item["id"].startswith(f"{run.pk}:{call.pk}")
        }

    ResearchAction.objects.filter(pk=call.pk).update(
        state="running", result={"text": "", "thinking": "Survived is the", "streaming": True}
    )
    assert shown() == {
        "thinking": {
            "id": f"{run.pk}:{call.pk}:thinking",
            "role": "thinking",
            "text": "Survived is the",
            "status": "streaming",
        }
    }
    ResearchAction.objects.filter(pk=call.pk).update(
        result={"text": "Preparing the", "thinking": "Survived is the target.", "streaming": True}
    )
    arriving = shown()
    assert arriving["assistant"]["text"] == "Preparing the"
    assert arriving["assistant"]["status"] == "streaming"
    assert arriving["thinking"]["status"] == "completed"
    call.refresh_from_db()
    research.complete(
        call, {"text": "Preparing the data.", "thinking": "Survived is the target."}, cost=0
    )
    settled = shown()
    assert settled["assistant"] == {
        "id": f"{run.pk}:{call.pk}",
        "role": "assistant",
        "text": "Preparing the data.",
        "status": "completed",
    }
    assert settled["thinking"]["text"] == "Survived is the target."


def test_the_chat_revision_changes_with_what_the_chat_shows_and_only_then():
    from overbae.services import experiment_conversation

    experiment, user, _ = setup_experiment()
    run = experiment_conversation.send(
        experiment, user, text=experiment.objective, request_key="initial"
    )
    lead = run.agents.get(parent__isnull=True)
    record, chat = experiment_conversation.revision(experiment)
    assert experiment_conversation.revision(experiment) == (record, chat)
    call = research.claim(lead, "model", "model", {})
    ResearchAction.objects.filter(pk=call.pk).update(
        state="running", result={"text": "Prep", "streaming": True}
    )
    arriving = experiment_conversation.revision(experiment)
    # A reply that grows changes the chat and leaves the runs as they were.
    assert arriving[0] == record and arriving[1] != chat
    ResearchAction.objects.filter(pk=call.pk).update(
        result={"text": "Preparing the data", "streaming": True}
    )
    longer = experiment_conversation.revision(experiment)
    assert longer[1] != arriving[1]
    ResearchAssignment.objects.filter(pk=run.pk).update(state="cancelled")
    stopped = experiment_conversation.revision(experiment)
    assert stopped[0] != record and stopped[1] != longer[1]


@pytest.mark.covers("tenancy")
def test_the_chat_stream_is_project_scoped():
    experiment, user, _ = setup_experiment()
    outsider = make_user()
    make_project(member=outsider)
    client = APIClient()
    client.force_authenticate(outsider)
    assert client.get(f"/api/research-experiments/{experiment.pk}/events/").status_code == 404
    client.force_authenticate(user)
    opened = client.get(f"/api/research-experiments/{experiment.pk}/events/")
    assert opened.status_code == 200 and opened["Content-Type"] == "text/event-stream"


def test_a_request_reports_what_it_measured_and_leaves_the_unreported_unknown():
    from overbae.services import experiment_conversation, research_metrics

    experiment, user, _ = setup_experiment()
    run = experiment_conversation.send(
        experiment, user, text=experiment.objective, request_key="initial"
    )
    lead = run.agents.get(parent__isnull=True)
    assert research_metrics.request(run)["model_calls"] == 0
    assert research_metrics.request(run)["prompt_tokens"] is None
    usage = {
        "prompt_tokens": 1200,
        "completion_tokens": 300,
        "cached_tokens": 200,
        "response_ms": 2500,
        "cost_estimate": {"estimated_usd": 0.004},
    }
    first = research.claim(lead, "model:0", "model", {})
    research.complete(first, {"text": "Defining the flow"}, usage=usage, cost=None)
    started = research.claim(lead, "define", "experiment", {"operation": "define"})
    research.complete(started, {"run": "a-run", "state": "running"}, cost=0)
    second = research.claim(lead, "model:1", "model", {})
    research.complete(second, {"text": "Waiting"}, usage=usage, cost=None)
    measured = research_metrics.request(run)
    assert measured["model_calls"] == 2 and measured["model_calls_before_run"] == 1
    # Published for alarms once the request reached Run, and only for that window.
    now = timezone.now()
    points = research_metrics.metric_data(
        research_metrics.reached_run(now - timedelta(minutes=1), now), cluster="test"
    )
    assert {point["MetricName"]: point["Value"] for point in points} == {
        "SecondsToRun": measured["seconds_to_run"],
        "ModelCallsBeforeRun": 1,
    }
    assert research_metrics.reached_run(now, now + timedelta(minutes=1)) == []
    assert measured["prompt_tokens"] == 2400 and measured["completion_tokens"] == 600
    assert measured["estimated_model_cost_usd"] == 0.008 and measured["model_seconds"] == 5.0
    assert measured["seconds_to_run"] is not None
    # One call whose usage the provider did not report makes the totals unknown, not smaller.
    third = research.claim(lead, "model:2", "model", {})
    research.complete(third, {"text": "Done"}, usage={}, cost=None)
    unknown = research_metrics.request(run)
    assert unknown["model_calls"] == 3
    assert unknown["prompt_tokens"] is None and unknown["estimated_model_cost_usd"] is None
    assert research_experiments.describe(experiment)["runs"][0]["metrics"] == unknown


def test_a_stop_settles_at_once_and_asking_again_starts_no_second_chain(
    django_capture_on_commit_callbacks,
):
    experiment, user, _ = setup_experiment()
    run = start(experiment, user)
    with (
        patch("overbae.tasks.research.settle_stop.delay") as settling,
        django_capture_on_commit_callbacks(execute=True),
    ):
        research.stop(run)
        research.stop(run)
    assert [call.args for call in settling.call_args_list] == [(str(run.pk),)]
    # Nothing outside the platform to wait for: one settlement ends the run.
    assert research_agent.settle_stop(run.pk) is True
    run.refresh_from_db()
    assert run.state == "cancelled"
    assert set(run.agents.values_list("state", flat=True)) == {"cancelled"}


def test_a_step_stop_cut_short_is_cancelled_and_an_earlier_failure_stays_failed():
    from overbae.services import experiment_conversation

    experiment, user, _ = setup_experiment()
    run = experiment_conversation.send(
        experiment, user, text=experiment.objective, request_key="initial"
    )
    lead = run.agents.get(parent__isnull=True)
    early = research.claim(lead, "early", "workspace", {"operation": "python", "code": "1/0"})
    research.complete(early, {"error": "ZeroDivisionError"}, state="failed", cost=0)
    open_step = research.claim(lead, "open", "workspace", {"operation": "python", "code": "2"})
    research.stop(run)
    research_team.abandon_tools(lead)
    steps = {
        message["id"].rsplit(":", 1)[-1]: (message["status"], message["error"])
        for message in experiment_conversation.conversation(experiment)
        if message["role"] == "activity"
    }
    assert steps[str(early.pk)] == ("failed", "ZeroDivisionError")
    assert steps[str(open_step.pk)] == ("cancelled", None)


def test_a_call_the_platform_would_not_run_is_shown_refused_with_its_reason():
    from overbae.services import experiment_conversation

    experiment, user, _ = setup_experiment()
    run = experiment_conversation.send(
        experiment, user, text=experiment.objective, request_key="initial"
    )
    lead = run.agents.get(parent__isnull=True)
    asked = research.claim(lead, "edit", "experiment", {"operation": "stage", "id": "nope"})
    try:
        research_tools.invoke(asked)
    except InputValidationError as refused:
        research.complete(
            asked, {"type": "InputValidationError", "error": refused.detail}, state="failed", cost=0
        )
    (step,) = [
        message
        for message in experiment_conversation.conversation(experiment)
        if message["role"] == "activity"
    ]
    assert step["status"] == "refused" and "No stage nope exists" in step["error"]


def test_each_tool_call_is_shown_with_what_it_acted_on():
    from overbae.services import experiment_conversation

    experiment, user, _ = setup_experiment()
    run = experiment_conversation.send(
        experiment, user, text=experiment.objective, request_key="initial"
    )
    lead = run.agents.get(parent__isnull=True)
    calls = [
        {"operations": [{"cmd": "cat", "args": [f"hf://datasets/a/b/{name}"]}]}
        for name in ("README.md", "LICENSE")
    ]
    for key, arguments in zip(("first", "second"), calls, strict=True):
        read = research.claim(lead, key, "huggingface__hf_fs", arguments)
        research.complete(read, {"content": [{"type": "text", "text": "Paired"}]}, cost=0)
    first, second = [
        message
        for message in experiment_conversation.conversation(experiment)
        if message["role"] == "activity"
    ]
    assert first["text"] == second["text"] == "huggingface · hf fs"
    assert first["detail"] == "cat hf://datasets/a/b/README.md"
    assert second["detail"] == "cat hf://datasets/a/b/LICENSE"


def test_a_chat_train_stage_is_held_until_it_says_how_the_final_model_is_qualified():
    user = make_user()
    project = make_project(member=user)
    dataset = Dataset.objects.create(project=project, name="Support chats", intent="train")
    land.land_rows(
        dataset,
        [
            {
                "messages": [
                    {"role": "user", "content": f"How do I reset password {i}?"},
                    {"role": "assistant", "content": "Open Settings, then Security."},
                ]
            }
            for i in range(40)
        ],
    )
    dataset.refresh_from_db()
    experiment = research_experiments.create(
        project,
        user,
        name="Support replies",
        objective="Fine-tune a model on these conversations",
        cells=[dataset.active_cell.pk],
        request_key="draft",
    )
    run = start(experiment, user)
    train = {
        "id": "train",
        "kind": "train",
        "inputs": {"data": "split.train", "development": "split.development"},
        "settings": {"model": "Qwen/Qwen2.5-0.5B-Instruct", "task": "Answer support questions"},
    }
    split = {"id": "split", "kind": "split", "inputs": {"data": "data_0"}}
    lead = run.agents.get(parent__isnull=True)

    def define(**arguments):
        action = research.claim(
            lead, str(uuid.uuid4()), "experiment", {"operation": "define", **arguments}
        )
        return research_tools.invoke(action)

    held = define(flow=[split, train], run=True)
    # Written without it, the flow is not started: nothing fails at run time.
    assert held["ready"] is False and "run" not in held
    assert any("settings.qualification" in issue for issue in held["issues"])
    assert not run.campaigns.exists()
    train["settings"]["qualification"] = {"kind": "rouge", "max_new_tokens": 128}
    ready = define(flow=[split, train], run=False)
    assert ready["ready"] is True, ready["issues"]
    foundations = [
        "Qwen/Qwen2.5-0.5B-Instruct",
        "Qwen/Qwen3-0.6B",
        "Qwen/Qwen3.5-0.8B",
        "meta-llama/Llama-3.2-1B-Instruct",
        "Qwen/Qwen3-1.7B",
    ]
    benchmark = {
        "id": "benchmark",
        "kind": "evaluate",
        "inputs": {"data": "split.development", "model": "train.model"},
        "settings": {
            "baseline": "reference-0",
            "generation": {"kind": "rouge", "max_new_tokens": 128},
            "participants": [
                {"key": f"reference-{i}", "name": model, "kind": "foundation", "model": model}
                for i, model in enumerate(foundations)
            ],
        },
    }
    comparison = define(flow=[split, train, benchmark], run=False)
    assert comparison["ready"], comparison["issues"]
    saved_benchmark = next(stage for stage in comparison["stages"] if stage["id"] == "benchmark")
    assert [p["model"] for p in saved_benchmark["settings"]["participants"]] == foundations
    # A model the chat evaluation cannot load is held the same way, before it is trained.
    train["settings"]["model"] = "LiquidAI/LFM2.5-230M"
    held = define(flow=[split, train], run=True)
    assert held["ready"] is False and "run" not in held
    assert any("cannot be qualified on final chat data" in issue for issue in held["issues"])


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


def test_each_requests_answer_stays_in_the_chat_after_a_follow_up():
    from overbae.services import experiment_conversation

    experiment, user, _ = setup_experiment()
    run = experiment_conversation.send(
        experiment, user, text=experiment.objective, request_key="initial"
    )
    lead = run.agents.get(parent__isnull=True)

    def complete(key, summary):
        finished = lead.actions.create(
            request_key=key,
            fingerprint=key.ljust(64, "0"),
            tool="finish",
            state="completed",
            result={"outcome": "completed", "delivery": "outputs", "summary": summary},
            completed_at=timezone.now(),
        )
        run.state, run.result, run.completed_at = "completed", finished.result, timezone.now()
        run.save()

    def answers():
        transcript = experiment_conversation.conversation(experiment)
        return [item["text"] for item in transcript if item["role"] == "assistant"]

    complete("first", "Accuracy 0.80 on 96 held-out applications.")
    assert answers() == ["Accuracy 0.80 on 96 held-out applications."]
    # A run holds one result: the follow-up's answer must not replace the one before it.
    complete("second", "The example application is predicted approved, 0.71.")
    assert answers() == [
        "Accuracy 0.80 on 96 held-out applications.",
        "The example application is predicted approved, 0.71.",
    ]


def test_final_answer_links_to_the_retained_outputs_of_its_flow():
    from overbae.services import experiment_conversation, experiment_engine

    experiment, user, dataset = setup_experiment()
    run = experiment_conversation.send(
        experiment, user, text=experiment.objective, request_key="initial"
    )
    lead = run.agents.get(parent__isnull=True)
    launch = lead.actions.create(
        request_key="launch", fingerprint="1" * 64, tool="experiment", state="completed"
    )
    flow = experiment_engine.start(
        experiment, user, revision=1, request_key="flow", budget={}, controller=launch
    )
    flow.state = "completed"
    flow.result = {
        "outputs": {
            "training_data": {"dataset": str(dataset.pk), "cell": str(dataset.active_cell.pk)}
        }
    }
    flow.completed_at = timezone.now()
    flow.save()
    finished = lead.actions.create(
        request_key="finish",
        fingerprint="2" * 64,
        tool="finish",
        state="completed",
        result={
            "outcome": "completed",
            "delivery": "outputs",
            "summary": "Prepared the training data.",
            "delivered_flow": str(flow.pk),
        },
        completed_at=timezone.now(),
    )
    run.state, run.result, run.completed_at = "completed", finished.result, timezone.now()
    run.save()
    transcript = experiment_conversation.conversation(experiment)
    final = [item for item in transcript if item["text"].startswith("Prepared the training data.")]
    assert len(final) == 1
    assert final[0]["text"] == (
        "Prepared the training data.\n\n**Outputs**\n\n"
        f"- [training data](/datasets/{dataset.pk}?projectId={experiment.project_id}"
        f"&cell={dataset.active_cell.pk})"
    )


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
    if fault == "different_sample":
        with pytest.raises(InputValidationError):
            experiment_settings.compare({"scores": [scores]}, policy)
    elif fault == "incomplete":
        compared = experiment_settings.compare({"scores": [scores]}, policy)
        assert compared["scores"]["outcome"] == "insufficient_evidence"
        assert compared["scores"]["selected"] is None and "model" not in compared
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
    before = research_agent.training_wake_evidence(research_agent.training_evidence(campaign))
    job.status = "running"
    job.save(update_fields=["status"])
    assert (
        research_agent.training_wake_evidence(research_agent.training_evidence(campaign)) == before
    )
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
    assert (
        research_agent.training_wake_evidence(research_agent.training_evidence(campaign)) == before
    )
    check.state = "completed"
    check.save(update_fields=["state"])
    measured = research_agent.training_wake_evidence(research_agent.training_evidence(campaign))
    assert measured != before
    job.status = "failed"
    job.save(update_fields=["status"])
    assert (
        research_agent.training_wake_evidence(research_agent.training_evidence(campaign))
        != measured
    )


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
    revision = save(run, document)
    refused = invoke(run, "run", revision=revision)
    assert refused["started"] is False and "Configure" in refused["issues"][0]
    assert not DataPartitionPlan.objects.exists()
    saved = invoke(run, "remove", stages=["old_split"])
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
    # A stage that is not there is already removed: nothing is refused and nothing changes.
    again = invoke(run, "remove", stages=["missing"])
    assert experiment.revisions.get(number=again["revision"]).document["nodes"] == latest["nodes"]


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
    revision = save(run, document)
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
    revision = save(run, document)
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
    status = client.get(f"/api/research-assignments/{child.pk}/")
    assert status.status_code == 200
    assert status.data["record"]["flow"]["id"] == str(child.pk)
    assert {node["node"] for node in status.data["record"]["flow"]["nodes"]} == {"data_0", "split"}
    client.force_authenticate(make_user())
    assert client.get(f"/api/research-assignments/{child.pk}/").status_code == 404
    client.force_authenticate(user)
    run.state = "unmet"
    run.save(update_fields=["state"])
    assert client.get(path).data["state"] == "unmet"


@pytest.mark.parametrize(
    "descendants,provenance",
    [(True, True), (False, True), (True, False), (True, "development_unknown")],
)
def test_chat_can_read_duplicate_sources_and_partitions_despite_unknown_provenance(
    descendants, provenance
):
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
    land.land_rows(duplicate, [case(i) for i in range(40)])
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
    )
    if provenance == "development_unknown":
        source = partition.members.select_related("cell").get(role="development").cell
    else:
        source = dataset.active_cell
    if provenance is not True:
        source.review = {"run": str(uuid.uuid4())}
        source.save(update_fields=["review"])
    if not descendants:
        for grant in run.execution_mandate["sources"]:
            grant["descendants"] = False
        run.save(update_fields=["execution_mandate"])
    inputs = research_agent.packet(run.agents.get(parent__isnull=True))["inputs"]
    assert any(
        item["cell"] == str(duplicate.active_cell.pk) and item["access"] == "readable"
        for item in inputs
    )
    for cell in [
        duplicate.active_cell,
        source,
        *[member.cell for member in partition.members.select_related("cell")],
    ]:
        assert research_tools.source_cell(run, cell.pk).pk == cell.pk
    available = research_tools.input_partitions(run)
    assert [item["partition"] for item in available] == [str(partition.pk)]
    assert {member["role"] for member in available[0]["members"]} == {
        "train",
        "development",
        "final",
    }
    assert all(member["access"] == "readable" for member in available[0]["members"])
    assert not any(
        item["id"].endswith(":reserved")
        for item in experiment_conversation.conversation(experiment)
    )


def test_experiment_history_renames_and_hides_deleted_experiments():
    experiment, user, _ = setup_experiment()
    client = APIClient()
    client.force_authenticate(user)
    path = f"/api/research-experiments/{experiment.pk}/"
    listing = "/api/research-experiments/"
    project = {"project": str(experiment.project_id)}

    row = client.get(listing, project).data["results"][0]
    assert row["last_run_at"] is None
    run = start(experiment, user)
    renamed = client.patch(path, {"name": "Renamed experiment"}, format="json")
    assert renamed.status_code == 200
    assert renamed.data["name"] == "Renamed experiment"
    assert parse_datetime(renamed.json()["last_run_at"]) == run.created_at
    assert client.get(path).data["name"] == "Renamed experiment"

    assert client.delete(path).status_code == 204
    assert client.get(listing, project).data["results"] == []
    assert client.get(path).status_code == 404
    experiment.refresh_from_db()
    assert experiment.deleted_at is not None
    assert ResearchAssignment.objects.get(pk=run.pk).state == "stopping"


def test_nested_partition_creation_keeps_original_and_all_members_readable():
    experiment, user, dataset = setup_experiment()
    recipe = {"seed": 12, "fractions": {"train": 0.6, "development": 0.2, "final": 0.2}}
    original = partition_plans.request_plan(
        dataset.project,
        name="Original",
        request_key="original",
        source_cell=dataset.active_cell,
        recipe=recipe,
    )
    partition_plans.build(original.pk)
    run = start(experiment, user)
    old_training = original.members.select_related("cell").get(role="train").cell
    later = partition_plans.request_plan(
        dataset.project,
        name="Further split",
        request_key="later",
        source_cell=old_training,
        recipe=recipe,
    )
    partition_plans.build(later.pk)
    packet = research_evidence.visible(run, {"inputs": research_tools.approved_inputs(run)})
    assert all(item["access"] == "readable" for item in packet["inputs"])
    assert not any(item.get("unavailable_partitions") for item in packet["inputs"])
    for cell in [old_training, *[member.cell for member in later.members.select_related("cell")]]:
        assert research_tools.source_cell(run, cell.pk).pk == cell.pk


@pytest.mark.parametrize(
    "arguments",
    [
        {"operation": "contracts", "kind": "train"},
        {"operation": "read", "reference": "contracts:train"},
    ],
)
def test_contract_answers_remain_readable_after_the_authoring_source_is_sealed(arguments):
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    lead = run.agents.get(parent__isnull=True)
    action = research.claim(lead, "training-contract", "explore_context", arguments)
    research_notes.retain_sources(action, "authoring_sources", {str(dataset.active_cell.pk)})
    contract = research_tools.invoke(action)
    research.complete(action, contract, cost=0)
    plan = partition_plans.request_plan(
        run.project,
        name="Reserved final",
        request_key="reserve-final",
        source_cell=dataset.active_cell,
        recipe={"seed": 12, "fractions": {"train": 0.6, "development": 0.2, "final": 0.2}},
    )
    partition_plans.build(plan.pk)
    action.refresh_from_db()
    assert research_evidence.action_result(run, action) == contract
    assert research_agent.tool_observation(action)["data"] == contract
    # A corrupted retained response must not turn a schema lookup into a row disclosure.
    ResearchAction.objects.filter(pk=action.pk).update(result={"rows": ["held-out secret"]})
    action.refresh_from_db()
    assert research_evidence.action_result(run, action) == contract
    final = plan.members.get(role="final")
    assert research_tools.source_cell(run, final.cell_id).pk == final.cell_id
    inspection = research.claim(
        lead, "source-diagnostics", "inspect_source", {"cell": str(dataset.active_cell.pk)}
    )
    research_notes.retain_sources(inspection, "authoring_sources", {str(dataset.active_cell.pk)})
    research.complete(inspection, research_tools.invoke(inspection), cost=0)
    inspection.refresh_from_db()
    projected = research_evidence.action_result(run, inspection)
    assert projected["access"] == "readable"
    assert projected["rows"]


def test_reading_workbench_schema_does_not_hide_saved_training_configuration():
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    lead = run.agents.get(parent__isnull=True)
    DatasetPipeline.objects.create(
        project=experiment.project,
        authoring_dataset_id=dataset.pk,
        name="Typed source lineage",
        request_key="typed-source-lineage",
        fingerprint="schema",
        steps=[{"output_schema": {"source_cell": "string"}}],
    )
    contract = research.claim(
        lead,
        "workbench-schema",
        "platform",
        {"name": "inspect_dataset_workbench", "arguments": {"dataset": str(dataset.pk)}},
    )
    research.complete(contract, research_tools.invoke(contract), cost=0)
    settings = {
        "model": "LiquidAI/LFM2.5-230M",
        "task": "Return the intent label",
        "max_seconds": 1800,
        "budget": {"max_seconds": 1800, "max_trials": 1},
        "hyperparameters": {"learning_rate": 0.0002, "max_steps": 900},
    }
    action = research.claim(
        lead,
        "configure-training",
        "experiment",
        {"operation": "stage", "id": "train", "kind": "train", "settings": settings},
    )
    result = research_tools.invoke(action)
    research.complete(action, result, cost=0)
    inspect = research.claim(lead, "read-training", "experiment", {"operation": "inspect"})
    for response in (result, research_tools.invoke(inspect)):
        stage = next(item for item in response["stages"] if item["id"] == "train")
        assert stage["settings"]["task"] == settings["task"]
        assert stage["settings"]["budget"]["max_seconds"] == 1800
        assert stage["settings"]["hyperparameters"] == settings["hyperparameters"]
    assert not run.campaigns.exists()

    receipt = ResearchEvent.objects.get(
        assignment=run, kind="authoring_sources", payload__action=str(action.pk)
    )
    receipt.payload["source_cells"] = [str(dataset.active_cell.pk), "string"]
    receipt.save(update_fields=["payload"])
    recovered = research_evidence.action_result(run, action)
    stage = next(item for item in recovered["stages"] if item["id"] == "train")
    assert stage["settings"]["task"] == settings["task"]

    foreign = Dataset.objects.create(project=make_project(), name="Unrelated", intent="train")
    land.land_rows(foreign, [case(0)])
    foreign.refresh_from_db()
    receipt.payload["source_cells"] = [str(foreign.active_cell.pk), "string"]
    receipt.save(update_fields=["payload"])
    hidden = research_evidence.action_result(run, action)
    stage = next(item for item in hidden["stages"] if item["id"] == "train")
    assert "task" not in stage["settings"]


def test_partition_creation_does_not_invalidate_an_admitted_model_source_scope():
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    lead = run.agents.get(parent__isnull=True)
    with research_tools.source_read_scope(run):
        lead.messages = research_agent.messages(lead)
        previous_scope = research_agent.model_source_scope(run)
    plan = partition_plans.request_plan(
        run.project,
        name="New holdout",
        request_key="new-holdout",
        source_cell=dataset.active_cell,
        recipe={"seed": 12, "fractions": {"train": 0.6, "development": 0.2, "final": 0.2}},
    )
    partition_plans.build(plan.pk)
    history = research_agent.messages(lead)
    assert history == lead.messages
    assert research_agent.model_source_scope(run) == previous_scope
    leased = research_agent.lease(lead.pk)
    assert (
        research_agent.admit_model(
            leased, leased.lease, "unchanged-access", {}, 0, source_scope=previous_scope
        )
        is not None
    )
    assert research_tools.source_cell(run, dataset.active_cell.pk).pk == dataset.active_cell.pk
    final = plan.members.get(role="final")
    assert research_tools.source_cell(run, final.cell_id).pk == final.cell_id


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("training", {"operation": "create", "arguments": {}}),
        (
            "platform",
            {"name": "create_data_partition", "arguments": {"name": "Split"}},
        ),
        ("benchmark", {"operation": "run", "cell": str(uuid.uuid4())}),
        ("serving", {"operation": "deploy", "campaign": str(uuid.uuid4())}),
    ],
)
def test_a_lead_starting_work_outside_its_flow_is_sent_to_a_stage(tool, arguments):
    experiment, user, _ = setup_experiment()
    lead = start(experiment, user).agents.get(parent__isnull=True)
    action = research.claim(lead, str(uuid.uuid4()), tool, arguments)
    answer = research_tools.invoke(action)
    assert answer["executed"] is False and "experiment(operation=define)" in answer["reason"]
    assert not TrainingCampaign.objects.exists()
    assert not DataPartitionPlan.objects.exists()


def test_a_lead_reads_directly_before_its_flow_is_defined():
    experiment, user, dataset = setup_experiment()
    lead = start(experiment, user).agents.get(parent__isnull=True)
    action = research.claim(
        lead, str(uuid.uuid4()), "inspect_source", {"cell": str(dataset.active_cell.pk)}
    )
    assert research_tools.invoke(action)["rows"]


MALFORMED_DOCUMENTS = [
    [],
    "abc",
    {"nodes": [{"id": "a"}]},
    {"nodes": [1]},
    {"nodes": [], "edges": [{}]},
    {"nodes": [], "outputs": []},
    {"nodes": [{"id": "a", "kind": "program", "title": "a", "config": []}]},
]


@pytest.mark.covers("http-api")
@pytest.mark.parametrize("document", MALFORMED_DOCUMENTS)
def test_a_document_without_the_shape_of_a_flow_is_refused_as_input(document):
    experiment, _, _ = setup_experiment()
    with pytest.raises(InputValidationError):
        research_experiments.validate_document(experiment.project, document)


@pytest.mark.covers("http-api")
@pytest.mark.parametrize("value", ["a\x00b", float("inf")])
def test_a_document_holding_a_value_the_store_cannot_keep_is_refused(value):
    experiment, _, _ = setup_experiment()
    document = deepcopy(experiment.revisions.get(number=1).document)
    document["nodes"][0]["notes"] = "kept"
    document["nodes"].append(
        {
            "id": "p",
            "kind": "program",
            "title": "Program",
            "position": {"x": 0, "y": 0},
            "config": {"value": value},
        }
    )
    with pytest.raises(InputValidationError):
        research_experiments.revise(
            experiment, expected_version=1, document=document, request_key="unstorable"
        )
    assert experiment.revisions.count() == 1


@pytest.mark.covers("http-api")
def test_a_non_finite_run_parameter_is_refused_as_input():
    experiment, user, _ = setup_experiment()
    with pytest.raises(InputValidationError):
        experiment_engine.start(
            experiment,
            user,
            revision=1,
            request_key="inf",
            budget={"max_seconds": 600},
            parameters={"x": float("inf")},
        )


@pytest.mark.covers("http-api")
def test_a_queued_message_is_removed_by_the_identifier_the_experiment_lists_for_it():
    from overbae.services import experiment_conversation

    experiment, user, _ = setup_experiment()
    run = experiment_conversation.send(
        experiment, user, text=experiment.objective, request_key="initial"
    )
    experiment_conversation.send(experiment, user, text="queued", request_key="queued")
    queued = run.user_messages.get(state="pending")

    experiment_conversation.control(
        experiment,
        message=experiment_conversation.message_record(queued)["id"],
        command="remove",
        revision=queued.revision,
        request_key="remove",
    )

    queued.refresh_from_db()
    assert queued.state == "removed"
