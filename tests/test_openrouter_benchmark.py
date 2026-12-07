import math
import os

import pytest
from conftest import frozen_dataset

from overbae.core import decisions
from overbae.core.errors import InputValidationError
from overbae.core.model_registry import decision_model
from overbae.models import Project
from overbae.services import decision_providers, native_evaluation
from overbae.services.evaluation_contract import require_selectable

pytestmark = [pytest.mark.django_db, pytest.mark.covers("metrics-math")]


def listed(slug, *parameters):
    return {
        "id": slug,
        "name": slug,
        "context_length": 128_000,
        "supported_parameters": list(parameters),
        "pricing": {"prompt": "0.000001", "completion": "0.000002"},
        "architecture": {"modality": "text->text"},
    }


@pytest.fixture
def openrouter(fake_llm):
    fake_llm.catalog_payload = [
        listed("openai/gpt-4o", "logprobs", "top_logprobs"),
        listed("openai/gpt-5", "tools"),
    ]
    return fake_llm


def test_benchmark_catalogue_is_openrouter_models_that_report_probabilities(openrouter):
    project = Project.objects.create(name="Catalogue", slug="catalogue")

    offered = {option["id"]: option["kind"] for option in decision_providers.catalog(project)}

    assert offered["openai/gpt-4o"] == "external"
    assert "openai/gpt-5" not in offered
    assert "Qwen/Qwen3.5-0.8B" not in offered
    assert decision_model().slug not in offered
    with pytest.raises(InputValidationError, match="OpenRouter models"):
        require_selectable([{"kind": "external", "model": decision_model().slug}])
    with pytest.raises(InputValidationError, match="training catalogue"):
        require_selectable(
            [{"key": "base", "name": "Base", "kind": "foundation", "model": "Qwen/Qwen3.5-0.8B"}]
        )
    with pytest.raises(InputValidationError, match="benchmark catalogue"):
        decision_providers.qualify_participants(
            project,
            [{"key": "gpt", "name": "GPT", "kind": "external", "model": "openai/gpt-5"}],
        )


def test_openrouter_chat_participant_posts_to_chat_completions_and_scores_logprobs(
    openrouter, scripted, settings, monkeypatch
):
    monkeypatch.setenv("OPENROUTER_API_KEY", "benchmark-test-key")
    monkeypatch.setenv("JEV_REQUESTS_PER_MINUTE", "10000000")
    monkeypatch.setenv("JEV_TOKENS_PER_SECOND", "10000000")
    settings.CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": os.environ.get("TEST_REDIS_URL", "redis://localhost:6379/15"),
        }
    }
    project = Project.objects.create(name="Chat eval", slug="chat-eval")
    cell = frozen_dataset(
        project,
        [
            {
                "input": {
                    "decision": {
                        "state": f"Case {i}",
                        "question": "Pick an option",
                        "kind": "choice",
                        "options": ["approve", "reject"],
                    }
                },
                "expected_output": {"probabilities": [1, 0]},
            }
            for i in range(2)
        ],
        contract="eval",
    ).active_cell
    plan = native_evaluation.create_plan(
        project,
        name="Chat comparison",
        request_key="chat-comparison",
        final_cell=cell,
        participants=[
            {"key": "gpt", "name": "GPT 4o", "kind": "external", "model": "openai/gpt-4o"}
        ],
        baseline="gpt",
        bootstrap_samples=2,
        inference={"concurrency": 1},
    )
    participant = plan.config["participants"][0]
    assert participant["adapter"] == "chat"

    chat = scripted("https://openrouter.ai/api/v1/chat/completions").reply(
        json_body={
            "id": "gen-chat-1",
            "provider": "OpenAI",
            "model": "openai/gpt-4o-2026-08-06",
            "choices": [
                {
                    "logprobs": {
                        "content": [
                            {
                                "token": "A",
                                "top_logprobs": [
                                    {"token": "A", "logprob": math.log(0.8)},
                                    {"token": "B", "logprob": math.log(0.2)},
                                ],
                            }
                        ]
                    }
                }
            ],
            "usage": {"prompt_tokens": 42, "completion_tokens": 1, "cost": 0.0015},
        }
    )

    first = decision_providers.external_step(plan, "final", participant)
    assert first["completed"] is False
    assert first["decisions"] == 1

    second = decision_providers.external_step(plan, "final", participant)
    assert second["completed"] is True
    assert second["decisions"] == 2
    assert second["issues"] == []
    assert second["requests"] == {"completed": 2}
    assert second["tokens"] == 86
    assert second["recorded_cost_usd"] == pytest.approx(0.003)
    assert second["served_model"] == "openai/gpt-4o-2026-08-06"
    assert len(chat.calls) == 2
    assert all(call.path == "/api/v1/chat/completions" for call in chat.calls)
    assert all(call.json["logprobs"] is True for call in chat.calls)
    assert all(call.json["model"] == "openai/gpt-4o" for call in chat.calls)
    predictions = list(
        native_evaluation.records(native_evaluation.directory(plan, "final") / "gpt.jsonl")
    )
    assert len(predictions) == 2
    assert predictions[0]["probabilities"] == pytest.approx([0.8, 0.2])

    with pytest.raises(ValueError, match="Unsupported OpenRouter endpoint"):
        decisions.request_once({"model": "openai/gpt-4o"}, endpoint="unsupported")
