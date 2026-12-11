import pytest

from modal_shared.modelfam import resolve
from modal_shared.serving.decision_http import clef2_serve_command, decision_endpoint_name
from modal_shared.stacks import SERVE_CLEF2, TRAIN_CLEF2

pytestmark = pytest.mark.covers("model-runtime")


def test_clef2_resolves_before_clef() -> None:
    spec = resolve("Cloudflare/clef-2")
    assert spec.key == "clef2"
    assert spec.train_image == TRAIN_CLEF2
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
    from types import SimpleNamespace

    from overbae.services.dedicated_runtime import worker_class_name

    deployed = SimpleNamespace(base_model_id="Cloudflare/clef-2", inference_contract="decision")
    assert worker_class_name(deployed, "H100") == "H100_clef2_dedicated"
