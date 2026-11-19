import json
from copy import deepcopy
from uuid import uuid4

import pytest
from test_experiment_preflight import training_document
from test_research_experiments import setup_experiment, split_document, start

from overbae.core.errors import InputValidationError
from overbae.models import FinetuningJob, ResearchAssignment
from overbae.services import (
    experiment_conversation,
    research,
    research_agent,
    research_catalogue,
    research_experiments,
    research_requests,
    research_tools,
)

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


def patch(revision=2, value="Cloudflare/clef", node="train", path=None):
    return {
        "operation": "patch",
        "revision": revision,
        "changes": [{"node": node, "path": path or ["config", "model", "model"], "value": value}],
    }


def test_edit_request_preserves_recipe_and_completes_from_native_receipt():
    experiment, user, run, lead = followup()
    before = deepcopy(experiment.revisions.get(number=2).document)
    assert [d["function"]["name"] for d in research_catalogue.definitions(lead)] == [
        "request_scope"
    ]
    invoke(lead, "request_scope", {"mode": "edit"})
    action, result = invoke(lead, "experiment", patch())
    current = research_experiments.current_revision(run)
    expected = deepcopy(before)
    next(n for n in expected["nodes"] if n["id"] == "train")["config"]["model"]["model"] = (
        "Cloudflare/clef"
    )
    assert current.document == expected
    assert result["fingerprint"] == current.fingerprint
    assert not result["validation"]["ready"]  # Saving a draft does not waive execution admission.
    _, completion = invoke(
        lead, "finish", {"outcome": "completed", "summary": "Changed the training model to Clef."}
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


@pytest.mark.parametrize(
    "tool,arguments",
    [
        ("experiment", {"operation": "run", "revision": 2}),
        ("experiment", {"operation": "revise", "revision": 2, "remove_nodes": ["train"]}),
        ("workspace", {"operation": "python", "code": "print('execute')"}),
        ("request_scope", {"mode": "continue"}),
    ],
)
def test_edit_scope_rejects_execution_and_scope_escalation(tool, arguments):
    _, _, _, lead = followup()
    invoke(lead, "request_scope", {"mode": "edit"})
    with pytest.raises(InputValidationError, match="scope"):
        invoke(lead, tool, arguments)
    assert not FinetuningJob.objects.exists()


@pytest.mark.parametrize(
    "arguments,error",
    [
        (patch(revision=1), "experiment changed"),
        (patch(value="made-up/model"), "exact training model"),
        (patch(node="missing"), "Unknown node"),
        (patch(path=["config", "missing", "model"]), "Unknown parent"),
        (patch(node="data_0", path=["config", "cell"]), "data bindings"),
    ],
)
def test_invalid_patch_is_atomic(arguments, error):
    experiment, _, _, lead = followup()
    invoke(lead, "request_scope", {"mode": "edit"})
    with pytest.raises(InputValidationError, match=error):
        invoke(lead, "experiment", arguments)
    assert experiment.revisions.count() == 2


def test_edit_completion_requires_current_request_receipt():
    _, _, _, lead = followup()
    invoke(lead, "request_scope", {"mode": "edit"})
    with pytest.raises(InputValidationError, match="verified saved edit"):
        invoke(lead, "finish", {"outcome": "completed", "summary": "Done"})


def test_latest_user_revision_prevents_stale_agent_overwrite():
    experiment, _, run, lead = followup()
    invoke(lead, "request_scope", {"mode": "edit"})
    user_document = deepcopy(experiment.revisions.get(number=2).document)
    user_document["nodes"][0]["title"] = "User-selected title"
    research_experiments.revise(
        experiment, expected_version=2, document=user_document, request_key="user-edit"
    )
    assert research_experiments.current_revision(run).number == 3
    with pytest.raises(InputValidationError, match="experiment changed"):
        invoke(lead, "experiment", patch(revision=2))
    invoke(lead, "experiment", patch(revision=3))
    assert (
        research_experiments.current_revision(run).document["nodes"][0]["title"]
        == "User-selected title"
    )


def test_continuation_restores_research_authority_and_retains_original_evidence():
    _, _, run, lead = followup()
    original = run.specification.copy()
    invoke(lead, "request_scope", {"mode": "continue"})
    assert research_requests.projection(lead) is None
    assert research_requests.permits(lead, "experiment", {"operation": "run"})
    assert run.specification == original
    assert "working_brief" in research_agent.messages(lead)[1]["content"]


def test_patch_retry_reuses_revision_without_duplicate_mutation():
    experiment, _, _, lead = followup()
    invoke(lead, "request_scope", {"mode": "edit"})
    action = research.claim(lead, "patch-once", "experiment", patch())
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
    invoke(lead, "request_scope", {"mode": "edit"})
    invoke(lead, "experiment", patch())
    invoke(
        lead, "finish", {"outcome": "completed", "summary": "Changed the training model to Clef."}
    )
    run.refresh_from_db()
    assert run.state == "completed"
    assert run.agents.count() == 1


def test_new_research_request_retains_independent_verification():
    experiment, user, _ = setup_experiment()
    run = experiment_conversation.send(
        experiment, user, text="Train and evaluate the model", request_key="execute"
    )
    lead = run.agents.get(parent__isnull=True)
    invoke(lead, "request_scope", {"mode": "continue"})
    assert run.agents.filter(role="evaluation").count() == 1


def test_execution_scope_replaces_classification_snapshot_with_current_flow():
    experiment, user, _ = setup_experiment()
    run = experiment_conversation.send(
        experiment, user, text="Transform this data for training", request_key="prepare"
    )
    lead = run.agents.get(parent__isnull=True)
    lead.messages = research_agent.messages(lead)
    lead.save(update_fields=["messages"])
    invoke(lead, "request_scope", {"mode": "continue"})
    document = split_document(experiment)
    document["nodes"][0]["title"] = "Inspected source"
    document["outputs"] = {"training": {"node": "split", "port": "train"}}
    invoke(lead, "experiment", {"operation": "plan", "revision": 1, "document": document})
    initial = json.loads(research_agent.messages(lead)[1]["content"])
    assert initial["assignment"] == str(run.pk)
    assert initial["experiment"]["revision"] == 2
    assert initial["experiment"]["document"]["nodes"][0]["title"] == "Inspected source"
    assert "request" not in initial


def test_model_edit_removes_equal_executor_binding_without_changing_recipe():
    experiment, _, run, lead = followup()
    original = deepcopy(experiment.revisions.get(number=2).document)
    # Retained historical definitions may duplicate executor-owned bindings.
    train = next(n for n in original["nodes"] if n["id"] == "train")
    train["operation"]["arguments"]["arguments"]["allowed_models"] = [
        train["config"]["model"]["model"]
    ]
    experiment.revisions.filter(number=2).update(document=original)
    invoke(lead, "request_scope", {"mode": "edit"})
    invoke(lead, "experiment", patch())
    updated = next(
        n
        for n in research_experiments.current_revision(run).document["nodes"]
        if n["id"] == "train"
    )
    assert "allowed_models" not in updated["operation"]["arguments"]["arguments"]
    assert updated["config"]["trial"] == train["config"]["trial"]


def test_followup_waits_for_verified_edit_then_gets_its_own_scope():
    experiment, user, run, lead = followup()
    invoke(lead, "request_scope", {"mode": "edit"})
    experiment_conversation.send(
        experiment, user, text="Use Clef Flash instead", request_key="next-edit"
    )
    experiment_conversation.deliver(lead)
    assert run.user_messages.get(request_key="next-edit").state == "pending"
    invoke(lead, "experiment", patch())
    invoke(lead, "finish", {"outcome": "completed", "summary": "Changed to Clef"})
    run.refresh_from_db()
    assert run.state == "running"
    experiment_conversation.deliver(lead)
    assert research_requests.current(lead)["text"] == "Use Clef Flash instead"
    assert research_requests.current(lead)["mode"] == "pending"
    invoke(lead, "request_scope", {"mode": "edit"})
    invoke(lead, "experiment", patch(revision=3, value="Cloudflare/clef-flash"))
    invoke(lead, "finish", {"outcome": "completed", "summary": "Changed to Clef Flash"})
    run.refresh_from_db()
    assert run.state == "completed"
    assert run.events.filter(kind="request_completed").count() == 2
    assert not run.user_messages.filter(state="pending").exists()
    assert not FinetuningJob.objects.exists()
