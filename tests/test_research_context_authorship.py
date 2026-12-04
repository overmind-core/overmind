from copy import deepcopy
from uuid import uuid4

import pytest
from django.core.files.base import ContentFile
from factories import make_matrix_row
from test_experiment_engine import flow
from test_experiment_packages import package_flow
from test_research_experiments import setup_experiment, start
from test_transform_spec import PASSENGERS, SPEC
from test_transform_spec import source as decision_source

from overbae.core.errors import InputValidationError
from overbae.models import (
    Dataset,
    DatasetPipeline,
    DatasetPipelinePackage,
    DatasetPipelineRun,
    EvalSet,
    ExperimentAsset,
    ResearchAssignment,
)
from overbae.services import (
    context_graph,
    context_query,
    execution_mandates,
    experiment_assets,
    experiment_checkpoints,
    experiment_dispatch,
    experiment_engine,
    experiment_research,
    experiment_source,
    research,
    research_agent,
    research_evidence,
    research_experiments,
    research_orchestration,
    research_tools,
)
from overbae.services.datasets import (
    land,
    partition_plans,
    paths,
    pipeline_packages,
    pipeline_runner,
    store,
    workbench,
)
from overbae.services.research_contract import Explore
from sandbox import packages
from tests.fakes.llm import tool_call

pytestmark = [pytest.mark.django_db, pytest.mark.covers("privacy")]
PRIVATE = "case 0"


@pytest.fixture(autouse=True)
def checkpoint_schema():
    with experiment_checkpoints.store() as store:
        store.setup()


def native(lead, tool, arguments):
    action = research.claim(lead, str(uuid4()), tool, arguments)
    result = research_tools.invoke(action)
    research.complete(action, result, cost=0)
    return action


def author(fake_llm, tool, arguments, *, context=None):
    experiment, user, dataset = context or setup_experiment()
    work = start(experiment, user)
    lead = work.agents.get(parent__isnull=True)
    replies = iter(
        [
            tool_call("inspect_source", {"cell": str(dataset.active_cell.pk), "limit": 1}),
            tool_call(tool, arguments),
            tool_call("ask_user", {"questions": [{"id": "next", "question": "Continue?"}]}),
        ]
    )

    def reply(request):
        response = next(replies)
        if response["function"]["name"] == tool:
            assert PRIVATE in request.text
        return {"content": None, "tool_calls": [response]}

    fake_llm.on(lambda request: bool(request.body.get("tools")), reply)
    research_orchestration.advance(lead.pk)
    action = lead.actions.get(tool=tool)
    assert action.state == "completed", action.result
    assert PRIVATE in context_graph.canonical(action.result)
    return experiment, user, dataset, work, lead, action


def seal(dataset, *, holdouts=None):
    plan = partition_plans.request_plan(
        dataset.project,
        name="Retained split",
        request_key="seal-source",
        source_cell=dataset.active_cell,
        recipe={
            "seed": 42,
            "fractions": {"train": 0.7, "development": 0.15, "final": 0.15},
            "holdouts": holdouts or [],
        },
    )
    partition_plans.build(plan.pk)
    return plan


def read(work, reference, **kwargs):
    return context_query.execute(
        work.project,
        Explore(operation="read", reference=reference, length=6000, **kwargs),
        assignment=work,
    )


def capture(work, reference):
    context_graph.refresh(work.project)
    return context_graph.capture(
        work.project, roots=[reference], purpose="training", request_key=str(uuid4()), depth=0
    )


@pytest.mark.parametrize(
    ("kind", "path"),
    [
        pytest.param("candidate", "/definition/system_prompt", id="candidate-prompt"),
        pytest.param("candidate", "/definition/output_schema", id="candidate-schema"),
        pytest.param("component", "/definition/outputs", id="component-ports"),
        pytest.param("suite", "/definition/output_schema", id="suite-schema"),
    ],
)
def test_native_asset_retains_authorship_in_pages_labels_snapshots_and_direct_reads(
    fake_llm, kind, path
):
    experiment, user, dataset = setup_experiment()
    schema = {"type": "string", "enum": [PRIVATE], "examples": [PRIVATE]}
    port = PRIVATE.replace(" ", "_")
    if kind == "candidate":
        definition = {
            "kind": "catalogue",
            "model": "gpt-5-mini",
            "system_prompt": PRIVATE,
            "reasoning_effort": PRIVATE,
            "checkpoint": {"note": PRIVATE},
            "input_schema": schema,
            "output_schema": schema,
        }
    elif kind == "component":
        definition = {
            "runtime": packages.runtime_id(),
            "files": {f"{PRIVATE}.py": f"print({PRIVATE!r})\n"},
            "entrypoint": f"{PRIVATE}.py",
            "inputs": {port: {"type": "artifact", "schema": schema}},
            "outputs": {port: {"type": "artifact", "schema": schema}},
            "parameters": {
                "type": "object",
                "properties": {port: {"type": "string", "default": PRIVATE}},
                "additionalProperties": False,
            },
        }
    else:
        metric = make_matrix_row(
            experiment.project, type="deterministic", source="def evaluate(span):\n    return 1.0\n"
        )
        suite = EvalSet.objects.create(project=experiment.project, name="Public checks")
        suite.rows.add(metric)
        definition = {
            "eval_set": str(suite.pk),
            "input_schema": schema,
            "output_schema": schema,
            "judge_model": PRIVATE,
        }
    experiment, user, dataset, work, lead, authored = author(
        fake_llm,
        "asset",
        {"operation": "publish", "kind": kind, "name": PRIVATE, "definition": definition},
        context=(experiment, user, dataset),
    )
    asset = ExperimentAsset.objects.get(pk=authored.result["id"])
    reference = f"experiment_asset:{asset.pk}"
    stored = deepcopy(asset.definition)
    page = native(
        lead,
        "explore_context",
        {"operation": "read", "reference": reference, "path": path},
    )
    snapshot = capture(work, reference)
    assert PRIVATE in context_graph.canonical(page.result)
    inherited = experiment_assets.publish(
        experiment.project,
        user,
        kind=kind,
        name="Edited asset",
        specification=definition,
        request_key="inherited",
        parent=asset.pk,
    )
    inherited_reference = f"experiment_asset:{inherited.pk}"
    inherited_snapshot = capture(work, inherited_reference)
    public = experiment_assets.publish(
        experiment.project,
        user,
        kind="candidate",
        name="Public baseline",
        specification={
            "kind": "catalogue",
            "model": "gpt-5-mini",
            "system_prompt": "Answer briefly",
        },
        request_key="public",
    )
    observer = research.create(
        experiment.project,
        user=user,
        request_key="metadata-reader",
        objective="Inspect project metadata",
        task={"deliverable": "Inspect the asset metadata"},
        context_roots=[],
        budget={},
        execution_mandate=execution_mandates.admission(authority="observe"),
    )
    observer_lead = observer.agents.get(parent__isnull=True)
    for packet in (
        native(observer_lead, "asset", {"operation": "inspect", "asset": str(asset.pk)}).result,
        read(observer, reference),
        read(observer, inherited_reference),
        research_evidence.action_result(observer, authored),
        research_evidence.context_snapshot(snapshot, assignment=observer),
    ):
        assert PRIVATE not in context_graph.canonical(packet)
        assert port not in context_graph.canonical(packet)
    admitted = research.create(
        experiment.project,
        user=user,
        request_key="exact-asset",
        objective="Inspect the admitted asset",
        task={"deliverable": "Inspect the asset"},
        context_roots=[reference],
        budget={},
        execution_mandate=execution_mandates.admission(
            sources=[
                {
                    "kind": "asset",
                    "id": str(asset.pk),
                    "fingerprint": asset.fingerprint,
                }
            ]
        ),
    )
    reader = admitted.agents.get(parent__isnull=True)
    with pytest.raises(InputValidationError):
        research_tools.source_cell(admitted, dataset.active_cell.pk)
    inspection = native(reader, "asset", {"operation": "inspect", "asset": str(asset.pk)})
    assert inspection.result["definition"] == stored
    assert research_evidence.action_result(admitted, authored)["definition"] == stored
    assert PRIVATE in context_graph.canonical(read(admitted, reference))
    assert PRIVATE in context_graph.canonical(
        research_evidence.context_snapshot(snapshot, assignment=admitted)
    )
    seal(dataset)
    for packet in (
        read(admitted, reference),
        native(reader, "asset", {"operation": "inspect", "asset": str(asset.pk)}).result,
        research_evidence.action_result(admitted, inspection),
        read(work, reference),
        read(work, inherited_reference),
        research_evidence.action_result(work, page),
        research_evidence.action_result(work, authored),
        research_evidence.context_snapshot(snapshot),
        research_evidence.context_snapshot(snapshot, assignment=admitted),
        research_evidence.context_snapshot(inherited_snapshot),
        native(lead, "asset", {"operation": "inspect", "asset": str(asset.pk)}).result,
        native(lead, "asset", {"operation": "inspect", "asset": str(inherited.pk)}).result,
        native(lead, "asset", {"operation": "list"}).result,
        context_query.execute(
            work.project, Explore(operation="search", kind="experiment_asset"), assignment=work
        ),
    ):
        assert PRIVATE not in context_graph.canonical(packet)
        assert port not in context_graph.canonical(packet)
    visible = native(lead, "asset", {"operation": "inspect", "asset": str(public.pk)}).result
    assert visible["name"] == "Public baseline"
    assert visible["definition"]["system_prompt"] == "Answer briefly"
    metadata = native(lead, "asset", {"operation": "inspect", "asset": str(asset.pk)}).result
    assert metadata["id"] == str(asset.pk)
    assert metadata["kind"] == kind
    if kind == "candidate":
        assert metadata["definition"]["kind"] == "catalogue"
        assert metadata["definition"]["model"] == stored["model"]
        assert "gpt-5-mini" in context_graph.canonical(read(work, reference))
    inherited_view = native(
        lead, "asset", {"operation": "inspect", "asset": str(inherited.pk)}
    ).result
    assert inherited_view["name"] == "Edited asset"
    asset.refresh_from_db()
    assert asset.definition == stored
    assert PRIVATE in context_graph.canonical(snapshot.manifest)


def test_revision_copies_keep_original_sources_after_an_independent_user_edit(fake_llm):
    experiment, _, dataset, work, lead, authored = author(
        fake_llm,
        "experiment",
        {
            "operation": "stage",
            "id": "program",
            "kind": "program",
            "note": PRIVATE,
            "settings": {
                "files": {"train.py": f"print({PRIVATE!r})\n"},
                "manifest": {
                    "entrypoint": "train.py",
                    "runtime": {"release": "fixture"},
                    "objective": "sft",
                    "controls": ["stop"],
                },
            },
        },
    )
    original = experiment.revisions.get(number=authored.result["revision"])
    reference = f"experiment_revision:{original.pk}"
    page = native(
        lead,
        "explore_context",
        {
            "operation": "read",
            "reference": reference,
            "path": "/document/nodes/1/config/files/train.py",
        },
    )
    source = native(
        lead,
        "experiment",
        {"operation": "source", "id": "program", "revision": original.number, "file": "train.py"},
    )
    snapshot = capture(work, reference)
    document = deepcopy(original.document)
    document["nodes"][0]["position"]["x"] += 40
    copied = research_experiments.revise(
        experiment,
        expected_version=original.number,
        document=document,
        note="Layout only",
        request_key="move-node",
    )
    seal(dataset)
    for packet in (
        read(work, reference),
        read(work, f"experiment_revision:{copied.pk}"),
        research_evidence.action_result(work, page),
        research_evidence.action_result(work, source),
        research_evidence.action_result(work, authored),
        research_evidence.context_snapshot(snapshot),
        native(lead, "experiment", {"operation": "inspect"}).result,
        native(lead, "experiment", {"operation": "stage", "id": "program"}).result,
        research_agent.state(lead),
    ):
        assert PRIVATE not in context_graph.canonical(packet)
    assert "Layout only" in context_graph.canonical(read(work, f"experiment_revision:{copied.pk}"))
    with pytest.raises(InputValidationError):
        native(
            lead,
            "experiment",
            {
                "operation": "source",
                "id": "program",
                "revision": original.number,
                "file": "train.py",
            },
        )
    assert PRIVATE in original.document["nodes"][1]["config"]["files"]["train.py"]
    assert PRIVATE in context_graph.canonical(snapshot.manifest)


def test_partition_recipe_hides_literal_holdout_values_but_keeps_replay_metadata():
    experiment, user, dataset = setup_experiment()
    work = start(experiment, user)
    plan = seal(dataset, holdouts=[{"field": "input", "values": [PRIVATE], "role": "final"}])
    reference = f"partition:{plan.pk}"
    saved = deepcopy(plan.recipe)
    snapshot = capture(work, reference)
    for packet in (
        read(work, reference),
        research_evidence.context_snapshot(snapshot),
        research_tools.input_partitions(work),
    ):
        assert PRIVATE not in context_graph.canonical(packet)
        assert "42" in context_graph.canonical(packet)
    assert (
        partition_plans.request_plan(
            dataset.project,
            name=plan.name,
            request_key=plan.request_key,
            source_cell=dataset.active_cell,
            recipe=saved,
        ).pk
        == plan.pk
    )
    plan.refresh_from_db()
    assert plan.recipe == saved


def test_controller_parameters_remain_bound_to_the_original_run_after_sealing(fake_llm):
    experiment, user = flow()
    dataset = Dataset.objects.get(project=experiment.project)
    document = deepcopy(experiment.revisions.get(number=2).document)
    document["parameters"]["example"] = {"type": "string", "default": "public"}
    version = research_experiments.revise(
        experiment, expected_version=2, document=document, request_key="parameter"
    )
    experiment.refresh_from_db()
    work = start(experiment, user)
    lead = work.agents.get(parent__isnull=True)
    replies = iter(
        [
            tool_call("inspect_source", {"cell": str(dataset.active_cell.pk), "limit": 1}),
            tool_call(
                "experiment",
                {
                    "operation": "run",
                    "revision": version.number,
                    "parameters": {"example": PRIVATE},
                },
            ),
            tool_call("ask_user", {"questions": [{"id": "next", "question": "Continue?"}]}),
        ]
    )
    fake_llm.on(
        lambda request: bool(request.body.get("tools")),
        lambda request: {"content": None, "tool_calls": [next(replies)]},
    )
    research_orchestration.advance(lead.pk)
    controller = lead.actions.get(tool="experiment")
    assert "run" in controller.result, controller.result
    run = ResearchAssignment.objects.get(pk=controller.result["run"])
    reference = f"flow_execution:{run.execution.pk}"
    page = native(
        lead,
        "explore_context",
        {"operation": "read", "reference": reference, "path": "/parameters/example"},
    )
    snapshot = capture(work, reference)
    receipt = experiment_dispatch.receipt_record(run)
    assert PRIVATE in context_graph.canonical(page.result)
    assert PRIVATE in context_graph.canonical(receipt)
    seal(dataset)
    for packet in (
        read(work, reference),
        read(work, f"research_assignment:{run.pk}"),
        research_evidence.action_result(work, page),
        research_evidence.context_snapshot(snapshot),
        research_evidence.project_report(work, receipt),
    ):
        assert PRIVATE not in context_graph.canonical(packet)
    run.refresh_from_db()
    assert run.execution.parameters["example"] == PRIVATE
    assert run.specification["task"]["parameters"]["example"] == PRIVATE
    assert run.specification["task"]["admission_request"]


def test_readiness_preserves_the_issue_without_echoing_the_sealed_authored_title(fake_llm):
    _, _, dataset, work, lead, authored = author(
        fake_llm,
        "experiment",
        {
            "operation": "stage",
            "id": "evaluation",
            "kind": "evaluate",
            "title": PRIVATE,
        },
    )
    assert PRIVATE in context_graph.canonical(authored.result["issues"])
    seal(dataset)
    for packet in (
        native(lead, "experiment", {"operation": "inspect"}).result,
        native(lead, "experiment", {"operation": "run"}).result,
        research_evidence.action_result(work, authored),
    ):
        assert packet["issues"]
        assert packet["ready"] is False
        assert PRIVATE not in context_graph.canonical(packet)


@pytest.mark.parametrize("content", ["program_manifest", "script_settings", "operation_arguments"])
def test_native_saved_document_content_follows_authorship_after_sealing(fake_llm, content):
    if content == "program_manifest":
        stage = {
            "kind": "program",
            "settings": {
                "files": {"train.py": "print('public program')\n"},
                "manifest": {
                    "entrypoint": "train.py",
                    "runtime": {"release": "fixture"},
                    "objective": "sft",
                    "controls": ["stop"],
                    "parameters": {"example": PRIVATE},
                },
            },
        }
        path = "/document/nodes/1/config/manifest/parameters"
    elif content == "script_settings":
        stage = {
            "kind": "transform",
            "inputs": {"data": "data_0"},
            "settings": {
                "operation": "workspace.python",
                "code": "print('public script')",
                "example": {"value": PRIVATE},
            },
        }
        path = "/document/nodes/1/config/example"
    else:
        stage = {
            "kind": "split",
            "inputs": {"data": "data_0"},
            "settings": {"name": PRIVATE},
        }
        path = "/document/nodes/1/operation/arguments/arguments/name"
    stage |= {"id": "authored_stage", "title": "Retained stage"}
    context = None
    if content == "program_manifest":
        context = setup_experiment()
        experiment, _, _ = context
        document = deepcopy(experiment.revisions.get(number=1).document)
        public_settings = deepcopy(stage["settings"])
        public_settings["manifest"]["parameters"] = {}
        document["nodes"].append(
            {
                "id": stage["id"],
                "kind": stage["kind"],
                "title": stage["title"],
                "position": {"x": 400, "y": 0},
                "config": public_settings,
            }
        )
        research_experiments.revise(
            experiment,
            expected_version=1,
            document=document,
            request_key="public-program-before-observation",
        )
        experiment.refresh_from_db()
        stage["settings"] = {"manifest": {"parameters": {"example": PRIVATE}}}
    experiment, user, dataset, work, lead, authored = author(
        fake_llm,
        "experiment",
        {
            "operation": "define",
            "flow": [
                stage,
                {
                    "id": "public_model",
                    "kind": "evaluate",
                    "title": "Public model identity",
                    "settings": {"model": "gpt-5-mini"},
                },
            ],
        },
        context=context,
    )
    original = experiment.revisions.get(number=authored.result["revision"])
    retained = deepcopy(original.document)
    assert PRIVATE not in context_graph.canonical(retained["nodes"][1]["config"].get("files", {}))
    reference = f"experiment_revision:{original.pk}"
    page = native(
        lead, "explore_context", {"operation": "read", "reference": reference, "path": path}
    )
    cached = native(lead, "experiment", {"operation": "inspect"})
    cached_sources = []
    if content == "program_manifest":
        for selection in ({}, {"file": "train.py"}):
            source = native(
                lead,
                "experiment",
                {"operation": "source", "id": stage["id"], **selection},
            )
            assert source.result["manifest"]["parameters"]["example"] == PRIVATE
            cached_sources.append(source)
        assert PRIVATE not in cached_sources[-1].result["file"]["content"]
    snapshot = capture(work, reference)
    assert PRIVATE in context_graph.canonical(page.result)
    assert PRIVATE in context_graph.canonical(cached.result)
    document = deepcopy(retained)
    document["nodes"][0]["position"]["x"] += 40
    copied = research_experiments.revise(
        experiment,
        expected_version=original.number,
        document=document,
        note="Layout only",
        request_key="retained-content-layout",
    )
    independent = research_experiments.create(
        experiment.project,
        user,
        name="Independent public definition",
        objective="Inspect an independent user definition",
        cells=[],
        request_key="independent-document-content",
    )
    public_revision = research_experiments.revise(
        independent,
        expected_version=1,
        document=retained,
        request_key="independent-user-definition",
    )
    seal(dataset)
    inspection = native(lead, "experiment", {"operation": "inspect"}).result
    for packet in (
        read(work, reference),
        read(work, f"experiment_revision:{copied.pk}"),
        research_evidence.action_result(work, page),
        research_evidence.action_result(work, cached),
        research_evidence.action_result(work, authored),
        research_evidence.context_snapshot(snapshot, assignment=work),
        inspection,
        native(lead, "experiment", {"operation": "stage", "id": "authored_stage"}).result,
        research_agent.state(lead),
    ):
        assert PRIVATE not in context_graph.canonical(packet)
    for source in cached_sources:
        assert PRIVATE not in context_graph.canonical(research_agent.tool_observation(source))
        assert PRIVATE not in context_graph.canonical(research_evidence.action_result(work, source))
        with pytest.raises(InputValidationError):
            native(lead, "experiment", source.arguments)
    stages = {item["id"]: item for item in inspection["stages"]}
    assert stages["public_model"]["settings"]["model"] == "gpt-5-mini"
    assert stages["authored_stage"]["kind"] == stage["kind"]
    if stage.get("inputs"):
        assert stages["authored_stage"]["inputs"] == {"data": "data_0.data"}
    assert PRIVATE in context_graph.canonical(
        read(work, f"experiment_revision:{public_revision.pk}")
    )
    original.refresh_from_db()
    copied.refresh_from_db()
    assert original.document == retained
    assert copied.document == document
    assert PRIVATE in context_graph.canonical(snapshot.manifest)


def test_adaptive_child_copies_keep_authorship_across_graph_pages_and_model_observations(fake_llm):
    experiment, user, dataset = setup_experiment()
    experiment, user, dataset, work, lead, authored = author(
        fake_llm,
        "experiment",
        {
            "operation": "define",
            "flow": [
                {
                    "id": "recipe",
                    "kind": "program",
                    "settings": {
                        "files": {"train.py": f"print({PRIVATE!r})\n"},
                        "manifest": {
                            "entrypoint": "train.py",
                            "runtime": {"release": "fixture"},
                            "objective": PRIVATE,
                            "controls": ["stop"],
                        },
                    },
                },
                {
                    "id": "investigation",
                    "kind": "research",
                    "inputs": {"data": "data_0", "program": "recipe"},
                    "settings": {
                        "objective": f"Investigate {PRIVATE}",
                        "acceptance": {"requirements": [f"Explain {PRIVATE}"]},
                        "outputs": ["data"],
                    },
                },
            ],
        },
        context=(experiment, user, dataset),
    )
    launch = native(
        lead, "experiment", {"operation": "run", "revision": authored.result["revision"]}
    )
    assert "run" in launch.result, launch.result
    run = ResearchAssignment.objects.get(pk=launch.result["run"])
    experiment_engine.advance(run.pk)
    receipt = run.execution.nodes.get(node="investigation")
    child = experiment_research.assignment_for(receipt)
    assert child is not None
    assert child.agents.filter(role="evaluation").exists()
    assert experiment_dispatch.owned(work).filter(pk=run.pk).exists()
    experiment_engine.advance(run.pk)
    assert experiment_research.assignment_for(receipt).pk == child.pk
    reference = f"research_assignment:{child.pk}"
    child_lead = child.agents.get(parent__isnull=True)
    agent_reference = f"research_agent:{child_lead.pk}"
    stored = deepcopy(child.specification)
    paths = (
        "/specification/objective",
        "/specification/acceptance",
        "/specification/task/inputs/program/files",
        "/specification/task/inputs/program/manifest",
    )
    cached = [
        native(lead, "explore_context", {"operation": "read", "reference": reference, "path": path})
        for path in paths
    ]
    cached.append(
        native(
            lead,
            "explore_context",
            {"operation": "read", "reference": agent_reference, "path": "/task"},
        )
    )
    for page in cached:
        assert PRIVATE in context_graph.canonical(page.result)
        assert PRIVATE in context_graph.canonical(research_agent.tool_observation(page))
    snapshot = capture(work, reference)
    assert PRIVATE in context_graph.canonical(
        research_evidence.context_snapshot(snapshot, assignment=work)
    )
    agent_snapshot = capture(work, agent_reference)
    assert PRIVATE in context_graph.canonical(research_agent.packet(child_lead))
    observer = research.create(
        experiment.project,
        user=user,
        request_key="adaptive-metadata-reader",
        objective="Inspect project metadata",
        task={"deliverable": "Inspect retained assignment identities"},
        context_roots=[],
        budget={},
        execution_mandate=execution_mandates.admission(authority="observe"),
    )
    observer_lead = observer.agents.get(parent__isnull=True)
    independent = research.create(
        experiment.project,
        user=user,
        request_key="independent-user-specification",
        objective=PRIVATE,
        acceptance={"requirements": [PRIVATE]},
        task={"instructions": PRIVATE},
        context_roots=[],
        budget={},
        execution_mandate=execution_mandates.admission(authority="observe"),
    )
    for packet in (
        read(observer, reference),
        read(observer, agent_reference),
        research_evidence.context_snapshot(snapshot, assignment=observer),
        research_evidence.context_snapshot(agent_snapshot, assignment=observer),
        *(research_evidence.action_result(observer, page) for page in cached),
    ):
        assert PRIVATE not in context_graph.canonical(packet)
    observed = native(
        observer_lead, "explore_context", {"operation": "read", "reference": reference}
    )
    assert PRIVATE not in context_graph.canonical(research_agent.tool_observation(observed))
    pages, request = (
        [],
        {"operation": "read", "reference": reference, "path": "/specification", "length": 100},
    )
    while request:
        page = context_query.execute(work.project, Explore(**request), assignment=observer)
        pages.append(page["content"])
        request = page["continuation"]
    assert PRIVATE not in "".join(pages)
    for identity in (str(run.pk), str(dataset.active_cell.pk), "investigation"):
        assert identity in "".join(pages)
    assert PRIVATE in context_graph.canonical(
        read(observer, f"research_assignment:{independent.pk}")
    )
    version = experiment.revisions.get(number=authored.result["revision"])
    updated = deepcopy(version.document)
    investigation = next(node for node in updated["nodes"] if node["id"] == "investigation")
    investigation["config"]["objective"] = "Independent later objective"
    research_experiments.revise(
        experiment,
        expected_version=version.number,
        document=updated,
        request_key="later-user-objective",
    )
    assert PRIVATE in context_graph.canonical(read(work, reference))
    assert PRIVATE not in context_graph.canonical(read(observer, reference))
    seal(dataset)
    for packet in (
        read(work, reference),
        read(observer, reference),
        read(work, agent_reference),
        research_evidence.context_snapshot(snapshot),
        research_evidence.context_snapshot(snapshot, assignment=work),
        research_evidence.context_snapshot(agent_snapshot, assignment=work),
        research_agent.packet(child_lead),
        research_agent.packet(child.agents.get(role="evaluation")),
        *(research_evidence.action_result(work, page) for page in cached),
        *(research_agent.tool_observation(page) for page in cached),
    ):
        assert PRIVATE not in context_graph.canonical(packet)
    assert PRIVATE in context_graph.canonical(
        read(observer, f"research_assignment:{independent.pk}")
    )
    assert PRIVATE in context_graph.canonical(
        research_agent.packet(independent.agents.get(parent__isnull=True))
    )
    child.refresh_from_db()
    assert child.specification == stored
    assert PRIVATE in context_graph.canonical(snapshot.manifest)


def test_adaptive_map_parameters_keep_inner_authorship_and_authorized_visibility(fake_llm):
    experiment, user, dataset = setup_experiment()
    recipe = {
        "parameters": {"question": {"type": "string"}},
        "nodes": [
            {
                "id": "investigation",
                "kind": "research",
                "title": "Investigate variant",
                "position": {"x": 0, "y": 0},
                "config": {
                    "objective": {"$parameter": "question"},
                    "acceptance": {"requirement": {"$parameter": "question"}},
                    "outputs": ["data"],
                },
            }
        ],
        "edges": [],
        "outputs": {"data": {"node": "investigation", "port": "data"}},
    }
    experiment, user, dataset, work, lead, authored = author(
        fake_llm,
        "experiment",
        {
            "operation": "stage",
            "id": "variants",
            "kind": "map",
            "settings": {"recipe": recipe, "bindings": [{"question": PRIVATE}], "keys": ["first"]},
        },
        context=(experiment, user, dataset),
    )
    launch = native(
        lead, "experiment", {"operation": "run", "revision": authored.result["revision"]}
    )
    assert "run" in launch.result, launch.result
    run = ResearchAssignment.objects.get(pk=launch.result["run"])
    for _ in range(4):
        experiment_engine.advance(run.pk)
    receipt = run.execution.nodes.get(node="investigation", scope__parent__node="variants")
    child = experiment_research.assignment_for(receipt)
    assert child is not None
    reference = f"research_assignment:{child.pk}"
    for path in ("/specification/objective", "/specification/acceptance"):
        assert PRIVATE in context_graph.canonical(read(work, reference, path=path))
    observer = research.create(
        experiment.project,
        user=user,
        request_key="map-metadata-reader",
        objective="Read assignment metadata",
        task={"deliverable": "Inspect identities"},
        context_roots=[],
        budget={},
        execution_mandate=execution_mandates.admission(authority="observe"),
    )
    assert PRIVATE not in context_graph.canonical(read(observer, reference))
    assert "investigation" in context_graph.canonical(read(observer, reference))
    seal(dataset)
    assert PRIVATE not in context_graph.canonical(read(work, reference))
    assert PRIVATE not in context_graph.canonical(
        research_agent.packet(child.agents.get(parent__isnull=True))
    )


def test_adaptive_inputs_follow_authored_program_through_a_user_pinned_subflow(fake_llm):
    source, user, dataset, _, _, authored = author(
        fake_llm,
        "experiment",
        {
            "operation": "stage",
            "id": "recipe",
            "kind": "program",
            "settings": {
                "files": {"train.py": f"print({PRIVATE!r})\n"},
                "manifest": {
                    "entrypoint": "train.py",
                    "runtime": {"release": "fixture"},
                    "objective": PRIVATE,
                    "controls": ["stop"],
                },
            },
        },
    )
    version = source.revisions.get(number=authored.result["revision"])
    exported = deepcopy(version.document)
    exported["outputs"] = {"program": {"node": "recipe", "port": "program"}}
    version = research_experiments.revise(
        source,
        expected_version=version.number,
        document=exported,
        request_key="expose-authored-program-output",
    )
    output = "program"
    parent = research_experiments.create(
        source.project,
        user,
        name="Program investigation",
        objective="Inspect a retained program",
        cells=[dataset.active_cell.pk],
        request_key="program-parent",
    )
    document = deepcopy(parent.revisions.get(number=1).document)
    document["nodes"].extend(
        [
            {
                "id": "reusable",
                "kind": "subflow",
                "title": "Pinned program",
                "position": {"x": 300, "y": 0},
                "config": {
                    "experiment": str(source.pk),
                    "revision": version.number,
                    "outputs": {"program": output},
                },
            },
            {
                "id": "investigation",
                "kind": "research",
                "title": "Inspect program",
                "position": {"x": 600, "y": 0},
                "config": {"objective": "Inspect the retained program", "outputs": ["data"]},
            },
        ]
    )
    document["edges"] = [
        {"source": "data_0", "output": "data", "target": "investigation", "input": "data"},
        {"source": "reusable", "output": "program", "target": "investigation", "input": "program"},
    ]
    document["outputs"] = {"data": {"node": "investigation", "port": "data"}}
    saved = research_experiments.revise(
        parent, expected_version=1, document=document, request_key="user-composition"
    )
    parent.refresh_from_db()
    work = start(parent, user)
    lead = work.agents.get(parent__isnull=True)
    launch = native(lead, "experiment", {"operation": "run", "revision": saved.number})
    assert "run" in launch.result, launch.result
    run = ResearchAssignment.objects.get(pk=launch.result["run"])
    for _ in range(6):
        experiment_engine.advance(run.pk)
    receipt = run.execution.nodes.get(node="investigation")
    child = experiment_research.assignment_for(receipt)
    assert child is not None
    reference = f"research_assignment:{child.pk}"
    cached = native(
        lead,
        "explore_context",
        {"operation": "read", "reference": reference, "path": "/specification/task/inputs/program"},
    )
    assert PRIVATE in context_graph.canonical(cached.result)
    observer = research.create(
        parent.project,
        user=user,
        request_key="subflow-metadata-reader",
        objective="Read assignment metadata",
        task={"deliverable": "Inspect identities"},
        context_roots=[],
        budget={},
        execution_mandate=execution_mandates.admission(authority="observe"),
    )
    restricted = read(observer, reference)
    assert PRIVATE not in context_graph.canonical(restricted)
    assert "Inspect the retained program" in context_graph.canonical(restricted)
    assert str(run.pk) in context_graph.canonical(restricted)
    assert PRIVATE not in context_graph.canonical(research_evidence.action_result(observer, cached))
    seal(dataset)
    assert PRIVATE not in context_graph.canonical(read(work, reference))
    assert PRIVATE not in context_graph.canonical(research_agent.tool_observation(cached))
    child.refresh_from_db()
    assert PRIVATE in context_graph.canonical(child.specification["task"]["inputs"]["program"])


def test_retained_preparation_source_keeps_its_authorship_when_pinned_by_another_flow(fake_llm):
    experiment, user, _ = package_flow()
    experiment.refresh_from_db()
    dataset = Dataset.objects.get(project=experiment.project)
    manifest = {
        "version": 1,
        "runtime": packages.runtime_id(),
        "parameters": {},
        "steps": [
            {
                "name": f"Retain {PRIVATE}",
                "entrypoint": "transform.py",
                "input_schema": {"input": "string", "expected_output": "string"},
                "output_schema": {"input": "string", "expected_output": "string"},
            }
        ],
    }
    files = {
        "transform.py": (
            "import json, sys\n"
            "with open(sys.argv[1]) as source, open(sys.argv[2], 'w') as output:\n"
            "    for line in source:\n"
            "        row = json.loads(line)\n"
            f"        row['input'] = {PRIVATE!r}\n"
            "        output.write(json.dumps(row) + '\\n')\n"
        )
    }
    experiment, user, dataset, _, _, authored = author(
        fake_llm,
        "experiment",
        {
            "operation": "save_source",
            "id": "normalize",
            "expected_version": experiment.version,
            "files": files,
            "manifest": manifest,
        },
        context=(experiment, user, dataset),
    )
    version = experiment.revisions.get(number=authored.result["revision"])
    package = DatasetPipelinePackage.objects.get(pk=authored.result["package"])
    original = deepcopy(package.manifest)
    checksum = package.sha256
    recipe = DatasetPipeline.objects.get(pk=authored.result["pipeline"])

    def reader(source, key, pipeline=None):
        target = research_experiments.create(
            experiment.project,
            user,
            name="Inspect pinned preparation",
            objective="Inspect retained preparation metadata",
            cells=[source.active_cell.pk],
            request_key=key,
        )
        document = deepcopy(version.document)
        data = next(node for node in document["nodes"] if node["kind"] == "data")
        data["config"] = {
            "cell": str(source.active_cell.pk),
            "dataset": str(source.pk),
            "version": source.active_cell.position,
            "fingerprint": source.active_cell.fingerprint,
        }
        if pipeline is not None:
            stage = next(node for node in document["nodes"] if node["id"] == "normalize")
            stage["operation"]["arguments"]["arguments"]["pipeline"] = str(pipeline.pk)
        assert PRIVATE not in context_graph.canonical(document)
        research_experiments.revise(
            target, expected_version=1, document=document, request_key=f"{key}-pin"
        )
        target.refresh_from_db()
        work = start(target, user)
        return target, work, work.agents.get(parent__isnull=True)

    _, owner, owner_lead = reader(dataset, "permitted-package-reader")
    cached = [
        native(owner_lead, "experiment", {"operation": "source", "id": "normalize", **selection})
        for selection in ({}, {"file": "transform.py"})
    ]
    assert all(PRIVATE in context_graph.canonical(action.result) for action in cached)
    reference = f"transformation_package:{package.pk}"
    snapshot = capture(owner, reference)
    assert PRIVATE in context_graph.canonical(read(owner, reference))
    public = Dataset.objects.create(project=experiment.project, name="Independent source")
    land.land_rows(public, [{"input": "public case", "expected_output": "yes"}], user=user)
    public.refresh_from_db()
    _, observer, observer_lead = reader(public, "restricted-package-reader")
    restricted = native(
        observer_lead,
        "experiment",
        {"operation": "source", "id": "normalize", "file": "transform.py"},
    )
    for packet in (
        restricted.result,
        research_agent.tool_observation(restricted),
        read(observer, reference),
        read(observer, f"transformation:{recipe.pk}"),
        research_evidence.visible(observer, workbench.pipeline_record(recipe)),
        research_evidence.context_snapshot(snapshot, assignment=observer),
        *(research_evidence.action_result(observer, action) for action in cached),
    ):
        assert PRIVATE not in context_graph.canonical(packet)
    assert str(package.pk) in context_graph.canonical(restricted.result)
    repeated = pipeline_packages.save(
        experiment.project,
        user,
        ContentFile(experiment_source.package_bytes(files, manifest)),
    )
    assert repeated.pk == package.pk
    assert PRIVATE not in context_graph.canonical(
        research_evidence.visible(observer, pipeline_packages.record(repeated))
    )
    run_arguments = {
        "dataset": str(public.pk),
        "pipeline": str(recipe.pk),
        "source_cell": str(public.active_cell.pk),
        "source_fingerprint": public.active_cell.fingerprint,
    }
    executor = research.create(
        experiment.project,
        user=user,
        request_key="restricted-package-executor",
        objective="Prepare the admitted public rows",
        task={"deliverable": "Prepared rows"},
        context_roots=[f"cell:{public.active_cell.pk}"],
        budget={},
    )
    executor_lead = executor.agents.get(parent__isnull=True)
    count = DatasetPipelineRun.objects.count()
    for operation, arguments in (
        ("run_dataset_pipeline", run_arguments),
        (
            "validate_dataset_pipeline",
            {
                key: value
                for key, value in run_arguments.items()
                if key not in {"dataset", "request_key"}
            },
        ),
    ):
        with pytest.raises(InputValidationError):
            native(executor_lead, "platform", {"name": operation, "arguments": arguments})
    with pytest.raises(InputValidationError):
        native(
            observer_lead,
            "experiment",
            {"operation": "preview", "id": "normalize", "step": "step_1", "parameters": {}},
        )
    assert DatasetPipelineRun.objects.count() == count

    public_package = pipeline_packages.save(
        experiment.project,
        user,
        ContentFile(
            experiment_source.package_bytes(
                {"transform.py": f"# Independent user example {PRIVATE}\n"},
                {**manifest, "steps": [{**manifest["steps"][0], "name": "User supplied example"}]},
            )
        ),
    )
    public_pipeline = workbench.save_pipeline(
        experiment.project,
        user,
        name="User supplied recipe",
        package=public_package.pk,
        request_key="independent-user-package",
    )
    _, _, public_lead = reader(public, "independent-user-reader", pipeline=public_pipeline)
    published = workbench.submit(
        public,
        user,
        pipeline=recipe.pk,
        source_cell=public.active_cell.pk,
        source_fingerprint=public.active_cell.fingerprint,
        request_key="explicit-user-publication",
    )
    workbench.execute(published.pk, script_executor=pipeline_runner.execute_script)
    published.refresh_from_db()
    assert published.state == "completed", published.error
    assert store.head(paths.cell_path(public.pk, published.output_id), 1)[0]["input"] == PRIVATE
    with pytest.raises(InputValidationError):
        native(observer_lead, "inspect_source", {"cell": str(published.output_id), "limit": 1})
    assert PRIVATE not in context_graph.canonical(
        research_evidence.visible(observer, workbench.run_record(published))
    )
    seal(dataset)
    for packet in (
        native(owner_lead, "experiment", {"operation": "source", "id": "normalize"}).result,
        read(owner, reference),
        research_evidence.context_snapshot(snapshot, assignment=owner),
        *(research_evidence.action_result(owner, action) for action in cached),
        *(research_agent.tool_observation(action) for action in cached),
    ):
        assert PRIVATE not in context_graph.canonical(packet)
    assert PRIVATE in context_graph.canonical(
        native(
            public_lead,
            "experiment",
            {"operation": "source", "id": "normalize", "file": "transform.py"},
        ).result
    )
    assert public_package.pk != package.pk
    package.refresh_from_db()
    assert package.manifest == original and package.sha256 == checksum


def test_preparation_label_retains_stage_authorship_when_code_deduplicates_to_user_source(fake_llm):
    experiment, user, original = package_flow()
    experiment.refresh_from_db()
    dataset = Dataset.objects.get(project=experiment.project)
    supplied = experiment_source.inspect(experiment, revision=experiment.version, node="normalize")
    independent = pipeline_packages.save(
        experiment.project,
        user,
        ContentFile(experiment_source.package_bytes(supplied["files"], supplied["manifest"])),
    )
    experiment, user, dataset, work, _, authored = author(
        fake_llm,
        "experiment",
        {"operation": "stage", "id": "normalize", "title": PRIVATE},
        context=(experiment, user, dataset),
    )
    saved = experiment_source.save(
        experiment,
        user,
        expected_version=authored.result["revision"],
        node="normalize",
        files=supplied["files"],
        manifest=supplied["manifest"],
        request_key="copy-stage-title",
    )
    pipeline = DatasetPipeline.objects.get(pk=saved["pipeline"])
    assert pipeline.package_id == independent.pk
    assert pipeline.name == PRIVATE
    reference = f"transformation:{pipeline.pk}"
    snapshot = capture(work, reference)
    assert PRIVATE in context_graph.canonical(read(work, reference))
    renamed = workbench.save_pipeline(
        experiment.project,
        user,
        name="Independent user label",
        package=independent.pk,
        derived_from=pipeline.pk,
        request_key="user-label",
    )
    seal(dataset)
    for packet in (
        read(work, reference),
        research_evidence.visible(work, workbench.pipeline_record(pipeline)),
        research_evidence.context_snapshot(snapshot, assignment=work),
    ):
        assert PRIVATE not in context_graph.canonical(packet)
        assert str(pipeline.pk) in context_graph.canonical(packet)
    permitted = research_evidence.visible(work, workbench.pipeline_record(renamed))
    assert permitted["name"] == "Independent user label"
    assert permitted["steps"] == independent.manifest["steps"]
    assert (
        experiment_source.inspect(
            experiment, revision=saved["revision"], node="normalize", assignment=work
        )["files"]
        == supplied["files"]
    )
    original.refresh_from_db()
    assert original.package_id != independent.pk


def test_checked_preparation_only_replaces_its_exact_row_source_with_partition_lineage(fake_llm):
    dataset, user = decision_source(
        [
            {**row, "Memo": PRIVATE if index == 0 else "ordinary record"}
            for index, row in enumerate(PASSENGERS)
        ]
    )
    work = research.create(
        dataset.project,
        user=user,
        request_key="compiled-private-source",
        objective="Prepare the supplied rows",
        task={"deliverable": "Prepared decisions"},
        context_roots=[f"cell:{dataset.active_cell.pk}"],
        budget={},
    )
    lead = work.agents.get(parent__isnull=True)
    spec = deepcopy(SPEC)
    spec["target"]["question"] = f"Observed note: {PRIVATE}. Did this passenger survive?"
    spec["excluded"].append({"column": "Memo", "reason": "unusable"})
    responses = iter(
        [
            tool_call("inspect_source", {"cell": str(dataset.active_cell.pk), "limit": 1}),
            tool_call(
                "platform",
                {
                    "name": "prepare_dataset",
                    "arguments": {
                        "dataset": str(dataset.pk),
                        "source_cell": str(dataset.active_cell.pk),
                        "source_fingerprint": dataset.active_cell.fingerprint,
                        "spec": spec,
                    },
                },
            ),
            tool_call("ask_user", {"questions": [{"id": "next", "question": "Continue?"}]}),
        ]
    )

    def reply(request):
        response = next(responses)
        if response["function"]["name"] == "platform":
            assert PRIVATE in request.text
        return {"content": None, "tool_calls": [response]}

    fake_llm.on(lambda request: bool(request.body.get("tools")), reply)
    research_orchestration.advance(lead.pk)
    action = lead.actions.get(tool="platform")
    assert action.state == "completed", action.result
    compiled = DatasetPipelineRun.objects.get(pk=action.result["run"]["id"])
    workbench.execute(compiled.pk, script_executor=pipeline_runner.execute_script)
    compiled.refresh_from_db()
    assert compiled.state == "completed", compiled.error

    def partition(source, key):
        plan = partition_plans.request_plan(
            dataset.project,
            name="Decision partition",
            source_cell=source,
            request_key=key,
            recipe={
                "seed": 9,
                "fractions": {"train": 0.7, "development": 0.15, "final": 0.15},
                "group_by": ["ticket_group"],
            },
        )
        partition_plans.build(plan.pk)
        plan.refresh_from_db()
        assert plan.state == "completed", plan.error
        return plan.members.get(role="train").cell

    admitted = partition(compiled.output, "original-source-partition")
    assert research_tools.source_cell(work, admitted.pk).pk == admitted.pk
    public = Dataset.objects.create(project=dataset.project, name="Independent passenger source")
    land.land_rows(public, [{**row, "Memo": "public note"} for row in PASSENGERS], user=user)
    public.refresh_from_db()
    observer = research.create(
        dataset.project,
        user=user,
        request_key="public-compiled-reader",
        objective="Inspect admitted public decisions",
        task={"deliverable": "Verified findings"},
        context_roots=[f"cell:{public.active_cell.pk}"],
    )
    observer_lead = observer.agents.get(parent__isnull=True)
    with pytest.raises(InputValidationError):
        native(
            observer_lead,
            "platform",
            {
                "name": "run_dataset_pipeline",
                "arguments": {
                    "dataset": str(public.pk),
                    "pipeline": str(compiled.pipeline_id),
                    "source_cell": str(public.active_cell.pk),
                    "source_fingerprint": public.active_cell.fingerprint,
                },
            },
        )
    copied = workbench.submit(
        public,
        user,
        pipeline=compiled.pipeline_id,
        source_cell=public.active_cell.pk,
        source_fingerprint=public.active_cell.fingerprint,
        request_key="explicit-cross-source-publication",
    )
    workbench.execute(copied.pk, script_executor=pipeline_runner.execute_script)
    copied.refresh_from_db()
    assert copied.state == "completed", copied.error
    assert (
        PRIVATE
        in store.head(paths.cell_path(public.pk, copied.output_id), 1)[0]["decision"]["question"]
    )
    restricted = partition(copied.output, "cross-source-partition")
    with pytest.raises(InputValidationError):
        native(observer_lead, "inspect_source", {"cell": str(restricted.pk), "limit": 1})
    assert PRIVATE not in context_graph.canonical(
        research_evidence.visible(observer, workbench.run_record(copied))
    )


def test_cached_preparation_validation_hides_schema_derived_from_an_ungranted_source(fake_llm):
    experiment, user, _ = package_flow()
    experiment.refresh_from_db()
    dataset = Dataset.objects.get(project=experiment.project)
    manifest = {
        "version": 1,
        "runtime": packages.runtime_id(),
        "parameters": {},
        "steps": [
            {
                "id": "observed_note",
                "name": "Validate source columns",
                "entrypoint": "transform.py",
                "input_schema": {PRIVATE: "string"},
                "output_schema": {
                    "source_row": "integer",
                    "input": "string",
                    "expected_output": "string",
                },
            }
        ],
    }
    experiment, user, dataset, work, lead, authored = author(
        fake_llm,
        "experiment",
        {
            "operation": "save_source",
            "id": "normalize",
            "expected_version": experiment.version,
            "files": {"transform.py": "import json, sys\n"},
            "manifest": manifest,
        },
        context=(experiment, user, dataset),
    )
    cached = native(
        lead,
        "platform",
        {
            "name": "validate_dataset_pipeline",
            "arguments": {
                "pipeline": authored.result["pipeline"],
                "source_cell": str(dataset.active_cell.pk),
                "source_fingerprint": dataset.active_cell.fingerprint,
            },
        },
    )
    assert cached.result["validation"]["missing_columns"] == [PRIVATE]
    assert PRIVATE in context_graph.canonical(research_agent.tool_observation(cached))
    public = Dataset.objects.create(project=dataset.project, name="Independent validation source")
    land.land_rows(public, [{"input": "public record", "expected_output": "yes"}], user=user)
    public.refresh_from_db()
    observer = research.create(
        dataset.project,
        user=user,
        request_key="public-validation-reader",
        objective="Inspect admitted preparation",
        task={"deliverable": "Validation findings"},
        context_roots=[f"cell:{public.active_cell.pk}"],
        budget={},
    )
    for packet in (
        research_evidence.action_result(observer, cached),
        research_evidence.visible(observer, cached.result),
    ):
        assert PRIVATE not in context_graph.canonical(packet)
        assert packet["validation"]["valid"] is False
        assert packet["validation"]["pipeline"]["id"] == authored.result["pipeline"]
    assert PRIVATE in context_graph.canonical(research_evidence.action_result(work, cached))
