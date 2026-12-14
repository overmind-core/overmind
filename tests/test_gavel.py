import json

import pytest

from modal_shared.decision_artifact import inventory
from modal_shared.modelfam import resolve
from modal_shared.stacks import TRAIN_GAVEL
from overbae.services.sft_assets.gavel_engine import (
    admit_gavel_row,
    native_question,
    prepared_example,
)

pytestmark = pytest.mark.covers("model-runtime")


def test_gavel_family_uses_its_own_trainer() -> None:
    for model_id in ("grafanalabs/gavel-1-flash", "grafanalabs/gavel-1-nano"):
        spec = resolve(model_id)
        assert spec.key == "gavel"
        assert spec.train_image == TRAIN_GAVEL
    from overbae.services.training_preparation import training_stack

    assert training_stack("grafanalabs/gavel-1-flash", "decision_cross_entropy") == TRAIN_GAVEL


def test_native_question_matches_the_decision_schema() -> None:
    choice = native_question(
        {
            "state": "signal amber",
            "question": "Which desk?",
            "kind": "choice",
            "options": ["billing", "access"],
        }
    )
    assert choice["type"] == "choice"
    assert list(choice["criteria"]) == ["billing", "access"]
    score = native_question(
        {
            "state": "token KAPPA",
            "question": "Rate it.",
            "kind": "score",
            "options": ["Fail", "Partial", "Pass"],
        }
    )
    assert score["criteria"] == ["Fail", "Partial", "Pass"]
    noul = native_question(
        {
            "state": "done",
            "question": "Finished?",
            "kind": "noul",
            "options": ["no", "yes"],
        }
    )
    assert noul["criteria"]["false"] == "no"
    assert noul["criteria"]["true"] == "yes"


def test_prepared_example_keeps_soft_targets() -> None:
    request, target = prepared_example(
        {
            "record": {"state": "token KAPPA"},
            "question": "Rate it.",
            "kind": "score",
            "options": ["Fail", "Pass"],
            "target_probabilities": [0.25, 0.75],
        }
    )
    assert request["state"] == "token KAPPA"
    assert target == [0.25, 0.75]
    with pytest.raises(ValueError, match="target_probabilities"):
        admit_gavel_row(
            {
                "decision": {
                    "state": "x",
                    "question": "Rate it.",
                    "kind": "score",
                    "options": ["Fail", "Pass"],
                    "target_mean": 0,
                    "option_values": [0, 1],
                    "target_semantics": "ordinal_mean",
                }
            }
        )


def test_gavel_artifact_requires_the_readout(tmp_path) -> None:
    (tmp_path / "adapter_config.json").write_text("{}")
    (tmp_path / "adapter_model.safetensors").write_bytes(b"not-a-tensor")
    (tmp_path / "tokenizer.json").write_text("{}")
    (tmp_path / "decision.json").write_text(json.dumps({"renderer": "gavel"}))
    with pytest.raises(ValueError, match="readout.safetensors"):
        inventory(tmp_path)
