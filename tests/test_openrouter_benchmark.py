import math

import pytest

from overbae.core.errors import InputValidationError
from overbae.core.model_registry import decision_model
from overbae.models import Project
from overbae.services import decision_providers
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


def test_openrouter_chat_answer_becomes_option_probabilities():
    decision = {
        "state": "Evidence",
        "question": "Pick",
        "kind": "choice",
        "options": ["a", "b", "c"],
    }
    participant = {"key": "gpt", "kind": "external", "model": "openai/gpt-4o", "adapter": "chat"}
    sent = decision_providers.chat_request("openai/gpt-4o", decision)
    payload = {
        "id": "gen-1",
        "model": "openai/gpt-4o-2024-08-06",
        "choices": [
            {
                "logprobs": {
                    "content": [
                        {
                            "token": "B",
                            "top_logprobs": [
                                {"token": "B", "logprob": math.log(0.8)},
                                {"token": " A", "logprob": math.log(0.1)},
                                {"token": "The", "logprob": math.log(0.05)},
                            ],
                        }
                    ]
                }
            }
        ],
    }

    prediction, diagnostics = decision_providers.interpret_chat(decision, payload, participant)

    assert "A. a\nB. b\nC. c" in sent["messages"][1]["content"]
    assert sent["logprobs"] and sent["top_logprobs"] == 20
    # "c" was not among the returned tokens, so it holds the unlisted 5%.
    assert prediction["probabilities"] == pytest.approx([0.1 / 0.95, 0.8 / 0.95, 0.05 / 0.95])
    assert prediction["model_identity"] == "openai/gpt-4o-2024-08-06"
    assert diagnostics["unobserved_options"] == 1
    with pytest.raises(InputValidationError, match="token probabilities"):
        decision_providers.interpret_chat(
            decision, {"model": "openai/gpt-4o", "choices": [{}]}, participant
        )
    with pytest.raises(ValueError, match="at most 26 options"):
        decision_providers.chat_request(
            "openai/gpt-4o", {**decision, "options": [str(i) for i in range(27)]}
        )
