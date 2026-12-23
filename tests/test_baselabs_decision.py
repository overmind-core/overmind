import pytest

from modal_shared.modelfam import resolve
from modal_shared.serving.decision_http import decision_endpoint_name, qev_serve_command
from modal_shared.stacks import SERVE_QEV, TRAIN_QEV_GDN
from overbae.services.sft_assets.qev_engine import (
    admit_baselabs_row,
    baselabs_row,
    checkpoint_attention,
    onejev_command,
    prompt_token_ids,
    question_suffix,
    require_publishable_policy,
)

pytestmark = pytest.mark.covers("model-runtime")


def test_baselabs_family_uses_the_qev_runtime() -> None:
    spec = resolve("baselabs/mammoth-1")
    assert spec.key == "baselabs"
    assert spec.train_image == TRAIN_QEV_GDN
    assert spec.serve_image == SERVE_QEV
    assert decision_endpoint_name("baselabs/joey-1") == "QevEndpoint"
    assert decision_endpoint_name("Cloudflare/clef") == "DecisionEndpoint"
    from types import SimpleNamespace

    from overbae.services.dedicated_runtime import worker_class_name

    deployed = SimpleNamespace(base_model_id="baselabs/joey-1", inference_contract="decision")
    assert worker_class_name(deployed, "L4") == "L4_qev_dedicated"
    command = qev_serve_command(
        model_path="/weights/merged", served_name="baselabs", max_model_len=16384, port=8000
    )
    assert command[:4] == ["python", "-m", "modal_shared.qev_server", "--model"]
    assert command[command.index("--name") + 1] == "baselabs"
    assert command[command.index("--max-branch-tokens") + 1] == "16384"
    assert command[command.index("--max-request-tokens") + 1] == "16384"


def test_baselabs_row_uses_the_readout_slot_names() -> None:
    choice = baselabs_row(
        {
            "state": "A coin landed heads.",
            "question": "Which side?",
            "kind": "choice",
            "options": ["heads", "tails"],
            "target_probabilities": [1.0, 0.0],
        }
    )
    assert choice["question"]["criteria"] == {"heads": "heads", "tails": "tails"}
    assert choice["target"] == {"heads": 1.0, "tails": 0.0}
    noul = baselabs_row(
        {
            "state": "The customer is blocked.",
            "question": "Is this urgent?",
            "kind": "noul",
            "options": ["no", "yes"],
            "target_probabilities": [0.2, 0.8],
        }
    )
    assert noul["target"] == {"no": 0.2, "yes": 0.8}
    assert noul["question"]["criteria"] == {"false": "no", "true": "yes"}
    score = baselabs_row(
        {
            "state": {"queue": 4},
            "question": "How urgent?",
            "kind": "score",
            "options": ["later", "today"],
            "target_probabilities": [0.25, 0.75],
        }
    )
    assert score["state"] == {"queue": 4}
    assert score["target"] == {"0": 0.25, "1": 0.75}


def test_admission_counts_the_question() -> None:
    seen = {}

    class Tokenizer:
        chat_template = ""

        def apply_chat_template(self, messages, tokenize=False, add_generation_prompt=True):
            seen["text"] = "\n".join(message["content"] for message in messages)
            return seen["text"]

        def __call__(self, text, add_special_tokens=False):
            return {"input_ids": [1] * len(text)}

    record = {
        "state": "x",
        "questions": {
            "decision": {
                "type": "choice",
                "instructions": "Which side landed?",
                "criteria": {"heads": "heads", "tails": "tails"},
            }
        },
    }
    ids = prompt_token_ids(Tokenizer(), record)
    assert "Which side landed?" in seen["text"]
    assert len(ids) > len("x")
    assert question_suffix(record["questions"]["decision"]).startswith("Question:")
    prepared = {
        "type": "choice",
        "instructions": "Which side landed?",
        "criteria": {"heads": None, "tails": None},
    }
    assert "heads: heads" in question_suffix(prepared)
    wide = {
        "type": "choice",
        "instructions": "Which?",
        "criteria": {f"opt{i}": None for i in range(27)},
    }
    rendered = question_suffix(wide)
    assert "AA. opt26: opt26" in rendered
    assert "Answer with one label:" in rendered
    assert rendered.endswith("Z, AA.")


def test_onejev_command_uses_the_recorded_plan(tmp_path, monkeypatch) -> None:
    base = tmp_path / "base"
    base.mkdir()
    (base / "config.json").write_text(
        '{"modeling_overrides": {"attention": {"full_attention": "block_bidirectional"}}}'
    )
    monkeypatch.setenv("PER_DEVICE_BATCH", "1")
    monkeypatch.setenv("GRAD_ACCUM", "8")
    monkeypatch.setenv("LORA_R", "16")
    monkeypatch.setenv("LORA_ALPHA", "32")
    monkeypatch.setenv("LORA_DROPOUT", "0")
    monkeypatch.setenv("WEIGHT_DECAY", "0.01")
    monkeypatch.setenv("WARMUP_RATIO", "0.05")
    monkeypatch.setenv("PADDED_TOKEN_BUDGET", "4096")
    monkeypatch.setenv("LORA_TARGET_MODULES", "all-linear")
    command = onejev_command(base, tmp_path / "train.jsonl", tmp_path / "runs", tmp_path / "merged")
    assert command[command.index("--lora-alpha") + 1] == "32"
    assert command[command.index("--weight-decay") + 1] == "0.01"
    assert command[command.index("--max-rows") + 1] == "1"
    assert command[command.index("--batch-tokens") + 1] == "4096"
    assert command[command.index("--accum-rows") + 1] == "8"
    assert command[command.index("--attention") + 1] == "noncausal"
    assert "--target-modules" not in command
    assert checkpoint_attention(base) == "noncausal"
    empty = tmp_path / "empty-override"
    empty.mkdir()
    (empty / "config.json").write_text(
        '{"modeling_overrides": {}, "baseten_modeling_overrides": '
        '{"attention": {"full_attention": "block_bidirectional"}}}'
    )
    assert checkpoint_attention(empty) == "noncausal"
    readout = tmp_path / "readout"
    readout.mkdir()
    (readout / "readout.json").write_text('{"attention": "noncausal"}')
    assert checkpoint_attention(readout) == "noncausal"


def test_omitted_baselabs_monitoring_stays_off() -> None:
    from overbae.services.training_monitoring import resolve

    omitted = resolve(
        {"objective": "decision_cross_entropy"},
        has_development=True,
        provider="modal",
        model_id="baselabs/joey-1",
    )
    assert omitted["mode"] == "off"
    requested = resolve(
        {"objective": "decision_cross_entropy"},
        monitoring={"mode": "steps", "interval_steps": 1, "selection": "last"},
        has_development=True,
        provider="modal",
        model_id="baselabs/joey-1",
    )
    assert requested["mode"] == "off"
    baseline_off = resolve(
        {"objective": "decision_cross_entropy", "pre_training_baseline": False},
        has_development=True,
        provider="modal",
        model_id="baselabs/joey-1",
    )
    assert baseline_off["initial"] is False
    with pytest.raises(ValueError, match="last checkpoint"):
        resolve(
            {
                "objective": "decision_cross_entropy",
                "checkpoint_policy": {"fractions": [1], "selection": "development_loss"},
            },
            has_development=True,
            provider="modal",
            model_id="baselabs/joey-1",
        )


def test_baselabs_rejects_development_loss_selection() -> None:
    with pytest.raises(ValueError, match="last checkpoint"):
        require_publishable_policy(
            {
                "mode": "off",
                "selection": "development_loss",
                "early_stopping": None,
                "generation": None,
            }
        )


def test_baselabs_row_rejects_a_weighted_decision() -> None:
    with pytest.raises(ValueError, match="weight 1"):
        admit_baselabs_row(
            {
                "decision": {
                    "state": "x",
                    "question": "Which?",
                    "kind": "choice",
                    "options": ["a", "b"],
                    "target_probabilities": [1.0, 0.0],
                    "weight": 2,
                }
            }
        )
