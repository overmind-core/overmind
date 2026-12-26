import importlib
import json
import os
import shutil
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import Mock

import pytest

from modal_shared.stacks import WORKER_ALLOWED, worker_cls_name
from overbae.modal import modal_vllm_worker as serving

pytestmark = pytest.mark.covers("model-runtime")


def test_sglang_adapter_load_uses_the_base_repo(tmp_path, monkeypatch):
    from modal_shared.serving.artifacts import seal_base

    base = tmp_path / "base"
    base.mkdir()
    (base / "config.json").write_text("{}")
    header = json.dumps({"w": {"dtype": "U8", "shape": [1], "data_offsets": [0, 1]}}).encode()
    (base / "model.safetensors").write_bytes(len(header).to_bytes(8, "little") + header + b"\0")
    manifest = seal_base(base, "Qwen/Qwen4-35B-A3B")
    monkeypatch.setattr(serving, "WEIGHTS_MOUNT", str(tmp_path))
    spec = serving._adapter_spec("base", manifest["identity"])
    assert spec.key == "qwen4"
    assert spec.lora_target_modules == "o_proj"
    assert spec.sglang_process_env == "modal_shared.serving.qwen4"
    from modal_shared.modelfam import resolve

    assert resolve(manifest["identity"]).key == "unknown"


def test_shared_worker_resolves_family_from_sealed_base(monkeypatch, tmp_path):
    obj = serving._BaseVLLMWorker()
    obj.model_path = "base"
    obj._journal = Mock()
    obj.model_name = "opaque-deployment-id"
    obj.max_model_len = 512
    obj.enable_lora = True
    obj.max_lora_rank = 16
    (tmp_path / "base").mkdir()
    draft = tmp_path / ".drafts" / "z-lab--Qwen3-Coder-30B-A3B-DFlash"
    draft.mkdir(parents=True)
    (draft / "config.json").write_text("{}")
    monkeypatch.setattr(serving, "WEIGHTS_MOUNT", str(tmp_path))
    monkeypatch.setattr(serving, "weights_vol", Mock())
    monkeypatch.setattr(
        serving,
        "read_base_manifest",
        Mock(return_value={"repo": "Qwen/Qwen3-Coder-30B-A3B-Instruct"}),
    )
    monkeypatch.setattr(serving.subprocess, "Popen", Mock())
    monkeypatch.setattr(serving, "_wait_for_vllm", Mock())
    monkeypatch.setenv("VLLM_ALLOW_RUNTIME_LORA_UPDATING", "0")
    monkeypatch.setenv("VLLM_SERVER_DEV_MODE", "0")
    obj._startup_inner(_json=json, _os=os)
    assert "--enable-mixed-moe-lora-format" in obj._serve_command
    assert obj._serve_command[obj._serve_command.index("--tool-call-parser") + 1] == "qwen3_coder"


def test_lfm3_warm_and_inference_boot_from_the_base_id(monkeypatch):
    seen = []

    def make_worker(**kwargs):
        seen.append(kwargs["serve_image"])
        worker = Mock()
        worker.infer.remote.return_value = {
            "status": 200,
            "body": json.dumps(
                {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}
            ).encode(),
        }
        return worker, "L4_vllm_lfm3_lora"

    monkeypatch.setattr(serving, "_make_worker", make_worker)
    monkeypatch.setattr(serving, "Journal", Mock())
    monkeypatch.setattr(serving.modal, "current_function_call_id", lambda: "fc-warm")
    monkeypatch.setattr(serving.modal.Dict, "from_name", Mock(return_value=Mock()))
    serving.pre_warm.local(
        model_id="ft-292bb9da-lfm3-1-7b",
        weights_path="/weights/.base_models/LiquidAI--LFM3-1.7B",
        adapter=("ft-292bb9da-lfm3-1-7b", ".adapters/ft-292bb9da-lfm3-1-7b"),
        lora_rank=16,
    )
    serving.inference_request.local(
        "req",
        {
            "model_id": "ft-292bb9da-lfm3-1-7b",
            "weights_path": "/weights/.base_models/LiquidAI--LFM3-1.7B",
            "gpu_type": "L4",
            "max_model_len": 8192,
            "messages": [{"role": "user", "content": "ping"}],
            "temperature": 0,
            "max_tokens": 1,
            "adapter_path": "/weights/.adapters/ft-292bb9da-lfm3-1-7b",
            "lora_rank": 16,
        },
    )
    assert seen == ["vllm_lfm3", "vllm_lfm3"]


def test_lfm3_starts_on_its_image_with_conv_targets(monkeypatch, tmp_path):
    obj = serving._BaseVLLMWorker()
    obj.engine = "vllm_lfm3"
    obj.model_path = "base"
    obj._journal = Mock()
    obj.model_name = "opaque-deployment-id"
    obj.max_model_len = 512
    obj.enable_lora = True
    obj.max_lora_rank = 16
    (tmp_path / "base").mkdir()
    monkeypatch.setattr(serving, "WEIGHTS_MOUNT", str(tmp_path))
    monkeypatch.setattr(serving, "weights_vol", Mock())
    monkeypatch.setattr(
        serving,
        "read_base_manifest",
        Mock(return_value={"repo": "LiquidAI/LFM3-1.7B"}),
    )
    popen = Mock()
    monkeypatch.setattr(serving.subprocess, "Popen", popen)
    monkeypatch.setattr(serving, "_wait_for_vllm", Mock())
    obj._startup_inner(_json=json, _os=os)
    cmd = obj._serve_command
    assert cmd[0] == "vllm"
    assert "--enable-lora" in cmd
    assert cmd[cmd.index("--tool-call-parser") + 1] == "qwen3_coder"
    assert cmd[cmd.index("--reasoning-parser") + 1] == "qwen3"


@pytest.mark.parametrize("gpu,image", sorted(pair for pair in WORKER_ALLOWED if pair[1] == "vllm"))
def test_every_gpu_image_has_a_separate_shared_base_worker(gpu, image):
    regular = getattr(serving, worker_cls_name(gpu, image))._get_user_cls()
    shared = getattr(serving, worker_cls_name(gpu, image, enable_lora=True))._get_user_cls()
    assert issubclass(shared, serving._SharedBaseVLLMWorker)
    assert not regular.snapshot_weights
    assert shared.snapshot_weights
    assert shared.__annotations__["base_identity"] is str
    assert set(regular.__annotations__) < set(shared.__annotations__)


def test_sglang_shared_pool_is_not_a_gpu_snapshot(gpu="L4", image="sglang"):
    regular = getattr(serving, worker_cls_name(gpu, image))._get_user_cls()
    shared = getattr(serving, worker_cls_name(gpu, image, enable_lora=True))._get_user_cls()
    assert not issubclass(shared, serving._SharedBaseVLLMWorker)
    assert regular.engine == "sglang"
    assert shared.engine == "sglang"
    assert not shared.snapshot_weights
    assert shared.__annotations__["base_identity"] is str
    discovery = importlib.import_module("modal._partial_function")
    flags = discovery._PartialFunctionFlags
    find = discovery._find_partial_methods_for_user_cls
    assert set(find(shared, flags.ENTER_POST_SNAPSHOT)) == {"startup"}
    assert find(shared, flags.ENTER_PRE_SNAPSHOT) == {}


@pytest.mark.parametrize("gpu,image", sorted(pair for pair in WORKER_ALLOWED if pair[1] == "vllm"))
def test_modal_discovers_only_the_intended_lifecycle_hooks(gpu, image):
    discovery = importlib.import_module("modal._partial_function")
    flags = discovery._PartialFunctionFlags
    regular = getattr(serving, worker_cls_name(gpu, image))._get_user_cls()
    shared = getattr(serving, worker_cls_name(gpu, image, enable_lora=True))._get_user_cls()
    find = discovery._find_partial_methods_for_user_cls
    assert set(find(regular, flags.ENTER_POST_SNAPSHOT)) == {"startup"}
    assert find(regular, flags.ENTER_PRE_SNAPSHOT) == {}
    assert set(find(shared, flags.ENTER_PRE_SNAPSHOT)) == {"startup"}
    assert set(find(shared, flags.ENTER_POST_SNAPSHOT)) == {"restore"}


def worker():
    obj = serving._SharedBaseVLLMWorker()
    obj.model_name = "base--test"
    obj.model_path = ".base_models/org--base"
    obj.base_identity = "base-identity"
    obj._journal = Mock()
    obj._startup_error = None
    obj._verify_base_identity = Mock()
    obj._start = Mock()
    obj._serve_command = ["vllm", "serve", "base"]
    obj._proc = Mock(poll=Mock(return_value=None))
    return obj


def test_capture_prepares_only_the_base_before_level_two_sleep(monkeypatch):
    obj = worker()
    calls = []
    obj._base_rpc = Mock(side_effect=lambda *args: calls.append(args) or {"reused": True})
    obj._control = Mock(side_effect=lambda path: calls.append(path))
    monkeypatch.setattr(serving, "weights_vol", Mock())
    monkeypatch.setattr(serving, "artifacts_vol", Mock(commit=lambda: calls.append("commit")))
    serving._SharedBaseVLLMWorker.startup._get_raw_f()(obj)
    assert obj._startup_error is None
    assert calls == [
        ("prepare_shared_base", serving.ARTIFACTS_MOUNT, "base-identity", obj._serve_command),
        "commit",
        "/sleep?level=2",
    ]
    assert obj._snapshot_origin


def test_failed_capture_records_error_without_enter_retry(monkeypatch):
    obj = worker()
    obj._verify_base_identity.side_effect = ValueError("base changed")
    monkeypatch.setattr(serving, "weights_vol", Mock())
    serving._SharedBaseVLLMWorker.startup._get_raw_f()(obj)
    assert "base changed" in obj._startup_error
    obj._start.assert_not_called()
    obj._proc.kill.assert_called_once()


def test_restore_reloads_before_kv_wake_and_clears_tenant_state(monkeypatch):
    obj = worker()
    obj._snapshot_origin = "original"
    obj._loaded_adapters = {"must-not-survive"}
    calls = []
    obj._control = Mock(side_effect=lambda path: calls.append(path))
    obj._base_rpc = Mock(
        side_effect=lambda method, *args: (
            calls.append(method) or {"reload_s": 1, "bytes": 128, "parameters": 2}
        )
    )
    monkeypatch.setattr(serving, "weights_vol", Mock())
    monkeypatch.setattr(serving, "artifacts_vol", Mock(reload=lambda: calls.append("refresh")))
    monkeypatch.setattr(
        serving, "_wait_for_vllm", Mock(side_effect=lambda **kw: calls.append("health"))
    )
    serving._SharedBaseVLLMWorker.restore._get_raw_f()(obj)
    assert calls == [
        "refresh",
        "/wake_up?tags=weights",
        "restore_shared_base",
        "/wake_up?tags=kv_cache",
        "health",
    ]
    assert obj._loaded_adapters == set()
    assert obj._adapter_lock is None
    assert obj._runtime != obj._snapshot_origin
    assert obj._restore_metrics["ready_at"] > 0


def test_restore_failure_never_reports_ready(monkeypatch):
    obj = worker()
    obj._base_rpc = Mock(side_effect=RuntimeError("checksum mismatch"))
    obj._control = Mock()
    monkeypatch.setattr(serving, "weights_vol", Mock())
    monkeypatch.setattr(serving, "artifacts_vol", Mock())
    health = Mock()
    monkeypatch.setattr(serving, "_wait_for_vllm", health)
    serving._SharedBaseVLLMWorker.restore._get_raw_f()(obj)
    assert "checksum mismatch" in obj._startup_error
    assert "ready_at" not in obj._restore_metrics
    health.assert_not_called()
    obj._control.assert_called_once_with("/wake_up?tags=weights")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path", ["/collective_rpc", "/sleep", "/v1/../collective_rpc", "/v1/load_lora_adapter"]
)
async def test_control_endpoints_are_not_proxied(path):
    obj = worker()
    with pytest.raises(ValueError, match="endpoints"):
        await serving._BaseVLLMWorker.infer._get_raw_f()(
            obj, method="POST", path=path, body=b"{}", headers={}
        )


def test_shared_pool_uses_base_identity_not_adapter_identity(monkeypatch):
    cls = Mock()
    lookup = Mock(return_value=cls)
    vol = Mock()
    vol.read_file.return_value = [json.dumps({"identity": "immutable"}).encode()]
    monkeypatch.setattr(serving.modal.Cls, "from_name", lookup)
    monkeypatch.setattr(serving, "weights_vol", vol)
    serving._base_identities.pop(".base_models/base", None)
    serving._make_worker(
        gpu_type="H200",
        model_path=".base_models/base",
        model_name="base",
        max_model_len=32768,
        enable_lora=True,
    )
    vol.reload.assert_not_called()
    vol.read_file.assert_called_once_with(".base_models/base/.base-manifest.json")
    assert lookup.call_args.args == (serving.APP_NAME, "H200_vllm_lora")
    assert cls.call_args.kwargs["base_identity"] == "immutable"
    assert "adapter" not in cls.call_args.kwargs
    serving._make_worker(
        gpu_type="H200",
        model_path=".base_models/base",
        model_name="base",
        max_model_len=32768,
        enable_lora=True,
    )
    vol.read_file.assert_called_once()


def test_gateway_picks_serve_image_without_reloading(monkeypatch):
    vol = Mock()
    monkeypatch.setattr(serving, "weights_vol", vol)
    assert serving._serve_image_for(hinted="") == "vllm"
    assert serving._serve_image_for(hinted="vllm") == "vllm"
    vol.reload.assert_not_called()
    vol.read_file.assert_not_called()


@pytest.mark.asyncio
async def test_gateway_reads_base_identity_without_reloading(monkeypatch):
    async def chunks(_path):
        yield json.dumps({"identity": "immutable"}).encode()

    vol = Mock()
    vol.read_file.aio = chunks
    monkeypatch.setattr(serving, "weights_vol", vol)
    serving._base_identities.pop(".base_models/fresh", None)
    assert await serving._base_identity_aio(".base_models/fresh") == "immutable"
    vol.reload.assert_not_called()
    assert await serving._base_identity_aio(".base_models/fresh") == "immutable"


class _AdapterClient:
    def __init__(self, timeout):
        self.timeout = timeout

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return None

    async def post(self, url, json, headers=None):
        _AdapterClient.posts.append((url, json))
        return Mock(status_code=200, text="")


@pytest.mark.asyncio
async def test_adapter_load_leaves_the_weights_mount_closed(monkeypatch, tmp_path):
    mount = tmp_path / "weights"
    posts = []
    _AdapterClient.posts = posts

    def write_adapter(cache_key: str, payload: bytes) -> str:
        adapter = mount / ".adapters" / cache_key
        adapter.mkdir(parents=True)
        (adapter / "adapter_config.json").write_text(json.dumps({"r": 8}))
        (adapter / "adapter_model.safetensors").write_bytes(payload)
        return f".adapters/{cache_key}"

    first = write_adapter("ft-first", b"first-weights")
    second = write_adapter("ft-second", b"second-weights")
    reloads = 0

    async def reload():
        nonlocal reloads
        reloads += 1

    volume = Mock()
    volume.reload.aio = reload
    monkeypatch.setattr(serving, "WEIGHTS_MOUNT", str(mount))
    monkeypatch.setattr(serving, "weights_vol", volume)
    monkeypatch.setattr("httpx.AsyncClient", _AdapterClient)
    obj = serving._BaseVLLMWorker()
    obj._loaded_adapters = set()
    obj._adapter_lock = None

    try:
        await obj._ensure_adapter("first", first)
        await obj._ensure_adapter("second", second)

        assert reloads == 2
        serving.weights_vol.reload.assert_not_called()
        loaded = [body["lora_path"] for _url, body in posts]
        assert len(loaded) == 2
        for path, payload in zip(loaded, (b"first-weights", b"second-weights"), strict=True):
            staged = Path(path)
            assert not staged.is_relative_to(mount)
            assert (staged / "adapter_model.safetensors").read_bytes() == payload
    finally:
        shutil.rmtree("/tmp/overmind-adapters", ignore_errors=True)


class _CompletionClient:
    seen: list[bytes] = []

    def __init__(self, timeout):
        self.timeout = timeout

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return None

    async def request(self, method, url, headers, content):
        _CompletionClient.seen.append(content)
        return Mock(status_code=200, headers={}, content=b"{}")


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["sglang", "vllm_lfm3", "vllm"])
async def test_sglang_completion_names_the_loaded_adapter(monkeypatch, engine):
    monkeypatch.setattr("httpx.AsyncClient", _CompletionClient)
    _CompletionClient.seen = []
    obj = serving._BaseVLLMWorker()
    obj.model_path = "base"
    obj.engine = engine

    async def ensure(name, rel):
        assert (name, rel) == ("ft-292bb9da-lfm3", ".adapters/ft")

    obj._ensure_adapter = ensure
    body = json.dumps(
        {"model": "ft-292bb9da-lfm3", "messages": [{"role": "user", "content": "hi"}]}
    ).encode()
    result = await serving._BaseVLLMWorker.infer._get_raw_f()(
        obj,
        method="POST",
        path="/v1/chat/completions",
        body=body,
        headers={},
        adapter=("ft-292bb9da-lfm3", ".adapters/ft"),
    )
    assert result["status"] == 200
    sent = json.loads(_CompletionClient.seen[0])
    assert sent["model"] == "ft-292bb9da-lfm3"
    if engine.startswith("sglang"):
        assert sent["lora_path"] == "ft-292bb9da-lfm3"
    else:
        assert "lora_path" not in sent

    _CompletionClient.seen = []
    await serving._BaseVLLMWorker.infer._get_raw_f()(
        obj,
        method="GET",
        path="/v1/models",
        body=b"",
        headers={},
        adapter=("ft-292bb9da-lfm3", ".adapters/ft"),
    )
    assert _CompletionClient.seen == [b""]


def test_engine_health_wait_reports_liveness_without_claiming_load_progress(monkeypatch):
    journal = Mock()
    process = Mock(poll=Mock(return_value=None))
    ticks = iter(range(0, 200, 10))
    monkeypatch.setattr(serving.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(serving.time, "sleep", lambda _: None)
    monkeypatch.setattr(
        urllib.request, "urlopen", Mock(side_effect=urllib.error.URLError("waiting"))
    )
    with pytest.raises(RuntimeError, match="did not become healthy"):
        serving._wait_for_vllm(timeout=65, proc=process, journal=journal)
    assert journal.emit.call_count >= 1
    for call in journal.emit.call_args_list:
        assert call.args == ("waiting_for_engine",)
        assert call.kwargs["process_alive"] is True
        assert "completed" not in call.kwargs


@pytest.mark.asyncio
async def test_deleting_weights_the_mount_has_not_seen_removes_them(tmp_path, monkeypatch):
    adapter = tmp_path / ".adapters" / "ft-1"
    commits = []

    async def reload():
        adapter.mkdir(parents=True)

    async def commit():
        commits.append(adapter.exists())

    monkeypatch.setattr(serving.modal.Volume, "reload", Mock(aio=reload))
    monkeypatch.setattr(serving.modal.Volume, "commit", Mock(aio=commit))
    await serving.remove_weights(str(adapter), mount=str(tmp_path))
    assert commits == [False]
