import json
from copy import deepcopy
from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone
from test_experiment_preflight import training_document
from test_research_experiments import case, setup_experiment, start
from test_training_campaigns import campaign_setup

from overbae.core.errors import InputValidationError
from overbae.models import (
    DataPartitionPlan,
    Dataset,
    DeployedModel,
    FinetuningJob,
    NativeEvaluationPlan,
    ResearchAssignment,
    WorkshopAction,
)
from overbae.services import (
    experiment_checkpoints,
    experiment_conversation,
    experiment_engine,
    experiment_partitions,
    research,
    research_acceptance,
    research_agent,
    research_catalogue,
    research_evidence,
    research_experiments,
    research_questions,
    research_requests,
    research_tools,
    research_workshop,
)
from overbae.services.datasets import land, partition_plans, rows

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


def invoke(lead, tool, arguments, key=None):
    action = research.claim(lead, key or str(uuid4()), tool, arguments)
    result = research_tools.invoke(action)
    research.complete(action, result, cost=0)
    return action, result


def followup():
    experiment, user, _ = setup_experiment()
    research_experiments.revise(
        experiment, expected_version=1, document=training_document(experiment), request_key="train"
    )
    experiment.refresh_from_db()
    run = start(experiment, user)
    run.state = "cancelled"
    run.save(update_fields=["state"])
    run.agents.update(state="cancelled")
    experiment_conversation.send(
        experiment, user, text="Change the training model to Clef", request_key="edit"
    )
    run.refresh_from_db()
    lead = run.agents.get(parent__isnull=True)
    return experiment, user, run, lead


def edit(model="Cloudflare/clef", stage="train", settings=None):
    return {"operation": "stage", "id": stage, "settings": settings or {"model": model}}


def test_edit_request_preserves_recipe_and_completes_from_native_receipt():
    experiment, user, run, lead = followup()
    before = deepcopy(experiment.revisions.get(number=2).document)
    offered = {d["function"]["name"] for d in research_catalogue.definitions(lead)}
    # One tool surface serves every kind of request: nothing is chosen before work starts.
    assert {"experiment", "inspect_source", "workspace", "serving", "finish"} <= offered
    action, result = invoke(lead, "experiment", edit())
    current = research_experiments.current_revision(run)
    expected = deepcopy(before)
    next(n for n in expected["nodes"] if n["id"] == "train")["config"]["model"]["model"] = (
        "Cloudflare/clef"
    )
    # The saved definition differs by the requested setting and by nothing else.
    assert current.document == expected
    assert result["changed"] == [
        {
            "path": ["settings", "model"],
            "before": "Qwen/Qwen2.5-0.5B-Instruct",
            "after": "Cloudflare/clef",
        }
    ]
    assert result["fingerprint"] == current.fingerprint
    assert not result["ready"]  # Saving a draft does not waive execution admission.
    _, completion = invoke(
        lead,
        "finish",
        {
            "delivery": "definition",
            "outcome": "completed",
            "summary": "Changed the training model to Clef.",
        },
    )
    run.refresh_from_db()
    assert run.state == "completed"
    assert completion["verified_changes"][0]["revision"] == 3
    assert not FinetuningJob.objects.exists()
    assert ResearchAssignment.objects.count() == 1
    repeat = experiment_conversation.send(
        experiment, user, text="Change the training model to Clef", request_key="edit"
    )
    assert repeat.pk == run.pk
    assert experiment.revisions.count() == 3


def operation():
    experiment, user, _ = setup_experiment()
    research_experiments.revise(
        experiment, expected_version=1, document=training_document(experiment), request_key="train"
    )
    experiment.refresh_from_db()
    run = experiment_conversation.send(
        experiment, user, text="Stop the deployment now", request_key="stop"
    )
    return run, run.agents.get(parent__isnull=True)


def test_an_operation_stops_a_deployment_and_completes_from_its_receipt(fake_llm):
    run, lead = operation()
    model = DeployedModel.objects.create(
        project=run.project,
        model_id="served",
        status="ready",
        serving_runtime={
            "lease": {
                "assignment": str(run.pk),
                "allocation": str(uuid4()),
                "deadline": (timezone.now() + timedelta(hours=1)).isoformat(),
            }
        },
    )
    reviewer(fake_llm)
    _, stopped = invoke(lead, "serving", {"operation": "stop", "deployment": str(model.pk)})
    assert [item["state"] for item in stopped] == ["closed"]
    # No deliverable, evaluator or scientific review: the answer is read against the receipt.
    _, completion = invoke(
        lead,
        "finish",
        {"delivery": "answer", "outcome": "completed", "summary": "The deployment is stopped."},
    )
    run.refresh_from_db()
    assert run.state == "completed" and completion["delivery"] == "answer"
    assert run.agents.count() == 1
    evidence = json.loads(fake_llm.requests[-1].messages[-1]["content"])["evidence"]
    assert [item["state"] for item in evidence["deployments"]] == ["closed"]
    assert [item["operation"] for item in evidence["operations"]] == ["stop"]


@pytest.mark.django_db(transaction=True)
def test_an_agent_chosen_flow_does_not_prevent_a_reviewed_answer(fake_llm):
    reviewer(fake_llm)
    _, _, run, lead = analysis()
    model = DeployedModel.objects.create(
        project=run.project,
        model_id="served",
        status="ready",
        serving_runtime={
            "lease": {
                "assignment": str(run.pk),
                "allocation": str(uuid4()),
                "deadline": (timezone.now() + timedelta(hours=1)).isoformat(),
            }
        },
    )
    invoke(lead, "serving", {"operation": "stop", "deployment": str(model.pk)})
    with experiment_checkpoints.store() as store:
        store.setup()
    _, launched = invoke(
        lead,
        "experiment",
        {
            "operation": "define",
            "flow": [{"id": "split", "kind": "split", "inputs": {"data": "data_0"}}],
            "run": True,
        },
    )
    child = ResearchAssignment.objects.get(pk=launched["run"])
    experiment_engine.advance(child.pk)
    partition_plans.build(DataPartitionPlan.objects.get(project=run.project).pk)
    experiment_engine.advance(child.pk)
    child.refresh_from_db()
    assert child.state == "completed", (
        child.result,
        list(child.execution.nodes.values("node", "state", "outputs", "error")),
    )
    _, completion = invoke(
        lead,
        "finish",
        {"delivery": "answer", "outcome": "completed", "summary": "The deployment stopped."},
    )
    run.refresh_from_db()
    assert completion["delivery"] == "answer"
    assert run.state == "completed"
    assert research_requests.current(lead) is not None


@pytest.mark.parametrize(
    "arguments,error",
    [
        (edit(model="made-up/model"), "not a training model"),
        (edit(stage="missing"), "name its kind"),
        (edit(settings={"missing": {"model": "Cloudflare/clef"}}), "no setting missing"),
        (edit(stage="data_0", settings={"cell": str(uuid4())}), "source cell is unavailable"),
    ],
)
def test_invalid_edit_is_atomic(arguments, error):
    experiment, _, _, lead = followup()
    with pytest.raises(InputValidationError, match=error):
        invoke(lead, "experiment", arguments)
    assert experiment.revisions.count() == 2


def test_a_definition_is_delivered_only_once_the_request_has_saved_the_flow():
    _, _, run, lead = followup()
    _, held = invoke(
        lead, "finish", {"delivery": "definition", "outcome": "completed", "summary": "Done"}
    )
    assert held["accepted"] is False
    run.refresh_from_db()
    assert run.state == "running"


def test_an_edit_lands_on_the_latest_user_revision_and_keeps_what_the_user_changed():
    experiment, _, run, lead = followup()
    user_document = deepcopy(experiment.revisions.get(number=2).document)
    user_document["nodes"][0]["title"] = "User-selected title"
    research_experiments.revise(
        experiment, expected_version=2, document=user_document, request_key="user-edit"
    )
    assert research_experiments.current_revision(run).number == 3
    invoke(lead, "experiment", edit())
    latest = research_experiments.current_revision(run)
    assert latest.number == 4
    assert latest.document["nodes"][0]["title"] == "User-selected title"
    train = next(node for node in latest.document["nodes"] if node["id"] == "train")
    assert train["config"]["model"]["model"] == "Cloudflare/clef"


def test_continuation_restores_research_authority_and_retains_original_evidence():
    _, _, run, lead = followup()
    original = run.specification.copy()
    assert research_requests.permits(lead, "experiment", {"operation": "run"})
    assert run.specification == original
    assert "working_brief" in research_agent.messages(lead)[1]["content"]


def test_edit_retry_reuses_revision_without_duplicate_mutation():
    experiment, _, _, lead = followup()
    action = research.claim(lead, "edit-once", "experiment", edit())
    first = research_tools.invoke(action)
    second = research_tools.invoke(action)
    assert second == first
    assert experiment.revisions.count() == 3


def test_new_chat_edit_defers_scientific_team_until_execution_is_requested():
    experiment, user, _ = setup_experiment()
    research_experiments.revise(
        experiment, expected_version=1, document=training_document(experiment), request_key="train"
    )
    experiment.refresh_from_db()
    run = experiment_conversation.send(
        experiment, user, text="Change the training model to Clef", request_key="new-edit"
    )
    lead = run.agents.get(parent__isnull=True)
    assert run.agents.count() == 1
    invoke(lead, "experiment", edit())
    invoke(
        lead,
        "finish",
        {
            "delivery": "definition",
            "outcome": "completed",
            "summary": "Changed the training model to Clef.",
        },
    )
    run.refresh_from_db()
    assert run.state == "completed"
    assert run.agents.count() == 1


def test_a_draft_is_saved_in_one_call_and_delivered_without_running_anything():
    experiment, user, dataset = setup_experiment()
    run = experiment_conversation.send(
        experiment, user, text="Set up a partition, but do not run it yet", request_key="draft"
    )
    lead = run.agents.get(parent__isnull=True)
    _, drafted = invoke(
        lead,
        "experiment",
        {
            "operation": "define",
            "flow": [
                {"id": "split", "kind": "split", "inputs": {"data": "data_0"}},
                {
                    "id": "check",
                    "kind": "check_data",
                    "inputs": {"data": "split.train"},
                    "settings": {"row_schema": {"type": "object"}, "minimum_rows": 1},
                },
            ],
        },
    )
    assert drafted["ready"] and "run" not in drafted
    assert [stage["id"] for stage in drafted["stages"]] == ["data_0", "split", "check"]
    # One call saved one revision.
    assert experiment.revisions.count() == 2
    _, completion = invoke(
        lead,
        "finish",
        {"delivery": "definition", "outcome": "completed", "summary": "Drafted the partition."},
    )
    run.refresh_from_db()
    assert run.state == "completed" and completion["delivery"] == "definition"
    assert not research_evidence.flows(run).exists()


def test_a_definition_one_of_whose_stages_cannot_be_written_saves_nothing():
    experiment, user, _ = setup_experiment()
    lead = start(experiment, user).agents.get(parent__isnull=True)
    with pytest.raises(InputValidationError, match=r"flow\[1\] \(train\)"):
        invoke(
            lead,
            "experiment",
            {
                "operation": "define",
                "flow": [
                    {"id": "split", "kind": "split", "inputs": {"data": "data_0"}},
                    {"id": "train", "kind": "train", "settings": {"model": "made-up/model"}},
                ],
            },
        )
    assert experiment.revisions.count() == 1


def test_a_request_that_runs_a_flow_is_settled_by_its_lead_alone():
    experiment, user, _ = setup_experiment()
    run = experiment_conversation.send(
        experiment, user, text="Train and evaluate the model", request_key="execute"
    )
    lead = run.agents.get(parent__isnull=True)
    lead.refresh_from_db()
    assert run.agents.count() == 1
    offered = {d["function"]["name"] for d in research_catalogue.definitions(lead)}
    # No teammate exists to delegate to, message or review; follow-ups still arrive by inbox.
    assert not offered & research_requests.TEAM_TOOLS
    assert {"experiment", "workshop", "inbox", "finish"} <= offered
    for tool in sorted(research_requests.TEAM_TOOLS):
        assert not research_requests.permits(lead, tool, {})
    assert "independent evaluator" not in research_agent.system(lead)
    assert "team" not in research_agent.evidence(lead)


def test_a_malformed_cell_in_a_flow_is_an_argument_error_not_an_uncertain_outcome():
    experiment, user, _ = setup_experiment()
    lead = start(experiment, user).agents.get(parent__isnull=True)
    cell = experiment.revisions.get(number=1).document["nodes"][0]["config"]["cell"]
    action = research.claim(
        lead,
        "bad-cell",
        "experiment",
        {"operation": "stage", "id": "data_0", "settings": {"cell": cell + ","}},
    )
    research_agent.run_tool(lead, action)
    action.refresh_from_db()
    assert action.state == "failed"


def test_model_edit_removes_equal_executor_binding_without_changing_recipe():
    experiment, _, run, lead = followup()
    original = deepcopy(experiment.revisions.get(number=2).document)
    # Retained historical definitions may duplicate executor-owned bindings.
    train = next(n for n in original["nodes"] if n["id"] == "train")
    train["operation"]["arguments"]["arguments"]["allowed_models"] = [
        train["config"]["model"]["model"]
    ]
    experiment.revisions.filter(number=2).update(document=original)
    invoke(lead, "experiment", edit())
    updated = next(
        n
        for n in research_experiments.current_revision(run).document["nodes"]
        if n["id"] == "train"
    )
    assert "allowed_models" not in updated["operation"]["arguments"]["arguments"]
    assert updated["config"]["trial"] == train["config"]["trial"]


def test_setting_what_a_connection_supplies_changes_nothing_and_saves_nothing():
    experiment, _, _, lead = followup()
    train = next(
        n for n in experiment.revisions.get(number=2).document["nodes"] if n["id"] == "train"
    )
    # The executor binds allowed_models from the selected model; writing it is not an edit.
    _, result = invoke(
        lead,
        "experiment",
        edit(settings={"allowed_models": [train["config"]["model"]["model"]]}),
    )
    assert result["changed"] == [] and result["revision"] == 2
    assert experiment.revisions.count() == 2


def test_a_followup_joins_the_open_request_and_a_message_after_its_answer_opens_the_next():
    experiment, user, run, lead = followup()
    opened = research_requests.current(lead)
    experiment_conversation.send(
        experiment, user, text="Use Clef Flash instead", request_key="next-edit"
    )
    experiment_conversation.deliver(lead)
    assert run.user_messages.get(request_key="next-edit").state == "delivered"
    current = research_requests.current(lead)
    assert current["id"] == opened["id"]
    assert current["text"].startswith("Change the training model to Clef")
    assert "Use Clef Flash instead" in current["text"]
    invoke(lead, "experiment", edit(model="Cloudflare/clef-flash"))
    # A message that arrives before the answer is taken up once the answer is given.
    experiment_conversation.send(experiment, user, text="Now use Clef", request_key="third")
    finished = {"delivery": "definition", "outcome": "completed", "summary": "Changed the model"}
    invoke(lead, "finish", finished)
    run.refresh_from_db()
    assert run.state == "running"
    experiment_conversation.deliver(lead)
    assert research_requests.current(lead)["text"] == "Now use Clef"
    invoke(lead, "experiment", edit())
    invoke(lead, "finish", finished)
    run.refresh_from_db()
    assert run.state == "completed"
    assert run.events.filter(kind="request_completed").count() == 2
    assert not run.user_messages.filter(state="pending").exists()
    assert not FinetuningJob.objects.exists()


def analysis():
    experiment, user, _ = setup_experiment()
    run = experiment_conversation.send(
        experiment, user, text="What is in this data?", request_key="explore"
    )
    lead = run.agents.get(parent__isnull=True)
    lead.refresh_from_db()
    return experiment, user, run, lead


def reviewer(fake_llm, choice="pass"):
    def assess(request):
        packet = json.loads(request.messages[-1]["content"])
        return json.dumps(
            {
                "answers": {
                    key: {"choice": choice, "reasoning": "Checked"} for key in packet["questions"]
                }
            }
        )

    fake_llm.on(lambda request: bool(request.schema), assess)


@pytest.mark.parametrize(
    "tool,large_history", [("training", False), ("explore_context", False), ("training", True)]
)
def test_status_answer_uses_project_read_receipts_without_creating_artifacts(
    settings, tmp_path, fake_llm, tool, large_history
):
    campaign, _ = campaign_setup(settings, tmp_path)
    experiment = research_experiments.create(
        campaign.project,
        campaign.created_by,
        name="Status inspection",
        objective="Report campaign state",
        cells=[],
        request_key="status",
    )
    run = experiment_conversation.send(
        experiment,
        campaign.created_by,
        text="Read only: report the existing campaign state",
        request_key="inspect",
    )
    lead = run.agents.get(parent__isnull=True)
    arguments = (
        {"operation": "inspect", "campaign": str(campaign.pk)}
        if tool == "training"
        else {"operation": "read", "reference": f"training_campaign:{campaign.pk}"}
    )
    if large_history:
        campaign.result = {"diagnostics": ["x" * 6000 for _ in range(50)]}
        campaign.save(update_fields=["result"])
        for _ in range(3):
            invoke(lead, tool, arguments)
    receipt, _ = invoke(lead, tool, arguments)

    def assess(request):
        packet = json.loads(request.messages[-1]["content"])
        reads = packet["evidence"]["reads"]
        observed = next(item for item in reads if item["receipt"] == str(receipt.pk))["result"]
        state = (
            observed["campaign_state"]["state"]
            if tool == "training"
            else json.loads(observed["content"])["state"]
        )
        assert state == "running"
        assert len(reads) == 1
        assert len(json.dumps(packet)) < 240000
        return json.dumps(
            {
                "answers": {
                    key: {"choice": "pass", "reasoning": "The retained read records running"}
                    for key in packet["questions"]
                }
            }
        )

    fake_llm.on(lambda request: bool(request.schema), assess)
    _, completion = invoke(
        lead,
        "finish",
        {
            "delivery": "answer",
            "outcome": "completed",
            "summary": "The inspected campaign is running.",
        },
    )
    run.refresh_from_db()
    campaign.refresh_from_db()
    assert run.state == "completed" and completion["delivery"] == "answer"
    assert campaign.state == "running" and campaign.research_assignment_id is None
    assert not run.artifacts.exists()
    assert not FinetuningJob.objects.filter(project=campaign.project).exists()


@pytest.mark.covers("tenancy")
def test_campaign_inspection_does_not_grant_cross_project_reads_or_mutation_ownership(
    settings, tmp_path
):
    campaign, _ = campaign_setup(settings, tmp_path)
    experiment = research_experiments.create(
        campaign.project,
        campaign.created_by,
        name="Observer",
        objective="Inspect",
        cells=[],
        request_key="observer",
    )
    run = start(experiment, campaign.created_by)
    lead = run.agents.get(parent__isnull=True)
    invoke(lead, "training", {"operation": "inspect", "campaign": str(campaign.pk)})
    with pytest.raises(InputValidationError):
        invoke(lead, "training", {"operation": "stop", "campaign": str(campaign.pk)})
    other, user, _ = setup_experiment()
    foreign = start(other, user).agents.get(parent__isnull=True)
    with pytest.raises(InputValidationError):
        invoke(foreign, "training", {"operation": "inspect", "campaign": str(campaign.pk)})
    campaign.refresh_from_db()
    assert campaign.state == "running"


def test_job_inspection_reads_project_work_and_retains_answer_evidence():
    experiment, user, dataset = setup_experiment()
    run = start(experiment, user)
    lead = run.agents.get(parent__isnull=True)
    job = FinetuningJob.objects.create(
        project=experiment.project,
        dataset=dataset,
        name="Unowned previous attempt",
        base_model="Qwen/Qwen2.5-0.5B-Instruct",
        status=FinetuningJob.Status.FAILED,
    )
    arguments = {"name": "get_job", "arguments": {"kind": "finetune_job", "id": str(job.pk)}}
    receipt, result = invoke(lead, "platform", arguments)
    assert result["status"] == "failed"
    evidence = research_acceptance.answer_evidence(lead, {"started_at": run.created_at}, [])
    assert any(item["receipt"] == str(receipt.pk) for item in evidence["reads"])
    foreign, foreign_user, _ = setup_experiment()
    stranger = start(foreign, foreign_user).agents.get(parent__isnull=True)
    with pytest.raises(InputValidationError):
        invoke(stranger, "platform", arguments)


@pytest.mark.parametrize("inspect_again", [False, True])
@pytest.mark.parametrize("delivery", ["answer", "outputs"])
def test_reporting_followup_keeps_completed_benchmark_evidence(fake_llm, inspect_again, delivery):
    experiment, user, dataset = setup_experiment()
    run = experiment_conversation.send(
        experiment, user, text="Run the comparison", request_key="comparison-chat"
    )
    lead = run.agents.get(parent__isnull=True)
    controller = research.claim(
        lead, "failed-implementation-flow", "experiment", {"operation": "run"}
    )
    failed_flow = experiment_engine.start(
        experiment, user, revision=1, request_key="failed-flow", budget={}, controller=controller
    )
    failed_flow.execution.nodes.update(state="failed", error="Earlier implementation failed")
    failed_flow.state = "unmet"
    failed_flow.save(update_fields=["state"])
    research.complete(controller, {"run": str(failed_flow.pk), "state": "unmet"}, cost=0)
    plan = NativeEvaluationPlan.objects.create(
        project=run.project,
        final_cell=dataset.active_cell,
        request_key="retained-comparison",
        state="completed",
        config={
            "research": {"assignment": str(run.pk)},
            "participants": [
                {"key": "base", "kind": "foundation"},
                {"key": "candidate", "kind": "foundation"},
            ],
            "baseline": "base",
        },
        results={
            "participants": [
                {"key": "base", "accuracy": 0.4, "scored": 40},
                {"key": "candidate", "accuracy": 0.6, "scored": 40},
            ],
            "completion": {"status": "complete"},
            "comparisons": {
                "candidate": {
                    "raw": {
                        "candidate": {"predictions_sha256": "a" * 64},
                        "paired": {"expected": 40, "paired_decisions": 40, "delta": 0.2},
                    }
                }
            },
        },
    )
    experiment_conversation.send(
        experiment,
        user,
        text="Report the completed comparison only. Do not train or evaluate again.",
        request_key="report-comparison",
    )
    experiment_conversation.deliver(lead)
    run.refresh_from_db()
    if inspect_again:
        receipt, _ = invoke(lead, "benchmark", {"operation": "inspect", "evaluation": str(plan.pk)})

    packets = []

    def assess(request):
        packet = json.loads(request.messages[-1]["content"])
        packets.append(packet)
        return json.dumps(
            {
                "answers": {
                    key: {"choice": "pass", "reasoning": "Retained results verified"}
                    for key in packet["questions"]
                }
            }
        )

    fake_llm.on(lambda request: bool(request.schema), assess)
    _, result = invoke(
        lead,
        "finish",
        {
            "delivery": delivery,
            "outcome": "completed",
            "summary": "Base accuracy 40%, candidate 60%, 40 rows each: +20 points.",
        },
    )
    assert packets, result
    evidence = next(
        packet["evidence"].get("verified_records", packet["evidence"])
        for packet in packets
        if "benchmarks" in packet["evidence"].get("verified_records", packet["evidence"])
    )
    (benchmark,) = evidence["benchmarks"]
    assert benchmark["id"] == str(plan.pk)
    assert benchmark["cell"] == str(dataset.active_cell.pk)
    assert [(p["accuracy"], p["scored"]) for p in benchmark["results"]["participants"]] == [
        (0.4, 40),
        (0.6, 40),
    ]
    candidate = benchmark["results"]["participants"][1]
    assert candidate["predictions_sha256"] == "a" * 64
    assert candidate["paired"] == {"expected": 40, "paired_decisions": 40, "delta": 0.2}
    if inspect_again and delivery == "answer":
        assert any(item["receipt"] == str(receipt.pk) for item in evidence["reads"])
    assert result.get("delivery") == delivery, result
    assert NativeEvaluationPlan.objects.filter(project=run.project).count() == 1
    failed_flow.refresh_from_db()
    assert failed_flow.state == "unmet"
    assert not research_experiments.output_delivery(run)["completed_runs"]


def test_analysis_answer_completes_after_one_review_and_reaches_the_chat(fake_llm):
    experiment, _, run, lead = analysis()
    reviewer(fake_llm)
    research.event(
        run,
        "user_question",
        {
            "question": "earlier-question",
            "questions": [{"id": "target", "question": "Which target?", "options": []}],
        },
    )
    executed = research.claim(
        lead, "profile", "workspace", {"operation": "python", "code": "print(len(rows))"}
    )
    research.complete(executed, {"state": "completed", "exit_code": 0, "output": "40\n"}, cost=0)
    _, completion = invoke(
        lead,
        "finish",
        {"delivery": "answer", "outcome": "completed", "summary": "The data has 40 rows."},
    )
    run.refresh_from_db()
    assert run.state == "completed"
    assert completion["delivery"] == "answer"
    assert lead.actions.filter(tool="review_model").count() == 1
    evidence = json.loads(fake_llm.requests[-1].messages[-1]["content"])["evidence"]
    assert evidence["answer"] == "The data has 40 rows."
    assert evidence["executions"][0]["output"] == "40"
    # The reviewer is given the experiment's own records, which the lead may report from.
    assert [stage["id"] for stage in evidence["flow"]] == ["data_0"]
    assert evidence["flow_runs"] == [] and evidence["campaigns"] == []
    replies = [
        message["text"]
        for message in experiment_conversation.conversation(experiment)
        if message["role"] == "assistant" and not message.get("questions")
    ]
    assert replies == ["The data has 40 rows."]


def test_rejected_answer_review_keeps_the_request_open(fake_llm):
    _, _, run, lead = analysis()
    reviewer(fake_llm, "fail")
    action, returned = invoke(
        lead,
        "finish",
        {"delivery": "answer", "outcome": "completed", "summary": "The data has 41 rows."},
    )
    # A reviewer's objection is a result the agent acts on, not a failed call.
    assert action.state == "completed" and returned["accepted"] is False
    assert returned["review"]["criteria"]["answer_fidelity"]["choice"] == "fail"
    run.refresh_from_db()
    assert run.state == "running"


def test_a_message_after_an_answer_opens_a_request_and_keeps_the_transcript(fake_llm):
    experiment, user, _, lead = analysis()
    reviewer(fake_llm)
    invoke(
        lead,
        "finish",
        {"delivery": "answer", "outcome": "completed", "summary": "The data has 40 rows."},
    )
    experiment_conversation.send(
        experiment, user, text="Now prepare it for training", request_key="prepare"
    )
    lead.refresh_from_db()
    assert research_requests.current(lead)["text"] == "Now prepare it for training"
    history = experiment_conversation.conversation(experiment)
    assert any(
        message["role"] == "assistant" and message["text"] == "The data has 40 rows."
        for message in history
    )


def preparation():
    experiment, user, dataset = setup_experiment()
    run = experiment_conversation.send(
        experiment, user, text="Transform this data for training", request_key="prepare"
    )
    lead = run.agents.get(parent__isnull=True)
    lead.refresh_from_db()
    return experiment, dataset, run, lead


def publish(run, dataset):
    task = research_workshop.owned(run).get()
    dataset.refresh_from_db()
    prepared = dataset.active_cell
    plan = partition_plans.request_plan(
        run.project,
        name="Prepared split",
        request_key=f"workshop:{task.pk}:publish",
        source_cell=prepared,
        recipe={"seed": 7, "fractions": {"train": 0.7, "development": 0.15, "final": 0.15}},
    )
    partition_plans.build(plan.pk)
    plan.refresh_from_db()
    assert plan.state == "completed", plan.error
    WorkshopAction.objects.create(
        task=task,
        sequence=9,
        name="publish_workshop",
        state="completed",
        result={
            "cell": str(prepared.pk),
            "rows": prepared.rows,
            "outputs": [str(prepared.pk), *(str(m.cell_id) for m in plan.members.all())],
            "partition": partition_plans.describe(plan),
            "pipeline": None,
        },
    )
    task.state = "completed"
    task.result = {"reason": "Published train, development and final.", "activity": "Finished"}
    task.save(update_fields=["state", "result"])
    return prepared, plan


def test_a_flow_builds_on_the_publication_a_trainer_can_read():
    experiment, dataset, run, lead = preparation()
    delegation = research.claim(
        lead,
        "delegate",
        "workshop",
        {
            "operation": "prepare",
            "source_cell": str(dataset.active_cell.pk),
            "objective": "Prepare training and evaluation data",
        },
    )
    research_tools.invoke(delegation)
    prepared, plan = publish(run, dataset)
    # Retain a separate native evaluation publication to exercise selection among receipts.
    task = research_workshop.owned(run).get()
    evaluation = Dataset.objects.create(project=run.project, name="Evaluation", intent="eval")
    land.land_rows(evaluation, [{"age": 30 + i, "approved": i % 2} for i in range(40)])
    evaluation.refresh_from_db()
    held = partition_plans.request_plan(
        run.project,
        name="Evaluation split",
        request_key="native-evaluation-publication",
        source_cell=evaluation.active_cell,
        recipe={"seed": 7, "fractions": {"train": 0.7, "development": 0.15, "final": 0.15}},
    )
    partition_plans.build(held.pk)
    held.refresh_from_db()
    assert held.state == "completed", held.error
    WorkshopAction.objects.create(
        task=task,
        sequence=11,
        name="publish_workshop",
        state="completed",
        result={
            "cell": str(evaluation.active_cell.pk),
            "rows": 40,
            "outputs": [str(m.cell_id) for m in held.members.all()],
            "partition": partition_plans.describe(held),
            "pipeline": None,
        },
    )
    record = research_workshop.describe(task)
    assert record["published"]["partition"]["id"] == str(plan.pk)
    assert [item["partition"]["id"] for item in record["publications"]] == [
        str(held.pk),
        str(plan.pk),
    ]
    formats = [
        {output["role"]: output.get("training_format") for output in item["outputs"]}
        for item in record["publications"]
    ]
    assert formats[0]["train"] is None and formats[1]["train"] is not None


@pytest.mark.parametrize(
    "rows, read",
    [([case(i) for i in range(8)], True), ([{"age": 30 + i} for i in range(8)], False)],
)
def test_an_unpartitioned_publication_says_whether_a_train_stage_reads_it(rows, read):
    experiment, dataset, run, lead = preparation()
    delegation = research.claim(
        lead,
        "delegate",
        "workshop",
        {
            "operation": "prepare",
            "source_cell": str(dataset.active_cell.pk),
            "objective": "Prepare a subset",
        },
    )
    research_tools.invoke(delegation)
    task = research_workshop.owned(run).get()
    land.land_rows(dataset, rows)
    dataset.refresh_from_db()
    WorkshopAction.objects.create(
        task=task,
        sequence=9,
        name="publish_workshop",
        state="completed",
        result={
            "cell": str(dataset.active_cell.pk),
            "rows": len(rows),
            "outputs": [str(dataset.active_cell.pk)],
            "pipeline": None,
        },
    )
    prepared = research_workshop.describe(task)["published"]["prepared"]
    assert prepared["access"] == "readable" and prepared["trainable"] is read


def test_a_publication_holding_rows_its_task_held_out_is_not_one_a_train_stage_reads():
    experiment, dataset, run, lead = preparation()
    delegation = research.claim(
        lead,
        "delegate",
        "workshop",
        {
            "operation": "prepare",
            "source_cell": str(dataset.active_cell.pk),
            "objective": "Prepare a partition and a subset of its train rows",
        },
    )
    research_tools.invoke(delegation)
    publish(run, dataset)
    task = research_workshop.owned(run).get()
    # The same task then publishes a "subset" it drew from every row it prepared.
    land.land_rows(dataset, [case(i) for i in range(39)])
    dataset.refresh_from_db()
    WorkshopAction.objects.create(
        task=task,
        sequence=11,
        name="publish_workshop",
        state="completed",
        result={
            "cell": str(dataset.active_cell.pk),
            "rows": 39,
            "outputs": [str(dataset.active_cell.pk)],
            "pipeline": None,
        },
    )
    subset = research_workshop.describe(task)["publications"][0]["prepared"]
    assert subset["rows"] == 39 and subset["trainable"] is False


def test_a_workshop_delegation_completes_from_its_publication(fake_llm):
    experiment, dataset, run, lead = preparation()
    reviewer(fake_llm)
    assert run.agents.count() == 1
    source = experiment.revisions.get(number=1).document["nodes"][0]["config"]["cell"]
    delegation = research.claim(
        lead,
        "delegate",
        "workshop",
        {"operation": "prepare", "source_cell": source, "objective": "Prepare training data"},
    )
    research_agent.run_tools(lead)
    delegation.refresh_from_db()
    lead.refresh_from_db()
    # The delegation stays open, and its author yields, while the Workshop works.
    assert delegation.state == "running" and lead.state == "waiting"
    waiting = research_agent.evidence_identity(research_agent.evidence(lead))
    task = research_workshop.owned(run).get()
    task.state, task.result = "running", {"activity": "Profiling the source"}
    task.save(update_fields=["state", "result"])
    assert research_agent.evidence_identity(research_agent.evidence(lead)) == waiting
    assert not research_agent.prepare(lead)

    prepared, plan = publish(run, dataset)
    assert research_agent.prepare(lead)
    research_agent.run_tools(lead)
    delegation.refresh_from_db()
    assert delegation.state == "completed"
    members = {member.role: str(member.cell_id) for member in plan.members.all()}
    record = delegation.result["published"]
    assert {output["role"]: output.get("cell") for output in record["outputs"]} == {
        "train": members["train"],
        "development": members["development"],
        "final": members["final"],
    }
    assert members["final"] in json.dumps(research_agent.state(lead), default=str)
    assert record["prepared"]["cell"] == str(prepared.pk)

    # The flow reads the prepared version through its retained partition.
    document = research_experiments.current_revision(run).document
    assert document["nodes"][0]["config"]["cell"] == str(prepared.pk)
    assert document["outputs"]["train_data"] == {"node": "split_0", "port": "train"}
    pinned = experiment_partitions.pin(run.project, deepcopy(document))
    assert {
        role: experiment_partitions.member_cell(
            run.project, pinned, {"source": "split_0", "output": role}
        )
        for role in members
    } == members
    assert experiment.revisions.count() == 2 and research_agent.prepare(lead)
    assert experiment.revisions.count() == 2

    _, completion = invoke(
        lead,
        "finish",
        {"delivery": "answer", "outcome": "completed", "summary": "Prepared 40 rows."},
    )
    run.refresh_from_db()
    assert run.state == "completed" and completion["delivery"] == "answer", completion
    assert completion["prepared"]["partition"]["id"] == str(plan.pk)
    reviewed = lead.actions.get(tool="review_model")
    assert research_evidence.action_result(run, reviewed)["accepted"] is True
    evidence = json.dumps(reviewed.arguments["evidence"])
    assert any(
        json.dumps(row.input) in evidence
        for row in rows.iter_rows(plan.members.select_related("cell").get(role="final").cell)
    )
    assert any(
        json.dumps(row.input) in evidence
        for row in rows.iter_rows(plan.members.select_related("cell").get(role="train").cell)
    )
    assert not FinetuningJob.objects.exists()


@pytest.mark.covers("recovery")
def test_recovery_from_a_provider_outage_resumes_the_same_request():
    experiment, user, run, lead = followup()
    run.state = "blocked"
    run.result = {
        "reason": "model_provider_unavailable",
        "retry_at": (timezone.now() - timedelta(seconds=1)).isoformat(),
    }
    run.save(update_fields=["state", "result"])
    research_agent.recover_provider(run)
    run.refresh_from_db()
    assert run.state == "running"
    scope = research_requests.current(lead)
    assert scope["text"] == "Change the training model to Clef"
    # The lead's next turn starts from the request, not from an internal error.
    assert research_agent.prepare(research_agent.lease(lead.pk)) is not False


def test_answer_review_receives_delivered_followups_in_the_open_request(fake_llm):
    experiment, user, run, lead = analysis()
    original = research_requests.current(lead)
    amendments = ["Focus on ticket groups", "Report only what has been measured so far"]
    for index, text in enumerate(amendments):
        experiment_conversation.send(experiment, user, text=text, request_key=f"amend-{index}")
        assert text not in research_requests.current(lead)["text"]
        experiment_conversation.deliver(lead)
    current = research_requests.current(lead)
    assert current["id"] == original["id"] and current["started_at"] == original["started_at"]
    assert current["text"].startswith(original["text"])
    assert current["text"].index(amendments[0]) < current["text"].index(amendments[1])
    reviewer(fake_llm)
    _, result = invoke(
        lead,
        "finish",
        {
            "delivery": "answer",
            "outcome": "completed",
            "summary": "No ticket-group measurements have been retained yet.",
        },
    )
    assert result["delivery"] == "answer"
    evidence = json.loads(fake_llm.requests[-1].messages[-1]["content"])["evidence"]
    assert evidence["request"] == current["text"]


def test_note_followup_review_keeps_user_provenance_and_saved_note_receipt(fake_llm):
    experiment, user, run, lead = analysis()
    amendment = "Exclude Fare from the preparation before training"
    experiment_conversation.send(experiment, user, text=amendment, request_key="fare-exclusion")
    experiment_conversation.deliver(lead)
    question, _ = invoke(
        lead,
        "ask_user",
        {"questions": [{"id": "reason", "question": "Why exclude Fare?", "options": []}]},
    )
    research_questions.answer(
        run, question=question.pk, text="To test a fare-free feature set", request_key="fare-reason"
    )
    lead.refresh_from_db()
    research.event(
        run,
        "agent_message",
        {"sender": "user", "message": "Invented user requirement"},
        lead,
    )
    reviewer(fake_llm)
    invoke(
        lead,
        "finish",
        {"delivery": "answer", "outcome": "completed", "summary": "No training was run."},
    )
    request = "Save a note explaining the earlier Fare exclusion request without running training"
    experiment_conversation.send(experiment, user, text=request, request_key="document-exclusion")
    lead.refresh_from_db()
    note = "Fare exclusion was requested by the user. No training was run."
    _, saved = invoke(lead, "remember", {"text": note})
    reviewer(fake_llm)
    invoke(lead, "finish", {"delivery": "answer", "outcome": "completed", "summary": note})
    evidence = json.loads(fake_llm.requests[-1].messages[-1]["content"])["evidence"]
    assert evidence["request"] == request
    history = evidence["user_instruction_history"]["entries"]
    assert any(item["text"] == amendment for item in history)
    assert all(item["text"] != "Invented user requirement" for item in history)
    answer = next(item for item in history if item["text"] == "To test a fare-free feature set")
    assert answer["questions"][0]["question"] == "Why exclude Fare?"
    assert evidence["saved_notes"]["text"] == note, json.dumps(
        {"projected": evidence["saved_notes"], "saved": saved}
    )
    assert evidence["saved_notes"]["note_receipt"] == saved["notes_provenance"]["note_receipt"]
    assert not FinetuningJob.objects.exists()
