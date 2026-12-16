import json
import os
import time
from queue import Empty, Full, Queue
from threading import Event, Thread

import httpx
from django.utils import timezone
from openai import APIConnectionError, APIError, APIStatusError, OpenAI
from pydantic_core import from_json

from overbae.core.model_registry import (
    TaskType,
    completion_provider,
    resolve_model,
    resolve_openrouter_slug,
)
from overbae.models import WorkshopTask
from overbae.services.workshop_agent import lifecycle
from overbae.services.workshop_agent.conversation import emit

ATTEMPTS = 5
# Seconds before each further attempt at one request.
WAITS = (2, 5, 10, 20)
DEADLINE = 150
REFUSED_FOR_NOW = frozenset({408, 409, 429})
# Codes a provider streams when it could not finish a request it had accepted.
FAILED_FOR_NOW = frozenset({"server_error", "rate_limit_exceeded", "overloaded", "timeout"})


class UnknownResponseError(Exception):
    pass


class DeadlineError(UnknownResponseError):
    pass


def transient(exc):
    """Whether the provider did not answer, or answered that it cannot serve the request now."""
    if isinstance(exc, APIStatusError):
        return exc.status_code in REFUSED_FOR_NOW or exc.status_code >= 500
    if isinstance(exc, APIError) and not isinstance(exc, APIConnectionError):
        return isinstance(exc.body, dict) and exc.body.get("code") in FAILED_FOR_NOW
    return isinstance(
        exc,
        (httpx.TransportError, APIConnectionError, UnknownResponseError, OSError, TimeoutError),
    )


def configured_model():
    name = os.environ.get("WORKSHOP_AGENT_MODEL") or resolve_model(TaskType.WORKSHOP_AGENT)
    if completion_provider().name == "openai":
        return name.removeprefix("openai/")
    return name if "/" in name else resolve_openrouter_slug(name)


def matches_retained(value, retained):
    if isinstance(value, dict):
        return isinstance(retained, dict) and all(
            key in retained and matches_retained(item, retained[key]) for key, item in value.items()
        )
    if isinstance(value, list):
        return (
            isinstance(retained, list)
            and len(value) == len(retained)
            and all(
                matches_retained(item, saved) for item, saved in zip(value, retained, strict=True)
            )
        )
    return value == retained


class Progress:
    """What one attempt at a model request has shown in the conversation so far."""

    def __init__(self, task, turn, number):
        self.task = task
        self.turn = turn
        # A chat event is written once per key, so a further attempt needs keys of its own.
        self.key = f"model:{turn}" if number == 1 else f"model:{turn}:retry{number}"
        self.message = {
            "id": f"model:{turn}",
            "role": "assistant",
            "text": "",
            "status": "streaming",
        }
        self.thinking = {
            "id": f"thinking:{turn}",
            "role": "thinking",
            "text": "",
            "status": "streaming",
        }
        self.tool_name = self.tool_arguments = ""
        self.last_action = None
        self.revision = 0
        self.last_flush = self.last_action_flush = self.last_thought_flush = 0

    def thought(self, delta, now):
        self.thinking["text"] += delta
        if now - self.last_thought_flush >= 0.15:
            emit(self.task, f"{self.key}:thinking:{len(self.thinking['text'])}", self.thinking)
            self.last_thought_flush = now

    def text(self, delta, now):
        self.message["text"] += delta
        if now - self.last_flush >= 0.15:
            emit(self.task, f"{self.key}:{len(self.message['text'])}", self.message)
            self.last_flush = now

    def action(self, status="preparing"):
        if not self.tool_name:
            return
        try:
            values = from_json(self.tool_arguments, allow_partial="trailing-strings")
        except ValueError:
            values = {}
        if not isinstance(values, dict):
            values = {}
        summary = values.get("summary")
        action = {
            "id": f"action:{self.turn}",
            "role": "activity",
            "tool": self.tool_name,
            "text": summary[:240]
            if isinstance(summary, str) and summary
            else f"Preparing {self.tool_name}",
            "status": status,
        }
        code = values.get("code")
        if self.tool_name == "python" and isinstance(code, str):
            action["code"] = code
        elif self.tool_name != "python":
            inputs = {key: value for key, value in values.items() if key != "summary"}
            if inputs:
                action["code"] = json.dumps(inputs, ensure_ascii=False, indent=2)
        if action != self.last_action:
            self.revision += 1
            emit(self.task, f"{self.key}:action:{self.revision}", action)
            self.last_action = dict(action)
            self.last_action_flush = time.monotonic()

    def settle(self, status):
        self.action("interrupted" if status == "interrupted" else "preparing")
        suffix = "complete" if status == "completed" else status
        if self.thinking["text"]:
            emit(self.task, f"{self.key}:thinking:{suffix}", {**self.thinking, "status": status})
        emit(self.task, f"{self.key}:{suffix}", {**self.message, "status": status})


class ModelStream:
    def __init__(self, *, url=None, api_key=None, waits=WAITS):
        provider = completion_provider()
        self.client = OpenAI(
            base_url=url or provider.base_url,
            api_key=api_key or provider.key(),
            max_retries=0,
            timeout=httpx.Timeout(DEADLINE, connect=15),
        )
        self.waits = waits
        self.task_id = None
        self.outputs = {}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.client.close()

    def context(self, task, items):
        if self.task_id is None:
            self.task_id = task.pk
            for receipt in task.actions.filter(name="reason", state="completed").values_list(
                "receipt", flat=True
            ):
                for item in receipt.get("response", {}).get("body", {}).get("output", []):
                    if item.get("id"):
                        self.outputs[item["id"]] = item
        if self.task_id != task.pk:
            raise ValueError("A model connection belongs to one Workshop task")
        # Retain provider phase and encrypted reasoning fields that message adapters may omit.
        result = []
        for item in items:
            retained = self.outputs.get(item.get("id"))
            if retained is not None and not matches_retained(
                {key: value for key, value in item.items() if key != "status"}, retained
            ):
                raise ValueError("Model history conflicts with a retained response")
            result.append(retained if retained is not None else item)
        return result

    def complete(self, task, request, action):
        """Answer one model request, sending it again while the provider fails for now.

        A completion changes nothing on the platform, so sending it again is safe. Each attempt
        is counted on the action before it is sent: one that neither completed nor was refused
        outright may have been billed, and leaves the request's usage unknown.
        """
        arguments = {key: value for key, value in request["arguments"].items() if key != "stream"}
        arguments.update(store=False, service_tier="default")
        # The provider writes a summary of its reasoning for display; the reasoning stays encrypted.
        arguments["reasoning"] = {**(arguments.get("reasoning") or {}), "summary": "auto"}
        arguments["input"] = self.context(task, arguments["input"])
        deadlines = 0
        while True:
            number = lifecycle.count(action.pk, "attempts")
            progress = Progress(task, request["turn"], number)
            try:
                if number > ATTEMPTS:
                    # Attempts are counted across coordinators: a restart cannot send without end.
                    raise UnknownResponseError("Model request attempts are exhausted")
                lifecycle.record_model_attempt(
                    action.pk,
                    number,
                    state="calling",
                    started_at=timezone.now().isoformat(),
                )
                result = self.attempt(task, arguments, progress, action=action, number=number)
            except Exception as exc:
                if number <= ATTEMPTS:
                    lifecycle.record_model_attempt(
                        action.pk,
                        number,
                        state="rejected"
                        if isinstance(exc, APIStatusError)
                        else "failed"
                        if isinstance(exc, APIError) and not isinstance(exc, APIConnectionError)
                        else "unknown",
                        error_type=type(exc).__name__,
                        finished_at=timezone.now().isoformat(),
                    )
                if isinstance(exc, APIStatusError):
                    lifecycle.count(action.pk, "refused")
                deadlines += isinstance(exc, DeadlineError)
                # A response slower than the deadline is unlikely to be faster a third time.
                if transient(exc) and number < ATTEMPTS and deadlines < 2:
                    if self.wait(task, self.waits[min(number, len(self.waits)) - 1]):
                        continue
                    progress.settle("interrupted")
                    return {"cancelled": True}
                progress.settle("interrupted")
                if isinstance(exc, (httpx.TransportError, OSError, TimeoutError)):
                    raise UnknownResponseError("Model acknowledgement lost") from exc
                raise
            body = result.get("body") or {}
            lifecycle.record_model_attempt(
                action.pk,
                number,
                state="cancelled"
                if result.get("cancelled")
                else "completed"
                if result.get("status") == 200
                else "rejected",
                finished_at=timezone.now().isoformat(),
                response_id=body.get("id"),
                model=body.get("model"),
                usage=body.get("usage"),
            )
            if result.get("cancelled"):
                progress.settle("interrupted")
            elif result["status"] == 200:
                progress.settle("completed")
            return result

    def wait(self, task, seconds):
        """Wait before another attempt; ``False`` once the task is cancelled."""
        until = time.monotonic() + seconds
        while True:
            if WorkshopTask.objects.filter(pk=task.pk, desired_state="cancelled").exists():
                return False
            remaining = until - time.monotonic()
            if remaining <= 0:
                return True
            time.sleep(min(0.2, remaining))

    def attempt(self, task, arguments, progress, *, action, number):
        started = time.monotonic()
        events = Queue(maxsize=64)
        stopped = Event()
        streams = []

        def deliver(value):
            while not stopped.is_set():
                try:
                    events.put(value, timeout=0.2)
                    return
                except Full:
                    pass

        def receive():
            try:
                with self.client.responses.create(**arguments, stream=True) as stream:
                    streams.append(stream)
                    for event in stream:
                        if stopped.is_set():
                            break
                        deliver(event.model_dump(mode="json", exclude_unset=True))
                deliver(UnknownResponseError("Provider stream ended without a complete response"))
            except Exception as exc:
                deliver(exc)

        Thread(target=receive, daemon=True).start()
        last_control = 0
        first_event = None
        try:
            while True:
                now = time.monotonic()
                if now - last_control >= 0.2:
                    last_control = now
                    if WorkshopTask.objects.filter(pk=task.pk, desired_state="cancelled").exists():
                        return {"cancelled": True}
                if now - started > DEADLINE:
                    raise DeadlineError("Model response deadline exceeded")
                try:
                    event = events.get(timeout=0.2)
                except Empty:
                    continue
                if isinstance(event, Exception):
                    raise event
                first_event = first_event if first_event is not None else time.monotonic() - started
                kind = event["type"]
                if kind == "response.created":
                    lifecycle.record_model_attempt(
                        action.pk,
                        number,
                        response_id=(event.get("response") or {}).get("id"),
                    )
                elif kind == "error":
                    error = event.get("error", event)
                    status = event.get("status", 400)
                    code = error.get("code") if isinstance(error, dict) else None
                    if code in FAILED_FOR_NOW or status in REFUSED_FOR_NOW or status >= 500:
                        raise UnknownResponseError("The provider could not finish the response")
                    return {"status": status, "body": {"error": error}}
                elif kind == "response.reasoning_summary_part.added":
                    if progress.thinking["text"]:
                        progress.thought("\n\n", now)
                elif kind == "response.reasoning_summary_text.delta":
                    progress.thought(event["delta"], now)
                elif kind == "response.output_text.delta":
                    progress.text(event["delta"], now)
                elif (
                    kind == "response.output_item.added"
                    and event["item"]["type"] == "function_call"
                ):
                    progress.tool_name = event["item"]["name"]
                    progress.tool_arguments = event["item"].get("arguments", "")
                    progress.action()
                elif kind == "response.function_call_arguments.delta":
                    progress.tool_arguments += event["delta"]
                    if now - progress.last_action_flush >= 0.15:
                        progress.action()
                elif kind == "response.function_call_arguments.done":
                    progress.tool_arguments = event["arguments"]
                    progress.action()
                elif kind == "response.failed":
                    body = event.get("response") or {}
                    lifecycle.record_model_attempt(
                        action.pk,
                        number,
                        state="failed",
                        terminal_response=True,
                        response_id=body.get("id"),
                        model=body.get("model"),
                        usage=body.get("usage"),
                    )
                    failure = body.get("error") or {}
                    if failure.get("code") in FAILED_FOR_NOW:
                        raise UnknownResponseError("The provider could not finish the response")
                    raise ValueError(
                        "The model response ended without a complete answer or action."
                    )
                elif kind == "response.incomplete":
                    body = event.get("response") or {}
                    lifecycle.record_model_attempt(
                        action.pk,
                        number,
                        state="incomplete",
                        terminal_response=True,
                        response_id=body.get("id"),
                        model=body.get("model"),
                        usage=body.get("usage"),
                    )
                    raise ValueError(
                        "The model response ended without a complete answer or action."
                    )
                elif kind == "response.completed":
                    body = event["response"]
                    if body.get("status") != "completed":
                        raise ValueError("The model response did not complete.")
                    self.outputs.update(
                        {item["id"]: item for item in body["output"] if item.get("id")}
                    )
                    return {
                        "status": 200,
                        "body": body,
                        "transport": {
                            "first_event_seconds": first_event,
                            "response_seconds": time.monotonic() - started,
                            "sent_bytes": len(json.dumps(arguments).encode()),
                        },
                    }
        finally:
            stopped.set()
            for stream in streams:
                stream.close()
