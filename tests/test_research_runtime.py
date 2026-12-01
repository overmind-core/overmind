from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone
from rest_framework.test import APIClient
from test_research_experiments import setup_experiment, start
from test_research_questions import question_run
from test_training_campaigns import campaign_setup, proposal

from agent_runtime.research_disposition import execution_exit_code
from overbae.core.errors import InputValidationError
from overbae.models import ResearchAction, ResearchEvent
from overbae.services import (
    experiment_conversation,
    research,
    research_agent,
    research_experiments,
    research_questions,
    research_runtime,
    research_sdk,
    research_tools,
)

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


@pytest.mark.parametrize(
    "status,errors,reason,failed",
    [
        ("stuck", [], None, True),
        ("error", ["ProviderError"], None, True),
        ("error", ["MaxIterationsReached"], None, False),
        ("error", ["MaxIterationsReached", "ProviderError"], None, True),
        ("error", ["MarketplaceLoadError", "MaxIterationsReached"], None, False),
        ("finished", [], "amendment", False),
        ("finished", [], None, False),
        ("paused", [], "wait", False),
        ("paused", [], "platform_stop", False),
        ("paused", ["PluginLoadError"], "wait", False),
        ("finished", ["PluginLoadError"], None, False),
        ("paused", [], None, True),
    ],
)
def test_sdk_process_disposition_distinguishes_failure_from_execution_slice(
    status, errors, reason, failed
):
    assert bool(execution_exit_code(status, errors=errors, stop_reason=reason)) is failed


def test_sdk_transport_failure_cannot_be_overwritten_by_an_accepted_wait():
    assert execution_exit_code("paused", stop_reason="wait", transport_failed=True) != 0


def test_bootstrap_retains_contract_and_rejects_corrupted_session_binding():
    client, agent, _, _, _ = session()
    first = client.post("/api/internal/research/bootstrap/", {}, format="json")
    assert first.status_code == 200, first.data
    agent.refresh_from_db()
    retained = agent.checkpoint_manifest["runtime_contract"]
    second = client.post("/api/internal/research/bootstrap/", {}, format="json")
    assert second.status_code == 200, second.data
    assert second.data["tools"] == first.data["tools"]
    assert second.data["prompt"] == first.data["prompt"]
    retained["conversation"] = str(uuid4())
    agent.save(update_fields=["checkpoint_manifest"])
    refused = client.post("/api/internal/research/bootstrap/", {}, format="json")
    assert refused.status_code == 400, refused.data


def test_historical_contract_restore_requires_idle_exact_session_and_preserves_prompt():
    client, agent, _, _, _ = session()
    agent.checkpoint_manifest.pop("runtime_contract")
    agent.save(update_fields=["checkpoint_manifest"])
    missing = client.post("/api/internal/research/bootstrap/", {}, format="json")
    assert missing.status_code == 400, missing.data
    publish(client, agent, kind="message", role="user", text="Retained earlier request")
    missing = client.post("/api/internal/research/bootstrap/", {}, format="json")
    assert missing.status_code == 400, missing.data
    manifest = {
        "sdk": "1.64.1",
        "prompt": "Earlier conversation instructions",
        "tools": [{"name": "finish"}],
    }
    args = {
        "conversation": agent.sdk_conversation_id,
        "release": agent.sdk_release,
        "epoch": agent.execution_epoch,
        "manifest": manifest,
    }
    with pytest.raises(InputValidationError):
        research_runtime.restore_contract(agent.pk, **args)
    agent.lease_expires_at = timezone.now() - timedelta(seconds=1)
    agent.save(update_fields=["lease_expires_at"])
    with pytest.raises(InputValidationError):
        research_runtime.restore_contract(agent.pk, **{**args, "epoch": agent.execution_epoch + 1})
    research_runtime.restore_contract(agent.pk, **args)
    agent.refresh_from_db()
    agent.lease_expires_at = timezone.now() + timedelta(minutes=4)
    agent.save(update_fields=["lease_expires_at"])
    restored = client.post("/api/internal/research/bootstrap/", {}, format="json")
    assert restored.status_code == 200, restored.data
    assert restored.data["prompt"] == manifest["prompt"]
    assert restored.data["tools"] == manifest["tools"]
    assert ResearchEvent.objects.filter(agent=agent, kind="runtime_contract_restored").count() == 1


def test_console_shows_accepted_answer_once_and_preserves_later_messages():
    client, agent, experiment, _, _ = session()
    summary = "Measured candidate accuracy is 0.75 on four examples."
    action = research.claim(agent, "accepted-answer", "finish", {})
    research.complete(
        action, {"summary": summary, "delivery": "answer", "outcome": "completed"}, cost=0
    )
    publish(client, agent, kind="message", role="assistant", text=summary)
    first = experiment_conversation.conversation(experiment)
    assert sum(item["text"] == summary for item in first) == 1
    publish(client, agent, kind="message", role="user", text="Repeat the measured result")
    publish(client, agent, kind="message", role="assistant", text=summary)
    later = experiment_conversation.conversation(experiment)
    assert sum(item["text"] == summary for item in later) == 2


def test_sdk_wait_resumes_on_answer_or_changed_execution_evidence():
    _, _, assignment, agent, action = question_run()
    assert research_sdk.waiting(agent)
    research_questions.answer(
        assignment, question=action.pk, text="Use outcome", request_key="sdk-answer"
    )
    assert not research_sdk.waiting(agent)
    assert any(
        item.get("message") == "Use outcome"
        for item in research_agent.evidence(agent)["inbox"]["messages"]
    )
    agent.wake = {
        "after": (timezone.now() + timedelta(minutes=10)).isoformat(),
        "evidence": research_agent.evidence_identity(research_agent.evidence(agent)),
    }
    assert research_sdk.waiting(agent)
    research.event(
        assignment,
        "agent_message",
        {"sender": "user", "recipient": str(agent.pk), "message": "Amended protocol"},
        agent,
    )
    assert not research_sdk.waiting(agent)


def session(*, experiment=None, user=None, dataset=None):
    if experiment is None:
        experiment, user, dataset = setup_experiment()
    assignment = start(experiment, user)
    agent = research_agent.lease(assignment.agents.get(parent__isnull=True).pk)
    agent.sdk_conversation_id = uuid4()
    agent.execution_epoch = 1
    agent.save(update_fields=["sdk_conversation_id", "execution_epoch"])
    research_runtime.initialize_contract(agent)
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {research_runtime.token(agent)}")
    return client, agent, experiment, user, dataset


def publish(client, agent, **payload):
    previous = (
        ResearchEvent.objects.filter(agent=agent, sdk_event_id__isnull=False)
        .order_by("-sdk_sequence")
        .first()
    )
    event = {
        "id": str(uuid4()),
        "parent_id": previous.sdk_event_id if previous else None,
        "timestamp": timezone.now().isoformat(),
        **payload,
    }
    response = client.post(
        "/api/internal/research/events/",
        {"sequence": previous.sdk_sequence + 1 if previous else 0, "event": event},
        format="json",
    )
    assert response.status_code == 200, response.data
    return event


def dispatch(client, event, **changes):
    return client.post(
        "/api/internal/research/tools/",
        {
            "action_id": event["id"],
            "tool": event["tool"],
            "arguments": event["arguments"],
            **changes,
        },
        format="json",
    )


def test_serializer_rejection_preserves_actionable_fields_without_unknown_effect(
    settings, tmp_path
):
    campaign, _ = campaign_setup(settings, tmp_path)
    experiment = research_experiments.create(
        campaign.project,
        campaign.created_by,
        name="Training validation",
        objective="Train a decision model",
        cells=[],
        request_key="training-validation",
    )
    client, agent, _, _, _ = session(experiment=experiment, user=campaign.created_by)
    campaign.research_assignment = agent.assignment
    campaign.decision_owner = "research"
    campaign.decision_agent = agent
    campaign.save(update_fields=["research_assignment", "decision_owner", "decision_agent"])
    arguments = {
        "operation": "propose",
        "campaign": str(campaign.pk),
        "arguments": proposal(
            hyperparameters={
                "max_steps": 8,
                "pre_training_baseline": True,
                "monitoring": {"initial": False},
            }
        ),
    }
    event = publish(client, agent, kind="action", tool="training", arguments=arguments)
    response = dispatch(client, event)
    assert response.status_code == 200, response.data
    assert response.data["status"] == "failed", response.data
    assert "hyperparameters" in response.data["data"].get("details", {}), response.data
    assert "pre_training_baseline" in str(response.data["data"]["details"])
    assert not campaign.trials.exists()
    assert not campaign.project.finetuning_jobs.exists()
    assert dispatch(client, event).data == response.data


def test_native_dispatch_requires_exact_retained_action_and_replays_its_receipt():
    client, agent, _, _, dataset = session()
    arguments = {"operation": "read", "reference": f"cell:{dataset.active_cell.pk}"}
    invented = {"id": str(uuid4()), "tool": "explore_context", "arguments": arguments}
    assert dispatch(client, invented).status_code == 400
    event = publish(client, agent, kind="action", tool="explore_context", arguments=arguments)
    assert dispatch(client, event, arguments={"operation": "catalog"}).status_code == 400
    assert not ResearchAction.objects.filter(request_key__startswith="sdk:").exists()
    first = dispatch(client, event)
    assert first.status_code == 200, first.data
    assert first.data["status"] == "completed"
    assert dispatch(client, event).data == first.data
    assert ResearchAction.objects.filter(request_key__startswith="sdk:").count() == 1


@pytest.mark.parametrize("lost_state", ["running", "unknown"])
@pytest.mark.parametrize("operation", ["workshop", "training"])
def test_sdk_recovers_admitted_operation_without_resubmission(
    settings, tmp_path, lost_state, operation
):
    if operation == "training":
        campaign, _ = campaign_setup(settings, tmp_path)
        experiment = research_experiments.create(
            campaign.project,
            campaign.created_by,
            name="Receipt recovery",
            objective="Train a decision model",
            cells=[],
            request_key="receipt-recovery",
        )
        client, agent, experiment, user, _ = session(
            experiment=experiment, user=campaign.created_by
        )
        campaign.research_assignment = agent.assignment
        campaign.decision_owner = "research"
        campaign.decision_agent = agent
        campaign.save(update_fields=["research_assignment", "decision_owner", "decision_agent"])
        arguments = {
            "operation": "propose",
            "campaign": str(campaign.pk),
            "arguments": proposal(),
        }
    else:
        client, agent, experiment, user, dataset = session()
        arguments = {
            "operation": "prepare",
            "source_cell": str(dataset.active_cell.pk),
            "objective": "Prepare decision training data",
        }
    event = publish(client, agent, kind="action", tool=operation, arguments=arguments)
    admitted = dispatch(client, event)
    assert admitted.status_code == 200, admitted.data
    assert admitted.data["status"] == "completed", admitted.data
    action = ResearchAction.objects.get(request_key=f"sdk:{event['id']}")
    # Lose only the transport settlement; the owner has already admitted its work.
    action.state = lost_state
    action.result = {}
    action.completed_at = None
    action.save(update_fields=["state", "result", "completed_at"])
    experiment_conversation.send(
        experiment,
        user,
        text="Keep existing work; do not launch another job",
        request_key="recover-amendment",
    )
    original_token = research_runtime.token(agent)
    original_lease = agent.lease
    agent.lease = uuid4()
    agent.save(update_fields=["lease"])
    assert not research_agent.settle_tool(agent, action, {"invented": True}, fence=original_lease)
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {original_token}")
    assert dispatch(client, event).status_code in {401, 403}
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {research_runtime.token(agent)}")
    recovered = dispatch(client, event)
    assert recovered.status_code == 200, recovered.data
    assert recovered.data["status"] == "completed"
    assert recovered.data["receipt"] == admitted.data["receipt"]
    if operation == "training":
        assert recovered.data["data"] == admitted.data["data"]
        assert campaign.trials.count() == 1
        assert campaign.project.finetuning_jobs.count() == 1
    else:
        assert agent.assignment.workshop_tasks.count() == 1
        task = agent.assignment.workshop_tasks.get()
        assert recovered.data["data"]["task"] == admitted.data["data"]["task"] == str(task.pk)
        assert recovered.data["data"]["state"] == task.state


@pytest.mark.parametrize("lost_state", ["running", "unknown"])
def test_sdk_does_not_readmit_when_no_native_receipt_exists(lost_state):
    client, agent, _, _, dataset = session()
    arguments = {
        "operation": "prepare",
        "source_cell": str(dataset.active_cell.pk),
        "objective": "Prepare decision data",
    }
    event = publish(client, agent, kind="action", tool="workshop", arguments=arguments)
    action = research.claim(agent, f"sdk:{event['id']}", "workshop", arguments)
    action.state = lost_state
    action.save(update_fields=["state"])
    response = dispatch(client, event)
    assert response.status_code == 200, response.data
    assert response.data["status"] == "unknown"
    assert not agent.assignment.workshop_tasks.exists()


@pytest.mark.parametrize("admitted", [False, True])
def test_sdk_tool_error_is_not_a_native_effect_or_completion_receipt(admitted):
    client, agent, _, _, dataset = session()
    event = publish(
        client,
        agent,
        kind="action",
        tool="explore_context",
        tool_call_id="interrupted-call",
        arguments={"operation": "read", "reference": f"cell:{dataset.active_cell.pk}"},
    )
    if admitted:
        receipt = dispatch(client, event).data
    publish(
        client,
        agent,
        kind="tool_error",
        tool="explore_context",
        tool_call_id="interrupted-call",
        text="Tool interrupted",
        classification={"kind": "unknown", "retryable": False},
    )
    actions = ResearchAction.objects.filter(agent=agent, request_key=f"sdk:{event['id']}")
    assert actions.count() == int(admitted)
    if admitted:
        assert dispatch(client, event).data == receipt
    agent.refresh_from_db()
    agent.assignment.refresh_from_db()
    assert agent.assignment.state == "running"
    assert agent.state not in research.TERMINAL


def test_preparation_source_rule_failure_retains_actionable_error_not_unknown():
    client, agent, _, _, dataset = session()
    event = publish(
        client,
        agent,
        kind="action",
        tool="platform",
        arguments={
            "name": "prepare_dataset",
            "arguments": {
                "dataset": str(dataset.pk),
                "source_cell": str(dataset.active_cell.pk),
                "source_fingerprint": dataset.active_cell.fingerprint,
                "spec": {
                    "target": {
                        "column": "expected_output",
                        "question": "Is this case positive?",
                        "options": [
                            {"value": "yes", "label": "yes", "meaning": "Positive"},
                            {"value": "no", "label": "no", "meaning": "Negative"},
                        ],
                    },
                    "inputs": [{"name": "input", "sql": '"input"'}],
                    "excluded": [
                        {"column": "input", "reason": "identifier"},
                        {"column": "messages", "reason": "outcome"},
                    ],
                },
            },
        },
    )
    response = dispatch(client, event)
    assert response.status_code == 200, response.data
    assert response.data["status"] == "failed"
    assert response.data["data"]["type"] == "DatasetError"
    assert "excluded" in response.data["data"]["error"]
    assert dispatch(client, event).data == response.data


def test_unread_amendment_stops_new_action_but_preserves_completed_receipt():
    client, agent, experiment, user, dataset = session()
    event = publish(
        client,
        agent,
        kind="action",
        tool="explore_context",
        arguments={"operation": "read", "reference": f"cell:{dataset.active_cell.pk}"},
    )
    first = dispatch(client, event)
    assert first.status_code == 200, first.data
    experiment_conversation.send(
        experiment,
        user,
        text="Only answer my question; do not change the workflow",
        request_key="amend",
    )
    pending = publish(
        client,
        agent,
        kind="action",
        tool="experiment",
        arguments={"operation": "remove", "stages": ["train"]},
    )
    result = dispatch(client, pending)
    assert result.status_code == 200, result.data
    assert result.data["status"] == "denied"
    assert result.data["data"]["reason"] == "unread_user_message"
    (withheld,) = [
        message
        for message in experiment_conversation.conversation(experiment)
        if message["id"] == f"{agent.assignment_id}:{result.data['receipt']}"
    ]
    assert withheld["status"] == "refused"
    assert dispatch(client, event).data == first.data
    experiment.refresh_from_db()
    assert experiment.version == 1


def test_removed_followup_is_never_delivered_and_blocks_no_tool():
    client, agent, experiment, user, dataset = session()
    experiment_conversation.send(experiment, user, text="Translate every row", request_key="queued")
    message = agent.assignment.user_messages.get()
    experiment_conversation.control(
        experiment,
        message=str(message.pk),
        command="remove",
        revision=message.revision,
        request_key="remove",
    )
    heartbeat = client.post("/api/internal/research/heartbeat/", {}, format="json")
    assert heartbeat.status_code == 200, heartbeat.data
    assert heartbeat.data["messages"] == []
    bootstrap = client.post("/api/internal/research/bootstrap/", {}, format="json")
    assert bootstrap.data["messages"] == []
    event = publish(
        client,
        agent,
        kind="action",
        tool="explore_context",
        arguments={"operation": "read", "reference": f"cell:{dataset.active_cell.pk}"},
    )
    assert dispatch(client, event).data["status"] == "completed"


@pytest.mark.parametrize("invalid", ["role", "order", "removed", "text"])
def test_inbox_acknowledgement_requires_ordered_matching_user_event(invalid):
    client, agent, experiment, user, _ = session()
    experiment_conversation.send(experiment, user, text="First amendment", request_key="first")
    experiment_conversation.send(experiment, user, text="Second amendment", request_key="second")
    messages = list(agent.assignment.user_messages.order_by("position", "created_at"))
    message = messages[1] if invalid == "order" else messages[0]
    if invalid == "removed":
        experiment_conversation.control(
            experiment,
            message=str(message.pk),
            command="remove",
            revision=message.revision,
            request_key="remove",
        )
    event = publish(
        client,
        agent,
        kind="message",
        role="assistant" if invalid == "role" else "user",
        sender=str(message.pk),
        text="Changed text" if invalid == "text" else message.text,
    )
    result = client.post(
        "/api/internal/research/messages/",
        {"message_id": str(message.pk), "event_id": event["id"]},
        format="json",
    )
    assert result.status_code == 400, result.data
    message.refresh_from_db()
    assert message.sdk_event_id is None
    assert not ResearchEvent.objects.filter(
        kind="agent_message", payload__user_message=str(message.pk)
    ).exists()


def test_amendment_at_revision_admission_blocks_new_edits_but_not_retained_replay():
    client, agent, experiment, user, dataset = session()
    arguments = {
        "operation": "stage",
        "id": "copy",
        "kind": "data",
        "settings": {"cell": str(dataset.active_cell.pk)},
    }
    admitted = research.claim(agent, f"sdk:{uuid4()}", "experiment", arguments)
    first = research_tools.invoke(admitted)
    experiment.refresh_from_db()
    assert experiment.version == 2
    pending = research.claim(
        agent,
        f"sdk:{uuid4()}",
        "experiment",
        {
            "operation": "stage",
            "id": "replacement",
            "kind": "data",
            "settings": {
                "cell": str(
                    experiment.revisions.get(number=1).document["nodes"][0]["config"]["cell"]
                )
            },
        },
    )
    experiment_conversation.send(
        experiment, user, text="Stop editing; answer only", request_key="racing-amendment"
    )
    with pytest.raises(InputValidationError, match="pending user message"):
        research_tools.invoke(pending)
    replay = research_tools.invoke(admitted)
    assert replay["revision"] == first["revision"]
    assert research_agent.settle_tool(agent, admitted, first, fence=agent.lease)
    experiment.refresh_from_db()
    assert experiment.version == 2


def test_valid_inbox_acknowledgement_replays_without_duplicate_delivery():
    client, agent, experiment, user, _ = session()
    experiment_conversation.send(
        experiment, user, text="Keep the exact attached input", request_key="followup"
    )
    message = agent.assignment.user_messages.get()
    event = publish(
        client, agent, kind="message", role="user", sender=str(message.pk), text=message.text
    )
    body = {"message_id": str(message.pk), "event_id": event["id"]}
    for _ in range(2):
        response = client.post("/api/internal/research/messages/", body, format="json")
        assert response.status_code == 204, response.data
    assert (
        ResearchEvent.objects.filter(
            kind="agent_message", payload__user_message=str(message.pk)
        ).count()
        == 1
    )
