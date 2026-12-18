import json
from unittest.mock import patch
from uuid import uuid4

import pytest
from agent_fixtures import admit_assignment, assignment_definition, select_operation
from conftest import import_version
from django.utils import timezone
from factories import make_capability, make_matrix_row, make_span
from mcp_fixtures import call_tool, mcp_context
from test_agent_orchestration import reply
from test_research_team import assignment

from collector import seed_trace_rows
from overbae.core.errors import DatasetError, InputValidationError
from overbae.innermind import generation, runs
from overbae.models import Dataset, EvalRun, ManagedAgent, ResearchAction, ResearchEvent
from overbae.services import (
    context_graph,
    otel_collector,
    platform_operations,
    research_catalogue,
    trace_models,
)
from overbae.services.agents import findings, outcomes, product_comparisons, runtime, tasks
from overbae.services.datasets import imports, land, partition_plans, rows
from overbae.services.platform_operations import evaluation_jobs, execute, lifecycle
from overbae.services.platform_operations.contracts import Caller
from overbae.tasks.innermind import generate_row

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("state-machines")]


@pytest.mark.parametrize(
    "served_challenger", ["example/challenger", "example/challenger-2026-12-01", None]
)
def test_native_comparison_freezes_observed_sessions_without_creating_an_automation(
    fake_llm, trace_collector, served_challenger
):
    fake_llm.extra_models.append("example/challenger")
    context = mcp_context(["read", "write"])
    user, project = context.user, context.project
    capability = make_capability(project, with_set=True)
    capability.active_eval_set.rows.set(
        [
            make_matrix_row(
                project,
                name="Constant score",
                capability=capability,
                type="deterministic",
                source="def evaluate(span):\n    return 1.0\n",
            )
        ]
    )
    traces = [uuid4().hex for _ in range(4)]
    now = int(timezone.now().timestamp() * 1e9)
    for index, trace in enumerate(traces):
        wrapper = make_span(
            project,
            trace_id=trace,
            capability=capability,
            name="Product request",
            service_name="product",
            span_type="entry_point",
            start_ns=now + index - 1,
            attributes={
                "overmind.input.data": json.dumps({"question": index}),
                "overmind.output.data": json.dumps({"answer": index}),
            },
        )
        make_span(
            project,
            trace_id=trace,
            capability=capability,
            name="answer",
            span_type="llm_call",
            parent_span_id=wrapper.span_id,
            service_name="product",
            start_ns=now + index,
            attributes={
                "overmind.unit_kind": "turn",
                "overmind.capability.id": str(capability.pk),
                "gen_ai.request.model": "route",
                "gen_ai.response.model": "openai/gpt-5-mini",
                "gen_ai.conversation.id": f"session-{index}",
                "gen_ai.input.messages": json.dumps(
                    [{"role": "user", "parts": [{"type": "text", "content": str(index)}]}]
                ),
                "gen_ai.output.messages": json.dumps(
                    [{"role": "assistant", "parts": [{"type": "text", "content": str(index)}]}]
                ),
            },
        )
    seed_trace_rows(project)
    dataset = Dataset.objects.create(project=project, name="Product cases")
    land.land_traces(dataset, {"trace_ids": traces})
    dataset.refresh_from_db()
    labelled = import_version(
        dataset,
        [
            {
                **row.extra,
                "input": row.input,
                "expected_output": f"Reference {row.index}",
            }
            for row in rows.iter_rows(dataset.active_cell)
        ],
    )
    with patch("overbae.tasks.data_partitions.build_plan.delay"):
        plan = partition_plans.request_plan(
            project,
            name="Held out",
            request_key="holdout",
            source_cell=labelled,
            recipe={"seed": 5, "fractions": {"train": 0.5, "calibration": 0.5}},
        )
    partition_plans.build(plan.pk)
    plan.refresh_from_db()
    assert plan.state == "completed", plan.error
    member = plan.members.get(role="calibration")
    bot = ManagedAgent.objects.create(
        project=project,
        created_by=user,
        name="Evaluator",
        goal="Verify product changes",
        request_key="eval",
        fingerprint="e" * 64,
    )
    task = tasks.admit(
        project,
        user,
        agent=bot,
        source="chat",
        event_key="proposal",
        objective="Propose a scoped comparison",
        payload={},
        chat=tasks.create_chat(project, user, "comparison-chat"),
    )
    select_operation(fake_llm, task, "inspect_workload")
    reply(
        fake_llm,
        operation="inspect_workload",
        parameters={"service": "product", "capability": str(capability.pk)},
    )
    runtime.advance(task.pk)
    source = task.runs.latest("step").action
    assert source.result["baseline_verified"], source.result
    checked = execute(
        "inspect_dataset_contract",
        Caller(project, timezone.now()),
        {"consumer": "model_eval", "cell": str(member.cell_id)},
    )
    assert checked["comparison_partition"]["eligible"]
    assert checked["comparison_partition"]["partition"] == str(plan.pk)
    cases = product_comparisons.observed_cases(member, source.retained["requests"])
    assert len(cases) == member.cell.rows > 0
    with pytest.raises(InputValidationError):
        product_comparisons.observed_cases(member, [])
    select_operation(fake_llm, task, "evaluate")
    reply(
        fake_llm,
        operation="evaluate",
        parameters={
            "name": "Product comparison",
            "output_tokens": 1536,
            "models": ["example/challenger", "openai/gpt-5-mini"],
            "max_items": member.cell.rows,
            "generation_strategy": "single_completion",
            "eval_set": str(capability.active_eval_set_id),
            "workload": str(source.pk),
            "cell": str(member.cell_id),
        },
    )
    runtime.advance(task.pk)
    action = task.runs.latest("step").action
    assert "plan" in action.result, action.result
    protocol = action.result["plan"]["product_protocol"]
    assert protocol["case_count"] == len(cases)
    assert protocol["generation_strategy"] == "single_completion"
    assert all(
        target["params"]["generation_strategy"] == "single_completion"
        for target in action.result["plan"]["request"]["targets"]
    )
    assert (
        protocol["incumbent"] == "openai/gpt-5-mini"
        and protocol["challenger"] == "example/challenger"
    )
    assert not task.decisions.exists() and not bot.workflows.exists()
    action.refresh_from_db()
    fake_llm.on(
        lambda req: not req.is_agent_turn,
        lambda req: {
            "content": "answer",
            "response_model": served_challenger if req.model == "example/challenger" else req.model,
        },
    )
    if served_challenger is None:
        fake_llm.fail(
            lambda req: req.model == "example/challenger",
            status=400,
            message="Candidate unavailable",
        )
    jobs = EvalRun.objects.filter(pk__in=action.result["runs"])
    assert jobs.count() == 2
    for job in jobs:
        assert runs.start(job.pk) == "generate"
    pending_rows, pending_scores = [], []
    for _ in range(10):
        if not jobs.exclude(status__in=EvalRun.TERMINAL).exists():
            break
        pending_rows.clear()
        pending_scores.clear()
        generation.dispatch(
            lambda row, token: pending_rows.append((row, token)),
            lambda run, token: pending_scores.append((run, token)),
        )
        for row, token in pending_rows:
            generate_row.apply(kwargs={"row_id": row}, task_id=token, throw=True)
        for run, token in pending_scores:
            runs.score(run, token)
    assert not jobs.exclude(status__in=EvalRun.TERMINAL).exists(), list(
        jobs.values("status", "scoring_task_id", "rows__state", "rows__error")
    )
    task.refresh_from_db()
    lifecycle.reconcile(action.pk)
    action.refresh_from_db()
    for job in jobs:
        response = call_tool(
            "read_project_operation",
            {
                "operation": "inspect_evaluation_scores",
                "parameters": {"run": f"eval_run:{job.pk}", "limit": 1},
            },
            context,
        )
        assert not response.isError
        page = response.structuredContent["result"]
        assert page["rows"][0]["score"] == (1.0 if job.is_baseline or served_challenger else None)
        assert page["next_offset"] == 1
        assert page["mode"] == "generate" and page["requested_model"] == job.resolved_model
        group = call_tool(
            "read_project_operation",
            {
                "operation": "inspect_evaluation_scores",
                "parameters": {"run": str(job.pk), "view": "group", "limit": 1},
            },
            context,
        )
        assert not group.isError, group.content
        snapshot = group.structuredContent["result"]
        assert snapshot["next_offset"] == 1 and len(snapshot["rows"]) == 1
        group_row = snapshot["rows"][0]
        assert group_row["row_index"] == page["rows"][0]["row_index"]
        arms = group_row["participants"]
        for participant in jobs:
            arm = arms[f"evaluation_run:{participant.pk}"]
            assert arm["score"] == (1.0 if participant.is_baseline or served_challenger else None)
            if participant.is_baseline or served_challenger:
                assert arm["served_models"] == [
                    participant.resolved_model if participant.is_baseline else served_challenger
                ]
        assert {p["criteria_fingerprint"] for p in snapshot["participants"]} == {
            page["criteria_fingerprint"]
        }
        grading = call_tool(
            "read_project_operation",
            {"operation": "inspect_evaluation_scores", "parameters": page["read_criteria"]},
            context,
        ).structuredContent["result"]
        assert grading["grading_criteria"] == job.matrix[:1]
        assert grading["criteria_fingerprint"] == page["criteria_fingerprint"]
        assert page["score_summary"]["rows"] == 2
        assert page["score_summary"]["scored"] == (2 if job.is_baseline or served_challenger else 0)
        assert page["score_summary"]["score"] == page["rows"][0]["score"]
        assert {p["reference"] for p in page["participants"]} == {
            f"evaluation_run:{participant.pk}" for participant in jobs
        }
        assert page["fingerprint"] == job.cell.fingerprint and page["group"] == str(job.group)
        served = page["rows"][0]["served_models"] or []
        assert (job.resolved_model if job.is_baseline else served_challenger) in served or (
            not job.is_baseline and not served_challenger and not any(served)
        )
        reopened = call_tool(
            "read_project_operation",
            {"operation": "read_project_records", "parameters": {"reference": page["reference"]}},
            context,
        )
        assert reopened.structuredContent["result"]["records"][0]["id"] == str(job.pk)
    assert all(
        row.metadata["context_checks"][0]["reserved_output_tokens"] == 1536
        for job in jobs
        for row in job.rows.all()
        if row.metadata.get("context_checks")
    )
    provider_calls = [req for req in fake_llm.requests if req.model == "example/challenger"]
    assert provider_calls and all(req.body["max_tokens"] == 1536 for req in provider_calls)
    caller = Caller(project, timezone.now(), task=task)
    if served_challenger:
        for job in jobs:
            reference = f"evaluation_run:{job.pk}"
            select_operation(fake_llm, task, "inspect_receipt")
            reply(
                fake_llm,
                operation="inspect_receipt",
                parameters={
                    "action": str(action.pk),
                    "output_reference": reference,
                },
            )
            runtime.advance(task.pk)
            inspection = task.runs.latest("step").action
            assert inspection.state == "succeeded", inspection.result
            assert inspection.result["page"]["run"] == str(job.pk)
            assert inspection.result["page"]["score"] == 1.0
            stamps = platform_operations.OPERATIONS["inspect_receipt"].inspection_stamps(
                inspection, inspection.result
            )
            assert set(stamps) == {reference}
            checked = evaluation_jobs.check_acceptance(
                caller,
                action,
                findings.OutputSelection(
                    validator="execution.completed.v1",
                    references=[reference],
                    validity="revalidate",
                ),
            )
            assert checked.status == "accepted" and checked.outputs == [reference], checked
            assert {item.reference: item.fingerprint for item in checked.source_stamps}[
                reference
            ] == stamps[reference]
        missing = evaluation_jobs.check_acceptance(
            caller,
            action,
            findings.OutputSelection(
                validator="execution.completed.v1",
                references=[f"evaluation_run:{uuid4()}"],
                validity="revalidate",
            ),
        )
        assert missing.status == "unavailable"
        checked_job = jobs.last()
        saved_summary = checked_job.summary
        saved_status = checked_job.status
        for incomplete in ("running", "partially_scored"):
            checked_job.status = "running" if incomplete == "running" else saved_status
            checked_job.summary = (
                {**saved_summary, "scored": 1}
                if incomplete == "partially_scored"
                else saved_summary
            )
            checked_job.save(update_fields=["status", "summary"])
            unavailable = evaluation_jobs.check_acceptance(
                caller,
                action,
                findings.OutputSelection(
                    validator="execution.completed.v1",
                    references=[f"evaluation_run:{checked_job.pk}"],
                    validity="revalidate",
                ),
            )
            assert unavailable.status == "unavailable", unavailable
        checked_job.status, checked_job.summary = saved_status, saved_summary
        checked_job.save(update_fields=["status", "summary"])
    select_operation(fake_llm, task, "inspect_receipt")
    reply(
        fake_llm,
        operation="inspect_receipt",
        parameters={
            "action": str(action.pk),
            "output_reference": f"action:{action.pk}",
        },
    )
    runtime.advance(task.pk)
    product_inspection = task.runs.latest("step").action
    assert product_inspection.state == (
        "succeeded" if served_challenger == "example/challenger" else "failed"
    ), product_inspection.result
    result = action.result["product_verdict"]
    if not served_challenger:
        assert not evaluation_jobs.outputs(action.result)
    assert result["verdict"] == "inconclusive"
    if served_challenger == "example/challenger":
        assert result.get("paired_cases") == len(cases), result
        assert result["mean_difference"] == 0
        historical = product_comparisons.historical_verdict(task, protocol["fingerprint"])
        page = call_tool(
            "read_project_operation",
            {
                "operation": "inspect_product_comparisons",
                "parameters": {"protocol": protocol["fingerprint"]},
            },
            context,
        )
        assert not page.isError, page
        history = page.structuredContent["result"]
        assert history["total"] == history["frozen_protocols"] == 1
        assert history["comparisons"][0]["product_verdict"] == result
        assert historical["basis"] == "prior_execution"
        assert historical["action"] == str(action.pk) and historical["paired_cases"] == len(cases)
    else:
        assert "paired_cases" not in result
    if served_challenger == "example/challenger":
        parameters = dict(action.arguments["parameters"])
        parameters["name"] = "Same comparison under a different display name"
        select_operation(fake_llm, task, "evaluate")
        reply(fake_llm, operation="evaluate", parameters=parameters)
        runtime.advance(task.pk)
        repeated = task.runs.latest("step").action
        assert repeated.result["group"] == action.result["group"]
        assert repeated.result["owner"] == str(action.pk)
        task.refresh_from_db()
        lifecycle.reconcile(repeated.pk)
        repeated.refresh_from_db()
        assert repeated.result["product_verdict"] == result
        accepted = evaluation_jobs.check_acceptance(
            caller,
            repeated,
            findings.OutputSelection(
                validator="product.comparison.v1",
                references=[f"action:{repeated.pk}"],
                validity="revalidate",
            ),
        )
        assert accepted.status == "accepted" and accepted.measurements == result, accepted
        parameters["replicate"] = 2
        select_operation(fake_llm, task, "evaluate")
        reply(fake_llm, operation="evaluate", parameters=parameters)
        runtime.advance(task.pk)
        assert task.runs.latest("step").action.result["group"] != action.result["group"]
    assert not task.invocations.exists()


def test_nested_helper_requires_a_delivery_link_to_identify_the_response_model(trace_collector):
    ctx = mcp_context()
    now = int(timezone.now().timestamp() * 1e9) - 1000000000
    for linked in (False, True):
        trace_id = uuid4().hex
        wrapper = make_span(
            ctx.project,
            trace_id=trace_id,
            name="Product",
            service_name="attribution",
            start_ns=now,
            attributes={"overmind.unit_kind": "turn"},
        )
        make_span(
            ctx.project,
            trace_id=trace_id,
            parent_span_id=wrapper.span_id,
            name="Helper",
            service_name="attribution",
            start_ns=now + 1,
            attributes={
                "gen_ai.response.model": "observed",
                "overmind.delivery": str(linked).lower(),
            },
        )
    seed_trace_rows(ctx.project)
    response = call_tool(
        "read_project_operation",
        {"operation": "inspect_workload", "parameters": {"service": "attribution"}},
        ctx,
    )
    assert not response.isError, response.structuredContent
    result = response.structuredContent["result"]
    assert result["requests_by_served_model"] == {"observed": 1}
    assert result["unknown_requests"] == 1
    assert not result["baseline_verified"]


@pytest.mark.parametrize(
    ("provider_model", "expected", "basis"),
    [("release-42", "release-42", "provider_response"), (None, "configured", "model_tag")],
)
def test_missing_parent_preserves_model_evidence_without_counting_a_product_request(
    trace_collector, provider_model, expected, basis
):
    ctx = mcp_context()
    trace_id, absent = uuid4().hex, uuid4().hex[:16]
    work, lead = assignment(project=ctx.project, user=ctx.user)
    root_id = absent if provider_model else uuid4().hex[:16]
    work.trace_context = {"traceparent": f"00-{trace_id}-{root_id}-01"}
    work.save(update_fields=["trace_context"])
    attributes = {"gen_ai.request.model": "configured", "research.assignment.id": str(work.pk)}
    attributes["unrelated_payload"] = "x" * 65536
    if provider_model:
        attributes["outputs"] = json.dumps(
            {"status": 200, "body": {"object": "response", "model": provider_model}}
        )
    make_span(
        ctx.project,
        trace_id=trace_id,
        parent_span_id=absent,
        name="app.inference",
        start_ns=int(timezone.now().timestamp() * 1e9) - 1000000000,
        span_type="llm_call",
        service_name="product",
        attributes=attributes,
    )
    seed_trace_rows(ctx.project)
    projection = otel_collector.list_trace_page(
        ctx.project.pk, filters={"trace_id": trace_id}, all_spans=True, workload_identity_only=True
    )["rows"][0]["span"]["attributes"]
    assert "unrelated_payload" not in projection
    assert projection["gen_ai.request.model"] == "configured"

    def read(operation, **parameters):
        response = call_tool(
            "read_project_operation", {"operation": operation, "parameters": parameters}, ctx
        )
        assert not response.isError, response.structuredContent
        return response.structuredContent["result"]

    workload = read("inspect_workload", service="product")
    assert (workload["trace_baseline_model"], workload["trace_baseline_basis"]) == (expected, basis)
    (stage_read,) = workload["baseline_evidence"]["stage_reads"]
    stage = read("inspect_workload", **stage_read)
    assert stage["stage"] == "app.inference" and stage["trace_baseline_model"] == expected
    assert workload["request_count"] == 0 and not workload["baseline_verified"]
    assert workload["tagged_traces_by_model"] == {expected: 1}
    detail = read("inspect_trace_evidence", trace_id=trace_id)
    assert detail["missing_parents"] == {absent: 1}
    assert [item["configured_model"] for item in detail["assignment_boundaries"]] == (
        [lead.model] if provider_model else []
    )
    assert workload["assignment_count"] == int(bool(provider_model))
    assert read("inspect_trace", trace_id=trace_id)["spans"][0]["model"] == expected


@pytest.mark.parametrize("mode", [EvalRun.Mode.RECORDED, EvalRun.Mode.PROVIDED])
def test_saved_scores_keep_output_origin_and_record_identity_across_readers(mode):
    ctx = mcp_context()
    dataset = Dataset.objects.create(project=ctx.project, name="Original cases")
    land.land_rows(dataset, [{"input": "a", "output": "b"}])
    dataset.refresh_from_db()
    run = EvalRun.objects.create(
        project=ctx.project,
        cell=dataset.active_cell,
        name="Original scores",
        mode=mode,
        model_name="import-label",
        request_key="original-scores",
    )
    run.rows.create(
        row_index=0,
        state="done",
        output="b",
        metadata={"served_models": ["unverified"], "steps": 1},
        score_error="No grader response",
    )

    def read(operation, **parameters):
        response = call_tool(
            "read_project_operation", {"operation": operation, "parameters": parameters}, ctx
        )
        assert not response.isError
        return response.structuredContent["result"]

    historical_ref = f"eval_run:{run.pk}"
    page = read("inspect_evaluation_scores", run=historical_ref)
    assert page["mode"] == mode and page["requested_model"] is None
    assert page["score_summary"] == {"rows": None, "scored": None, "score": None}
    assert page["rows"][0]["served_models"] is None and page["rows"][0]["score"] is None
    assert page["rows"][0]["score_error"] == "No grader response"
    assert (
        read("read_project_records", reference=historical_ref)["records"][0]["reference"]
        == page["reference"]
    )
    assert read("read_project_records", kind="evaluation_run", query="Original scores")["records"][
        0
    ]["id"] == str(run.pk)
    assert page["reference"] in {
        node["reference"] for node in read("resolve_resource", reference=historical_ref)["nodes"]
    }


def test_async_trace_reopens_a_finished_request_independently_of_the_assignment_root(
    trace_collector,
    fake_llm,
):
    ctx = mcp_context()
    work, lead = assignment(project=ctx.project, user=ctx.user)
    other, _ = assignment()
    scope = ResearchEvent.objects.create(
        assignment=work, kind="request_received", payload={"instructions": "inspect"}
    )
    foreign_scope = ResearchEvent.objects.create(
        assignment=other, kind="resumed", payload={"instructions": "another request"}
    )
    issuer = ResearchAction.objects.create(
        agent=lead,
        tool="model",
        request_key="decision-delivering-request",
        state="completed",
        completed_at=timezone.now(),
        result={"calls": [{"id": "verified", "function": {"name": "finish"}}]},
        usage={"served_model": "gpt-5.6-terra"},
    )
    for key, opening in (("verified", scope), ("unrelated", foreign_scope)):
        ResearchAction.objects.create(
            agent=lead,
            tool="finish",
            request_key=key,
            state="completed",
            completed_at=timezone.now(),
            result={
                "request": opening.pk,
                "outcome": "completed",
                "delivery": "answer",
                "summary": "Delivered answer",
            },
        )
    root = make_span(
        ctx.project,
        trace_id=uuid4().hex,
        name="assignment",
        service_name="research",
        start_ns=int(timezone.now().timestamp() * 1_000_000_000),
        attributes={"research.assignment.id": str(work.pk)},
    )
    work.trace_context = {"traceparent": f"00-{root.trace_id}-{root.span_id}-01"}
    work.save(update_fields=["trace_context"])
    seed_trace_rows(ctx.project)

    def outcomes():
        response = call_tool(
            "read_project_operation",
            {
                "operation": "inspect_trace_evidence",
                "parameters": {"trace_id": root.trace_id, "field": "request_outcomes"},
            },
            ctx,
        )
        assert not response.isError
        return response.structuredContent["result"]["request_outcomes"]

    (result,) = outcomes()
    assert result["request_event"] == scope.pk and result["outcome"] == "completed"
    assert result["delivery_model"] == {
        "status": "observed",
        "action": f"research_action:{issuer.pk}",
        "served_model": "openai/gpt-5.6-terra",
    }

    def workload():
        return call_tool(
            "read_project_operation",
            {"operation": "inspect_workload", "parameters": {"service": "research", "days": 7}},
            ctx,
        ).structuredContent["result"]

    native = call_tool(
        "read_project_operation",
        {
            "operation": "inspect_workload",
            "parameters": {"service": "overmind-research", "view": "completed_requests"},
        },
        ctx,
    ).structuredContent["result"]
    attached = call_tool(
        "read_project_operation",
        {
            "operation": "inspect_workload",
            "parameters": {
                "service": "overmind-research",
                "view": "completed_requests",
                "include_tool_outcomes": True,
            },
        },
        ctx,
    )
    (linked_delivery,) = attached.structuredContent["result"]["request_outcomes"]
    assert any(
        "research_action:" + receipt["receipt"] == linked_delivery["action"]
        and receipt["tool"] == "finish"
        for receipt in linked_delivery["issuing_call_tool_outcomes"]
    )
    (delivery,) = native["request_outcomes"]
    locator = delivery["read"].copy()
    native_op = locator.pop("operation")
    reopened = call_tool(
        "read_project_operation", {"operation": native_op, "parameters": locator}, ctx
    ).structuredContent["result"]["request_outcomes"]
    assert reopened == [result]
    page = workload()
    assert "read_attribution" not in page
    attribution_link = native["read_attribution"].copy()
    attribution_operation = attribution_link.pop("operation")
    attributed = call_tool(
        "read_project_operation",
        {"operation": attribution_operation, "parameters": attribution_link},
        ctx,
    )
    assert attributed.structuredContent["result"]["delivery_attribution"]["completed_requests"] == 1
    (listed,) = page["request_outcomes"]
    assert listed.pop("read") == {
        "operation": "inspect_trace_evidence",
        "trace_id": root.trace_id,
        "field": "request_outcomes",
        "completion": result["action"].removeprefix("research_action:"),
    }
    assert listed == {k: v for k, v in result.items() if k not in {"input", "output"}}
    assert (result["input"], result["output"]) == ("inspect", "Delivered answer")
    second = ResearchAction.objects.create(
        agent=lead,
        tool="finish",
        request_key="second",
        state="completed",
        completed_at=timezone.now(),
        result={
            "request": scope.pk,
            "outcome": "completed",
            "delivery": "answer",
            "summary": "Second answer",
        },
    )
    aggregate = call_tool(
        "read_project_operation",
        {
            "operation": "inspect_workload",
            "parameters": {"service": "overmind-research", "view": "delivery_attribution"},
        },
        ctx,
    ).structuredContent["result"]["delivery_attribution"]
    assert aggregate == {
        "completed_requests": 2,
        "by_attribution": {"observed": 1, "unknown": 1},
        "by_served_model": {"openai/gpt-5.6-terra": 1},
    }
    unlinked = workload()["request_outcomes"][-1]
    assert unlinked["delivery_model"] == {"status": "unknown", "served_model": None}
    exact = unlinked["read"].copy()
    op = exact.pop("operation")
    exact_page = call_tool("read_project_operation", {"operation": op, "parameters": exact}, ctx)
    assert [r["action"] for r in exact_page.structuredContent["result"]["request_outcomes"]] == [
        f"research_action:{second.pk}"
    ]
    bot = ManagedAgent.objects.create(
        project=ctx.project,
        created_by=ctx.user,
        name="Reader",
        goal="Retain requests",
        request_key="reader",
    )
    task = tasks.submit(
        bot, ctx.user, text="Retain the observed cases", request_key="recorded-cases"
    )
    select_operation(fake_llm, task, "inspect_trace_evidence")
    reply(
        fake_llm,
        operation="inspect_trace_evidence",
        parameters={"trace_id": root.trace_id, "field": "request_outcomes"},
    )
    runtime.advance(task.pk)
    source = task.runs.latest("step").action
    select_operation(fake_llm, task, "inspect_receipt")
    reply(
        fake_llm,
        operation="inspect_receipt",
        parameters={"action": source.result["selection"], "offset": 1, "limit": 1},
    )
    runtime.advance(task.pk)
    wrapper = task.runs.latest("step").action
    select_operation(fake_llm, task, "capture_selection")
    reply(
        fake_llm,
        operation="capture_selection",
        parameters={"selection": str(wrapper.pk)},
    )
    with patch("overbae.tasks.datasets.land.apply_async"):
        runtime.advance(task.pk)
    capture = task.runs.latest("step").action
    dataset = Dataset.objects.get(pk=capture.result["dataset"])
    landing = dataset.import_run
    imports.execute(str(landing.pk), landing.inputs)
    dataset.refresh_from_db()
    landing.refresh_from_db()
    assert landing.state == "complete", (landing.error, landing.failure_code)
    assert dataset.active_cell.rows == 1
    saved = rows.sample_records(dataset, 1)[0]
    assert (saved["input"], saved["output"], saved["action"]) == (
        "inspect",
        "Second answer",
        f"research_action:{second.pk}",
    )

    assert result["trace_id"] == root.trace_id and page["request_count"] == 0
    work.result = {"selection_locked": True}
    work.save(update_fields=["result"])
    assert outcomes() == []
    assert workload()["request_outcomes"] == []
    with pytest.raises(DatasetError, match="no longer authorized"):
        imports.require_owner(landing)


@pytest.mark.parametrize("scored,complete", [(0, False), (1, False), (2, True)])
def test_execution_evidence_requires_every_participant_to_score_the_case_set(scored, complete):
    result = {
        "state": "completed",
        "runs": ["first", "second"],
        "jobs": [
            {"rows": 2, "scored": 2, "score": 0.5},
            {"rows": 2, "scored": scored, "score": 0.25 if scored else None},
        ],
    }
    assert bool(evaluation_jobs.outputs(result)) is complete


@pytest.mark.parametrize("cancel_owner", [False, True])
def test_sibling_evaluators_share_dispatch_under_canonical_authority(fake_llm, cancel_owner):
    context = mcp_context()
    project, user = context.project, context.user
    capability = make_capability(project, with_set=True)
    dataset = Dataset.objects.create(project=project, name="Recorded cases")
    land.land_rows(
        dataset, [{"input": "question", "output": "answer", "expected_output": "answer"}]
    )
    root = tasks.submit_request(project, user, text="Assess recorded cases", request_key="shared")
    children = []
    for name in ("Reliability evaluator", "Quality evaluator"):
        bot = ManagedAgent.objects.create(
            project=project,
            created_by=user,
            name=name,
            goal="Evaluate recorded replies",
            request_key=name,
        )
        children.append(
            admit_assignment(
                root,
                assignment_definition(
                    root, bot, key=f"evaluator{len(children)}", brief="Grade the cases"
                ),
            )
        )
    for child in children:
        select_operation(fake_llm, child, "evaluate")
        reply(
            fake_llm,
            operation="evaluate",
            parameters={
                "name": child.agent.name,
                "cell": str(dataset.active_cell.pk),
                "eval_set": str(capability.active_eval_set_id),
                "max_items": 1,
            },
        )
        runtime.advance(child.pk)
        child.refresh_from_db()
        assert lifecycle.waiting(child), child.runs.latest("step").action.result
    job = EvalRun.objects.get(project=project)
    first, last = children if cancel_owner else reversed(children)
    tasks.stop_task(first)
    lifecycle.reconcile_due()
    job.refresh_from_db()
    assert (job.status == EvalRun.Status.CANCELLED) == cancel_owner
    tasks.stop_task(last)
    lifecycle.reconcile_due()
    job.refresh_from_db()
    assert job.status == EvalRun.Status.CANCELLED


def test_workload_resolves_provider_for_one_role_and_operation():
    ctx = mcp_context(["read"])
    work, lead = assignment(project=ctx.project, user=ctx.user)
    for tool, model in (
        ("model", "gpt-5.6-terra"),
        ("model", "openai/gpt-5.6-terra"),
        ("review_model", "different-reviewer"),
        ("model", None),
    ):
        ResearchAction.objects.create(
            agent=lead,
            request_key=str(uuid4()),
            tool=tool,
            fingerprint="a" * 64,
            state="completed",
            completed_at=timezone.now(),
            usage={"served_model": model} if model else {},
            trace_context={"traceparent": f"00-{uuid4().hex}-{uuid4().hex[:16]}-01"},
        )
    catalogue = call_tool(
        "read_project_operation",
        {
            "operation": "inspect_workload",
            "parameters": {"service": "overmind-research", "include_tool_outcomes": True},
        },
        ctx,
    )
    scopes = {
        s["action_tool"]: s for s in catalogue.structuredContent["result"]["model_call_scopes"]
    }
    assert scopes["model"]["role"] == lead.role
    assert scopes["model"]["routing"]["purpose"] == "primary research agent decisions"
    assert "new_assignment_model" not in scopes["review_model"]["routing"]
    result = call_tool(
        "read_project_operation",
        {
            "operation": "inspect_workload",
            "parameters": {
                "service": "overmind-research",
                "role": lead.role,
                "action_tool": "model",
            },
        },
        ctx,
    )
    assert not result.isError, result.structuredContent
    receipt = result.structuredContent["result"]
    assert receipt["served_model_attempts"] == {"openai/gpt-5.6-terra": 2}
    assert receipt["trace_baseline_model"] == "openai/gpt-5.6-terra"
    assert receipt["unknown_served_model_calls"] == 1
    assert receipt["baseline_evidence"]["trace_linked_calls"] == 2
    assert receipt["routing"]["new_assignment_model"] == receipt["trace_baseline_model"]
    assert receipt["routing"]["matches_observed_model"] is True
    mixed = call_tool(
        "read_project_operation",
        {
            "operation": "inspect_workload",
            "parameters": {
                "service": "overmind-research",
                "role": lead.role,
                "action_tool": "model",
                "view": "completed_requests",
            },
        },
        ctx,
    )
    assert mixed.isError and "view=overview" in mixed.content[0].text


@pytest.mark.parametrize("observed,matched", [(None, None), ("another/provider", False)])
def test_live_route_never_supplies_missing_or_conflicting_serving_evidence(observed, matched):
    ctx = mcp_context(["read"])
    _, lead = assignment(project=ctx.project, user=ctx.user)
    ResearchAction.objects.create(
        agent=lead,
        request_key="different-route",
        tool="model",
        fingerprint="a" * 64,
        state="completed",
        completed_at=timezone.now(),
        usage={"served_model": observed} if observed else {},
    )
    receipt = call_tool(
        "read_project_operation",
        {
            "operation": "inspect_workload",
            "parameters": {
                "service": "overmind-research",
                "role": lead.role,
                "action_tool": "model",
            },
        },
        ctx,
    ).structuredContent["result"]
    assert receipt["routing"]["matches_observed_model"] is matched
    assert receipt["trace_baseline_model"] == observed
    assert receipt["incumbent"]["unattributed_calls"] == int(observed is None)


def test_scoped_cases_reproduce_the_exact_request_and_check_project_access():
    ctx = mcp_context(["read"])
    work, lead = assignment(project=ctx.project, user=ctx.user)
    messages = [{"role": "user", "content": "Check my next action."}]
    tools = research_catalogue.definitions(lead)
    record = ResearchAction.objects.create(
        agent=lead,
        request_key="verified-model-call",
        tool="model",
        fingerprint="a" * 64,
        state="completed",
        completed_at=timezone.now(),
        usage={"served_model": lead.model},
        arguments={
            "appended": messages,
            "request": {
                "messages": len(messages),
                "fingerprint": context_graph.fingerprint(messages),
                "tools_fingerprint": context_graph.fingerprint(tools),
                "tool_definitions": tools,
            },
        },
    )
    source = call_tool(
        "read_project_operation",
        {
            "operation": "inspect_workload",
            "parameters": {
                "service": "overmind-research",
                "role": "lead",
                "action_tool": "model",
            },
        },
        ctx,
    ).structuredContent["result"]
    assert [(m["action"], m["stored_request"]) for m in source["examples"]] == [
        (str(record.pk), True)
    ]
    member = {"trace_id": uuid4().hex, "span_id": uuid4().hex[:16], "action": str(record.pk)}
    (case,) = trace_models.invocation_cases(
        ctx.project, [member], [record.pk], as_of=timezone.now()
    )
    assert case["input"] == {"messages": messages, "tools": tools}
    assert case["source_model_action"] == str(record.pk)
    assert case["evidence"]["supports"]["inspect_request"]
    assert case["evidence"]["tool_schema_digest"] == context_graph.fingerprint(tools)
    assert not case["evidence"]["supports"]["verified_supervision"]
    assert not case["evidence"]["supports"]["replay_environment"]
    with pytest.raises(InputValidationError):
        trace_models.invocation_cases(ctx.project, [member], [uuid4()], as_of=timezone.now())
    with pytest.raises(InputValidationError):
        trace_models.invocation_cases(
            mcp_context().project, [member], [record.pk], as_of=timezone.now()
        )


def test_behavior_cohort_links_failed_execution_and_its_control_without_span_ids(fake_llm):
    ctx = mcp_context(["read"])
    _, lead = assignment(project=ctx.project, user=ctx.user)
    fn = {"name": "look", "parameters": {"type": "object", "required": ["key"]}}
    selection = []
    for key, state, args in [("bad", "failed", "{}"), ("control", "completed", '{"key":"item"}')]:
        model = ResearchAction.objects.create(
            agent=lead,
            request_key="model-" + key,
            tool="model",
            fingerprint="a" * 64,
            state="completed",
            completed_at=timezone.now(),
            usage={"served_model": lead.model},
            arguments={
                "messages": [
                    {"role": "user", "content": "Use look"},
                    *(
                        [
                            {"role": "tool", "tool_call_id": "bad", "content": "Missing key"},
                            {"role": "tool", "tool_call_id": "sibling", "content": "OK"},
                            {"role": "user", "content": '{"state_update":{"observations":{}}}'},
                        ]
                        if state == "completed"
                        else []
                    ),
                ],
                "tools": [{"type": "function", "function": fn}],
            },
            result={"calls": [{"id": key, "function": {"name": "look", "arguments": args}}]},
        )
        receipt = ResearchAction.objects.create(
            agent=lead,
            request_key=key,
            tool="look",
            fingerprint="b" * 64,
            state=state,
            arguments={"unparsed": args} if state == "failed" else json.loads(args),
            completed_at=timezone.now(),
            result={
                "type": "ValidationError",
                "error": "A key is required",
                "details": [
                    {
                        "loc": ["key"],
                        "msg": "Missing required key",
                        "type": "missing",
                        "input": "omit this value",
                    }
                ],
            }
            if state == "failed"
            else {},
        )
        selection.append((model, receipt))
    args = {
        "service": "overmind-research",
        "role": lead.role,
        "action_tool": "model",
        "include_tool_outcomes": True,
    }
    result = call_tool(
        "read_project_operation", {"operation": "inspect_workload", "parameters": args}, ctx
    )
    assert not result.isError, result.structuredContent
    scoped = result.structuredContent["result"]
    assert scoped["observed_recoveries"] == [
        {
            "outcome": {"tool": "look", "state": "completed", "immediately_after_failure": True},
            "calls": 1,
            "assignments": 1,
        }
    ]
    unfiltered = call_tool(
        "read_project_operation",
        {
            "operation": "inspect_workload",
            "parameters": {
                **args,
                "outcome": {
                    "state": "completed",
                    "tool": None,
                    "error_type": None,
                    "current_argument_status": None,
                },
            },
        },
        ctx,
    )
    assert [item["action"] for item in unfiltered.structuredContent["result"]["examples"]] == [
        str(selection[1][0].pk)
    ]
    (failure,) = scoped["failure_diagnostics"]
    assert failure["message"] == "A key is required" and failure["assignments"] == 1
    selected = call_tool(
        "read_project_operation",
        {
            "operation": "inspect_workload",
            "parameters": {**args, "stage": scoped["stage"], "outcome": failure["outcome"]},
        },
        ctx,
    )
    assert [r["action"] for r in selected.structuredContent["result"]["examples"]] == [
        str(selection[0][0].pk)
    ]
    issues = [{"field": ["key"], "message": "Missing required key", "type": "missing"}]
    assert failure["current_tool_catalogue"] == "absent"
    current = call_tool(
        "read_project_operation",
        {
            "operation": "inspect_workload",
            "parameters": {**args, "registered_diagnostics_only": True},
        },
        ctx,
    ).structuredContent["result"]
    assert (
        not current["failure_diagnostics"] and current["tool_outcomes"] == scoped["tool_outcomes"]
    )
    assert failure["validation_errors"] == issues
    assert failure["observed_tool_population"] == {
        "calls_by_state": {"failed": 1, "completed": 1},
        "distinct_assignments": 1,
    }
    assert failure["recovery"]["assignments"] == 1
    controls = call_tool(
        "read_project_operation",
        {
            "operation": "inspect_workload",
            "parameters": {**args, "outcome": failure["recovery"]["outcome"]},
        },
        ctx,
    )
    assert [r["action"] for r in controls.structuredContent["result"]["examples"]] == [
        str(selection[1][0].pk)
    ]
    groups = scoped["tool_outcomes"]
    for (model, receipt), g in zip(selection, groups, strict=True):
        assert g["outcome"]["state"] == receipt.state and g["assignments"] == 1
        if receipt.state == "completed":
            assert g["immediately_after_failure"] == 1
        (case,) = trace_models.invocation_cases(
            ctx.project,
            [{"action": str(model.pk), "span_id": "", "trace_id": ""}],
            [model.pk],
            as_of=timezone.now(),
        )
        response_id = case["output"]["calls"][0]["id"]
        assert case["tool_execution_receipts"][0]["tool_call_id"] == response_id
        assert case["tool_contract_checks"][0]["tool_call_id"] == response_id
        assert case["tool_execution_receipts"][0]["receipt"] == str(receipt.pk)
        assert case["tool_execution_receipts"][0].get("error") == receipt.result.get("error")
        assert case["tool_contract_checks"][0]["status"] == (
            "invalid" if receipt.state == "failed" else "valid"
        )
        matched = call_tool(
            "read_project_operation",
            {
                "operation": "inspect_workload",
                "parameters": {
                    **args,
                    "outcome": g["outcome"],
                },
            },
            ctx,
        ).structuredContent["result"]
        assert [item["action"] for item in matched["examples"]] == [str(model.pk)]
        assert case["input"] == model.arguments

    agent = ManagedAgent.objects.create(
        project=ctx.project,
        created_by=ctx.user,
        name="Reader",
        goal="Capture matched behavior",
        request_key="reader",
    )
    parent = tasks.submit_request(
        ctx.project, ctx.user, text="Capture both populations", request_key="both-populations"
    )
    task = admit_assignment(
        parent,
        assignment_definition(
            parent, agent, key="capture", brief="Capture both populations", decision_allowance=5
        ),
    )
    sources = []
    for _, receipt in selection:
        select_operation(fake_llm, task, "inspect_workload")
        reply(
            fake_llm,
            operation="inspect_workload",
            parameters={
                **args,
                "outcome": {
                    "tool": receipt.tool,
                    "state": receipt.state,
                    "error_type": receipt.result.get("type"),
                    **(
                        {"after_diagnostic": failure["outcome"]["diagnostic"]}
                        if receipt.state == "completed"
                        else {}
                    ),
                },
            },
        )
        runtime.advance(task.pk)
        sources.append(str(task.runs.latest("step").action.pk))
    select_operation(fake_llm, task, "capture_selection")
    reply(
        fake_llm,
        operation="capture_selection",
        parameters={
            "selection": sources[0],
            "additional_selections": sources[1:],
        },
    )
    with patch("overbae.tasks.datasets.land.apply_async"):
        runtime.advance(task.pk)
    capture = task.runs.latest("step").action
    assert "dataset" in capture.result, capture.result
    data = Dataset.objects.get(pk=capture.result["dataset"])
    imports.execute(str(data.import_run.pk), data.import_run.inputs)
    data.refresh_from_db()
    cell = data.active_cell
    pinned = f"cell:{cell.pk}"
    readiness = execute(
        "inspect_dataset_contract",
        Caller(ctx.project, task.event.created_at, task=task),
        {"consumer": "model_eval", "cell": pinned},
    )["criteria_eval"]
    assert readiness["ok"] and readiness["evaluate"]["cell"] == str(cell.pk)
    assert readiness["evaluate"]["grading_reference"] == "criteria_only"
    resource = execute(
        "resolve_resource",
        Caller(ctx.project, task.event.created_at, task=task),
        {"reference": pinned},
    )
    assert next(n["preparation"] for n in resource["nodes"] if n["reference"] == pinned) == {
        "operation": "prepare_dataset",
        "source_cell": str(cell.pk),
        "source_fingerprint": cell.fingerprint,
    }
    assert {
        r.extra["tool_execution_receipts"][0]["state"] for r in rows.iter_rows(data.active_cell)
    } == {"completed", "failed"}
    repair = next(
        r for r in rows.iter_rows(data.active_cell) if r.extra.get("previous_failure_receipts")
    )
    assert repair.extra["previous_failure_receipts"] == [str(selection[0][1].pk)]
    assert repair.extra["preceding_failures"] == [
        {
            "receipt": str(selection[0][1].pk),
            "tool": "look",
            "tool_call_id": "bad",
            "error_type": "ValidationError",
            "error": "A key is required",
            "submitted_arguments": selection[0][1].arguments,
            "validation_errors": issues,
        }
    ]

    select_operation(fake_llm, task, "report_gap")
    reply(
        fake_llm,
        operation="report_gap",
        text="The observed failures lack a verified correction.",
        evidence_actions=[sources[0]],
    )
    runtime.advance(task.pk)
    task.refresh_from_db()
    assert task.result["completion"] == "partial"
    assert f"cell:{data.active_cell.pk}" in task.result["outputs"]["artifact"]
    assert f"action:{capture.pk}" in task.result["evidence"]
    # The parent can use its child's authoritative origin even when a generic benchmark lists the challenger first.
    assert product_comparisons.capture_baseline(
        parent, cell
    ) == product_comparisons.catalogue_route(lead.model)
    rechecked = execute(
        "check_captured_tool_arguments",
        Caller(ctx.project, timezone.now(), task=parent),
        {"cell": pinned, "tool": "look", "state": "failed"},
    )
    assert rechecked["fingerprint"] == cell.fingerprint
    assert [(v["receipt"], v["status"]) for v in rechecked["checks"]] == [
        (str(selection[0][1].pk), "unavailable")
    ]
    assert rechecked["next_offset"] is None
    capture.refresh_from_db()
    assert {
        (q["parameters"]["cell"], q["parameters"]["tool"], q["parameters"]["state"])
        for q in capture.result["current_argument_checks"]
        if q["operation"] == "check_captured_tool_arguments"
    } == {
        (str(cell.pk), "look", "failed"),
        (str(cell.pk), "look", "completed"),
    }
    parent_read = Caller(ctx.project, parent.event.created_at, task=parent)
    assert (
        execute("inspect_receipt", parent_read, {"action": str(capture.pk)})["resource"] == pinned
    )
    successor = admit_assignment(
        parent,
        assignment_definition(
            parent,
            agent,
            key="inspect",
            brief="Inspect the saved data",
            receipt_bindings=[capture.pk, *sources],
        ),
    )
    assert not successor.predecessors.exists()
    assert set(successor.grant["shared_reads"]) == {str(capture.pk), *sources}
    reopened = execute(
        "inspect_receipt",
        Caller(ctx.project, successor.event.created_at, task=successor),
        {"action": str(capture.pk)},
    )
    assert reopened["resource"] == pinned
    parent.grant = {
        **parent.grant,
        "operations": ["capture_selection", "read_project_records", "inspect_receipt"],
    }
    parent.save(update_fields=["grant"])
    assert not outcomes.completed_work(task, parent)
    visible = outcomes.completed_work(task, parent, visible_outputs_only=True)
    assert [i["evidence"] for i in visible] == [{"artifact": [pinned]}]
    assignment(
        project=ctx.project,
        user=ctx.user,
        sealed_cells=[cell.pk],
        request_key="seal-captured-cases",
    )
    assert not outcomes.completed_work(task, parent, visible_outputs_only=True)
    with pytest.raises(InputValidationError):
        execute("inspect_receipt", parent_read, {"action": str(capture.pk)})


@pytest.mark.parametrize(
    ("boundary", "expected"),
    [
        ({"role": "assistant", "content": "New decision"}, []),
        ({"role": "user", "content": "Use a different approach"}, []),
        ({"role": "user", "content": '{"state_update":{"observations":{}}}'}, ["latest"]),
    ],
)
def test_recovery_uses_only_the_immediately_preceding_tool_batch(boundary, expected):
    ctx = mcp_context()
    _, lead = assignment(project=ctx.project, user=ctx.user)
    action = ResearchAction.objects.create(
        agent=lead,
        request_key="compact-decision",
        tool="model",
        fingerprint="a" * 64,
        arguments={
            "appended": [
                {"role": "tool", "tool_call_id": "older"},
                {"role": "assistant", "content": ""},
                {"role": "tool", "tool_call_id": "latest"},
                boundary,
            ]
        },
    )
    assert [
        key for _, _, key in trace_models.preceding_tool_results(ctx.project, [action.pk])
    ] == expected


def test_research_tool_preflight_uses_current_native_parser_without_execution():
    ctx = mcp_context(["read"])
    calls = [
        {"tool": "explore_context", "arguments": {"operation": "contracts", "cursor": "old"}},
        {"tool": "explore_context", "arguments": {"operation": "traverse"}},
        {"tool": "absent_historical_tool", "arguments": {}},
        {
            "tool": "finish",
            "arguments": {
                "outcome": "completed",
                "summary": "Result",
                "unexpected": "private field contents",
            },
        },
    ]
    checked = call_tool(
        "read_project_operation",
        {"operation": "check_research_tool_arguments", "parameters": {"calls": calls}},
        ctx,
    )
    assert not checked.isError, checked.structuredContent
    results = checked.structuredContent["result"]["checks"]
    assert [r["status"] for r in results] == ["accepted", "rejected", "unavailable", "rejected"]
    assert len({r["arguments_fingerprint"] for r in results}) == 4
    assert results[3]["validation_errors"][0]["field"] == ["unexpected"]
    assert "private field contents" not in str(results[3])
    assert results[1]["validation_errors"]


def test_current_diagnostics_check_original_arguments_before_selecting_training_evidence():
    ctx = mcp_context(["read"])
    _, lead = assignment(project=ctx.project, user=ctx.user)
    for index, arguments in enumerate(
        (
            {"operation": "contracts", "cursor": "old"},
            {"operation": "traverse"},
            {"operation": "retired"},
        )
    ):
        key = f"attempt-{index}"
        ResearchAction.objects.create(
            agent=lead,
            request_key=f"model-{index}",
            tool="model",
            state="completed",
            completed_at=timezone.now(),
            usage={"served_model": lead.model},
            arguments={"messages": [{"role": "tool", "tool_call_id": "attempt-1"}]}
            if index == 2
            else {},
            result={
                "calls": [
                    {
                        "id": key,
                        "function": {"name": "explore_context", "arguments": json.dumps(arguments)},
                    }
                ]
            },
        )
        ResearchAction.objects.create(
            agent=lead,
            request_key=key,
            tool="explore_context",
            state="completed" if index == 2 else "failed",
            completed_at=timezone.now(),
            result={"type": "ValidationError", "error": "Historical rejection"},
        )
    args = {
        "service": "overmind-research",
        "role": lead.role,
        "action_tool": "model",
        "include_tool_outcomes": True,
        "registered_diagnostics_only": True,
    }
    (group,) = call_tool(
        "read_project_operation", {"operation": "inspect_workload", "parameters": args}, ctx
    ).structuredContent["result"]["failure_diagnostics"]
    assert group["current_argument_status"] == {"accepted": 1, "rejected": 1}
    assert group["calls"] == 2 and group["assignments"] == 1
    assert group["recovery"]["assignments"] == 1
    assert group["recovery"]["current_argument_status"] == {"rejected": 1}
    assert group["recovery"]["currently_accepted_assignments"] == 0
    for status, matches in (("accepted", 0), ("rejected", 1)):
        params = {
            **args,
            "outcome": {
                "tool": "explore_context",
                "state": "completed",
                "current_argument_status": status,
            },
        }
        result = call_tool(
            "read_project_operation", {"operation": "inspect_workload", "parameters": params}, ctx
        )
        assert len(result.structuredContent["result"]["examples"]) == matches


def test_diagnostic_continuation_links_a_different_tool_only_within_its_observed_history():
    ctx = mcp_context(["read"])
    _, lead = assignment(project=ctx.project, user=ctx.user)
    _, other = assignment(project=ctx.project, user=ctx.user, request_key="another-assignment")
    for agent, key, tool, state, messages in [
        (lead, "failed-call", "finish", "failed", []),
        (
            lead,
            "observed",
            "look",
            "completed",
            [{"role": "tool", "tool_call_id": "failed-call", "content": "Missing evidence"}],
        ),
        (
            other,
            "foreign",
            "look",
            "completed",
            [{"role": "tool", "tool_call_id": "failed-call", "content": "Missing evidence"}],
        ),
    ]:
        ResearchAction.objects.create(
            agent=agent,
            request_key="model-" + key,
            tool="model",
            fingerprint="a" * 64,
            state="completed",
            completed_at=timezone.now(),
            usage={"served_model": agent.model},
            arguments={"messages": messages},
            result={"calls": [{"id": key, "function": {"name": tool, "arguments": "{}"}}]},
        )
        ResearchAction.objects.create(
            agent=agent,
            request_key=key,
            tool=tool,
            state=state,
            fingerprint="b" * 64,
            completed_at=timezone.now(),
            result={"error": "Provide evidence", "type": "ValidationError"}
            if state == "failed"
            else {},
        )
    parameters = {
        "service": "overmind-research",
        "role": lead.role,
        "action_tool": "model",
        "include_tool_outcomes": True,
    }
    response = call_tool(
        "read_project_operation", {"operation": "inspect_workload", "parameters": parameters}, ctx
    )
    population = response.structuredContent["result"]
    (failure,) = population["failure_diagnostics"]
    (successor,) = failure["other_observed_next_actions"]
    assert successor["assignments"] == 1 and successor["outcome"]["tool"] == "look"
    assert failure["recovery"]["calls"] == 0
    result = call_tool(
        "read_project_operation",
        {
            "operation": "inspect_workload",
            "parameters": {**parameters, "outcome": successor["outcome"]},
        },
        ctx,
    )
    assert [item["action"] for item in result.structuredContent["result"]["examples"]] == [
        str(lead.actions.get(request_key="model-observed").pk)
    ]


def test_supervised_cases_remain_reusable_when_reference_free_grading_is_invalid():
    ctx = mcp_context()
    dataset = Dataset.objects.create(project=ctx.project, name="Existing supervised cases")
    land.land_rows(dataset, [{"input": "What is two plus two?", "expected_output": "four"}])
    dataset.refresh_from_db()
    cell = dataset.active_cell
    run = EvalRun.objects.create(
        project=ctx.project,
        cell=cell,
        name="Original scores",
        mode=EvalRun.Mode.GENERATE,
        model_name="example/baseline",
        params={"generation_strategy": "single_completion"},
        request_key="pinned-scores",
    )
    caller = Caller(ctx.project, timezone.now())
    saved = execute("inspect_evaluation_scores", caller, {"run": str(run.pk)})
    contract = execute(
        "inspect_dataset_contract", caller, {"consumer": "model_eval", "cell": str(cell.pk)}
    )
    assert saved["grading"]["generation_strategy"] == "single_completion"
    assert saved["grading"]["expected_output"] == contract["expected_output"]
    assert contract["expected_output"]["evaluate"] == {
        "cell": str(cell.pk),
        "grading_reference": "expected_output",
    }
    assert not contract["criteria_eval"]["ok"]
    assert not contract["comparison_partition"]["eligible"]
    assert saved["grading"]["comparison_partition"] == contract["comparison_partition"]
