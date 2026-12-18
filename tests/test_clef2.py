import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from modal_shared.clef2_server import (
    MAX_BODY_BYTES,
    DecisionInputError,
    RequestTooLargeError,
    bearer_ok,
    content_length,
    local_weights_dir,
    status_for,
)
from modal_shared.modelfam import resolve
from modal_shared.serving.decision_http import (
    clef2_serve_command,
    decision_endpoint_name,
    validate_clef2_request,
)
from modal_shared.stacks import SERVE_CLEF2, TRAIN_CLEF2_GDN
from overbae.services import serving_lease
from overbae.services.sft_assets.clef2_engine import (
    require_distribution_rows,
    require_last_checkpoint,
    training_windows,
)

pytestmark = pytest.mark.covers("model-runtime")


def test_clef2_resolves_before_clef() -> None:
    spec = resolve("Cloudflare/clef-2")
    assert spec.key == "clef2"
    assert spec.train_image == TRAIN_CLEF2_GDN
    assert spec.serve_image == SERVE_CLEF2
    assert resolve("Cloudflare/clef").key == "clef"
    assert resolve("Cloudflare/clef-flash").key == "clef"
    assert decision_endpoint_name("Cloudflare/clef-2") == "Clef2Endpoint"


def test_clef2_serve_command_uses_the_checkpoint_server() -> None:
    command = clef2_serve_command(
        model_path="/weights/.base_models/Cloudflare--clef-2",
        adapter_path="/weights/.decisions/abc",
        max_model_len=16384,
    )
    assert command[:3] == ["python", "-m", "modal_shared.clef2_server"]
    assert command[command.index("--model") + 1].endswith("Cloudflare--clef-2")
    assert command[command.index("--adapter") + 1] == "/weights/.decisions/abc"
    assert command[command.index("--max-length") + 1] == "16384"


def test_clef2_dedicated_class_name() -> None:
    from overbae.services.dedicated_runtime import worker_class_name

    deployed = SimpleNamespace(base_model_id="Cloudflare/clef-2", inference_contract="decision")
    assert worker_class_name(deployed, "H100") == "H100_clef2_dedicated"


def test_clef2_rejects_a_non_object_request() -> None:
    with pytest.raises(DecisionInputError, match="model and state"):
        validate_clef2_request([])
    with pytest.raises(DecisionInputError, match="type must be"):
        validate_clef2_request({"model": "clef-2", "state": "x", "questions": {"q": None}})


def test_clef2_request_limits() -> None:
    assert content_length(str(MAX_BODY_BYTES)) == MAX_BODY_BYTES
    with pytest.raises(ValueError, match="integer"):
        content_length("nope")
    with pytest.raises(RequestTooLargeError):
        content_length(str(MAX_BODY_BYTES + 1))
    assert bearer_ok("Bearer secret", "secret")
    assert not bearer_ok("Bearer other", "secret")
    assert bearer_ok("Bearer é", "secret") is False
    assert bearer_ok(None, "")
    assert status_for(DecisionInputError("state requires 9 tokens; 1 remain")) == (
        400,
        "state requires 9 tokens; 1 remain",
    )
    assert status_for(ValueError("cuda")) == (500, "inference failed")
    assert status_for(KeyError("head")) == (500, "inference failed")
    assert status_for(json.JSONDecodeError("bad", "x", 0)) == (400, "request body must be JSON")
    assert status_for(UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid")) == (
        400,
        "request body must be JSON",
    )


def test_clef2_training_rejects_mean_targets_and_development_selection(
    monkeypatch, tmp_path
) -> None:
    with pytest.raises(ValueError, match="target_probabilities"):
        require_distribution_rows([{"target_mean": 0.7}])
    monkeypatch.chdir(tmp_path)
    (tmp_path / "val.jsonl").write_text('{"row": 1}\n')
    monkeypatch.setenv(
        "DECISION_CHECKPOINT_POLICY",
        '{"fractions":[1],"selection":"development_loss"}',
    )
    with pytest.raises(ValueError, match="final checkpoint"):
        require_last_checkpoint()


def test_local_files_only_rejects_a_missing_directory(tmp_path) -> None:
    missing = tmp_path / "missing"
    with pytest.raises(FileNotFoundError):
        local_weights_dir(missing, local_files_only=True)
    assert local_weights_dir(tmp_path, local_files_only=True) == tmp_path
    assert local_weights_dir(missing, local_files_only=False) is None


def test_epoch_steps_follow_the_effective_batch() -> None:
    assert training_windows(4, epochs=1, accum=2, max_steps=0) == [[0, 1], [2, 3]]
    assert training_windows(5, epochs=1, accum=2, max_steps=0) == [[0, 1], [2, 3], [4]]
    assert training_windows(4, epochs=1, accum=1, max_steps=0) == [[0], [1], [2], [3]]
    assert training_windows(4, epochs=1, accum=2, max_steps=2) == [[0, 1], [2, 3]]


def test_leased_clef2_worker_uses_clef2_endpoint(monkeypatch) -> None:
    seen = {}

    class Options:
        def __call__(self, **kwargs):
            seen["call"] = kwargs
            return "endpoint"

    class Cls:
        def with_options(self, **kwargs):
            return Options()

    def from_name(_app, name, environment_name):
        seen["name"] = name
        seen["environment"] = environment_name
        return Cls()

    monkeypatch.setattr(serving_lease.modal.Cls, "from_name", from_name)
    deadline = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    deployed = SimpleNamespace(
        inference_contract="decision",
        base_model_id="Cloudflare/clef-2",
        serving_runtime={
            "app": "decision-app",
            "lease": {
                "deadline": deadline,
                "execution_seconds": 60,
                "environment": "overmind-dev",
            },
        },
        gpu_type="H100",
        weights_path="/weights/.decisions/abc",
        checkpoint_hash="a" * 64,
        max_model_len=4096,
    )
    assert asyncio.run(serving_lease.worker(deployed)) == "endpoint"
    assert seen["name"] == "Clef2Endpoint"
    assert seen["environment"] == "overmind-dev"
    assert seen["call"]["memory_gib"] == 128
