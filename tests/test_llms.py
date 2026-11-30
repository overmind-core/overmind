import json

import httpx
import openai
import pytest
from pydantic import BaseModel

from overbae.core.llms import (
    EmbeddingUnavailableError,
    ModelSpec,
    call_llm,
    call_llm_tools,
    completion_failure,
    get_embedding,
)
from overbae.core.model_registry import CATALOG, MODELS_BY_NAME, reasoning_of

pytestmark = pytest.mark.covers("llm-gateway")


@pytest.mark.parametrize("transport", [httpx.ConnectError, httpx.ReadError, httpx.ReadTimeout])
def test_wrapped_provider_transport_failure_remains_retryable(transport):
    request = httpx.Request("POST", "https://api.openai.com/v1/responses")
    error = openai.APIConnectionError(request=request)
    error.__cause__ = transport("private connection detail", request=request)
    failure = completion_failure(error)
    assert failure == {
        "error": "APIConnectionError",
        "cause": transport.__name__,
        "http_status": None,
        "retryable": True,
    }


def test_reasoning_metadata_reads_from_the_registry():
    assert reasoning_of("gpt-5-mini").adaptive is True
    assert reasoning_of("gpt-5-mini").levels == ("low", "medium", "high")
    assert reasoning_of("claude-opus-4-6").levels == ("low", "medium", "high", "max")
    assert reasoning_of("claude-opus-4-5") == reasoning_of("claude-haiku-4-5")
    assert reasoning_of("claude-opus-4-5").budgets == (8000,)
    assert reasoning_of("gemini-2.5-flash").adaptive is False
    assert reasoning_of("gemini-2.5-pro").required is True
    assert reasoning_of("gpt-4.1").adaptive is None
    assert reasoning_of("gemini-2.5-flash-lite").adaptive is None
    assert reasoning_of("gpt-5-mini-2026-01-01") == reasoning_of("gpt-5-mini")


def test_call_llm_passes_reasoning_effort_when_supported(fake_llm):
    call_llm("hello", model="gpt-5-mini", reasoning_effort="low")
    assert fake_llm.requests[-1].body["reasoning"] == {"effort": "low"}


def test_call_llm_uses_the_default_model_and_reports_usage(fake_llm):
    fake_llm.on(lambda r: True, {"content": "ok", "usage": {"cost": 0.001}})
    content, stats = call_llm("hello")
    assert content == "ok"
    assert stats["prompt_tokens"] > 0
    assert stats["response_cost"] == 0.001
    assert fake_llm.requests[-1].model.startswith("openai/")


@pytest.mark.parametrize("cost", [None, 0.0, 0.001])
@pytest.mark.parametrize("with_tools", [False, True])
def test_usage_distinguishes_missing_cost_from_reported_zero(fake_llm, cost, with_tools):
    fake_llm.on(lambda r: True, {"content": "ok", "usage": {} if cost is None else {"cost": cost}})
    if with_tools:
        _, _, stats = call_llm_tools(
            [{"role": "user", "content": "hello"}], [], model="gpt-5-mini", retry_deadline=0
        )
    else:
        _, stats = call_llm("hello", model="gpt-5-mini")
    assert stats["response_cost"] == cost


class _Status(BaseModel):
    status: str


def test_tool_completion_can_require_an_action(fake_llm):
    call_llm_tools(
        [{"role": "user", "content": "Finish the task"}],
        [
            {
                "type": "function",
                "function": {"name": "finish", "parameters": {"type": "object", "properties": {}}},
            }
        ],
        model="gpt-5-mini",
        tool_choice="required",
    )
    assert fake_llm.requests[-1].body["tool_choice"] == "required"


def test_call_llm_sends_the_response_schema(fake_llm):
    content, _ = call_llm("hello", system_prompt="system", model="gpt-5", response_format=_Status)
    request = fake_llm.requests[-1]
    assert request.model == "openai/gpt-5"
    assert request.system == "system"
    assert request.schema_name == "_Status"
    assert _Status.model_validate_json(content)


@pytest.fixture
def only_openrouter(monkeypatch):
    for env in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "TOGETHER_API_KEY"):
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key")


@pytest.mark.parametrize(
    ("arguments", "slug"),
    [
        ({"model": "gpt-5-mini"}, "openai/gpt-5-mini"),
        ({"model": "claude-sonnet-4-6"}, "anthropic/claude-sonnet-4.6"),
        (
            {"model_spec": ModelSpec(provider="anthropic", model_id="claude-haiku-4-5")},
            "anthropic/claude-haiku-4.5",
        ),
    ],
)
def test_catalog_models_route_through_openrouter(fake_llm, only_openrouter, arguments, slug):
    call_llm("hello", **arguments)
    request = fake_llm.requests[-1]
    assert request.url.startswith("https://openrouter.ai/")
    assert request.model == slug
    assert "cache_control" not in request.body


@pytest.mark.parametrize(
    ("spec", "env", "url"),
    [
        (
            ModelSpec(provider="together", model_id="ft-model"),
            "TOGETHER_API_KEY",
            "https://api.together.xyz/v1/chat/completions",
        ),
        (
            ModelSpec(
                provider="custom",
                model_id="ft-model",
                base_url="https://models.example.test/v1",
                api_key_env="CUSTOM_MODEL_KEY",
            ),
            "CUSTOM_MODEL_KEY",
            "https://models.example.test/v1/chat/completions",
        ),
    ],
    ids=["together", "custom"],
)
def test_openai_compatible_specs_call_their_own_endpoint(fake_llm, monkeypatch, spec, env, url):
    monkeypatch.setenv(env, "provider-key")
    call_llm("hello", model_spec=spec)
    request = fake_llm.requests[-1]
    assert request.url == url
    assert request.model == "ft-model"


def test_get_embedding_fails_fast_without_openai_key(only_openrouter):
    with pytest.raises(EmbeddingUnavailableError):
        get_embedding("hello")


@pytest.mark.parametrize(("status", "message"), [(429, "rate limited"), (500, "server exploded")])
def test_a_transient_provider_error_is_retried(fake_llm, slept, status, message):
    calls = []
    fake_llm.fail(lambda r: calls.append(r) is None and len(calls) == 1, status, message)
    fake_llm.on(lambda r: True, "recovered")
    content, _ = call_llm("hello", model="gpt-5-mini")
    assert content == "recovered"
    assert len(calls) == 2


def _attempts_until_refused(fake_llm, status: int, message: str) -> int:
    calls = []
    fake_llm.fail(lambda r: calls.append(r) is None, status, message)
    with pytest.raises(RuntimeError, match=message):
        call_llm("hello", model="gpt-5-mini", retry_deadline=0)
    return len(calls)


def test_a_bad_request_is_not_retried(fake_llm, slept):
    assert _attempts_until_refused(fake_llm, 400, "bad request") == 1


@pytest.mark.parametrize("message", ["Missing credentials", "error code: authentication_error"])
def test_a_credential_error_fails_on_the_first_attempt(fake_llm, slept, message):
    assert _attempts_until_refused(fake_llm, 500, message) == 1


def test_every_catalog_row_names_a_vendor_and_a_tier():
    assert "gemini-3.1-pro-preview" in MODELS_BY_NAME
    for m in CATALOG:
        assert m.vendor and m.tier and m.slug


def response_body(output, *, status="completed"):
    return {
        "id": "resp_test",
        "object": "response",
        "created_at": 1,
        "model": "gpt-5.6-terra",
        "status": status,
        "output": output,
        "service_tier": "default",
        "usage": {
            "input_tokens": 1000,
            "output_tokens": 100,
            "input_tokens_details": {"cached_tokens": 500},
            "output_tokens_details": {"reasoning_tokens": 50},
        },
    }


def test_direct_openai_replays_reasoning_and_tool_results_without_router(
    monkeypatch, scripted, fake_llm
):
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "direct-test-key")
    api = scripted("https://api.openai.com")
    output = [
        {"type": "reasoning", "id": "rs_test", "summary": [], "encrypted_content": "opaque"},
        {
            "type": "function_call",
            "id": "fc_test",
            "call_id": "call_test",
            "name": "inspect",
            "arguments": "{}",
            "status": "completed",
        },
    ]
    api.reply(json_body=response_body(output))
    history = [{"role": "user", "content": "Inspect retained results"}]
    tools = [
        {
            "type": "function",
            "function": {"name": "inspect", "parameters": {"type": "object", "properties": {}}},
        }
    ]
    _, calls, stats = call_llm_tools(history, tools, model="gpt-5.6-terra", tool_choice="required")
    assert calls[0]["id"] == "call_test"
    assert stats["response_cost"] is None
    assert stats["cost_estimate"]["estimated_usd"] == pytest.approx(0.0023)
    api.reply(json_body=response_body([]))
    call_llm_tools(
        history
        + [
            stats["assistant_message"],
            {"role": "tool", "tool_call_id": "call_test", "content": "Verified"},
        ],
        tools,
        model="gpt-5.6-terra",
    )
    sent = api.calls[-1].json
    assert sent["input"][1:3] == output
    assert sent["input"][-1] == {
        "type": "function_call_output",
        "call_id": "call_test",
        "output": "Verified",
    }
    assert sent["reasoning"] == {"effort": "medium"}
    assert sent["include"] == ["reasoning.encrypted_content"]
    assert sent["service_tier"] == "default" and sent["store"] is False
    assert not fake_llm.requests


def test_direct_openai_uses_strict_review_schema(monkeypatch, scripted):
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "direct-test-key")
    api = scripted("https://api.openai.com").reply(
        json_body=response_body(
            [
                {
                    "type": "message",
                    "id": "msg_test",
                    "role": "assistant",
                    "status": "completed",
                    "content": [
                        {"type": "output_text", "text": '{"status":"pass"}', "annotations": []}
                    ],
                }
            ]
        )
    )
    text, _ = call_llm("Verify", model="gpt-5.6-luna", response_format=_Status)
    assert _Status.model_validate_json(text).status == "pass"
    assert api.calls[0].json["text"]["format"]["strict"] is True


def test_direct_openai_failure_does_not_fall_back_to_router(monkeypatch, scripted, fake_llm):
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "direct-test-key")
    scripted("https://api.openai.com").reply(
        401, json_body={"error": {"message": "Invalid credentials", "type": "authentication_error"}}
    )
    with pytest.raises(Exception, match="Invalid credentials"):
        call_llm_tools(
            [{"role": "user", "content": "Inspect"}], [], model="gpt-5.6-terra", max_attempts=1
        )
    assert not fake_llm.requests


def test_direct_openai_streams_text_and_its_reasoning_summary_when_progress_is_wanted(
    monkeypatch, scripted, fake_llm
):
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "direct-test-key")
    api = scripted("https://api.openai.com")
    output = [
        {
            "type": "reasoning",
            "id": "rs_test",
            "summary": [{"type": "summary_text", "text": "The target is Survived."}],
            "encrypted_content": "opaque",
        },
        {
            "type": "message",
            "id": "msg_test",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": "Preparing the data.", "annotations": []}],
        },
        {
            "type": "function_call",
            "id": "fc_test",
            "call_id": "call_test",
            "name": "inspect",
            "arguments": "{}",
            "status": "completed",
        },
    ]
    events = [
        {"type": "response.created", "response": {"id": "resp_test"}},
        {"type": "response.reasoning_summary_part.added"},
        {"type": "response.reasoning_summary_text.delta", "delta": "The target "},
        {"type": "response.reasoning_summary_text.delta", "delta": "is Survived."},
        {"type": "response.output_text.delta", "delta": "Preparing "},
        {"type": "response.output_text.delta", "delta": "the data."},
        {"type": "response.completed", "response": response_body(output)},
    ]
    api.reply(
        text="".join(f"data: {json.dumps(event)}\n\n" for event in events),
        headers={"content-type": "text/event-stream"},
    )
    seen = []
    tools = [
        {
            "type": "function",
            "function": {"name": "inspect", "parameters": {"type": "object", "properties": {}}},
        }
    ]
    text, calls, stats = call_llm_tools(
        [{"role": "user", "content": "Prepare the data"}],
        tools,
        model="gpt-5.6-terra",
        tool_choice="required",
        on_progress=lambda text, thinking: seen.append((text, thinking)),
    )
    assert seen[0] == ("", "The target ")
    assert seen[-1] == ("Preparing the data.", "The target is Survived.")
    assert text == "Preparing the data." and calls[0]["id"] == "call_test"
    assert stats["thinking"] == "The target is Survived."
    # The reply is replayed to the provider exactly, encrypted reasoning included.
    assert stats["assistant_message"]["_responses_output"] == output
    sent = api.calls[-1].json
    assert sent["stream"] is True
    assert sent["reasoning"] == {"effort": "medium", "summary": "auto"}
    assert not fake_llm.requests
