import pytest

from modal_shared.modelfam import resolve
from modal_shared.serving.decision_http import decision_endpoint_name, qev_serve_command
from modal_shared.stacks import SERVE_QEV, TRAIN_QEV
from overbae.services.sft_assets.qev_engine import admit_baselabs_row, baselabs_row

pytestmark = pytest.mark.covers("model-runtime")


def test_baselabs_family_uses_the_qev_runtime() -> None:
    spec = resolve("baselabs/mammoth-1")
    assert spec.key == "baselabs"
    assert spec.train_image == TRAIN_QEV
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
