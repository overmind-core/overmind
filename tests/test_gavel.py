import json
from types import SimpleNamespace

import pytest

from modal_shared.decision_artifact import inventory
from modal_shared.gavel_server import argument_parser
from modal_shared.modelfam import resolve
from modal_shared.serving.decision_http import decision_endpoint_name, gavel_serve_command
from modal_shared.stacks import TRAIN_GAVEL_GDN
from overbae.services.benchmarks.artifact import scores_for
from overbae.services.dedicated_runtime import worker_class_name
from overbae.services.sft_assets.gavel_engine import (
    admit_gavel_row,
    native_question,
    optimizer_windows,
    prepared_example,
)
from overbae.services.training_monitoring import resolve as resolve_monitoring
from overbae.services.training_preparation import training_stack

pytestmark = pytest.mark.covers("model-runtime")


def test_gavel_family_uses_its_own_trainer() -> None:
    for model_id in ("grafanalabs/gavel-1-flash", "grafanalabs/gavel-1-nano"):
        spec = resolve(model_id)
        assert spec.key == "gavel"
        assert spec.train_image == TRAIN_GAVEL_GDN
    assert training_stack("grafanalabs/gavel-1-flash", "decision_cross_entropy") == TRAIN_GAVEL_GDN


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
    request, target, weight = prepared_example(
        {
            "record": {"state": "token KAPPA"},
            "question": "Rate it.",
            "kind": "score",
            "options": ["Fail", "Pass"],
            "target_probabilities": [0.25, 0.75],
            "weight": 2,
        }
    )
    assert request["state"] == "token KAPPA"
    assert target == [0.25, 0.75]
    assert weight == 2.0
    windows = optimizer_windows(3, epochs=1, micro=2, max_steps=0)
    assert windows == [[0, 1], [2]]
    assert optimizer_windows(3, epochs=2, micro=1, max_steps=0) == [
        [0],
        [1],
        [2],
        [0],
        [1],
        [2],
    ]
    assert optimizer_windows(3, epochs=2, micro=2, max_steps=0) == [[0, 1], [2], [0, 1], [2]]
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


def test_gavel_serves_on_its_own_endpoint() -> None:
    assert decision_endpoint_name("grafanalabs/gavel-1-flash") == "GavelEndpoint"
    assert decision_endpoint_name("grafanalabs/gavel-1-nano") == "GavelEndpoint"
    command = gavel_serve_command(
        model_path="/weights/.base_models/grafanalabs--gavel-1-flash",
        adapter_path="/weights/.decisions/abc",
        max_model_len=32768,
    )
    assert command[:3] == ["python", "-m", "modal_shared.gavel_server"]
    assert command[command.index("--adapter") + 1] == "/weights/.decisions/abc"
    deployed = SimpleNamespace(
        base_model_id="grafanalabs/gavel-1-nano", inference_contract="decision"
    )
    assert worker_class_name(deployed, "H100") == "H100_gavel_dedicated"


def test_omitted_gavel_monitoring_stays_off() -> None:
    omitted = resolve_monitoring(
        {"objective": "decision_cross_entropy"},
        has_development=True,
        provider="modal",
        model_id="grafanalabs/gavel-1-flash",
    )
    requested = resolve_monitoring(
        {"objective": "decision_cross_entropy"},
        monitoring={"mode": "adaptive", "selection": "development_loss"},
        has_development=True,
        provider="modal",
        model_id="grafanalabs/gavel-1-nano",
    )
    assert omitted["mode"] == "off"
    assert requested["mode"] == "off"
    assert requested["selection"] == "last"
    baseline_off = resolve_monitoring(
        {"objective": "decision_cross_entropy", "pre_training_baseline": False},
        has_development=True,
        provider="modal",
        model_id="grafanalabs/gavel-1-nano",
    )
    assert baseline_off["mode"] == "off"
    assert baseline_off["initial"] is False
    again = resolve_monitoring(
        {
            "objective": "decision_cross_entropy",
            "pre_training_baseline": False,
            "monitoring": baseline_off,
        },
        has_development=True,
        provider="modal",
        model_id="grafanalabs/gavel-1-nano",
    )
    assert again["initial"] is False
    with pytest.raises(ValueError, match="final checkpoint"):
        resolve_monitoring(
            {
                "objective": "decision_cross_entropy",
                "checkpoint_policy": {"fractions": [1], "selection": "development_loss"},
            },
            has_development=True,
            provider="modal",
            model_id="grafanalabs/gavel-1-nano",
        )


def test_gavel_server_accepts_the_dedicated_api_key() -> None:
    args = argument_parser().parse_args(
        ["--model", "/weights/gavel", "--api-key", "secret", "--max-length", "2048"]
    )
    assert args.api_key == "secret"
    assert args.max_length == 2048


def test_gavel_recommendation_scores_are_lab_claimed() -> None:
    flash = {score.benchmark: score for score in scores_for("grafanalabs/gavel-1-flash")}
    nano = {score.benchmark: score for score in scores_for("grafanalabs/gavel-1-nano")}
    assert flash["judgebench"].raw_score == 64.2
    assert nano["judgebench"].raw_score == 37.7
    assert flash["judgebench"].provenance == "lab_claimed"
    assert flash["s1mb"].raw_score == 63.6
    assert nano["s1mb"].raw_score == 46.3


def test_gavel_artifact_requires_the_readout(tmp_path) -> None:
    (tmp_path / "adapter_config.json").write_text("{}")
    (tmp_path / "adapter_model.safetensors").write_bytes(b"not-a-tensor")
    (tmp_path / "tokenizer.json").write_text("{}")
    (tmp_path / "decision.json").write_text(json.dumps({"renderer": "gavel"}))
    with pytest.raises(ValueError, match="readout.safetensors"):
        inventory(tmp_path)
