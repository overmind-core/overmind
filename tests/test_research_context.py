import json
import uuid

import pytest
from conftest import frozen_dataset
from factories import make_project, make_user
from jsonschema import Draft202012Validator
from test_context_graph import lineage

from overbae.core.errors import InputValidationError
from overbae.models import Cell, FinetuningJob, ResearchAction
from overbae.services import (
    context_graph,
    context_query,
    experiment_execution,
    experiment_interfaces,
    experiment_stages,
    experiment_training,
    research,
    research_agent,
    research_tools,
)
from overbae.services.datasets import partition_plans
from overbae.services.research_contract import TOOLS, Explore

pytestmark = [pytest.mark.django_db, pytest.mark.covers("lineage")]


def research_input(rows=None):
    user = make_user()
    project = make_project(member=user)
    dataset = frozen_dataset(project, rows=rows, user=user, contract="eval")
    work = research.create(
        project,
        user=user,
        request_key="inspect",
        objective="Inspect sources",
        task={"deliverable": "Source evidence"},
        budget={},
        context_roots=[f"cell:{dataset.active_cell.pk}"],
    )
    return work, dataset


def query(lead, **arguments):
    action = research.claim(lead, str(uuid.uuid4()), "explore_context", arguments)
    result = research_tools.invoke(action)
    research.complete(action, result, cost=0)
    return result


def read_all(lead, **arguments):
    page = query(lead, **arguments)
    content = page["content"]
    while page["next_offset"] is not None:
        page = query(lead, **page["continuation"])
        content += page["content"]
    return json.loads(content)


def test_context_is_retrieved_before_planning_instead_of_preloaded_into_messages():
    run, dataset = research_input()
    lead = run.agents.get(parent__isnull=True)
    packet = research_agent.packet(lead)
    assert "context" not in packet
    assert not packet.get("experiment")
    assert "data_consumers" not in packet
    assert "explore_context" in {
        entry["function"]["name"] for entry in research_agent.definitions(lead)
    }
    details = read_all(lead, operation="contracts", kind="tool:training")
    assert "create" in details["operations"]
    found = query(lead, operation="search", kind="cell", query=dataset.active_cell.title)
    assert f"cell:{dataset.active_cell.pk}" in {node["reference"] for node in found["nodes"]}
    assert all("facts" not in node for node in found["nodes"])


@pytest.mark.parametrize("kind", ["check_data", "export_data"])
def test_small_operation_contract_is_executable_without_followup_schema_reads(kind):
    run, dataset = research_input()
    lead = run.agents.get(parent__isnull=True)
    contract = query(lead, operation="contracts", kind=kind)
    arguments = {"source_cell": str(dataset.active_cell.pk)}
    if kind == "check_data":
        arguments["row_schema"] = {"type": "object"}
    Draft202012Validator(contract["input_schema"]).validate(arguments)
    assert contract["call"]["name"] == kind


@pytest.mark.parametrize(
    "asked",
    [
        "component:train",
        "tool:check_data",
        "check_data",
        "experiment",
        "tool:experiment",
        "made-up",
    ],
)
def test_a_contract_lookup_resolves_however_it_is_named(asked):
    run, dataset = research_input()
    lead = run.agents.get(parent__isnull=True)
    found = query(lead, operation="contracts", kind=asked)
    if asked in {"made-up", "experiment", "tool:experiment", "component:train"}:
        # A miss answers with what can be looked up.
        assert found["found"] is False and "training" in found["tools"]
    else:
        assert found["tool"] == "platform" and "row_schema" in found["input_schema"]["properties"]


def test_a_continuation_handed_back_as_a_cursor_still_continues():
    run, dataset = research_input()
    lead = run.agents.get(parent__isnull=True)
    Cell.objects.filter(pk=dataset.active_cell.pk).update(stats={"profile": "long detail " * 200})
    reference = f"cell:{dataset.active_cell.pk}"
    first = query(lead, operation="read", reference=reference, length=800)
    following = query(
        lead, operation="read", reference=reference, cursor=json.dumps(first["continuation"])
    )
    assert following["offset"] == 800 and following["fingerprint"] == first["fingerprint"]
    missing = query(lead, operation="read", reference=reference, path="/stats/absent")
    assert missing["missing"] == "absent" and missing["fields"] == ["profile"]


def test_agent_follows_fresh_action_relationships_without_losing_edges_between_pages():
    run, dataset = research_input()
    lead = run.agents.get(parent__isnull=True)
    actions = []
    for index in range(5):
        action = research.claim(lead, f"retained-{index}", "remember", {"text": f"Finding {index}"})
        research.complete(action, {"saved": True}, cost=0)
        actions.append(action)
    edges, cursor = [], None
    while True:
        page = query(
            lead,
            operation="traverse",
            reference=f"research_agent:{lead.pk}",
            direction="incoming",
            relationship="agent",
            kind="research_action",
            limit=2,
            cursor=cursor,
        )
        edges.extend(page["edges"])
        references = {node["reference"] for node in page["nodes"]}
        assert all({edge["source"], edge["target"]} <= references for edge in page["edges"])
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert {f"research_action:{action.pk}" for action in actions} <= {e["source"] for e in edges}
    assert len({e["id"] for e in edges}) == len(edges)
    lead.refresh_from_db()
    action = actions[0]
    ResearchAction.objects.filter(pk=action.pk).update(state="failed")
    read = query(lead, operation="read", reference=f"research_action:{action.pk}")
    assert json.loads(read["content"])["state"] == "failed"


def test_large_graph_record_can_be_read_completely_and_restarts_when_it_changes():
    run, dataset = research_input()
    lead = run.agents.get(parent__isnull=True)
    Cell.objects.filter(pk=dataset.active_cell.pk).update(stats={"profile": "long detail " * 1000})
    reference = f"cell:{dataset.active_cell.pk}"
    first = query(lead, operation="read", reference=reference, length=800)
    content = first["content"]
    continuation = first["continuation"]
    while continuation is not None:
        page = query(lead, **continuation)
        content += page["content"]
        continuation = page["continuation"]
    assert json.loads(content)["stats"]["profile"] == "long detail " * 1000
    Cell.objects.filter(pk=dataset.active_cell.pk).update(stats={"profile": "revised"})
    # A record that changed between pages is read again from its start, never spliced.
    again = query(
        lead, operation="read", reference=reference, offset=800, fingerprint=first["fingerprint"]
    )
    assert again["restarted"] is True and again["offset"] == 0
    assert json.loads(again["content"])["stats"]["profile"] == "revised"


@pytest.mark.covers("tenancy")
def test_graph_cursor_and_exact_reads_cannot_cross_projects():
    run, dataset = research_input()
    lead = run.agents.get(parent__isnull=True)
    other, foreign_data = research_input()
    foreign = other.agents.get(parent__isnull=True)
    cursor = query(lead, operation="search", limit=1)["next_cursor"]
    with pytest.raises(InputValidationError, match="cursor"):
        query(foreign, operation="search", limit=1, cursor=cursor)
    with pytest.raises(InputValidationError, match="unavailable"):
        query(lead, operation="read", reference=f"cell:{foreign_data.active_cell.pk}")


@pytest.mark.covers("privacy")
def test_graph_read_refuses_a_version_the_run_seals():
    run, dataset = research_input()
    lead = run.agents.get(parent__isnull=True)
    Cell.objects.filter(pk=dataset.active_cell.pk).update(stats={"private_target": "sealed-value"})
    run.specification["sealed_cells"] = [str(dataset.active_cell.pk)]
    run.save(update_fields=["specification"])
    lead.refresh_from_db()
    with pytest.raises(partition_plans.SealedHoldoutError):
        query(lead, operation="read", reference=f"cell:{dataset.active_cell.pk}")


@pytest.mark.covers("privacy")
def test_native_partition_exposes_development_data_and_seals_the_final_holdout():
    run, dataset = research_input(
        [{"input": f"Case {i}", "expected_output": str(i % 2)} for i in range(40)]
    )
    plan = partition_plans.request_plan(
        run.project,
        name="Sealed holdout",
        request_key="sealed",
        source_cell=dataset.active_cell,
        recipe={"seed": 37, "fractions": {"train": 0.4, "development": 0.3, "final": 0.3}},
    )
    partition_plans.build(plan.pk)
    plan.refresh_from_db()
    assert plan.state == "completed"
    assert research_tools.source_cell(run, plan.source_cell_id) == plan.source_cell
    for member in plan.members.select_related("cell"):
        if member.role == "final":
            with pytest.raises(partition_plans.SealedHoldoutError):
                research_tools.source_cell(run, member.cell_id)
        else:
            assert research_tools.source_cell(run, member.cell_id) == member.cell
    partition = query(run.agents.get(parent__isnull=True), operation="partitions")[
        "input_partitions"
    ][0]
    assert {member["role"]: member["access"] for member in partition["members"]} == {
        "train": "readable",
        "development": "readable",
        "final": "metadata_only",
    }


def test_native_partition_links_each_output_to_its_plan_and_source():
    run, dataset = research_input()
    source = dataset.active_cell
    plan = partition_plans.request_plan(
        run.project,
        name="Held out",
        request_key="held-out",
        source_cell=source,
        recipe={"seed": 37, "fractions": {"train": 0.5, "calibration": 0.5}},
    )
    partition_plans.build(plan.pk)
    member = plan.members.get(role="calibration")

    def linked(reference, relationship):
        return query(
            run.agents.get(parent__isnull=True),
            operation="traverse",
            reference=reference,
            direction="outgoing",
            relationship=relationship,
        )["edges"]

    reference = f"partition_member:{member.pk}"
    assert [edge["target"] for edge in linked(reference, "cell")] == [f"cell:{member.cell_id}"]
    assert [edge["target"] for edge in linked(reference, "plan")] == [f"partition:{plan.pk}"]
    assert [edge["target"] for edge in linked(f"partition:{plan.pk}", "source_cell")] == [
        f"cell:{source.pk}"
    ]


def test_targeted_refresh_retires_removed_relationships_without_deleting_unrelated_nodes():
    project, _, _, cell, job, _ = lineage()
    context_graph.refresh(project)
    replacement = Cell.objects.create(
        dataset=cell.dataset, position=1, title="Replacement", state="ok", fingerprint="b" * 64
    )
    FinetuningJob.objects.filter(pk=job.pk).update(cell=replacement)
    old = context_query.execute(
        project,
        Explore(
            operation="traverse",
            reference=f"cell:{cell.pk}",
            direction="incoming",
            relationship="cell",
            kind="training_run",
        ),
    )
    assert old["edges"] == []
    current = context_query.execute(
        project,
        Explore(
            operation="traverse",
            reference=f"cell:{replacement.pk}",
            direction="incoming",
            relationship="cell",
            kind="training_run",
        ),
    )
    assert current["edges"][0]["source"] == f"training_run:{job.pk}"
    assert context_graph.inspect(project, kind="cell")["total"] == 2


def test_native_catalogue_discovers_all_tools_and_runs_the_selected_model_lookup():
    run, dataset = research_input()
    lead = run.agents.get(parent__isnull=True)
    root = read_all(lead, operation="contracts")
    tools = read_all(lead, **root["native_tools"])["tools"]
    assert {item["name"] for item in tools} == set(TOOLS)
    found = read_all(lead, operation="contracts", kind="tools", query="get_model_catalog")
    entry = read_all(lead, **found["tools"][0]["read"])
    schema = read_all(lead, **entry["operations"]["get_model_catalog"]["input_schema"]["read"])
    arguments = {"name": "get_model_catalog", "arguments": {"query": "clef"}}
    Draft202012Validator(schema).validate(arguments)
    action = research.claim(lead, "discovered-models", "platform", arguments)
    result = research_tools.invoke(action)
    research.complete(action, result, cost=0)
    assert {item["model"] for item in result["models"]} == {
        "Cloudflare/clef",
        "Cloudflare/clef-flash",
    }
    response_schema = read_all(lead, **entry["response_schema"])
    Draft202012Validator(response_schema).validate(research_agent.tool_observation(action))
    assert not experiment_training.campaigns([lead.assignment]).exists()


def test_catalogue_distinguishes_discovery_from_permission_to_execute():
    run, dataset = research_input()
    lead = run.agents.get(parent__isnull=True)
    training = read_all(lead, operation="contracts", kind="tool:training")
    available = read_all(lead, **training["available_input_schema"]["read"])
    validator = Draft202012Validator(available)
    assert validator.is_valid({"operation": "create", "describe": True})
    assert not validator.is_valid({"operation": "create", "describe": False, "arguments": {}})
    serving = read_all(lead, operation="contracts", kind="tool:serving")
    available = read_all(lead, **serving["available_input_schema"]["read"])
    assert set(available["properties"]["operation"]["enum"]) == {
        "deploy",
        "infer",
        "inspect",
        "stop",
    }
    # A specialist of an adaptive investigation reads the platform and changes nothing.
    investigation = research.create(
        run.project,
        user=run.created_by,
        request_key="investigation",
        objective="Investigate the data",
        task={"deliverable": "Findings"},
        budget={},
    )
    evaluator = investigation.agents.get(role="evaluation")
    platform = read_all(evaluator, operation="contracts", kind="tool:platform")
    available = read_all(evaluator, **platform["available_input_schema"]["read"])
    validator = Draft202012Validator(available)
    assert validator.is_valid({"name": "get_model_catalog", "arguments": {}})
    assert not validator.is_valid({"name": "create_data_partition", "arguments": {}})


@pytest.mark.parametrize(
    "query_text", ["dataset pipeline check export data", "check_data export_data"]
)
def test_catalogue_search_finds_operations_from_multiword_tasks(query_text):
    run, dataset = research_input()
    lead = run.agents.get(parent__isnull=True)
    found = read_all(lead, operation="contracts", kind="tools", query=query_text)
    platform = next(item for item in found["tools"] if item["name"] == "platform")
    operations = {item["name"]: item for item in platform["matching_operations"]}
    for name in ("check_data", "export_data"):
        contract = read_all(lead, **operations[name]["read"])
        schema = contract["input_schema"]
        arguments = {"source_cell": str(dataset.active_cell.pk)}
        if name == "check_data":
            arguments["row_schema"] = {"type": "object"}
        Draft202012Validator(schema).validate({"name": name, "arguments": arguments})
    assert (
        read_all(lead, operation="contracts", kind="tools", query="nonexistent_operation_xyz")[
            "tools"
        ]
        == []
    )


def test_operation_discovery_supplies_direct_native_arguments():
    run, dataset = research_input()
    lead = run.agents.get(parent__isnull=True)
    for name in ("check_data", "export_data"):
        action = research.claim(lead, name, "platform", {"name": name, "describe": True})
        contract = research_tools.invoke(action)
        arguments = {"source_cell": str(dataset.active_cell.pk)}
        if name == "check_data":
            arguments["row_schema"] = {"type": "object"}
        Draft202012Validator(contract["input_schema"]).validate(arguments)
        invocation = research.claim(
            lead, name + "-execute", "platform", {"name": name, "arguments": arguments}
        )
        result = research_tools.invoke(invocation)
        assert result["outputs"]


@pytest.mark.parametrize(
    "kind,tool,operation,authored,inputs",
    [
        (
            "predict",
            "prediction",
            "run",
            {},
            {
                "model": {"asset": str(uuid.UUID(int=1))},
                "data": {"cell": str(uuid.UUID(int=2))},
            },
        ),
        (
            "evaluate",
            "score",
            "run",
            {},
            {
                "predictions": {"prediction_set": str(uuid.UUID(int=3))},
                "suite": {"asset": str(uuid.UUID(int=4))},
            },
        ),
        ("evaluate", "training", "inspect", {}, {"model": {"campaign": str(uuid.UUID(int=5))}}),
        ("validate", "component", "validate", {"schema": {"type": "object"}}, {"artifact": {}}),
        ("publish", "serving", "deploy", {}, {"model": {"campaign": str(uuid.UUID(int=5))}}),
        ("evaluate", "benchmark", "run", {}, {"data": {"cell": str(uuid.UUID(int=2))}}),
        (
            "split",
            "platform",
            "create_data_partition",
            {
                "name": "Development split",
                "recipe": {"seed": 37, "fractions": {"train": 0.8, "development": 0.2}},
            },
            {"data": {"cell": str(uuid.UUID(int=2))}},
        ),
    ],
)
def test_stage_settings_compile_to_an_operation_that_its_connections_complete(
    kind,
    tool,
    operation,
    authored,
    inputs,
):
    selected = f"{tool}.{operation}"
    contract = experiment_stages.contract(kind, selected)
    assert contract["operation"] == selected
    Draft202012Validator(contract["settings"]).validate(authored)
    # What a connection supplies is never asked of the author.
    supplied = experiment_interfaces.bound_arguments(tool, operation)
    assert supplied
    assert not {path.rsplit(".", 1)[-1] for path in supplied} & set(
        contract["settings"]["properties"]
    )
    config, saved = experiment_stages.build(
        kind, "Stage", {**authored, "operation": selected}, inputs, "", created=True
    )
    resolved = experiment_execution.arguments(
        {"kind": kind, "config": config, "operation": saved}, inputs
    )
    TOOLS[tool].parse(resolved)


def test_named_tool_operation_requires_its_selector_instead_of_defaulting_to_another_operation():
    run, dataset = research_input()
    lead = run.agents.get(parent__isnull=True)
    entry = read_all(lead, operation="contracts", kind="tool:inbox")
    schema = read_all(lead, **entry["operations"]["acknowledge"]["input_schema"]["read"])
    validator = Draft202012Validator(schema)
    arguments = {"operation": "acknowledge", "events": [1]}
    assert validator.is_valid(arguments)
    assert not validator.is_valid({"events": arguments["events"]})
