import json
from dataclasses import dataclass

import pytest

from modal_shared.modelfam import resolve
from modal_shared.serving.decision_http import decision_sglang_command
from modal_shared.serving.speculative import draft_for, mtp_for
from modal_shared.stacks import SERVE_SGLANG_KEV, TRAIN_KEV
from modal_shared.training_monitoring import resolve_policy
from overbae.services.sft_assets.kev_engine import (
    DevelopmentChecks,
    admit_kev_row,
    kev_label,
    kev_record,
    kev_record_from_prepared,
    kev_target,
)
from overbae.services.sft_assets.preprocess import preprocess_rows

pytestmark = pytest.mark.covers("model-runtime")


def test_kev_family_uses_its_own_stacks() -> None:
    spec = resolve("jaredpalmer/kev-4b")
    assert spec.key == "kev"
    assert spec.train_image == TRAIN_KEV
    assert spec.serve_image == SERVE_SGLANG_KEV
    command = decision_sglang_command(model_path="/weights/kev", max_model_len=2048, port=8000)
    assert command[:4] == [
        "sglang",
        "serve",
        "--model-path",
        "/weights/kev",
    ]
    assert command[command.index("--context-length") + 1] == "2048"


def test_kev_serving_stays_on_the_base() -> None:
    command = decision_sglang_command(model_path="/weights/kev", max_model_len=2048, port=8000)
    assert "speculative" not in command
    for repo in ("jaredpalmer/kev-0.8b", "jaredpalmer/kev-4b", "jaredpalmer/kev-9b"):
        assert mtp_for(repo) is None
        assert draft_for(repo) is None


def test_kev_record_keeps_a_one_hot_choice() -> None:
    row = kev_record(
        {
            "decision": {
                "state": "A coin landed heads.",
                "question": "Which side?",
                "kind": "choice",
                "options": ["heads", "tails"],
                "target_probabilities": [1.0, 0.0],
            }
        }
    )
    assert row["questions"]["decision"]["label"] == "heads"
    assert row["questions"]["decision"]["src"] == "decision"
    assert row["questions"]["decision"]["target"] == {"heads": 1.0, "tails": 0.0}
    assert kev_label(
        {
            "kind": "noul",
            "options": ["no", "yes"],
            "target_probabilities": [0.0, 1.0],
        }
    )


def test_kev_development_check_records_probability_loss(tmp_path) -> None:
    row = {
        "key": "coin",
        "record": {"state": "A coin landed tails."},
        "question": "Which side?",
        "kind": "choice",
        "options": ["heads", "tails"],
        "target_probabilities": [0.0, 1.0],
    }
    train = tmp_path / "data.jsonl"
    validation = tmp_path / "val.jsonl"
    train.write_text(json.dumps(row) + "\n")
    validation.write_text(json.dumps(row) + "\n")
    checks = DevelopmentChecks(
        tmp_path,
        train,
        validation,
        resolve_policy(
            {"mode": "adaptive", "initial": True, "final": True, "selection": "last"},
            has_development=True,
            provider="modal",
        ),
        total_steps=2,
    )
    checks.score = lambda _record: {"heads": 0.4, "tails": 0.6}
    checks.check(0)
    checks.score = lambda _record: {"heads": 0.05, "tails": 0.95}
    checks.check(2, final=True)
    saved = json.loads((tmp_path / "monitoring.json").read_text())
    completed = [item for item in saved["checks"] if item["state"] == "completed"]
    assert [item["step"] for item in completed] == [0, 2]
    assert completed[1]["metrics"]["decisions"] == 1
    assert completed[1]["metrics"]["eval_loss"] < completed[0]["metrics"]["eval_loss"]
    assert completed[1]["metrics"]["brier"] < completed[0]["metrics"]["brier"]


def test_kev_record_reads_a_prepared_row() -> None:
    row = kev_record_from_prepared(
        {
            "record": {"state": "A coin landed heads."},
            "question": "Which side?",
            "kind": "choice",
            "options": ["heads", "tails"],
            "target_probabilities": [1.0, 0.0],
        }
    )
    assert row["questions"]["decision"]["label"] == "heads"


def _choice(**extra):
    return {
        "decision": {
            "state": "A coin landed heads.",
            "question": "Which side?",
            "kind": "choice",
            "options": ["heads", "tails"],
            "target_probabilities": [1.0, 0.0],
            **extra,
        }
    }


def test_kev_preparation_rejects_rows_the_trainer_cannot_use() -> None:
    @dataclass
    class _Encoded:
        input_ids: list[int]
        state: str

    def prepare(row):
        _, report = preprocess_rows(
            [row],
            None,
            "jaredpalmer/kev-0.8b",
            2048,
            None,
            objective="decision_cross_entropy",
            decision_encode=lambda *_args, **_kwargs: _Encoded(
                input_ids=[1], state=row["decision"]["state"]
            ),
            decision_admit=admit_kev_row,
        )
        return report

    soft = _choice()
    soft["decision"]["target_probabilities"] = [0.7, 0.3]
    weighted = _choice(weight=7)
    mean_only = {
        "decision": {
            "state": "The score is low.",
            "question": "How low?",
            "kind": "score",
            "options": ["low", "high"],
            "target_mean": 0,
            "option_values": [0, 1],
            "target_semantics": "ordinal_mean",
        }
    }
    report = prepare(soft)
    assert report["ready"] is True
    assert kev_target(soft["decision"]) == {"heads": 0.7, "tails": 0.3}
    assert kev_label(soft["decision"]) == "heads"
    for row, reason in (
        (weighted, "weight 1"),
        (mean_only, "probability target"),
    ):
        report = prepare(row)
        assert report["ready"] is False
        assert reason in report["issues"][0]["reason"]
    assert prepare(_choice())["ready"] is True
    score = {
        "kind": "score",
        "options": ["low", "high"],
        "target_probabilities": [0.25, 0.75],
    }
    assert kev_label(score) == 1
    assert kev_target(score) == {"0": 0.25, "1": 0.75}
    noul = {"kind": "noul", "options": ["no", "yes"], "target_probabilities": [0.2, 0.8]}
    assert kev_label(noul) is True
    assert kev_target(noul) == {"false": 0.2, "true": 0.8}
