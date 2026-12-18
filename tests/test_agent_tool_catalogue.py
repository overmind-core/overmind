import json
from copy import deepcopy
from dataclasses import replace
from typing import Literal

import pytest
from agent_fixtures import (
    admit_assignment,
    assignment_definition,
    decision_response,
    record_plan,
    select_operation,
)
from asgiref.sync import async_to_sync
from conftest import frozen_dataset, import_version
from django.utils import timezone
from mcp_fixtures import call_tool, mcp_context
from pydantic import BaseModel, Field, JsonValue
from test_agent_orchestration import reply
from test_research_team import assignment

from overbae.core.errors import InputValidationError
from overbae.models import AgentAction, AgentRun, AgentTask, Capability, EvalSet, ManagedAgent
from overbae.services import platform_operations
from overbae.services.agents import (
    decision_contracts,
    observations,
    receipts,
    reconciliation,
    runtime,
    tasks,
    triggers,
)
from overbae.services.mcp.catalog import CATALOG, ToolCatalog, ToolDefinition
from overbae.services.mcp.tools_catalogue import register_catalogue_tools
from overbae.services.platform_operations.contracts import Arguments, Caller, Operation, Result

pytestmark = [pytest.mark.django_db, pytest.mark.covers("mcp-surface")]


def test_retained_decision_contract_rejects_unselected_and_malformed_invocations():
    operation = platform_operations.OPERATIONS["read_project_records"]
    contract = decision_contracts.retain([operation], "Read current records")
    response = decision_response(
        operation=operation.name, parameters={"kind": "dataset", "limit": 2}
    )
    parsed = decision_contracts.decode(json.loads(json.dumps(contract)), response)
    assert parsed["calls"][0] == {
        "operation": operation.name,
        "parameters": {"kind": "dataset", "limit": 2},
    }
    for name, arguments in [
        (operation.name, '{"kind":"dataset","limit":2,"limit":3}'),
        *(
            (operation.name, '{"kind":"dataset","limit":' + number + "}")
            for number in ("NaN", "Infinity", "-Infinity", "1e999")
        ),
        ("inspect_signals", "{}"),
        (operation.name, '{"kind":"dataset","unrecognized":true}'),
    ]:
        invalid = deepcopy(response)
        invalid["tool_calls"][0]["function"].update(name=name, arguments=arguments)
        with pytest.raises(decision_contracts.InvalidDecisionError):
            decision_contracts.decode(contract, invalid)
    invalid = decision_response(
        operation=operation.name, parameters={"kind": "dataset", "limit": -1}
    )
    with pytest.raises(decision_contracts.InvalidDecisionError) as rejected:
        decision_contracts.decode(contract, invalid)
    assert rejected.value.diagnostic == {"code": "minimum", "field": "/limit"}
    modified = deepcopy(contract)
    modified["instructions"] = "Changed after dispatch"
    with pytest.raises(InputValidationError, match="retained decision contract"):
        decision_contracts.decode(modified, response)


@pytest.mark.parametrize(
    "decision",
    [
        {"kind": "send_feedback", "feedback": None, "text": "", "handled_inputs": []},
        {
            "kind": "validate_outputs",
            "nominations": [],
            "review_coverage": [],
            "handled_inputs": [],
        },
        {"kind": "describe_operation", "text": "", "handled_inputs": []},
        {
            "kind": "send_feedback",
            "feedback": {
                "recipient": None,
                "outcome": "delivered",
                "obligations": [],
                "actions": [],
                "limitations": [],
                "required_input": None,
                "retryable": None,
                "acknowledgement": None,
            },
            "text": " ",
            "handled_inputs": [],
        },
        {
            "kind": "revise_plan",
            "expected_plan_revision": 0,
            "assignments": [],
            "obligations": [],
            "cancel_assignments": [],
            "text": "No change",
            "handled_inputs": [],
        },
    ],
)
def test_coordination_wire_contract_rejects_actions_without_required_work(decision):
    contract = decision_contracts.retain([], "Coordinate the objective")
    with pytest.raises(decision_contracts.InvalidDecisionError):
        decision_contracts.decode(
            contract,
            decision_response(
                operation=decision["kind"],
                parameters={k: v for k, v in decision.items() if k != "kind"},
            ),
        )


def search(ctx, **parameters):
    result = call_tool("search_platform_tools", parameters, ctx)
    assert not result.isError, result.structuredContent
    return result.structuredContent


def test_external_catalogue_pages_match_connection_manifest_and_wire_contract():
    reader = mcp_context()
    manifest = {tool.name: tool for tool in CATALOG.visible_to(reader)}
    names = []
    offset = 0
    while offset is not None:
        page = search(reader, surface="mcp", offset=offset, limit=17)
        names.extend(row["name"] for row in page["tools"])
        offset = page["next_offset"]
    assert names == sorted(manifest)
    assert call_tool("search_platform_tools", {"tool_id": "mcp:overmind_task"}, reader).isError
    writer = mcp_context(["read", "write"])
    wire = {t.name: t for t in CATALOG.visible_to(writer)}
    mutation = next(d.name for d in CATALOG.definitions() if d.receipt_supported and d.name in wire)
    (row,) = search(writer, tool_id=f"mcp:{mutation}")["tools"]
    assert row["input_schema"] == wire[mutation].inputSchema
    assert {"project_id", "request_key"} <= set(row["inputs"])
    trace = search(reader, surface="native", query="missing_parent_count")
    assert trace["tools"][0]["invoke"] == {
        "tool": "read_project_operation",
        "operation": "inspect_trace_evidence",
    }


def test_schema_excerpt_survives_retry_packet_and_current_grant_is_rechecked(fake_llm):
    ctx = mcp_context()
    bot = ManagedAgent.objects.create(
        project=ctx.project,
        created_by=ctx.user,
        name="Grader",
        goal="Build evaluations",
        request_key="grader",
        fingerprint="c" * 64,
    )
    task = tasks.submit(bot, ctx.user, text="Read the Python grader contract", request_key="read")
    assert {operation.name for operation in decision_contracts.selected_operations(task)} == {
        "search_tools",
        "inspect_task_context",
    }
    args = {
        "tool_id": "native:publish_evaluation_set",
        "schema_path": "/input_schema/$defs/EvalCriterion/properties/source/description",
    }
    select_operation(fake_llm, task, "inspect_deployments")
    select_operation(fake_llm, task, "inspect_deployments")
    reply(fake_llm, operation="inspect_deployments")
    runtime.advance(task.pk)
    source = task.runs.latest("step").action
    select_operation(fake_llm, task, "search_tools")
    reply(fake_llm, operation="search_tools", parameters=args)
    runtime.advance(task.pk)
    action = task.runs.latest("step").action
    page = action.result["tools"][0]
    assert action.state == "succeeded" and "span.output" in json.loads(page["schema_chunk"])
    assert page["next_schema_offset"] is None
    assert "publish_evaluation_set" in {
        operation.name for operation in decision_contracts.selected_operations(task)
    }
    packet = runtime.packet(task, limit=1800)
    assert observations.size(packet) <= 1800
    assert packet["actions"][-1]["result"]["tools"][0] == page
    assert str(source.pk) in {a.get("id") for a in packet["actions"]}
    with pytest.raises(InputValidationError):
        receipts.shared_reads(task, [action.pk])
    select_operation(fake_llm, task, "inspect_deployments")
    reply(fake_llm, operation="inspect_deployments")
    runtime.advance(task.pk)
    packet = runtime.packet(task, limit=16000)
    tool = packet["selected_tool"]["tools"][0]
    assert tool["id"] == args["tool_id"]
    assert "EvalCriterion" in tool["input_schema"]["$defs"]
    assert observations.size(packet) <= 16000
    task.grant = {**task.grant, "operations": []}
    task.save(update_fields=["grant"])
    assert receipts.display(action, task) == {"unavailable": True}
    assert "selected_tool" not in runtime.packet(task)
    assert "publish_evaluation_set" not in {
        operation.name for operation in decision_contracts.selected_operations(task)
    }
    assert "span.output" not in json.dumps(runtime.packet(task))


def test_record_source_is_tenant_scoped_and_sealed_data_disappears_from_receipt(fake_llm):
    ctx = mcp_context()
    other = mcp_context()
    source = frozen_dataset(ctx.project, name="Published source")
    args = {"kind": "dataset", "id": str(source.pk)}
    foreign = call_tool(
        "read_project_operation", {"operation": "read_project_records", "parameters": args}, other
    )
    assert foreign.structuredContent["result"]["records"] == []
    task = tasks.submit_request(ctx.project, ctx.user, text="Inspect data", request_key="read")
    record_plan(task)
    select_operation(fake_llm, task, "read_project_records")
    reply(fake_llm, operation="read_project_records", parameters=args)
    runtime.advance(task.pk)
    action = task.runs.latest("step").action
    (saved,) = action.result["records"]
    assert saved["reference"] == f"dataset:{source.pk}"
    cell = source.active_cell
    member = call_tool(
        "read_project_operation",
        {
            "operation": "read_project_records",
            "parameters": {
                "reference": f"cell:{cell.pk}",
                "fields": ["dataset", "rows"],
            },
        },
        ctx,
    ).structuredContent["result"]["records"][0]
    assert member["related"]["dataset_id"] == saved["reference"]
    assert member["facts"]["rows"] == cell.rows
    source.name = "Revised source"
    source.save(update_fields=["name"])
    caller = Caller(ctx.project, task.event.created_at, task=task)

    def page():
        return platform_operations.execute("inspect_receipt", caller, {"action": str(action.pk)})[
            "page"
        ]

    assert page()["records"][0]["facts"]["name"] == source.name
    select_operation(fake_llm, task, "inspect_receipt")
    reply(
        fake_llm,
        operation="inspect_receipt",
        parameters={"action": str(action.pk)},
    )
    runtime.advance(task.pk)
    inspection = task.runs.latest("step").action
    assert inspection.result["page"]["records"][0]["facts"]["name"] == source.name

    def reopened_inspection():
        return platform_operations.execute(
            "inspect_receipt",
            caller,
            {"action": str(inspection.pk), "value_path": "/records"},
        )

    assert json.loads(reopened_inspection()["value_chunk"])[0]["facts"]["name"] == source.name
    assignment(project=ctx.project, user=ctx.user, sealed_cells=[source.active_cell.pk])
    assert json.loads(reopened_inspection()["value_chunk"]) == []
    assert receipts.display(inspection, task)["page"]["records"] == []
    assert source.name not in json.dumps(runtime.packet(task)["actions"])
    assert page()["records"] == []
    assert receipts.display(action, task)["records"] == []
    assert platform_operations.execute("read_project_records", caller, args)["records"] == []


def test_graph_receipt_can_address_a_value_on_its_current_resource(fake_llm):
    ctx = mcp_context()
    dataset = frozen_dataset(ctx.project, name="Evidence")
    task = tasks.submit_request(
        ctx.project, ctx.user, text="Inspect lineage", request_key="lineage"
    )
    record_plan(task)
    ref = f"cell:{dataset.active_cell.pk}"
    select_operation(fake_llm, task, "resolve_resource")
    reply(fake_llm, operation="resolve_resource", parameters={"reference": ref})
    runtime.advance(task.pk)
    action = task.runs.latest("step").action
    caller = Caller(ctx.project, task.event.created_at, task=task)
    full = platform_operations.execute("inspect_receipt", caller, {"action": str(action.pk)})
    for path in ("/nodes/0/reference", "/current_resource/nodes/0/reference"):
        field = platform_operations.execute(
            "inspect_receipt", caller, {"action": str(action.pk), "value_path": path}
        )
        assert json.loads(field["value_chunk"]) == full["current_resource"]["nodes"][0]["reference"]
        assert "current_resource" not in field


@pytest.mark.parametrize(
    "current, valid",
    [
        ({"split": {"eligible": True, "proof": "readable"}}, True),
        ({"split": {"eligible": False}}, False),
        ({"unavailable": True}, False),
        ({"split": {"eligible": 1}}, False),
    ],
)
def test_cited_facts_remain_valid_when_a_projection_adds_metadata(current, valid):
    assert receipts.confirms_observation(current, {"split": {"eligible": True}}) is valid


def test_registered_domain_extension_is_discoverable_and_callable_by_returned_route():
    class NoInputs(BaseModel):
        pass

    class SuiteCount(BaseModel):
        saved_suite_count: int

    async def count_suites(payload, context):
        return SuiteCount(
            saved_suite_count=await EvalSet.objects.filter(project=context.project).acount()
        )

    def register_quality(registry):
        registry.register(
            ToolDefinition(
                name="count_quality_suites",
                title="Count suites",
                description="Count saved evaluation suites.",
                input_model=NoInputs,
                output_model=SuiteCount,
                read_only=True,
                required_scopes=frozenset({"overmind:read"}),
                idempotent=True,
                open_world=False,
                cost_class="free",
                async_mode="sync",
            ),
            count_suites,
        )

    ctx = mcp_context()
    EvalSet.objects.create(project=ctx.project, name="Support")
    catalog = ToolCatalog()
    catalog.register_group("platform", register_catalogue_tools)
    catalog.register_group("quality", register_quality)
    call = async_to_sync(catalog.call)
    found = call("search_platform_tools", {"domain": "quality", "query": "saved_suite_count"}, ctx)
    (row,) = found.structuredContent["tools"]
    result = call(row["invoke"]["tool"], {}, ctx)
    assert result.structuredContent == {"saved_suite_count": 1}


def test_exact_contract_is_reconstructible_from_multiple_schema_pages():
    ctx = mcp_context()
    arguments = {"tool_id": "native:read_project_records"}
    entire = search(ctx, **arguments)["tools"][0]["input_schema"]
    cursor = 0
    chunks = []
    while cursor is not None:
        (entry,) = search(ctx, **arguments, schema_path="/input_schema", schema_offset=cursor)[
            "tools"
        ]
        chunks.append(entry["schema_chunk"])
        cursor = entry["next_schema_offset"]
    assert len(chunks) > 1 and json.loads("".join(chunks)) == entire


def test_entity_bound_context_survives_rewording_and_rechecks_source_access():
    ctx = mcp_context()
    dataset = frozen_dataset(ctx.project, name="Original capture")
    ref = f"cell:{dataset.active_cell.pk}"

    def request(key, text, sources=()):
        return tasks.submit_request(
            ctx.project, ctx.user, text=text, request_key=key, sources=sources
        )

    first = request("first", "Inspect recurring failures", [ref])
    second = request("second", "Assess the quality of these cases", [ref])
    for task in (first, second):
        assert ref in {row["reference"] for row in runtime.packet(task)["prior_artifacts"]}
    assert not runtime.packet(request("unrelated", first.objective))["prior_artifacts"]
    second.grant = {**second.grant, "operations": ["inspect_workload"]}
    assert not runtime.packet(second)["prior_artifacts"]
    assignment(project=ctx.project, user=ctx.user, sealed_cells=[dataset.active_cell.pk])
    first.refresh_from_db()
    assert not runtime.packet(first)["prior_artifacts"]
    with pytest.raises(InputValidationError):
        request("sealed", "Read cases", [ref])


def test_memory_keeps_independent_trigger_subscriptions_separate():
    ctx = mcp_context()
    cell = frozen_dataset(ctx.project).active_cell
    schedule, incident = [
        triggers.create(
            ctx.project,
            ctx.user,
            name=name,
            source="webhook",
            objective="Audit product data",
            request_key=name,
        )
        for name in ("schedule", "incident")
    ]

    def fire(subscription, event):
        return triggers.admit(triggers.receive(subscription, event, {}).pk).task

    original = fire(schedule, "one")
    run = AgentRun.objects.create(task=original, step=1, lease_until=original.deadline)
    AgentAction.objects.create(
        run=run,
        operation="capture_selection",
        state="succeeded",
        result={"state": "captured", "cell": str(cell.pk)},
    )
    original.state, original.completed_at = "succeeded", timezone.now()
    original.save(update_fields=["state", "completed_at"])
    assert not runtime.packet(fire(incident, "one"))["prior_artifacts"]
    assert not runtime.packet(fire(schedule, "two"))["prior_artifacts"]


def test_role_or_goal_similarity_cannot_recall_unbound_nested_work():
    ctx = mcp_context()
    cell = frozen_dataset(ctx.project).active_cell
    root = tasks.submit_request(ctx.project, ctx.user, text="Improve quality", request_key="first")
    agents = [
        ManagedAgent.objects.create(
            project=ctx.project,
            created_by=ctx.user,
            name=name,
            goal=name,
            request_key=name,
            fingerprint=name,
        )
        for name in ("Analyst", "Data")
    ]

    def child(parent, bot, key):
        return admit_assignment(
            parent,
            assignment_definition(
                parent,
                bot,
                key=key,
                brief=bot.name,
                decision_allowance=12 if bot == agents[0] else 4,
                max_children=1 if bot == agents[0] else 0,
            ),
        )

    analyst = child(root, agents[0], "first-analyst")
    data = child(analyst, agents[1], "first-data")
    run = AgentRun.objects.create(task=data, step=1, lease_until=data.deadline)
    AgentAction.objects.create(
        run=run,
        operation="capture_selection",
        state="succeeded",
        result={"state": "captured", "cell": str(cell.pk)},
    )
    AgentTask.objects.filter(pk__in=[root.pk, analyst.pk, data.pk]).update(
        state="succeeded",
        completed_at=timezone.now(),
        result={"outputs": {"artifact": [f"cell:{cell.pk}"]}},
    )
    second = tasks.submit_request(ctx.project, ctx.user, text=root.objective, request_key="second")
    assert not runtime.packet(second)["prior_artifacts"]
    assert not runtime.packet(child(second, agents[0], "next-analyst"))["prior_artifacts"]
    assert not runtime.packet(child(second, agents[1], "next-data"))["prior_artifacts"]


def test_catalogue_distinguishes_the_selected_version_from_the_latest_cell():
    ctx = mcp_context()
    dataset = frozen_dataset(ctx.project, name="Versioned")
    source = dataset.active_cell
    newer = import_version(
        dataset, [{"source_row": 0, "input": "one", "output": "two"}], name="Development"
    )

    def read(**filters):
        result = call_tool(
            "read_project_operation",
            {
                "operation": "read_project_records",
                "parameters": {"reference": f"dataset:{dataset.pk}", **filters},
            },
            ctx,
        )
        assert not result.isError, result.structuredContent
        return result.structuredContent["result"]["records"][0]

    dataset.active_id = None
    dataset.save(update_fields=["active"])
    record = read()
    assert record["source_version"]["reference"] == f"cell:{source.pk}"
    assert record["active_version"] == {
        "reference": f"cell:{newer.pk}",
        "title": newer.title,
        "rows": 1,
        "fingerprint": newer.fingerprint,
    }
    dataset.active_id = source.pk
    dataset.save(update_fields=["active"])
    record = read()
    assert (
        record["active_version"]["reference"]
        == record["related"]["active_id"]
        == f"cell:{source.pk}"
    )
    assert record["active_version"]["rows"] == source.rows
    assert "active_version" not in read(fields=["name"])


def test_record_relationship_can_be_followed_and_foreign_targets_are_hidden():
    ctx = mcp_context()
    feature = Capability.objects.create(project=ctx.project, name="Product", slug="product")
    local = EvalSet.objects.create(project=ctx.project, name="Quality", capability=feature)
    other = mcp_context()
    foreign = EvalSet.objects.create(project=other.project, name="Other", capability=feature)

    def read(context, reference):
        result = call_tool(
            "read_project_operation",
            {"operation": "read_project_records", "parameters": {"reference": reference}},
            context,
        )
        assert not result.isError, result.structuredContent
        return result.structuredContent["result"]["records"][0]

    record = read(ctx, f"evaluation_set:{local.pk}")
    target = read(ctx, record["related"]["capability_id"])
    assert target["id"] == str(feature.pk) and target["facts"]["name"] == "Product"
    other_record = read(other, f"evaluation_set:{foreign.pk}")
    assert other_record["related"] == {} and "capability_id" not in other_record["facts"]
    task = tasks.submit_request(ctx.project, ctx.user, text="Find a suite", request_key="suites")
    descriptor = next(
        op for op in runtime.packet(task)["operations"] if op["name"] == "read_project_records"
    )
    assert "training_run" in descriptor["constraints"]["kind"]["enum"]


def test_successful_compacted_handoff_keeps_a_reopenable_source():
    action = "ab042269-4c3a-46fd-8d85-933a72ceff91"
    item = {
        "id": "4d87c3c9-921e-4484-8365-720ad5d01884",
        "state": "succeeded",
        "result": {"summary": "Long source finding. " * 500, "evidence": [f"action:{action}"]},
    }
    context = {
        "objective": "Verify the source.",
        "operations": [{"name": "inspect_receipt", "required": ["action"]}],
        "predecessors": [item],
        "messages": [{"text": "Prior context " * 300}],
        "actions": [],
    }
    for budget in (1800, 3000, 7200):
        packet = observations.packet(context, budget)
        assert packet["predecessors"][0]["result"]["evidence"] == [f"action:{action}"]
        assert observations.size(packet) <= budget


def test_dataset_query_receipt_rechecks_source_visibility_before_returning_rows(fake_llm):
    ctx = mcp_context()
    dataset = frozen_dataset(ctx.project, name="Scored examples")
    task = tasks.submit_request(
        ctx.project, ctx.user, text="Count rows", request_key="query-reopen"
    )
    record_plan(task)
    cell = dataset.active_cell.pk
    select_operation(fake_llm, task, "query_dataset_version")
    reply(
        fake_llm,
        operation="query_dataset_version",
        parameters={"cell": str(cell), "sql": "SELECT COUNT(*) AS examples FROM t"},
    )
    runtime.advance(task.pk)
    source = task.runs.latest("step").action
    result = call_tool(
        "read_project_operation",
        {"operation": "inspect_receipt", "parameters": {"action": str(source.pk), "limit": 1}},
        ctx,
    )
    assert result.structuredContent["result"]["page"]["rows"] == source.result["rows"]
    field_read = {
        "operation": "inspect_receipt",
        "parameters": {"action": str(source.pk), "value_path": "/rows/0/examples"},
    }
    exact = call_tool("read_project_operation", field_read, ctx)
    assert (
        json.loads(exact.structuredContent["result"]["value_chunk"])
        == source.result["rows"][0]["examples"]
    )
    (preview,) = tasks.describe_task(task)["result"]["data_cells"]
    assert (preview["dataset"], preview["cell"]) == (str(dataset.pk), str(cell))
    assignment(project=ctx.project, user=ctx.user, sealed_cells=[cell])
    hidden = call_tool(
        "read_project_operation",
        {"operation": "inspect_receipt", "parameters": {"action": str(source.pk)}},
        ctx,
    )
    assert hidden.isError
    assert call_tool("read_project_operation", field_read, ctx).isError
    assert "data_cells" not in tasks.describe_task(task)["result"]
    assert receipts.display(source, task) == {"unavailable": True}


def test_unique_visible_tool_name_opens_the_same_contract_as_its_catalogue_id():
    ctx = mcp_context()
    result = search(ctx, tool_id="query_dataset_version", surface="native")
    entry = result["tools"][0]
    assert entry["input_schema"] == search(ctx, tool_id=entry["id"])["tools"][0]["input_schema"]


@pytest.mark.parametrize("operation", ["search_tools", "describe_operation"])
def test_exact_lookup_exposes_invocation_arguments_in_first_packet(fake_llm, operation):
    ctx = mcp_context()
    bot = ManagedAgent.objects.create(
        project=ctx.project,
        created_by=ctx.user,
        name="Operator",
        goal="Run jobs",
        request_key="operator",
    )
    task = tasks.submit(
        bot, ctx.user, text="Inspect available evaluation inputs", request_key="schema"
    )
    select_operation(fake_llm, task, operation)
    reply(
        fake_llm,
        operation=operation,
        **(
            {"parameters": {"tool_id": "native:evaluate"}}
            if operation == "search_tools"
            else {"text": "native:evaluate"}
        ),
    )
    runtime.advance(task.pk)
    raw = task.runs.latest("step").action.result
    full = (raw["tools"][0] if operation == "search_tools" else raw)["input_schema"]
    normal = runtime.packet(task)["actions"][-1]["result"]
    assert (normal["tools"][0] if "tools" in normal else normal)["input_schema"] == full
    compacted = runtime.packet(task, limit=1800)
    assert observations.size(compacted) <= 1800
    result = compacted["actions"][-1]["result"]
    if "tools" in result:
        assert result["tools"][0]["input_schema"] == full
    else:
        assert result["required"] == full["required"]
        assert "models" in result["optional"]
        assert result["lookup"] == {"tool_id": "native:evaluate", "schema_path": "/input_schema"}


def test_compact_preparation_contract_preserves_named_column_types():
    ctx = mcp_context()
    bot = ManagedAgent.objects.create(
        project=ctx.project,
        created_by=ctx.user,
        name="Preparer",
        goal="Prepare data",
        request_key="preparer",
    )
    task = tasks.submit(bot, ctx.user, text="Prepare data", request_key="schema")
    descriptor = next(
        op for op in runtime.packet(task)["operations"] if op["name"] == "prepare_dataset"
    )
    starter = descriptor["constraints"]["python"]["examples"][0]
    assert "sys.argv[1]" in starter and "sys.argv[2]" in starter
    fields = descriptor["constraints"]["output_schema"]
    assert fields["minProperties"] == 1
    assert fields["examples"][0]["source_row"] == "integer"
    assert "array" in fields["additionalProperties"]["enum"]


def test_catalogue_excerpt_preserves_progress_under_recovery_packet_pressure():
    entry = {
        "id": "native:publish_evaluation_set",
        "schema_path": "/input_schema",
        "schema_offset": 64,
        "schema_chunk": '"case": ' * 48,
        "next_schema_offset": 448,
    }
    action = {
        "operation": "search_tools",
        "state": "succeeded",
        "id": "a" * 36,
        "result": {"tools": [entry]},
    }
    context = {
        "objective": "Read the evaluation criteria. " * 180,
        "finding_contract": {"description": "finding " * 65},
        "grant": {"context": "grant " * 58},
        "read_recovery": {
            "message": "Inspect the originating source. " * 8,
            "source_actions": ["a" * 36, "b" * 36],
        },
        "operations": [{"name": "search_tools"}, {"name": "inspect_receipt"}],
        "actions": [action],
        "predecessors": [
            {"id": "c" * 36, "state": "succeeded", "result": {"summary": "data " * 200}}
        ],
    }
    packet = observations.packet(context, 1800)
    assert observations.size(packet) <= 1800
    kept = packet["actions"][-1]["result"]["tools"][0]
    assert kept["schema_chunk"] and entry["schema_chunk"].startswith(kept["schema_chunk"])
    assert kept["next_schema_offset"] == entry["schema_offset"] + len(kept["schema_chunk"])


def test_inventory_matches_state_before_paging_and_rechecks_saved_members():
    ctx = mcp_context()
    caller = Caller(ctx.project, None)
    for i, status in enumerate(["current", "leftover", "leftover", "leftover"]):
        Capability.objects.create(
            project=ctx.project, name=f"scanner {i}", slug=f"cap-{i}", status=status
        )
    other = mcp_context()
    Capability.objects.create(
        project=other.project, name="foreign", slug="foreign", status="leftover"
    )

    def read(**args):
        return platform_operations.execute(
            "read_project_records", caller, {"kind": "capability", **args}
        )

    args = {"states": ["leftover"], "fields": ["name", "status"], "limit": 2}
    first = read(**args)
    second = read(**args, after_id=first["next_after_id"])
    assert first["total"] == second["total"] == 3
    assert first["state_counts"] == {"leftover": 3}
    members = first["records"] + second["records"]
    assert {r["facts"]["name"] for r in members} == {"scanner 1", "scanner 2", "scanner 3"}
    assert all(set(r["facts"]) == {"name", "status"} for r in members)
    assert (
        read(states=["leftover"], fields=["id", "name", "state"], limit=2)["records"]
        == first["records"]
    )
    assert read(fields=["id"], limit=1)["records"][0]["facts"] == {}
    partially_readable = read(fields=["name", "project__name"], limit=1)
    assert partially_readable["unavailable_fields"] == ["project__name"]
    assert set(partially_readable["records"][0]["facts"]) == {"name"}
    assert second["next_after_id"] is None
    assert read(exclude_states=["leftover"])["total"] == 1
    assert read(limit=1)["state_counts"] == {"current": 1, "leftover": 3}
    for invalid in ({"states": ["invented"]}, {"fields": ["project__name"]}):
        with pytest.raises(InputValidationError):
            read(**invalid)


def test_record_receipt_continues_within_original_page_and_rechecks_the_source_cursor(fake_llm):
    ctx = mcp_context()
    task = tasks.submit_request(
        ctx.project, ctx.user, text="Inspect current records", request_key="audit-page"
    )
    record_plan(task)
    for index in range(3):
        Capability.objects.create(project=ctx.project, name=str(index), slug=f"cap-{index}")
    select_operation(fake_llm, task, "read_project_records")
    reply(
        fake_llm,
        operation="read_project_records",
        parameters={"kind": "capability", "states": ["current"], "limit": 2},
    )
    runtime.advance(task.pk)
    source = task.runs.latest("step").action
    caller = Caller(ctx.project, task.event.created_at, task=task)

    def reopen(offset):
        return platform_operations.execute(
            "inspect_receipt", caller, {"action": str(source.pk), "offset": offset, "limit": 1}
        )["page"]

    first = reopen(0)
    second = reopen(first["next_receipt_offset"])
    assert [first["records"][0], second["records"][0]] == source.result["records"]
    assert (
        first["next_after_id"] == second["records"][0]["id"]
        and second["next_receipt_offset"] is None
    )
    Capability.objects.filter(pk=first["next_after_id"]).update(status="leftover")
    changed = reopen(1)
    assert changed["records"] == [] and changed["next_after_id"] is None
    assert changed["total"] == 2 and changed["next_offset"] == 1


def test_failed_parent_inspection_preserves_only_current_source_backed_citations(fake_llm):
    ctx = mcp_context(["read", "write"])
    parent = tasks.submit_request(
        ctx.project, ctx.user, text="Audit active records", request_key="audit"
    )
    bot = ManagedAgent.objects.create(
        project=ctx.project,
        created_by=ctx.user,
        name="Auditor",
        goal="Inspect records",
        request_key="audit",
    )
    child = admit_assignment(parent, assignment_definition(parent, bot, key="audit", brief="Audit"))
    member = Capability.objects.create(project=ctx.project, name="Verified member", slug="one")
    select_operation(fake_llm, child, "read_project_records")
    reply(
        fake_llm,
        operation="read_project_records",
        parameters={"kind": "capability", "states": ["current"], "fields": ["status", "name"]},
    )
    runtime.advance(child.pk)
    source = child.runs.latest("step").action
    select_operation(fake_llm, child, "report_gap")
    reply(
        fake_llm,
        operation="report_gap",
        text="One member verified. Another partition is unavailable.",
        record_ids=[str(member.pk), str(bot.pk)],
        evidence_actions=[str(source.pk)],
    )
    runtime.advance(child.pk)
    select_operation(fake_llm, parent, "report_missing_input")
    reply(fake_llm, operation="report_missing_input", text="Coverage is incomplete.")
    runtime.advance(parent.pk)

    def inspect():
        receipt = call_tool("overmind_task", {"operation": "inspect", "task": str(parent.pk)}, ctx)
        assert not receipt.isError, receipt.structuredContent
        return receipt.structuredContent["task"]

    root = inspect()
    assert root["state"] == "failed"
    handoff = root["result"]["child_results"][0]["result"]
    assert handoff["summary"] == child.runs.latest("step").action.result["summary"]
    (finding,) = handoff["cited_records"]
    assert (finding["action"], finding["id"], finding["facts"]) == (
        str(source.pk),
        str(member.pk),
        {"status": "current", "name": "Verified member"},
    )
    member.status = "leftover"
    member.save(update_fields=["status"])
    stale = inspect()["result"]["child_results"][0]["result"]
    assert "summary" not in stale and "cited_records" not in stale
    assert stale["sources"][0]["evidence"]["total"] == 0
    parent.grant = {**parent.grant, "operations": ["inspect_receipt"]}
    parent.save(update_fields=["grant"])
    assert "child_results" not in inspect()["result"]


def test_native_registry_extension_uses_exact_selected_contract_and_retained_transport(fake_llm):
    class CountInput(Arguments):
        minimum: int = Field(default=0, ge=0)

    class CountOutput(Result):
        count: int

    operation = Operation(
        name="count_saved_suites",
        description="Count saved evaluation suites",
        arguments=CountInput,
        result=CountOutput,
        handler=lambda caller, args: {
            "count": EvalSet.objects.filter(project=caller.project).count()
        },
    )
    platform_operations.OPERATIONS[operation.name] = operation
    platform_operations.DOMAINS[operation.name] = "platform"
    try:
        ctx = mcp_context()
        EvalSet.objects.create(project=ctx.project, name="Quality")
        task = tasks.submit_request(
            ctx.project, ctx.user, text="Count the saved suites", request_key="extension"
        )
        record_plan(task)
        select_operation(fake_llm, task, operation.name)
        select_operation(fake_llm, task, operation.name)
        reply(fake_llm, operation=operation.name)
        runtime.advance(task.pk)
        run = task.runs.latest("step")
        assert run.action.result == {"count": 1} and run.action.state == "succeeded"
        assert run.packet["decision_contract"]["tools"] == fake_llm.requests[-1].body["tools"]
        assert (
            run.action.dispatch_snapshot["decision_contract_fingerprint"]
            == run.packet["decision_contract"]["fingerprint"]
        )
        assert task.runs.count() == 2
        assert run.action.arguments["validated_parameters"] == {"minimum": 0}
    finally:
        del platform_operations.OPERATIONS[operation.name]
        del platform_operations.DOMAINS[operation.name]


def test_strict_map_transport_preserves_native_keys_values_and_nested_json():
    class MapInput(Arguments):
        columns: dict[Literal["label", "score"], Literal["string", "number"]]
        values: dict[str, JsonValue]

    operation = Operation(
        name="inspect_test_map",
        description="Inspect map values",
        arguments=MapInput,
        result=Result,
        handler=lambda caller, args: {},
    )
    platform_operations.OPERATIONS[operation.name] = operation
    try:
        contract = decision_contracts.retain([operation], "Inspect typed values")
        response = decision_response(
            operation=operation.name,
            parameters={
                "columns": {"label": "string"},
                "values": {"null": None, "object": {}, "array": [], "nested": [{"answer": True}]},
            },
        )
        canonical = decision_contracts.decode(contract, response)
        assert canonical["calls"][0]["parameters"]["values"] == {
            "null": None,
            "object": {},
            "array": [],
            "nested": [{"answer": True}],
        }
        assert "absent" not in canonical["calls"][0]["parameters"]["values"]
        for replacement in (
            '{"unknown":"string"}',
            '{"label":"boolean"}',
            '{"label":"string","label":"number"}',
        ):
            invalid = deepcopy(response)
            invalid["tool_calls"][0]["function"]["arguments"] = (
                '{"values":{},"columns":' + replacement + "}"
            )
            with pytest.raises(decision_contracts.InvalidDecisionError):
                decision_contracts.decode(contract, invalid)
        del platform_operations.OPERATIONS[operation.name]
        assert decision_contracts.decode(contract, response) == canonical
    finally:
        platform_operations.OPERATIONS.pop(operation.name, None)


@pytest.mark.parametrize("change", ["removed", "changed", "unrelated"])
def test_answered_invocation_rechecks_only_its_current_operation(fake_llm, change):
    operation = platform_operations.OPERATIONS["inspect_deployments"]
    ctx = mcp_context()
    task = tasks.submit_request(ctx.project, ctx.user, text="Inspect", request_key="selected")
    record_plan(task)
    select_operation(fake_llm, task, operation.name)
    run = runtime.claim(task.pk)
    assert runtime.mark_calling(run)
    assert runtime.accept(run, decision_response(operation=operation.name), {})

    class ChangedArguments(operation.arguments):
        days: int = Field(default=1, ge=1, le=2)

    try:
        if change == "removed":
            del platform_operations.OPERATIONS[operation.name]
        elif change == "changed":
            platform_operations.OPERATIONS[operation.name] = replace(
                operation, arguments=ChangedArguments
            )
        else:
            platform_operations.OPERATIONS["inspect_other_deployments"] = replace(
                operation, name="inspect_other_deployments"
            )
        runtime.apply(run)
        reconciliation.reconcile(run.pk)
        reconciliation.reconcile(run.pk)
        run.refresh_from_db()
        assert run.state == "accepted" and task.runs.count() == 2
        assert len(fake_llm.requests) == 1
        assert run.action.state == ("succeeded" if change == "unrelated" else "failed")
        if change != "unrelated":
            assert "deployments" not in run.action.result and not run.action.native_state
    finally:
        platform_operations.OPERATIONS[operation.name] = operation
        platform_operations.OPERATIONS.pop("inspect_other_deployments", None)
