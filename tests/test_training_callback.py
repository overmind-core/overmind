import json

import pytest

torch = pytest.importorskip(
    "torch", reason="Run in the isolated Training runtime qualification environment"
)
transformers = pytest.importorskip("transformers")

from training_runtime import Session  # noqa: E402
from training_runtime.recovery import restore  # noqa: E402
from training_runtime.trainer import TrainingCallback  # noqa: E402

pytestmark = pytest.mark.covers("model-runtime")


class Regression(torch.nn.Module):
    def __init__(self):
        super().__init__()
        self.linear = torch.nn.Linear(2, 1)

    def forward(self, features, labels):
        prediction = self.linear(features)
        return {"loss": ((prediction - labels) ** 2).mean(), "logits": prediction}


@pytest.mark.parametrize("operation", ["finish", "stop"])
def test_optimizer_boundary_distinguishes_finish_from_cancellation(
    tmp_path, monkeypatch, operation
):
    (tmp_path / "execution.json").write_text(
        json.dumps(
            {
                "identity": "boundary-program",
                "generation": 1,
                "data_identity": "frozen",
                "configuration": {
                    "learning_rate": 0.01,
                    "max_grad_norm": 1.0,
                    "monitoring": {"selection": "development_loss"},
                },
                "limits": {
                    "max_seconds": 60,
                    "max_cost_usd": 1,
                    "max_reviews": 1,
                    "max_interventions": 1,
                    "learning_rate": [0.001, 0.1],
                    "clip_norm": [0.1, 2],
                },
            }
        )
    )
    monkeypatch.setenv("TRAINING_EXECUTION_DIR", str(tmp_path))
    Session(tmp_path).journal.receive(
        [
            {
                "id": "control",
                "operation": operation,
                "arguments": {},
                "generation": 1,
                "expected_revision": 0,
                "fingerprint": "b" * 64,
            }
        ]
    )
    trainer = transformers.Trainer(
        model=Regression(),
        train_dataset=[{"features": torch.tensor([1.0, 2.0]), "labels": torch.tensor([3.0])}] * 8,
        args=transformers.TrainingArguments(
            output_dir=str(tmp_path / "workspace"),
            max_steps=6,
            per_device_train_batch_size=2,
            learning_rate=0.01,
            logging_steps=1,
            use_cpu=True,
            report_to=[],
            disable_tqdm=True,
        ),
    )
    trainer.add_callback(TrainingCallback(trainer, lambda: None))
    trainer.train()
    session = Session(tmp_path)
    assert trainer.state.global_step == 1
    assert session.finishing is (operation == "finish")
    assert session.stopped is (operation == "stop")
    assert json.loads((tmp_path / "runtime-receipt.json").read_text())["finite_loss"]


@pytest.mark.parametrize("override", [None, 0.003])
def test_full_checkpoint_resume_reproduces_uninterrupted_optimizer_and_final_weights(
    tmp_path, monkeypatch, override
):
    original = tmp_path / "original"
    original.mkdir()
    contract = {
        "identity": "fixture-program",
        "data_identity": "fixed-inputs",
        "generation": 1,
        "configuration": {"learning_rate": 0.01, "max_grad_norm": 1.0},
        "limits": {
            "max_seconds": 60,
            "max_cost_usd": 1,
            "max_reviews": 1,
            "max_interventions": 1,
            "learning_rate": [0.001, 0.1],
            "clip_norm": [0.1, 2],
        },
    }
    (original / "execution.json").write_text(json.dumps(contract))
    rows = [
        {"features": torch.tensor([float(i), 1.0]), "labels": torch.tensor([float(i * 2)])}
        for i in range(12)
    ]

    def trainer(directory):
        transformers.set_seed(31)
        value = transformers.Trainer(
            model=Regression(),
            train_dataset=rows,
            args=transformers.TrainingArguments(
                output_dir=str(directory / "workspace" / "recovery"),
                max_steps=6,
                per_device_train_batch_size=2,
                learning_rate=0.01,
                seed=31,
                save_strategy="steps",
                save_steps=2,
                save_total_limit=2,
                logging_steps=1,
                use_cpu=True,
                report_to=[],
                disable_tqdm=True,
            ),
        )
        callback = TrainingCallback(value, lambda: None)
        value.add_callback(callback)
        return value, callback

    monkeypatch.setenv("TRAINING_EXECUTION_DIR", str(original))
    if override:
        Session(original).journal.receive(
            [
                {
                    "id": "absolute-rate",
                    "operation": "set_learning_rate",
                    "arguments": {"value": override},
                    "generation": 1,
                    "expected_revision": 0,
                    "fingerprint": "a" * 64,
                }
            ]
        )
    uninterrupted, _ = trainer(original)
    uninterrupted.train()
    checkpoint = next(
        event["payload"]
        for event in Session(original).journal.events(0)
        if event["kind"] == "checkpoint" and event["step"] == 2
    )
    assert not (original / "workspace" / "recovery" / "checkpoint-2").exists()
    assert (original / checkpoint["path"] / "optimizer.pt").is_file()
    resumed = tmp_path / "resumed"
    resumed.mkdir()
    (resumed / "execution.json").write_text(
        json.dumps(
            {
                **contract,
                "generation": 2,
                "configuration": checkpoint["configuration"],
                "revision": checkpoint["revision"],
                "recovery": checkpoint,
                "recovery_input": str(original / checkpoint["path"]),
            }
        )
    )
    path = restore(Session(resumed))
    monkeypatch.setenv("TRAINING_EXECUTION_DIR", str(resumed))
    monkeypatch.setenv("TRAINING_RESUME_FROM", path)
    continued, callback = trainer(resumed)
    continued.train(resume_from_checkpoint=path)
    assert callback.restored["restored_step"] == 2
    assert continued.state.global_step == uninterrupted.state.global_step == 6
    if override:
        assert (
            continued.optimizer.param_groups[0]["lr"]
            == uninterrupted.optimizer.param_groups[0]["lr"]
            == override
        )
    for name, tensor in uninterrupted.model.state_dict().items():
        torch.testing.assert_close(continued.model.state_dict()[name], tensor, rtol=0, atol=0)
    assert json.loads((resumed / "runtime-receipt.json").read_text())["optimizer_verified"]
