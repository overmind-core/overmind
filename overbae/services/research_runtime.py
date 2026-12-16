import hashlib
import json
import logging
from datetime import timedelta
from uuid import UUID, uuid4

from django.conf import settings
from django.core import signing
from django.db import transaction
from django.utils import timezone
from pydantic import ValidationError
from rest_framework.exceptions import ValidationError as SerializerValidationError

from agent_runtime.research_events import SDKProjection
from agent_runtime.tool_contract import ToolArgumentsError
from overbae.core.errors import DatasetError, InputValidationError
from overbae.core.model_registry import openrouter_configured, openrouter_slug
from overbae.models import BillingService, ResearchAgent, ResearchAssignment, ResearchEvent
from overbae.services import (
    agent_mcp,
    billing_ledger,
    model_catalog,
    model_meter,
    research,
    research_agent,
    research_continuity,
    research_requests,
    research_science,
    research_team,
    research_tools,
)
from overbae.services.research_catalogue import definitions
from overbae.services.research_contract import TOOLS

TOKEN_SALT = "research-runtime"
TOKEN_MAX_AGE = 900
# The runner's model client keeps one key for its whole conversation. The key is bound to the
# session's lease, which the heartbeat extends and a new launch replaces.
MODEL_SALT = "research-model"
MODEL_TOKEN_MAX_AGE = 24 * 3600
# What a runner's chat completion may carry to the provider.
MODEL_REQUEST = {
    "messages",
    "tools",
    "tool_choice",
    "parallel_tool_calls",
    "temperature",
    "top_p",
    "max_tokens",
    "max_completion_tokens",
    "stop",
    "seed",
    "response_format",
    "reasoning",
    "reasoning_effort",
    "stream",
}
MODEL_OUTPUT_TOKENS = 5000


class ModelCallRefusedError(InputValidationError):
    """The run allows no more model calls."""


logger = logging.getLogger(__name__)


def bootstrap(identity):
    with transaction.atomic():
        agent = locked_agent(identity)
        agent = ResearchAgent.objects.select_related(
            "assignment__project",
            "assignment__created_by",
            "assignment__context",
            "assignment__experiment_revision",
        ).get(pk=agent.pk)
        contract = conversation_contract(agent)
    if not openrouter_configured():
        raise InputValidationError("The research model provider is not configured")
    # The runner reaches the model only through this platform, which meters every call. Its
    # key opens that relay for this session alone; the provider's key never leaves here.
    return {
        "conversation_id": str(agent.sdk_conversation_id),
        # LiteLLM's OpenRouter provider keeps every model on chat completions, the one route
        # the relay serves; its OpenAI provider sends a GPT-5 call with tools to /responses.
        "model": f"openrouter/{openrouter_slug(agent.model)}",
        "api_key": model_token(agent),
        "base_url": f"{settings.RESEARCH_CALLBACK_URL.rstrip('/')}/model",
        "prompt": contract["prompt"],
        "context": research_agent.packet(agent),
        "tools": contract["tools"],
        "messages": pending_messages(agent),
        "projected_sequence": agent.projected_event_sequence,
        "required_actions": [
            key.removeprefix("sdk:")
            for key in agent.actions.filter(request_key__startswith="sdk:").values_list(
                "request_key", flat=True
            )
        ],
    }


def conversation_contract(agent):
    retained = agent.checkpoint_manifest.get("runtime_contract")
    if retained:
        payload = retained["payload"]
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        if (
            retained["digest"] != digest
            or retained["conversation"] != str(agent.sdk_conversation_id)
            or retained["release"] != agent.sdk_release
        ):
            raise InputValidationError(
                "The retained conversation contract does not match this session"
            )
        return payload
    raise InputValidationError(
        "Restore this conversation's original runtime contract before resuming"
    )


def initialize_contract(agent):
    payload = {
        "prompt": research_agent.system(agent),
        "tools": [entry["function"] for entry in definitions(agent)],
    }
    retain_contract(agent, payload)


def retain_contract(agent, payload):
    agent.checkpoint_manifest = {
        **agent.checkpoint_manifest,
        "runtime_contract": {
            "version": 1,
            "conversation": str(agent.sdk_conversation_id),
            "release": agent.sdk_release,
            "payload": payload,
            "digest": hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest(),
        },
    }
    agent.save(update_fields=["checkpoint_manifest"])


@transaction.atomic
def restore_contract(agent_id, *, conversation, release, epoch, manifest):
    agent = ResearchAgent.objects.select_for_update().get(pk=agent_id)
    if (
        str(agent.sdk_conversation_id) != str(conversation)
        or agent.sdk_release != release
        or agent.execution_epoch != epoch
        or (agent.lease_expires_at and agent.lease_expires_at > timezone.now())
    ):
        raise InputValidationError(
            "Restore requires the exact idle conversation, release and epoch"
        )
    if (
        set(manifest) != {"sdk", "prompt", "tools"}
        or not isinstance(manifest["sdk"], str)
        or not isinstance(manifest["prompt"], str)
        or not isinstance(manifest["tools"], list)
        or not manifest["tools"]
    ):
        raise InputValidationError("Supply the original SDK runtime manifest")
    payload = {"prompt": manifest["prompt"], "tools": manifest["tools"]}
    if agent.checkpoint_manifest.get("runtime_contract"):
        if conversation_contract(agent) != payload:
            raise InputValidationError("The conversation already has a different retained contract")
        return
    retain_contract(agent, payload)
    ResearchEvent.objects.create(
        assignment_id=agent.assignment_id,
        agent=agent,
        kind="runtime_contract_restored",
        payload={
            "conversation": str(conversation),
            "release": release,
            "epoch": epoch,
            "sdk": manifest["sdk"],
            "digest": agent.checkpoint_manifest["runtime_contract"]["digest"],
        },
    )


def pending_messages(agent):
    return list(
        research_requests.undelivered(agent.assignment)
        .order_by("position", "created_at")
        .values("id", "text", "position")
    )


@transaction.atomic
def heartbeat(identity):
    agent = locked_agent(identity)
    if agent.assignment.state == "running" and agent.state not in research.TERMINAL:
        agent.lease_expires_at = timezone.now() + timedelta(seconds=240)
        agent.save(update_fields=["lease_expires_at"])
    return {
        "token": token(agent),
        "state": agent.assignment.state,
        "agent_state": agent.state,
        "messages": pending_messages(agent),
    }


@transaction.atomic
def acknowledge_message(identity, *, message_id, event_id):
    agent = locked_agent(identity)
    event = ResearchEvent.objects.filter(agent=agent, sdk_event_id=str(event_id)).first()
    if (
        event is None
        or event.payload.get("kind") != "message"
        or event.payload.get("role") != "user"
        or event.payload.get("sender") != str(message_id)
    ):
        raise InputValidationError("Message delivery requires its retained SDK event")
    message = agent.assignment.user_messages.select_for_update().get(pk=message_id)
    if message.sdk_event_id:
        if message.sdk_event_id != str(event_id):
            raise InputValidationError("The message is already bound to another SDK event")
        return
    pending = pending_messages(agent)
    if not pending or str(pending[0]["id"]) != str(message_id):
        raise InputValidationError("Deliver eligible inbox messages in order")
    if event.payload["text"] != message.text:
        raise InputValidationError("The delivered message differs from its retained text")
    scope = research_requests.current(agent)
    settled = scope and research_requests.settled(agent.assignment, scope)
    message.sdk_event_id = str(event_id)
    message.delivered_at = timezone.now()
    message.state = "delivered"
    message.revision += 1
    message.save(update_fields=["sdk_event_id", "delivered_at", "state", "revision"])
    research.event(
        agent.assignment,
        "agent_message",
        {
            "sender": "user",
            "recipient": str(agent.pk),
            "message": message.text,
            "user_message": str(message.pk),
            "artifacts": [],
        },
        agent,
    )
    if settled:
        research.event(
            agent.assignment,
            "request_received",
            {"instructions": message.text, "message": str(message.pk)},
        )


def session_identity(agent):
    if not agent.sdk_conversation_id or not agent.lease:
        raise InputValidationError("The SDK session has no execution lease")
    return {
        "project": str(agent.assignment.project_id),
        "assignment": str(agent.assignment_id),
        "agent": str(agent.pk),
        "conversation": str(agent.sdk_conversation_id),
        "epoch": agent.execution_epoch,
        "lease": str(agent.lease),
    }


def token(agent):
    return signing.dumps(session_identity(agent), salt=TOKEN_SALT)


def model_token(agent):
    return signing.dumps(session_identity(agent), salt=MODEL_SALT)


def authenticate_model(value):
    return authenticate(value, salt=MODEL_SALT, max_age=MODEL_TOKEN_MAX_AGE)


def authenticate(value, *, salt=TOKEN_SALT, max_age=TOKEN_MAX_AGE):
    identity = signing.loads(value, salt=salt, max_age=max_age)
    agent = ResearchAgent.objects.select_related("assignment__created_by").get(
        pk=identity["agent"],
        assignment_id=identity["assignment"],
        assignment__project_id=identity["project"],
        sdk_conversation_id=identity["conversation"],
        execution_epoch=identity["epoch"],
        lease=identity["lease"],
        lease_expires_at__gt=timezone.now(),
    )
    return agent, identity


def admit_model_call(identity, body):
    """Admit one of a runner's model requests against its run's model-call limit. Returns the
    action that records the call and the request the provider receives. A refused call ends
    the agent's turn as exhausted, as a refused call of the platform's own loop does."""
    if not isinstance(body, dict) or not isinstance(body.get("messages"), list):
        raise InputValidationError("Send an OpenAI chat completion request")
    output = body.get("max_completion_tokens") or body.get("max_tokens") or MODEL_OUTPUT_TOKENS
    with transaction.atomic():
        agent = locked_agent(identity)
        prompt = research_continuity.tokens(json.dumps([body["messages"], body.get("tools")]))
        # Research admission has no dollar ceiling: an unpriced model reserves nothing and its
        # cost stays unknown rather than stopping the investigation.
        quote = model_catalog.estimate_cost(agent.model, int(prompt * 1.25) + 1024, output)
        action = research.claim(
            agent,
            f"runtime-model:{uuid4()}",
            "model",
            {"model": agent.model, "runtime": True, "messages": len(body["messages"])},
            quote * 1.1 if quote is not None else 0,
        )
        if action.state == "denied":
            agent.state, agent.result = "exhausted", action.result
            agent.save(update_fields=["state", "result"])
        else:
            action.state, action.started_at = "running", timezone.now()
            action.save(update_fields=["state", "started_at"])
    if action.state == "denied":
        research_agent.exhaust(agent)
        raise ModelCallRefusedError(action.result.get("reason") or "model_call_limit")
    request = {key: value for key, value in body.items() if key in MODEL_REQUEST}
    request["model"] = openrouter_slug(agent.model)
    if request.get("stream"):
        request["stream_options"] = {"include_usage": True}
    return action, request


def settle_model_call(action, *, generation, usage, served_model, error=None):
    """Charge an answered call to its run and record it on its action. A call the provider
    never answered costs nothing; one whose cost did not arrive is priced later."""
    assignment = action.agent.assignment
    cost = getattr(usage, "cost", None)
    tokens = {
        "prompt_tokens": getattr(usage, "prompt_tokens", None),
        "completion_tokens": getattr(usage, "completion_tokens", None),
    }
    requested = openrouter_slug(action.arguments["model"])
    if generation:
        model_meter.settle(
            generation,
            cost,
            model=served_model or requested,
            found=billing_ledger.cause(
                assignment.project_id,
                BillingService.RESEARCH,
                "research_action",
                action.pk,
                actor=assignment.created_by_id,
            ),
            **tokens,
        )
    research.complete(
        action,
        {"generation": generation, "model": served_model, **({"error": error} if error else {})},
        state="completed" if generation and not error else "failed",
        cost=cost,
        usage={
            **tokens,
            "requested_model": requested,
            **({"served_model": served_model} if served_model else {}),
            **({"provider_request_id": generation} if generation else {}),
        },
    )


def locked_agent(identity):
    agent = ResearchAgent.objects.select_related("assignment").get(pk=identity["agent"])
    # Existing scientific admission locks the experiment before assignment and agent.
    research_science.experiment_for(agent.assignment, lock=True)
    assignment = ResearchAssignment.objects.select_for_update().get(pk=identity["assignment"])
    agent = ResearchAgent.objects.select_for_update().get(pk=agent.pk)
    if (
        str(assignment.project_id) != identity["project"]
        or agent.assignment_id != assignment.pk
        or str(agent.sdk_conversation_id) != identity["conversation"]
        or agent.execution_epoch != identity["epoch"]
        or str(agent.lease) != identity["lease"]
        or not agent.lease_expires_at
        or agent.lease_expires_at <= timezone.now()
    ):
        raise InputValidationError("This SDK session no longer owns execution")
    agent.assignment = assignment
    return agent


def dispatch(identity, *, action_id, tool, arguments):
    action_id = UUID(str(action_id))
    if tool in TOOLS:
        try:
            TOOLS[tool].parse(arguments)
        except (ValidationError, ToolArgumentsError):
            raise InputValidationError(
                "Arguments do not satisfy the native tool contract"
            ) from None
    with transaction.atomic():
        agent = locked_agent(identity)
        if tool in TOOLS:
            declared = set(TOOLS[tool].schema().get("properties", {}))
        else:
            remote = agent_mcp.binding(agent.assignment.project_id, tool)
            if remote is None:
                raise InputValidationError("This native tool is unavailable")
            declared = agent_mcp.argument_names(remote)
        event = ResearchEvent.objects.filter(agent=agent, sdk_event_id=str(action_id)).first()
        metadata = {"summary", "security_risk"} - declared
        original = event.payload.get("arguments") if event else None
        if (
            event is None
            or event.payload.get("kind") != "action"
            or event.payload.get("tool") != tool
            or not isinstance(original, dict)
            or {key: value for key, value in original.items() if key not in metadata} != arguments
        ):
            raise InputValidationError("Native dispatch must match its retained SDK action")
        with research_team.turn(agent):
            action = research.claim(agent, f"sdk:{action_id}", tool, arguments)
        execute = action.state == "pending"
        recover = action.state in {"running", "unknown"}
        if execute and pending_messages(agent):
            action.state = "denied"
            action.result = {
                "accepted": False,
                "reason": "unread_user_message",
                "error": "Read the pending user message before choosing another action",
            }
            action.completed_at = timezone.now()
            action.save(update_fields=["state", "result", "completed_at"])
            return receipt(action)
        if execute:
            action.state = "running"
            action.started_at = timezone.now()
            action.save(update_fields=["state", "started_at"])
    if recover:
        result = research_tools.retained_operation(action)
        if result is not None:
            research_agent.settle_tool(agent, action, result, fence=agent.lease)
    if execute:
        fence = agent.lease
        with research_team.turn(agent):
            try:
                result = research_tools.invoke(action)
            except research_team.SupersededTurnError:
                return receipt(action)
            except (
                DatasetError,
                InputValidationError,
                ValidationError,
                SerializerValidationError,
                ToolArgumentsError,
            ) as error:
                result, state = research_tools.argument_failure(error), "failed"
            except Exception:
                logger.exception(
                    "SDK action outcome requires reconciliation", extra={"action": str(action.pk)}
                )
                result = {
                    "error": "Action outcome is unknown; reconcile its retained receipt before retrying"
                }
                state = "unknown"
            else:
                state = "completed"
            if not research_agent.settle_tool(agent, action, result, fence=fence, state=state):
                return receipt(action)
    return receipt(action)


def receipt(action):
    action.refresh_from_db()
    data = action.result if isinstance(action.result, dict) else {"items": action.result}
    state = "unknown" if action.state in {"pending", "running"} else action.state
    return {
        "status": state,
        "receipt": str(action.pk),
        "accepted": data.get("accepted", action.state == "completed"),
        "data": data,
    }


@transaction.atomic
def project_event(identity, *, sequence, event):
    try:
        event = SDKProjection.model_validate(event).model_dump(mode="json")
    except ValidationError:
        raise InputValidationError("Invalid SDK event projection") from None
    if not isinstance(sequence, int) or isinstance(sequence, bool) or sequence < 0:
        raise InputValidationError("Invalid SDK event sequence")
    agent = locked_agent(identity)
    existing = ResearchEvent.objects.filter(agent=agent, sdk_event_id=event["id"]).first()
    if existing:
        if existing.sdk_sequence != sequence or existing.payload != event:
            raise InputValidationError("The SDK event identity has different content")
        return existing
    if sequence != agent.projected_event_sequence:
        raise InputValidationError("Replay SDK events in journal order")
    previous = (
        ResearchEvent.objects.filter(agent=agent, sdk_sequence=sequence - 1).first()
        if sequence
        else None
    )
    if event["parent_id"] != (previous.sdk_event_id if previous else None):
        raise InputValidationError("The SDK event does not continue the retained journal")
    saved = ResearchEvent.objects.create(
        assignment=agent.assignment,
        agent=agent,
        kind="sdk_event",
        payload=event,
        sdk_event_id=event["id"],
        sdk_sequence=sequence,
    )
    agent.projected_event_sequence = sequence + 1
    agent.save(update_fields=["projected_event_sequence"])
    return saved
